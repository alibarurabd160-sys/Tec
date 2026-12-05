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
CREDITS_PER_DAY = int(os.environ.get("CREDITS_PER_DAY", "40"))     # ১ দিন (২৪ ঘন্টা) = 40 credit
CREDITS_PER_HOUR = int(os.environ.get("CREDITS_PER_HOUR", "2"))   # প্রতি ঘন্টা = 2 credit
TRIAL_DEFAULT_LIMIT = int(os.environ.get("TRIAL_DEFAULT_LIMIT", "3"))   # অ্যাডমিন প্যানেল থেকে প্রতি রিসেলারের জন্য বদলানো যায়
TRIAL_MINUTES = int(os.environ.get("TRIAL_MINUTES", "30"))   # duration_hours=0 মানে free trial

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


def lic_span(lic):
    h = lic["duration_hours"] or 0
    return timedelta(minutes=TRIAL_MINUTES) if h == 0 else timedelta(hours=h)


def get_settings():
    return {r["key"]: r["value"] for r in sb("GET", "settings")}


def set_setting(k, v):
    sb("POST", "settings", body={"key": k, "value": str(v)}, upsert=True)


def trial_info(rid, cfg):
    """(ব্যবহার হয়েছে, লিমিট) — লিমিট অ্যাডমিন প্যানেল থেকে সেট হয়, settings টেবিলে থাকে।"""
    def num(k, default):
        try:
            return max(0, int(cfg.get(k, default)))
        except (TypeError, ValueError):
            return default
    return num(f"trial_used:{rid}", 0), num(f"trial_limit:{rid}", TRIAL_DEFAULT_LIMIT)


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
        return jsonify(ok=False, error="Key or device missing"), 400
    ip = client_ip()

    rows = sb("GET", "licenses", params={"key": f"eq.{key}"})
    if not rows:
        return jsonify(ok=False, error="Invalid key"), 404
    lic = rows[0]
    if lic["revoked"]:
        log_use(lic, device, ip, "revoked")
        return jsonify(ok=False, error="This key has been revoked"), 403

    if not lic["device_id"]:
        exp = now() + lic_span(lic)
        upd = sb("PATCH", "licenses",
                 params={"id": f"eq.{lic['id']}", "device_id": "is.null"},
                 body={"device_id": device, "first_ip": ip,
                       "activated_at": now().isoformat(),
                       "expires_at": exp.isoformat()})
        if not upd:
            return jsonify(ok=False, error="Please try again"), 409
        lic = upd[0]
    elif lic["device_id"] != device:
        log_use(lic, device, ip, "wrong_device")
        return jsonify(ok=False, error="This key is already used on another device"), 403

    if parse(lic["expires_at"]) < now():
        log_use(lic, device, ip, "expired")
        return jsonify(ok=False, error="Key expired"), 403

    cmd = get_command()
    if not cmd:
        return jsonify(ok=False, error="Server command is not configured"), 500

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
    """খরচ: পুরো দিন × CREDITS_PER_DAY + বাকি ঘন্টা × CREDITS_PER_HOUR।
    বাকি ঘন্টার খরচ কখনো এক দিনের দামের বেশি হয় না (২০+ ঘন্টা মানেই দিনের দাম)।"""
    d, h = divmod(int(hours), 24)
    return d * CREDITS_PER_DAY + min(h * CREDITS_PER_HOUR, CREDITS_PER_DAY)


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
box-shadow:6px 6px 14px var(--sc),-4px -4px 10px rgba(255,255,255,.95),inset 2px 2px 4px rgba(255,255,255,.4),inset -3px -3px 6px rgba(0,0,0,.14)}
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
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(88px,1fr));gap:10px;text-align:center}
.stats b{display:block;font-size:24px;font-weight:900}.stats span{font-size:12px;color:var(--mut);font-weight:700}
.ordno{font-weight:900;color:var(--pri);font-size:15px}
.chg{display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin:10px 0 0;padding-top:10px;border-top:1px solid #dde1f1;font-size:12px;color:var(--mut);font-weight:700}
.chg input{padding:8px 10px;width:62px;font-size:13px}
.mback{position:fixed;inset:0;background:rgba(45,50,80,.38);display:grid;place-items:center;z-index:50;padding:16px}
.mbox{background:var(--card);border-radius:28px;padding:22px;width:min(370px,100%);box-shadow:var(--out),inset 0 2px 1px rgba(255,255,255,.9)}
.mbox h3{margin:0 0 14px;font-size:18px}
.mrow{display:flex;justify-content:space-between;gap:10px;padding:9px 0;border-top:1px solid #dde1f1;font-size:14px;color:var(--mut);font-weight:700}
.mrow b{color:var(--ink)}.mrow.tot b{font-size:20px;color:var(--pri)}
.mwarn{margin-top:10px;color:var(--bad);font-weight:800;font-size:13px}
.macts{display:flex;gap:10px;margin-top:16px}.macts .btn{flex:1;text-align:center}
.fx1 .mbox{animation:fxUp .3s var(--ease) backwards}
.fx2 .mbox{animation:fxPop .5s var(--spring) backwards}
a.back{color:var(--mut);text-decoration:none;font-weight:700}
table.lg{width:100%;border-collapse:collapse;font-size:13px}table.lg td,table.lg th{padding:8px 6px;text-align:left;border-top:1px solid #dde1f1}

/* ===== Adaptive motion: .fx0 (কম RAM, কোনো অ্যানিমেশন নয়) → .fx1 → .fx2 → .fx3 (সেরা ফোন, পুরো HyperOS-স্টাইল) ===== */
:root{--ease:cubic-bezier(.22,.8,.24,1);--spring:cubic-bezier(.34,1.56,.64,1)}
@supports (transition-timing-function:linear(0,1)){:root{--spring:linear(0, 0.096, 0.301, 0.527, 0.725, 0.874, 0.972, 1.027, 1.05, 1.054, 1.046, 1.034, 1.022, 1.012, 1.005, 1, 0.998, 0.997, 0.997, 0.998, 0.998, 0.999, 0.999, 1)}}
@keyframes fxUp{from{opacity:0;transform:translate3d(0,14px,0)}to{opacity:1;transform:none}}
@keyframes fxPop{from{opacity:0;transform:translate3d(0,22px,0) scale(.96)}to{opacity:1;transform:none}}
@keyframes fxFloatA{from{transform:translate3d(0,0,0) scale(1)}to{transform:translate3d(14vmax,10vmax,0) scale(1.12)}}
@keyframes fxFloatB{from{transform:translate3d(0,0,0) scale(1.05)}to{transform:translate3d(-12vmax,-14vmax,0) scale(.95)}}
.fx0{--out:4px 4px 10px rgba(152,162,204,.45),-3px -3px 8px rgba(255,255,255,.9);--in:inset 2px 2px 5px rgba(152,162,204,.38),inset -2px -2px 5px rgba(255,255,255,.95)}
.fx0 .btn{box-shadow:3px 3px 7px var(--sc),-2px -2px 5px rgba(255,255,255,.9)}
.fx0 *,.fx0 *::before,.fx0 *::after{animation:none!important;transition:none!important}
.fx1 .top,.fx1 .card,.fx1 .kc:nth-child(-n+24){animation:fxUp .38s var(--ease) backwards}
.fx1 .btn{transition:transform .15s var(--ease)}
.fx1 .btn:active{transform:scale(.96)}
.fx2 .top,.fx2 .card,.fx2 .kc:nth-child(-n+24){animation:fxPop .6s var(--spring) backwards;animation-delay:calc(var(--i,0)*45ms)}
.fx2 .btn{transition:transform .45s var(--spring),box-shadow .2s}
.fx2 .btn:active{transform:scale(.93);transition-duration:.1s}
.fx2 input,.fx2 textarea{transition:box-shadow .25s}
.fx3 body::before,.fx3 body::after{content:"";position:fixed;z-index:-1;width:60vmax;height:60vmax;border-radius:50%;pointer-events:none;will-change:transform}
.fx3 body::before{left:-20vmax;top:-18vmax;background:radial-gradient(circle,rgba(163,149,255,.34),transparent 65%);animation:fxFloatA 16s ease-in-out infinite alternate}
.fx3 body::after{right:-22vmax;bottom:-20vmax;background:radial-gradient(circle,rgba(120,205,255,.3),transparent 65%);animation:fxFloatB 20s ease-in-out infinite alternate}
@media (hover:hover){.fx3 .kc,.fx3 .card{transition:transform .4s var(--spring)}.fx3 .kc:hover{transform:translateY(-3px)}}
@media (prefers-reduced-motion:reduce){*,*::before,*::after{animation:none!important;transition:none!important}}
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
const ks=document.getElementById('ksearch');
if(ks){ks.addEventListener('input',()=>{const q=ks.value.trim().toLowerCase().replace(/^#/,'');
  document.querySelectorAll('.kc[data-k]').forEach(c=>{c.style.display=(!q||c.dataset.k.includes(q))?'':'none'})})}
(function(){var fx=+document.documentElement.dataset.fx||0,i=0;
document.querySelectorAll('.top,.card').forEach(function(e){e.style.setProperty('--i',Math.min(i++,10))});
document.querySelectorAll('.klist').forEach(function(l){var j=0;l.querySelectorAll('.kc').forEach(function(e){e.style.setProperty('--i',Math.min(j++,10))})});
if(fx>=3){document.querySelectorAll('.stats b').forEach(function(b){var v=+b.textContent;if(!(v>0))return;var t0=performance.now();
  (function s(t){var p=Math.min(1,(t-t0)/700);b.textContent=Math.round(v*(1-Math.pow(1-p,3)));if(p<1)requestAnimationFrame(s)})(t0)})}
})();
(function(){
const f=document.getElementById('genform'); if(!f) return;
const PD=__PER_DAY__,PH=__PER_HOUR__, cost=h=>Math.floor(h/24)*PD+Math.min((h%24)*PH,PD);
let sub=null;
function close(){const m=document.getElementById('mback'); if(m) m.remove()}
function ask(){
  const d=+f.days.value||0,hr=+f.hours.value||0,c=Math.max(1,+f.count.value||1),h=d*24+hr;
  const adm=f.dataset.role!=='reseller', total=adm?0:cost(h)*c, bal=+f.dataset.credits||0, bad=!adm&&total>bal;
  const dur=(d?d+' দিন ':'')+(hr?hr+' ঘন্টা':'');
  const m=document.createElement('div'); m.id='mback'; m.className='mback';
  m.innerHTML='<div class=mbox role=dialog aria-modal=true><h3>🔑 Generate নিশ্চিত করুন</h3>'
   +'<div class=mrow><span>Key সংখ্যা</span><b>'+c+' টা</b></div>'
   +'<div class=mrow><span>মেয়াদ</span><b>'+dur.trim()+'</b></div>'
   +'<div class="mrow tot"><span>মোট খরচ</span><b>'+(adm?'Free (Admin)':total+' credit')+'</b></div>'
   +(adm?'':'<div class=mrow><span>আপনার credit</span><b>'+bal+' → '+(bad?'—':(bal-total))+'</b></div>')
   +(bad?'<div class=mwarn>Credit কম, আরও '+(total-bal)+' credit লাগবে</div>':'')
   +'<div class=macts><button type=button class="btn gray" id=mno>বাতিল</button><button type=button class="btn green" id=myes'+(bad?' disabled':'')+'>✅ OK</button></div></div>';
  document.body.appendChild(m);
  m.addEventListener('click',e=>{if(e.target===m) close()});
  document.getElementById('mno').onclick=close;
  const y=document.getElementById('myes');
  y.onclick=()=>{close(); f.dataset.ok='1'; if(f.requestSubmit) f.requestSubmit(sub||undefined); else f.submit()};
  (bad?document.getElementById('mno'):y).focus();
}
document.addEventListener('keydown',e=>{if(e.key==='Escape') close()});
document.addEventListener('submit',e=>{
  if(e.target!==f||f.dataset.ok) return;
  if(((+f.days.value||0)*24+(+f.hours.value||0))<=0) return;   // খালি হলে সার্ভারই মেসেজ দেবে
  e.preventDefault(); e.stopImmediatePropagation(); sub=e.submitter||null; ask();
},true);
window.addEventListener('pageshow',()=>{delete f.dataset.ok; close()});
})();
const gf=document.getElementById('genform'), est=document.getElementById('est');
if(gf&&est){const upd=()=>{const h=(+gf.days.value||0)*24+(+gf.hours.value||0);const c=Math.max(1,+gf.count.value||1);
  est.textContent=h>0?(Math.floor(h/24)*__PER_DAY__+Math.min((h%24)*__PER_HOUR__,__PER_DAY__))*c:0};gf.addEventListener('input',upd);upd()}
""".replace("__PER_DAY__", str(CREDITS_PER_DAY)).replace("__PER_HOUR__", str(CREDITS_PER_HOUR))

FX_JS = r'''(function(){
var d=document.documentElement,n=navigator,c=n.connection||{},mem=n.deviceMemory,cores=n.hardwareConcurrency||4,t,saved=null;
try{saved=localStorage.getItem('fx')}catch(e){}
if((window.matchMedia&&matchMedia('(prefers-reduced-motion: reduce)').matches)||c.saveData){t=0}
else{
  /* RAM যত কম, অ্যানিমেশন তত কম: ≤1GB=0, 2GB=1, 4GB=2, 8GB+=3 (RAM জানা না গেলে CPU কোর দিয়ে) */
  t=mem?(mem>=8?3:mem>=4?2:mem>=2?1:0):(cores>=8?3:cores>=6?2:cores>=4?1:0);
  if(cores<=4&&t>1)t=1;
}
var base=t, cur=(saved!==null&&saved!==''&&+saved<t)?+saved:t;
function apply(v){var k=['fx0'];if(v>=1)k=['fx1'];if(v>=2)k.push('fx2');if(v>=3)k.push('fx3');
  d.className=d.className.replace(/\bfx\d\b/g,'').trim()+' '+k.join(' ');d.dataset.fx=v;cur=v}
apply(cur);
/* ফ্রেম-রেট পরীক্ষা: ফোন আটকে আটকে চললে নিজে থেকে অ্যানিমেশন কমিয়ে দেয় */
function probe(){
  if(base===0||!window.requestAnimationFrame)return;
  var f=[],last=0;
  (function step(ts){
    if(last)f.push(ts-last);last=ts;
    if(f.length<26){requestAnimationFrame(step);return}
    f.sort(function(a,b){return a-b});var m=f[13],nt=base;
    if(m>34)nt=Math.max(0,base-2);else if(m>22)nt=Math.max(0,base-1);
    apply(nt);try{localStorage.setItem('fx',String(nt))}catch(e){}
  })(performance.now());
}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',probe);else probe();
})();'''
app.jinja_env.globals["fxjs"] = FX_JS

LOGIN = """<!doctype html><html lang=bn><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>Login</title>
<script>{{fxjs|safe}}</script><style>{{css|safe}}</style><body style="display:grid;place-items:center;min-height:100vh">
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
<script>{{fxjs|safe}}</script><style>{{css|safe}}</style></head><body><div class=wrap>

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

<div class=card><div class=stats>
 <div><b>{{stats.total}}</b><span>মোট অর্ডার</span></div>
 <div><b style="color:#12805a">{{stats.active}}</b><span>চালু</span></div>
 <div><b style="color:#a06310">{{stats.unused}}</b><span>অব্যবহৃত</span></div>
 <div><b style="color:#b3263d">{{stats.expired}}</b><span>মেয়াদ শেষ</span></div>
 <div><b style="color:#b3263d">{{stats.revoked}}</b><span>বাতিল</span></div>
</div></div>

{% if role=='reseller' %}
<div class=card><div class=credit>💎 {{me.credits}} <small>credits</small></div>
<div class=sub>প্রতি ঘন্টা = {{per_hour}} credit · ১ দিন = {{per_day}} · ২ দিন = {{per_day*2}} · ৭ দিন = {{per_day*7}}</div></div>
{% endif %}

<div class=card><h3>➕ নতুন Key বানান</h3>
<form method=post action="/generate" id=genform class=row data-role="{{role}}" data-credits="{{ me.credits if role=='reseller' else 0 }}">
 <input type=hidden name=req_id value="{{rid()}}">
 <div><label>দিন</label><input type=number name=days value=1 min=0 style="width:88px"></div>
 <div><label>ঘন্টা</label><input type=number name=hours value=0 min=0 style="width:88px"></div>
 <div><label>কয়টা key</label><input type=number name=count value=1 min=1 max=100 style="width:100px"></div>
 <div><label>নোট (ক্রেতার নাম)</label><input name=note maxlength=100></div>
 <button class=btn>✨ Generate</button>
 {% if role=='reseller' %}<div class=sub style="margin:0 0 12px">খরচ: <span class=est id=est>0</span> credit</div>{% endif %}
</form></div>

<div class=card><h3>🎁 Free Trial ({{trial_min}} min){% if role=='reseller' %} <small style="color:var(--mut)">· ব্যবহার {{trial_used}}/{{trial_limit}}</small>{% endif %}</h3>
<form method=post action="/trial" class=row>
 <input type=hidden name=req_id value="{{rid()}}">
 <div><label>নোট (ক্রেতার নাম)</label><input name=note maxlength=100></div>
 <button class="btn green" {% if role=='reseller' and trial_left<=0 %}disabled{% endif %}>🎁 Free Trial Key</button>
 <div class=sub style="margin:0 0 12px">{% if role=='reseller' and trial_left<=0 %}Trial limit শেষ। limit বাড়াতে Admin-কে বলুন{% else %}কোনো credit কাটবে না{% endif %}</div>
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
  <div class=meta><div>Credits<b>{{s.credits}}</b></div><div>Key সংখ্যা<b>{{counts.get(s.id,0)}}</b></div><div>Free trial<b>{{s.trial_used}} / {{s.trial_limit}}</b></div></div>
  <div class=acts>
   <form class=i method=post action="/reseller/{{s.id}}/credits"><input type=hidden name=req_id value="{{rid()}}">
    <input type=number name=amount value=10 style="width:80px;padding:8px 10px"><button class="btn mini green">+ Credit</button></form>
   <form class=i method=post action="/reseller/{{s.id}}/password">
    <input name=password placeholder="নতুন পাসওয়ার্ড" minlength=6 style="width:130px;padding:8px 10px" required><button class="btn mini gray">Set</button></form>
   <form class=i method=post action="/reseller/{{s.id}}/trial_limit">
    <input type=number name=limit value="{{s.trial_limit}}" min=0 style="width:70px;padding:8px 10px"><button class="btn mini gray">Trial limit</button></form>
   <form class=i method=post action="/reseller/{{s.id}}/trial_reset"><button class="btn mini gray">↺ Trial used</button></form>
   <form class=i method=post action="/reseller/{{s.id}}/toggle"><button class="btn mini gray">{{'বন্ধ করুন' if s.active else 'চালু করুন'}}</button></form>
   <form class=i method=post action="/reseller/{{s.id}}/delete" onsubmit="return confirm('রিসেলার মুছবেন? তার key গুলো থেকে যাবে।')"><button class="btn mini red">✕</button></form>
  </div></div>
{% endfor %}</div></div>
{% endif %}

<div class=card><h3>📲 ইউজারের Termux কমান্ড</h3>
<code class=cmd id=cmdtxt>curl -fsSL {{host}}/loader.sh | bash</code>
<button type=button class="btn mini gray" data-copy-target="#cmdtxt">📋 কপি</button></div>

{% if role=='reseller' %}
<div class=card><h3>🔒 পাসওয়ার্ড বদলান</h3>
<form method=post action="/me/password" class=row><div><label>নতুন পাসওয়ার্ড</label><input name=password minlength=6 required></div>
<button class=btn>Change</button></form></div>
{% endif %}

<div class=card><h3>🗝️ {{'সব' if role=='admin' else 'আপনার'}} Key ({{rows|length}})</h3>
{% if role=='reseller' %}<div class=sub style="margin:-6px 0 10px">⚡ Charge এ খরচ: প্রতি ঘন্টা {{per_hour}} credit, ১ দিন {{per_day}} credit</div>{% endif %}
<input id=ksearch placeholder="🔍 নাম্বার / key / নোট / রিসেলার খুঁজুন" style="width:100%;margin-bottom:14px">
<div class=klist>
{% for r in rows %}
 <div class=kc data-k="{{ (r.no|string ~ ' ' ~ r.key ~ ' ' ~ (r.note or '') ~ ' ' ~ r.by ~ ' ' ~ r.status)|lower }}">
  <div class=kc-h><span class=ordno>#{{r.no}}</span><span class=kcode>{{r.key}}</span>
   <button type=button class="btn mini gray" data-copy="{{r.key}}">📋</button>
   <span class="badge s-{{r.status}}">{{r.status}}</span></div>
  <div class=meta>
   <div>মেয়াদ<b>{% if r.duration_hours == 0 %}Free trial · {{trial_min}} min{% else %}{{r.duration_hours//24}} দিন{% if r.duration_hours%24 %} {{r.duration_hours%24}}h{% endif %}{% endif %}</b></div>
   <div>শেষ হবে<b>{{(r.expires_at or '—')[:16].replace('T',' ')}}</b></div>
   <div>ডিভাইস<b>{{(r.device_id or '—')[:8]}}</b></div>
   <div>IP · ব্যবহার<b>{{r.last_ip or '—'}} · {{r.use_count or 0}}×</b></div>
   {% if r.note %}<div>নোট<b>{{r.note}}</b></div>{% endif %}
   {% if role=='admin' %}<div>কে বানিয়েছে<b>{{r.by}}</b></div>{% endif %}
  </div>
  <div class=acts>
   <a class="btn mini gray" href="/logs/{{r.id}}">📜 লগ</a>
   {% if r.revoked %}<form class=i method=post action="/act/{{r.id}}/unrevoke"><button class="btn mini green">Unrevoke</button></form>
   {% else %}<form class=i method=post action="/act/{{r.id}}/revoke"><button class="btn mini red">Revoke</button></form>{% endif %}
   {% if r.device_id %}<form class=i method=post action="/act/{{r.id}}/reset"><button class="btn mini gray">Reset device</button></form>{% endif %}
   {% if role=='admin' %}<form class=i method=post action="/act/{{r.id}}/delete" onsubmit="return confirm('Delete?')"><button class="btn mini red">✕</button></form>{% endif %}
  </div>
  {% if not r.revoked %}<form class=chg method=post action="/recharge/{{r.id}}"><input type=hidden name=req_id value="{{rid()}}">
   ⚡ Charge:<input type=number name=days value=1 min=0>দিন<input type=number name=hours value=0 min=0>ঘন্টা
   <button class="btn mini green">⚡ Charge</button></form>{% endif %}
 </div>
{% endfor %}</div></div>

</div><script>{{js|safe}}</script></body></html>"""


def build_dash(new_keys=None):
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
    cfg = get_settings()
    for s_ in resellers:
        s_["trial_used"], s_["trial_limit"] = trial_info(s_["id"], cfg)
    trial_used = trial_limit = trial_left = None
    if role == "reseller":
        trial_used, trial_limit = trial_info(g.reseller["id"], cfg)
        trial_left = max(0, trial_limit - trial_used)
    for i, r in enumerate(rows):          # rows নতুন→পুরনো; পুরনোটা #1
        r["no"] = len(rows) - i
    stats = {"total": len(rows), "active": 0, "unused": 0, "expired": 0, "revoked": 0}
    for r in rows:
        stats[r["status"]] += 1
    return render_template_string(
        DASH, css=CSS, js=JS, role=role, rows=rows, resellers=resellers,
        counts=counts, stats=stats, trial_min=TRIAL_MINUTES,
        trial_used=trial_used, trial_limit=trial_limit, trial_left=trial_left, me=getattr(g, "reseller", None),
        new_keys=new_keys, keys_text="\n".join(new_keys or []),
        per_day=CREDITS_PER_DAY, per_hour=CREDITS_PER_HOUR, contact=CONTACT_ADMIN_URL,
        command=get_command() if role == "admin" else "", host=base_url())


@app.get("/")
@login_required()
def dashboard():
    return build_dash()


@app.post("/generate")
@login_required()
def generate():
    try:
        days = max(0, int(request.form.get("days") or 0))
        hrs = max(0, int(request.form.get("hours") or 0))
        count = max(1, min(int(request.form.get("count") or 1), 100))
    except ValueError:
        flash("সংখ্যা ঠিকমতো দিন")
        return redirect(url_for("dashboard"))
    hours = days * 24 + hrs
    note = request.form.get("note", "")[:100]
    if hours <= 0:
        flash("দিন বা ঘন্টা দিন")
        return redirect(url_for("dashboard"))

    rid, cost = None, 0
    if session["role"] == "reseller":
        me = g.reseller
        rid = me["id"]
        cost = key_cost(hours) * count
        if me["credits"] < cost:
            flash(f"Credit কম। আছে {me['credits']}, লাগবে {cost}")
            return redirect(url_for("dashboard"))

    if not once():                      # ডাবল ক্লিক হলে এখানেই থামবে, কিছু কাটবে না
        return redirect(url_for("dashboard"))

    if cost:
        # optimistic lock: credits বদলে গিয়ে থাকলে কাটবে না
        upd = sb("PATCH", "resellers",
                 params={"id": f"eq.{rid}", "credits": f"eq.{g.reseller['credits']}"},
                 body={"credits": g.reseller["credits"] - cost})
        if not upd:
            flash("আবার চেষ্টা করুন")
            return redirect(url_for("dashboard"))
        old_credits = g.reseller["credits"]
        g.reseller = upd[0]
    try:
        keys = make_keys(count, hours, note, rid)
    except Exception:
        if cost:   # key বানাতে না পারলে credit ফেরত
            g.reseller = sb("PATCH", "resellers", params={"id": f"eq.{rid}"},
                            body={"credits": old_credits})[0]
        flash("Key বানানো যায়নি, credit ফেরত দেওয়া হয়েছে। আবার চেষ্টা করুন")
        return redirect(url_for("dashboard"))
    return build_dash(new_keys=[k["key"] for k in keys])


@app.post("/trial")
@login_required()
def trial():
    """Free trial key (TRIAL_MINUTES মিনিট, credit লাগে না)। duration_hours=0 দিয়ে চিহ্নিত।"""
    rid = g.reseller["id"] if session["role"] == "reseller" else None
    used = 0
    if rid:
        used, limit = trial_info(rid, get_settings())
        if used >= limit:
            flash(f"Free trial limit শেষ ({used}/{limit})। Admin-কে limit বাড়াতে বলুন")
            return redirect(url_for("dashboard"))
    if not once():
        return redirect(url_for("dashboard"))
    note = ("TRIAL " + request.form.get("note", "")).strip()[:100]
    try:
        keys = make_keys(1, 0, note, rid)
    except Exception:
        flash("Trial key বানানো যায়নি, আবার চেষ্টা করুন")
        return redirect(url_for("dashboard"))
    if rid:
        set_setting(f"trial_used:{rid}", used + 1)
    return build_dash(new_keys=[k["key"] for k in keys])


@app.post("/recharge/<lid>")
@login_required()
def recharge(lid):
    """একটা key-র মেয়াদ বাড়ায়। অ্যাডমিনের ফ্রি, রিসেলারের credit কাটে।"""
    try:
        days = max(0, int(request.form.get("days") or 0))
        hrs = max(0, int(request.form.get("hours") or 0))
    except ValueError:
        flash("সংখ্যা ঠিকমতো দিন")
        return redirect(url_for("dashboard"))
    hours = days * 24 + hrs
    if hours <= 0:
        flash("দিন বা ঘন্টা দিন")
        return redirect(url_for("dashboard"))

    q = {"id": f"eq.{lid}"}
    if session["role"] == "reseller":
        q["reseller_id"] = f"eq.{g.reseller['id']}"       # শুধু নিজের key
    rows = sb("GET", "licenses", params=q)
    if not rows:
        abort(404)
    lic = rows[0]
    if lic["revoked"]:
        flash("বাতিল key-তে charge করা যায় না, আগে Unrevoke করুন")
        return redirect(url_for("dashboard"))

    cost, old_credits = 0, None
    if session["role"] == "reseller":
        cost = key_cost(hours)
        if g.reseller["credits"] < cost:
            flash(f"Credit কম। আছে {g.reseller['credits']}, লাগবে {cost}")
            return redirect(url_for("dashboard"))

    if not once():
        return redirect(url_for("dashboard"))

    if cost:
        old_credits = g.reseller["credits"]
        upd = sb("PATCH", "resellers",
                 params={"id": f"eq.{g.reseller['id']}", "credits": f"eq.{old_credits}"},
                 body={"credits": old_credits - cost})
        if not upd:
            flash("আবার চেষ্টা করুন")
            return redirect(url_for("dashboard"))

    body = {"duration_hours": (lic["duration_hours"] or 0) + hours}
    if lic["expires_at"]:          # চালু/মেয়াদোত্তীর্ণ: বাকি সময়ের উপর (বা এখন থেকে) যোগ
        base = max(parse(lic["expires_at"]), now())
        body["expires_at"] = (base + timedelta(hours=hours)).isoformat()
    try:
        sb("PATCH", "licenses", params={"id": f"eq.{lid}"}, body=body)
    except Exception:
        if cost:
            sb("PATCH", "resellers", params={"id": f"eq.{g.reseller['id']}"},
               body={"credits": old_credits})
        flash("Charge হয়নি, credit ফেরত দেওয়া হয়েছে। আবার চেষ্টা করুন")
        return redirect(url_for("dashboard"))
    log_use(lic, lic.get("device_id") or "-", client_ip(), "recharge")
    flash(f"✅ {lic['key']} এ {days} দিন {hrs} ঘন্টা charge হয়েছে" + (f" (খরচ {cost} credit)" if cost else ""))
    return redirect(url_for("dashboard"))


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


LOGS = """<!doctype html><html lang=bn><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>Key Logs</title>
<script>{{fxjs|safe}}</script><style>{{css|safe}}</style><body><div class=wrap>
<a class=back href="/">← ফিরে যান</a>
<div class=card style="margin-top:14px"><h3>📜 লগ: <span class=kcode>{{lic.key}}</span></h3>
<div class=sub>প্রথম IP: {{lic.first_ip or '—'}} · শেষ IP: {{lic.last_ip or '—'}} · মোট ব্যবহার: {{lic.use_count or 0}}</div></div>
<div class=card style="overflow-x:auto"><table class=lg>
<tr><th>সময় (UTC)</th><th>IP</th><th>ডিভাইস</th><th>ফলাফল</th></tr>
{% for l in logs %}<tr><td>{{l.created_at[:19].replace('T',' ')}}</td><td>{{l.ip}}</td><td>{{(l.device_id or '')[:8]}}</td>
<td><span class="badge {{'s-active' if l.result in ('ok','recharge') else 's-off'}}" style="margin:0">{{l.result}}</span></td></tr>{% endfor %}
</table></div></div></body>"""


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
    return render_template_string(LOGS, css=CSS, lic=rows[0], logs=logs)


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
    elif once():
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
        if once():                       # ডাবল ক্লিকে credit দুইবার যোগ হবে না
            new = max(0, s["credits"] + int(request.form.get("amount") or 0))
            sb("PATCH", "resellers", params=q, body={"credits": new})
            flash(f"{s['username']}-কে credit দেওয়া হয়েছে, এখন মোট {new}")
    elif action == "password":
        p = request.form.get("password", "")
        if len(p) >= 6:
            sb("PATCH", "resellers", params=q, body={"password_hash": generate_password_hash(p)})
            flash(f"{s['username']}-এর পাসওয়ার্ড বদলানো হয়েছে")
    elif action == "trial_limit":
        try:
            lim = max(0, int(request.form.get("limit") or 0))
        except ValueError:
            lim = None
        if lim is not None:
            set_setting(f"trial_limit:{rid}", lim)
            flash(f"{s['username']}-এর Free trial limit এখন {lim}")
    elif action == "trial_reset":
        set_setting(f"trial_used:{rid}", 0)
        flash(f"{s['username']}-এর Free trial ব্যবহার ০ করা হয়েছে")
    elif action == "toggle":
        sb("PATCH", "resellers", params=q, body={"active": not s["active"]})
    elif action == "delete":
        sb("DELETE", "resellers", params=q)
        try:
            sb("DELETE", "settings", params={"key": f"in.(trial_limit:{rid},trial_used:{rid})"})
        except Exception:
            pass
    return redirect(url_for("dashboard"))


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
