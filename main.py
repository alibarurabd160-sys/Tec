"""
TGZ Create - Control Hub  (single-file version)

Everything lives in this one file: API, Supabase storage, login, admin UI.

Environment variables (set these on Render / Railway):
    SUPABASE_URL     https://onqfytbnimanjvczrpbl.supabase.co   (default already set)
    SUPABASE_KEY     optional - key is already set in code below; an env var overrides it
    ADMIN_USER       admin login name           (default: admin)
    ADMIN_PASS       admin login password       (default: admin123 -> change it!)
    SESSION_SECRET   any long random string     (optional, keeps logins stable)

One-time Supabase setup:
    Open Supabase -> SQL Editor -> paste the SQL from SETUP_SQL below -> Run.
    (The admin panel also shows this SQL with a copy button if the table is missing.)
"""

import hashlib
import hmac
import os
import time
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import quote

import httpx
from fastapi import FastAPI, Form, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, RedirectResponse
from jinja2 import Environment

# =====================================================================
#  Settings
# =====================================================================
SUPABASE_URL = os.getenv("SUPABASE_URL", "https://onqfytbnimanjvczrpbl.supabase.co").rstrip("/")
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "sb_secret_KCDpVMpvb7DiTHmw-ludcg_BMgx5b-q").strip()
TABLE = "app_config"

ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASS = os.getenv("ADMIN_PASS", "admin123")
SESSION_SECRET = (
    os.getenv("SESSION_SECRET")
    or hashlib.sha256(f"{ADMIN_USER}|{ADMIN_PASS}|{SUPABASE_KEY}".encode()).hexdigest()
).encode()
SESSION_DAYS = 7

SETUP_SQL = """create table if not exists public.app_config (
  id               int primary key default 1 check (id = 1),
  app_name         text    not null default 'TGZ Create',
  app_subtitle     text    not null default 'Control Hub',
  base_url         text    not null default 'https://rcbot-jpeq.onrender.com/api/v1',
  api_key_label    text    not null default 'API Key',
  telegram_url     text    not null default 'https://t.me/yourchannel',
  telegram_label   text    not null default 'Official Channel',
  notice_message   text    not null default 'Welcome! Set your API Key to start.',
  app_lock         boolean not null default false,
  splash_text      text    not null default 'Loading...',
  splash_bouncing  boolean not null default true,
  logo_url         text    not null default '',
  updated_at       timestamptz not null default now()
);

alter table public.app_config enable row level security;

insert into public.app_config (id) values (1)
on conflict (id) do nothing;"""

# Same keys/format the mobile app already receives from /api/config
DEFAULTS = {
    "app_name": "TGZ Create",
    "app_subtitle": "Control Hub",
    "base_url": "https://rcbot-jpeq.onrender.com/api/v1",
    "api_key_label": "API Key",
    "telegram_url": "https://t.me/yourchannel",
    "telegram_label": "Official Channel",
    "notice_message": "Welcome! Set your API Key to start.",
    "app_lock": False,
    "splash_text": "Loading...",
    "splash_bouncing": True,
    "logo_url": "",
}

app = FastAPI(title="TGZ Create Control Hub")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET"], allow_headers=["*"])

# =====================================================================
#  Supabase storage (plain REST, no heavy SDK)
# =====================================================================
_cache = {"data": {**DEFAULTS, "updated_at": datetime.now(timezone.utc).isoformat()}, "at": 0.0, "status": "disabled", "error": ""}
CACHE_TTL = 3  # seconds


def _headers(extra: Optional[dict] = None) -> dict:
    h = {"apikey": SUPABASE_KEY, "Content-Type": "application/json"}
    if SUPABASE_KEY.startswith("eyJ"):  # legacy JWT-style keys also need Bearer
        h["Authorization"] = f"Bearer {SUPABASE_KEY}"
    if extra:
        h.update(extra)
    return h


def _clean_row(row: dict) -> dict:
    out = {k: row.get(k, DEFAULTS[k]) for k in DEFAULTS}
    for k in ("app_lock", "splash_bouncing"):
        out[k] = bool(out[k])
    out["updated_at"] = row.get("updated_at") or datetime.now(timezone.utc).isoformat()
    return out


async def sb_load() -> None:
    """Refresh the cache from Supabase and record connection status."""
    if not SUPABASE_KEY:
        _cache.update(status="disabled", error="SUPABASE_KEY is not set", at=time.time())
        return
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(
                f"{SUPABASE_URL}/rest/v1/{TABLE}",
                params={"id": "eq.1", "select": "*"},
                headers=_headers(),
            )
        if r.status_code == 200:
            rows = r.json()
            if rows:
                _cache.update(data=_clean_row(rows[0]), status="ok", error="")
            else:  # table exists but empty -> seed with what we have
                _cache.update(status="ok", error="")
                await sb_save(_cache["data"])
        elif r.status_code == 404 or "PGRST205" in r.text or "does not exist" in r.text:
            _cache.update(status="missing_table", error="Table app_config not found")
        else:
            _cache.update(status="error", error=f"{r.status_code}: {r.text[:200]}")
    except Exception as exc:  # network problems etc.
        _cache.update(status="error", error=str(exc)[:200])
    _cache["at"] = time.time()


async def get_config(force: bool = False) -> dict:
    if force or time.time() - _cache["at"] > CACHE_TTL:
        await sb_load()
    return _cache["data"]


async def sb_save(data: dict) -> tuple[bool, str]:
    if not SUPABASE_KEY:
        return False, "SUPABASE_KEY is not set"
    row = {k: data[k] for k in DEFAULTS}
    row["id"] = 1
    row["updated_at"] = data["updated_at"]
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(
                f"{SUPABASE_URL}/rest/v1/{TABLE}",
                params={"on_conflict": "id"},
                headers=_headers({"Prefer": "resolution=merge-duplicates,return=minimal"}),
                json=row,
            )
        if r.status_code in (200, 201, 204):
            _cache.update(status="ok", error="")
            return True, ""
        if r.status_code == 404 or "PGRST205" in r.text:
            _cache.update(status="missing_table", error="Table app_config not found")
            return False, "Table app_config not found - run the setup SQL first"
        return False, f"{r.status_code}: {r.text[:200]}"
    except Exception as exc:
        return False, str(exc)[:200]


# =====================================================================
#  Auth (signed cookie - survives restarts, no server-side session list)
# =====================================================================
def _sign(payload: str) -> str:
    return hmac.new(SESSION_SECRET, payload.encode(), hashlib.sha256).hexdigest()


def make_token() -> str:
    exp = str(int(time.time()) + SESSION_DAYS * 86400)
    return f"{exp}.{_sign(exp)}"


def is_authed(request: Request) -> bool:
    token = request.cookies.get("session", "")
    try:
        exp, sig = token.split(".", 1)
        return hmac.compare_digest(sig, _sign(exp)) and int(exp) > time.time()
    except Exception:
        return False


# =====================================================================
#  Public API (used by the mobile app) - format unchanged
# =====================================================================
@app.get("/api/config")
async def api_config():
    c = await get_config()
    return {
        "app_name": c["app_name"],
        "app_subtitle": c["app_subtitle"],
        "base_url": c["base_url"],
        "api_key_label": f"{c['app_name']} {c['api_key_label']}",
        "telegram_url": c["telegram_url"],
        "telegram_label": c["telegram_label"],
        "notice_message": c["notice_message"],
        "app_lock": c["app_lock"],
        "splash_text": c["splash_text"],
        "splash_bouncing": c["splash_bouncing"],
        "logo_url": c["logo_url"],
        "updated_at": c["updated_at"],
    }


@app.get("/api/health")
async def health():
    return {"status": "ok", "supabase": _cache["status"], "time": datetime.now(timezone.utc).isoformat()}


# =====================================================================
#  Admin pages
# =====================================================================
env = Environment(autoescape=True)


def page(template: str, **ctx) -> HTMLResponse:
    return HTMLResponse(env.from_string(template).render(css=BASE_CSS, **ctx))


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if is_authed(request):
        return RedirectResponse("/", status_code=303)
    return page(LOGIN_HTML, error="")


@app.post("/login")
async def login(username: str = Form(...), password: str = Form(...)):
    ok = hmac.compare_digest(username, ADMIN_USER) and hmac.compare_digest(password, ADMIN_PASS)
    if not ok:
        return page(LOGIN_HTML, error="Wrong username or password.")
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie("session", make_token(), httponly=True, samesite="lax", max_age=SESSION_DAYS * 86400)
    return resp


@app.get("/logout")
async def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie("session")
    return resp


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request, saved: str = "", err: str = ""):
    if not is_authed(request):
        return RedirectResponse("/login", status_code=303)
    c = await get_config(force=True)
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("x-forwarded-host", request.headers.get("host", ""))
    return page(
        DASH_HTML,
        c=c,
        saved=saved,
        err=err,
        status=_cache["status"],
        status_error=_cache["error"],
        setup_sql=SETUP_SQL,
        endpoint=f"{proto}://{host}/api/config",
        weak_password=(ADMIN_PASS == "admin123"),
        supabase_host=SUPABASE_URL.replace("https://", ""),
    )


@app.post("/save")
async def save_config(
    request: Request,
    app_name: str = Form(...),
    app_subtitle: str = Form(""),
    base_url: str = Form(...),
    api_key_label: str = Form("API Key"),
    telegram_url: str = Form(""),
    telegram_label: str = Form("Official Channel"),
    notice_message: str = Form(""),
    splash_text: str = Form("Loading..."),
    logo_url: str = Form(""),
    app_lock: Optional[str] = Form(None),
    splash_bouncing: Optional[str] = Form(None),
):
    if not is_authed(request):
        return RedirectResponse("/login", status_code=303)

    base_url = base_url.strip().rstrip("/")
    if not base_url.startswith(("http://", "https://")):
        return RedirectResponse("/?err=" + quote("Base URL must start with http:// or https://"), status_code=303)

    data = {
        "app_name": app_name.strip() or DEFAULTS["app_name"],
        "app_subtitle": app_subtitle.strip(),
        "base_url": base_url,
        "api_key_label": api_key_label.strip() or "API Key",
        "telegram_url": telegram_url.strip(),
        "telegram_label": telegram_label.strip(),
        "notice_message": notice_message.strip(),
        "splash_text": splash_text.strip(),
        "logo_url": logo_url.strip(),
        "app_lock": app_lock == "on",
        "splash_bouncing": splash_bouncing == "on",
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    _cache["data"] = data
    _cache["at"] = time.time()

    ok, msg = await sb_save(data)
    if ok:
        return RedirectResponse("/?saved=1", status_code=303)
    return RedirectResponse("/?saved=local&err=" + quote(msg), status_code=303)


# =====================================================================
#  Design
# =====================================================================
BASE_CSS = """
:root{
  --bg:#0c1322; --panel:#131c32; --panel-2:#192544; --line:#25324f;
  --text:#e8edf8; --muted:#8e9bb8; --accent:#36b4ff; --accent-ink:#031f33;
  --ok:#47dea0; --warn:#ffb84d; --bad:#ff6b7b;
  --font:'Manrope','Hind Siliguri',system-ui,-apple-system,'Segoe UI',sans-serif;
}
*{box-sizing:border-box}
html{color-scheme:dark}
body{margin:0;background:var(--bg);color:var(--text);font-family:var(--font);font-size:15px;line-height:1.55;
  background-image:radial-gradient(900px 420px at 85% -10%,rgba(54,180,255,.10),transparent 60%)}
a{color:var(--accent)}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
button,input,textarea{font:inherit;color:inherit}
.sr{position:absolute;left:-9999px}

/* ---------- header ---------- */
.top{display:flex;align-items:center;gap:14px;padding:16px clamp(16px,4vw,40px);border-bottom:1px solid var(--line);
  position:sticky;top:0;background:rgba(12,19,34,.88);backdrop-filter:blur(10px);z-index:20}
.mark{width:36px;height:36px;border-radius:11px;background:var(--accent);color:var(--accent-ink);display:grid;place-items:center;font-weight:800;font-size:18px}
.top h1{font-size:16px;margin:0;font-weight:700;letter-spacing:-.01em}
.top small{color:var(--muted);display:block;font-size:12.5px;margin-top:-2px}
.spacer{flex:1}
.pill{display:inline-flex;align-items:center;gap:8px;padding:6px 12px;border-radius:999px;border:1px solid var(--line);font-size:13px;color:var(--muted);background:var(--panel)}
.dot{width:8px;height:8px;border-radius:50%;background:var(--muted)}
.pill.ok .dot{background:var(--ok)} .pill.warn .dot{background:var(--warn)} .pill.bad .dot{background:var(--bad)}
.btn{border:1px solid var(--line);background:var(--panel);padding:8px 14px;border-radius:10px;cursor:pointer;text-decoration:none;color:var(--text);font-weight:600;font-size:14px}
.btn:hover{border-color:#3a4c75}
.btn.primary{background:var(--accent);border-color:var(--accent);color:var(--accent-ink)}
.btn.primary:hover{filter:brightness(1.08)}

/* ---------- layout ---------- */
.wrap{max-width:1180px;margin:0 auto;padding:28px clamp(16px,4vw,40px) 120px;display:grid;gap:28px;grid-template-columns:minmax(0,1fr)}
@media(min-width:1000px){.wrap{grid-template-columns:minmax(0,1fr) 340px}}
.stack{display:grid;gap:22px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:18px;padding:22px}
.card h2{margin:0 0 2px;font-size:17px;letter-spacing:-.01em}
.card .hint{margin:0 0 18px;color:var(--muted);font-size:13.5px}
.grid2{display:grid;gap:16px;grid-template-columns:1fr}
@media(min-width:640px){.grid2{grid-template-columns:1fr 1fr}}
.field label{display:block;font-weight:600;font-size:13.5px;margin-bottom:6px}
.field .sub{color:var(--muted);font-size:12.5px;margin-top:5px}
.field.full{grid-column:1/-1}
input[type=text],input[type=url],input[type=password],textarea{width:100%;background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:10px 12px}
input::placeholder,textarea::placeholder{color:#5d6a89}
input:focus,textarea:focus{outline:none;border-color:var(--accent);box-shadow:0 0 0 3px rgba(54,180,255,.18)}
textarea{min-height:84px;resize:vertical}

/* switch rows */
.switch{display:flex;align-items:center;justify-content:space-between;gap:16px;padding:14px 16px;border:1px solid var(--line);border-radius:12px;background:var(--bg)}
.switch b{display:block;font-size:14px} .switch span{color:var(--muted);font-size:12.5px}
.tg{position:relative;width:46px;height:26px;flex:none}
.tg input{position:absolute;inset:0;opacity:0;cursor:pointer;z-index:2;margin:0}
.tg i{position:absolute;inset:0;border-radius:99px;background:#2a3858;transition:background .2s}
.tg i::after{content:"";position:absolute;top:3px;left:3px;width:20px;height:20px;border-radius:50%;background:#fff;transition:transform .2s}
.tg input:checked+i{background:var(--accent)} .tg input:checked+i::after{transform:translateX(20px)}
.tg input:focus-visible+i{outline:2px solid var(--accent);outline-offset:3px}
.tg.danger input:checked+i{background:var(--bad)}
.switches{display:grid;gap:12px;margin-top:16px}

/* alerts */
.alert{border-radius:12px;padding:12px 16px;font-size:14px;border:1px solid var(--line);background:var(--panel-2)}
.alert.ok{border-color:rgba(71,222,160,.4);background:rgba(71,222,160,.08)}
.alert.warn{border-color:rgba(255,184,77,.45);background:rgba(255,184,77,.08)}
.alert.bad{border-color:rgba(255,107,123,.45);background:rgba(255,107,123,.08)}
.alert b{display:block;margin-bottom:2px}
pre{margin:10px 0 0;background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:12px;overflow:auto;font-size:12.5px;line-height:1.5;max-height:260px}
code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}

/* save bar */
.savebar{position:fixed;left:0;right:0;bottom:0;z-index:30;background:rgba(12,19,34,.94);backdrop-filter:blur(10px);border-top:1px solid var(--line);
  padding:12px clamp(16px,4vw,40px);display:flex;align-items:center;gap:14px;justify-content:flex-end}
.savebar .state{color:var(--muted);font-size:13.5px;margin-right:auto}
.savebar .state.dirty{color:var(--warn)}

/* ---------- phone preview ---------- */
.side{display:grid;gap:22px;align-content:start}
@media(min-width:1000px){.side{position:sticky;top:88px;align-self:start}}
.seg{display:inline-grid;grid-auto-flow:column;gap:4px;background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:4px;justify-self:center}
.seg button{border:0;background:none;padding:6px 16px;border-radius:8px;cursor:pointer;color:var(--muted);font-weight:600;font-size:13.5px}
.seg button[aria-pressed=true]{background:var(--panel-2);color:var(--text)}
.phone{width:262px;height:520px;margin:0 auto;border-radius:38px;border:8px solid #0a0f1c;background:#070b15;box-shadow:0 0 0 1.5px #2b3a5c,0 30px 60px -20px rgba(0,0,0,.7);overflow:hidden;position:relative}
.phone::before{content:"";position:absolute;top:8px;left:50%;transform:translateX(-50%);width:70px;height:18px;border-radius:12px;background:#000;z-index:3}
.scr{position:absolute;inset:0;padding:48px 18px 20px;display:none;flex-direction:column;background:linear-gradient(170deg,#101a31,#0a1020)}
.scr.on{display:flex}
.logo{width:76px;height:76px;border-radius:22px;background:var(--accent);color:var(--accent-ink);display:grid;place-items:center;font-weight:800;font-size:34px;overflow:hidden}
.logo img{width:100%;height:100%;object-fit:cover}
.splash{align-items:center;justify-content:center;text-align:center;gap:6px}
.splash h3{margin:14px 0 0;font-size:22px;letter-spacing:-.02em}
.splash p{margin:0;color:var(--muted);font-size:13px}
.loading{margin-top:36px;color:var(--muted);font-size:12.5px;display:flex;align-items:center;gap:8px}
.dots{display:inline-flex;gap:4px}
.dots s{width:6px;height:6px;border-radius:50%;background:var(--accent);display:block}
.bounce s{animation:bn .9s infinite ease-in-out}
.bounce s:nth-child(2){animation-delay:.15s}.bounce s:nth-child(3){animation-delay:.3s}
@keyframes bn{0%,80%,100%{transform:translateY(0)}40%{transform:translateY(-6px)}}
@media(prefers-reduced-motion:reduce){.bounce s{animation:none}}
.home h3{margin:0;font-size:18px;letter-spacing:-.01em} .home .s{color:var(--muted);font-size:12.5px;margin-bottom:16px}
.notice{background:rgba(54,180,255,.10);border:1px solid rgba(54,180,255,.3);border-radius:12px;padding:10px 12px;font-size:12.5px;margin-bottom:16px}
.fake{border:1px solid var(--line);border-radius:10px;padding:9px 11px;font-size:12.5px;color:var(--muted);background:rgba(255,255,255,.03)}
.fl{font-size:12px;font-weight:600;margin-bottom:5px}
.tgbtn{margin-top:auto;background:var(--accent);color:var(--accent-ink);text-align:center;font-weight:700;font-size:13px;padding:11px;border-radius:12px}
.lock{position:absolute;inset:0;background:rgba(7,11,21,.92);display:none;flex-direction:column;align-items:center;justify-content:center;text-align:center;gap:8px;padding:30px;z-index:2}
.lock.on{display:flex} .lock b{font-size:17px} .lock span{color:var(--muted);font-size:12.5px}

.ep{display:flex;gap:8px;align-items:center}
.ep code{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:9px 11px;font-size:12.5px}

/* login */
.center{min-height:100vh;display:grid;place-items:center;padding:20px}
.login{width:100%;max-width:380px}
.login .mark{width:48px;height:48px;font-size:24px;border-radius:14px;margin-bottom:18px}
.login h1{margin:0 0 4px;font-size:24px;letter-spacing:-.02em}
.login p{margin:0 0 22px;color:var(--muted)}
.login .field{margin-bottom:14px}
.login .btn{width:100%;padding:12px;margin-top:6px}
"""

HEAD = """<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Manrope:wght@400;500;600;700;800&display=swap" rel="stylesheet">
<style>{{ css|safe }}</style>"""

LOGIN_HTML = """<!doctype html><html lang="en"><head><title>Sign in · Control Hub</title>""" + HEAD + """</head>
<body><div class="center"><form class="card login" method="post" action="/login">
  <div class="mark">T</div>
  <h1>Control Hub</h1>
  <p>Sign in to manage your app.</p>
  {% if error %}<div class="alert bad" style="margin-bottom:14px">{{ error }}</div>{% endif %}
  <div class="field"><label for="u">Username</label><input id="u" name="username" type="text" autocomplete="username" required autofocus></div>
  <div class="field"><label for="p">Password</label><input id="p" name="password" type="password" autocomplete="current-password" required></div>
  <button class="btn primary" type="submit">Sign in</button>
</form></div></body></html>"""

DASH_HTML = """<!doctype html><html lang="en"><head><title>{{ c.app_name }} · Control Hub</title>""" + HEAD + """</head>
<body>
<header class="top">
  <div class="mark">{{ (c.app_name or 'T')[:1]|upper }}</div>
  <div><h1>{{ c.app_name }}</h1><small>{{ c.app_subtitle }}</small></div>
  <div class="spacer"></div>
  {% if status == 'ok' %}<span class="pill ok"><i class="dot"></i>Supabase connected</span>
  {% elif status == 'missing_table' %}<span class="pill warn"><i class="dot"></i>Table missing</span>
  {% elif status == 'disabled' %}<span class="pill warn"><i class="dot"></i>Supabase key not set</span>
  {% else %}<span class="pill bad"><i class="dot"></i>Supabase error</span>{% endif %}
  <a class="btn" href="/logout">Sign out</a>
</header>

<form id="cfg" method="post" action="/save">
<main class="wrap">
  <div class="stack">

    {% if saved == '1' %}<div class="alert ok"><b>Saved</b>Your changes are stored in Supabase and live in the app.</div>{% endif %}
    {% if saved == 'local' %}<div class="alert warn"><b>Saved here, but not to Supabase</b>{{ err }}. The app still gets the new values until this server restarts.</div>
    {% elif err %}<div class="alert bad"><b>Couldn't save</b>{{ err }}</div>{% endif %}
    {% if weak_password %}<div class="alert warn"><b>Change the default password</b>Set ADMIN_USER and ADMIN_PASS in your hosting environment variables.</div>{% endif %}

    {% if status == 'missing_table' %}
    <section class="card">
      <h2>Create the Supabase table</h2>
      <p class="hint">Open Supabase → SQL Editor → paste this → Run. Then reload this page.</p>
      <button type="button" class="btn" data-copy="sql">Copy SQL</button>
      <pre><code id="sql">{{ setup_sql }}</code></pre>
    </section>
    {% elif status == 'disabled' %}
    <section class="card">
      <h2>Connect Supabase</h2>
      <p class="hint">Add an environment variable named <code>SUPABASE_KEY</code> with your Supabase secret key, then redeploy. Settings are kept in memory until then.</p>
    </section>
    {% elif status == 'error' %}
    <section class="card">
      <h2>Supabase isn't responding</h2>
      <p class="hint">Check SUPABASE_URL and SUPABASE_KEY. Details: {{ status_error }}</p>
    </section>
    {% endif %}

    <section class="card">
      <h2>Identity</h2>
      <p class="hint">How the app introduces itself.</p>
      <div class="grid2">
        <div class="field"><label for="app_name">App name</label><input id="app_name" name="app_name" type="text" value="{{ c.app_name }}" required></div>
        <div class="field"><label for="app_subtitle">Subtitle</label><input id="app_subtitle" name="app_subtitle" type="text" value="{{ c.app_subtitle }}"></div>
        <div class="field full"><label for="logo_url">Logo image URL</label><input id="logo_url" name="logo_url" type="url" value="{{ c.logo_url }}" placeholder="https://…/logo.png"><div class="sub">Leave empty to show the first letter of the app name.</div></div>
      </div>
    </section>

    <section class="card">
      <h2>Connection</h2>
      <p class="hint">Where the app sends its requests.</p>
      <div class="grid2">
        <div class="field full"><label for="base_url">Base URL</label><input id="base_url" name="base_url" type="url" value="{{ c.base_url }}" required></div>
        <div class="field full"><label for="api_key_label">API key label</label><input id="api_key_label" name="api_key_label" type="text" value="{{ c.api_key_label }}"><div class="sub">The app shows this as “<span id="lblpreview"></span>”.</div></div>
      </div>
    </section>

    <section class="card">
      <h2>Telegram</h2>
      <p class="hint">The button users tap to reach you.</p>
      <div class="grid2">
        <div class="field"><label for="telegram_label">Button text</label><input id="telegram_label" name="telegram_label" type="text" value="{{ c.telegram_label }}"></div>
        <div class="field"><label for="telegram_url">Channel link</label><input id="telegram_url" name="telegram_url" type="url" value="{{ c.telegram_url }}" placeholder="https://t.me/yourchannel"></div>
      </div>
    </section>

    <section class="card">
      <h2>Messages and startup</h2>
      <p class="hint">What users read when they open the app.</p>
      <div class="grid2">
        <div class="field full"><label for="notice_message">Notice message</label><textarea id="notice_message" name="notice_message">{{ c.notice_message }}</textarea></div>
        <div class="field full"><label for="splash_text">Splash screen text</label><input id="splash_text" name="splash_text" type="text" value="{{ c.splash_text }}"></div>
      </div>
      <div class="switches">
        <div class="switch"><div><b>Bouncing dots on splash</b><span>Animates the loading indicator.</span></div>
          <label class="tg"><span class="sr">Bouncing dots</span><input type="checkbox" name="splash_bouncing" {% if c.splash_bouncing %}checked{% endif %}><i></i></label></div>
        <div class="switch"><div><b>Lock the app</b><span>Users see a locked screen until you turn this off.</span></div>
          <label class="tg danger"><span class="sr">Lock the app</span><input type="checkbox" name="app_lock" {% if c.app_lock %}checked{% endif %}><i></i></label></div>
      </div>
    </section>
  </div>

  <aside class="side">
    <div class="seg" role="group" aria-label="Preview screen">
      <button type="button" data-screen="splash" aria-pressed="true">Splash</button>
      <button type="button" data-screen="home" aria-pressed="false">Home</button>
    </div>

    <div class="phone" aria-label="Live preview of the app">
      <div class="scr splash on" id="s-splash">
        <div class="logo" id="pv-logo"></div>
        <h3 id="pv-name"></h3><p id="pv-sub"></p>
        <div class="loading"><span class="dots" id="pv-dots"><s></s><s></s><s></s></span><span id="pv-splash"></span></div>
      </div>
      <div class="scr home" id="s-home">
        <h3 id="pv-name2"></h3><div class="s" id="pv-sub2"></div>
        <div class="notice" id="pv-notice"></div>
        <div class="fl" id="pv-key"></div><div class="fake">••••••••••••</div>
        <div class="tgbtn" id="pv-tg"></div>
      </div>
      <div class="lock" id="pv-lock2"><b>App locked</b><span>Please check back later.</span></div>
    </div>

    <section class="card">
      <h2 style="font-size:15px">App endpoint</h2>
      <p class="hint" style="margin-bottom:12px">The app reads its settings from here.</p>
      <div class="ep"><code id="ep">{{ endpoint }}</code><button type="button" class="btn" data-copy="ep">Copy</button></div>
      <p class="hint" style="margin:12px 0 0">Stored in {{ supabase_host }}</p>
    </section>
  </aside>
</main>

<div class="savebar">
  <span class="state" id="state">All changes saved</span>
  <button class="btn primary" type="submit">Save changes</button>
</div>
</form>

<script>
const f = document.getElementById('cfg');
const $ = id => document.getElementById(id);
const v = n => f.elements[n].type === 'checkbox' ? f.elements[n].checked : f.elements[n].value;
let screen = 'splash';

function render(){
  const name = v('app_name') || 'App';
  $('pv-name').textContent = name; $('pv-name2').textContent = name;
  $('pv-sub').textContent = v('app_subtitle'); $('pv-sub2').textContent = v('app_subtitle');
  $('pv-splash').textContent = v('splash_text');
  $('pv-notice').textContent = v('notice_message'); $('pv-notice').style.display = v('notice_message') ? '' : 'none';
  const label = name + ' ' + (v('api_key_label') || 'API Key');
  $('pv-key').textContent = label; $('lblpreview').textContent = label;
  $('pv-tg').textContent = v('telegram_label') || 'Telegram';
  $('pv-dots').className = 'dots' + (v('splash_bouncing') ? ' bounce' : '');
  $('pv-lock2').classList.toggle('on', v('app_lock'));
  const logo = $('pv-logo'); logo.textContent = '';
  const url = v('logo_url').trim();
  if (url) { const img = new Image(); img.alt = ''; img.src = url; img.onerror = () => { logo.textContent = name.charAt(0).toUpperCase(); }; logo.appendChild(img); }
  else logo.textContent = name.charAt(0).toUpperCase();
}
function showScreen(s){
  screen = s;
  $('s-splash').classList.toggle('on', s === 'splash');
  $('s-home').classList.toggle('on', s === 'home');
  document.querySelectorAll('.seg button').forEach(b => b.setAttribute('aria-pressed', b.dataset.screen === s));
}
document.querySelectorAll('.seg button').forEach(b => b.addEventListener('click', () => showScreen(b.dataset.screen)));
document.querySelectorAll('[data-copy]').forEach(b => b.addEventListener('click', async () => {
  const t = $(b.dataset.copy).textContent;
  try { await navigator.clipboard.writeText(t); const o = b.textContent; b.textContent = 'Copied'; setTimeout(() => b.textContent = o, 1500); } catch(e){}
}));
f.addEventListener('input', () => { render(); $('state').textContent = 'You have unsaved changes'; $('state').classList.add('dirty'); });
f.addEventListener('submit', () => { window.onbeforeunload = null; });
render();
</script>
</body></html>"""

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
