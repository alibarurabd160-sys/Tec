import functools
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

app = Flask(__name__)
app.secret_key = os.environ["FLASK_SECRET"]
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=os.environ.get("INSECURE_COOKIES") != "1")


# ---------- Supabase helper ----------
def sb(method, table, params=None, body=None, upsert=False):
    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "return=representation"
        + (",resolution=merge-duplicates" if upsert else ""),
    }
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


@app.get("/loader.sh")
def loader():
    with open(os.path.join(os.path.dirname(__file__), "loader.sh")) as f:
        body = f.read().replace("__API_URL__", request.host_url.rstrip("/") + "/api/verify")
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
    # সার্ভার আপনার IP কী দেখছে সেটা টেস্ট করার জন্য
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


LOGIN = """<!doctype html><html lang=bn><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<body style="font-family:sans-serif;background:#0f1115;color:#eee;display:grid;place-items:center;height:100vh;margin:0">
<form method=post style="display:grid;gap:10px;width:270px"><h3>🔑 Login</h3>
{% for m in get_flashed_messages() %}<div style="color:#f66">{{m}}</div>{% endfor %}
<input name=username placeholder="Username" autocomplete=username style="padding:10px" required>
<input type=password name=password placeholder="Password" autocomplete=current-password style="padding:10px" required>
<button style="padding:10px">Login</button></form>"""


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        ip = client_ip()
        if too_many(ip):
            flash("অনেকবার ভুল হয়েছে, ১০ মিনিট পরে চেষ্টা করুন")
            return render_template_string(LOGIN), 429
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
    return render_template_string(LOGIN)


@app.get("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ---------- Dashboard ----------
DASH = """<!doctype html><html lang=bn><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>Key Dashboard</title>
<style>
body{font-family:sans-serif;max-width:1150px;margin:20px auto;padding:0 12px;background:#0f1115;color:#e6e6e6}
.card{background:#181b22;border:1px solid #2a2f3a;border-radius:10px;padding:14px;margin-bottom:16px}
input,textarea,button{padding:8px;border-radius:6px;border:1px solid #333;background:#0f1115;color:#eee}
button{cursor:pointer;background:#2b5cff;border:0}button.r{background:#c0392b}button.g{background:#555}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:end}label{font-size:12px;color:#9aa}
table{width:100%;border-collapse:collapse;font-size:13px}td,th{padding:6px;border-bottom:1px solid #2a2f3a;text-align:left}
.tbl{overflow-x:auto}form.i{display:inline}code{color:#7fd}
.s-active{color:#4ade80}.s-unused{color:#fbbf24}.s-expired,.s-revoked,.s-off{color:#f87171}
.msg{background:#1f3b2a;padding:8px;border-radius:6px;margin-bottom:10px;white-space:pre-wrap}
</style></head><body>
<div class=row style="justify-content:space-between">
 <h2>🔑 Key Dashboard <small style="color:#9aa;font-size:13px">
 {% if role=='admin' %}(Admin){% else %}({{me.username}} · Credits: <b>{{me.credits}}</b>){% endif %}</small></h2>
 <a href="/logout" style="color:#9aa">Logout</a></div>
{% for m in get_flashed_messages() %}<div class=msg>{{m}}</div>{% endfor %}

<div class=card><b>নতুন Key বানান</b>
{% if role=='reseller' %}<small style="color:#9aa"> — প্রতি key-তে ১ credit কাটবে</small>{% endif %}
<form method=post action="/generate" class=row>
 <div><label>দিন</label><br><input type=number name=days value=0 min=0 style="width:80px"></div>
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
