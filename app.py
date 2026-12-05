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
const gf=document.getElementById('genform'), est=document.getElementById('est');
if(gf&&est){const upd=()=>{const d=+gf.days.value||0;const c=Math.max(1,+gf.count.value||1);
  est.textContent=d>0?d*__PER_DAY__*c:0};gf.addEventListener('input',upd);upd()}
""".replace("__PER_DAY__", str(CREDITS_PER_DAY))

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
  var f=[],l
