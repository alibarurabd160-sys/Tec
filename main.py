from fastapi import FastAPI, Request, Form, HTTPException, Depends
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import Optional
import os
import json
from datetime import datetime

app = FastAPI(title="App Control Panel")
templates = Jinja2Templates(directory="templates")

# ============== In-memory store (replace with Supabase later) ==============
# This can be switched to Supabase easily
config = {
    "app_name": "TGZ Create",
    "app_subtitle": "Control Hub",
    "base_url": "https://rcbot-jpeq.onrender.com/api/v1",
    "api_key_label": "API Key",          # will become "TGZ API Key"
    "default_api_key": "",
    "telegram_url": "https://t.me/yourchannel",
    "telegram_label": "Official Channel",
    "notice_message": "Welcome! Set your API Key to start.",
    "app_lock": False,
    "splash_text": "Loading...",
    "splash_bouncing": True,
    "logo_url": "",
    "supabase_url": "",
    "supabase_key": "",
    "updated_at": datetime.utcnow().isoformat()
}

ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASS = os.getenv("ADMIN_PASS", "admin123")

# Simple session (for demo)
sessions = set()

def check_auth(request: Request):
    token = request.cookies.get("session")
    if token not in sessions:
        raise HTTPException(status_code=303, headers={"Location": "/login"})
    return True

# ============== Public API for the App ==============

@app.get("/api/config")
async def get_config():
    """App will call this to get current settings"""
    return {
        "app_name": config["app_name"],
        "app_subtitle": config["app_subtitle"],
        "base_url": config["base_url"],
        "api_key_label": f"{config['app_name']} {config['api_key_label']}",
        "telegram_url": config["telegram_url"],
        "telegram_label": config["telegram_label"],
        "notice_message": config["notice_message"],
        "app_lock": config["app_lock"],
        "splash_text": config["splash_text"],
        "splash_bouncing": config["splash_bouncing"],
        "logo_url": config["logo_url"],
        "updated_at": config["updated_at"]
    }

@app.get("/api/health")
async def health():
    return {"status": "ok", "time": datetime.utcnow().isoformat()}

# ============== Admin Pages ==============

@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    return templates.TemplateResponse("login.html", {"request": request})

@app.post("/login")
async def login(request: Request, username: str = Form(...), password: str = Form(...)):
    if username == ADMIN_USER and password == ADMIN_PASS:
        import secrets
        token = secrets.token_hex(16)
        sessions.add(token)
        resp = RedirectResponse(url="/", status_code=303)
        resp.set_cookie("session", token, httponly=True)
        return resp
    return templates.TemplateResponse("login.html", {"request": request, "error": "Invalid credentials"})

@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    try:
        check_auth(request)
    except HTTPException:
        return RedirectResponse("/login")
    return templates.TemplateResponse("dashboard.html", {
        "request": request,
        "config": config
    })

@app.post("/save")
async def save_config(
    request: Request,
    app_name: str = Form(...),
    app_subtitle: str = Form(""),
    base_url: str = Form(...),
    telegram_url: str = Form(""),
    telegram_label: str = Form("Official Channel"),
    notice_message: str = Form(""),
    splash_text: str = Form("Loading..."),
    app_lock: Optional[str] = Form(None),
    splash_bouncing: Optional[str] = Form(None),
    supabase_url: str = Form(""),
    supabase_key: str = Form(""),
):
    try:
        check_auth(request)
    except HTTPException:
        return RedirectResponse("/login")

    config["app_name"] = app_name.strip()
    config["app_subtitle"] = app_subtitle.strip()
    config["base_url"] = base_url.strip().rstrip("/")
    config["telegram_url"] = telegram_url.strip()
    config["telegram_label"] = telegram_label.strip()
    config["notice_message"] = notice_message.strip()
    config["splash_text"] = splash_text.strip()
    config["app_lock"] = app_lock == "on"
    config["splash_bouncing"] = splash_bouncing == "on"
    config["supabase_url"] = supabase_url.strip()
    config["supabase_key"] = supabase_key.strip()
    config["updated_at"] = datetime.utcnow().isoformat()

    # TODO: if supabase_url + key given, also sync to Supabase table

    return RedirectResponse(url="/?saved=1", status_code=303)

@app.get("/logout")
async def logout(request: Request):
    token = request.cookies.get("session")
    if token in sessions:
        sessions.discard(token)
    resp = RedirectResponse("/login")
    resp.delete_cookie("session")
    return resp

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
