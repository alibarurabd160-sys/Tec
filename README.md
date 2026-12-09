# TGZ Create - Admin Panel

Simple control panel for the app.
Change App Name, Base URL, Telegram, Notice, Lock etc.

## Files
- main.py          → FastAPI backend
- templates/       → Login + Dashboard HTML
- requirements.txt → Dependencies

## 1. Local test (optional)

```bash
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port 8000
```

Open: http://localhost:8000
Login: admin / admin123

## 2. Deploy on Render (Recommended - Free)

1. Go to https://render.com and sign up
2. New → Web Service
3. Connect your GitHub repo (or upload these files)
4. Settings:
   - Runtime: Python 3
   - Build Command: `pip install -r requirements.txt`
   - Start Command: `uvicorn main:app --host 0.0.0.0 --port $PORT`
5. Add Environment Variables (optional):
   - ADMIN_USER = admin
   - ADMIN_PASS = your_strong_password
6. Deploy

After deploy you will get a URL like:
https://tgz-panel-xxxx.onrender.com

## 3. Deploy on Railway

1. Go to https://railway.app
2. New Project → Deploy from GitHub / local folder
3. Add the files
4. Start Command: `uvicorn main:app --host 0.0.0.0 --port $PORT`
5. Deploy

## Important API for the App

After hosting, the app will call:

GET https://YOUR-PANEL-URL/api/config

This returns all settings as JSON.

## Default Login
- Username: admin
- Password: admin123

Change them using environment variables ADMIN_USER and ADMIN_PASS.
