import functools
import math
import os
import re
import secrets
import string
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import requests
from flask import (Flask, Response, abort, flash, g, get_flashed_messages,
                   jsonify, redirect, render_template_string, request, session,
                   url_for)
from werkzeug.security import check_password_hash, generate_password_hash

SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
SUPABASE_KEY = os.environ["SUPABASE_SERVICE_KEY"]      # service_role key (গোপন)
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.environ["ADMIN_PASSWORD"]
SITE_API_SECRET = os.environ.get("SITE_API_SECRET", "")
CONTACT_ADMIN_URL = os.environ.get("CONTACT_ADMIN_URL", "")   # যেমন https://t.me/yourname
CREDITS_PER_DAY = int(os.environ.get("CREDITS_PER_DAY", "2"))

app = Flask(__name__)
app.secret_key = os.environ["FLASK_SECRET"]
app.jinja_env.globals["rid"] = lambda: secrets.token_hex(12)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=os.environ.get("INSECURE_COOKIES") != "1")


# ---------- Supabase helper ----------
def sb(method, table, params=None, body=None, upsert=False):
    headers = {
        "apikey": SUPABASE_KEY,
        "Content-Type": "application/json",
        "Prefer": "return=representation"
        + (",resolution=merge-duplicates" if upsert else ""),
    }
    if not SUPABASE_KEY.startswith("sb_"):   # পুরনো JWT service_role key হলেই শুধু Bearer লাগে
        headers["Authorization"] = f"Bearer {SUPABASE_KEY}"
    r = requests.request(method, f"{SUPABASE_URL}/rest/v1/{table}",
                         headers=headers, params=params, json=body, timeout=15)
    r.raise_for_status()
    return r.json() if r.text else []


def now():
    return datetime.now(timezone.utc)


def parse(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00")) if ts else None


def gen_key():
    chars = string.ascii_uppercase + string.digits
    return "-".join("".join(secrets.choice(chars) for _ in range(4)) for _ in range(4))


def make_keys(count, hours, note="", reseller_id=None):
    rows = [{"key": gen_key(), "duration_hours": hours, "note": note,
             "reseller_id": reseller_id} for _ in range(count)]
    return sb("POST", "licenses", body=rows)


def get_command():
    rows = sb("GET", "settings", params={"key": "eq.main_command"})
    return rows[0]["value"] if rows else ""


# ---------- Public API (Termux loader) ----------
def log_use(lic, device, ip, result):
    try:
        sb("POST", "key_logs", body={"license_id": lic["id"], "ip": ip,
                                     "device_id": device, "result": result})
    except Exception:
        pass  # লগ না হলেও ইউজারের কাজ আটকাবে না


@app.post("/api/verify")
def verify():
    data = request.get_json(silent=True) or {}
    key = (data.get("key") or "").strip().upper()
    device = (data.get("device_id") or "").strip()
    if not key or not device:
        return jsonify(ok=False, error="Key বা device পাওয়া যায়নি"), 400
    ip = client_ip()

    rows = sb("GET", "licenses", params={"key": f"eq.{key}"})
    if not rows:
        return jsonify(ok=False, error="ভুল key"), 404
    lic = rows[0]
    if lic["revoked"]:
        log_use(lic, device, ip, "revoked")
        return jsonify(ok=False, error="এই key বাতিল করা হয়েছে"), 403

    if not lic["device_id"]:
        exp = now() + timedelta(hours=lic["duration_hours"])
        upd = sb("PATCH", "licenses",
                 params={"id": f"eq.{lic['id']}", "device_id": "is.null"},
                 body={"device_id": device, "first_ip": ip,
                       "activated_at": now().isoformat(),
                       "expires_at": exp.isoformat()})
        if not upd:
            return jsonify(ok=False, error="আবার চেষ্টা করুন"), 409
        lic = upd[0]
    elif lic["device_id"] != device:
        log_use(lic, device, ip, "wrong_device")
        return jsonify(ok=False, error="এই key অন্য ডিভাইসে ব্যবহার হয়েছে"), 403

    if parse(lic["expires_at"]) < now():
        log_use(lic, device, ip, "expired")
        return jsonify(ok=False, error="Key-এর মেয়াদ শেষ"), 403

    cmd = get_command()
    if not cmd:
        return jsonify(ok=False, error="সার্ভারে মেইন কমান্ড সেট করা নেই"), 500

    try:
        sb("PATCH", "licenses", params={"id": f"eq.{lic['id']}"},
           body={"last_ip": ip, "last_seen_at": now().isoformat(),
                 "use_count": (lic.get("use_count") or 0) + 1})
    except Exception:
        pass
    log_use(lic, device, ip, "ok")
    return jsonify(ok=True, command=cmd,
                   expires_at=lic["expires_at"][:16].replace("T", " ") + " UTC")


@app.post("/api/create_key")
def api_create_key():
    if not SITE_API_SECRET or request.headers.get("X-API-Secret") != SITE_API_SECRET:
        return jsonify(error="unauthorized"), 401
    d = request.get_json(silent=True) or {}
    hours = int(d.get("days", 0)) * 24 + int(d.get("hours", 0))
    if hours <= 0:
        return jsonify(error="days/hours দিন"), 400
    keys = make_keys(min(int(d.get("count", 1)), 100), hours, d.get("note", ""))
    return jsonify(keys=[k["key"] for k in keys])


def base_url():
    """Railway প্রক্সির পেছনে Flask http দেখে; আসল ঠিকানা সবসময় https।"""
    host = request.host
    if host.startswith(("localhost", "127.")):
        return request.host_url.rstrip("/")
    return "https://" + host


@app.get("/loader.sh")
def loader():
    with open(os.path.join(os.path.dirname(__file__), "loader.sh")) as f:
        body = f.read().replace("__API_URL__", base_url() + "/api/verify")
    return Response(body, mimetype="text/plain")


# ---------- Auth ----------
FAILS = defaultdict(list)


def client_ip():
    """আসল ইউজারের IP। Railway প্রক্সির পেছনে চলে, তাই হেডার থেকে নেয়।"""
    return (request.headers.get("X-Real-Ip", "").strip()
            or request.headers.get("X-Forwarded-For", "").split(",")[-1].strip()
            or request.remote_addr or "?")


@app.get("/myip")
def myip():
    return Response(client_ip() + "\n", mimetype="text/plain")


def too_many(ip):
    t = time.time()
    FAILS[ip] = [x for x in FAILS[ip] if t - x < 600]
    return len(FAILS[ip]) >= 8


def login_required(role=None):
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            r = session.get("role")
            if not r:
                return redirect(url_for("login"))
            if role and r != role:
                abort(403)
            if r == "reseller":
                rows = sb("GET", "resellers", params={"id": f"eq.{session.get('rid')}"})
                if not rows or not rows[0]["active"]:
                    session.clear()
                    flash("আপনার অ্যাকাউন্ট বন্ধ করা হয়েছে")
                    return redirect(url_for("login"))
                g.reseller = rows[0]
            return fn(*a, **kw)
        return wrapper
    return deco


def key_cost(hours):
    """প্রতি key-র খরচ: প্রতিদিন CREDITS_PER_DAY credit (ঘন্টা হলে পুরো দিন ধরা হয়)।"""
    return math.ceil(hours / 24) * CREDITS_PER_DAY


def once():
    """ডাবল ক্লিক/ডাবল সাবমিট ঠেকায়: প্রতিটা ফর্মের req_id মাত্র একবার চলতে পারে।
    ডেটাবেসে unique id বসিয়ে চেক করে, তাই একাধিক ওয়ার্কারেও কাজ করে।"""
    rid = request.form.get("req_id", "")
    if not re.fullmatch(r"[a-f0-9]{16,64}", rid):
        flash("ফর্মটা পুরনো হয়ে গেছে, পেজ রিফ্রেশ করে আবার চেষ্টা করুন")
        return False
    try:
        sb("POST", "used_requests", body={"id": rid})
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 409:
            flash("এই অনুরোধ আগেই সম্পন্ন হয়েছে (ডাবল ক্লিক ঠেকানো হয়েছে), কিছু কাটা হয়নি")
        else:
            flash("সিস্টেম এরর: Supabase-এ schema.sql আবার রান করুন")
        return False
    if secrets.randbelow(50) == 0:
        try:
            sb("DELETE", "used_requests",
               params={"created_at": "lt." + (now() - timedelta(days=1)).isoformat()})
        except Exception:
            pass
    return True


# ---------- UI (Claymorphism) ----------
CSS = r"""
:root{--ink:#2d3250;--mut:#7d83a3;--card:#f0f2fb;--pri:#7c6cf0;--pri2:#a395ff;--ok:#27b886;--bad:#ee5f74;
--out:9px 9px 22px rgba(152,162,204,.5),-8px -8px 20px rgba(255,255,255,.95);
--in:inset 5px 5px 11px rgba(152,162,204,.38),inset -5px -5px 11px rgba(255,255,255,.95)}
*{box-sizing:border-box}
body{margin:0;color:var(--ink);font-family:system-ui,-apple-system,"Segoe UI",Roboto,"Noto Sans Bengali",sans-serif;
background:radial-gradient(circle at 8% 0%,#f6e8ff 0,transparent 45%),radial-gradient(circle at 100% 20%,#d9f1ff 0,transparent 45%),#e9ecf8;min-height:100vh}
.wrap{max-width:1100px;margin:0 auto;padding:16px 14px 70px}
.top{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;margin-bottom:18px}
h1{margin:0;font-size:24px}.sub{color:var(--mut);font-size:13px;margin-top:4px}
.corner{display:flex;gap:10px;align-items:center;flex-wrap:wrap;justify-content:flex-end}
.card{background:var(--card);border-radius:28px;padding:18px;margin-bottom:18px;
box-shadow:var(--out),inset 0 2px 1px rgba(255,255,255,.9),inset 0 -5px 10px rgba(152,162,204,.18)}
.card h3{margin:0 0 12px;font-size:16px}
.row{display:flex;gap:12px;flex-wrap:wrap;align-items:flex-end}
label{display:block;font-size:12px;font-weight:700;color:var(--mut);margin:0 0 6px 6px}
input,textarea{border:0;outline:0;border-radius:16px;padding:12px 14px;font-size:15px;color:var(--ink);background:#e9ecf8;box-shadow:var(--in);max-width:100%;font-family:inherit}
input:focus,textarea:focus{box-shadow:var(--in),0 0 0 3px rgba(124,108,240,.3)}
.btn{--sc:rgba(124,108,240,.4);display:inline-block;border:0;cursor:pointer;text-decoration:none;font-weight:800;font-size:14px;color:#fff;
padding:12px 20px;border-radius:18px;background:linear-gradient(145deg,var(--pri2),var(--pri));font-family:inherit;
box-shadow:6px 6px 14px var(--sc),-4px -4px 10px rgba(255,255,255,.95),inset 2px 2px 4px rgba(255,255,255,.4),inset -3px -3px 6px rgba(0,0,0,.14);
transition:transform .12s,box-shadow .12s}
.btn:hover{transform:translateY(-1px)}
.btn:active{transform:translateY(1px);box-shadow:inset 4px 4px 9px rgba(0,0,0,.25),inset -3px -3px 6px rgba(255,255,255,.2)}
.btn[disabled]{opacity:.55;cursor:not-allowed;transform:none}
.btn.gray{--sc:rgba(152,162,204,.55);color:var(--ink);background:linear-gradient(145deg,#f9faff,#dfe3f4)}
.btn.red{--sc:rgba(238,95,116,.4);background:linear-gradient(145deg,#ff9aa9,var(--bad))}
.btn.pink{--sc:rgba(255,122,165,.45);background:linear-gradient(145deg,#ffb4cb,#ff7aa5)}
.btn.green{--sc:rgba(39,184,134,.4);background:linear-gradient(145deg,#6fe0b8,var(--ok))}
.btn.mini{padding:7px 12px;font-size:12px;border-radius:14px}
.klist{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:16px}
.kc{background:var(--card);border-radius:24px;padding:14px;box-shadow:var(--out),inset 0 2px 1px rgba(255,255,255,.9)}
.kc-h{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:10px}
.kcode{font-family:ui-monospace,Menlo,monospace;font-weight:800;font-size:14px;background:#e9ecf8;border-radius:12px;padding:6px 10px;box-shadow:var(--in)}
.meta{display:grid;grid-template-columns:1fr 1fr;gap:8px 12px;font-size:12px;color:var(--mut);margin-bottom:12px}
.meta b{color:var(--ink);display:block;font-size:13px;word-break:break-all}
.acts{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
form.i{display:inline-flex;gap:6px;align-items:center;margin:0}
.badge{border-radius:999px;padding:4px 11px;font-size:11.5px;font-weight:800;margin-left:auto}
.s-active{background:#d6f6e9;color:#12805a}.s-unused{background:#fdeccc;color:#a06310}
.s-expired,.s-revoked,.s-off{background:#ffdce2;color:#b3263d}
.msg{background:#e4f6ee;color:#14704f;font-weight:700}
.keys{font-family:ui-monospace,Menlo,monospace;background:#e9ecf8;border-radius:16px;box-shadow:var(--in);padding:12px;white-space:pre-wrap;word-break:break-all;margin:10px 0;font-weight:800}
.credit{font-size:32px;font-weight:900}.credit small{font-size:14px;color:var(--mut);font-weight:700}
.est{font-weight:900;color:var(--pri)}
code.cmd{display:block;background:#e9ecf8;border-radius:16px;box-shadow:var(--in);padding:12px;word-break:break-all;font-weight:700;margin-bottom:10px}
a.back{color:var(--mut);text-decoration:none;font-weight:700}
table.lg{width:100%;border-collapse:collapse;font-size:13px}table.lg td,table.lg th{padding:8px 6px;text-align:left;border-top:1px solid #dde1f1}
"""

JS = r"""
async function copyText(t){
  try{await navigator.clipboard.writeText(t);return true}catch(e){
    try{const a=document.createElement('textarea');a.value=t;a.style.cssText='position:fixed;opacity:0';
        document.body.appendChild(a);a.select();const ok=document.execCommand('copy');a.remove();return ok}catch(e2){return false}}
}
document.addEventListener('click',async e=>{
  const b=e.target.closest('[data-copy],[data-copy-target]'); if(!b) return;
  const t=b.dataset.copyTarget?document.querySelector(b.dataset.copyTarget).textContent.trim():b.dataset.copy;
  const ok=await copyText(t); const o=b.textContent; b.textContent=ok?'✅ কপি':'❌'; setTimeout(()=>b.textContent=o,1300);
});
const kt=document.getElementById('keytext');
if(kt){copyText(kt.textContent.trim()).then(ok=>{document.getElementById('copystat').textContent=ok?'📋 অটো কপি হয়েছে':'অটো কপি হয়নি, নিচের বোতাম চাপুন'})}
/* ডাবল ক্লিক বন্ধ: একবার সাবমিট হলে ফর্ম লক */
document.querySelectorAll('form').forEach(f=>f.addEventListener('submit',e=>{
  if(e.defaultPrevented) return;
  if(f.dataset.busy){e.preventDefault();return}
  f.dataset.busy='1';
  const sb=e.submitter; if(sb){sb.dataset.old=sb.textContent;sb.textContent='⏳ অপেক্ষা করুন…'}
  setTimeout(()=>f.querySelectorAll('button').forEach(b=>b.disabled=true),0);
}));
window.addEventListener('pageshow',e=>{if(e.persisted){document.querySelectorAll('form').forEach(f=>{
  delete f.dataset.busy;f.querySelectorAll('button').forEach(b=>{b.disabled=false;if(b.dataset.old)b.textContent=b.dataset.old})})}});
const gf=document.getElementById('genform'), est=document.getElementById('est');
if(gf&&est){const upd=()=>{const h=(+gf.days.value||0)*24+(+gf.hours.value||0);const c=Math.max(1,+gf.count.value||1);
  est.textContent=h>0?Math.ceil(h/24)*__PER_DAY__*c:0};gf.addEventListener('input',upd);upd()}
""".replace("__PER_DAY__", str(CREDITS_PER_DAY))

LOGIN = """<!doctype html><html lang=bn><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>Login</title>
<style>{{css|safe}}</style><body style="display:grid;place-items:center;min-height:100vh">
<form method=post class=card style="width:min(340px,92vw);margin:0">
<h1 style="font-size:26px;margin-bottom:4px">🔑 Login</h1><div class=sub style="margin-bottom:16px">Key Dashboard</div>
{% for m in get_flashed_messages() %}<div class="card msg" style="background:#ffdce2;color:#b3263d;padding:10px 14px;border-radius:18px">{{m}}</div>{% endfor %}
<label>Username</label><input name=username autocomplete=username required style="width:100%;margin-bottom:12px">
<label>Password</label><input type=password name=password autocomplete=current-password required style="width:100%;margin-bottom:16px">
<button class=btn style="width:100%">Login</button></form><script>{{js|safe}}</script>"""


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        ip = client_ip()
        if too_many(ip):
            flash("অনেকবার ভুল হয়েছে, ১০ মিনিট পরে চেষ্টা করুন")
            return render_template_string(LOGIN, css=CSS, js=JS), 429
        u = request.form.get("username", "").strip().lower()
        p = request.form.get("password", "")
        if u == ADMIN_USERNAME.lower() and secrets.compare_digest(p, ADMIN_PASSWORD):
            session.clear()
            session["role"] = "admin"
            return redirect(url_for("dashboard"))
        rows = sb("GET", "resellers", params={"username": f"eq.{u}"})
        if rows and rows[0]["active"] and check_password_hash(rows[0]["password_hash"], p):
            session.clear()
            session["role"] = "reseller"
            session["rid"] = rows[0]["id"]
            return redirect(url_for("dashboard"))
        FAILS[ip].append(time.time())
        flash("ইউজারনেম বা পাসওয়ার্ড ভুল")
    return render_template_string(LOGIN, css=CSS, js=JS)


@app.get("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


DASH = """<!doctype html><html lang=bn><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>Key Dashboard</title>
<style>{{css|safe}}</style></head><body><div class=wrap>

<div class=top>
 <div><h1>🔑 Key Dashboard</h1>
  <div class=sub>{% if role=='admin' %}👑 Admin{% else %}👤 {{me.username}}{% endif %}</div></div>
 <div class=corner>
  {% if role=='reseller' %}
   {% if contact %}<a class="btn pink" href="{{contact}}" target=_blank rel=noopener>💬 Contact Admin</a>
   {% else %}<span class="btn pink">💬 Contact Admin</span>{% endif %}
  {% endif %}
  <a class="btn gray" href="/logout">Logout</a>
 </div>
</div>

{% for m in get_flashed_messages() %}<div class="card msg">{{m}}</div>{% endfor %}

{% if new_keys %}
<div class="card msg" style="background:#dff6ec">
 <h3>✅ {{new_keys|length}}টা key তৈরি হয়েছে <small id=copystat style="font-weight:700"></small></h3>
 <div class=keys id=keytext>{{keys_text}}</div>
 <button type=button class="btn green" data-copy-target="#keytext">📋 সব কপি করুন</button>
</div>
{% endif %}

{% if role=='reseller' %}
<div class=card><div class=credit>💎 {{me.credits}} <small>credits</small></div>
<div class=sub>প্রতিদিন = {{per_day}} credit · ঘন্টা দিলেও পুরো দিন ধরা হবে</div></div>
{% endif %}

<div class=card><h3>➕ নতুন Key বানান</h3>
<form method=post action="/generate" id=genform class=row>
 <input type=hidden name=req_id value="{{rid()}}">
 <div><label>দিন</label><input type=number name=days value=0 min=0 style="width:88px"></div>
 <div><label>ঘন্টা</label><input type=number name=hours value=0 min=0 style="width:88px"></div>
 <div><label>কয়টা key</label><input type=number name=count value=1 min=1 max=100 style="width:100px"></div>
 <div><label>নোট (ক্রেতার নাম)</label><input name=note maxlength=100></div>
 <button class=btn>✨ Generate</button>
 {% if role=='reseller' %}<div class=sub style="margin:0 0 12px">খরচ: <span class=est id=est>0</span> credit</div>{% endif %}
</form></div>

{% if role=='admin' %}
<div class=card><h3>⚙️ মেইন কমান্ড <small style="color:var(--mut)">(সফল key দিলে ডিভাইসে এটা রান হবে)</small></h3>
<form method=post action="/set_command"><textarea name=command rows=3 style="width:100%;margin-bottom:10px">{{command}}</textarea>
<button class=btn>💾 Save to Supabase</button></form></div>

<div class=card><h3>👥 রিসেলার ({{resellers|length}})</h3>
<form method=post action="/reseller/add" class=row style="margin-bottom:16px">
 <input type=hidden name=req_id value="{{rid()}}">
 <div><label>Username</label><input name=username pattern="[a-z0-9_]{3,20}" required style="width:150px"></div>
 <div><label>Password</label><input name=password minlength=6 required style="width:150px"></div>
 <div><label>Credits</label><input type=number name=credits value=10 min=0 style="width:100px"></div>
 <button class=btn>+ রিসেলার যোগ</button></form>
<div class=klist>
{% for s in resellers %}
 <div class=kc>
  <div class=kc-h><b style="font-size:16px">{{s.username}}</b>
   <span class="badge {{'s-active' if s.active else 's-off'}}">{{'active' if s.active else 'বন্ধ'}}</span></div>
  <div class=meta><div>Credits<b>{{s.credits}}</b></div><div>Key সংখ্যা<b>{{counts.get(s.id,0)}}</b></div></div>
  <div class=acts>
   <form class=i method=post action="/reseller/{{s.id}}/credits"><input type=hidden name=req_id value="{{rid()}}">
    <input type=number name=amount value=10 style="width:80px;padদিন</label><br><input type=number name=days value=0 min=0 style="width:80px"></div>
 <div><label>ঘন্টা</label><br><input type=number name=hours value=0 min=0 style="width:80px"></div>
 <div><label>কয়টা key</label><br><input type=number name=count value=1 min=1 max=100 style="width:80px"></div>
 <div><label>নোট (ক্রেতার নাম)</label><br><input name=note></div>
 <button>Generate</button></form></div>

{% if role=='admin' %}
<div class=card><b>মেইন কমান্ড</b> <small style="color:#9aa">(সফল key দিলে ডিভাইসে এটা রান হবে)</small>
<form method=post action="/set_command"><textarea name=command rows=3 style="width:100%;margin:8px 0">{{command}}</textarea>
<button>Save to Supabase</button></form></div>

<div class="card tbl"><b>রিসেলার ({{resellers|length}})</b>
<form method=post action="/reseller/add" class=row style="margin:10px 0">
 <div><label>Username</label><br><input name=username pattern="[a-z0-9_]{3,20}" required></div>
 <div><label>Password</label><br><input name=password minlength=6 required></div>
 <div><label>Credits</label><br><input type=number name=credits value=10 min=0 style="width:90px"></div>
 <button>+ রিসেলার যোগ</button></form>
<table><tr><th>Username</th><th>Credits</th><th>Key সংখ্যা</th><th>স্ট্যাটাস</th><th>অ্যাকশন</th></tr>
{% for s in resellers %}<tr><td>{{s.username}}</td><td><b>{{s.credits}}</b></td><td>{{counts.get(s.id,0)}}</td>
<td class="{{'s-active' if s.active else 's-off'}}">{{'active' if s.active else 'বন্ধ'}}</td><td>
 <form class=i method=post action="/reseller/{{s.id}}/credits"><input type=number name=amount value=10 style="width:70px"><button>+ Credit</button></form>
 <form class=i method=post action="/reseller/{{s.id}}/password"><input name=password placeholder="নতুন পাসওয়ার্ড" minlength=6 style="width:120px" required><button class=g>Set</button></form>
 <form class=i method=post action="/reseller/{{s.id}}/toggle"><button class=g>{{'বন্ধ করুন' if s.active else 'চালু করুন'}}</button></form>
 <form class=i method=post action="/reseller/{{s.id}}/delete" onsubmit="return confirm('রিসেলার মুছবেন? তার key গুলো থেকে যাবে।')"><button class=r>✕</button></form>
</td></tr>{% endfor %}</table></div>

<div class=card><b>ইউজারের জন্য Termux কমান্ড</b><br><br>
<code>curl -s {{host}}/loader.sh | bash</code></div>
{% else %}
<div class=card><b>আপনার ইউজারদের Termux কমান্ড</b><br><br>
<code>curl -s {{host}}/loader.sh | bash</code></div>
<div class=card><b>পাসওয়ার্ড বদলান</b>
<form method=post action="/me/password" class=row>
 <div><label>নতুন পাসওয়ার্ড</label><br><input name=password minlength=6 required></div><button>Change</button></form></div>
{% endif %}

<div class="card tbl"><b>{{'সব' if role=='admin' else 'আপনার'}} Key ({{rows|length}})</b>
<table><tr><th>Key</th><th>নোট</th>{% if role=='admin' %}<th>কে বানিয়েছে</th>{% endif %}<th>মেয়াদ</th><th>ডিভাইস</th><th>শেষ হবে</th><th>IP · শেষ ব্যবহার</th><th>স্ট্যাটাস</th><th></th></tr>
{% for r in rows %}<tr>
<td><code>{{r.key}}</code></td><td>{{r.note or ''}}</td>
{% if role=='admin' %}<td>{{r.by}}</td>{% endif %}
<td>{{r.duration_hours//24}}d {{r.duration_hours%24}}h</td>
<td>{{(r.device_id or '—')[:8]}}</td>
<td>{{(r.expires_at or '—')[:16].replace('T',' ')}}</td>
<td>{{r.last_ip or '—'}}<br><small style="color:#9aa">{{(r.last_seen_at or '')[:16].replace('T',' ')}} · {{r.use_count or 0}}×</small></td>
<td class="s-{{r.status}}">{{r.status}}</td>
<td>
 <a href="/logs/{{r.id}}" style="color:#7fd;margin-right:6px">লগ</a>
 {% if r.revoked %}<form class=i method=post action="/act/{{r.id}}/unrevoke"><button class=g>Unrevoke</button></form>
 {% else %}<form class=i method=post action="/act/{{r.id}}/revoke"><button class=r>Revoke</button></form>{% endif %}
 {% if r.device_id %}<form class=i method=post action="/act/{{r.id}}/reset"><button class=g>Reset device</button></form>{% endif %}
 {% if role=='admin' %}<form class=i method=post action="/act/{{r.id}}/delete" onsubmit="return confirm('Delete?')"><button class=r>✕</button></form>{% endif %}
</td></tr>{% endfor %}</table></div>
</body></html>"""


@app.get("/")
@login_required()
def dashboard():
    role = session["role"]
    params = {"order": "created_at.desc"}
    if role == "reseller":
        params["reseller_id"] = f"eq.{g.reseller['id']}"
    rows = sb("GET", "licenses", params=params)
    resellers = (sb("GET", "resellers", params={"order": "created_at.desc"})
                 if role == "admin" else [])
    names = {s["id"]: s["username"] for s in resellers}
    counts = defaultdict(int)
    for r in rows:
        if r.get("reseller_id"):
            counts[r["reseller_id"]] += 1
        r["by"] = names.get(r.get("reseller_id"), "admin")
        if r["revoked"]:
            r["status"] = "revoked"
        elif not r["expires_at"]:
            r["status"] = "unused"
        elif parse(r["expires_at"]) < now():
            r["status"] = "expired"
        else:
            r["status"] = "active"
    return render_template_string(
        DASH, role=role, rows=rows, resellers=resellers, counts=counts,
        me=getattr(g, "reseller", None),
        command=get_command() if role == "admin" else "",
        host=request.host_url.rstrip("/"))


@app.post("/generate")
@login_required()
def generate():
    hours = int(request.form.get("days") or 0) * 24 + int(request.form.get("hours") or 0)
    count = max(1, min(int(request.form.get("count") or 1), 100))
    note = request.form.get("note", "")[:100]
    if hours <= 0:
        flash("দিন বা ঘন্টা দিন")
        return redirect(url_for("dashboard"))

    rid = None
    if session["role"] == "reseller":
        me = g.reseller
        rid = me["id"]
        if me["credits"] < count:
            flash(f"Credit কম। আছে {me['credits']}, লাগবে {count}")
            return redirect(url_for("dashboard"))
        # optimistic lock: credits বদলে গিয়ে থাকলে (একসাথে দুই রিকোয়েস্ট) কাটবে না
        upd = sb("PATCH", "resellers",
                 params={"id": f"eq.{rid}", "credits": f"eq.{me['credits']}"},
                 body={"credits": me["credits"] - count})
        if not upd:
            flash("আবার চেষ্টা করুন")
            return redirect(url_for("dashboard"))

    keys = make_keys(count, hours, note, rid)
    flash("তৈরি হয়েছে:\n" + "\n".join(k["key"] for k in keys))
    return redirect(url_for("dashboard"))


LOGS = """<!doctype html><html lang=bn><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>Key Logs</title>
<body style="font-family:sans-serif;max-width:900px;margin:20px auto;padding:0 12px;background:#0f1115;color:#e6e6e6">
<a href="/" style="color:#9aa">← ফিরে যান</a>
<h3>লগ: <code style="color:#7fd">{{lic.key}}</code></h3>
<p style="color:#9aa">প্রথম IP: {{lic.first_ip or '—'}} · শেষ IP: {{lic.last_ip or '—'}} · মোট ব্যবহার: {{lic.use_count or 0}}</p>
<table style="width:100%;border-collapse:collapse;font-size:13px">
<tr><th align=left>সময় (UTC)</th><th align=left>IP</th><th align=left>ডিভাইস</th><th align=left>ফলাফল</th></tr>
{% for l in logs %}<tr style="border-top:1px solid #2a2f3a"><td>{{l.created_at[:19].replace('T',' ')}}</td><td>{{l.ip}}</td>
<td>{{(l.device_id or '')[:8]}}</td><td style="color:{{'#4ade80' if l.result=='ok' else '#f87171'}}">{{l.result}}</td></tr>{% endfor %}
</table></body></html>"""


@app.get("/logs/<lid>")
@login_required()
def key_logs(lid):
    q = {"id": f"eq.{lid}"}
    if session["role"] == "reseller":
        q["reseller_id"] = f"eq.{g.reseller['id']}"
    rows = sb("GET", "licenses", params=q)
    if not rows:
        abort(404)
    logs = sb("GET", "key_logs", params={"license_id": f"eq.{lid}",
                                         "order": "created_at.desc", "limit": "100"})
    return render_template_string(LOGS, lic=rows[0], logs=logs)


@app.post("/act/<lid>/<action>")
@login_required()
def act(lid, action):
    q = {"id": f"eq.{lid}"}
    if session["role"] == "reseller":
        if action == "delete":
            abort(403)
        q["reseller_id"] = f"eq.{g.reseller['id']}"   # শুধু নিজের key
    if action == "revoke":
        sb("PATCH", "licenses", params=q, body={"revoked": True})
    elif action == "unrevoke":
        sb("PATCH", "licenses", params=q, body={"revoked": False})
    elif action == "reset":
        sb("PATCH", "licenses", params=q,
           body={"device_id": None, "activated_at": None, "expires_at": None})
    elif action == "delete":
        sb("DELETE", "licenses", params=q)
    return redirect(url_for("dashboard"))


@app.post("/me/password")
@login_required("reseller")
def my_password():
    p = request.form.get("password", "")
    if len(p) < 6:
        flash("পাসওয়ার্ড কমপক্ষে ৬ অক্ষর")
    else:
        sb("PATCH", "resellers", params={"id": f"eq.{g.reseller['id']}"},
           body={"password_hash": generate_password_hash(p)})
        flash("পাসওয়ার্ড বদলানো হয়েছে")
    return redirect(url_for("dashboard"))


# ---------- Admin only ----------
@app.post("/set_command")
@login_required("admin")
def set_command():
    sb("POST", "settings", body={"key": "main_command",
                                 "value": request.form.get("command", "").strip()},
       upsert=True)
    flash("মেইন কমান্ড Supabase-এ সেভ হয়েছে")
    return redirect(url_for("dashboard"))


@app.post("/reseller/add")
@login_required("admin")
def reseller_add():
    u = request.form.get("username", "").strip().lower()
    p = request.form.get("password", "")
    if not re.fullmatch(r"[a-z0-9_]{3,20}", u) or u == ADMIN_USERNAME.lower():
        flash("Username: ৩-২০ অক্ষর, শুধু a-z 0-9 _")
    elif len(p) < 6:
        flash("পাসওয়ার্ড কমপক্ষে ৬ অক্ষর")
    else:
        try:
            sb("POST", "resellers",
               body={"username": u, "password_hash": generate_password_hash(p),
                     "credits": max(0, int(request.form.get("credits") or 0))})
            flash(f"রিসেলার যোগ হয়েছে: {u}")
        except requests.HTTPError:
            flash("এই username আগে থেকেই আছে")
    return redirect(url_for("dashboard"))


@app.post("/reseller/<rid>/<action>")
@login_required("admin")
def reseller_act(rid, action):
    q = {"id": f"eq.{rid}"}
    rows = sb("GET", "resellers", params=q)
    if not rows:
        abort(404)
    s = rows[0]
    if action == "credits":
        new = max(0, s["credits"] + int(request.form.get("amount") or 0))
        sb("PATCH", "resellers", params=q, body={"credits": new})
    elif action == "password":
        p = request.form.get("password", "")
        if len(p) >= 6:
            sb("PATCH", "resellers", params=q, body={"password_hash": generate_password_hash(p)})
            flash(f"{s['username']}-এর পাসওয়ার্ড বদলানো হয়েছে")
    elif action == "toggle":
        sb("PATCH", "resellers", params=q, body={"active": not s["active"]})
    elif action == "delete":
        sb("DELETE", "resellers", params=q)
    return redirect(url_for("dashboard"))


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
