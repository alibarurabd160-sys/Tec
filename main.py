import requests
import time
import json
import os
try:
    import firebase_admin
    from firebase_admin import credentials, firestore
except ImportError:      # not needed in TEST (offline) mode, e.g. Termux
    firebase_admin = credentials = firestore = None
import uuid
import threading
import atexit
import random
import re
import html
import hashlib
import logging
import sys
import pyotp
from collections import Counter 
from concurrent.futures import ThreadPoolExecutor
from bs4 import BeautifulSoup
from datetime import datetime, timedelta, timezone 
from urllib.parse import urljoin
from copy import deepcopy
from urllib.parse import quote as _tx_quote, unquote as _tx_unquote, urlsplit as _tx_urlsplit


class BotLogFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        timestamp = datetime.fromtimestamp(record.created, timezone(timedelta(hours=6)))
        return timestamp.strftime(datefmt or '%Y-%m-%d %H:%M:%S %z')


logger = logging.getLogger('number_bot')
logger.setLevel(logging.INFO)
logger.propagate = False
if not logger.handlers:
    log_handler = logging.StreamHandler()
    log_handler.setFormatter(BotLogFormatter('%(asctime)s | %(levelname)-7s | %(message)s'))
    logger.addHandler(log_handler)


# ==========================================
# BOT SETTINGS  -  edit these values, save the file, restart the bot
# ==========================================
# Telegram bot token (from @BotFather). Change it here and restart = the bot changes.
BOT_TOKEN = "9277892362:AAHgfem2Ncnk4rkzi6qghgNLuOvasz0pBrQ"

# Supabase database (Project Settings > API).
#   SUPABASE_URL : https://xxxxxxxx.supabase.co
#   SUPABASE_KEY : the "service_role" secret key (NOT the anon key). Keep this file private.
# Run the SQL below once in Supabase > SQL Editor to create the table:
#
#   create table if not exists public.bot_docs (
#     path       text        not null,
#     id         text        not null,
#     data       jsonb       not null default '{}'::jsonb,
#     updated_at timestamptz not null default now(),
#     primary key (path, id)
#   );
#   alter table public.bot_docs enable row level security;   -- service_role key bypasses it
#
SUPABASE_URL = "https://YOUR-PROJECT.supabase.co"
SUPABASE_KEY = "YOUR-SERVICE-ROLE-KEY"
SUPABASE_TABLE = "bot_docs"
# Data channel (private Telegram channel, bot = admin with Post + Pin rights). The bot saves ALL its data there
# every 60 seconds. Put the channel id here (example "-1001234567890") so that even after a total wipe / new server /
# Supabase down, the bot finds the channel on start and brings the old data back.
DATA_CHANNEL_ID = "-1003760900165"


def acquire_instance_lock():
    """Keep one bot process per deployment directory, including cron launches."""
    handle = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), '.bot.lock'), 'a+b')
    try:
        if os.name == 'nt':
            import msvcrt
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b'0')
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        logger.error('Startup blocked: bot already running or instance lock unavailable.')
        raise SystemExit(1) from exc
    return handle


async def manage_account_session(interactive=False):
    """Check or create the account session without starting the bot or sending messages."""
    import asyncio
    from getpass import getpass
    from telethon import TelegramClient
    from telethon.errors import SessionPasswordNeededError

    base = os.path.dirname(os.path.abspath(__file__))
    config_path = os.path.join(base, 'telegram_user.json')
    if os.path.exists(config_path):
        with open(config_path, encoding='utf-8') as config_file:
            config = json.load(config_file)
    elif interactive:
        config = {
            'api_id': int(input('Telegram API ID: ').strip()),
            'api_hash': getpass('Telegram API hash: ').strip(),
            'phone': input('Phone number (with country code): ').strip(),
        }
        with open(config_path, 'w', encoding='utf-8') as config_file:
            json.dump(config, config_file, indent=2)
    else:
        logger.error('Account configuration missing | Run: python main.py --account-login')
        return 1

    client = TelegramClient(os.path.join(base, 'number_bot_user'),
                            int(config['api_id']), config['api_hash'],
                            receive_updates=False, connection_retries=1,
                            request_retries=1, timeout=10, flood_sleep_threshold=0)
    client.session.save_entities = False
    try:
        await asyncio.wait_for(client.connect(), timeout=30)
        authorized = await asyncio.wait_for(client.is_user_authorized(), timeout=20)
        if not authorized:
            if not interactive:
                logger.warning('Account session needs login | Run: python main.py --account-login')
                return 2
            phone = str(config.get('phone') or input('Phone number (with country code): ').strip())
            sent = await client.send_code_request(phone)
            code = getpass('Telegram login code: ').replace(' ', '').strip()
            try:
                await client.sign_in(phone=phone, code=code, phone_code_hash=sent.phone_code_hash)
            except SessionPasswordNeededError:
                await client.sign_in(password=getpass('Telegram two-step verification password: '))
        me = await asyncio.wait_for(client.get_me(), timeout=20)
        if not me or getattr(me, 'bot', False):
            logger.error('Expected a personal Telegram account session.')
            return 1
        expected = re.sub(r'\D', '', str(config.get('phone', '')))
        if expected and expected != re.sub(r'\D', '', str(getattr(me, 'phone', ''))):
            logger.error('Session account does not match the configured phone number.')
            return 1
        logger.info('Account session ready | File: number_bot_user.session | Premium: %s',
                    'yes' if getattr(me, 'premium', False) else 'no')
        return 0
    finally:
        await client.disconnect()


if __name__ == '__main__' and any(arg in sys.argv for arg in ('--account-login', '--account-check')):
    import asyncio
    try:
        result = asyncio.run(manage_account_session(interactive='--account-login' in sys.argv))
    except KeyboardInterrupt:
        logger.info('Account login cancelled.')
        result = 1
    except Exception as exc:
        logger.error('Account setup failed | %s', type(exc).__name__)
        result = 1
    raise SystemExit(result)


if __name__ == '__main__':
    # Acquire before Firebase initialization or any background threads start.
    _instance_lock = acquire_instance_lock()


def run_safely(handler, payload):
    """Run a handler in the worker pool and log any crash instead of losing it silently."""
    try:
        handler(payload)
    except Exception as exc:
        logger.error('Handler crashed | %s | %s: %s', getattr(handler, '__name__', 'handler'), type(exc).__name__, exc)


def dispatch_updates(updates, offset, executor):
    """Dispatch each update once, even if a polling response repeats entries."""
    for update in sorted(updates, key=lambda item: item['update_id']):
        update_id = update['update_id']
        if offset is not None and update_id < offset:
            continue
        offset = update_id + 1
        if 'message' in update:
            executor.submit(run_safely, handle_message, update['message'])
        elif 'callback_query' in update:
            executor.submit(run_safely, handle_callback, update['callback_query'])
    return offset

# ==========================================
# Built-in premium UI and weekly leaderboard
# ==========================================
DIVIDER = '\u2500' * 22


def coco_heading(text):
    """Use the reference project's monospace alphabet only in visible headings."""
    parts = re.split(r'(\x00BLOCK\d+\x00|<tg-emoji\b[^>]*>.*?</tg-emoji>|<code\b[^>]*>.*?</code>|<[^>]+>)', text, flags=re.S)
    for index, part in enumerate(parts):
        if part.startswith(('<', '\x00')):
            continue
        parts[index] = ''.join(chr(0x1D670 + ord(char) - ord('A')) if 'A' <= char <= 'Z' else char for char in part)
    return ''.join(parts)
EMOJI_PATTERN = re.compile(
    r'[0-9#*]\ufe0f?\u20e3|[\U0001f1e6-\U0001f1ff]{2}|'
    r'[\U0001f000-\U0001faff\u2600-\u27bf\u2300-\u23ff\u2b00-\u2bff]'
    r'[\ufe0e\ufe0f\U0001f3fb-\U0001f3ff]*'
    r'(?:\u200d[\U0001f000-\U0001faff\u2600-\u27bf][\ufe0e\ufe0f\U0001f3fb-\U0001f3ff]*)*'
)
ICONS = {
    'default': '5325547803936572038', 'back': '5267490665117275176',
    'close': '6224185666704511761', 'delete': '5445267414562389170',
    'refresh': '5386367538735104399', 'copy': '5353022963132174959',
    'link': '5271604874419647061', 'leader': '6221939111045895344',
}


def premium_keyboard(markup):
    if not isinstance(markup, dict):
        return markup
    result = deepcopy(markup)
    keep_style = bool(result.get('_keep_style'))
    for kind in ('keyboard', 'inline_keyboard'):
        for row in result.get(kind, []):
            for index, button in enumerate(row):
                if isinstance(button, str):
                    button = row[index] = {'text': button}
                label = button.get('text', '').lower()
                icon = ICONS['default']
                if any(word in label for word in ('delete', 'remove', 'reject', 'ban/')):
                    icon = ICONS['delete']
                elif any(word in label for word in ('cancel', 'close')):
                    icon = ICONS['close']
                elif 'back' in label:
                    icon = ICONS['back']
                elif 'refresh' in label:
                    icon = ICONS['refresh']
                elif 'copy_text' in button:
                    icon = ICONS['copy']
                elif 'url' in button:
                    icon = ICONS['link']
                elif any(word in label for word in ('leader', 'top 10')):
                    icon = ICONS['leader']
                label_emojis = EMOJI_PATTERN.findall(button.get('text', ''))
                if label_emojis:
                    icon = (body_emoji_map() if 'body_emoji_map' in globals() else globals().get('GLOBAL_BODY_EMOJIS', {})).get(label_emojis[0], icon)
                    button['text'] = plain_ui_text(button['text']) or 'Select'
                button.setdefault('icon_custom_emoji_id', icon)
                if keep_style or button.get('_c'):
                    pass  # card keyboards (e.g. group OTP) and admin-chosen colors stay as they are
                elif 'back' in label or label.strip() == 'admin panel' or any(word in label for word in ('delete', 'remove', 'reject', 'ban/', 'cancel', 'close')):
                    button['style'] = 'danger'  # back / destructive → red
                elif button.get('style') in ('success', 'primary', 'danger'):
                    pass  # each button keeps its own colour (green / blue / red)
                elif any(word in label for word in ('copy', 'get ', 'join', 'verify', 'confirm', 'check', 'add', 'save', 'approve', 'withdraw', 'yes', 'start', 'new', 'refresh', 'send', 'submit', 'buy')):
                    button['style'] = 'success'  # action buttons → green
                else:
                    button['style'] = 'primary'  # navigation / info → blue
    result['_keep_style'] = True  # keep the green/red colors; api_call must not strip them
    if 'keyboard' in result:
        result.setdefault('resize_keyboard', True)
        result.setdefault('input_field_placeholder', 'Choose a service below…')
    return result


def plain_ui_text(text):
    """Plain-text surfaces use no standard emoji; button icons are separate."""
    text = re.sub(r'<tg-emoji\b[^>]*>.*?</tg-emoji>', '', str(text), flags=re.S)
    return EMOJI_PATTERN.sub('', text).strip()


def format_message_layout(text):
    """Use a heading and separate quote sections, preserving prepared cards."""
    if re.search(r'<blockquote\b', text):
        return text.strip()
    protected = []
    def protect(match):
        protected.append(match[0])
        return f'\x00BLOCK{len(protected) - 1}\x00'
    text = re.sub(r'<(?:code|pre)\b[^>]*>.*?</(?:code|pre)>', protect, text, flags=re.S)
    text = re.sub(r'(?m)^[ \t]*[╔╗╚╝╠╣╦╩╬═━─—➖\-–_ \t]{5,}[ \t]*$', DIVIDER, text)
    text = re.sub(r'(?m)^[ \t]*║[ \t]*|[ \t]*║[ \t]*$', '', text)
    text = re.sub(r'(?m)^[ \t]*《[ \t]*(.*?)[ \t]*》[ \t]*$', r'\1', text)
    lines = text.strip().splitlines()
    while lines and lines[0].strip() == DIVIDER:
        lines.pop(0)
    while lines and lines[-1].strip() == DIVIDER:
        lines.pop()
    # Plain layout: bold heading, dividers only where the text puts them, no quote boxes.
    if lines and '<' not in lines[0] and '\x00' not in lines[0]:
        lines[0] = f'<b>{lines[0].strip()}</b>'
    text = '\n'.join(lines)
    text = re.sub(r'\n{3,}', '\n\n', text)
    for index, block in enumerate(protected):
        text = text.replace(f'\x00BLOCK{index}\x00', block)
    return text


def premium_text(text, emojis):
    if text is None:
        return ''
    # Protect existing emoji, code, preformatted data and all HTML attributes.
    parts = re.split(r'(<tg-emoji\b[^>]*>.*?</tg-emoji>|<code\b[^>]*>.*?</code>|<pre\b[^>]*>.*?</pre>|<[^>]+>)', format_message_layout(str(text)), flags=re.S)
    pattern = re.compile('|'.join(re.escape(key) for key in sorted(emojis, key=len, reverse=True))) if emojis else None
    for index, part in enumerate(parts):
        if part.startswith('<'):
            continue
        part = re.sub(r'(?m)^[ \t]*[━═─—➖]{5,}[ \t]*$', DIVIDER, part)
        # Handle each emoji once, including any not present in the configured map.
        def custom(match):
            emoji = match[0]
            emoji_id = emojis.get(emoji) or emojis.get(emoji.rstrip('\ufe0f'))
            if emoji in '\u2b17\u2756\u2b16\u2b95':  # plain decoration symbols, not emoji
                return emoji
            if emoji_id:
                return f'<tg-emoji emoji-id="{emoji_id}">{emoji}</tg-emoji>'
            if len(emoji) == 2 and all(0x1F1E6 <= ord(c) <= 0x1F1FF for c in emoji):
                fid = globals().get('flag_id_for_char') and flag_id_for_char(emoji)
                return f'<tg-emoji emoji-id="{fid}">{emoji}</tg-emoji>' if fid else emoji
            return f'<tg-emoji emoji-id="{ICONS["default"]}">✨</tg-emoji>'
        matcher = re.compile((pattern.pattern + '|') + EMOJI_PATTERN.pattern) if pattern else EMOJI_PATTERN
        part = matcher.sub(custom, part)
        parts[index] = part
    return ''.join(parts)


def premium_defaults():
    texts = {
        'start': '<tg-emoji emoji-id="5352899869369446268">😊</tg-emoji> <b>{bot_name}</b>  |  <tg-emoji emoji-id="5199885118214255386">👋</tg-emoji> Hello, <b>{name}</b>!\n<tg-emoji emoji-id="5247087775164932249">🛍</tg-emoji> Select a service from the buttons below:',
        'get_number': '🐸 Choose a service:',
        'select_country': '🌍 Choose a country for <b>{service}</b>:',
        'search_number': '🔍 Search Number\n━━━━━━━━━━\n\nSend <b>3–9 digits</b> to find a number.\n\n<i>Example: <code>880</code> or <code>9227373</code></i>',
        'traffic': '📊 Traffic Overview\n━━━━━━━━━━\n\n✅ Available numbers: <b>{avail}</b>\n📱 Assigned numbers: <b>{assigned}</b>',
        'refer': '🎁 Refer & Earn\n━━━━━━━━━━\n\n🔗 Your link: <code>{ref_link}</code>\n\n👤 Total referrals: <b>{total_ref}</b>\n💸 Per referral: <b>{ref_reward} TK</b>\n\n<i>Share your link and earn for every friend who joins.</i>',
        'withdrawal': '💳 Your Wallet\n━━━━━━━━━━\n\n💰 Balance: <b>{bal} TK</b>\n🔐 Total OTPs: <b>{total_otp}</b>\n👤 Total referrals: <b>{total_ref}</b>\n\n<i>Minimum withdrawal {min_w} TK. Select a payment method below.</i>',
        'support': '💬 Need help?\n<i>Tap below to contact support.</i>',
    }
    return {key: {'text': text, 'buttons': []} for key, text in texts.items()}


# sha1[:12] of the previous premium default texts, so unedited saved copies upgrade to the new style.
OLD_PREMIUM_TEXT_HASHES = {"3068b168d77a", "17c899786e0a", "deadd2d3f4d6", "2b85afe36664",
                           "4005f06d6299", "872ec6c24804", "2eaae22762ea", "c2311488aa25", "fcd1aa26f720", "3f46eefa21a5", "49d3b10524fb", "df5bb9c2fd6a", "588c55df5ed5", "cf3cf6003ccb", "2daa55d20257"}

def is_old_premium_default(saved):
    text = saved.get("text", "") if isinstance(saved, dict) else ""
    return not saved.get("buttons") and hashlib.sha1(text.encode()).hexdigest()[:12] in OLD_PREMIUM_TEXT_HASHES


BANGLADESH = timezone(timedelta(hours=6))


# Leaderboard settings (admin controls them from Admin Panel > Leaderboards > Leaderboard Settings).
LB_DEFAULTS = {
    "on": True,                                  # show the leaderboard to users
    "interval_hours": 168,                       # reset every 7 days
    "anchor": "2026-10-31T00:00:00+06:00",       # a reset moment; later resets follow every interval from here
    "top_n": 15,                                 # how many users are shown
    "min_count": 1,                              # minimum OTPs to appear
    "show_id": False,                            # show the user ID next to the name
    "show_reset": True,                          # show the "Next reset" lines
    "title": "",                                 # empty = automatic title
    "rewards_on": False,                         # pay rewards when a period ends
    "rewards": [],                               # amount (TK) for rank 1, 2, 3 ...
    "last_period": "",                           # last period that was checked for rewards
}
# Daily board: same settings, but resets every 24 hours (default 12:00 AM Bangladesh time; admin can change the time).
LB_DEFAULTS_DAILY = dict(deepcopy(LB_DEFAULTS), interval_hours=24, anchor="2026-11-05T00:00:00+06:00", top_n=10)
LB_KINDS = {
    "weekly": {"key": "leaderboard", "coll": "otp_leaderboards", "label": "Weekly", "short": "w"},
    "daily": {"key": "leaderboard_daily", "coll": "otp_daily_leaderboards", "label": "Daily", "short": "d"},
}


def lb_config(kind="weekly"):
    skey = LB_KINDS[kind]["key"]
    cfg = bot_settings.get(skey)
    if not isinstance(cfg, dict):
        cfg = bot_settings[skey] = {}
    for key, val in (LB_DEFAULTS_DAILY if kind == "daily" else LB_DEFAULTS).items():
        if key not in cfg:
            cfg[key] = deepcopy(val)
    return cfg


def lb_anchor(cfg):
    try:
        anchor = datetime.fromisoformat(str(cfg.get("anchor")))
    except Exception:
        anchor = datetime.fromisoformat(LB_DEFAULTS["anchor"])
    return (anchor if anchor.tzinfo else anchor.replace(tzinfo=BANGLADESH)).astimezone(BANGLADESH)


def lb_interval(cfg):
    try:
        hours = float(cfg.get("interval_hours", 168))
    except Exception:
        hours = 168.0
    if hours != hours:
        hours = 168.0
    return timedelta(hours=max(1.0, min(hours, 8760.0)))


def lb_interval_text(cfg):
    hours = lb_interval(cfg).total_seconds() / 3600
    if hours % 24 == 0:
        days = int(hours // 24)
        return f"{days} day" + ("" if days == 1 else "s")
    return f"{hours:g} hours"


def weekly_period(now=None, kind="weekly"):
    """Current leaderboard period: (key, reset moment). Length and start follow the admin settings."""
    cfg = lb_config(kind)
    now = datetime.now(BANGLADESH) if now is None else now.astimezone(BANGLADESH)
    anchor, step = lb_anchor(cfg), lb_interval(cfg)
    start = anchor + step * ((now - anchor) // step)
    key = start.strftime('%Y-%m-%d') if (start.hour, start.minute) == (0, 0) else start.strftime('%Y-%m-%d_%H%M')
    return key, start + step


def weekly_users(db, period, kind="weekly"):
    return db.collection(LB_KINDS[kind]["coll"]).document(period).collection('users')


def record_otp(db, firestore, user_id, now=None):
    """Commit lifetime and weekly increments together; safe across listener threads."""
    period, _ = weekly_period(now)
    batch = db.batch()
    batch.set(db.collection('users').document(str(user_id)), {
        'user_id': user_id, 'total_otps': firestore.Increment(1)
    }, merge=True)
    batch.set(weekly_users(db, period).document(str(user_id)), {
        'count': firestore.Increment(1)
    }, merge=True)
    day_period, _ = weekly_period(now, "daily")
    batch.set(weekly_users(db, day_period, "daily").document(str(user_id)), {
        'count': firestore.Increment(1)
    }, merge=True)
    batch.commit()


LEADERBOARD_NAMES = {}  # full names cached until restart
LB_NAME_FAIL = {}       # user id -> time a lookup failed (do not retry for 10 minutes)


def display_name(user):
    """Full name (first + last) from a Telegram user/chat object. Usernames are never shown publicly."""
    return " ".join(str(p).strip() for p in (user.get("first_name"), user.get("last_name")) if p and str(p).strip())


def usable_name(name):
    """Saved names that start with @ are old usernames; they are replaced by the full name."""
    name = str(name or "").strip()
    return "" if (not name or name.startswith("@")) else name


def remember_name(user_id, user):
    """Save the sender's full name (first + last). 'name_full' marks it as a real full name."""
    name = display_name(user)
    if name and LEADERBOARD_NAMES.get(str(user_id)) != name:
        LEADERBOARD_NAMES[str(user_id)] = name
        if db:
            try: db.collection('users').document(str(user_id)).set({'name': name, 'name_full': True}, merge=True)
            except Exception as exc: logger.error('Name save failed | User: %s | %s', user_id, exc)


def lb_lookup_name(user_id):
    """Full name from memory, then the saved full name, then Telegram. Old saved names (username or first name only) are upgraded."""
    user_id = str(user_id)
    cached = usable_name(LEADERBOARD_NAMES.get(user_id))
    if cached:
        return cached
    if time.time() - LB_NAME_FAIL.get(user_id, 0) < 600:
        return ""
    legacy = ""
    if db:
        try:
            doc = db.collection('users').document(user_id).get()
            data = (doc.to_dict() or {}) if doc.exists else {}
            saved = usable_name(data.get('name'))
            if saved and data.get('name_full'):
                LEADERBOARD_NAMES[user_id] = saved
                return saved
            legacy = saved  # saved before full names were stored (first name only)
        except Exception:
            pass
    chat = api_call("getChat", {"chat_id": int(user_id) if user_id.lstrip("-").isdigit() else user_id}, timeout=4).get("result") or {}
    name = display_name(chat)
    if name:
        if db:
            try: db.collection('users').document(user_id).set({'name': name, 'name_full': True}, merge=True)
            except Exception: pass
        LEADERBOARD_NAMES[user_id] = name
        return name
    if legacy:
        LEADERBOARD_NAMES[user_id] = legacy
        return legacy
    LB_NAME_FAIL[user_id] = time.time()
    return ""


def leaderboard_name(user_id):
    return lb_lookup_name(user_id) or f"User {str(user_id)[-4:]}"


def lb_resolve_names(user_ids):
    """Look up many names at the same time (slow Telegram lookups no longer add up one by one)."""
    ids = list(dict.fromkeys(str(u) for u in user_ids))
    if not ids:
        return {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        return dict(zip(ids, pool.map(leaderboard_name, ids)))


LB_ICONS = {"title": "5208541126583136130", "date": "5451732530048802485", "otp": "5253742260054409879", "people": "5372926953978341366",
            "me": "5373012449597335010", "clock": "5413704112220949842", 1: "5440539497383087970", 2: "5447203607294265305", 3: "5453902265922376865"}
lb_totals = {k: {"period": None, "total": 0, "uids": set()} for k in LB_KINDS}
lb_totals_lock = threading.Lock()
ADMIN_LB_KIND = {}  # admin chat id -> which leaderboard (weekly/daily) the settings screen is editing


def lb_totals_get(kind="weekly"):
    """(total OTPs, receivers) of the current period. Read once per period, then kept up to date in memory."""
    key, _ = weekly_period(kind=kind)
    tot = lb_totals[kind]
    with lb_totals_lock:
        if tot["period"] != key:
            total, uids = 0, set()
            if db is not None:
                try:
                    for doc in weekly_users(db, key, kind).stream():
                        count = (doc.to_dict() or {}).get("count", 0)
                        if count > 0:
                            total += count
                            uids.add(str(doc.id))
                except Exception as exc:
                    logger.error('Leaderboard totals read failed | %s', exc)
            tot.update(period=key, total=total, uids=uids)
        return tot["total"], len(tot["uids"])


def lb_totals_add(user_id):
    for kind in LB_KINDS:
        key, _ = weekly_period(kind=kind)
        tot = lb_totals[kind]
        with lb_totals_lock:
            if tot["period"] == key:  # otherwise the next read loads it (and already includes this OTP)
                tot["total"] += 1
                tot["uids"].add(str(user_id))


LB_CACHE = {k: {"sig": None, "t": 0.0, "rows": [], "total": 0, "receivers": 0} for k in LB_KINDS}
LB_CACHE_LOCK = threading.Lock()


def lb_board_data(now=None, max_age=20, kind="weekly"):
    """Top users + totals. Built once and reused for 20 seconds, so opening the board is instant."""
    cfg = lb_config(kind)
    period, reset_at = weekly_period(now, kind)
    top_n = max(1, min(int(cfg["top_n"]), 50))
    min_count = int(cfg["min_count"])
    sig = (period, top_n, min_count)
    with LB_CACHE_LOCK:
        cache = LB_CACHE[kind]
        if now is None and cache["sig"] == sig and time.time() - cache["t"] < max_age:
            return cache
        rows = []
        for doc in weekly_users(db, period, kind).order_by('count', direction='DESCENDING').limit(top_n).stream():
            count = (doc.to_dict() or {}).get('count', 0)
            if count > 0 and count >= min_count:
                rows.append({"uid": str(doc.id), "count": count})
        names = lb_resolve_names([r["uid"] for r in rows])
        for r in rows:
            r["name"] = names.get(r["uid"]) or f"User {r['uid'][-4:]}"
        total, receivers = lb_totals_get(kind)
        fresh = {"sig": sig, "t": time.time(), "rows": rows, "total": total, "receivers": receivers}
        if now is None:
            cache.update(fresh)
            return cache
        return fresh


def lb_bar(count, top, width=10):
    """Small progress bar: how close a player is to the leader."""
    filled = max(1, round(width * count / top)) if top else 0
    return "▰" * filled + "▱" * (width - filled)


def leaderboard_text(db, now=None, viewer_id=None, kind="weekly"):
    cfg = lb_config(kind)
    period, reset_at = weekly_period(now, kind)
    step = lb_interval(cfg)
    daily = step == timedelta(hours=24)
    top_n = max(1, min(int(cfg["top_n"]), 50))
    emo = lambda key, char: f'<tg-emoji emoji-id="{LB_ICONS[key]}">{char}</tg-emoji>'
    custom_title = str(cfg.get("title") or "").strip()
    if not custom_title or custom_title == "TOP {n} OTP USERS":
        title = "DAILY OTP CHAMPIONS" if kind == "daily" else "WEEKLY OTP CHAMPIONS"
    else:
        title = html.escape(custom_title.replace('{n}', str(top_n)), quote=False)
    when = "today" if daily else "in this period"
    start = reset_at - step
    sub = f"Today · {start:%d %b %Y}" if daily else f"{start:%d %b} – {reset_at - timedelta(seconds=1):%d %b %Y}"
    rule = "━" * 22
    lines = [f'{emo("title", "🎉")} <b>{title}</b>', f'<i>{sub}</i>', rule, '']
    if db is None:
        lines.append('<i>Leaderboard is temporarily unavailable. Please try again later.</i>')
        return '\n'.join(lines)
    data = lb_board_data(now, kind=kind)
    rows = data["rows"]
    lines += ['<blockquote>' + f'{emo("otp", "✉️")} <b>{data["total"]:,}</b> OTPs received\n{emo("people", "👥")} <b>{data["receivers"]:,}</b> receivers' + '</blockquote>', '']
    rewards = cfg["rewards"] if cfg.get("rewards_on") else []
    leader = rows[0]["count"] if rows else 0
    viewer_rank, viewer_count = None, 0
    for rank, row in enumerate(rows, 1):
        name = html.escape(row["name"], quote=False)
        id_part = f' (<code>{html.escape(row["uid"])}</code>)' if cfg["show_id"] else ''
        prize = f'  ·  🎁 {rewards[rank - 1]:g} TK' if rank <= len(rewards) and rewards[rank - 1] > 0 else ''
        if viewer_id is not None and row["uid"] == str(viewer_id):
            viewer_rank, viewer_count = rank, row["count"]
        if rank <= 3:  # podium
            lines.append(f'{emo(rank, {1: "🥇", 2: "🥈", 3: "🥉"}[rank])} <b>{name}</b>{id_part}')
            lines.append(f'<blockquote>{emo("otp", "✉️")} <b>{row["count"]:,}</b> OTPs{prize}\n{lb_bar(row["count"], leader)}</blockquote>')
        else:
            if rank == 4:
                lines.append('')
                tail = []
            tail.append(f'<b>{rank}</b>  {name}{id_part} — <b>{row["count"]:,}</b>{prize}')
    if rows and len(rows) > 3:
        lines.append('<blockquote>' + '\n'.join(tail) + '</blockquote>')
    if not rows:
        lines.append(f'<i>No OTPs received {when} yet. Be the first!</i>')
    lines += ['', rule]
    if viewer_id is not None:
        if not viewer_count:
            try:
                viewer_count = int((weekly_users(db, period, kind).document(str(viewer_id)).get().to_dict() or {}).get("count", 0))
            except Exception:
                viewer_count = 0
        if viewer_rank == 1:
            you = f'You are leading with {viewer_count:,} OTPs. Keep going!'
        elif viewer_rank:
            you = f'You are #{viewer_rank} with {viewer_count:,} OTPs. {rows[viewer_rank - 2]["count"] - viewer_count + 1:,} more to pass #{viewer_rank - 1}.'
        elif viewer_count > 0:
            need = (rows[-1]["count"] - viewer_count + 1) if len(rows) >= top_n else 0
            you = f'You have {viewer_count:,} OTPs.' + (f' {need:,} more to reach the top {top_n}.' if need > 0 else '')
        else:
            you = f'You have not received any OTP {when}.'
        lines += [f'{emo("me", "👤")} <i>{you}</i>', '']
    stamp = datetime.now(BANGLADESH) if now is None else now.astimezone(BANGLADESH)
    lines.append(f'{emo("clock", "⏰")} <i>Live · updated {stamp:%I:%M %p}, refreshes every 60s</i>')
    if cfg["show_reset"]:
        lines.append(f'<i>Next reset: {reset_at:%d %b %Y, %H:%M} (Bangladesh)</i>')
    return '\n'.join(lines)


# ---- Leaderboard admin settings: screen, input checks, rewards ----
LB_PROMPTS = {
    "interval": "⏱ <b>Reset Interval</b>\n\nSend how often the leaderboard resets:\n• Days: <code>7</code> or <code>3</code>\n• Hours: <code>12h</code>\n\n(Minimum 1 hour, maximum 365 days)",
    "time": "🕒 <b>Reset Time</b>\n\nSend the reset time of day (Bangladesh time, 24-hour):\n<code>00:00</code> or <code>21:30</code>",
    "top": "🔢 <b>Top Users Shown</b>\n\nSend how many users to show (1 to 50):",
    "min": "📉 <b>Minimum OTPs</b>\n\nSend the minimum OTP count a user needs to appear (1 to 1000):",
    "title": "✏️ <b>Title</b>\n\nSend the new title. Use <code>{n}</code> for the number of users.\nExample: <code>TOP {n} OTP USERS</code>\nSend <code>auto</code> to use the automatic title (Today's Top OTP Receivers).",
    "rewards": "🎁 <b>Rewards</b>\n\nSend the reward amount (TK) for rank 1, 2, 3 ... separated by commas.\nExample: <code>50,30,20</code> gives 50 TK to 1st, 30 TK to 2nd, 20 TK to 3rd.\n\nSend <code>0</code> to clear all rewards.",
}


def lb_settings_text(kind="weekly"):
    cfg = lb_config(kind)
    _, reset_at = weekly_period(kind=kind)
    onoff = lambda v: "🟢 ON" if v else "🔴 OFF"
    rewards = ", ".join(f"#{i + 1}: {r:g} TK" for i, r in enumerate(cfg["rewards"])) or "not set"
    anchor = lb_anchor(cfg)
    return render_body_text(
        f"🏆 <b>{LB_KINDS[kind]['label'].upper()} LEADERBOARD SETTINGS</b>\n{DIVIDER}\n"
        f"Leaderboard: <b>{onoff(cfg['on'])}</b>\n"
        f"Reset every: <b>{lb_interval_text(cfg)}</b>\n"
        f"Reset time: <b>{anchor:%H:%M}</b> (Bangladesh)\n"
        f"This period ends: <b>{reset_at:%d %b %Y, %H:%M}</b>\n"
        f"Top users shown: <b>{cfg['top_n']}</b>\n"
        f"Minimum OTPs: <b>{cfg['min_count']}</b>\n"
        f"Show user ID: <b>{onoff(cfg['show_id'])}</b>\n"
        f"Show reset info: <b>{onoff(cfg['show_reset'])}</b>\n"
        f"Title: <code>{html.escape(str(cfg['title'] or '(automatic)'))}</code>\n"
        f"Rewards: <b>{onoff(cfg['rewards_on'])}</b>\n"
        f"Reward list: {rewards}\n{DIVIDER}\n"
        f"<i>Changing interval or time starts a new period (no rewards are paid for it).</i>"
    )


def lb_settings_keyboard(kind="weekly"):
    cfg = lb_config(kind)
    def tog(label, key, cb, icon):
        return {"text": f"{label}: {'ON' if cfg[key] else 'OFF'}", "icon_custom_emoji_id": icon, "callback_data": cb, "style": "success" if cfg[key] else "danger"}
    def btn(label, cb, icon, style="primary"):
        return {"text": label, "icon_custom_emoji_id": icon, "callback_data": cb, "style": style}
    return {"inline_keyboard": [
        [tog("Leaderboard", "on", "lbs_on", "6221939111045895344")],
        [btn("Reset Interval", "lbs_interval", "5386367538735104399"), btn("Reset Time", "lbs_time", "5231012545799666522")],
        [btn("Top Users", "lbs_top", "5420145051336485498"), btn("Minimum OTPs", "lbs_min", "6030656587830399914")],
        [tog("Show ID", "show_id", "lbs_id", "5193063022226086560"), tog("Reset Info", "show_reset", "lbs_reset", "5391032818111363540")],
        [btn("Edit Title", "lbs_title", "5443038326535759644")],
        [tog("Rewards", "rewards_on", "lbs_rew", "6230890896632582505"), btn("Set Rewards", "lbs_rewards", "5332455502917949981")],
        [btn("Reset Now", "lbs_reset_ask", "6222095018358740369", "danger")],
        [btn("Back", "lb_main", "5267490665117275176", "danger")]
    ]}


def lb_keep_period(cfg, kind="weekly"):
    """After an interval/time change: treat the new period as already checked, so nothing is paid for it."""
    cfg["last_period"] = weekly_period(kind=kind)[0]


def lb_apply_input(field, text, kind="weekly"):
    """Check and save one leaderboard setting. Returns (ok, error text)."""
    cfg = lb_config(kind)
    text = text.strip()
    try:
        if field == "interval":
            t = text.lower().replace(" ", "")
            hours = float(t[:-1]) if t.endswith("h") else float(t) * 24
            if not (1 <= hours <= 8760):
                return False, "Use 1 hour to 365 days."
            cfg["interval_hours"] = round(hours, 2)
            lb_keep_period(cfg, kind)
        elif field == "time":
            m = re.fullmatch(r'(\d{1,2})(?::(\d{2}))?', text)
            if not m or int(m.group(1)) > 23 or int(m.group(2) or 0) > 59:
                return False, "Send a time like 00:00 or 21:30."
            cfg["anchor"] = lb_anchor(cfg).replace(hour=int(m.group(1)), minute=int(m.group(2) or 0), second=0, microsecond=0).isoformat()
            lb_keep_period(cfg, kind)
        elif field == "top":
            n = int(text)
            if not 1 <= n <= 50:
                return False, "Send a number from 1 to 50."
            cfg["top_n"] = n
        elif field == "min":
            n = int(text)
            if not 1 <= n <= 1000:
                return False, "Send a number from 1 to 1000."
            cfg["min_count"] = n
        elif field == "title":
            if text.lower() == "auto":
                cfg["title"] = ""
            elif not 1 <= len(text) <= 60:
                return False, "Title must be 1 to 60 characters."
            else:
                cfg["title"] = text
        elif field == "rewards":
            if text.lower() in ("0", "off", "clear"):
                cfg["rewards"] = []
                cfg["rewards_on"] = False
            else:
                amounts = [float(x) for x in text.replace(" ", "").split(",") if x != ""]
                if not amounts or len(amounts) > 20 or any(a != a or a < 0 or a > 100000 for a in amounts):
                    return False, "Send amounts like 50,30,20 (up to 20 ranks)."
                cfg["rewards"] = amounts
        else:
            return False, "Unknown setting."
    except ValueError:
        return False, "Invalid value, please try again."
    save_db()
    return True, ""


def pay_leaderboard_rewards(period, cfg, kind="weekly"):
    """Pay the configured reward to the top users of a finished period."""
    rewards = list(cfg.get("rewards", []))
    if db is None or not rewards:
        return
    paid_users, paid_total, rank = 0, 0.0, 0
    for doc in weekly_users(db, period, kind).order_by('count', direction='DESCENDING').limit(len(rewards)).stream():
        count = doc.to_dict().get('count', 0)
        if count <= 0 or count < int(cfg.get("min_count", 1)):
            continue
        amount = float(rewards[rank])
        rank += 1
        if amount <= 0:
            continue
        try:
            uid = int(doc.id)
            update_balance(uid, amount)
            send_message(uid, render_body_text(f"🏆 <b>{LB_KINDS[kind]['label']} Leaderboard Reward</b>\nYou finished <b>#{rank}</b> with <b>{count} OTP</b>.\n🎁 <b>+{amount:g} TK</b> added to your balance."))
            paid_users += 1
            paid_total += amount
        except Exception as exc:
            logger.error('Leaderboard reward failed | User: %s | %s', doc.id, exc)
    send_message(OWNER_ID, render_body_text(f"🏆 <b>{LB_KINDS[kind]['label']} leaderboard period finished</b>\nPeriod: <code>{period}</code>\nRewards paid: <b>{paid_users}</b> users, <b>{paid_total:g} TK</b> total"))


lb_period_lock = threading.Lock()


def leaderboard_period_check():
    """When a period ends, pay rewards (if ON) once. The new period is saved first so a restart cannot pay twice."""
    for kind in LB_KINDS:
        with lb_period_lock:
            cfg = lb_config(kind)
            key, _ = weekly_period(kind=kind)
            last = cfg.get("last_period") or ""
            if last == key:
                continue
            cfg["last_period"] = key
            save_db()
        if last and cfg.get("rewards_on") and cfg.get("rewards"):
            pay_leaderboard_rewards(last, cfg, kind)
        if last and kind == "weekly":
            try: ph_champion_close(last)
            except Exception as exc: logger.error('Champion streak failed | %s', exc)


def leaderboard_period_thread():
    while True:
        try:
            leaderboard_period_check()
        except Exception as exc:
            logger.error('Leaderboard period check failed | %s', exc)
        time.sleep(30)


# ==========================================
# Configuration (Token & Owner ID)
# ==========================================
TOKEN = str(BOT_TOKEN).strip()   # set in the BOT SETTINGS block at the top of this file
if not re.match(r"^\d{5,}:[A-Za-z0-9_-]{30,}$", TOKEN):
    logger.error("BOT_TOKEN at the top of this file is missing or invalid.")
    raise SystemExit(1)
BASE_URL = f"https://api.telegram.org/bot{TOKEN}"
FILE_URL = f"https://api.telegram.org/file/bot{TOKEN}/"

OWNER_ID = int(re.sub(r"\D", "", os.environ.get("OWNER_ID", "")) or 6049009725)   # your Telegram user id (env OWNER_ID overrides)
BOT_USERNAME = "@AlaminPremiumNumX0007_bot"  # live bot (test bot was @viptest07_bot) - overwritten by getMe at startup
BOT_NAME_OVERRIDE = "PS NUMBER"   # shown in the welcome message etc. instead of the old name. Leave "" to use the bot's Telegram name.
BOT_DISPLAY_NAME = "Bot"  # overwritten by getMe (first_name) at startup - always the real connected bot's name
DB_FILE = "bot_data.json"

# ==========================================
# Premium Emoji Database
# ==========================================
PEM = {
    "ok": '<tg-emoji emoji-id="6217575613251719126">✅</tg-emoji>',
    "no": '<tg-emoji emoji-id="6224185666704511761">❌</tg-emoji>',
    "warn": '<tg-emoji emoji-id="6222095018358740369">⚠️</tg-emoji>',
    "admin": '<tg-emoji emoji-id="5231200819986047254">📊</tg-emoji>',
    "user": '<tg-emoji emoji-id="5352861489541714456">👤</tg-emoji>',
    "file": '<tg-emoji emoji-id="6026239398650056451">📁</tg-emoji>',
    "rocket": '<tg-emoji emoji-id="6221996895535896347">🚀</tg-emoji>',
    "graph": '<tg-emoji emoji-id="6221939111045895344">📊</tg-emoji>',
    "money": '<tg-emoji emoji-id="5332455502917949981">💸</tg-emoji>',
    "gift": '<tg-emoji emoji-id="6230890896632582505">🎁</tg-emoji>',
    "msg": '<tg-emoji emoji-id="5443038326535759644">💬</tg-emoji>',
    "gear": '<tg-emoji emoji-id="5341715473882955310">⚙️</tg-emoji>',
    "link": '<tg-emoji emoji-id="5271604874419647061">🔗</tg-emoji>',
    "trash": '<tg-emoji emoji-id="5445267414562389170">🗑</tg-emoji>',
    "upload": '<tg-emoji emoji-id="5445355530111437729">📤</tg-emoji>',
    "world": '<tg-emoji emoji-id="5336972142066047577">🌐</tg-emoji>',
    "lock": '<tg-emoji emoji-id="5353022963132174959">🔐</tg-emoji>',
    "phone": '<tg-emoji emoji-id="6026114299137626957">📱</tg-emoji>',
    "num": '<tg-emoji emoji-id="6030656587830399914">🔢</tg-emoji>',
    "pin": '<tg-emoji emoji-id="5391032818111363540">📍</tg-emoji>',
    "star": '<tg-emoji emoji-id="5325547803936572038">✨</tg-emoji>',
    "hi": '<tg-emoji emoji-id="5246815495713207687">👋</tg-emoji>'
}

GLOBAL_BODY_EMOJIS = {
    "➖": "5870818207383686839", "🚫": "5240241223632954241", "😒": "5334763399299506604",
    "🖥": "5282843764451195532", "🌐": "5447410659077661506", "🌟": "6224008512188452721",
    "🕓": "5336983442125001376", "⌛": "5386367538735104399", "💬": "5443038326535759644",
    "🔐": "5337255927735163754", "🍏": "6026114299137626957", "❔": "5336850036145823599",
    "⚠️": "6222095018358740369", "🔥": "6221958163520819301", "💸": "5332455502917949981",
    "🥚": "5348390922507817684", "👨‍⚖": "5334763399299506604", "🐁": "5348494358205207761",
    "🧻": "5348486915026884464", "⚗": "5346311574221000149", "🛴": "5348075478634766440",
    "📊": "5231200819986047254", "🔢": "6030656587830399914", "👤": "5352861489541714456",
    "📁": "6026239398650056451", "🚀": "6221996895535896347", "💎": "6222089370476746321",
    "📍": "5391032818111363540", "👋": "5246815495713207687", "✅": "6217575613251719126",
    "1️⃣": "5352651766288652742", "2️⃣": "5355186458418257716", "3️⃣": "5352867219028091093",
    "4️⃣": "5352566657216714037", "5️⃣": "5353086880835474989", "6️⃣": "5354859211975071385",
    "7️⃣": "5352859127309707652", "8️⃣": "5352957533600389988", "9️⃣": "5353060913463204207",
    "🔤": "5352727417842606016", "📣": "5424818078833715060", "📤": "5445355530111437729",
    "✨": "5325547803936572038", "🔹": "6025825239248670891", "🎙": "5294339927318739359",
    "💴": "5197161121106123533", "📅": "5352585194295564660", "📴": "5352974971167611327",
    "✏️": "5395444784611480792", "📱": "6026114299137626957", "🔗": "5271604874419647061",
    "❌": "6224185666704511761", "⚙️": "5341715473882955310", "🫂": "5420145051336485498",
    "➕": "5397916757333654639", "🗑": "5445267414562389170", "🎁": "6230890896632582505",
    "➤": "5420618897898381296", "🏢": "5420156334215565595", "💳": "5445353829304387411",
    "📝": "5444856076954520455", "🛡": "5251203410396458957", "🤝": "6035033893944430595",
    "💰": "6221736233970700254", "👀": "6222116634929140568", "🕹": "5193100774988617665",
    "🟢": "5416081784641168838", "??": "5258208871423425369", "🎨": "5190751148704833975",
    "📂": "5257969839313526622", "🌍": "5780471598922337683", "📌": "6222199583632528412",
    "📢": "5789428375261023681", "🆔": "6030656587830399914", "📈": "6221939111045895344",
    "🔔": "5424818078833715060", "🏦": "5332455502917949981", "🧾": "5444856076954520455",
    "👨‍⚖️": "5334763399299506604", "🔍": "5231012545799666522",
    "🔑": "5197288647275071607"
}

DEFAULT_CUSTOM_MESSAGES = {
    "start": {"text": "╔═══════════╗\n       📊 NUMBER BOT\n╚═══════════╝\n🚀 Welcome to Number & OTP Service\n━━━━━━━━━━━━\n✅ Choose an option below\nto continue using the bot.\n━━━━━━━━━━━━\n💎 Premium OTP Service", "buttons": []},
    "get_number": {"text": f"{PEM['pin']} Select a service:", "buttons": []},
    "select_country": {"text": f"📌 Select a country for {{service}}:", "buttons": []}, 
    "search_number": {"text": "╔═══════════╗\n     🔍 <b>SEARCH NUMBER</b>\n╚═══════════╝\n✅ Enter 3 to 9 digits  \nto search for a number.\n━━━━━━━━━━━━━\n📝 Example:\n➥ 880\n➥ 9227373\n━━━━━━━━━━━━━\n🔍 Fast Number Lookup System", "buttons": []},
    "traffic": {"text": f"{PEM['graph']} <b>Traffic Overview</b>\n\n{PEM['ok']} Available Numbers: {{avail}}\n{PEM['rocket']} Assigned Numbers: {{assigned}}", "buttons": []},
    "refer": {"text": f"➖➖➖➖➖➖➖\n« {PEM['gift']} REFER & EARN »\n➖➖➖➖➖➖➖\n{PEM['link']} YOUR LINK:\n<code>{{ref_link}}</code>\n➖➖➖➖➖➖➖\n{PEM['user']} TOTAL REFERS: <b>{{total_ref}}</b>\n➖➖➖➖➖➖➖\n{PEM['money']} PER REFER: <b>{{ref_reward}} TK</b>\n➖➖➖➖➖➖➖", "buttons": []},
    "withdrawal": {"text": "➖➖➖➖➖➖➖\n《 😒 WITHDRAWAL 》\n➖➖➖➖➖➖➖\n👋 Total Otp: {total_otp}\n➖➖➖➖➖➖➖\n🫂 Total Reffer :{total_ref}\n➖➖➖➖➖➖➖\n📅 BALANCE: {bal}\u09f3\n➖➖➖➖➖➖➖\n🔐 MINIMUM: {min_w} \u09f3\n➖➖➖➖➖➖➖\nSELECT METHOD:", "buttons": []},
    "support": {"text": f"{PEM['msg']} Contact us for any help:", "buttons": []}
}

COCO_EMOJI_GLYPHS = {
    "\ud83d\udd25": "6221958163520819301",
    "\ud83d\ude0d": "6224229677234393348",
    "\ud83d\ude0e": "6221800714314715777",
    "\ud83d\udc49": "6221910901700695001",
    "\ud83d\udc46": "6222062947837940517",
    "\u2705": "6217575613251719126",
    "\ud83e\udd2a": "6222207662466012791",
    "\ud83d\udc80": "6224211805875474665",
    "\u27a1\ufe0f": "6221820660142838830",
    "\ud83d\udc40": "6222116634929140568",
    "\u26a0\ufe0f": "6222095018358740369",
    "\u274c": "6224185666704511761",
    "\u2714\ufe0f": "6224506517941391909",
    "\ud83d\udcc8": "6221939111045895344",
    "\ud83d\udcc9": "6224316916610108722",
    "\u2764\ufe0f\u200d\ud83d\udd25": "6221852528800176938",
    "\ud83d\udcb0": "6221736233970700254",
    "\ud83d\udc79": "6222240153893606670",
    "\ud83d\ude31": "6224138623927717923",
    "\ud83c\udd97": "6223992255737237522",
    "\ud83d\udccc": "6222199583632528412",
    "\ud83d\udc48": "6224490652332201138",
    "\u203c\ufe0f": "6224089042825253392",
    "\ud83d\udea8": "6224175771099861191",
    "\ud83d\ude00": "6222047868207764738",
    "\u263a\ufe0f": "6224495200702566521",
    "\ud83d\ude40": "6221787275362046663",
    "\ud83d\ude32": "6224191525039902785",
    "\ud83d\ude4f": "6224320369763815473",
    "\ud83d\ude0a": "6224516344826565378",
    "\ud83d\ude02": "6222040729972118227",
    "\ud83d\ude42": "6221831152747942414",
    "\ud83e\udd23": "6222066353747006038",
    "\u2639\ufe0f": "6221797995600417840",
    "\u2b07\ufe0f": "6222158609644524016",
    "\ud83d\udc8e": "6222089370476746321",
    "\ud83d\ude80": "6221996895535896347",
    "\u2611\ufe0f": "6222077963043607376",
    "\ud83d\ude04": "6224131532936712601",
    "\ud83e\udd11": "6221731488031838682",
    "\ud83d\udc4d": "6224187053978947955",
    "\ud83d\ude18": "6224383089171238711",
    "\u2764\ufe0f": "6224051217048279293",
    "\ud83c\udf89": "6224161941305169199",
    "\u270c\ufe0f": "6222191006582838391",
    "\ud83d\udc47": "6222198028854367391",
    "\u23e9": "6221762154098332731",
    "\u25c0\ufe0f": "6222046674206857117",
    "\ud83d\udd14": "6224399873903431544",
    "\ud83d\ude10": "6224212643394097266",
    "\ud83d\udea9": "6222089001109558259",
    "\ud83e\udee1": "6224006854331077248",
    "\ud83e\udd7a": "6221899245159454107",
    "\ud83e\udd72": "6222156895952573197",
    "\ud83d\ude0f": "6222280685499978357",
    "\ud83d\ude08": "6221831011014022248",
    "\ud83d\udd20": "6224088931156103350",
    "\u23f0": "6224079155810537724",
    "\ud83c\udf1f": "6224008512188452721",
    "\ud83e\udd29": "6226338424572351677",
    "\ud83d\ude36": "6231133961716765086",
    "\ud83c\udf81": "6230890896632582505",
    "\u23f1": "6231214251835397322",
    "\ud83d\udcaa": "6246757562385961754",
    "\u2935\ufe0f": "6271650466984104447",
    "\ud83d\udc51": "6280650111391373717",
    "\u2934\ufe0f": "6280269744792670231",
    "\ud83e\udd73": "6280737226213036548",
    "\ud83e\udd21": "6325774536746735094",
    "\u25b6\ufe0f": "6336727991841722995",
    "\u2b06\ufe0f": "6334671759068895212",
    "\ud83d\udc4f": "6311994872911892633",
    "\u2709\ufe0f": "6312028412311508214",
    "\ud83e\udef0": "6311799765432539285",
    "\ud83d\udc7d": "6312298162027500315",
    "\ud83e\uddd0": "6136390831457702944",
    "\u26a1\ufe0f": "5456140674028019486",
    "\u2604\ufe0f": "5224607267797606837",
    "\ud83d\udecd": "5229064374403998351",
    "\u26d4\ufe0f": "5260293700088511294",
    "\ud83d\udeab": "5240241223632954241",
    "\u2757\ufe0f": "5274099962655816924",
    "\u2049\ufe0f": "5314504236132747481",
    "\u2753": "5436113877181941026",
    "\ud83c\udf10": "5447410659077661506",
    "\ud83d\udcac": "5443038326535759644",
    "\ud83d\udcad": "5467538555158943525",
    "\ud83d\udcca": "5231200819986047254",
    "\ud83d\udd3c": "5449683594425410231",
    "\ud83d\udd3d": "5447183459602669338",
    "\ud83d\udd6f": "5451882707875276247",
    "\ud83c\udd92": "5222079954421818267",
    "\ud83e\udd78": "5391112412445288650",
    "\ud83e\udee6": "5395444514028529554",
    "\ud83d\udcb5": "5409048419211682843",
    "\ud83d\udcb8": "5233326571099534068",
    "\ud83d\udcb1": "5402186569006210455",
    "\ud83d\udd34": "5411225014148014586",
    "\ud83d\udfe2": "5416081784641168838",
    "\ud83d\udca5": "5276032951342088188",
    "\ud83c\udf99": "5294339927318739359",
    "\ud83c\udfa4": "5224736245665511429",
    "\ud83d\udce3": "5424818078833715060",
    "\ud83e\udd2b": "5431609822288033666",
    "\ud83d\udc4e": "5449875686837726134",
    "\ud83d\udde3\ufe0f": "5460795800101594035",
    "\ud83d\udd0d": "5231012545799666522",
    "\ud83d\udee1": "5251203410396458957",
    "\ud83d\udd17": "5271604874419647061",
    "\ud83d\udda5": "5282843764451195532",
    "\u00a9": "5323442290708985472",
    "\u2139\ufe0f": "5334544901428229844",
    "\u23f8": "5359543311897998264",
    "\ud83d\udcaf": "5341498088408234504",
    "\ud83d\udd04": "5375338737028841420",
    "\ud83d\udd1d": "5415655814079723871",
    "\ud83c\udd95": "5382357040008021292",
    "\ud83d\udd1c": "5440621591387980068",
    "\ud83d\udccd": "5391032818111363540",
    "\u2795": "5397916757333654639",
    "\u2b50\ufe0f": "5438496463044752972",
    "\u2728": "5325547803936572038",
    "\ud83d\uddd1": "5445267414562389170",
    "\ud83d\udd16": "5222444124698853913",
    "\ud83d\udd12": "5296369303661067030",
    "\ud83d\ude2e": "5303479226882603449",
    "\ud83d\udcce": "5305265301917549162",
    "\u2699\ufe0f": "5341715473882955310",
    "\ud83c\udfae": "5361741454685256344",
    "\ud83d\udd08": "5388632425314140043",
    "\u231b": "5386367538735104399",
    "\u2600\ufe0f": "5402477260982731644",
    "\ud83c\udf27": "5399913388845322366",
    "\ud83c\udf1b": "5449569374065152798",
    "\u2744\ufe0f": "5449449325434266744",
    "\ud83c\udf08": "5409109841538994759",
    "\ud83d\udca7": "5393512611968995988",
    "\ud83d\uddd3": "5413879192267805083",
    "\ud83d\udca1": "5422439311196834318",
    "\ud83e\udd47": "5440539497383087970",
    "\ud83e\udd48": "5447203607294265305",
    "\ud83e\udd49": "5453902265922376865",
    "\ud83c\udfb5": "5463107823946717464",
    "\ud83c\udd93": "5406756500108501710",
    "\u270f\ufe0f": "5395444784611480792",
    "\ud83c\udfe0": "5416041192905265756",
    "\ud83d\ude21": "5201875852735820002",
    "\ud83d\ude2d": "5246786551928602150",
    "\ud83e\udd2f": "5474485802199167472",
    "\ud83e\udd2e": "5472430754837313935",
    "\ud83d\udc4b": "5246815495713207687",
    "\ud83e\udea6": "5235682785863153026",
    "\u2620\ufe0f": "5253539825360843975",
    "\ud83e\uddb4": "5291944933295406788",
    "\ud83d\udd2e": "5271810272640643747",
    "\ud83e\uddea": "5258208871423425369",
    "\ud83d\udc7b": "5206523956537865948",
    "\ud83d\udc38": "5269679114163338720",
    "\ud83d\udc08\u200d\u2b1b": "5256041592271157291",
    "\ud83c\udfa9": "5296631769112525274",
    "\ud83e\udde0": "5271912827869737544",
    "\ud83d\udc41": "5472306823555985042",
    "\ud83d\udc45": "5228828091073180670",
    "\ud83c\udf6c": "5229073750317612510",
    "\ud83c\udf6d": "5230974475209554508",
    "\ud83d\udd77": "5280602079285493593",
    "\ud83c\udf43": "5253944419870062295",
    "\ud83c\udf44": "5472427031100667803",
    "\ud83c\udf72": "5289764034801841061",
    "\ud83e\uddf9": "5278491193053822590",
    "\u26b0\ufe0f": "5262944008442754988",
    "\ud83c\udccf": "5298499667569425533",
    "\ud83d\udc9c": "6026236216079290036",
    "\ud83e\ude77": "6023924329673135034",
    "\ud83d\udda4": "6023748399222755438",
    "\ud83e\ude76": "6025929233291809651",
    "\ud83e\udea9": "6023847192060499006",
    "\ud83d\udc83": "6023947878978817963",
    "\ud83e\ude85": "6023934315472097537",
    "\ud83c\udf82": "6023768516849570102",
    "\ud83d\udc9d": "6023903103944758376",
    "\ud83e\uddc1": "6024035973053028770",
    "\ud83c\udf70": "6026025410494469745",
    "\ud83c\udf86": "6023660820544623088",
    "\ud83d\udc90": "6026306335715365949",
    "\ud83c\udf7e": "6025933562618843771",
    "\ud83c\udf29": "6026367225466720832",
    "\ud83d\udeae": "6026322523447103813",
    "\ud83d\udfe3": "6025971719108301187",
    "\u2764": "6023983857919857937",
    "\ud83d\udc5b": "6025936380117389045",
    "\ud83d\udee9": "6023974774064026637",
    "\u23fa": "6026056450223116307",
    "\ud83d\udcf1": "6026189504014979275",
    "\ud83c\udfb8": "6023997945412588120",
    "\ud83c\udfb2": "6026031371909074667",
    "\ud83c\udfb6": "6026196311538143691",
    "\ud83c\udf4f": "6026114299137626957",
    "\ud83d\udcbb": "6026273719733719326",
    "\ud83d\udcf2": "6026092115631543342",
    "\ud83d\udcc1": "6026239398650056451",
    "\u2714": "6025856399236403815",
    "\ud83c\uddfa\ud83c\uddf8": "6026257901369168205",
    "\ud83c\uddec\ud83c\udde7": "6023860961725649448",
    "\u2611": "6025874094501662784",
    "0\u20e3": "6026148577271615272",
    "\u24c2": "6025987404328866192",
    "\ud83c\udfa5": "6026351531656223022",
    "\ud83d\udd39": "6025825239248670891",
    "\ud83d\udd3b": "6026034017608930629",
    "\ud83d\udfe1": "6025833352441893055",
    "\ud83c\udd94": "6030656587830399914",
    "\u3030": "6030740696174956644",
    "\ud83c\udf4e": "6030826251923493881",
    "\u2615": "6030368554438627536",
    "\ud83d\udd3a": "6030687219537154393",
    "\ud83e\udde9": "6030802547998986847",
    "\ud83e\udeaa": "6030753228889526497",
    "\u2b50": "6030656914247914196",
    "\u2620": "6032967748387082401",
    "\u26c8": "6033113330598548160",
    "\ud83e\udd1d": "6035033893944430595",
    "\ud83d\ude97": "5785109764170060865",
    "\ud83e\udde6": "5783164994388497098",
    "\ud83c\udf6a": "5782979086729089520",
    "\ud83c\udf84": "5782689975300526552",
    "\u2603": "5782853931382084496",
    "\ud83c\udf8f": "5783032382978266111",
    "\u2744": "5785001342015639723",
    "\ud83c\udf87": "5782656891167445075",
    "\ud83c\udf28": "5782680182775092318",
    "\u26f8": "5783091924109889751",
    "\ud83e\udd76": "5784911109047717898",
    "\u26c4\ufe0f": "5782897340616544443",
    "\ud83d\udcb6": "5197369495739455200",
    "\ud83e\ude99": "5377505475015235101",
    "\ud83d\udcb7": "5377775044342599336",
    "\ud83d\udcb4": "5197161121106123533",
    "\u26cf": "5197371802136892976",
    "\ud83d\udcb3": "5445353829304387411",
    "\ud83d\udce5": "5443127283898405358",
    "\ud83d\udce4": "5445355530111437729",
    "\u270d\ufe0f": "5197269100878907942",
    "\ud83d\uddfa": "5330320040883411678",
    "\ud83d\udeeb": "5201691993775818138",
    "\ud83c\udfaf": "5310278924616356636",
    "\ud83e\uddfe": "5444856076954520455",
    "\ud83e\udea3": "5399909394525737759",
    "\ud83c\udf0e": "5224450179368767019",
    "\ud83d\udc3b": "5411089297476441876",
    "\ud83d\udc02": "5411233191765759009",
    "\ud83d\udcc7": "5332724926216428039",
    "\ud83e\uddee": "5303214794336125778",
    "\u2197\ufe0f": "5429651785352501917",
    "\ud83d\uded2": "5312361253610475399",
    "\u2696\ufe0f": "5400250414929041085",
    "\ud83d\udc33": "5400362079783770689",
    "\ud83c\udf40": "5305699699204837855",
    "\ud83d\udc37": "5312123810638483121",
    "\u2194\ufe0f": "5271837459783638319",
    "\ud83c\udfe6": "5332455502917949981",
    "\ud83d\udd2d": "5379999674193172777",
    "\ud83e\uddf2": "5377535110289576661",
    "\ud83d\udcbc": "5445221832074483553",
    "\ud83d\uddbc": "5262517101578443800",
    "\ud83c\udff7": "5240228673738527951"
}
# Keys above are written as UTF-16 surrogate pairs; join them into real emoji so they can match text.
# setdefault keeps any mapping that already worked.
for _glyph, _eid in COCO_EMOJI_GLYPHS.items():
    GLOBAL_BODY_EMOJIS.setdefault(_glyph.encode("utf-16", "surrogatepass").decode("utf-16"), _eid)

LEGACY_DEFAULT_MESSAGES = DEFAULT_CUSTOM_MESSAGES
DEFAULT_CUSTOM_MESSAGES = premium_defaults()
GLOBAL_BODY_EMOJIS["🏆"] = "6221939111045895344"

# ==========================================
# Firebase Mode
#   "local" = TEST: at start, Firebase data is copied to a local file (firebase_local.json).
#             After that the bot only uses the local copy and NEVER writes to Firebase.
#   "live"  = NORMAL: the bot reads and writes Firebase directly.
# ==========================================
FIREBASE_MODE = "offline" if ("--test" in sys.argv or os.environ.get("TEST_MODE", "").strip().lower() in ("1", "true", "yes")) else "live"
#   "offline" = TEST (run:  python app.py --test): Firebase is never contacted, all data stays in local files.
LOCAL_DB_FILE = "firebase_local.json"


class _LocalIncrement:
    def __init__(self, value): self.value = value


class _LocalFirestore:
    """Stands in for the firestore module while FIREBASE_MODE is "local"."""
    Increment = _LocalIncrement
    SERVER_TIMESTAMP = "__SERVER_TIMESTAMP__"


class _LocalDoc:
    def __init__(self, doc_id, data):
        self.id = doc_id
        self._data = data
        self.exists = data is not None

    def to_dict(self):
        return deepcopy(self._data) if self._data is not None else None


class _LocalDocRef:
    def __init__(self, store, path, doc_id):
        self._store, self._path, self.id = store, path, doc_id

    def get(self):
        with self._store.lock:
            data = self._store.data.get(self._path, {}).get(self.id)
            return _LocalDoc(self.id, deepcopy(data) if data is not None else None)

    def set(self, data, merge=False):
        self._store.write(self._path, self.id, data, merge)

    def update(self, data):
        self._store.write(self._path, self.id, data, True)

    def collection(self, name):
        return _LocalCollection(self._store, f"{self._path}/{self.id}/{name}")


class _LocalQuery:
    def __init__(self, store, path, order=None, desc=False, max_rows=None, keys_only=False, filters=()):
        self._store, self._path = store, path
        self._order, self._desc, self._max, self._keys_only, self._filters = order, desc, max_rows, keys_only, tuple(filters)

    def _copy(self, **changes):
        args = {"order": self._order, "desc": self._desc, "max_rows": self._max, "keys_only": self._keys_only, "filters": self._filters}
        args.update(changes)
        return _LocalQuery(self._store, self._path, **args)

    def order_by(self, field, direction="ASCENDING"):
        return self._copy(order=field, desc=str(direction).upper().startswith("DESC"))

    def limit(self, n):
        return self._copy(max_rows=n)

    def select(self, fields):
        return self._copy(keys_only=True)

    def where(self, field, op, value):
        return self._copy(filters=self._filters + ((field, op, value),))

    def stream(self):
        with self._store.lock:
            rows = [(k, deepcopy(v)) for k, v in self._store.data.get(self._path, {}).items()]
        for field, op, value in self._filters:
            if op in ("==", "="):
                rows = [r for r in rows if r[1].get(field) == value]
        if self._order:
            rows = [r for r in rows if r[1].get(self._order) is not None]
            try: rows.sort(key=lambda r: r[1][self._order], reverse=self._desc)
            except TypeError: rows.sort(key=lambda r: str(r[1][self._order]), reverse=self._desc)
        if self._max is not None:
            rows = rows[:self._max]
        return [_LocalDoc(k, {} if self._keys_only else v) for k, v in rows]


class _LocalCollection(_LocalQuery):
    def document(self, doc_id):
        return _LocalDocRef(self._store, self._path, str(doc_id))


class _LocalBatch:
    def __init__(self, store):
        self._store, self._ops = store, []

    def set(self, ref, data, merge=False):
        self._ops.append((ref, data, merge))

    def update(self, ref, data):
        self._ops.append((ref, data, True))

    def commit(self):
        for ref, data, merge in self._ops:
            ref.set(data, merge=merge)
        self._ops = []


class LocalDB:
    """Small local copy of the Firestore parts this bot uses (users, settings, withdrawals, leaderboards)."""
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.data = {}
        self.dirty = False
        self._load_file()
        threading.Thread(target=self._flusher, daemon=True).start()

    @staticmethod
    def _encode(obj):
        if isinstance(obj, datetime):
            return {"__ts__": obj.isoformat()}
        return str(obj)

    @staticmethod
    def _decode(obj):
        if isinstance(obj, dict) and len(obj) == 1 and "__ts__" in obj:
            try:
                ts = datetime.fromisoformat(obj["__ts__"])
                return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
            except Exception:
                return obj["__ts__"]
        return obj

    def _load_file(self):
        if os.path.exists(self.path):
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    self.data = json.load(f, object_hook=self._decode)
            except Exception as exc:
                logger.error('Local Firebase copy unreadable | %s', exc)
                self.data = {}

    def flush(self):
        with self.lock:
            if not self.dirty: return
            self.dirty = False
            try:
                tmp = self.path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(self.data, f, default=self._encode)
                os.replace(tmp, self.path)
            except Exception as exc:
                self.dirty = True
                logger.error('Local Firebase copy save failed | %s', exc)

    def _flusher(self):
        while True:
            time.sleep(3)
            self.flush()

    def write(self, path, doc_id, new_data, merge):
        with self.lock:
            coll = self.data.setdefault(path, {})
            doc = coll.get(doc_id) if merge else None
            doc = doc if isinstance(doc, dict) else {}
            for key, val in new_data.items():
                if isinstance(val, _LocalIncrement):
                    cur = doc.get(key, 0)
                    val = (cur if isinstance(cur, (int, float)) else 0) + val.value
                elif val == _LocalFirestore.SERVER_TIMESTAMP:
                    val = datetime.now(timezone.utc)
                doc[key] = deepcopy(val)
            coll[doc_id] = doc
            self.dirty = True
        try: _data_channel_dirty.set()
        except NameError: pass

    def count(self):
        with self.lock:
            return sum(len(v) for v in self.data.values())

    def collection(self, name):
        return _LocalCollection(self, name)

    def batch(self):
        return _LocalBatch(self)

    def pull_from(self, real):
        """One-way copy Firebase -> local (reads only). The old local copy is replaced only if everything was read."""
        fresh = {}
        for name in ("settings", "users", "withdrawals"):
            fresh[name] = {d.id: d.to_dict() for d in real.collection(name).stream()}
        for period_ref in real.collection("otp_leaderboards").list_documents():
            fresh[f"otp_leaderboards/{period_ref.id}/users"] = {
                d.id: d.to_dict() for d in period_ref.collection("users").stream()}
        for period_ref in real.collection("otp_daily_leaderboards").list_documents():
            fresh[f"otp_daily_leaderboards/{period_ref.id}/users"] = {
                d.id: d.to_dict() for d in period_ref.collection("users").stream()}
        with self.lock:
            self.data = fresh
            self.dirty = True
        self.flush()


# ==========================================
# Database (Supabase)
#   Live mode : all data is loaded from Supabase at start, reads come from memory (fast, free),
#               every change is saved to Supabase within about a second.
#   Test mode : python app.py --test  -> Supabase is never contacted, data stays in firebase_local.json
# ==========================================
class SupabaseDB(LocalDB):
    """Firestore-style store kept in one Supabase table (path, id, data jsonb)."""
    PAGE = 1000

    def __init__(self, url, key, table="bot_docs"):
        self.url = url.rstrip("/")
        self.table = table
        self.endpoint = f"{self.url}/rest/v1/{table}"
        self.headers = {"apikey": key, "Content-Type": "application/json"}
        if key.startswith("eyJ"):                      # legacy JWT keys also go in Authorization
            self.headers["Authorization"] = "Bearer " + key
        self.http = requests.Session()
        self.path = None
        self.lock = threading.RLock()
        self.data = {}
        self.dirty = False
        self._pending = set()
        self._last_err = 0.0
        self._load_file()
        atexit.register(self.flush)
        threading.Thread(target=self._flusher, daemon=True).start()

    @staticmethod
    def _explain(resp):
        text = (resp.text or "")[:300]
        if resp.status_code in (401, 403):
            return "Supabase rejected the key (use the service_role key) | " + text
        if resp.status_code == 404 or "PGRST205" in text or "42P01" in text:
            return "Table not found - run the SQL from the top of this file in Supabase SQL Editor | " + text
        return f"Supabase error {resp.status_code} | {text}"

    def _load_file(self):
        data, offset, total = {}, 0, 0
        while True:
            rows = None
            for attempt in range(3):
                try:
                    r = self.http.get(self.endpoint, headers=self.headers, timeout=60, params={
                        "select": "path,id,data", "order": "path.asc,id.asc",
                        "limit": self.PAGE, "offset": offset})
                    if r.status_code >= 400:
                        raise RuntimeError(self._explain(r))
                    rows = json.loads(r.text, object_hook=self._decode)
                    break
                except Exception:
                    if attempt == 2:
                        raise
                    time.sleep(2)
            for row in rows:
                data.setdefault(row["path"], {})[row["id"]] = row["data"] if isinstance(row["data"], dict) else {}
            total += len(rows)
            if len(rows) < self.PAGE:
                break
            offset += self.PAGE
        self.data = data
        self.loaded = total

    def count(self):
        with self.lock:
            return sum(len(v) for v in self.data.values())

    def write(self, path, doc_id, new_data, merge):
        LocalDB.write(self, path, doc_id, new_data, merge)
        with self.lock:
            self._pending.add((path, doc_id))
        _data_channel_dirty.set()

    def _flusher(self):
        while True:
            time.sleep(1)
            try:
                self.flush()
            except Exception as exc:
                logger.error('Supabase flush crashed | %s', exc)

    def flush(self):
        with self.lock:
            keys = [k for k in self._pending if k[1] in self.data.get(k[0], {})]
            self._pending.clear()
            now = datetime.now(timezone.utc).isoformat()
            rows = [{"path": p, "id": i, "data": deepcopy(self.data[p][i]), "updated_at": now} for p, i in keys]
        batches, cur, size = [], [], 0
        for row in rows:                                   # small requests: max 200 rows or about 1.5 MB
            js = json.dumps(row, default=self._encode)
            if cur and (len(cur) >= 200 or size + len(js) > 1500000):
                batches.append(cur)
                cur, size = [], 0
            cur.append((row, js))
            size += len(js)
        if cur:
            batches.append(cur)
        ok = True
        for batch in batches:
            try:
                body = "[" + ",".join(js for _, js in batch) + "]"
                r = self.http.post(self.endpoint, params={"on_conflict": "path,id"}, timeout=60,
                                   headers={**self.headers, "Prefer": "resolution=merge-duplicates,return=minimal"},
                                   data=body.encode("utf-8"))
                if r.status_code >= 400:
                    raise RuntimeError(self._explain(r))
            except Exception as exc:
                ok = False
                with self.lock:
                    self._pending.update((row["path"], row["id"]) for row, _ in batch)
                if time.time() - self._last_err > 30:
                    self._last_err = time.time()
                    logger.error('Supabase save failed, will retry | %s', exc)
        return ok

    # Big text (the bot's local stock file) is stored in pieces so one request never gets huge.
    BLOB_CHUNK = 400000

    def put_blob(self, name, text):
        parts = [text[i:i + self.BLOB_CHUNK] for i in range(0, len(text), self.BLOB_CHUNK)] or [""]
        coll = self.collection("local_state")
        for i, part in enumerate(parts):
            coll.document(f"{name}_{i:04d}").set({"part": part})
        coll.document(f"{name}_meta").set({"parts": len(parts), "size": len(text), "saved_at": time.time()})

    def get_blob(self, name):
        coll = self.collection("local_state")
        meta = coll.document(f"{name}_meta").get().to_dict() or {}
        n = int(meta.get("parts") or 0)
        if not n:
            return None, 0.0
        return "".join((coll.document(f"{name}_{i:04d}").get().to_dict() or {}).get("part", "") for i in range(n)), float(meta.get("saved_at") or 0)


# ---- One-time move of the old data into Supabase (only used with the flags below) ----
#   python app.py --migrate-firebase          copy everything from Firebase (uses the key below)
#   python app.py --import-local [file.json]  copy a local backup (default: firebase_local.json)
# After the data is moved you can delete the Firebase key below.
firebase_credentials_json = os.getenv("FIREBASE_CREDENTIALS_JSON", "")


def _firebase_snapshot():
    if firebase_admin is None:
        raise RuntimeError("pip install firebase-admin  (needed only for --migrate-firebase)")
    from firebase_admin import credentials as _cred, firestore as _fs
    firebase_admin.initialize_app(_cred.Certificate(json.loads(firebase_credentials_json)))
    real = _fs.client()
    out = {}
    for coll in real.collections():
        if coll.id in ("otp_leaderboards", "otp_daily_leaderboards"):
            for period_ref in coll.list_documents():
                out[f"{coll.id}/{period_ref.id}/users"] = {d.id: d.to_dict() or {} for d in period_ref.collection("users").stream()}
        else:
            out[coll.id] = {d.id: d.to_dict() or {} for d in coll.stream()}
    return out


def _local_snapshot(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f, object_hook=LocalDB._decode)


def _migrate_into(sdb, snapshot):
    with sdb.lock:
        for path, docs in snapshot.items():
            coll = sdb.data.setdefault(path, {})
            for doc_id, doc in docs.items():
                coll[str(doc_id)] = deepcopy(doc)
                sdb._pending.add((path, str(doc_id)))
    for _ in range(5):
        sdb.flush()
        if not sdb._pending:
            return True
        time.sleep(2)
    return False


# ==========================================================================================
# DATA CHANNEL  -  every document that goes into Supabase is also mirrored, as one JSON file,
# to a private Telegram channel (pinned message = always the latest copy). If Supabase data is
# ever lost or the table gets wiped, the exact same file can be used to bring it all back -
# either automatically at startup (Supabase reachable but empty) or by hand any time
# (the file this channel holds is the same format "python app.py --import-local <file>" expects).
# Admin sets the channel: System Settings -> Data Channel. The bot must be an ADMIN of that
# channel with "Post Messages" and "Pin Messages" rights.
# ==========================================================================================
DATA_CHANNEL_ENV_ID = (os.environ.get("DATA_CHANNEL_ID", "").strip() or str(DATA_CHANNEL_ID).strip())  # only used for the very first
                                                                       # restore, before bot_settings exists
_data_channel_dirty = threading.Event()
_data_channel_last_push = [0.0]


DATA_CHANNEL_INTERVAL = 60          # seconds between backups (only when something changed)
_DCH_ID_FILE = "data_channel.txt"   # local copy of the channel id, so a restart can find the channel before the database is loaded
_DCH_MSG_FILE = "data_channel_last.txt"
_dch_state = {"last_ok": 0.0, "last_err": "", "msg_id": None}


def _dch_file_read(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def _dch_file_write(path, val):
    try:
        if val:
            with open(path, "w", encoding="utf-8") as f:
                f.write(str(val))
        elif os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


def data_channel_id():
    """Channel to back up into: the admin's setting, else the saved local copy, else the constant / env var."""
    val = str(bot_settings.get("data_channel_id") or "").strip() if "bot_settings" in globals() else ""
    if not val:
        _d = globals().get("db")
        try:
            if _d is not None:
                with _d.lock:
                    val = str(((_d.data.get("settings") or {}).get("bot_config") or {}).get("data_channel_id") or "").strip()
        except Exception:
            val = ""
    return val or _dch_file_read(_DCH_ID_FILE) or DATA_CHANNEL_ENV_ID


def _data_channel_snapshot_bytes():
    """Everything in one file: all database documents + the stock/UI file (bot_data.json)."""
    bot_data = ""
    try:
        if os.path.exists(DB_FILE):
            with db_file_lock:
                with open(DB_FILE, "r", encoding="utf-8") as f:
                    bot_data = f.read()
    except Exception:
        bot_data = ""
    with db.lock:
        return json.dumps({"__format__": 2, "saved_at": time.time(), "docs": db.data, "bot_data": bot_data},
                          default=LocalDB._encode, ensure_ascii=False).encode("utf-8")



def _csv_cell(v):
    if isinstance(v, datetime):
        return v.astimezone(BANGLADESH).strftime("%Y-%m-%d %H:%M:%S") if v.tzinfo else v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, default=str)
    return "" if v is None else str(v)


def _csv_from_docs(docs, first_cols, extra=None):
    """docs: {id: {...}} -> CSV bytes (Excel friendly). Every field the bot stored for the record gets a column."""
    import csv, io
    rows, counts = [], {}
    for did, d in docs.items():
        d = d if isinstance(d, dict) else {}
        row = {"id": did}
        row.update(extra(did, d) if extra else {})
        row.update(d)
        rows.append(row)
        for k in row:
            counts[k] = counts.get(k, 0) + 1
    if not rows:
        return None
    lead = [c for c in first_cols if c in counts]
    cols = lead + sorted((k for k in counts if k not in lead), key=lambda k: (-counts[k], k))
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    for r in rows:
        w.writerow([_csv_cell(r.get(c)) for c in cols])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def _dch_reports():
    """Readable files for the channel: every user, every API key with its owner, every withdrawal."""
    out = []
    with db.lock:
        users = {k: dict(v) for k, v in (db.data.get("users") or {}).items()}
        keys = {k: dict(v) for k, v in (db.data.get("api_keys") or {}).items()}
        wd = {k: dict(v) for k, v in (db.data.get("withdrawals") or {}).items()}
    for k, v in (bot_settings.get("api_v1_keys") or {}).items():       # keys kept in settings when no database was used
        if isinstance(v, dict):
            keys.setdefault(str(k), dict(v))
    uname = lambda uid: str((users.get(str(uid)) or {}).get("name") or "")
    for fname, docs, first, extra in (
            ("users_report.csv", users, ["id", "name", "balance"], None),
            ("api_keys_report.csv", keys, ["id", "user_name", "key"], lambda i, d: {"user_name": uname(i)}),
            ("withdrawals_report.csv", wd, ["id", "user_id", "user_name", "amount", "method", "number", "status"],
             lambda i, d: {"user_name": uname(d.get("user_id"))})):
        data = _csv_from_docs(docs, first, extra)
        if data:
            out.append((fname, data))
    return out


def push_data_channel_backup(force=False):
    """Sends the WHOLE database (works with Supabase AND without it) as one file to the data channel and pins it.
    The previous backup message is deleted, so the channel always holds just the newest copy."""
    ch = data_channel_id()
    if not ch or db is None:
        return False
    now = time.time()
    if not force and now - _dch_state["last_ok"] < DATA_CHANNEL_INTERVAL:
        return False
    try:
        body = _data_channel_snapshot_bytes()
        if len(body) > 45 * 1024 * 1024:   # Telegram's bot upload limit, safety margin
            _dch_state["last_err"] = "snapshot too large"
            logger.error('Data channel backup skipped | snapshot too large (%d MB)', len(body) // (1024 * 1024))
            return False
        cap = "Bot data backup | " + datetime.now(BANGLADESH).strftime("%d %b %Y %I:%M:%S %p") + f" | {db.count()} docs"
        files_list = [("bot_database.json", body)]
        try:
            files_list += _dch_reports()
        except Exception as exc:
            logger.error('Data channel reports failed | %s', exc)
        res = None
        if len(files_list) > 1:
            media = [{"type": "document", "media": f"attach://f{i}"} for i in range(len(files_list))]
            media[0]["caption"] = cap
            res = requests.post(f"{BASE_URL}/sendMediaGroup",
                                data={"chat_id": ch, "media": json.dumps(media), "disable_notification": True},
                                files={f"f{i}": (n, d) for i, (n, d) in enumerate(files_list)}, timeout=90).json()
        if not (res and res.get("ok")):           # one file only, or the album failed: at least the database backup goes out
            res = requests.post(f"{BASE_URL}/sendDocument",
                                data={"chat_id": ch, "caption": cap, "disable_notification": True},
                                files={"document": files_list[0]}, timeout=60).json()
        result = (res or {}).get("result")
        msgs = result if isinstance(result, list) else ([result] if isinstance(result, dict) else [])
        msg_ids = [m.get("message_id") for m in msgs if m.get("message_id")]
        if not msg_ids:
            _dch_state["last_err"] = str((res or {}).get("description") or "no answer")
            logger.error('Data channel backup failed | %s', _dch_state["last_err"])
            return False
        msg_id = msg_ids[0]                       # the database file is always the first one: this one gets pinned
        requests.post(f"{BASE_URL}/pinChatMessage",
                      json={"chat_id": ch, "message_id": msg_id, "disable_notification": True}, timeout=15)
        old_ids = _dch_state.get("msg_ids") or [int(x) for x in _dch_file_read(_DCH_MSG_FILE).split(",") if x.strip().isdigit()]
        for old in old_ids:
            if old not in msg_ids:
                try: requests.post(f"{BASE_URL}/deleteMessage", json={"chat_id": ch, "message_id": old}, timeout=10)
                except Exception: pass
        _dch_state.update(msg_id=msg_id, msg_ids=msg_ids, last_ok=now, last_err="")
        _dch_file_write(_DCH_MSG_FILE, ",".join(str(i) for i in msg_ids))
        _dch_file_write(_DCH_ID_FILE, ch)
        _data_channel_last_push[0] = now
        return True
    except Exception as exc:
        _dch_state["last_err"] = str(exc)[:120]
        logger.error('Data channel backup error | %s', exc)
        return False


def _data_channel_loop():
    """Every 60 seconds (if anything changed) the newest data goes to the channel."""
    while True:
        time.sleep(5)
        try:
            if db is None or not data_channel_id():
                continue
            if _data_channel_dirty.is_set() and time.time() - _dch_state["last_ok"] >= DATA_CHANNEL_INTERVAL:
                _data_channel_dirty.clear()
                if not push_data_channel_backup(force=True):
                    _data_channel_dirty.set()
                    _dch_state["last_ok"] = time.time() - DATA_CHANNEL_INTERVAL + 20   # retry in 20s
        except Exception as exc:
            logger.error('Data channel loop | %s', exc)


def pull_data_channel_backup(ch):
    """Downloads the channel's pinned backup file and returns it as bytes, or None."""
    try:
        r = requests.get(f"{BASE_URL}/getChat", params={"chat_id": ch}, timeout=15)
        chat = (r.json() or {}).get("result") or {}
        doc = (chat.get("pinned_message") or {}).get("document") or {}
        file_id = doc.get("file_id")
        if not file_id:
            logger.info('Data channel restore | no pinned backup found yet')
            return None
        fr = requests.get(f"{BASE_URL}/getFile", params={"file_id": file_id}, timeout=15)
        file_path = ((fr.json() or {}).get("result") or {}).get("file_path")
        if not file_path:
            return None
        return requests.get(FILE_URL + file_path, timeout=60).content
    except Exception as exc:
        logger.error('Data channel pull failed | %s', exc)
        return None


def _db_last_update(target):
    """When was the database last written? (Supabase: newest updated_at row; local mode: the file's time.) 0 = unknown/empty."""
    try:
        if isinstance(target, SupabaseDB):
            r = target.http.get(target.endpoint, headers=target.headers, timeout=15,
                                params={"select": "updated_at", "order": "updated_at.desc", "limit": 1})
            rows = r.json() if r.status_code < 400 else []
            if rows and rows[0].get("updated_at"):
                return datetime.fromisoformat(str(rows[0]["updated_at"]).replace("Z", "+00:00")).timestamp()
            return 0.0
        return os.path.getmtime(LOCAL_DB_FILE) if os.path.exists(LOCAL_DB_FILE) else 0.0
    except Exception:
        return 0.0


def restore_from_data_channel_if_empty(target):
    """AUTOMATIC RESTORE at every start (Supabase or local mode):
      - the database is EMPTY (wiped / new server / Supabase down with no local copy)  -> everything comes back
      - the channel copy is NEWER than the database (a restart after writes were lost)   -> the channel data is put back
      - bot_data.json (number stock, UI) is missing or older than the channel copy        -> it comes back too
    Otherwise nothing is touched, so newer live data is never overwritten by an older backup."""
    ch = data_channel_id()
    if not ch:
        return
    raw = None
    for attempt in range(3):                      # Telegram may need a moment right after a restart
        raw = pull_data_channel_backup(ch)
        if raw:
            break
        time.sleep(3)
    if not raw:
        return
    try:
        snap = json.loads(raw.decode("utf-8"), object_hook=LocalDB._decode)
        if isinstance(snap, dict) and snap.get("__format__") == 2:
            docs, bot_data, saved_at = snap.get("docs") or {}, snap.get("bot_data") or "", float(snap.get("saved_at") or 0)
        else:                                      # old backup format: only the documents
            docs, bot_data, saved_at = snap, "", 0.0
        empty = target.count() == 0
        newer = bool(saved_at) and saved_at > _db_last_update(target) + 120
        if docs and (empty or newer):
            n = sum(len(v) for v in docs.values())
            if isinstance(target, SupabaseDB):
                ok = _migrate_into(target, docs)
            else:
                with target.lock:
                    for path, items in docs.items():
                        target.data.setdefault(path, {}).update(items)
                    target.dirty = True
                target.flush()
                ok = True
            logger.info('Data channel AUTO-RESTORE %s | %d documents brought back (%s)',
                        'finished' if ok else 'INCOMPLETE (will retry on next restart)', n, 'database was empty' if empty else 'channel copy was newer')
        if bot_data:
            file_ts = os.path.getmtime(DB_FILE) if os.path.exists(DB_FILE) else 0.0
            if not file_ts or (saved_at and saved_at > file_ts + 120):
                json.loads(bot_data)               # must be valid JSON
                with open(DB_FILE, "w", encoding="utf-8") as f:
                    f.write(bot_data)
                logger.info('Data channel AUTO-RESTORE | stock and UI file brought back')
    except Exception as exc:
        logger.error('Data channel restore failed | %s', exc)


def dch_view_text_kb():
    ch = str(bot_settings.get("data_channel_id") or "")
    status = f"<code>{html.escape(ch)}</code>" if ch else "<i>not set</i>" + ("" if not DATA_CHANNEL_ENV_ID else f" (env fallback: <code>{html.escape(DATA_CHANNEL_ENV_ID)}</code>)")
    text = (f"🛡 <b>DATA CHANNEL</b>\n{DIVIDER}\n"
            f"Channel: {status}\n"
            "Every write to Supabase (users, settings, API keys, the number-stock file - everything) "
            "is saved here every 60 seconds when something changed: the full database (pinned JSON) plus readable CSV files - all users, all API keys with their owner, all withdrawals. It works with or without Supabase.\n\n"
            "Every time the bot starts it reads this channel by itself and brings the data back when the database is empty "
            "or older than the channel copy - no button needed. The channel id is also written in the code (<code>DATA_CHANNEL_ID</code>), so it works right from the first start.\n"
            f"{DIVIDER}\n⚠️ The bot must be an <b>admin</b> of this channel, with <b>Post Messages</b> "
            "and <b>Pin Messages</b> rights, or nothing will be saved here.")
    b = lambda t, cb, st="primary", ic="5353022963132174959": {"text": t, "icon_custom_emoji_id": ic, "callback_data": cb, "style": st}
    kb = [[b("Set Channel", "dch_set", "success")],
          [b("Backup Now", "dch_push", "success", "6026239398650056451")]]
    if ch:
        kb.append([b("Remove", "dch_remove", "danger", "5445267414562389170")])
    kb.append([b("Back", "system_settings", "danger", "5267490665117275176")])
    return render_body_text(text), {"inline_keyboard": kb}


def dch_handle_callback(chat_id, msg_id, data, call):
    if not is_admin(chat_id):
        return
    if data == "dch_view":
        user_states.pop(chat_id, None)
        temp_data.pop(chat_id, None)
        t, k = dch_view_text_kb()
        edit_message(chat_id, msg_id, t, reply_markup=k)
    elif data == "dch_set":
        user_states[chat_id] = "wait_dch_id"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text(
            "📝 Add the bot as <b>admin</b> to your channel (Post + Pin Messages), then forward any "
            "message from that channel here, or send its numeric ID (starts with <code>-100</code>)."),
            reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "dch_view", "style": "danger"}]]})
    elif data == "dch_remove":
        bot_settings["data_channel_id"] = ""
        save_db()
        _dch_file_write(_DCH_ID_FILE, "")
        t, k = dch_view_text_kb()
        edit_message(chat_id, msg_id, t, reply_markup=k)
        answer_callback(call.get("id", ""), "✅ Data channel removed.", show_alert=False)
    elif data == "dch_push":
        ok = push_data_channel_backup(force=True)
        answer_callback(call.get("id", ""), "✅ Backup sent and pinned." if ok else "❌ Failed - check the channel ID and the bot's admin rights there.", show_alert=True)


def dch_handle_input(chat_id, msg, state, text, forward_chat_id=None):
    ch = str(forward_chat_id or re.sub(r"[^0-9-]", "", text or ""))
    if not ch or not ch.lstrip("-").isdigit():
        send_message(chat_id, render_body_text("❌ Send the channel's numeric ID, or forward a message from it."),
                     reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "dch_view", "style": "danger"}]]})
        return
    bot_settings["data_channel_id"] = ch
    save_db()
    _dch_file_write(_DCH_ID_FILE, ch)
    panel_msg = temp_data.get(chat_id, {}).get("msg_id")
    delete_message(chat_id, msg.get("message_id"))
    user_states.pop(chat_id, None)
    temp_data.pop(chat_id, None)
    ok = push_data_channel_backup(force=True)
    t, k = dch_view_text_kb()
    note = "\n\n✅ Test backup sent and pinned - the channel is working." if ok else "\n\n❌ Could not post there - make sure the bot is an admin with Post + Pin rights."
    edit_message(chat_id, panel_msg, t + note, reply_markup=k)


db = None
if FIREBASE_MODE == "offline":
    db = LocalDB(LOCAL_DB_FILE)
    logger.info('TEST MODE (offline) | Supabase is NOT used | data stays in local files')
else:
    _sb_url = (SUPABASE_URL or os.environ.get("SUPABASE_URL", "")).strip()
    _sb_key = (SUPABASE_KEY or os.environ.get("SUPABASE_KEY", "")).strip()
    if not _sb_url or not _sb_key or "YOUR-" in _sb_url or "YOUR-" in _sb_key:
        logger.error('Supabase is not set up | Fill SUPABASE_URL and SUPABASE_KEY at the top of this file')
    else:
        try:
            db = SupabaseDB(_sb_url, _sb_key, SUPABASE_TABLE)
            logger.info('Supabase connected | %d documents loaded', db.count())
            restore_from_data_channel_if_empty(db)
        except Exception as e:
            logger.error('Supabase connection failed | %s', e)
            db = None
    if db is None and not ("--migrate-firebase" in sys.argv or "--import-local" in sys.argv):
        logger.error('Supabase NOT connected | running on the local copy (%s); the data channel keeps backing everything up', LOCAL_DB_FILE)
        db = LocalDB(LOCAL_DB_FILE)
        restore_from_data_channel_if_empty(db)

if "--migrate-firebase" in sys.argv or "--import-local" in sys.argv:
    if not isinstance(db, SupabaseDB):
        logger.error('Migration needs a working Supabase connection (not --test mode).')
        raise SystemExit(1)
    try:
        if "--import-local" in sys.argv:
            _i = sys.argv.index("--import-local")
            _file = sys.argv[_i + 1] if _i + 1 < len(sys.argv) and not sys.argv[_i + 1].startswith("--") else LOCAL_DB_FILE
            _snap = _local_snapshot(_file)
        else:
            _snap = _firebase_snapshot()
        _n = sum(len(v) for v in _snap.values())
        logger.info('Migration | %d documents read, uploading to Supabase...', _n)
        _ok = _migrate_into(db, _snap)
        logger.info('Migration %s | %d documents in Supabase now', 'finished' if _ok else 'INCOMPLETE (run again)', db.count())
    except Exception as e:
        logger.error('Migration failed | %s', e)
        raise SystemExit(1)
    raise SystemExit(0)

firestore = _LocalFirestore   # Increment / SERVER_TIMESTAMP helpers used by the bot

SLV_DEFAULT_KEY = "sl_live_f3289a259d4dbea25f00c0a0c7822191cbba6b85e46825ea"  # admin can change it: Extra Panels > SL Virtual > Set API Key

bot_settings = {
    "admins": [OWNER_ID],
    "panels": [], 
    "fw_groups": [], 
    "otp_fwd": {"enabled": True, "interval": 10, "countries": [], "services": []},
    "demo_otp": {"enabled": False, "interval": 60, "services": ["FACEBOOK"], "countries": ["US"]},
    "otp_link": "https://t.me/alaminanytime007otp",
    "channel_link": "https://t.me/stable_work_v6",
    "otp_format": "premium",
    "withdraw_on": True,
    "min_withdraw": 30.0,
    "otp_reward": 0.1,
    "refer_reward": 0.2,
    "cooldown": 10,
    "num_req": 3,
    "num_share": 1, 
    "support_link": "t.me/psadmin10",
    "sell_msg": "{country} থেকে {count}টি NUMBER নেওয়া হয়েছে...!",
    "otp_link_v2": False,
    "card_v2": False,
    "sell_group_link": "https://m.me/j/1Yxdk8tbNzczcvMD/?send_source=gc%3Acopy_invite_link_c",
    "w_methods": ["bKash", "Nagad"],
    "w_group": "", 
    
    "fj_on": False,
    "fj_channels": [], 
    "stex_keys": [], 
    "voltx_keys": [],
    "search_countries": [],
    "stex_services": {},
    "voltx_services": {},
    "voltx_auto": False,
    # Extra API panels. Each: creds + on/auto toggles + auto-discovered {SERVICE:{COUNTRY:[ranges]}} and allowed search prefixes.
    "api_prov": {
        "miah":  {"key": "", "on": False, "auto": True,  "services": {}, "search": []},
        "mk":    {"key": "", "on": False, "auto": True,  "services": {}, "search": []},
        "zenex": {"login": {}, "on": False, "auto": False, "services": {}, "search": []},
        "mino":  {"key": "", "on": False, "auto": True,  "services": {}, "search": []},
        "zebra": {"key": "", "on": False, "auto": True,  "services": {}, "search": []},
        "slv":   {"key": SLV_DEFAULT_KEY, "on": False, "auto": True,  "services": {}, "search": [], "tags": {}},
        "np":    {"key": "", "on": False, "auto": True,  "services": {}, "search": []},
        "arz":   {"key": "", "on": False, "auto": True,  "services": {}, "search": []},
        "tmp":   {"key": "", "on": False, "auto": True,  "services": {}, "search": [], "base": "https://tempnumbers.net"},
        "tx":    {"key": "", "on": False, "auto": True,  "services": {}, "search": [], "base": "https://server.teleroutex.com", "nums_path": "", "msgs_path": ""},
        "ivas":  {"key": "", "on": False, "auto": True,  "services": {}, "search": [], "base": "https://www.ivasms.com/api/v1"},
        "uni":   {"key": "", "on": False, "auto": True,  "services": {}, "search": [], "base": "https://unisms.cc"},
        "gts":   {"key": "", "on": False, "auto": True,  "services": {}, "search": [], "base": "https://gts-sms.org/api/v1", "all": False},
        "iprn":  {"key": "", "on": False, "auto": True,  "services": {}, "search": [], "base": "https://iprnroute.169.58.1.41.nip.io/api"},
        "ye":    {"key": "", "on": False, "auto": True,  "services": {}, "search": [], "base": "https://ye-sms.com/api", "raw": {}},
        "nex":   {"key": "", "on": False, "auto": True,  "services": {}, "search": [], "base": "https://nexor-iprn.com/api"},
        "shark": {"key": "ap_994a8a90a341715804b47500da78551875c6213011f6f42d", "on": True, "auto": True,  "services": {}, "search": [], "base": "http://bot.sharksms.dpdns.org", "raw": {}},
    },
    "premium_flags": {
        "1": {"char": "🇺🇸", "iso": "US", "name": "United States", "id": "5913463998522592692"},
        "880": {"char": "🇧🇩", "iso": "BD", "name": "Bangladesh", "id": "5911365056594973179"},
        "91": {"char": "🇮🇳", "iso": "IN", "name": "India", "id": "5913754823643107921"},
        "92": {"char": "🇵🇰", "iso": "PK", "name": "Pakistan", "id": "5913705895375672082"},
        "44": {"char": "🇬🇧", "iso": "GB", "name": "United Kingdom", "id": "5913443365499703513"}
    },
    "premium_apps": {
        "FACEBOOK": {"char": "🚫", "id": "5240241223632954241", "name": "Facebook"},
        "WHATSAPP": {"char": "🚫", "id": "5334759662677957452", "name": "WhatsApp"}
    },
    "leaderboard": deepcopy(LB_DEFAULTS),
    "leaderboard_daily": deepcopy(LB_DEFAULTS_DAILY),
    "btn_design": {},
    "mask_text": "",
    "country_cols": 2,
    "country_per_page": 0,
    "support_mode": "normal",
    "temp_mail": {"on": True, "api_key": "", "api_url": ""},
    "ui_design": 1,
    "bot_theme": "classic",
    "dup_window": 20,
    "custom_messages": DEFAULT_CUSTOM_MESSAGES.copy()
}

FS_KEYS = [
    "otp_fwd", "admins", "panels", "fw_groups", "otp_link", "otp_link_v2", "card_v2", "fw_default_v1", "psadmin_v1", "botname_v1", "otp_format_v3", "fwd_instant_v1", "channel_link", "otp_format", "withdraw_on", 
    "min_withdraw", "otp_reward", "refer_reward", "cooldown", 
    "num_req", "num_share", "support_link", "sell_msg", "sell_group_link", "w_methods", "w_group", "stex_keys", "voltx_keys", "search_countries", "stex_services", "voltx_services",
    "fj_on", "fj_channels", "voltx_auto", "api_prov", "src_short", "src_limit", "leaderboard", "leaderboard_daily", "btn_design",
    "mask_text", "country_cols", "country_per_page", "support_mode", "temp_mail", "ui_design", "dup_window", "demo_otp", "premium_hub", "bot_theme", "api_v1", "data_channel_id"
]

number_batches = {}
used_numbers_list = []
number_history = {}   # digits -> {"s": "taken" | "used", "t": first time, "u": OTP time, "n": times given}
number_history_lock = threading.Lock()
stex_assigned_numbers = {}
voltx_assigned_numbers = {}
# Extra-panel number→owner maps and MK's request_id→(owner, number) poll table.
miah_assigned_numbers = {}
mk_assigned_numbers = {}
zenex_assigned_numbers = {}
mino_assigned_numbers = {}
mino_pending = {}      # number -> (chat_id, range_digits, booked_at)
mino_misses = {}       # number -> consecutive "allocation not found" answers
zebra_assigned_numbers = {}   # number -> owner chat_id
zebra_numbers = {}            # number -> (chat_id, range_digits, booked_ms, expires_ms)
mk_pending = {}
mk_booked_at = {}      # request_id -> time the number was booked (a number lives 15 minutes: poll until then)
mk_seen_sms = set()    # sms_id already handled (v3: a new sms_id = a new SMS)
zenex_session = requests.Session()  # holds the Zenex login cookie between calls
STEX_BASE_URL = "https://api.2oo9.cloud/MXS47FLFX0U/tness/@public/api"
VOLTX_BASE_URL = "https://api.2oo9.cloud/MXS47FLFX0U/tnevs/@public/api"
MIAH_BASE = "https://miahsms.com/bot/api"
MK_BASE = "https://v1mknetwork.com/api/v3/public"
ZENEX_BASE = "https://www.zenexnetwork.com/api"
MINO_BASE = "https://minosms.com"
ZEBRA_BASE = "https://api.zebrasms.com/api/v1"
SLV_BASE = "https://slvirtualnumber.com/api/v1/developer"
NP_BASE = "https://npnetworkbd.cam/api/user"
ARZ_BASE = "https://arzensms.com/api/v1"
IVAS_BASE = "https://www.ivasms.com/api/v1"   # IVAS SMS API (Bearer key sk_live_...)
TMP_BASE = "https://tempnumbers.net"   # default panel address; admin can change it: Extra Panels > TempNumbers > Set Panel URL
GTS_BASE = "https://gts-sms.org/api/v1"   # GTS SMS Agent REST API (Authorization: Bearer <token>)
UNI_BASE = "https://unisms.cc"   # UniSMS panel (token in the query string, /crapi/viewstats)
IPRN_BASE = "https://iprnroute.169.58.1.41.nip.io/api"   # IPRN Route panel API (header mauthapi); admin can change it: Extra Panels > IPRN Route > Set Panel URL
SHARK_BASE = "http://bot.sharksms.dpdns.org"   # SHARK SMS panel API (header mauthapi / X-API-Key); admin can change it: Extra Panels > SHARK SMS > Set Panel URL
SHARK_DEFAULT_KEY = "ap_994a8a90a341715804b47500da78551875c6213011f6f42d"   # SHARK SMS API key (can be changed from the admin panel)
NEX_BASE = "https://nexor-iprn.com/api"   # Nexor SMS API (client_key query parameter or Bearer key)
YE_BASE = "https://ye-sms.com/api"   # YE SMS PRO developer API (header authkey); admin can change it: Extra Panels > YE SMS PRO > Set Panel URL
TX_BASE = "https://server.teleroutex.com"   # Teleroutex panel API; admin can change it: Extra Panels > Teleroutex > Set Numbers URL / Set Messages URL
total_uploaded_stats = 0
total_assigned_stats = 0
processed_otps = set() 
otp_claim_lock = threading.Lock()
otp_claim_times = {}
otp_recent_sources = {}


otp_number_window = {}   # last-9-digits of a number -> wall-clock time its first OTP was accepted


def otp_window_key(number):
    return re.sub(r'\D', '', str(number))[-9:]


def nh_key(number):
    return re.sub(r"\D", "", str(number))


def number_history_mark(numbers, status="taken"):
    """Permanent usage record of a number. 'taken' = given to a user, 'used' = an OTP arrived for it.
    A number with any record is never offered again as a fresh number."""
    now, changed = time.time(), False
    with number_history_lock:
        for n in numbers:
            key = nh_key(n)
            if not key:
                continue
            rec = number_history.get(key)
            if rec is None:
                rec = number_history[key] = {"s": "taken", "t": now, "n": 0}
            if status == "taken":
                rec["n"] = rec.get("n", 0) + 1
            elif rec.get("s") != "used":
                rec["s"], rec["u"] = "used", now
            changed = True
    if changed:
        save_local_db()


def number_verify_external(number):
    """Optional approved verification source (your own licensed API). Set NUMBER_VERIFY_URL (and NUMBER_VERIFY_KEY).
    It is called as GET <url>?number=<digits> and must answer JSON {"fresh": true|false}.
    Returns True / False, or None when no source is configured or it cannot answer."""
    url = os.environ.get("NUMBER_VERIFY_URL", "").strip()
    if not url:
        return None
    try:
        headers = {"Authorization": "Bearer " + os.environ["NUMBER_VERIFY_KEY"]} if os.environ.get("NUMBER_VERIFY_KEY") else {}
        r = requests.get(url, params={"number": nh_key(number)}, headers=headers, timeout=8)
        fresh = r.json().get("fresh")
        return fresh if isinstance(fresh, bool) else None
    except Exception:
        return None


def fresh_stock_counts(chat_id):
    """{(service, country): count} of stock numbers with no usage record that this user has not taken."""
    out = {}
    with number_history_lock:
        for b in number_batches.values():
            for n in b.get("numbers", []):
                if nh_key(n["num"]) not in number_history and chat_id not in n.get("used_by", []):
                    out[(b["service"], b["country"])] = out.get((b["service"], b["country"]), 0) + 1
    return out


def take_fresh_numbers(chat_id, service, country, count):
    """Pick never-used stock numbers and record them in the same locked step, so one number can never be
    handed out as 'fresh' twice. Numbers the optional verification source rejects are skipped."""
    global total_assigned_stats
    picked = []
    with number_history_lock:
        pool = [(b_id, n) for b_id, b in number_batches.items() if b["service"] == service and b["country"] == country
                for n in b["numbers"] if nh_key(n["num"]) not in number_history and chat_id not in n.get("used_by", [])]
    random.shuffle(pool)
    for b_id, n_obj in pool:
        if len(picked) >= count:
            break
        if number_verify_external(n_obj["num"]) is False:
            number_history_mark([n_obj["num"]], "used")   # not fresh: keep it out of the fresh list for good
            continue
        with number_history_lock:
            if nh_key(n_obj["num"]) in number_history:     # taken by someone else meanwhile
                continue
            number_history[nh_key(n_obj["num"])] = {"s": "taken", "t": time.time(), "n": 0}
        picked.append(n_obj["num"])
        n_obj["shares"] += 1
        n_obj["used_by"].append(chat_id)
        total_assigned_stats += 1
        if n_obj["shares"] >= bot_settings.get("num_share", 1):
            n_obj["to_remove"] = True
            used_numbers_list.append(n_obj["num"])
    for b_id in number_batches:
        number_batches[b_id]["numbers"] = [n for n in number_batches[b_id]["numbers"] if not n.get("to_remove")]
    return picked


FRESH_PANELS = ("zebra", "zenex", "slv", "np", "arz", "tmp", "tx", "ivas", "uni", "gts", "iprn", "ye", "nex", "shark")   # Zebra, Zenex, SL Virtual, NP Network, ArzenSms (Stex / Voltex use their own keys)
FRESH_PANEL_NAMES = ("zebra", "zenex", "stex", "voltx", "slv", "np", "arz", "tmp", "tx", "ivas", "uni", "gts", "iprn", "ye", "nex", "shark")


def fresh_panel_ranges(service, country):
    """[(panel, range)] for this service + country across Zebra, Zenex, Stex, Voltex, SL Virtual, NP Network and ArzenSms."""
    out = []
    if bot_settings.get("stex_keys"):
        out += [("stex", r) for r in bot_settings.get("stex_services", {}).get(service, {}).get(country, []) or []]
    if bot_settings.get("voltx_keys"):
        out += [("voltx", r) for r in bot_settings.get("voltx_services", {}).get(service, {}).get(country, []) or []]
    for pid in FRESH_PANELS:
        p = prov(pid)
        if p["on"]:
            out += [(pid, r) for r in p["services"].get(service, {}).get(country, []) or []]
    return out


def fresh_panel_catalog():
    """{(service, country)} that the six panels can supply. Needs the verification source: without it no
    panel number can be confirmed fresh, so none is offered."""
    if not os.environ.get("NUMBER_VERIFY_URL", "").strip():
        return set()
    out = set()
    sources = []
    if bot_settings.get("stex_keys"):
        sources.append(bot_settings.get("stex_services", {}))
    if bot_settings.get("voltx_keys"):
        sources.append(bot_settings.get("voltx_services", {}))
    sources += [prov(pid)["services"] for pid in FRESH_PANELS if prov(pid)["on"]]
    for services in sources:
        for srv, countries in services.items():
            for c, ranges in (countries or {}).items():
                if ranges:
                    out.add((srv, c))
    return out


def fresh_panel_getnum(pid, rng, chat_id):
    """One number from one panel, recorded for OTP delivery to chat_id (same as Get Number does)."""
    if pid in ("stex", "voltx"):
        base, keys, owners = ((STEX_BASE_URL, bot_settings.get("stex_keys", []), stex_assigned_numbers) if pid == "stex"
                              else (VOLTX_BASE_URL, bot_settings.get("voltx_keys", []), voltx_assigned_numbers))
        for api_key in keys:
            try:
                res = requests.post(f"{base}/getnum", json={"rid": rng}, headers={"mauthapi": api_key}, timeout=10)
                d = res.json()
                if d.get("meta", {}).get("code") == 200 and d.get("data"):
                    num = str(d["data"].get("no_plus_number", "")).replace("+", "") or str(d["data"].get("national_number", ""))
                    if num:
                        owners[num] = chat_id
                        return num
            except Exception:
                continue
        return None
    fn = {"zebra": zebra_getnum, "zenex": zenex_getnum, "slv": slv_getnum, "np": np_getnum, "arz": arz_getnum, "tmp": tmp_getnum, "tx": tx_getnum, "ivas": ivas_getnum, "uni": uni_getnum, "gts": gts_getnum, "iprn": iprn_getnum, "ye": ye_getnum, "nex": nex_getnum, "shark": shark_getnum}[pid]
    return fn(re.sub(r"\D", "", str(rng)), chat_id)


def fresh_panel_release(pid, num):
    """Drop a rejected number so its OTPs are never delivered to the user."""
    owners = {"stex": stex_assigned_numbers, "voltx": voltx_assigned_numbers, "zebra": zebra_assigned_numbers,
              "zenex": zenex_assigned_numbers, "slv": slv_assigned_numbers, "np": np_assigned_numbers, "arz": arz_assigned_numbers, "tmp": tmp_assigned_numbers, "tx": tx_assigned_numbers, "ivas": ivas_assigned_numbers, "uni": uni_assigned_numbers, "gts": gts_assigned_numbers, "iprn": iprn_assigned_numbers, "ye": ye_assigned_numbers, "nex": nex_assigned_numbers, "shark": shark_assigned_numbers}[pid]
    owners.pop(num, None)
    if pid == "zebra":
        zebra_numbers.pop(num, None)
    elif pid == "np":
        np_numbers.pop(num, None)
    elif pid == "iprn":
        iprn_numbers.pop(num, None)
    elif pid == "shark":
        shark_numbers.pop(num, None)
    elif pid == "ye":
        ye_numbers.pop(num, None)
    elif pid == "nex":
        nex_cancel(num, late=False)     # number goes back to the Nexor SMS pool
    elif pid == "arz":
        arz_cancel(num)     # frees the slot at ArzenSms and stops tracking
    elif pid == "tmp":
        tmp_cancel(num, late=False)     # number goes back to the TempNumbers pool
    elif pid == "tx":
        tx_cancel(num, late=False)      # number goes back to the Teleroutex pool
    elif pid == "ivas":
        ivas_cancel(num, late=False)    # number goes back to the IVAS pool
    elif pid == "uni":
        uni_cancel(num, late=False)     # number goes back to the UniSMS pool
    elif pid == "gts":
        gts_cancel(num, late=False)     # number goes back to the GTS SMS pool
    elif pid == "slv":
        try:
            slv_cancel(num)
        except Exception:
            pass


def take_fresh_panel_numbers(chat_id, service, country, count):
    """Collect numbers from the panels and keep only the ones confirmed fresh: no record in this bot's history
    AND the verification source answers fresh=true. A number that cannot be verified is never given out."""
    global total_assigned_stats
    picked, seen = [], set()
    ranges = fresh_panel_ranges(service, country)
    if not ranges or count <= 0:
        return picked
    for _ in range(count * 4):
        if len(picked) >= count:
            break
        pid, rng = random.choice(ranges)
        num = fresh_panel_getnum(pid, rng, chat_id)
        if not num:
            continue
        key = nh_key(num)
        if key in seen:
            continue
        seen.add(key)
        with number_history_lock:
            known = key in number_history
        verdict = None if known else number_verify_external(num)
        if known or verdict is not True:
            if verdict is False:
                number_history_mark([num], "used")   # not fresh: keep it out of the fresh list for good
            fresh_panel_release(pid, num)
            continue
        with number_history_lock:
            if key in number_history:
                fresh_panel_release(pid, num)
                continue
            number_history[key] = {"s": "taken", "t": time.time(), "n": 0}
        picked.append(num)
        total_assigned_stats += 1
    return picked


def check_number_status(number):
    """('new' | 'used' | 'unknown', note) for the "Check Number" option."""
    key = nh_key(number)
    with number_history_lock:
        rec = number_history.get(key)
    if rec:
        return "used", rec
    in_stock = any(nh_key(n["num"]) == key for b in number_batches.values() for n in b.get("numbers", []))
    ext = number_verify_external(key)
    if ext is False:
        return "used", None
    if ext is True or in_stock:
        return "new", ("ext" if ext else "ours")
    return "unknown", None


def otp_window_reset(numbers):
    """A number was just given to a user: its next OTP must be delivered again."""
    number_history_mark(numbers, "taken")
    with otp_claim_lock:
        for n in numbers or []:
            otp_number_window.pop(otp_window_key(n), None)


def claim_otp(event_id, number, otp, source, now=None, window=False):
    """Atomically suppress repeated events and overlapping provider deliveries.
    The group always gets every OTP; the one-OTP-per-number rule is applied to the inbox only (inbox_otp_allowed)."""
    now = time.monotonic() if now is None else now
    # A "Timeout" / expired / digit-less row is not an OTP. It must NOT use up the event id, the
    # source lock or the one-OTP-per-number window, otherwise the REAL OTP that arrives later for the
    # same number / record is wrongly hidden as a duplicate.
    if not otp_is_real(otp):
        return False
    key = (re.sub(r'\D', '', str(number)), str(otp).strip())
    with otp_claim_lock:
        # Expire individual records instead of clearing the entire dedupe history.
        for old_id, timestamp in list(otp_claim_times.items()):
            if now - timestamp >= 86400:
                otp_claim_times.pop(old_id)
                processed_otps.discard(old_id)
        for old_key, (_, timestamp) in list(otp_recent_sources.items()):
            if now - timestamp >= 120:
                otp_recent_sources.pop(old_key)
        if event_id in processed_otps:
            return False
        processed_otps.add(event_id)
        otp_claim_times[event_id] = now
        previous = otp_recent_sources.get(key)
        if previous and previous[0] != source:
            return False
        otp_recent_sources[key] = (source, now)
        if window:
            try:
                win = float(bot_settings.get("dup_window", 20) or 0) * 60
            except Exception:
                win = 1200
            if win > 0:
                wall = time.time()
                for k, t in list(otp_number_window.items()):
                    if wall - t >= max(win, 3600):
                        otp_number_window.pop(k, None)
                wk = otp_window_key(number)
                if wk:
                    first = otp_number_window.get(wk)
                    if first is not None and wall - first < win:
                        logger.info('Duplicate OTP hidden | Number: %s | Source: %s', wk, source)
                        return False
                    otp_number_window[wk] = wall
        return True

def inbox_otp_allowed(number):
    """Inbox only: ONE OTP per number inside the admin-set window (default 20 min). The OTP group is not affected."""
    try:
        win = float(bot_settings.get("dup_window", 20) or 0) * 60
    except Exception:
        win = 1200
    if win <= 0:
        return True
    wk = otp_window_key(number)
    if not wk:
        return True
    with otp_claim_lock:
        wall = time.time()
        for k, t in list(otp_number_window.items()):
            if wall - t >= max(win, 3600):
                otp_number_window.pop(k, None)
        first = otp_number_window.get(wk)
        if first is not None and wall - first < win:
            logger.info('Second OTP kept out of the inbox | Number: %s', wk)
            return False
        otp_number_window[wk] = wall
        return True

recent_traffic = []
user_banned_cache = {}

# Active HTTP sessions for Auto Captcha Panels
panel_sessions = {}

# sAjaxSource (AJAX/DataTable) and fallback HTML parser helpers.
def fetch_cpt_panel_cdrs(p, session, check_url):
    res = session.get(check_url, timeout=15)
    html_text = res.text
    
    # Detect expired sessions and redirects to the login page.
    if "login" in html_text.lower() or "signin" in html_text.lower() or any(x in html_text for x in ["Sign in to your account", "Please sign in", "Welcome back!"]):
        raise Exception("Session expired")
        
    soup = BeautifulSoup(html_text, 'html.parser')
    s_ajax_source = ""
    for script in soup.find_all("script"):
        script_text = script.string or ""
        match = re.search(r'sAjaxSource":\s*"([^"]+)"', script_text)
        if match:
            s_ajax_source = match.group(1)
            break
            
    results = []
    
    n_col_name = p.get("num_col_name", "number").lower()
    m_col_name = p.get("msg_col_name", "message").lower()
    n_idx = int(p.get("num_col_idx", 1)) - 1 if p.get("num_col_idx") else 1
    m_idx = int(p.get("msg_col_idx", 2)) - 1 if p.get("msg_col_idx") else 2

    # Read results from the AJAX source when available.
    if s_ajax_source:
        baseUrl = p.get("login_url", "").split("/client")[0].split("/login")[0].strip()
        if not baseUrl.startswith("http"):
            baseUrl = "http://" + baseUrl
            
        full_ajax_url = ""
        if s_ajax_source.startswith("http"):
            full_ajax_url = s_ajax_source
        elif s_ajax_source.startswith("/"):
            full_ajax_url = f"{baseUrl}{s_ajax_source}"
        else:
            last_slash_idx = check_url.rfind("/")
            current_dir = check_url[:last_slash_idx]
            full_ajax_url = f"{current_dir}/{s_ajax_source}"

        if "iDisplayLength" not in full_ajax_url:
            # Fetch up to 10,000 messages.
            query_params = "sEcho=1&iColumns=7&iDisplayStart=0&iDisplayLength=10000&sSearch=&iSortingCols=1&iSortCol_0=0&sSortDir_0=desc"
            divider = "&" if "?" in full_ajax_url else "?"
            full_ajax_url += f"{divider}{query_params}"

        ajax_headers = {
            "Referer": check_url,
            "X-Requested-With": "XMLHttpRequest"
        }
        
        ajax_res = session.get(full_ajax_url, headers=ajax_headers, timeout=15)
        data_dict = ajax_res.json()
        rows = data_dict.get("aaData", [])
        for row_val in rows:
            if not isinstance(row_val, list):
                continue
                
            if len(row_val) < max(n_idx, m_idx) + 1:
                continue
                
            num_val = row_val[n_idx] if (0 <= n_idx < len(row_val)) else row_val[2]
            msg_val = row_val[m_idx] if (0 <= m_idx < len(row_val)) else row_val[4]
            
            clean_num = re.sub(r'\D', '', str(num_val))
            if clean_num and 5 <= len(clean_num) <= 18:
                otp = extract_otp_code(msg_val)
                if otp and len(msg_val) > 4:
                    results.append({"number": clean_num, "message": msg_val, "otp": otp})
                    
    else:
        # Fall back to reading HTML tables directly.
        tables = soup.find_all('table')
        for table in tables:
            rows = table.find_all('tr')
            if not rows: continue
            
            final_n_idx = n_idx
            final_m_idx = m_idx
            
            header_cells = rows[0].find_all(['th', 'td'])
            for i, cell in enumerate(header_cells):
                c_text = cell.get_text(strip=True).lower()
                if n_col_name in c_text: final_n_idx = i
                if m_col_name in c_text: final_m_idx = i

            for row in rows:
                cols = row.find_all(['td', 'th'])
                if all(c.name == 'th' for c in cols): continue
                
                if len(cols) > max(final_n_idx, final_m_idx):
                    num_text = cols[final_n_idx].get_text(separator=" ", strip=True)
                    msg_text = cols[final_m_idx].get_text(separator=" ", strip=True)
                    
                    clean_num = re.sub(r'\D', '', num_text)
                    if clean_num and 5 <= len(clean_num) <= 18:
                        otp = extract_otp_code(msg_text)
                        if otp and len(msg_text) > 4:
                            results.append({"number": clean_num, "message": msg_text, "otp": otp})
                            
    return results, html_text

# Track active number sessions to expire them automatically
user_active_sessions = {}

def load_db():
    global bot_settings, number_batches, used_numbers_list, total_uploaded_stats, total_assigned_stats, recent_traffic
    global stex_assigned_numbers, voltx_assigned_numbers, number_history
    if db:
        try:
            doc = db.collection('settings').document('bot_config').get()
            if doc.exists:
                fs_data = doc.to_dict()
                for k in FS_KEYS:
                    if k in fs_data:
                        bot_settings[k] = fs_data[k]
                logger.info('Configuration loaded | Source: Supabase')
            else:
                fs_data = {k: bot_settings[k] for k in FS_KEYS if k in bot_settings}
                db.collection('settings').document('bot_config').set(fs_data)
                logger.info('Configuration initialized | Source: Supabase')
        except Exception as e:
            logger.error('Supabase configuration load failed | %s', e)

    _restore_local_state_from_supabase()
    if os.path.exists(DB_FILE):
        try:
            with open(DB_FILE, "r", encoding='utf-8') as f:
                data = json.load(f)
                saved_settings = data.get("bot_settings", {})
                for key, val in saved_settings.items():
                    if key not in FS_KEYS:
                        if key == "custom_messages":
                            for m_key, m_val in val.items():
                                bot_settings["custom_messages"][m_key] = (
                                    DEFAULT_CUSTOM_MESSAGES[m_key].copy()
                                    if m_key in DEFAULT_CUSTOM_MESSAGES and (m_val == LEGACY_DEFAULT_MESSAGES.get(m_key) or is_old_premium_default(m_val))
                                    else m_val
                                )
                        else:
                            bot_settings[key] = val
                        
                for m_key, m_val in DEFAULT_CUSTOM_MESSAGES.items():
                    if m_key not in bot_settings["custom_messages"]:
                        bot_settings["custom_messages"][m_key] = m_val
                        
                number_batches = data.get("number_batches", {})
                used_numbers_list = data.get("used_numbers_list", [])
                number_history = data.get("number_history", {})
                total_uploaded_stats = data.get("total_uploaded_stats", 0)
                total_assigned_stats = data.get("total_assigned_stats", 0)
                recent_traffic = data.get("recent_traffic", [])
                stex_assigned_numbers = data.get("stex_assigned_numbers", {})
                voltx_assigned_numbers = data.get("voltx_assigned_numbers", {})
            logger.info('Local database loaded | Stock and UI settings ready')
        except Exception as e:
            logger.error('Local database load failed | %s', e)

db_file_lock = threading.Lock()

# ---- bot_data.json (number stock, history, UI texts) is also kept in Supabase, so a new server / wiped disk loses nothing ----
_state_mirror_dirty = threading.Event()
_state_mirror_hash = [None]


def _mirror_local_state_now():
    if not isinstance(db, SupabaseDB) or not os.path.exists(DB_FILE):
        return
    try:
        with db_file_lock:
            with open(DB_FILE, "r", encoding="utf-8") as f:
                text = f.read()
        digest = hashlib.md5(text.encode("utf-8")).hexdigest()
        if digest == _state_mirror_hash[0]:
            return
        db.put_blob("bot_data", text)
        _state_mirror_hash[0] = digest
    except Exception as exc:
        logger.error('Supabase stock backup failed | %s', exc)


def _state_mirror_loop():
    while True:
        time.sleep(20)
        if _state_mirror_dirty.is_set():
            _state_mirror_dirty.clear()
            _mirror_local_state_now()


def _restore_local_state_from_supabase():
    """New server / empty disk: bring back the stock and UI data from Supabase before the bot starts."""
    if not isinstance(db, SupabaseDB):
        return
    try:
        text, saved_at = db.get_blob("bot_data")
        if not text:
            return
        local_ts = os.path.getmtime(DB_FILE) if os.path.exists(DB_FILE) else 0
        if local_ts and saved_at <= local_ts + 120:
            return                                   # the local file is the newer one
        json.loads(text)                             # must be valid JSON
        with db_file_lock:
            with open(DB_FILE + ".restore", "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(DB_FILE + ".restore", DB_FILE)
        _state_mirror_hash[0] = hashlib.md5(text.encode("utf-8")).hexdigest()
        logger.info('Stock and UI data restored from Supabase | %d KB', len(text) // 1024)
    except Exception as exc:
        logger.error('Supabase stock restore failed | %s', exc)


threading.Thread(target=_state_mirror_loop, daemon=True).start()
threading.Thread(target=_data_channel_loop, daemon=True).start()
def _data_channel_exit_push():
    if _data_channel_dirty.is_set():
        push_data_channel_backup(force=True)


atexit.register(_data_channel_exit_push)
atexit.register(_mirror_local_state_now)             # runs after the final local save, before the final Supabase flush

def _write_local_db_now():
    local_data = {
        "bot_settings": {k: v for k, v in bot_settings.items() if k not in FS_KEYS},
        "number_batches": number_batches,
        "used_numbers_list": used_numbers_list,
        "number_history": dict(number_history),
        "total_uploaded_stats": total_uploaded_stats,
        "total_assigned_stats": total_assigned_stats,
        "recent_traffic": recent_traffic,
        "stex_assigned_numbers": dict(list(stex_assigned_numbers.items())[-5000:]),
        "voltx_assigned_numbers": dict(list(voltx_assigned_numbers.items())[-5000:])
    }
    for attempt in range(3):
        try:
            # One writer at a time + temp file swap, so two threads can never corrupt bot_data.json.
            with db_file_lock:
                tmp_file = DB_FILE + ".tmp"
                with open(tmp_file, "w", encoding='utf-8') as f:
                    json.dump(local_data, f)
                os.replace(tmp_file, DB_FILE)
                _state_mirror_dirty.set()
                _data_channel_dirty.set()
            return
        except RuntimeError:
            time.sleep(0.05)   # a dict changed while it was being written: try again with fresh data
            continue
        except Exception as e:
            logger.error('Local database save failed | %s', e)
            return


_local_save_event = threading.Event()
_local_save_started = []
_local_save_start_lock = threading.Lock()


def _local_db_writer():
    while True:
        _local_save_event.wait()
        time.sleep(0.2)            # many saves in a row become ONE disk write
        _local_save_event.clear()
        try:
            _write_local_db_now()
        except Exception as e:
            logger.error('Local database writer | %s', e)


def save_local_db():
    """Returns at once: the disk write happens in the background, so a button click never waits for it."""
    if not _local_save_started:
        with _local_save_start_lock:
            if not _local_save_started:
                threading.Thread(target=_local_db_writer, daemon=True).start()
                _local_save_started.append(True)
    _local_save_event.set()


atexit.register(lambda: _write_local_db_now() if _local_save_started else None)  # nothing is lost on a normal stop

fs_sync_lock = threading.Lock()

def _sync_fs():
    """One writer at a time and always the newest values, so an older save can never overwrite a newer admin change."""
    if not db: return
    with fs_sync_lock:
        fs_data = deepcopy({k: bot_settings[k] for k in FS_KEYS if k in bot_settings})
        try:
            db.collection('settings').document('bot_config').set(fs_data)
        except Exception as exc:
            logger.error('Supabase settings save failed | %s', exc)

def save_db():
    save_local_db()
    # Save to Firestore in the background to avoid blocking the bot.
    threading.Thread(target=_sync_fs, daemon=True).start()

load_db()


DEFAULT_FW_GROUP = "@alaminanytime007otp"


def normalize_chat_ref(value):
    """Turn 'https://t.me/name', 't.me/name', 'name' or '@name' into '@name'. Numeric chat ids stay as they are.
    Returns '' when the text cannot be used by sendMessage (for example a private invite link)."""
    t = str(value or "").strip()
    t = re.sub(r"^(?:https?://)?(?:www\.)?t(?:elegram)?\.me/", "", t, flags=re.I).strip("/ ")
    if re.fullmatch(r"-?\d{5,}", t):
        return t
    if t.startswith("+") or t.lower().startswith("joinchat"):
        return ""
    t = t.lstrip("@").split("/")[0].split("?")[0]
    return "@" + t if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,}", t) else ""


def fw_repair_groups():
    """Clean the saved forward groups (links -> @username, duplicates removed) and add the default OTP group once.
    Returns True when something changed."""
    changed = False
    groups, seen = [], set()
    for fw in bot_settings.get("fw_groups", []) or []:
        if not isinstance(fw, dict):
            changed = True
            continue
        ref = normalize_chat_ref(fw.get("chat_id")) or str(fw.get("chat_id", "")).strip()
        if ref != fw.get("chat_id"):
            fw["chat_id"] = ref
            changed = True
        fw.setdefault("buttons", [])
        key = ref.lower()
        if not ref or key in seen:
            changed = True
            continue
        seen.add(key)
        groups.append(fw)
    if not bot_settings.get("fw_default_v1"):
        if DEFAULT_FW_GROUP.lower() not in seen:
            groups.append({"chat_id": DEFAULT_FW_GROUP, "buttons": []})
        bot_settings["fw_default_v1"] = True
        changed = True
    bot_settings["fw_groups"] = groups
    return changed


def run_one_time_fixes():
    """Runs once per deployment (flags are saved): puts the new OTP Group link in place and upgrades the old number message.
    After that the admin can change both again from Admin Panel > OTP Group."""
    changed = False
    if not bot_settings.get("otp_link_v2"):
        bot_settings["otp_link"] = "https://t.me/alaminanytime007otp"
        bot_settings["otp_link_v2"] = True
        changed = True
    if not bot_settings.get("card_v2"):
        old_msg = "{country} থেকে {count}টি NUMBER নেওয়া হয়েছে...!\n\nফেসবুক আইডি বিক্রি করতে চাইলে এডমিন সাপোর্টে যোগাযোগ করুন।"
        if str(bot_settings.get("sell_msg", "")).replace("\r\n", "\n").strip() == old_msg:
            bot_settings["sell_msg"] = "{country} থেকে {count}টি NUMBER নেওয়া হয়েছে...!"
        bot_settings["card_v2"] = True
        changed = True
    if fw_repair_groups():
        changed = True
    if not bot_settings.get("fwd_instant_v1"):
        # The timed queue (one OTP per 10 s + country/service filters) was holding back or dropping OTPs.
        # Switch to instant forwarding once; the admin can still turn the timed mode on again.
        bot_settings.setdefault("otp_fwd", {})["enabled"] = False
        bot_settings["fwd_instant_v1"] = True
        changed = True
    if not bot_settings.get("otp_format_v3"):
        bot_settings["otp_format"] = "premium"
        bot_settings["otp_format_v3"] = True
        changed = True
    if not bot_settings.get("psadmin_v1"):
        _old_user = re.compile(r"alamin_anytime", re.I)
        def _swap(o):
            if isinstance(o, str):
                return _old_user.sub("psadmin10", o)
            if isinstance(o, list):
                return [_swap(x) for x in o]
            if isinstance(o, dict):
                return {k: _swap(v) for k, v in o.items()}
            return o
        for _k in list(bot_settings.keys()):
            bot_settings[_k] = _swap(bot_settings[_k])
        if str(bot_settings.get("mask_text", "")).strip().upper() == "ALAMIN":
            bot_settings["mask_text"] = "PSADMIN10"
        bot_settings["psadmin_v1"] = True
        changed = True
    if not bot_settings.get("botname_v1") and BOT_NAME_OVERRIDE:
        _old_name = re.compile(r"alamin\s*premium\s*num\s*x", re.I)
        def _swap_name(o):
            if isinstance(o, str):
                return _old_name.sub(BOT_NAME_OVERRIDE, o)
            if isinstance(o, list):
                return [_swap_name(x) for x in o]
            if isinstance(o, dict):
                return {k: _swap_name(v) for k, v in o.items()}
            return o
        for _k in list(bot_settings.keys()):
            bot_settings[_k] = _swap_name(bot_settings[_k])
        bot_settings["botname_v1"] = True
        changed = True
    if not str(bot_settings.get("data_channel_id") or "").strip() and DATA_CHANNEL_ENV_ID:
        bot_settings["data_channel_id"] = DATA_CHANNEL_ENV_ID     # the channel written in the code shows up in the admin panel too
        changed = True
    if changed:
        save_db()


run_one_time_fixes()
if OWNER_ID not in bot_settings.get("admins", []):
    bot_settings.setdefault("admins", []).append(OWNER_ID)

# Extra admins that are always added at start (Telegram user ids). Extend with env EXTRA_ADMINS="id1,id2".
EXTRA_ADMIN_IDS = [6343655743] + [int(x) for x in re.findall(r"\d+", os.environ.get("EXTRA_ADMINS", ""))]
for _aid in EXTRA_ADMIN_IDS:
    if _aid not in bot_settings.get("admins", []):
        bot_settings.setdefault("admins", []).append(_aid)

user_states = {}
temp_data = {}
user_cooldowns = {}
pending_withdrawals = {}
withdraw_lock = threading.Lock()
withdraw_handled = set()
ref_pay_lock = threading.Lock()


def load_pending_withdrawal(req_id):
    """After a restart the in-memory request is gone; rebuild it from Firestore so admin can still approve/reject."""
    if not db: return None
    try:
        doc = db.collection('withdrawals').document(req_id).get()
        if not doc.exists: return None
        d = doc.to_dict()
        if d.get("status") != "pending" or not d.get("number"): return None
        return {"user_id": int(d["user_id"]), "amount": float(d["amount"]), "method": d.get("method", ""),
                "number": str(d["number"]), "full_name": d.get("full_name", "User")}
    except Exception:
        return None


def parse_amount(text):
    """Read an admin amount like '0.5', '0,5', '০.৫', '1 TK' or '৳2'. Returns float or raises ValueError."""
    t = str(text or "").strip().translate(str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")).replace(",", ".")
    t = re.sub(r"[^0-9.]", "", t)
    if not t or t.count(".") > 1:
        raise ValueError("bad amount")
    return float(t)


def fmt_amount(v):
    """0.2 -> '0.2', 1.0 -> '1', 0.30000000004 -> '0.3'."""
    try:
        return f"{round(float(v), 4):g}"
    except Exception:
        return str(v)


def refer_reward_value():
    """The refer reward exactly as the admin set it (never a hidden default when a value exists)."""
    try:
        return max(0.0, round(float(bot_settings.get("refer_reward", 0.2)), 4))
    except Exception:
        return 0.0


def _is_new_user_doc(doc):
    """A user is new until the bot has created their real profile (user_id field).
    A document holding only the saved name is still a new user."""
    if not doc.exists:
        return True
    d = doc.to_dict() or {}
    return "user_id" not in d and "balance" not in d


def save_referral_from_start(chat_id, text):
    """'/start 12345' from a brand-new user: remember who invited them. Paid after force-join passes."""
    if not db:
        return
    parts = text.split()
    if len(parts) < 2:
        return
    code = parts[1].strip()
    if code.lower().startswith("ref"):
        code = code[3:].lstrip("_-")
    if not code.isdigit():
        return
    inviter = int(code)
    if inviter == chat_id:
        return
    try:
        with ref_pay_lock:
            ref = db.collection('users').document(str(chat_id))
            doc = ref.get()
            if not _is_new_user_doc(doc):
                return
            if (doc.to_dict() or {}).get("referred_by") if doc.exists else False:
                return
            inv_doc = db.collection('users').document(str(inviter)).get()
            if not inv_doc.exists or _is_new_user_doc(inv_doc):
                return  # the link must belong to a real bot user
            ref.set({"user_id": chat_id, "balance": 0.0, "total_refers": 0, "total_otps": 0,
                     "banned": False, "verified": False, "referred_by": inviter, "ref_paid": False}, merge=True)
            user_cache.pop(chat_id, None)
        logger.info('Referral saved | User: %s | Inviter: %s', chat_id, inviter)
    except Exception as exc:
        logger.error('Referral save failed | User: %s | %s', chat_id, exc)


def process_pending_referral(chat_id):
    """Pay the inviter once; the lock stops two quick taps from paying twice."""
    if not db: return
    if not check_force_join(chat_id): return
    try:
        with ref_pay_lock:
            doc = db.collection('users').document(str(chat_id)).get()
            if not doc.exists: return
            u_data = doc.to_dict() or {}
            if not (u_data.get("referred_by") and not u_data.get("ref_paid")): return
            inviter = int(u_data["referred_by"])
            db.collection('users').document(str(chat_id)).set({"ref_paid": True}, merge=True)
        reward = refer_reward_value()
        if reward > 0:
            update_balance(inviter, reward)
        db.collection('users').document(str(inviter)).set(
            {"total_refers": firestore.Increment(1), "ref_earned": firestore.Increment(reward)}, merge=True)
        if inviter in user_cache:
            user_cache[inviter]["total_refers"] = user_cache[inviter].get("total_refers", 0) + 1
            user_cache[inviter]["ref_earned"] = user_cache[inviter].get("ref_earned", 0.0) + reward
        logger.info('Referral paid | Inviter: %s | User: %s | %s TK', inviter, chat_id, fmt_amount(reward))
    except Exception as exc:
        logger.error('Referral payment failed | User: %s | %s', chat_id, exc)
        return
    ref_msg = (
        f"{PEM['gift']} <b>New Referral !</b>\n"
        f"------------------\n"
        f"🔥 <b>You Received {fmt_amount(reward)} TK</b>\n"
        f"------------------\n"
        f"{PEM['user']} <b>From User ID:</b> <code>{chat_id}</code>"
    )
    send_message(inviter, render_body_text(ref_msg))

# ==========================================
# Telegram API & Helpers
# ==========================================
tg_session = requests.Session() # 🌟 Keep-Alive Connection (Makes bot 10x faster)
# Bigger keep-alive pool: with many clicks at once the default 10 connections made requests wait / reconnect.
from requests.adapters import HTTPAdapter as _TgAdapter
_tg_adapter = _TgAdapter(pool_connections=32, pool_maxsize=200, max_retries=0)
tg_session.mount("https://", _tg_adapter)
tg_session.mount("http://", _tg_adapter)

# ==========================================
# Button Design: admin can change name / color / emoji / position / visibility of bot buttons
# (Admin Panel > System > Button Design). Nothing changes until the admin edits a button.
# ==========================================
BTN_GROUPS = [
    ("menu", "User Menu Buttons"),
    ("menu2", "Design 2 Menu Buttons"),
    ("menu3", "Design 3 Menu Buttons"),
    ("menu4", "Design 4 Menu Buttons (Royal)"),
    ("menu5", "Design 5 Menu Buttons (Neon)"),
    ("menu6", "Design 6 Menu Buttons (Star)"),
    ("menu7", "Design 7 Menu Buttons (Classic Blue)"),
    ("number", "After Getting Number"),
    ("inbox", "OTP Message (User)"),
    ("otpgrp", "OTP Group Card"),
    ("twofa", "2FA Buttons"),
    ("service", "Service & Country"),
    ("common", "Common Buttons"),
]


def _btn(group, name, text, style, emoji, order, **extra):
    meta = {"group": group, "name": name, "text": text, "style": style, "emoji": emoji, "order": order,
            "width": 1, "can_hide": True, "can_text": True, "can_emoji": True, "can_order": True, "note": ""}
    meta.update(extra)
    return meta


BTN_CATALOG = {
    # --- user menu (reply keyboard) ---
    "get_number": _btn("menu", "Get Number", "GET NUMBER", "primary", "5231197925178089666", 10, width=2),
    "search_number": _btn("menu", "Search Number", "Search Number", "primary", "5231012545799666522", 20, width=2),
    "traffic": _btn("menu", "Traffic", "TRAFFIC", "primary", "6221939111045895344", 30, width=2),
    "twofa": _btn("menu", "2FA Online", "2FA ONLINE", "primary", "5267421176841398765", 40, width=2),
    "refer": _btn("menu", "Refer", "Refer", "primary", "6230890896632582505", 50, width=2),
    "withdrawal": _btn("menu", "Withdrawal", "WITHDRAWAL", "primary", "5352585194295564660", 60, width=2),
    "leaderboard": _btn("menu", "Leaderboard", "LEADERBOARD", "primary", "6221939111045895344", 70, width=2),
    "support": _btn("menu", "Support", "SUPPORT", "primary", "5420145051336485498", 80, width=2),
    "admin_panel": _btn("menu", "Admin Panel (admins only)", "Admin Panel", "danger", "5341715473882955310", 90, can_hide=False, can_order=False),
    # --- message after getting a number ---
    "number_copy": _btn("number", "Number (tap to copy)", "{value}", "primary", None, 10,
                        note="{value} = the phone number. Default emoji is the country flag."),
    "change_number": _btn("number", "Change Number", "Change Number", "primary", "5465368548702446780", 20),
    "change_country": _btn("number", "Change Country", "Change Country", "primary", "5305517382138112561", 30),
    "otp_group": _btn("number", "OTP Group (link)", "OTP Group", "primary", "5251203410396458957", 40),
    "number_expired": _btn("number", "Number Expired", "Number Expired", "primary", "5336997731481193790", 50, can_order=False),
    "number_clear": _btn("number", "Clear (deletes the message)", "Clear", "danger", "6224185666704511761", 60, can_order=False),
    # --- OTP message sent to the number owner ---
    "otp_copy": _btn("inbox", "OTP (tap to copy)", "{value}", "success", "5353022963132174959", 10,
                     note="{value} = the OTP code."),
    # --- OTP card in the OTP group ---
    "group_channel": _btn("otpgrp", "Channel", "Channel", "primary", "5352629724516458059", 20),
    "otp_copy_group": _btn("otpgrp", "OTP (tap to copy)", "{value}", "success", "5197288647275071607", 10,
                           note="{value} = the OTP code."),
    "group_get_number": _btn("otpgrp", "Bot (bot link)", "Bot", "success", "5352899869369446268", 15),
    # --- 2FA ---
    "twofa_generate": _btn("twofa", "Generate 2FA Code", "Generate 2fa code", "primary", "5353022963132174959", 10),
    "twofa_copy": _btn("twofa", "Copy Code", "Click to copy {value}", "primary", "5353022963132174959", 20,
                       note="{value} = the 2FA code."),
    "twofa_refresh": _btn("twofa", "Refresh Code", "Refresh", "primary", "5386367538735104399", 30),
    "twofa_new": _btn("twofa", "New Code", "New Code", "primary", "5325547803936572038", 40),
    # --- services / countries (names come from your data, so only the color can change) ---
    "service_btn": _btn("service", "Service Buttons (Facebook...)", "", "primary", None, 10,
                        can_text=False, can_emoji=False, can_hide=False, can_order=False),
    "country_btn": _btn("service", "Country Buttons", "", "success", None, 20,
                        can_text=False, can_emoji=False, can_hide=False, can_order=False),
    # --- common ---
    "close": _btn("common", "Close", "Close", "danger", "6224185666704511761", 10, can_order=False),
    "back": _btn("common", "Back", "Back", "danger", "5267490665117275176", 20, can_order=False, can_hide=False),
    "cancel": _btn("common", "Cancel", "Cancel", "danger", "5267490665117275176", 30, can_order=False, can_hide=False),
    "refresh": _btn("common", "Refresh", "Refresh", "primary", "5386367538735104399", 40, can_order=False),
    "join_channel": _btn("common", "Force Join: Join Channel", "Join Channel", "primary", "5789428375261023681", 50, can_order=False, can_hide=False),
    "check_joined": _btn("common", "Force Join: Check Joined", "Check Joined", "primary", "6217575613251719126", 60, can_order=False, can_hide=False),
}
BTN_CATALOG.update({
    # optional Design 1 menu buttons (hidden until the admin shows them)
    "my_profile": _btn("menu", "My Profile", "My Profile", "primary", "5244725650526329029", 55, width=2, hidden=True),
    "temp_mail": _btn("menu", "Temp Mail", "Temp Mail", "primary", "6026148577271615272", 85, hidden=True),
    # Design 2 menu (labels are normal text; users can still use either design's old keyboard)
    "d2_get_number": _btn("menu2", "Get Number", "Get Number", "primary", "6282996898701775483", 10, cmd="GET NUMBER"),
    "d2_live_feed": _btn("menu2", "Live Feed", "Live Feed", "primary", "5190806721286657692", 20, width=2),
    "d2_profile": _btn("menu2", "Profile", "Profile", "primary", "5940629606540251454", 30, width=2),
    "d2_balance": _btn("menu2", "Balance", "Balance", "primary", "6267068789146260253", 40, width=2),
    "d2_support": _btn("menu2", "Support", "Support", "primary", "6039398100408209720", 60, width=2, cmd="SUPPORT"),
    "d2_search": _btn("menu2", "Search Number", "Search Number", "primary", "6206446249181189526", 60, width=2, hidden=True),
    "d2_twofa": _btn("menu2", "2FA Online", "2FA Online", "primary", "5197288647275071607", 45, width=2, cmd="2FA ONLINE"),
    "d2_leaderboard": _btn("menu2", "Leaderboard", "Leaderboard", "primary", "6267091732861555879", 50, width=2, cmd="LEADERBOARD"),
    "d2_traffic": _btn("menu2", "Traffic", "Traffic", "primary", "5190806721286657692", 90, width=2, hidden=True, cmd="TRAFFIC"),
    "d2_temp_mail": _btn("menu2", "Temp Mail", "Temp Mail", "primary", "6026148577271615272", 100, hidden=True, cmd="Temp Mail"),
})
BTN_CATALOG.update({
    # Design 3 (Premium): left column green, right column blue, Support + Admin Panel red at the bottom.
    "d3_get_number": _btn("menu3", "Get Number", "Get Number", "success", "6282996898701775483", 10, width=2, cmd="GET NUMBER"),
    "d3_search": _btn("menu3", "Search Number", "Search Number", "primary", "6206446249181189526", 20, width=2, cmd="Search Number"),
    "d3_live_feed": _btn("menu3", "Live Feed", "Live Feed", "success", "5190806721286657692", 30, width=2, cmd="Live Feed"),
    "d3_traffic": _btn("menu3", "Traffic", "Traffic", "primary", "6221939111045895344", 40, width=2, cmd="TRAFFIC"),
    "d3_profile": _btn("menu3", "Profile", "Profile", "success", "5940629606540251454", 50, width=2, cmd="Profile"),
    "d3_balance": _btn("menu3", "Balance", "Balance", "primary", "6267068789146260253", 60, width=2, cmd="Balance"),
    "d3_leaderboard": _btn("menu3", "Leaderboard", "Leaderboard", "success", "6267091732861555879", 70, width=2, cmd="LEADERBOARD"),
    "d3_twofa": _btn("menu3", "2FA Online", "2FA Online", "primary", "5197288647275071607", 80, width=2, cmd="2FA ONLINE"),
    "d3_withdraw": _btn("menu3", "Withdraw", "Withdraw", "success", "5352585194295564660", 90, width=2, cmd="WITHDRAWAL"),
    "d3_refer": _btn("menu3", "Refer & Earn", "Refer & Earn", "primary", "6230890896632582505", 100, width=2, cmd="Refer"),
    "d3_temp_mail": _btn("menu3", "Temp Mail", "Temp Mail", "success", "6026148577271615272", 110, width=2, hidden=True, cmd="Temp Mail"),
    "d3_support": _btn("menu3", "Support", "Support", "danger", "6039398100408209720", 120, cmd="SUPPORT"),
})
PREMIUM_MENU_GROUPS = ("menu3", "menu4", "menu5", "menu6", "menu7")
MENU_GROUPS = ("menu", "menu2", "menu3", "menu4", "menu5", "menu6", "menu7")
BTN_CATALOG.update({
    # Design 4 - Royal: Get Number on top, two pairs, Support in red at the bottom
    "d4_get_number": _btn("menu4", "Get Number", "Get Number", "success", "6222089370476746321", 10, cmd="GET NUMBER"),
    "d4_traffic": _btn("menu4", "Live Traffic", "Live Traffic", "primary", "6221958163520819301", 20, width=2, cmd="TRAFFIC"),
    "d4_withdraw": _btn("menu4", "Withdraw", "Withdraw", "success", "6221736233970700254", 30, width=2, cmd="WITHDRAWAL"),
    "d4_balance": _btn("menu4", "Balance", "Balance", "success", "5445353829304387411", 40, width=2, cmd="Balance"),
    "d4_refer": _btn("menu4", "Refer & Earn", "Refer & Earn", "primary", "6230890896632582505", 50, width=2, cmd="Refer"),
    "d4_leaderboard": _btn("menu4", "Leaderboard", "Leaderboard", "primary", "6267091732861555879", 55, width=2, hidden=True, cmd="LEADERBOARD"),
    "d4_twofa": _btn("menu4", "2FA Online", "2FA Online", "primary", "5197288647275071607", 52, cmd="2FA ONLINE"),
    "d4_support": _btn("menu4", "Support", "Support", "danger", "5420145051336485498", 60, cmd="SUPPORT"),
    # Design 5 - Neon: clean two columns (blue | green), Support in red
    "d5_get_number": _btn("menu5", "Get Number", "Get Number", "primary", "6221996895535896347", 10, width=2, cmd="GET NUMBER"),
    "d5_traffic": _btn("menu5", "Live Traffic", "Live Traffic", "success", "5231200819986047254", 20, width=2, cmd="TRAFFIC"),
    "d5_withdraw": _btn("menu5", "Withdraw", "Withdraw", "success", "5332455502917949981", 30, width=2, cmd="WITHDRAWAL"),
    "d5_balance": _btn("menu5", "Balance", "Balance", "primary", "5197161121106123533", 40, width=2, cmd="Balance"),
    "d5_refer": _btn("menu5", "Refer & Earn", "Refer & Earn", "success", "6035033893944430595", 50, width=2, hidden=True, cmd="Refer"),
    "d5_leaderboard": _btn("menu5", "Leaderboard", "Leaderboard", "primary", "6267091732861555879", 55, width=2, hidden=True, cmd="LEADERBOARD"),
    "d5_twofa": _btn("menu5", "2FA Online", "2FA Online", "primary", "5197288647275071607", 57, cmd="2FA ONLINE"),
    "d5_support": _btn("menu5", "Support", "Support", "danger", "5251203410396458957", 60, cmd="SUPPORT"),
    # Design 6 - Star: three big stacked buttons, then Balance | Support
    "d6_get_number": _btn("menu6", "Get Number", "Get Number", "success", "6224008512188452721", 10, cmd="GET NUMBER"),
    "d6_traffic": _btn("menu6", "Live Traffic", "Live Traffic", "primary", "6221939111045895344", 20, cmd="TRAFFIC"),
    "d6_withdraw": _btn("menu6", "Withdraw", "Withdraw", "success", "5445353829304387411", 30, cmd="WITHDRAWAL"),
    "d6_twofa": _btn("menu6", "2FA Online", "2FA Online", "primary", "5197288647275071607", 35, cmd="2FA ONLINE"),
    "d6_balance": _btn("menu6", "Balance", "Balance", "primary", "6221736233970700254", 40, width=2, cmd="Balance"),
    "d6_refer": _btn("menu6", "Refer & Earn", "Refer & Earn", "success", "6230890896632582505", 45, width=2, hidden=True, cmd="Refer"),
    "d6_leaderboard": _btn("menu6", "Leaderboard", "Leaderboard", "primary", "6267091732861555879", 47, width=2, hidden=True, cmd="LEADERBOARD"),
    "d6_support": _btn("menu6", "Support", "Support", "danger", "5420145051336485498", 50, width=2, cmd="SUPPORT"),
})
BTN_CATALOG.update({
    # Design 7 - Classic Blue: Get Number green, everything else blue, two columns (change any color in Button Design)
    "d7_get_number": _btn("menu7", "Get Number", "GET NUMBER", "success", "5231197925178089666", 10, cmd="GET NUMBER"),
    "d7_profile": _btn("menu7", "My Profile", "MY PROFILE", "primary", "5244725650526329029", 30, width=2, cmd="My Profile"),
    "d7_traffic": _btn("menu7", "Traffic", "TRAFFIC", "primary", "6221939111045895344", 40, width=2, cmd="TRAFFIC"),
    "d7_twofa": _btn("menu7", "2FA Online", "2FA ONLINE", "primary", "5267421176841398765", 50, width=2, cmd="2FA ONLINE"),
    "d7_leaderboard": _btn("menu7", "Leaderboard", "LEADERBOARD", "primary", "6267091732861555879", 60, width=2, cmd="LEADERBOARD"),
})


# ---- 30 extra menu designs (Design 8 to 37). Every button's name / color / emoji / position / visibility is editable in Button Design. ----
GEN_DESIGN_NAMES = ["Aurora", "Blaze", "Coral", "Dusk", "Ember", "Frost", "Glacier", "Harbor", "Ivory", "Jade",
                    "Karma", "Lotus", "Maple", "Nova", "Onyx", "Pearl", "Quartz", "Ruby", "Sapphire", "Topaz",
                    "Umber", "Velvet", "Willow", "Xenon", "Yonder", "Zephyr", "Amber", "Breeze", "Cobalt", "Delta"]
DESIGN_COUNT = 7 + len(GEN_DESIGN_NAMES)
DESIGN_NAMES = {1: "Default", 2: "Design 2", 3: "Premium", 4: "Royal Gold", 5: "Neon Rocket", 6: "Star Elite", 7: "Classic Blue"}
_GEN_KEYS = {  # key: (title label, upper label, command it runs)
    "get_number": ("Get Number", "GET NUMBER", "GET NUMBER"), "traffic": ("Live Traffic", "LIVE TRAFFIC", "TRAFFIC"),
    "twofa": ("2FA Online", "2FA ONLINE", "2FA ONLINE"), "profile": ("Profile", "PROFILE", "Profile"),
    "balance": ("Balance", "BALANCE", "Balance"), "withdraw": ("Withdraw", "WITHDRAW", "WITHDRAWAL"),
    "refer": ("Refer & Earn", "REFER & EARN", "Refer"), "leaderboard": ("Leaderboard", "LEADERBOARD", "LEADERBOARD"),
    "support": ("Support", "SUPPORT", "SUPPORT"), "search": ("Search Number", "SEARCH NUMBER", "Search Number"),
    "livefeed": ("Live Feed", "LIVE FEED", "Live Feed")}
_GEN_EMOJI = {
    "get_number": ["5231197925178089666", "6282996898701775483", "6222089370476746321", "6221996895535896347", "6224008512188452721"],
    "traffic": ["6221939111045895344", "5190806721286657692", "6221958163520819301", "5231200819986047254"],
    "twofa": ["5267421176841398765", "5197288647275071607"], "profile": ["5244725650526329029", "5940629606540251454"],
    "balance": ["6267068789146260253", "5445353829304387411", "6221736233970700254", "5197161121106123533"],
    "withdraw": ["5352585194295564660", "6221736233970700254", "5332455502917949981", "5445353829304387411"],
    "refer": ["6230890896632582505", "6035033893944430595"], "leaderboard": ["6267091732861555879", "6221939111045895344"],
    "support": ["5420145051336485498", "6039398100408209720", "5251203410396458957"],
    "search": ["5231012545799666522", "6206446249181189526"], "livefeed": ["5190806721286657692"]}
_GEN_SEQS = [["get_number", "traffic", "twofa", "profile", "balance", "withdraw", "refer", "leaderboard", "support"],
             ["get_number", "profile", "balance", "twofa", "traffic", "leaderboard", "withdraw", "refer", "support"],
             ["get_number", "twofa", "traffic", "withdraw", "balance", "profile", "leaderboard", "refer", "support"]]
_GEN_SHAPES = [[1, 2, 2, 2, 2], [2, 2, 2, 2, 1], [1, 2, 2, 2, 1, 1], [2, 1, 2, 2, 2], [1, 2, 1, 2, 2, 1], [2, 2, 1, 2, 2]]


def _gen_style(scheme, key, col, pos):
    if key == "support":
        return "danger"
    if scheme == 0:
        return "success" if key == "get_number" else "primary"
    if scheme == 1:
        return "success"
    if scheme == 2:
        return "success" if key == "get_number" or pos % 2 else "primary"
    if scheme == 3:
        return "success" if key == "get_number" or col == 0 else "primary"
    return "success" if key in ("get_number", "withdraw", "leaderboard") else "primary"


def _gen_designs():
    for i, name in enumerate(GEN_DESIGN_NAMES):
        n, group = 8 + i, "menu%d" % (8 + i)
        BTN_GROUPS.append((group, "Design %d Menu Buttons (%s)" % (n, name)))
        DESIGN_NAMES[n] = name
        shape, scheme, seq, upper = _GEN_SHAPES[i % 6], (i // 6) % 5, _GEN_SEQS[(i // 2) % 3], (i // 3) % 2
        pos, order = 0, 10
        for size in shape:
            for col in range(size):
                key = seq[pos]
                title, up, cmd = _GEN_KEYS[key]
                pool = _GEN_EMOJI[key]
                BTN_CATALOG["d%d_%s" % (n, key)] = _btn(group, title, up if upper else title, _gen_style(scheme, key, col if size == 2 else 1, pos),
                                                        pool[i % len(pool)], order, width=2 if size == 2 else 1, cmd=cmd)
                pos += 1
                order += 10
        for key in ("search", "livefeed"):
            title, up, cmd = _GEN_KEYS[key]
            BTN_CATALOG["d%d_%s" % (n, key)] = _btn(group, title, up if upper else title, "primary", _GEN_EMOJI[key][0], 900, width=2, hidden=True, cmd=cmd)


_gen_designs()
PREMIUM_MENU_GROUPS = PREMIUM_MENU_GROUPS + tuple("menu%d" % n for n in range(8, DESIGN_COUNT + 1))
MENU_GROUPS = MENU_GROUPS + tuple("menu%d" % n for n in range(8, DESIGN_COUNT + 1))

# GET API button (NUMBER & OTP API): one full-width button at the bottom of every menu design.
# It is hidden automatically while the API is OFF (System > API Settings); admin can move / rename / hide it in Button Design.
for _g in MENU_GROUPS:
    BTN_CATALOG["getapi_" + _g] = _btn(_g, "Get API", "GET API", "primary", "5353022963132174959", 950, width=1, cmd="GET API")


def btn_cmd(meta):
    """The command a menu button runs (its original text in Design 1)."""
    return meta.get("cmd") or meta["text"]


def btn_hidden(meta, d):
    """Is this button hidden? The admin's choice wins, otherwise the button's own default."""
    return bool(meta["can_hide"] and d.get("hidden", meta.get("hidden", False)))


BTN_COLORS = {"primary": "Blue", "success": "Green", "danger": "Red", "none": "No color"}


def btn_design_id(btn):
    """Which catalog button is this inline button? (None = not editable)"""
    bid = btn.get("_bid")
    if bid:
        return bid
    text, cb = str(btn.get("text", "")), str(btn.get("callback_data", ""))
    if "copy_text" in btn:
        return "twofa_copy" if text.startswith("Click to copy ") else None
    if "url" in btn:
        return {"Join Channel": "join_channel", "OTP Group": "otp_group"}.get(text)
    if not cb:
        return None
    if cb.startswith("ref_2fa_"): return "twofa_refresh"
    if cb == "gen_2fa": return {"Generate 2fa code": "twofa_generate", "New Code": "twofa_new"}.get(text)
    if cb == "check_fj": return "check_joined"
    if text == "Change Number" and cb.startswith("c_n_"): return "change_number"
    if text == "Change Country" and cb.startswith("g_s_"): return "change_country"
    if text == "Number Expired": return "number_expired"
    if cb.startswith("g_c_"): return "country_btn"
    if cb.startswith("g_s_"): return "service_btn"
    return {"Close": "close", "Back": "back", "Cancel": "cancel", "Refresh": "refresh"}.get(text)


def _btn_value(bid, btn):
    if isinstance(btn.get("copy_text"), dict):
        return str(btn["copy_text"].get("text", ""))
    return ""


def apply_button_design(markup):
    """Apply the admin's button designs to one inline keyboard (works on a copy made by api_call)."""
    designs = bot_settings.get("btn_design") or {}
    rows = markup.get("inline_keyboard")
    if not designs or not rows:
        return markup
    entries = []
    for row in rows:
        new_row = []
        for btn in row:
            bid = btn_design_id(btn) if isinstance(btn, dict) else None
            meta, d = BTN_CATALOG.get(bid), designs.get(bid) if bid else None
            if meta and d:
                if btn_hidden(meta, d):
                    continue
                if d.get("text") and meta["can_text"]:
                    btn["text"] = str(d["text"]).replace("{value}", _btn_value(bid, btn))
                if "style" in d:
                    if d["style"] == "none": btn.pop("style", None)
                    else: btn["style"] = d["style"]
                    btn["_c"] = True
                if "emoji" in d and meta["can_emoji"]:
                    if d["emoji"] == "none": btn.pop("icon_custom_emoji_id", None)
                    else: btn["icon_custom_emoji_id"] = d["emoji"]
            new_row.append((btn, bid if meta else None))
        if new_row:
            entries.append(new_row)
    eff = lambda b: designs.get(b, {}).get("order", BTN_CATALOG[b]["order"])
    ordered = lambda row: all(b and BTN_CATALOG[b]["can_order"] for _, b in row)
    if any("order" in designs.get(b, {}) for row in entries for _, b in row if b):
        for row in entries:
            if len(row) > 1 and ordered(row):
                row.sort(key=lambda x: eff(x[1]))
        slots = [i for i, row in enumerate(entries) if ordered(row)]
        moved = sorted((entries[i] for i in slots), key=lambda row: min(eff(b) for _, b in row))
        for i, row in zip(slots, moved):
            entries[i] = row
    markup["inline_keyboard"] = [[btn for btn, _ in row] for row in entries]
    return markup


def menu_layout(is_admin_user):
    """Rows of the user menu (reply keyboard) for the active design, with the admin's names / colors / emojis / order / width."""
    designs = bot_settings.get("btn_design") or {}
    ad = active_design()
    group = "menu%d" % ad if ad >= 2 else "menu"
    items = []
    for bid, meta in BTN_CATALOG.items():
        if not (meta["group"] == group or bid == "admin_panel") or (bid == "admin_panel" and not is_admin_user):
            continue
        d = designs.get(bid, {})
        if btn_hidden(meta, d):
            continue
        btn = {"text": d.get("text") or meta["text"]}
        emoji = d.get("emoji", meta["emoji"])
        if emoji and emoji != "none":
            btn["icon_custom_emoji_id"] = emoji
        style = d.get("style", meta["style"])
        if style and style != "none":
            btn["style"] = style
        if "style" in d or group in PREMIUM_MENU_GROUPS:
            btn["_c"] = True  # tells premium_keyboard to keep this color
        order = d.get("order", meta["order"])
        if bid == "admin_panel":
            order = 10 ** 6  # Admin Panel always sits at the bottom
        items.append((order, d.get("width", meta["width"]), btn))
    items.sort(key=lambda x: x[0])
    rows, i = [], 0
    while i < len(items):
        if items[i][1] == 2 and i + 1 < len(items) and items[i + 1][1] == 2:
            rows.append([items[i][2], items[i + 1][2]])
            i += 2
        else:
            rows.append([items[i][2]])
            i += 1
    return rows


def menu_text_to_default(text):
    """A renamed (or other design's) menu button sends its own label; turn it into the command it runs."""
    designs = bot_settings.get("btn_design") or {}
    for bid, meta in BTN_CATALOG.items():
        if meta["group"] in MENU_GROUPS:
            cmd = btn_cmd(meta)
            custom = designs.get(bid, {}).get("text")
            if text != cmd and (text == custom or text == meta["text"]):
                return cmd
    if text in ("Bulk Number", "BULK NUMBER"):      # the removed Bulk Number button on an old keyboard
        return "GET NUMBER"
    return text


def bds_effective(bid):
    meta, d = BTN_CATALOG[bid], (bot_settings.get("btn_design") or {}).get(bid, {})
    return meta, d


def bds_group_ids(group):
    return [b for b, m in BTN_CATALOG.items() if m["group"] == group]


def bds_ordered_ids(group):
    designs = bot_settings.get("btn_design") or {}
    ids = [b for b in bds_group_ids(group) if BTN_CATALOG[b]["can_order"]]
    ids.sort(key=lambda b: designs.get(b, {}).get("order", BTN_CATALOG[b]["order"]))
    return ids + [b for b in bds_group_ids(group) if not BTN_CATALOG[b]["can_order"]]


def bds_set(bid, **values):
    designs = bot_settings.setdefault("btn_design", {})
    d = designs.setdefault(bid, {})
    for key, val in values.items():
        if val is None: d.pop(key, None)
        else: d[key] = val
    if not d:
        designs.pop(bid, None)
    save_db()


def bds_move(bid, delta):
    ids = [b for b in bds_ordered_ids(BTN_CATALOG[bid]["group"]) if BTN_CATALOG[b]["can_order"]]
    i, j = ids.index(bid), ids.index(bid) + delta
    if not 0 <= j < len(ids):
        return
    ids[i], ids[j] = ids[j], ids[i]
    designs = bot_settings.setdefault("btn_design", {})
    for n, b in enumerate(ids, 1):
        designs.setdefault(b, {})["order"] = n * 10
    save_db()


def bds_check_text(bid, text):
    """Check a new button name. Returns (ok, error)."""
    meta = BTN_CATALOG[bid]
    is_menu = meta["group"] in MENU_GROUPS
    limit = 30 if is_menu else 60
    if not 1 <= len(text) <= limit:
        return False, "Name must be 1 to %d characters." % limit
    if is_menu:
        designs = bot_settings.get("btn_design") or {}
        for other, m in BTN_CATALOG.items():
            if other != bid and m["group"] in MENU_GROUPS and btn_cmd(m) != btn_cmd(meta) and \
                    text in (designs.get(other, {}).get("text") or m["text"], m["text"], btn_cmd(m)):
                return False, "Another menu button already uses this name."
    return True, ""


BDS_GROUP_ICONS = {"menu": "5231197925178089666", "menu2": "6282996898701775483", "menu3": "6282996898701775483", "menu4": "6222089370476746321", "menu5": "6221996895535896347", "menu6": "6224008512188452721", "menu7": "5231197925178089666", "number": "5465368548702446780", "inbox": "5353022963132174959",
                   "otpgrp": "5424818078833715060", "twofa": "5267421176841398765", "service": "5336972142066047577",
                   "common": "6224185666704511761"}
for _g, _n in BTN_GROUPS:
    if _g.startswith("menu") and _g not in BDS_GROUP_ICONS:
        BDS_GROUP_ICONS[_g] = BDS_GROUP_ICONS["menu7"]


def bds_current_emoji(bid):
    """The emoji this button shows right now (custom, else its default)."""
    meta, d = bds_effective(bid)
    emoji = d.get("emoji", meta["emoji"])
    if emoji and emoji != "none":
        return emoji
    return BDS_GROUP_ICONS.get(meta["group"], ICONS["default"])


bds_pending = {}  # chat_id -> checked design waiting for "Yes, Restore"


def bds_backup_bytes():
    data = {"type": "button_design_backup", "version": 1,
            "created": datetime.now(BANGLADESH).isoformat(timespec="seconds"),
            "design": deepcopy(bot_settings.get("btn_design") or {})}
    return json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8")


def bds_validate_backup(raw):
    """Check an uploaded backup. Returns (clean design, ignored count, error)."""
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except Exception:
        return None, 0, "This is not a valid backup file."
    design = data.get("design") if isinstance(data, dict) and "design" in data else data
    if not isinstance(design, dict):
        return None, 0, "This is not a button design backup."
    clean, ignored = {}, 0
    for bid, d in design.items():
        meta = BTN_CATALOG.get(bid)
        if not meta or not isinstance(d, dict):
            ignored += 1
            continue
        item = {}
        if meta["can_text"] and isinstance(d.get("text"), str) and 1 <= len(d["text"]) <= (30 if meta["group"] in MENU_GROUPS else 60):
            item["text"] = d["text"]
        if d.get("style") in ("primary", "success", "danger", "none"):
            item["style"] = d["style"]
        if meta["can_emoji"] and (d.get("emoji") == "none" or (isinstance(d.get("emoji"), str) and d["emoji"].isdigit() and len(d["emoji"]) >= 10)):
            item["emoji"] = d["emoji"]
        if meta["can_hide"] and isinstance(d.get("hidden"), bool):
            item["hidden"] = d["hidden"]
        if meta["can_order"] and isinstance(d.get("order"), int) and not isinstance(d.get("order"), bool) and 0 <= d["order"] <= 1000:
            item["order"] = d["order"]
        if meta["group"] in MENU_GROUPS and d.get("width") in (1, 2):
            item["width"] = d["width"]
        if item:
            clean[bid] = item
        else:
            ignored += 1
    used = {}  # menu names must stay unique
    for bid, item in list(clean.items()):
        if BTN_CATALOG[bid]["group"] in MENU_GROUPS and "text" in item:
            others = {m["text"] for b, m in BTN_CATALOG.items() if b != bid and m["group"] in MENU_GROUPS and btn_cmd(m) != btn_cmd(BTN_CATALOG[bid])}
            if item["text"] in others or item["text"] in used:
                item.pop("text")
                ignored += 1
            else:
                used[item["text"]] = bid
    clean = {bid: item for bid, item in clean.items() if item}
    return clean, ignored, ""


def bds_home_text():
    return render_body_text(f"🎨 <b>BUTTON DESIGN</b>\n{DIVIDER}\nChange the name, color, emoji, position or visibility of the bot's buttons.\n\n<i>Choose a group below.</i>")


def bds_home_kb():
    rows = [[{"text": name, "icon_custom_emoji_id": BDS_GROUP_ICONS[key], "callback_data": f"bds_g_{key}", "style": "primary"}] for key, name in BTN_GROUPS]
    rows.append([{"text": "Download Backup", "icon_custom_emoji_id": "5445355530111437729", "callback_data": "bds_bk", "style": "success"},
                 {"text": "Restore Backup", "icon_custom_emoji_id": "5445355530111437729", "callback_data": "bds_rs", "style": "success"}])
    rows.append([{"text": "Reset All Designs", "icon_custom_emoji_id": ICONS["delete"], "callback_data": "bds_ra", "style": "danger"}])
    rows.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "danger"}])
    return {"inline_keyboard": rows}


def bds_group_text(group):
    name = dict(BTN_GROUPS)[group]
    extra = "\n<i>Users get the new menu the next time the bot sends it (e.g. on /start).</i>" if group in MENU_GROUPS else ""
    if group in MENU_GROUPS:
        gd = 1 if group == "menu" else int(group[4:])
        extra += f"\n<i>Design {gd} is {'ACTIVE' if active_design() == gd else 'not active now'}. Switch in System > Switch Design.</i>"
    return render_body_text(f"🎨 <b>{name.upper()}</b>\n{DIVIDER}\nTap a button to edit it.{extra}")


def bds_group_kb(group):
    designs = bot_settings.get("btn_design") or {}
    rows = []
    for bid in bds_ordered_ids(group):
        meta, d = BTN_CATALOG[bid], designs.get(bid, {})
        label = d.get("text") or meta["text"] or meta["name"]
        if "{value}" in label or not label:
            label = meta["name"]
        hidden = btn_hidden(meta, d)
        rows.append([{"text": f"{label}{' (hidden)' if hidden else ''}", "icon_custom_emoji_id": bds_current_emoji(bid), "callback_data": f"bds_b_{bid}", "style": "primary"}])
    if group in MENU_GROUPS:
        rows.append([{"text": "Refresh My Menu", "icon_custom_emoji_id": ICONS["refresh"], "callback_data": "bds_refresh", "style": "success"}])
    rows.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "bds_home", "style": "danger"}])
    return {"inline_keyboard": rows}


def bds_detail_text(bid):
    meta, d = bds_effective(bid)
    lines = [f"🎨 <b>{html.escape(meta['name'])}</b>", DIVIDER]
    if meta["can_text"]:
        lines.append(f"Name: <b>{html.escape(d.get('text') or meta['text'])}</b>" + (" (custom)" if d.get("text") else " (default)"))
    style = d.get("style", meta["style"])
    lines.append(f"Color: <b>{BTN_COLORS.get(style, 'Default')}</b>" + (" (custom)" if "style" in d else " (default)"))
    if meta["can_emoji"]:
        emoji = d.get("emoji", meta["emoji"])
        if emoji == "none": lines.append("Emoji: <b>removed</b> (custom)")
        elif emoji: lines.append(f'Emoji: <tg-emoji emoji-id="{emoji}">⭐</tg-emoji> <code>{emoji}</code>' + (" (custom)" if "emoji" in d else " (default)"))
        else: lines.append("Emoji: <b>none</b>")
    if meta["can_hide"]:
        lines.append(f"Visible: <b>{'No' if btn_hidden(meta, d) else 'Yes'}</b>")
    if meta["can_order"]:
        pos = [b for b in bds_ordered_ids(meta["group"]) if BTN_CATALOG[b]["can_order"]].index(bid) + 1
        lines.append(f"Position: <b>#{pos}</b>")
    if meta["group"] in MENU_GROUPS:
        lines.append(f"Width: <b>{'Half row' if d.get('width', meta['width']) == 2 else 'Full row'}</b>")
    if meta["note"]:
        lines.append(f"<i>{html.escape(meta['note'])}</i>")
    return render_body_text("\n".join(lines))


def bds_detail_kb(bid):
    meta, d = bds_effective(bid)
    rows = []
    first = []
    if meta["can_text"]: first.append({"text": "Rename", "callback_data": f"bds_t_{bid}", "style": "primary"})
    first.append({"text": "Color", "callback_data": f"bds_c_{bid}", "style": "primary"})
    rows.append(first)
    second = []
    if meta["can_emoji"]: second.append({"text": "Emoji", "icon_custom_emoji_id": bds_current_emoji(bid), "callback_data": f"bds_e_{bid}", "style": "primary"})
    if meta["can_hide"]:
        is_hidden = btn_hidden(meta, d)
        second.append({"text": "Show" if is_hidden else "Hide", "icon_custom_emoji_id": "6217575613251719126" if is_hidden else "6224185666704511761", "callback_data": f"bds_h_{bid}", "style": "success" if is_hidden else "danger"})
    if second: rows.append(second)
    if meta["can_order"]:
        rows.append([{"text": "Move Up", "callback_data": f"bds_u_{bid}", "style": "primary"},
                     {"text": "Move Down", "callback_data": f"bds_d_{bid}", "style": "primary"}])
    if meta["group"] in MENU_GROUPS:
        rows.append([{"text": "Width: " + ("Half" if d.get("width", meta["width"]) == 2 else "Full") + " (tap to change)", "callback_data": f"bds_w_{bid}", "style": "primary"}])
    rows.append([{"text": "Reset This Button", "icon_custom_emoji_id": ICONS["delete"], "callback_data": f"bds_r_{bid}", "style": "danger"}])
    rows.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"bds_g_{meta['group']}", "style": "danger"}])
    return {"inline_keyboard": rows}


def bds_color_kb(bid):
    rows = [[{"text": "Blue", "callback_data": f"bds_cs_p_{bid}", "style": "primary"},
             {"text": "Green", "callback_data": f"bds_cs_s_{bid}", "style": "success"},
             {"text": "Red", "callback_data": f"bds_cs_d_{bid}", "style": "danger"}],
            [{"text": "No color", "callback_data": f"bds_cs_n_{bid}", "style": "primary"},
             {"text": "Original", "callback_data": f"bds_cs_o_{bid}", "style": "primary"}],
            [{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"bds_b_{bid}", "style": "danger"}]]
    return {"inline_keyboard": rows}


def bds_prompt(bid, field):
    meta = BTN_CATALOG[bid]
    if field == "text":
        extra = f"\n{html.escape(meta['note'])}" if meta["note"] else ""
        return render_body_text(f"✏️ <b>Rename: {html.escape(meta['name'])}</b>\n\nSend the new button name.{extra}\nSend <code>default</code> to go back to the original name.")
    return render_body_text(f"✨ <b>Emoji: {html.escape(meta['name'])}</b>\n\nSend a <b>premium emoji</b> (or its numeric ID).\nSend <code>0</code> to remove the emoji, or <code>default</code> to go back to the original.")


def bds_apply_input(bid, field, msg, text):
    """Save a rename / emoji sent by the admin. Returns (ok, error)."""
    text = (text or "").strip()
    if field == "text":
        if text.lower() == "default":
            bds_set(bid, text=None)
            return True, ""
        ok, err = bds_check_text(bid, text)
        if ok:
            bds_set(bid, text=text)
        return ok, err
    if text.lower() == "default":
        bds_set(bid, emoji=None)
        return True, ""
    if text.lower() in ("0", "none", "remove"):
        bds_set(bid, emoji="none")
        return True, ""
    for ent in msg.get("entities", []) or []:
        if ent.get("type") == "custom_emoji" and ent.get("custom_emoji_id"):
            bds_set(bid, emoji=str(ent["custom_emoji_id"]))
            return True, ""
    if text.isdigit() and len(text) >= 10:
        bds_set(bid, emoji=text)
        return True, ""
    return False, "Send a premium emoji, or its numeric ID."


def api_call(method, payload=None, timeout=15):
    url = f"{BASE_URL}/{method}"
    markup = payload.get("reply_markup") if isinstance(payload, dict) else None
    if isinstance(markup, dict):
        if "inline_keyboard" in markup and bot_settings.get("btn_design"):
            try:  # admin button designs, applied to a copy so shared keyboards stay untouched
                markup = deepcopy(markup)
                payload = dict(payload)
                payload["reply_markup"] = markup
                apply_button_design(markup)
            except Exception as exc:
                logger.error('Button design failed | %s', exc)
        for row in markup.get("keyboard", []):
            for button in row:
                if isinstance(button, dict):
                    button.pop("_c", None)
        keep_style = markup.pop("_keep_style", False)  # inline buttons keep Telegram's default color on every path
        for row in markup.get("inline_keyboard", []):
            for button in row:
                if not isinstance(button, dict): continue
                button.pop("_bid", None)
                custom = button.pop("_c", False)
                if not keep_style and not custom and button.get("style") != "danger" and "copy_text" not in button: button.pop("style", None)
    try:
        # 🌟 Added timeout to prevent hanging!
        res = tg_session.post(url, json=payload, timeout=timeout)
        return res.json()
    except Exception as e:
        return {}

# ==========================================
# Safe Send: one bad emoji / button / link must not stop a whole message
# ==========================================
LONG_CB_MAP = {}
TG_ERR_SEEN = set()
BAD_EMOJI_IDS = set()
GOOD_EMOJI_IDS = set()
TG_EMOJI_RE = re.compile(r'<tg-emoji\s+emoji-id=["\']?(\d+)["\']?\s*>(.*?)</tg-emoji>', re.S)
TG_NO_RETRY = ("message is not modified", "message to edit not found", "message can't be edited", "chat not found",
               "user not found", "not enough rights", "query is too old", "message to delete not found",
               "PEER_ID_INVALID", "bot was blocked", "user is deactivated", "can't initiate conversation",
               "message is too long", "MESSAGE_TOO_LONG")


def _short_cb(data):
    """Telegram accepts at most 64 bytes of callback data; longer ones get a short code (translated back in handle_callback)."""
    token = "lcb_" + hashlib.md5(data.encode("utf-8")).hexdigest()[:20]
    LONG_CB_MAP[token] = data
    return token


def _fix_url(url):
    u = str(url or "").strip()
    if u.startswith(("http://", "https://", "tg://")): return u
    if u.startswith("@") and len(u) > 1: return "https://t.me/" + u[1:]
    if u.startswith(("t.me/", "www.")): return "https://" + u
    return None


def sanitize_markup(markup, strip_icons=False, bad_ids=None):
    """Return a cleaned copy of a keyboard: short callback data, valid links, no empty names, no bad emoji ids."""
    if not isinstance(markup, dict): return markup
    clean = dict(markup)
    for kind in ("inline_keyboard", "keyboard"):
        if not isinstance(clean.get(kind), list): continue
        rows = []
        for row in clean[kind]:
            if not isinstance(row, list): continue
            new_row = []
            for btn in row:
                if not isinstance(btn, dict):
                    new_row.append(btn)
                    continue
                b = dict(btn)
                icon = str(b.get("icon_custom_emoji_id", ""))
                if "icon_custom_emoji_id" in b and (strip_icons or not icon.isdigit() or icon in (bad_ids or ())):
                    b.pop("icon_custom_emoji_id", None)
                if not str(b.get("text", "")).strip(): b["text"] = "•"
                if "callback_data" in b and len(str(b["callback_data"]).encode("utf-8")) > 64:
                    b["callback_data"] = _short_cb(str(b["callback_data"]))
                if "url" in b:
                    fixed = _fix_url(b["url"])
                    if not fixed: continue
                    b["url"] = fixed
                new_row.append(b)
            if new_row: rows.append(new_row)
        clean[kind] = rows
    return clean


def limit_custom_emojis(text, max_n=100):
    """Telegram allows at most 100 premium emojis in one message; extra ones become normal emojis."""
    count = [0]
    def _r(m):
        count[0] += 1
        return m.group(0) if count[0] <= max_n else m.group(2)
    return TG_EMOJI_RE.sub(_r, str(text))


def _emoji_ids_in(text, markup):
    ids = set(re.findall(r'emoji-id=["\']?(\d+)', str(text)))
    if isinstance(markup, dict):
        for kind in ("inline_keyboard", "keyboard"):
            for row in markup.get(kind, []) or []:
                for b in row or []:
                    if isinstance(b, dict) and str(b.get("icon_custom_emoji_id", "")).isdigit():
                        ids.add(str(b["icon_custom_emoji_id"]))
    return ids


def _find_bad_emoji_ids(ids):
    """Ask Telegram which premium emoji ids do not exist (remembered after the first check)."""
    unknown = [i for i in ids if i not in GOOD_EMOJI_IDS and i not in BAD_EMOJI_IDS]
    new_bad = []
    for k in range(0, len(unknown), 200):
        part = unknown[k:k + 200]
        res = api_call("getCustomEmojiStickers", {"custom_emoji_ids": part})
        if not res.get("ok"):
            continue
        found = {str(st.get("custom_emoji_id")) for st in (res.get("result") or [])}
        for i in part:
            if i in found: GOOD_EMOJI_IDS.add(i)
            else:
                BAD_EMOJI_IDS.add(i)
                new_bad.append(i)
    return new_bad


def _report_tg_error(method, desc, extra=""):
    """Tell the owner once about each new kind of Telegram error."""
    key = f"{method}:{desc}"
    if key in TG_ERR_SEEN: return
    TG_ERR_SEEN.add(key)
    logger.error('Telegram %s rejected a message | %s', method, desc)
    try:
        tg_session.post(f"{BASE_URL}/sendMessage", json={"chat_id": OWNER_ID, "text": f"⚠️ Bot Error ({method}):\n{desc}{extra}\n\n(The bot retried automatically.)"}, timeout=10)
    except Exception:
        pass


def safe_api_call(method, payload):
    """sendMessage / editMessageText / sendPhoto with automatic fixes when Telegram says 400 Bad Request."""
    text_key = "caption" if method == "sendPhoto" else "text"
    html_mode = payload.get("parse_mode") == "HTML"
    base_markup = payload.get("reply_markup")
    if isinstance(base_markup, dict):
        base_markup = deepcopy(base_markup)
        payload["reply_markup"] = sanitize_markup(base_markup)
    if html_mode and str(payload.get(text_key, "")).count("<tg-emoji") > 100:
        payload[text_key] = limit_custom_emojis(payload[text_key], 100)
    res = api_call(method, payload)
    if not res or res.get("ok") or res.get("error_code") != 400:
        return res
    desc = str(res.get("description", ""))
    if any(s in desc for s in TG_NO_RETRY):
        return res
    orig_text = str(payload.get(text_key, ""))
    new_bad = []
    try:
        new_bad = _find_bad_emoji_ids(_emoji_ids_in(orig_text, base_markup))
    except Exception:
        pass
    _report_tg_error(method, desc, f"\nInvalid emoji ids: {', '.join(new_bad)}" if new_bad else "")
    def attempt(text, markup, parse=True):
        p = dict(payload)
        p[text_key] = text
        if markup is None: p.pop("reply_markup", None)
        else: p["reply_markup"] = markup
        if not parse: p.pop("parse_mode", None)
        return api_call(method, p)
    def drop_ids(text, ids):
        return TG_EMOJI_RE.sub(lambda m: m.group(2) if m.group(1) in ids else m.group(0), text)
    mk = lambda **kw: sanitize_markup(base_markup, **kw) if isinstance(base_markup, dict) else None
    tries = []
    if new_bad:
        tries.append(lambda: attempt(drop_ids(orig_text, set(new_bad) | BAD_EMOJI_IDS), mk(bad_ids=BAD_EMOJI_IDS)))
    tries.append(lambda: attempt(TG_EMOJI_RE.sub(lambda m: m.group(2), orig_text), mk(strip_icons=True)))
    tries.append(lambda: attempt(html.unescape(re.sub(r'<[^>]+>', '', orig_text)) or ".", mk(strip_icons=True), parse=False))
    for go in tries:
        out = go()
        if out.get("ok"):
            return out
    return res


def send_message(chat_id, text, reply_markup=None, parse_mode="HTML"):
    if parse_mode == "HTML": text = render_body_text(text)
    payload = {"chat_id": chat_id, "text": text, "parse_mode": parse_mode, "disable_web_page_preview": True}
    if reply_markup: payload["reply_markup"] = premium_keyboard(reply_markup)
    return safe_api_call("sendMessage", payload)

def send_photo(chat_id, photo_url_or_file_id, caption="", reply_markup=None, parse_mode="HTML"):
    if parse_mode == "HTML": caption = render_body_text(caption)
    payload = {"chat_id": chat_id, "photo": photo_url_or_file_id, "caption": caption, "parse_mode": parse_mode}
    if reply_markup: payload["reply_markup"] = premium_keyboard(reply_markup)
    return safe_api_call("sendPhoto", payload)

def edit_message(chat_id, message_id, text, reply_markup=None, parse_mode="HTML"):
    if parse_mode == "HTML": text = render_body_text(text)
    payload = {"chat_id": chat_id, "message_id": message_id, "text": text, "parse_mode": parse_mode, "disable_web_page_preview": True}
    if reply_markup: payload["reply_markup"] = premium_keyboard(reply_markup)
    return safe_api_call("editMessageText", payload)

def delete_message(chat_id, message_id):
    return api_call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})

def answer_callback(callback_id, text="", show_alert=False):
    api_call("answerCallbackQuery", {"callback_query_id": callback_id, "text": plain_ui_text(text), "show_alert": show_alert})

def send_document(chat_id, filename, text_content):
    url = f"{BASE_URL}/sendDocument"
    files = {'document': (filename, text_content)}
    data = {'chat_id': chat_id}
    try: requests.post(url, data=data, files=files, timeout=30)
    except: pass

# 🌟 Local User List to completely remove Firebase Read Costs!
all_known_users = set()

def sync_users_list():
    global all_known_users
    try:
        if os.path.exists("users_list.json"):
            with open("users_list.json", "r") as f:
                all_known_users.update(json.load(f))
        if not all_known_users and db:
            for doc in db.collection('users').select([]).stream():
                all_known_users.add(doc.id)
            with open("users_list.json", "w") as f:
                json.dump(list(all_known_users), f)
    except: pass

threading.Thread(target=sync_users_list, daemon=True).start()

users_file_lock = threading.Lock()

def _save_users_list():
    try:
        with users_file_lock:
            with open("users_list.json.tmp", "w") as f:
                json.dump(list(all_known_users), f)
            os.replace("users_list.json.tmp", "users_list.json")
    except: pass

def register_user_local(uid):
    uid_str = str(uid)
    if uid_str not in all_known_users:
        all_known_users.add(uid_str)
        # 🌟 Non-blocking background save (Prevents lag)
        threading.Thread(target=_save_users_list, daemon=True).start()

def broadcast_copymessage(from_chat_id, msg_id):
    success = 0
    failed = 0
    users = list(all_known_users)
    
    # 🌟 Dedicated Connection Pool for Broadcast (Fixes Port Exhaustion & Network Lag)
    b_session = requests.Session()
    url = f"{BASE_URL}/copyMessage"
    
    for user_id in users:
        payload = {"chat_id": user_id, "from_chat_id": from_chat_id, "message_id": msg_id}
        try:
            res = b_session.post(url, json=payload, timeout=5).json()
            if res.get("ok"): success += 1
            else: failed += 1
        except:
            failed += 1
        time.sleep(0.035) # Safe speed (28 msgs/sec) to prevent Telegram Ban
        
    send_message(from_chat_id, render_body_text(f"📢 <b>Broadcast Completed!</b>\n✅ Success: {success}\n❌ Failed: {failed}\n👥 Total Sent: {len(users)}"))

def render_body_text(text):
    return premium_text(text, body_emoji_map())

def extract_premium_html(msg):
    text = msg.get("text", msg.get("caption", ""))
    entities = msg.get("entities", msg.get("caption_entities", []))
    if not entities: return text
    try:
        b_text = text.encode('utf-16-le')
        c_entities = [e for e in entities if e.get("type") == "custom_emoji"]
        c_entities.sort(key=lambda x: x["offset"], reverse=True)
        for ent in c_entities:
            offset = ent["offset"] * 2
            length = ent["length"] * 2
            eid = ent["custom_emoji_id"]
            emoji_char = b_text[offset:offset+length].decode('utf-16-le')
            html_tag = f'<tg-emoji emoji-id="{eid}">{emoji_char}</tg-emoji>'
            replacement = html_tag.encode('utf-16-le')
            b_text = b_text[:offset] + replacement + b_text[offset+length:]
        return b_text.decode('utf-16-le')
    except Exception as e:
        return text 

def get_flag_info_from_num(num):
    clean = num.replace("+", "").replace(" ", "")
    sorted_codes = sorted(bot_settings.get("premium_flags", {}).keys(), key=len, reverse=True)
    for code in sorted_codes:
        if clean.startswith(code):
            data = bot_settings["premium_flags"][code]
            if data.get("id"):
                return data["char"], data.get("iso", "XX"), data.get("id")
            break
    country = country_from_number(clean)
    if country:
        note_missing_flag(country)
        char = iso_to_flag(country["iso"])
        return char, country["iso"], flag_id_for_char(char)
    return "🌍", "XX", None

FLAG_PACK = "FlagsByKoylli"
# ISO:dial code:name for each flag in FLAG_PACK. CA and VA are left out because they share +1 (US) and +39 (IT).
FLAG_COUNTRIES = (
    "UA:380:Ukraine;US:1:United States;PL:48:Poland;KZ:77:Kazakhstan;AZ:994:Azerbaijan;"
    "AM:374:Armenia;RU:7:Russia;CN:86:China;UZ:998:Uzbekistan;DE:49:Germany;JP:81:Japan;TR:90:Turkey;"
    "BY:375:Belarus;GB:44:United Kingdom;IN:91:India;BR:55:Brazil;ZM:260:Zambia;YE:967:Yemen;"
    "VI:1340:U.S. Virgin Islands;VN:84:Vietnam;VU:678:Vanuatu;UY:598:Uruguay;"
    "AE:971:United Arab Emirates;UG:256:Uganda;TM:993:Turkmenistan;TN:216:Tunisia;"
    "TT:1868:Trinidad and Tobago;TG:228:Togo;TH:66:Thailand;TZ:255:Tanzania;TJ:992:Tajikistan;"
    "CH:41:Switzerland;SE:46:Sweden;SZ:268:Swaziland;SR:597:Suriname;SD:249:Sudan;ES:34:Spain;"
    "LK:94:Sri Lanka;SS:211:South Sudan;KR:82:South Korea;ZA:27:South Africa;SO:252:Somalia;"
    "SB:677:Solomon Islands;SI:386:Slovenia;SK:421:Slovakia;SG:65:Singapore;SL:232:Sierra Leone;"
    "SC:248:Seychelles;RS:381:Serbia;SN:221:Senegal;SA:966:Saudi Arabia;ST:239:Sao Tome And Principe;"
    "WS:685:Samoa;VC:1784:Saint Vincent And The Grenadines;LC:1758:Saint Lucia;PS:970:Palestine;"
    "RW:250:Rwanda;RO:40:Romania;QA:974:Qatar;PR:1787:Puerto Rico;PT:351:Portugal;PH:63:Philippines;"
    "PE:51:Peru;PY:595:Paraguay;PG:675:Papua New Guinea;PA:507:Panama;PK:92:Pakistan;OM:968:Oman;"
    "NO:47:Norway;NG:234:Nigeria;NE:227:Niger;NZ:64:New Zealand;NL:31:Netherlands;NP:977:Nepal;"
    "NA:264:Namibia;MZ:258:Mozambique;MA:212:Morocco;ME:382:Montenegro;MN:976:Mongolia;MC:377:Monaco;"
    "MD:373:Moldova;FM:691:Micronesia;MX:52:Mexico;MU:230:Mauritius;MH:692:Marshall Islands;"
    "BM:1441:Bermuda;MT:356:Malta;ML:223:Mali;MV:960:Maldives;MY:60:Malaysia;KE:254:Kenya;"
    "MG:261:Madagascar;MK:389:Macedonia;LU:352:Luxembourg;LT:370:Lithuania;LY:218:Libya;"
    "LR:231:Liberia;LS:266:Lesotho;LB:961:Lebanon;LV:371:Latvia;LA:856:Laos;KG:996:Kyrgyzstan;"
    "KW:965:Kuwait;XK:383:Kosovo;KI:686:Kiribati;JO:962:Jordan;JM:1876:Jamaica;IE:353:Ireland;IT:39:Italy;"
    "IL:972:Israel;IQ:964:Iraq;IR:98:Iran;ID:62:Indonesia;IS:354:Iceland;HU:36:Hungary;"
    "HN:504:Honduras;HT:509:Haiti;GY:592:Guyana;GW:245:Guinea-Bissau;GN:224:Guinea;GT:502:Guatemala;"
    "GD:1473:Grenada;GR:30:Greece;GH:233:Ghana;GE:995:Georgia;GM:220:Gambia;GA:241:Gabon;"
    "FR:33:France;FI:358:Finland;FJ:679:Fiji;ET:251:Ethiopia;EE:372:Estonia;GQ:240:Equatorial Guinea;"
    "SV:503:El Salvador;EG:20:Egypt;EC:593:Ecuador;TL:670:Timor-Leste;DO:1809:Dominican Republic;"
    "DM:1767:Dominica;DJ:253:Djibouti;DK:45:Denmark;CY:357:Cyprus;HR:385:Croatia;CR:506:Costa Rica;"
    "CG:242:Congo;CD:243:The Democratic Republic Of Congo;KM:269:Comoros;CO:57:Colombia;CL:56:Chile;"
    "CZ:420:Czech Republic;TD:235:Chad;CF:236:Central African Republic;CV:238:Cape Verde;"
    "CM:237:Cameroon;KH:855:Cambodia;BI:257:Burundi;BF:226:Burkina Faso;BG:359:Bulgaria;"
    "BN:673:Brunei;BW:267:Botswana;BA:387:Bosnia and Herzegovina;BO:591:Bolivia;BT:975:Bhutan;"
    "BJ:229:Benin;BZ:501:Belize;BE:32:Belgium;BB:1246:Barbados;BD:880:Bangladesh;BH:973:Bahrain;"
    "BS:1242:Bahamas;AT:43:Austria;AU:61:Australia;AR:54:Argentina;AG:1268:Antigua and Barbuda;"
    "AO:244:Angola;AD:376:Andorra;DZ:213:Algeria;AL:355:Albania;AF:93:Afghanistan;ZW:263:Zimbabwe;"
    "FO:298:Faroe Islands;MQ:596:Martinique;MW:265:Malawi;CI:225:Ivory Coast;NI:505:Nicaragua"
)

def fetch_flag_stickers_via_session():
    """Fallback for getStickerSet: read FLAG_PACK with the user account in number_bot_user.session."""
    import asyncio
    from telethon import TelegramClient, functions, types

    base = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(base, 'telegram_user.json'), encoding='utf-8') as config_file:
        config = json.load(config_file)

    async def fetch():
        client = TelegramClient(os.path.join(base, 'number_bot_user'), int(config['api_id']), config['api_hash'],
                                receive_updates=False, connection_retries=1, request_retries=1, timeout=10)
        client.session.save_entities = False
        try:
            await asyncio.wait_for(client.connect(), timeout=30)
            if not await client.is_user_authorized():
                raise RuntimeError('session needs login: python main.py --account-login')
            pack = await client(functions.messages.GetStickerSetRequest(
                stickerset=types.InputStickerSetShortName(short_name=FLAG_PACK), hash=0))
        finally:
            await client.disconnect()
        # Same shape as Bot API stickers, in pack order (sync_flag_pack relies on the index).
        return [{"emoji": next((a.alt for a in doc.attributes if isinstance(a, types.DocumentAttributeCustomEmoji)), ""),
                 "custom_emoji_id": str(doc.id)} for doc in pack.documents]

    return asyncio.run(fetch())

def sync_flag_pack():
    """Load every country flag from the FLAG_PACK custom emoji set into premium_flags."""
    res = api_call("getStickerSet", {"name": FLAG_PACK}, timeout=30)
    stickers = res["result"]["stickers"] if res.get("ok") else None
    if not stickers:
        try:
            stickers = fetch_flag_stickers_via_session()
            logger.info('Flag pack loaded via account session | Bot API: %s', res.get("description", "no response"))
        except Exception as exc:
            logger.error('Flag pack sync failed | Bot API: %s | Session: %s', res.get("description", "no response"), exc)
            return
    countries = {iso: (code, name) for iso, code, name in (e.split(":") for e in FLAG_COUNTRIES.split(";"))}
    flags = bot_settings.setdefault("premium_flags", {})
    added = 0
    # Checked by eye against the pack: a few stickers carry another country's emoji, or show a non-official flag.
    wrong_iso = {101: "MW", 119: "CI", 147: "NI"}  # tagged KE / IE / HN
    skip = {16, 64}  # old Belarus flag, Western Sahara (tagged PS)
    for index, st in enumerate(stickers):
        if index in skip: continue
        char = st.get("emoji", "")
        iso = wrong_iso.get(index) or "".join(chr(ord(c) - 0x1F1E6 + 65) for c in char if 0x1F1E6 <= ord(c) <= 0x1F1FF)
        if iso in countries and st.get("custom_emoji_id"):
            code, name = countries.pop(iso)  # pop: the first sticker wins when the pack repeats a flag
            if (flags.get(code) or {}).get("manual"):
                continue  # admin fixed this flag in the Emoji Manager
            flags[code] = {"char": char, "iso": iso, "name": name, "id": st["custom_emoji_id"]}
            added += 1
    _DIAL_CACHE["src"] = None
    save_db()
    logger.info('Flag pack synced | %s | %d countries', FLAG_PACK, added)

# Service icons from the t.me/addemoji/ApplicationEmoji pack. Every icon there is tagged 📱, so IDs are mapped by hand.
APP_EMOJIS = {
    "BKASH": ("bKash", "6235768476242291272"),  # t.me/addemoji/wallet_icons_niloy
    "NAGAD": ("Nagad", "6235754332914984226"),  # t.me/addemoji/wallet_icons_niloy
    "WHATSAPP": ("WhatsApp", "5334998226636390258"),
    "FACEBOOK": ("Facebook", "5323261730283863478"),
    "INSTAGRAM": ("Instagram", "5319160079465857105"),
    "TELEGRAM": ("Telegram", "5330237710655306682"),
    "TIKTOK": ("TikTok", "5327982530702359565"),
    "SNAPCHAT": ("Snapchat", "5330248916224983855"),
    "TWITTER": ("Twitter", "5330337435500951363"),
    "DISCORD": ("Discord", "5325612636467903082"),
    "VIBER": ("Viber", "5332449498553663205"),
    "LINE": ("LINE", "5323608076446613036"),
    "WECHAT": ("WeChat", "5332524123610430820"),
    "SIGNAL": ("Signal", "5328050550099427291"),
    "LINKEDIN": ("LinkedIn", "5346024520081751155"),
    "KAKAOTALK": ("KakaoTalk", "5334933574493683027"),
    "QQ": ("QQ", "5328064671951896068"),
    "VK": ("VK", "5334853932915114338"),
    "MICROSOFT": ("Microsoft", "5370857634440170316"),
    "APPLE": ("Apple", "5334955749409834455"),
    "PAYPAL": ("PayPal", "5364111181415996352"),
    "AMAZON": ("Amazon", "5346056560537779652"),
    "ALIEXPRESS": ("AliExpress", "5373265917092316632"),
    "NETFLIX": ("Netflix", "5318911503938634641"),
    "SPOTIFY": ("Spotify", "5346074681004801565"),
    "STEAM": ("Steam", "5373144051690258848"),
    "PLAYSTATION": ("PlayStation", "5373306783706137993"),
    "TINDER": ("Tinder", "5328029650788563621"),
    "BUMBLE": ("Bumble", "5323764984486837459"),
    "MESSENGER": ("Messenger", "5323687726615119535"),
    "THREADS": ("Threads", "5334592721594105691"),
    "REDDIT": ("Reddit", "5330321861949539755"),
    "SKYPE": ("Skype", "5328175271654736902"),
    "TWITCH": ("Twitch", "5334678011054669335"),
    "YOUTUBE": ("YouTube", "5334681713316479679"),
    "ZOOM": ("Zoom", "5334932883003949665"),
    "OPENAI": ("OpenAI", "5359726582447487916"),
    "WEIBO": ("Weibo", "5332823323917173335"),
    "XIAOHONGSHU": ("Xiaohongshu", "5334707727933390944"),
    "BILIBILI": ("Bilibili", "5335012820935261564"),
    "KUAISHOU": ("Kuaishou", "5325726234057915652"),
    "PINTEREST": ("Pinterest", "5346103513120258857"),
    "AIRBNB": ("Airbnb", "5366068097365066701"),
    "XBOX": ("Xbox", "5373019729566908647"),
    "SLACK": ("Slack", "5363899233369868662"),
    "TUMBLR": ("Tumblr", "5328242556612395440"),
}

def sync_app_emojis():
    """Point every known service at its ApplicationEmoji icon."""
    apps = bot_settings.setdefault("premium_apps", {})
    for key, (name, eid) in APP_EMOJIS.items():
        if (apps.get(key) or {}).get("manual"):
            continue  # admin changed this icon in the Emoji Manager
        apps[key] = {"char": "📱", "id": eid, "name": name}
    save_db()
    logger.info('App emojis synced | ApplicationEmoji | %d services', len(APP_EMOJIS))

# ==========================================
# Emoji Manager: admin fixes any flag / service icon / emoji from the bot (Admin > System > Premium Emoji)
# ==========================================
_DIAL_CACHE = {"src": None, "by_code": {}, "by_iso": {}}
MISSING_FLAGS = {}   # dial code -> {"iso", "name", "count", "last"}  (numbers seen without a premium flag)
EM_PAGE = 10


def _country_tables():
    """Dial code -> (iso, name) and iso -> (code, name), from FLAG_COUNTRIES plus every saved flag."""
    flags = bot_settings.get("premium_flags", {}) or {}
    sig = (len(flags), id(flags))
    if _DIAL_CACHE["src"] == sig and _DIAL_CACHE["by_code"]:
        return _DIAL_CACHE["by_code"], _DIAL_CACHE["by_iso"]
    by_code, by_iso = {}, {}
    for entry in FLAG_COUNTRIES.split(";"):
        try:
            iso, code, name = entry.split(":")
        except ValueError:
            continue
        by_code.setdefault(code, (iso, name))
        by_iso.setdefault(iso, (code, name))
    by_code.setdefault("1", ("US", "United States"))
    for code, d in flags.items():
        iso = str(d.get("iso", "")).upper()
        if code.isdigit() and len(iso) == 2:
            by_code[code] = (iso, d.get("name") or by_code.get(code, (iso, iso))[1])
            by_iso.setdefault(iso, (code, by_code[code][1]))
    _DIAL_CACHE.update(src=sig, by_code=by_code, by_iso=by_iso)
    return by_code, by_iso


def iso_to_flag(iso):
    iso = str(iso or "").upper()
    if len(iso) != 2 or not iso.isalpha():
        return "🌍"
    return "".join(chr(0x1F1E6 + ord(c) - 65) for c in iso)


def is_flag_char(ch):
    ch = str(ch or "")
    return len(ch) == 2 and all(0x1F1E6 <= ord(c) <= 0x1F1FF for c in ch)


def flag_char_to_iso(ch):
    return "".join(chr(ord(c) - 0x1F1E6 + 65) for c in ch) if is_flag_char(ch) else ""


def country_from_number(num):
    """Longest dial-code match for a phone number -> {code, iso, name} or None."""
    clean = re.sub(r"\D", "", str(num or ""))
    if not clean:
        return None
    by_code, _ = _country_tables()
    for size in (4, 3, 2, 1):
        code = clean[:size]
        if len(clean) >= size and code in by_code:
            iso, name = by_code[code]
            return {"code": code, "iso": iso, "name": name}
    return None


def lookup_country(text):
    """Admin input -> country. Accepts a phone number, dial code, ISO (BD), a name, a flag, or '880 | BD | Bangladesh'."""
    raw = str(text or "").strip()
    if not raw:
        return None
    by_code, by_iso = _country_tables()
    if "|" in raw:
        parts = [p.strip() for p in raw.split("|")]
        if len(parts) >= 3 and re.sub(r"\D", "", parts[0]) and len(parts[1]) == 2 and parts[1].isalpha():
            return {"code": re.sub(r"\D", "", parts[0]), "iso": parts[1].upper(), "name": parts[2] or parts[1].upper()}
        return None
    first = EMOJI_PATTERN.match(raw)
    if first and is_flag_char(first.group(0)[:2]):
        iso = flag_char_to_iso(first.group(0)[:2])
        if iso in by_iso:
            return {"code": by_iso[iso][0], "iso": iso, "name": by_iso[iso][1]}
        return None
    digits = re.sub(r"[\s+()\-]", "", raw)
    if digits.isdigit():
        if digits in by_code and len(digits) <= 4:
            iso, name = by_code[digits]
            return {"code": digits, "iso": iso, "name": name}
        return country_from_number(digits) if len(digits) > 4 else None
    if len(raw) == 2 and raw.isalpha() and raw.upper() in by_iso:
        code, name = by_iso[raw.upper()]
        return {"code": code, "iso": raw.upper(), "name": name}
    low = raw.lower()
    for iso, (code, name) in by_iso.items():
        if name.lower() == low:
            return {"code": code, "iso": iso, "name": name}
    for iso, (code, name) in by_iso.items():
        if low in name.lower():
            return {"code": code, "iso": iso, "name": name}
    return None


def flag_id_for_char(ch):
    """Premium id for a flag character: admin's own emoji first, then the saved country flags."""
    custom = bot_settings.get("custom_emojis") or {}
    if custom.get(ch):
        return custom[ch]
    iso = flag_char_to_iso(ch)
    for d in (bot_settings.get("premium_flags") or {}).values():
        if d.get("id") and (d.get("char") == ch or (iso and str(d.get("iso", "")).upper() == iso)):
            return d["id"]
    return None


def note_missing_flag(country):
    if not country:
        return
    item = MISSING_FLAGS.setdefault(country["code"], {"iso": country["iso"], "name": country["name"], "count": 0, "last": 0})
    item["count"] += 1
    item["last"] = time.time()


def body_emoji_map():
    """Built-in emoji map plus everything the admin added in the Emoji Manager."""
    custom = bot_settings.get("custom_emojis") or {}
    return {**GLOBAL_BODY_EMOJIS, **custom} if custom else GLOBAL_BODY_EMOJIS


def generate_emoji_txt(kind):
    """TXT backup in the same format the 'Upload ... (TXT)' buttons read back."""
    lines = []
    if kind == "flags":
        for code, d in sorted((bot_settings.get("premium_flags") or {}).items(), key=lambda kv: str(kv[1].get("name", ""))):
            if not d.get("id"):
                continue
            char = d.get("char") or iso_to_flag(d.get("iso"))
            lines.append(f'{char} {d.get("name", code)} ({code}) ({d.get("iso", "XX")}) ' + json.dumps({"emoji": char, "id": d["id"]}, ensure_ascii=False))
    else:
        for key, d in sorted((bot_settings.get("premium_apps") or {}).items()):
            if not d.get("id"):
                continue
            char = d.get("char") or "📱"
            lines.append(f'{char} {d.get("name", key.title())} ' + json.dumps({"emoji": char, "id": d["id"]}, ensure_ascii=False))
    return "\n".join(lines)


def custom_emojis_in(msg):
    """[(character, custom_emoji_id), ...] of every premium emoji in an admin message, in order."""
    text = msg.get("text") or msg.get("caption") or ""
    ents = msg.get("entities") or msg.get("caption_entities") or []
    raw = text.encode("utf-16-le")
    out = []
    for ent in ents:
        if ent.get("type") != "custom_emoji" or not ent.get("custom_emoji_id"):
            continue
        off, ln = ent.get("offset", 0) * 2, ent.get("length", 0) * 2
        try:
            ch = raw[off:off + ln].decode("utf-16-le")
        except Exception:
            ch = ""
        out.append((ch, str(ent["custom_emoji_id"])))
    if not out and msg.get("sticker", {}).get("custom_emoji_id"):
        st = msg["sticker"]
        out.append((st.get("emoji", ""), str(st["custom_emoji_id"])))
    return out


def em_tg(eid, ch):
    ch = html.escape(ch or "✨", quote=False)
    return f'<tg-emoji emoji-id="{eid}">{ch}</tg-emoji>' if eid else ch


def em_flag_preview(code):
    d = (bot_settings.get("premium_flags") or {}).get(code)
    if d and d.get("id"):
        return em_tg(d["id"], d.get("char") or iso_to_flag(d.get("iso"))), True
    by_code, _ = _country_tables()
    iso = (d or {}).get("iso") or by_code.get(code, ("", ""))[0]
    ch = (d or {}).get("char") or iso_to_flag(iso)
    fid = flag_id_for_char(ch) if is_flag_char(ch) else None
    return (em_tg(fid, ch), True) if fid else (html.escape(ch), False)


def em_save_flag(country, ch, eid):
    code, iso = country["code"], country["iso"].upper()
    if not is_flag_char(ch):
        ch = iso_to_flag(iso)
    bot_settings.setdefault("premium_flags", {})[code] = {"char": ch, "iso": iso, "name": country["name"], "id": eid, "manual": True}
    if eid and is_flag_char(ch):
        bot_settings.setdefault("custom_emojis", {})[ch] = eid
    MISSING_FLAGS.pop(code, None)
    _DIAL_CACHE["src"] = None
    save_db()


def em_app_key(name):
    key = re.sub(r"[^\w ]", "", str(name or "")).strip().upper()
    for existing in (bot_settings.get("premium_apps") or {}):
        if existing.replace(" ", "") == key.replace(" ", ""):
            return existing
    return key


def em_counts():
    flags = bot_settings.get("premium_flags") or {}
    by_code, _ = _country_tables()
    no_flag = sum(1 for c in by_code if not (flags.get(c) or {}).get("id"))
    return {"flags": sum(1 for d in flags.values() if d.get("id")),
            "apps": sum(1 for d in (bot_settings.get("premium_apps") or {}).values() if d.get("id")),
            "custom": len(bot_settings.get("custom_emojis") or {}),
            "manual": sum(1 for d in flags.values() if d.get("manual")) + sum(1 for d in (bot_settings.get("premium_apps") or {}).values() if d.get("manual")),
            "missing_seen": len(MISSING_FLAGS), "no_flag": no_flag}


def em_btn(text, cb, icon="5325547803936572038", style="primary"):
    return {"text": text, "icon_custom_emoji_id": icon, "callback_data": cb, "style": style}


def em_back_row(cb="em_home", text="Back"):
    return [em_btn(text, cb, "5267490665117275176", "danger")]


def em_home_view():
    c = em_counts()
    txt = (
        "✨ <b>EMOJI MANAGER</b>\n\n"
        "<blockquote>📌 <b>কীভাবে ব্যবহার করবেন</b>\n"
        "🔹 <b>Fix Country Flag</b> — কোনো দেশের ফ্ল্যাগ না দেখালে বা ভুল/সাধারণ ইমোজি দেখালে এটা চাপুন। আগে দেশটা দেখিয়ে দিবেন (নাম্বার/কোড/নাম), তারপর ওই দেশের প্রিমিয়াম ফ্ল্যাগ পাঠাবেন। ব্যস!\n"
        "🔹 <b>Missing Flags</b> — যেসব দেশের নাম্বারে এখনো প্রিমিয়াম ফ্ল্যাগ নেই তাদের লিস্ট। দেশের নামে চাপ দিলেই সরাসরি ফিক্স করতে পারবেন।\n"
        "🔹 <b>Fix Service Icon</b> — WhatsApp, Facebook, Telegram ইত্যাদি সার্ভিসের আইকন বদলান বা নতুন সার্ভিস যোগ করুন।\n"
        "🔹 <b>Bulk Add Emoji</b> — একটা মেসেজে যত খুশি প্রিমিয়াম ইমোজি পাঠান। বট সবগুলো একসাথে সেভ করবে, আর ফ্ল্যাগ হলে নিজে নিজেই দেশের সাথে বসিয়ে দেবে।\n"
        "🔹 <b>Check Emoji</b> — একটা নাম্বার বা লেখা পাঠিয়ে দেখুন বটে কেমন দেখাবে, কোনটা ঠিক আছে আর কোনটা নেই।\n"
        "🔹 <b>Saved List</b> — আপনি নিজে যা যোগ করেছেন সব দেখুন, দরকার হলে মুছে ফেলুন।</blockquote>\n\n"
        "⚠️ প্রিমিয়াম ইমোজি পাঠাতে আপনার অ্যাকাউন্টে Telegram Premium থাকতে হবে।\n\n"
        f"📊 Flags: <b>{c['flags']}</b> | Services: <b>{c['apps']}</b> | Custom: <b>{c['custom']}</b>\n"
        f"⚠️ ফ্ল্যাগ নেই: <b>{c['no_flag']}</b> দেশ (ট্রাফিকে দেখা গেছে: <b>{c['missing_seen']}</b>)"
    )
    kb = [
        [em_btn("Fix Country Flag", "em_flag", "5780471598922337683", "success"), em_btn("Missing Flags", "em_miss_0", "6222095018358740369", "danger")],
        [em_btn("Fix Service Icon", "em_app", "6026114299137626957", "primary"), em_btn("Bulk Add Emoji", "em_bulk", "5397916757333654639", "success")],
        [em_btn("Check Emoji", "em_check", "5231012545799666522", "primary"), em_btn("Saved List", "em_list_0", "5257969839313526622", "primary")],
        [em_btn("Upload Flags (TXT)", "up_flags_txt", "5445355530111437729"), em_btn("Download Flags", "dl_flags_txt", "5257969839313526622", "success")],
        [em_btn("Upload Services (TXT)", "up_apps_txt", "5445355530111437729"), em_btn("Download Services", "dl_apps_txt", "5257969839313526622", "success")],
        [em_btn("Delete All Flags", "em_delall_ask", "5445267414562389170", "danger")],
        em_back_row("system_settings"),
    ]
    return txt, {"_keep_style": True, "inline_keyboard": kb}


EM_FLAG_STEP1 = (
    "🌍 <b>FIX COUNTRY FLAG — ধাপ ১/২</b>\n\n"
    "<blockquote>📌 <b>যে দেশের ফ্ল্যাগ ঠিক করবেন, সেই দেশটা বটকে চিনিয়ে দিন।</b>\n"
    "নিচের যেকোনো <b>একটা</b> পাঠালেই হবে:\n"
    "🔹 ওই দেশের যেকোনো নাম্বার: <code>+8801712345678</code>\n"
    "🔹 দেশের কোড: <code>880</code>\n"
    "🔹 ISO কোড: <code>BD</code>\n"
    "🔹 দেশের নাম (ইংরেজিতে): <code>Bangladesh</code>\n\n"
    "🆔 বটে একদম নেই এমন নতুন দেশ হলে এভাবে লিখুন:\n<code>880 | BD | Bangladesh</code>\n(কোড | ISO | নাম)</blockquote>"
)


def em_flag_step2_text(country, note=""):
    preview, ok = em_flag_preview(country["code"])
    state_txt = "✅ প্রিমিয়াম ফ্ল্যাগ আছে (নতুনটা পাঠালে বদলে যাবে)" if ok else "❌ এখনো প্রিমিয়াম ফ্ল্যাগ নেই"
    return (
        f"🌍 <b>FIX COUNTRY FLAG — ধাপ ২/২</b>\n\n"
        f"📍 দেশ: <b>{html.escape(country['name'])}</b>  (+{country['code']}, {country['iso']})\n"
        f"🔍 এখন যেমন দেখায়: {preview}\n{state_txt}\n\n"
        "<blockquote>📌 <b>এখন এই দেশের প্রিমিয়াম ফ্ল্যাগ ইমোজিটা পাঠান।</b>\n"
        "🔹 ইমোজি কিবোর্ড থেকে প্রিমিয়াম ফ্ল্যাগে চাপ দিয়ে সরাসরি সেন্ড করুন (শুধু ১টা)।\n"
        "🔹 প্রিমিয়াম না পাঠিয়ে সাধারণ ফ্ল্যাগ পাঠালে সাধারণটাই দেখাবে।\n"
        "🔹 সেভ হলেই সাথে সাথে OTP গ্রুপ, নাম্বার লিস্ট—সব জায়গায় নতুন ফ্ল্যাগ দেখাবে।</blockquote>"
        + (f"\n\n{note}" if note else "")
    )


EM_APP_STEP1 = (
    "📱 <b>FIX SERVICE ICON — ধাপ ১/২</b>\n\n"
    "<blockquote>📌 <b>সার্ভিসের নাম পাঠান</b> (যেমন: <code>WhatsApp</code>, <code>Facebook</code>, <code>Telegram</code>)।\n"
    "🔹 সার্ভিসটা বটে আগে থেকে থাকলে তার আইকন বদলে যাবে।\n"
    "🔹 না থাকলে নতুন সার্ভিস হিসেবে যোগ হবে।\n"
    "🔹 নামটা ইংরেজিতে, SMS-এ যেভাবে আসে সেভাবে লিখুন।</blockquote>"
)


def em_app_step2_text(name):
    key = em_app_key(name)
    d = (bot_settings.get("premium_apps") or {}).get(key)
    now = em_tg(d.get("id"), d.get("char") or "📱") if d else "📱 (নতুন সার্ভিস)"
    return (
        f"📱 <b>FIX SERVICE ICON — ধাপ ২/২</b>\n\n"
        f"🔹 সার্ভিস: <b>{html.escape((d or {}).get('name') or name)}</b>\n"
        f"🔍 এখন যেমন দেখায়: {now}\n\n"
        "<blockquote>📌 <b>এখন এই সার্ভিসের জন্য একটা প্রিমিয়াম ইমোজি পাঠান</b> (শুধু ১টা)।\n"
        "সেভ হলেই OTP মেসেজ, সার্ভিস লিস্ট—সব জায়গায় নতুন আইকন দেখাবে।</blockquote>"
    )


EM_BULK_TEXT = (
    "➕ <b>BULK ADD EMOJI</b>\n\n"
    "<blockquote>📌 <b>একটা মেসেজে যত খুশি প্রিমিয়াম ইমোজি পাঠান</b> (পাশাপাশি লিখে)।\n"
    "🔹 প্রতিটা প্রিমিয়াম ইমোজির পেছনে একটা সাধারণ ইমোজি থাকে (যেমন 🌍 বা ✅)। বট সব মেসেজে ওই সাধারণ ইমোজির জায়গায় আপনার প্রিমিয়াম ইমোজি দেখাবে।\n"
    "🔹 ফ্ল্যাগ ইমোজি হলে বট নিজেই দেশ চিনে নিয়ে ওই দেশের ফ্ল্যাগ হিসেবে সেভ করবে।\n"
    "🔹 একাধিক মেসেজ পাঠাতে পারবেন। কাজ শেষ হলে <b>Done</b> চাপুন।\n"
    "⚠️ যে ফ্ল্যাগের পেছনের সাধারণ ইমোজি ভুল দেশের, সেটা <b>Fix Country Flag</b> দিয়ে নিজে দেশ বেছে সেভ করুন।</blockquote>"
)

EM_CHECK_TEXT = (
    "🔍 <b>CHECK EMOJI</b>\n\n"
    "<blockquote>📌 <b>যা চেক করতে চান পাঠান:</b>\n"
    "🔹 একটা নাম্বার (যেমন <code>+9779812345678</code>) → দেশ আর ফ্ল্যাগ ঠিক আছে কিনা দেখাবে।\n"
    "🔹 সার্ভিসের নাম (যেমন <code>WhatsApp</code>) → আইকন দেখাবে।\n"
    "🔹 যেকোনো লেখা/ইমোজি → কোন ইমোজি প্রিমিয়াম হবে আর কোনটা হবে না।\n"
    "যতবার খুশি পাঠাতে পারবেন। শেষ হলে <b>Back</b> চাপুন।</blockquote>"
)


def em_missing_rows():
    """Countries without a premium flag: the ones seen in traffic first (most seen on top), then the rest A-Z."""
    flags = bot_settings.get("premium_flags") or {}
    by_code, _ = _country_tables()
    rows, seen = [], set()
    for code, m in sorted(MISSING_FLAGS.items(), key=lambda kv: (-kv[1]["count"], kv[1]["name"])):
        if (flags.get(code) or {}).get("id"):
            continue
        rows.append((code, m["iso"], m["name"], m["count"]))
        seen.add(code)
    rest = [(code, iso, name, 0) for code, (iso, name) in by_code.items() if code not in seen and not (flags.get(code) or {}).get("id")]
    return rows + sorted(rest, key=lambda r: r[2])


def em_missing_view(page):
    rows = em_missing_rows()
    pages = max(1, (len(rows) + EM_PAGE - 1) // EM_PAGE)
    page = max(0, min(page, pages - 1))
    chunk = rows[page * EM_PAGE:(page + 1) * EM_PAGE]
    txt = (
        "⚠️ <b>MISSING FLAGS</b>\n\n"
        "<blockquote>📌 এই দেশগুলোর এখনো প্রিমিয়াম ফ্ল্যাগ নেই, তাই বটে সাধারণ ফ্ল্যাগ দেখায়।\n"
        "🔹 উপরের দিকে আছে যেসব দেশের নাম্বার আপনার বটে আসছে (পাশে কতবার এসেছে)।\n"
        "🔹 যেকোনো দেশের নামে চাপ দিন, তারপর শুধু প্রিমিয়াম ফ্ল্যাগটা পাঠান।</blockquote>\n\n"
        f"📊 মোট: <b>{len(rows)}</b> দেশ | পেজ {page + 1}/{pages}"
    )
    if not rows:
        txt = "✅ <b>MISSING FLAGS</b>\n\nসব দেশের প্রিমিয়াম ফ্ল্যাগ আছে!"
    kb = []
    for code, iso, name, count in chunk:
        label = f"{name} +{code}" + (f" ({count})" if count else "")
        kb.append([em_btn(label[:60], f"em_fixc_{code}", "6222095018358740369" if count else "5780471598922337683", "danger" if count else "primary")])
    nav = []
    if page > 0:
        nav.append(em_btn("Prev", f"em_miss_{page - 1}", "5267490665117275176"))
    if page < pages - 1:
        nav.append(em_btn("Next", f"em_miss_{page + 1}", "5420618897898381296"))
    if nav:
        kb.append(nav)
    kb.append(em_back_row())
    return txt, {"_keep_style": True, "inline_keyboard": kb}


def em_saved_entries():
    out = []
    for code, d in sorted((bot_settings.get("premium_flags") or {}).items(), key=lambda kv: str(kv[1].get("name", ""))):
        if d.get("manual"):
            out.append(("f", code, f"Flag: {d.get('name', code)} +{code}", d.get("id")))
    for key, d in sorted((bot_settings.get("premium_apps") or {}).items()):
        if d.get("manual"):
            out.append(("a", key, f"Service: {d.get('name', key)}", d.get("id")))
    for ch, eid in (bot_settings.get("custom_emojis") or {}).items():
        out.append(("c", ch, f"Emoji: {('Flag ' + flag_char_to_iso(ch)) if is_flag_char(ch) else ch}", eid))
    return out


def em_list_view(page):
    items = em_saved_entries()
    pages = max(1, (len(items) + EM_PAGE - 1) // EM_PAGE)
    page = max(0, min(page, pages - 1))
    chunk = items[page * EM_PAGE:(page + 1) * EM_PAGE]
    lines = []
    for kind, key, label, eid in chunk:
        if kind == "f":
            prev, _ = em_flag_preview(key)
        elif kind == "a":
            d = bot_settings["premium_apps"][key]
            prev = em_tg(eid, d.get("char") or "📱")
        else:
            prev = em_tg(eid, key)
        lines.append(f"{prev} {html.escape(label)}")
    txt = (
        "📂 <b>SAVED LIST</b>\n\n"
        "<blockquote>📌 আপনি নিজে যা যোগ করেছেন সেগুলো এখানে।\n"
        "🔹 কোনোটা মুছতে নিচে তার নামের বাটনে চাপ দিন।\n"
        "🔹 মুছলে আগের/ডিফল্ট ইমোজি আবার দেখাবে।</blockquote>\n\n"
        + ("\n".join(lines) if lines else "এখনো কিছু যোগ করা হয়নি।")
        + f"\n\n📊 মোট: <b>{len(items)}</b> | পেজ {page + 1}/{pages}"
    )
    kb = []
    for kind, key, label, eid in chunk:
        kb.append([em_btn(f"Delete {label}"[:60], f"em_del_{kind}_{key}", eid or "5445267414562389170", "danger")])
    nav = []
    if page > 0:
        nav.append(em_btn("Prev", f"em_list_{page - 1}", "5267490665117275176"))
    if page < pages - 1:
        nav.append(em_btn("Next", f"em_list_{page + 1}", "5420618897898381296"))
    if nav:
        kb.append(nav)
    kb.append(em_back_row())
    return txt, {"_keep_style": True, "inline_keyboard": kb}


def em_check_report(msg, text):
    lines = ["🔍 <b>CHECK RESULT</b>", ""]
    raw = (text or "").strip()
    digits = re.sub(r"[\s+()\-]", "", raw)
    if digits.isdigit() and len(digits) >= 5:
        c = country_from_number(digits)
        if not c:
            lines.append("❌ এই নাম্বারের দেশ চেনা যায়নি। <b>Fix Country Flag</b> এ গিয়ে <code>কোড | ISO | নাম</code> দিয়ে দেশটা যোগ করুন।")
            return "\n".join(lines), None
        prev, ok = em_flag_preview(c["code"])
        lines += [f"📍 দেশ: <b>{html.escape(c['name'])}</b> (+{c['code']}, {c['iso']})",
                  f"🔍 বটে দেখাবে: {prev}",
                  "✅ প্রিমিয়াম ফ্ল্যাগ ঠিক আছে।" if ok else "❌ প্রিমিয়াম ফ্ল্যাগ নেই — নিচের বাটনে চাপ দিয়ে এখনই ঠিক করুন।"]
        return "\n".join(lines), (None if ok else c)
    found = custom_emojis_in(msg)
    if found:
        lines.append("✨ আপনার পাঠানো প্রিমিয়াম ইমোজি:")
        for ch, eid in found[:20]:
            lines.append(f"{em_tg(eid, ch)} → <code>{eid}</code>")
        lines.append("")
    plain = [m.group(0) for m in EMOJI_PATTERN.finditer(re.sub(r"\s", "", raw))]
    if plain and not found:
        emap = body_emoji_map()
        lines.append("🔹 প্রতিটা ইমোজি বটে যেমন দেখাবে:")
        for ch in list(dict.fromkeys(plain))[:25]:
            eid = emap.get(ch) or emap.get(ch.rstrip("️"))
            if not eid and is_flag_char(ch):
                eid = flag_id_for_char(ch)
            mark = f"{em_tg(eid, ch)} ✅ প্রিমিয়াম আছে" if eid else (
                f"{html.escape(ch)} ⚠️ সাধারণ ফ্ল্যাগ দেখাবে" if is_flag_char(ch) else f"{html.escape(ch)} ⚠️ প্রিমিয়াম নেই (✨ দেখাবে)")
            lines.append(mark)
        lines.append("")
    word = EMOJI_PATTERN.sub("", raw).strip()
    if word and not digits.isdigit():
        key = em_app_key(word)
        d = (bot_settings.get("premium_apps") or {}).get(key)
        if d:
            lines.append(f"📱 সার্ভিস <b>{html.escape(d.get('name', key))}</b>: {em_tg(d.get('id'), d.get('char') or '📱')}" + ("" if d.get("id") else " ⚠️ প্রিমিয়াম নেই"))
        elif len(word) <= 30:
            name, icon = get_service_info_html(word)
            lines.append(f"📱 সার্ভিস <b>{html.escape(name)}</b>: {icon}" + ("" if "tg-emoji" in icon else " ⚠️ প্রিমিয়াম আইকন নেই — Fix Service Icon দিয়ে যোগ করুন"))
    if len(lines) == 2:
        lines.append("❔ কিছু পাওয়া যায়নি। একটা নাম্বার, সার্ভিসের নাম বা ইমোজি পাঠান।")
    return "\n".join(lines), None


def em_cancel_kb(back="em_home"):
    return {"_keep_style": True, "inline_keyboard": [em_back_row(back, "Cancel")]}


def em_handle_message(chat_id, msg, state, text):
    """Message steps of the Emoji Manager. Returns True when handled."""
    td = temp_data.setdefault(chat_id, {})
    if state == "em_flag_country":
        country = lookup_country(text)
        if not country:
            send_message(chat_id, EM_FLAG_STEP1 + "\n\n❌ দেশ চেনা যায়নি। আবার চেষ্টা করুন, অথবা এভাবে লিখুন: <code>880 | BD | Bangladesh</code>", reply_markup=em_cancel_kb())
            return True
        td["em_country"] = country
        user_states[chat_id] = "em_flag_emoji"
        send_message(chat_id, em_flag_step2_text(country), reply_markup=em_cancel_kb())
        return True
    if state == "em_flag_emoji":
        country = td.get("em_country")
        if not country:
            user_states.pop(chat_id, None)
            txt, kb = em_home_view()
            send_message(chat_id, txt, reply_markup=kb)
            return True
        found = custom_emojis_in(msg)
        if found:
            ch, eid = found[0]
        else:
            m = EMOJI_PATTERN.search(text or "")
            if not m or not is_flag_char(m.group(0)[:2]):
                send_message(chat_id, em_flag_step2_text(country, "❌ কোনো ইমোজি পাইনি। দেশের প্রিমিয়াম ফ্ল্যাগ ইমোজিটা (১টা) পাঠান।"), reply_markup=em_cancel_kb())
                return True
            ch, eid = m.group(0)[:2], None
        em_save_flag(country, ch, eid)
        user_states.pop(chat_id, None)
        td.pop("em_country", None)
        prev, ok = em_flag_preview(country["code"])
        done = (f"✅ <b>ফ্ল্যাগ সেভ হয়েছে!</b>\n\n📍 {html.escape(country['name'])} (+{country['code']}, {country['iso']}) → {prev}\n"
                + ("এখন থেকে সব জায়গায় এই প্রিমিয়াম ফ্ল্যাগ দেখাবে।" if ok else "⚠️ এটা প্রিমিয়াম ইমোজি না, তাই সাধারণ ফ্ল্যাগ দেখাবে।"))
        send_message(chat_id, done, reply_markup={"_keep_style": True, "inline_keyboard": [
            [em_btn("Fix Another Flag", "em_flag", "5780471598922337683", "success"), em_btn("Missing Flags", "em_miss_0", "6222095018358740369", "danger")],
            em_back_row("em_home", "Emoji Manager")]})
        return True
    if state == "em_app_name":
        name = EMOJI_PATTERN.sub("", text or "").strip()
        if not name or len(name) > 40 or not re.search(r"\w", name):
            send_message(chat_id, EM_APP_STEP1 + "\n\n❌ সঠিক সার্ভিসের নাম লিখুন (৪০ অক্ষরের মধ্যে)।", reply_markup=em_cancel_kb())
            return True
        td["em_app"] = name
        user_states[chat_id] = "em_app_emoji"
        send_message(chat_id, em_app_step2_text(name), reply_markup=em_cancel_kb())
        return True
    if state == "em_app_emoji":
        name = td.get("em_app")
        found = custom_emojis_in(msg)
        if not name or not found:
            send_message(chat_id, em_app_step2_text(name or "?") + "\n\n❌ প্রিমিয়াম ইমোজি পাইনি। ১টা প্রিমিয়াম ইমোজি পাঠান।", reply_markup=em_cancel_kb())
            return True
        ch, eid = found[0]
        key = em_app_key(name)
        apps = bot_settings.setdefault("premium_apps", {})
        old = apps.get(key) or {}
        apps[key] = {"char": ch or "📱", "id": eid, "name": old.get("name") or name.strip(), "manual": True}
        save_db()
        user_states.pop(chat_id, None)
        td.pop("em_app", None)
        send_message(chat_id, f"✅ <b>সার্ভিস আইকন সেভ হয়েছে!</b>\n\n📱 {html.escape(apps[key]['name'])} → {em_tg(eid, ch)}",
                     reply_markup={"_keep_style": True, "inline_keyboard": [[em_btn("Fix Another Service", "em_app", "6026114299137626957", "success")], em_back_row("em_home", "Emoji Manager")]})
        return True
    if state == "em_bulk":
        found = custom_emojis_in(msg)
        if not found:
            send_message(chat_id, EM_BULK_TEXT + "\n\n❌ এই মেসেজে কোনো প্রিমিয়াম ইমোজি পাইনি।", reply_markup={"_keep_style": True, "inline_keyboard": [[em_btn("Done", "em_home", "6217575613251719126", "success")]]})
            return True
        custom = bot_settings.setdefault("custom_emojis", {})
        _, by_iso = _country_tables()
        saved, flag_lines, skipped = 0, [], 0
        for ch, eid in found:
            key = (ch or "").strip()
            if not key or not EMOJI_PATTERN.fullmatch(key):
                skipped += 1
                continue
            custom[key] = eid
            saved += 1
            if is_flag_char(key):
                iso = flag_char_to_iso(key)
                if iso in by_iso:
                    code, name = by_iso[iso]
                    flags = bot_settings.setdefault("premium_flags", {})
                    flags[code] = {"char": key, "iso": iso, "name": name, "id": eid, "manual": True}
                    MISSING_FLAGS.pop(code, None)
                    flag_lines.append(f"{em_tg(eid, key)} {html.escape(name)} (+{code})")
        _DIAL_CACHE["src"] = None
        save_db()
        rep = f"✅ <b>{saved}</b> টা ইমোজি সেভ হয়েছে!"
        if flag_lines:
            rep += "\n\n🌍 দেশের ফ্ল্যাগ হিসেবে যুক্ত হয়েছে:\n" + "\n".join(flag_lines[:30])
        if skipped:
            rep += f"\n\n⚠️ {skipped} টা বাদ গেছে (পেছনের সাধারণ ইমোজি পাওয়া যায়নি)।"
        rep += "\n\n➕ আরও পাঠাতে পারেন, অথবা <b>Done</b> চাপুন।"
        send_message(chat_id, rep, reply_markup={"_keep_style": True, "inline_keyboard": [[em_btn("Done", "em_home", "6217575613251719126", "success")]]})
        return True
    if state == "em_check":
        rep, country = em_check_report(msg, text)
        kb = []
        if country:
            kb.append([em_btn(f"Fix {country['name']} Flag"[:60], f"em_fixc_{country['code']}", "5780471598922337683", "success")])
        kb.append(em_back_row())
        send_message(chat_id, rep, reply_markup={"_keep_style": True, "inline_keyboard": kb})
        return True
    return False


def em_handle_callback(chat_id, msg_id, data, call):
    """Inline buttons of the Emoji Manager (admin only)."""
    if data in ("em_home", "manage_emojis"):
        user_states.pop(chat_id, None)
        txt, kb = em_home_view()
        edit_message(chat_id, msg_id, txt, reply_markup=kb)
    elif data == "em_flag":
        user_states[chat_id] = "em_flag_country"
        edit_message(chat_id, msg_id, EM_FLAG_STEP1, reply_markup=em_cancel_kb())
    elif data.startswith("em_fixc_"):
        code = data[len("em_fixc_"):]
        by_code, _ = _country_tables()
        d = (bot_settings.get("premium_flags") or {}).get(code) or {}
        iso, name = by_code.get(code, (d.get("iso", "XX"), d.get("name", code)))
        temp_data.setdefault(chat_id, {})["em_country"] = {"code": code, "iso": iso, "name": d.get("name") or name}
        user_states[chat_id] = "em_flag_emoji"
        edit_message(chat_id, msg_id, em_flag_step2_text(temp_data[chat_id]["em_country"]), reply_markup=em_cancel_kb("em_miss_0"))
    elif data.startswith("em_miss_"):
        user_states.pop(chat_id, None)
        try: page = int(data.rsplit("_", 1)[1])
        except ValueError: page = 0
        txt, kb = em_missing_view(page)
        edit_message(chat_id, msg_id, txt, reply_markup=kb)
    elif data == "em_app":
        user_states[chat_id] = "em_app_name"
        edit_message(chat_id, msg_id, EM_APP_STEP1, reply_markup=em_cancel_kb())
    elif data == "em_bulk":
        user_states[chat_id] = "em_bulk"
        edit_message(chat_id, msg_id, EM_BULK_TEXT, reply_markup={"_keep_style": True, "inline_keyboard": [[em_btn("Done", "em_home", "6217575613251719126", "success")]]})
    elif data == "em_check":
        user_states[chat_id] = "em_check"
        edit_message(chat_id, msg_id, EM_CHECK_TEXT, reply_markup={"_keep_style": True, "inline_keyboard": [em_back_row()]})
    elif data.startswith("em_list_"):
        try: page = int(data.rsplit("_", 1)[1])
        except ValueError: page = 0
        txt, kb = em_list_view(page)
        edit_message(chat_id, msg_id, txt, reply_markup=kb)
    elif data.startswith("em_del_"):
        kind, key = data[len("em_del_"):len("em_del_") + 1], data[len("em_del_") + 2:]
        removed = False
        if kind == "f":
            d = (bot_settings.get("premium_flags") or {}).pop(key, None)
            if d:
                removed = True
                if d.get("char") and (bot_settings.get("custom_emojis") or {}).get(d["char"]) == d.get("id"):
                    bot_settings["custom_emojis"].pop(d["char"], None)
        elif kind == "a":
            removed = (bot_settings.get("premium_apps") or {}).pop(key, None) is not None
            if key in APP_EMOJIS:  # built-in service: fall back to its default icon
                name, eid = APP_EMOJIS[key]
                bot_settings["premium_apps"][key] = {"char": "📱", "id": eid, "name": name}
        elif kind == "c":
            removed = (bot_settings.get("custom_emojis") or {}).pop(key, None) is not None
        _DIAL_CACHE["src"] = None
        save_db()
        answer_callback(call["id"], "🗑 Deleted!" if removed else "Already removed")
        txt, kb = em_list_view(0)
        edit_message(chat_id, msg_id, txt, reply_markup=kb)
    elif data == "em_delall_ask":
        edit_message(chat_id, msg_id,
                     "⚠️ <b>সব ফ্ল্যাগ মুছে ফেলবেন?</b>\n\n<blockquote>📌 সব দেশের প্রিমিয়াম ফ্ল্যাগ মুছে যাবে, আর আপনার নিজের যোগ করা ফ্ল্যাগগুলোও।\n"
                     "🔹 বট রিস্টার্ট হলে ডিফল্ট ফ্ল্যাগ প্যাক আবার নিজে নিজে লোড হবে।\n🔹 আগে <b>Download Flags</b> দিয়ে ব্যাকআপ রাখা ভালো।</blockquote>",
                     reply_markup={"_keep_style": True, "inline_keyboard": [[em_btn("Yes, Delete All", "del_all_flags", "5445267414562389170", "danger"), em_btn("No", "em_home", "5267490665117275176", "primary")]]})
    else:
        return False
    return True


def get_flag_and_code(num):
    char, iso, _ = get_flag_info_from_num(num)
    return char, iso

def get_flag_info_html(num_or_iso, return_full_name=False):
    if len(num_or_iso) == 2:
        for code, data in bot_settings.get("premium_flags", {}).items():
            if data.get("iso") == num_or_iso:
                eid = data.get("id")
                char = data.get("char")
                name = data.get("name", num_or_iso)
                if return_full_name: return name
                if eid: return f'<tg-emoji emoji-id="{eid}">{char}</tg-emoji>'
                break
        _, by_iso = _country_tables()
        if return_full_name: return by_iso.get(num_or_iso.upper(), (None, num_or_iso))[1]
        char = iso_to_flag(num_or_iso)
        fid = flag_id_for_char(char) if is_flag_char(char) else None
        return f'<tg-emoji emoji-id="{fid}">{char}</tg-emoji>' if fid else char
        
    char, _, eid = get_flag_info_from_num(num_or_iso)
    if return_full_name:
        clean = num_or_iso.replace("+", "").replace(" ", "")
        for code in sorted(bot_settings.get("premium_flags", {}), key=len, reverse=True):
            if clean.startswith(code): return bot_settings["premium_flags"][code].get("name", num_or_iso)
        country = country_from_number(clean)
        return country["name"] if country else num_or_iso
        
    if eid:
        return f'<tg-emoji emoji-id="{eid}">{char}</tg-emoji>'
    return char

def get_mask_text(default):
    """The mark shown in the middle of hidden numbers (admin can change it: System > Mask Text)."""
    text = str(bot_settings.get("mask_text", "") or "").strip()
    return text if text else default


def plus_num(num):
    """Display format of a phone number: always one leading '+' (the stored digits are never changed)."""
    digits = re.sub(r"\D", "", str(num))
    return "+" + digits if digits else str(num)


def mask_number(num):
    clean = num.replace("+", "").replace(" ", "")
    mark = html.escape(get_mask_text("•••"), quote=False)
    if len(clean) > 6: return f"+{clean[:3]}{mark}{clean[-3:]}"
    elif len(clean) > 2: return f"+{clean[:1]}{mark}{clean[-1:]}"
    return clean


_DEAD_OTP_RE = re.compile(r"time\s*[-_ ]?\s*(?:out|expired)|timed\s*out|\bexpired\b", re.I)


def otp_is_real(otp, text=""):
    """A real OTP always has digits. 'Timeout' / 'Time expired' results are not OTPs and are never sent anywhere."""
    otp = str(otp or "").strip()
    if not otp or not re.search(r"\d", otp):
        return False
    if _DEAD_OTP_RE.search(otp):
        return False
    plain = re.sub(r"<[^>]+>", " ", str(text or ""))
    return not re.search(r"time\s*[-_ ]?\s*(?:out|expired)|timed\s*out", plain, re.I)


def otp_group_kb(otp, fw):
    """Group OTP card keyboard: [OTP copy | Bot] (green) and a wide Channel button (link editable in the admin panel). Colors are kept (_keep_style)."""
    bot_link = "https://t.me/" + BOT_USERNAME.lstrip("@")
    channel_link = bot_settings.get("channel_link") or bot_settings.get("otp_link") or bot_link
    kb = [[{"_bid": "otp_copy_group", "text": f"{otp}", "icon_custom_emoji_id": "5197288647275071607", "copy_text": {"text": otp}, "style": "success"}],
          [{"_bid": "group_get_number", "text": "NUMBER BOT", "url": bot_link, "icon_custom_emoji_id": "5352899869369446268", "style": "primary"},
           {"_bid": "group_channel", "text": "CHANNEL", "url": channel_link, "icon_custom_emoji_id": "5352629724516458059", "style": "danger"}]]
    row = []
    for i, btn in enumerate(fw.get("buttons") or []):  # extra buttons the admin added to this group
        b_obj = {"text": btn["text"], "url": btn["url"], "style": btn.get("style") or ["primary", "success", "primary"][i % 3]}
        if "icon_custom_emoji_id" in btn: b_obj["icon_custom_emoji_id"] = btn["icon_custom_emoji_id"]
        row.append(b_obj)
        if len(row) == 2:
            kb.append(row)
            row = []
    if row: kb.append(row)
    return {"inline_keyboard": kb, "_keep_style": True}


def default_fw_buttons():
    """Channel + bot link buttons for OTP groups that have no custom buttons."""
    return [{"text": "Channel", "url": bot_settings.get("channel_link") or bot_settings.get("otp_link") or "https://t.me/" + BOT_USERNAME.lstrip("@")},
            {"text": "NUMBER BOT", "url": "https://t.me/" + BOT_USERNAME.lstrip("@")}]


# Custom emoji ids of the abc3639_by_TgEmojiBot pack (digits 0-9, letters A-Z).
ABC_EMOJI = {
    **dict(zip("0123456789", ("5213024389540370670", "5213134392242757622", "5215627298635537712",
              "5215239394369229972", "5212968512015851282", "5213117066344682942", "5212999740723059639",
              "5213009022147389052", "5215261096838978005", "5213392747410513906"))),
    "L": "5213260956339034975", "S": "5213101149195882720",
}

# "Green | TGPremiumFonts" pack: glossy green letters A-Z (used by the Fuskar Dokan OTP group format).
FUSKAR_LETTERS = dict(zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ", (
    "5859683543323513913", "5857321246886203901", "5857488802150355649", "5857190160189363094",
    "5859617061524738291", "5857352436938707801", "5859363306266956509", "5857409491284268321",
    "5857057149347175488", "5857471446187512522", "5857211888428913571", "5857139578359518430",
    "5856989963173761373", "5857255082915008886", "5856945110830289277", "5857347910043178371",
    "5857251844509667569", "5857466210622379519", "5857056144324826827", "5857102620165935673",
    "5857460803258552514", "5859199165501805661", "5857062419272046097", "5859183226878169808",
    "5859306775907406871", "5857012460212458235")))

OTP_FORMATS = {"premium": "Premium (new)", "normal": "Normal", "table": "Table", "fuskar": "Fuskar Dokan"}

# ---- 30 extra OTP group designs (admin: OTP Group > OTP Format). Placeholders: icon svc flag country iso num lang time code msg ----
OTP_THEME_LIST = [
    ("aurora", "Aurora Glow",
     "{icon} <b>{svc}</b> ✨ <b>OTP</b>\n<blockquote>{flag} {country} <code>#{iso}</code>\n📞 <code>{num}</code></blockquote>\n🔐 <b>CODE</b> ➜ <code>{code}</code>\n<blockquote expandable>💬 <i>{msg}</i></blockquote>"),
    ("neon_pulse", "Neon Pulse",
     "⚡━━━━━━━━━━━━━━⚡\n{icon} <b>{svc}</b> • <b>NEW OTP</b>\n⚡━━━━━━━━━━━━━━⚡\n{flag} <b>{country}</b>\n📱 <code>{num}</code>\n🔥 <b>CODE:</b> <code>{code}</code>\n<blockquote expandable>{msg}</blockquote>"),
    ("royal_crown", "Royal Crown",
     "👑 <b>{svc} OTP</b> 👑\n▰▰▰▰▰▰▰▰▰▰\n<blockquote>{flag} <b>Country</b> ❯ {country}\n📞 <b>Number</b> ❯ <code>{num}</code>\n🕒 <b>Time</b> ❯ {time}</blockquote>\n<blockquote>💎 <b>CODE</b> ❯ <code>{code}</code></blockquote>\n<blockquote expandable><i>{msg}</i></blockquote>"),
    ("diamond", "Diamond Card",
     "💎 <b>{svc}</b> {icon}\n◈ {flag} {country} <code>#{iso}</code>\n◈ 📞 <code>{num}</code>\n◈ 🌐 {lang} · 🕒 {time}\n<blockquote>💎 <b>OTP</b> ➜ <code>{code}</code></blockquote>\n<blockquote expandable>💬 {msg}</blockquote>"),
    ("sakura", "Sakura Bloom",
     "🌸 <b>{svc}</b> 🌸 {icon}\n┈┈┈┈┈┈┈┈┈┈┈┈\n🌷 {flag} {country}\n🌷 📞 <code>{num}</code>\n🌷 🕒 {time}\n┈┈┈┈┈┈┈┈┈┈┈┈\n🌺 <b>CODE</b> ➜ <code>{code}</code>\n<blockquote expandable>💌 <i>{msg}</i></blockquote>"),
    ("cyber_grid", "Cyber Grid",
     "▓▒░ <b>{svc}</b> // <b>OTP</b> ░▒▓\n<blockquote>[{iso}] {flag} {country}\n[NUM] <code>{num}</code>\n[LNG] {lang}\n[T] {time}</blockquote>\n<blockquote>[KEY] <code>{code}</code></blockquote>\n<blockquote expandable>&gt; {msg}</blockquote>"),
    ("galaxy", "Galaxy Night",
     "🌌 <b>{svc}</b> ✨ {icon}\n⋆｡°✩ ━━━━━━━━ ✩°｡⋆\n🪐 {flag} {country} <code>#{iso}</code>\n🛰 <code>{num}</code>\n🔭 {lang} · {time}\n⋆｡°✩ ━━━━━━━━ ✩°｡⋆\n🌠 <b>CODE</b> ➜ <code>{code}</code>\n<blockquote expandable>{msg}</blockquote>"),
    ("fire_storm", "Fire Storm",
     "🔥🔥 <b>{svc}</b> 🔥🔥\n<blockquote>{flag} {country} <code>#{iso}</code>\n📞 <code>{num}</code></blockquote>\n🌋 <b>OTP</b> ➜ <code>{code}</code> 🌋\n<blockquote expandable>💥 <i>{msg}</i></blockquote>"),
    ("ice_crystal", "Ice Crystal",
     "❄️ <b>{svc}</b> ❄️ {icon}\n<blockquote>🧊 {flag} {country} <code>#{iso}</code>\n🧊 📞 <code>{num}</code>\n🧊 🕒 {time}</blockquote>\n❄️ <b>CODE</b> ➜ <code>{code}</code>\n<blockquote expandable>{msg}</blockquote>"),
    ("gold_rush", "Gold Rush",
     "🏆 <b>{svc}</b> · <b>OTP RECEIVED</b>\n━━━━━━━━━━━━━━━━\n🥇 {flag} <b>{country}</b> <code>#{iso}</code>\n🥇 📞 <code>{num}</code>\n🥇 🕒 {time}\n━━━━━━━━━━━━━━━━\n<blockquote>🔑 <b>CODE</b> ➜ <code>{code}</code></blockquote>\n<blockquote expandable>{msg}</blockquote>"),
    ("emerald_wave", "Emerald Wave",
     "🟢 <b>{svc}</b> {icon}\n〰️〰️〰️〰️〰️〰️\n{flag} {country} <code>#{iso}</code>\n📞 <code>{num}</code>\n🌐 {lang} · 🕒 {time}\n〰️〰️〰️〰️〰️〰️\n✅ <b>CODE</b> ➜ <code>{code}</code>\n<blockquote expandable>{msg}</blockquote>"),
    ("candy_pop", "Candy Pop",
     "🍭 <b>{svc}</b> 🍬 {icon}\n🎀 {flag} {country}\n🎀 📞 <code>{num}</code>\n🎀 🌐 {lang}\n🧁 <b>CODE</b> ➜ <code>{code}</code> 🧁\n<blockquote expandable>🍩 <i>{msg}</i></blockquote>"),
    ("matrix_code", "Matrix Code",
     "<code>┌──[ {svc} ]──[ OTP ]</code>\n<code>├ country : </code>{flag} {country}\n<code>├ number  : </code><code>{num}</code>\n<code>├ time    : </code>{time}\n<code>└ code    : </code><code>{code}</code>\n<blockquote expandable>{msg}</blockquote>"),
    ("minimal_line", "Minimal Line",
     "{icon} <b>{svc}</b>  ·  {flag} {iso}\n<code>{num}</code>\n<b>{code}</b>\n<blockquote expandable>{msg}</blockquote>"),
    ("ticket_pass", "Ticket Pass",
     "🎫 <b>{svc} OTP PASS</b>\n┏━━━━━━━━━━━━━━┓\n┃ {flag} {country} <code>#{iso}</code>\n┃ 📞 <code>{num}</code>\n┃ 🕒 {time}\n┣━━━━━━━━━━━━━━┫\n┃ 🔑 <code>{code}</code>\n┗━━━━━━━━━━━━━━┛\n<blockquote expandable>{msg}</blockquote>"),
    ("bank_slip", "Bank Slip",
     "🏦 <b>{svc} — VERIFICATION SLIP</b>\n<blockquote>Country : {flag} {country}\nNumber  : <code>{num}</code>\nLanguage: {lang}\nTime    : {time}</blockquote>\n<blockquote>Code    : <code>{code}</code></blockquote>\n<blockquote expandable><i>{msg}</i></blockquote>"),
    ("shield_secure", "Shield Secure",
     "🛡 <b>{svc}</b> · <b>SECURE CODE</b> 🛡\n{flag} {country} <code>#{iso}</code>  ·  📞 <code>{num}</code>\n<blockquote>🔐 <b>OTP</b> ➜ <code>{code}</code></blockquote>\n<blockquote expandable>🔒 <i>{msg}</i></blockquote>"),
    ("rocket_launch", "Rocket Launch",
     "🚀 <b>{svc}</b> LAUNCHED 🚀\n{flag} {country} <code>#{iso}</code>\n📞 <code>{num}</code> · 🕒 {time}\n🎯 <b>CODE</b> ➜ <code>{code}</code>\n<blockquote expandable>🛰 <i>{msg}</i></blockquote>"),
    ("lightning", "Lightning Bolt",
     "⚡️⚡️ <b>{svc}</b> ⚡️⚡️\n<blockquote>{flag} {country} <code>#{iso}</code>\n📞 <code>{num}</code></blockquote>\n⚡️ <b>CODE</b> ➜ <code>{code}</code>\n<blockquote expandable>{msg}</blockquote>"),
    ("vip_crown", "VIP Crown",
     "👑 <b>VIP OTP</b> · {icon} <b>{svc}</b>\n❖ ━━━━━━━━━━━━ ❖\n{flag} {country} <code>#{iso}</code>\n📞 <code>{num}</code>\n❖ ━━━━━━━━━━━━ ❖\n<blockquote>💠 <b>CODE</b> ➜ <code>{code}</code></blockquote>\n<blockquote expandable>{msg}</blockquote>"),
    ("terminal_cli", "Terminal CLI",
     "<pre>$ otp --service {svc}\n> country : {iso}\n> number  : {num}\n> time    : {time}\n> code    : {code}</pre>\n<blockquote expandable>{msg}</blockquote>"),
    ("mono_box", "Mono Box",
     "╔═══════════════╗\n  {icon} <b>{svc}</b>\n╠═══════════════╣\n  {flag} {country}\n  📞 <code>{num}</code>\n  🔑 <code>{code}</code>\n╚═══════════════╝\n<blockquote expandable>{msg}</blockquote>"),
    ("sunrise", "Sunrise",
     "🌅 <b>{svc}</b> {icon}\n🌤 {flag} {country} <code>#{iso}</code>\n☀️ 📞 <code>{num}</code>\n🌇 🕒 {time}\n🔆 <b>CODE</b> ➜ <code>{code}</code>\n<blockquote expandable>{msg}</blockquote>"),
    ("midnight", "Midnight Blue",
     "🌙 <b>{svc}</b> · <b>OTP</b> 🌙\n<blockquote>🔵 {flag} {country} <code>#{iso}</code>\n🔵 📞 <code>{num}</code>\n🔵 🌐 {lang} · {time}</blockquote>\n<blockquote>🔷 <b>CODE</b> ➜ <code>{code}</code></blockquote>\n<blockquote expandable>{msg}</blockquote>"),
    ("lucky_clover", "Lucky Clover",
     "🍀 <b>{svc}</b> 🍀 {icon}\n☘️ {flag} {country} <code>#{iso}</code>\n☘️ 📞 <code>{num}</code>\n🍀 <b>CODE</b> ➜ <code>{code}</code>\n<blockquote expandable>{msg}</blockquote>"),
    ("star_burst", "Star Burst",
     "⭐ <b>{svc}</b> ⭐ {icon}\n✨━━━━━━━━━━━━✨\n🌟 {flag} {country} <code>#{iso}</code>\n🌟 📞 <code>{num}</code>\n🌟 🕒 {time}\n✨━━━━━━━━━━━━✨\n💫 <b>CODE</b> ➜ <code>{code}</code>\n<blockquote expandable>{msg}</blockquote>"),
    ("compact_row", "Compact One-Line",
     "{icon} <b>{svc}</b> {flag} {iso} · <code>{num}</code> · 🔑 <code>{code}</code>\n<blockquote expandable>{msg}</blockquote>"),
    ("table_pro", "Table Pro",
     "{icon} <b>{svc} OTP</b> {flag} <i>{time}</i>\n<blockquote>🌍 {country} <code>#{iso}</code>\n📞 <code>{num}</code>\n🌐 {lang}</blockquote>\n<blockquote>🔐 <b>CODE</b>  <code>{code}</code></blockquote>\n<blockquote expandable>{msg}</blockquote>"),
    ("bn_style", "Bangla Style",
     "{icon} <b>{svc} — ওটিপি এসেছে</b> ✨\n<blockquote>{flag} <b>দেশ</b> ❯ {country}\n📞 <b>নাম্বার</b> ❯ <code>{num}</code>\n🕒 <b>সময়</b> ❯ {time}</blockquote>\n<blockquote>🔑 <b>কোড</b> ❯ <code>{code}</code></blockquote>\n<blockquote expandable>💬 <i>{msg}</i></blockquote>"),
    ("trophy", "Champion Trophy",
     "🏅 <b>{svc}</b> 🏅 {icon}\n━━━━━ ★ ━━━━━\n{flag} {country} <code>#{iso}</code>\n📞 <code>{num}</code> · 🕒 {time}\n━━━━━ ★ ━━━━━\n🥇 <b>CODE</b> ➜ <code>{code}</code>\n<blockquote expandable>{msg}</blockquote>"),
]
OTP_THEME_TEMPLATES = {k: t for k, _n, t in OTP_THEME_LIST}
OTP_FORMATS.update({k: n for k, n, _t in OTP_THEME_LIST})


def otp_format_preview(chat_id):
    """Send the admin one sample OTP card in the format that was just chosen."""
    try:
        sample = build_otp_message("+8801712345678", "123456", "123456 is your Facebook code. Do not share it with anyone.",
                                   "Facebook", "📘", masked=True)
        send_message(chat_id, "👁 <b>Preview</b>\n\n" + sample)
    except Exception as exc:
        logger.error("OTP format preview | %s", exc)



def fuskar_letters(text):
    """Write a short text (e.g. a country code) with the glossy letter emojis; anything else stays plain."""
    out = []
    for ch in str(text):
        eid = FUSKAR_LETTERS.get(ch.upper())
        out.append(f'<tg-emoji emoji-id="{eid}">{ch.upper()}</tg-emoji>' if eid else html.escape(ch, quote=False))
    return ''.join(out)


def abc_emoji(chars):
    return ''.join(f'<tg-emoji emoji-id="{ABC_EMOJI[c]}">⚡️</tg-emoji>' if c in ABC_EMOJI else c for c in chars)


def build_otp_message(number, otp, message, service, service_icon, masked=False):
    """Render all OTP sources using the same reference-style Telegram card."""
    raw_number = str(number)
    if not masked and d2_ui():
        shown_num = raw_number if raw_number.startswith("+") else "+" + raw_number
        card_text = html.escape(str(message)) if message else f"{otp} is your {html.escape(str(service))} code"
        return render_body_text(
            f"<tg-emoji emoji-id='6267291337171670780'>✅</tg-emoji> <b>OTP RECEIVED !</b>\n\n"
            f"<tg-emoji emoji-id='6267119710278522544'>▶️</tg-emoji> <b>NUMBER</b> : <code>{html.escape(shown_num)}</code>\n"
            f"<tg-emoji emoji-id='6266967801580231067'>✔️</tg-emoji> <b>OTP</b> : <code>{html.escape(str(otp))}</code>\n\n"
            f"<blockquote><i>{card_text}</i></blockquote>\n"
            f"💰 <b>REWARD</b> : {float(bot_settings.get('otp_reward', 0.0)):g} ৳ added!")
    country = get_flag_info_html(raw_number, return_full_name=True)
    if country == raw_number:
        _, country, _ = get_flag_info_from_num(raw_number)
    flag = get_flag_info_html(raw_number)
    clean_number = re.sub(r'\D', '', raw_number)
    display_number = plus_num(raw_number)
    body = str(message)
    fmt = str(bot_settings.get("otp_format", "normal"))
    if masked:
        if fmt == "table":
            display_number = ('+' + clean_number[:3] + '***' + clean_number[-4:]) if len(clean_number) > 7 else '***'
        else:
            display_number = mask_number(raw_number)
        # Keep the public SMS body from revealing the recipient's full number.
        if clean_number:
            number_pattern = r'\+?' + r'[\s().-]*'.join(map(re.escape, clean_number))
            body = re.sub(number_pattern, lambda match: display_number, body)
    if len(body) > 1800:
        body = body[:1800] + '…'
    escape = lambda value: html.escape(str(value), quote=False)
    iso = get_flag_info_from_num(raw_number)[1]
    lang_name = LANG_MAP.get(detect_language(message), "English")
    shown = f'<code>{escape(display_number)}</code>'
    if masked and fmt in OTP_THEME_TEMPLATES:
        short_body = body if len(body) <= 300 else body[:300] + '…'
        stamp = datetime.now(BANGLADESH).strftime('%I:%M %p')
        return render_body_text(OTP_THEME_TEMPLATES[fmt].format(
            icon=service_icon, svc=escape(service).upper(), flag=flag, country=escape(country), iso=escape(iso or "XX"),
            num=escape(display_number), lang=escape(lang_name), time=stamp, code=escape(otp), msg=escape(short_body)))
    if masked and fmt in ("premium", "normal", "table"):
        # Royal card: title line, one details panel (country / number / language / time), a big code panel, the SMS text (collapsed).
        short_body = body if len(body) <= 300 else body[:300] + '…'
        stamp = datetime.now(BANGLADESH).strftime('%I:%M %p')
        text = (
            f'{service_icon} <b>{coco_heading(escape(service).upper())}</b>  ◈  <b>{coco_heading("OTP RECEIVED")}</b> ✨\n'
            f'<blockquote>{flag} <b>Country</b>  ❯  {escape(country)} <code>#{escape(iso or "XX")}</code>\n'
            f'📞 <b>Number</b>  ❯  <code>{escape(display_number)}</code>\n'
            f'🌐 <b>Language</b>  ❯  {escape(lang_name)}\n'
            f'🕒 <b>Time</b>  ❯  {stamp}</blockquote>\n'
            f'<blockquote>🔑 <b>CODE</b>  ❯  <code>{escape(otp)}</code></blockquote>\n'
            f'<blockquote expandable>💬 <i>{escape(short_body)}</i></blockquote>'
        )
        return render_body_text(text)
    if masked and fmt == "table":
        # Table format: title line, details block, big code block, short message, time.
        if len(clean_number) > 9:
            shown = f'+{clean_number[:5]}<b>{escape(get_mask_text("PSADMIN10"))}</b>{clean_number[-4:]}'
        short_body = body if len(body) <= 220 else body[:220] + '…'
        stamp = datetime.now(BANGLADESH).strftime('%I:%M %p')
        text = (
            f'{service_icon} <b>{escape(service).upper()} OTP</b> {flag} <i>{stamp}</i>\n'
            f'<blockquote>📞 {shown}\n'
            f'🌍 {escape(country)} {escape(iso)} • 🔹 {escape(lang_name)}\n'
            f'🔐 <b>CODE</b> <code>{escape(otp)}</code></blockquote>\n'
            f'<blockquote expandable>💬 <i>{escape(short_body)}</i></blockquote>'
        )
        return render_body_text(text)
    if masked:
        # Normal / Fuskar Dokan card: flag + country | service icon + hidden number | language, a line, then the SMS text.
        short_body = body if len(body) <= 300 else body[:300] + '…'
        iso_text = fuskar_letters(iso) if fmt == "fuskar" else escape(iso)
        text = (
            f'{flag} {iso_text} | {service_icon} {display_number} | <tg-emoji emoji-id="5388632425314140043">🔊</tg-emoji> {escape(lang_name)}\n'
            f'<blockquote expandable><tg-emoji emoji-id="5415873590396480966">💬</tg-emoji> {escape(short_body)}</blockquote>'
        )
        return render_body_text(text)
    text = (
        f'{flag} {service_icon} <b>{coco_heading(escape(service).upper() + " RECEIVED")}</b>\n{DIVIDER}\n\n'
        f'┌{flag}{escape(iso)} ⬗❖⬖ {service_icon} {shown}\n'
        f'╰──►🌍Language ⮕ {escape(lang_name)}\n\n'
        f'<blockquote>🔐 <b>OTP</b> » <code>{escape(otp)}</code></blockquote>\n\n'
        f'<blockquote>💬 {escape(body)}</blockquote>'
    )
    return render_body_text(text)

LANG_MAP = {
    "#EN": "English", "#BN": "Bengali", "#AR": "Arabic", "#HI": "Hindi", 
    "#PA": "Punjabi", "#GU": "Gujarati", "#OR": "Odia", "#TA": "Tamil", 
    "#TE": "Telugu", "#KN": "Kannada", "#ML": "Malayalam", "#SI": "Sinhala", 
    "#TH": "Thai", "#LO": "Lao", "#BO": "Tibetan", "#MY": "Burmese", 
    "#AM": "Amharic", "#KM": "Khmer", "#KA": "Georgian", "#HY": "Armenian", 
    "#HE": "Hebrew", "#EL": "Greek", "#RU": "Russian", "#ZH": "Chinese", 
    "#JA": "Japanese", "#KO": "Korean", "#ID": "Indonesian", "#MS": "Malay", 
    "#VN": "Vietnamese", "#TL": "Filipino", "#ES": "Spanish", "#PT": "Portuguese", 
    "#FR": "French", "#DE": "German", "#IT": "Italian", "#PL": "Polish", 
    "#TR": "Turkish", "#NL": "Dutch", "#SV": "Swedish", "#DA": "Danish", 
    "#NO": "Norwegian", "#FI": "Finnish", "#CS": "Czech", "#SK": "Slovak", 
    "#HU": "Hungarian", "#RO": "Romanian", "#HR": "Croatian", "#BG": "Bulgarian", 
    "#UK": "Ukrainian", "#SW": "Swahili", "#AF": "Afrikaans"
}

# ==========================================
# 🌟 ADVANCED SERVICE & LANGUAGE DETECTION
# ==========================================

SERVICE_SMS_KEYWORDS = {
    # 🟢 Social Media & Chat (Added Arabic Keywords)
    "whatsapp": ["whatsapp", "whatsa", "whatsap", "whats", "whatsapp business", "whatsapp me", "whatsapp code", "whatsap", "واتساب", "واتساپ", "واٹس ایپ", "व्हाट्सएप", "वाट्सएप", "वॉट्सऐप", "व्हाट्सप्प", "\u09b9\u09cb\u09af\u09bc\u09be\u099f\u09b8\u0985\u09cd\u09af\u09be\u09aa", "\u09b9\u09cb\u099f\u09b8\u0985\u09cd\u09af\u09be\u09aa", "ватсап", "уотсап", "вотсап", "ватс апп", "వాట్సాప్", "വാട്‌സ്ആപ്പ്", "வாட்ஸ்அப்", "ವಾಟ್ಸಾಪ್", "વોટ્સએપ", "ਵਟਸਐਪ", "ହ୍ଵାଟସ୍ ଆପ୍", "වට්ස්ඇප්", "วอตส์แอปป์", "วอทส์แอพ", "ဝက်စ်အက်ပ်", "វ៉តសាប់", "ວອດແອັບ", "ワッツアップ", "왓츠앱", "whatsapp的", "whatsapp验证码", "וואטסאפ", "γουάτσαπ", "ዋትስአፕ", "ვოთსאფი", "վոթսափ"],
    "facebook": ["facebook", "fb", "meta", "fbook", "fb code", "facebook code", "فيسبوك", "فيس بوك"],
    "instagram": ["instagram", "insta", "ig", "ig code", "instagram code", "انستغرام", "انستقرام"],
    "telegram": ["telegram", "tg", "tele", "telegram code", "tg code", "t.me", "تيليجرام", "تليجرام"],
    "tiktok": ["tiktok", "tik tok", "tikvideo", "tiktok code", "tik code", "تيك توك"],
    "snapchat": ["snapchat", "snap", "snap code", "سناب شات"],
    "twitter": ["twitter", "x.com", "x code", "twitter code", "تويتر"],
    "discord": ["discord", "discord code", "ديسكورد"],
    "viber": ["viber", "viber code", "فايبر"],
    "line": ["line", "line code", "line verification", "لاين"],
    "wechat": ["wechat", "we chat", "wechat code", "وي تشات"],
    "signal": ["signal", "signal code", "سيجنال"],
    "linkedin": ["linkedin", "linked in", "لينكد إن"],
    "imo": ["imo", "imo code", "imo verification", "ايمو"],
    "kakaotalk": ["kakao", "kakaotalk", "كاكاو"],
    "qq": ["qq", "tencent qq"],
    "vk": ["vk", "vkontakte"],

    # 🔵 Tech & Mail
    "google": ["google", "gmail", "youtube", "g-", "google voice", "جوجل", "غوغل"],
    "microsoft": ["microsoft", "ms", "outlook", "live.com", "hotmail"],
    "apple": ["apple", "icloud", "itunes", "apple id"],
    "yahoo": ["yahoo", "yahoo code", "ymail"],
    "protonmail": ["proton", "protonmail"],
    
    # 💰 Crypto & Trading
    "binance": ["binance", "bnb", "binances"],
    "coinbase": ["coinbase"],
    "okx": ["okx", "okex"],
    "kucoin": ["kucoin"],
    "bybit": ["bybit"],
    "huobi": ["huobi", "htx"],
    "mexc": ["mexc"],
    "trustwallet": ["trust wallet", "trustwallet"],

    # 💳 Finance & Wallets
    "bkash": ["bkash", "b-kash", "bkash code"],
    "nagad": ["nagad", "nagad code"],
    "rocket": ["rocket", "dutch bangla"],
    "upay": ["upay", "upay code"],
    "paypal": ["paypal", "pay pal"],
    "paytm": ["paytm"],
    "cashapp": ["cash app", "cashapp"],
    "wise": ["wise", "transferwise"],

    # 🛒 E-commerce & Delivery
    "amazon": ["amazon", "amzn", "amazon code"],
    "ebay": ["ebay"],
    "aliexpress": ["aliexpress", "ali express"],
    "alibaba": ["alibaba"],
    "daraz": ["daraz", "daraz code"],
    "foodpanda": ["foodpanda", "food panda"],
    "uber": ["uber", "uber code", "uber verification", "uber eats"],
    "pathao": ["pathao", "pathao ride"],

    # 🎮 Gaming & Entertainment
    "netflix": ["netflix", "netflix code"],
    "spotify": ["spotify", "spotify code"],
    "steam": ["steam", "steam guard"],
    "epicgames": ["epic games", "epicgames"],
    "roblox": ["roblox", "roblox code"],
    "riotgames": ["riot", "riot games", "valorant", "league of legends"],
    "garena": ["garena", "free fire", "freefire"],
    "playstation": ["playstation", "psn"],

    # 🎲 Betting & Casino
    "1xbet": ["1xbet", "1x bet"],
    "melbet": ["melbet", "melbet code"],
    "linebet": ["linebet"],
    "bet365": ["bet365"],
    "megapari": ["megapari"],

    # ❤️ Dating
    "tinder": ["tinder", "tinder code"],
    "bumble": ["bumble"],
    "badoo": ["badoo"]
}

def detect_service(text):
    text_lower = str(text).lower()
    for service_key, keywords in SERVICE_SMS_KEYWORDS.items():
        for kw in keywords:
            if kw in text_lower:
                return service_key.upper()
    return None

def get_service_info_html(service_text, msg_text=""):
    s = str(service_text).upper().strip()
    m = str(msg_text).lower().strip()
    apps = bot_settings.get("premium_apps", {})
    
    detected_service = s
    if m:
        for service_key, keywords in SERVICE_SMS_KEYWORDS.items():
            for kw in keywords:
                if kw in m:
                    detected_service = service_key.upper()
                    break
            if detected_service != s: break

    clean_s = re.sub(r'[^\w\s]', '', detected_service).strip()
    
    for app_name, data in apps.items():
        # Whole-word match so LINE doesn't claim LINEBET and XBOX doesn't claim X.
        if app_name in (detected_service, clean_s) or re.search(rf'\b{re.escape(app_name)}\b', detected_service) or re.search(rf'\b{re.escape(detected_service)}\b', app_name):
            full_name = data.get("name", app_name.title())
            char = data.get("char", "📱")
            eid = data.get("id")
            if eid: return full_name, f'<tg-emoji emoji-id="{eid}">{char}</tg-emoji>'
            return full_name, char
            
    if len(detected_service) > 20:
        return "Message", "💬"
        
    return detected_service.title(), "📱"

def detect_language(text):
    if not text: return "#EN"
    text_str = str(text)

    # Detect the writing system using Unicode blocks.
    if any('\u0600' <= c <= '\u06ff' for c in text_str): return "#AR" # Arabic / Persian / Urdu
    if any('\u0980' <= c <= '\u09ff' for c in text_str): return "#BN" # Bengali
    if any('\u0900' <= c <= '\u097f' for c in text_str): return "#HI" # Hindi / Marathi / Nepali
    if any('\u0a00' <= c <= '\u0a7f' for c in text_str): return "#PA" # Punjabi (Gurmukhi)
    if any('\u0a80' <= c <= '\u0aff' for c in text_str): return "#GU" # Gujarati
    if any('\u0b00' <= c <= '\u0b7f' for c in text_str): return "#OR" # Odia
    if any('\u0b80' <= c <= '\u0bff' for c in text_str): return "#TA" # Tamil
    if any('\u0c00' <= c <= '\u0c7f' for c in text_str): return "#TE" # Telugu
    if any('\u0c80' <= c <= '\u0cff' for c in text_str): return "#KN" # Kannada
    if any('\u0d00' <= c <= '\u0d7f' for c in text_str): return "#ML" # Malayalam
    if any('\u0d80' <= c <= '\u0dff' for c in text_str): return "#SI" # Sinhala
    if any('\u0e00' <= c <= '\u0e7f' for c in text_str): return "#TH" # Thai
    if any('\u0e80' <= c <= '\u0eff' for c in text_str): return "#LO" # Lao
    if any('\u0f00' <= c <= '\u0fff' for c in text_str): return "#BO" # Tibetan
    if any('\u1000' <= c <= '\u109f' for c in text_str): return "#MY" # Burmese (Myanmar)
    if any('\u1200' <= c <= '\u137f' for c in text_str): return "#AM" # Amharic (Ethiopic)
    if any('\u1780' <= c <= '\u17ff' for c in text_str): return "#KM" # Khmer
    if any('\u10a0' <= c <= '\u10ff' for c in text_str): return "#KA" # Georgian
    if any('\u0530' <= c <= '\u058f' for c in text_str): return "#HY" # Armenian
    if any('\u0590' <= c <= '\u05ff' for c in text_str): return "#HE" # Hebrew
    if any('\u0370' <= c <= '\u03ff' for c in text_str): return "#EL" # Greek
    if any('\u0400' <= c <= '\u04ff' for c in text_str): return "#RU" # Russian / Ukrainian (Cyrillic)
    if any('\u4e00' <= c <= '\u9fff' for c in text_str): return "#ZH" # Chinese
    if any('\u3040' <= c <= '\u309f' or '\u30a0' <= c <= '\u30ff' for c in text_str): return "#JA" # Japanese
    if any('\uac00' <= c <= '\ud7af' for c in text_str): return "#KO" # Korean

    # Detect Latin-script languages using OTP keywords.
    text_lower = text_str.lower()
    
    # Asian / Pacific
    if any(w in text_lower for w in ["kode verifikasi", "jangan bagikan", "rahasia"]): return "#ID" # Indonesian
    if any(w in text_lower for w in ["kod pengesahan", "jangan kongsi"]): return "#MS" # Malay
    if any(w in text_lower for w in ["mã của bạn", "không chia sẻ", "mã xác minh"]): return "#VN" # Vietnamese
    if any(w in text_lower for w in ["ang iyong code", "huwag ibahagi"]): return "#TL" # Tagalog / Filipino
    
    # European / Americas
    if any(w in text_lower for w in ["código", "tu código", "verificación", "no compartas"]): return "#ES" # Spanish
    if any(w in text_lower for w in ["seu código", "código de verificação", "não compartilhe"]): return "#PT" # Portuguese
    if any(w in text_lower for w in ["code secret", "ne partagez pas", "votre code"]): return "#FR" # French
    if any(w in text_lower for w in ["dein code", "bestätigungscode", "nicht teilen"]): return "#DE" # German
    if any(w in text_lower for w in ["il tuo codice", "codice di verifica", "non condividere"]): return "#IT" # Italian
    if any(w in text_lower for w in ["twój kod", "nie udostępniaj", "kod weryfikacyjny"]): return "#PL" # Polish
    if any(w in text_lower for w in ["doğrulama kodu", "paylaşmayın", "onay kodu"]): return "#TR" # Turkish
    if any(w in text_lower for w in ["jouw code", "verificatiecode", "niet delen"]): return "#NL" # Dutch
    if any(w in text_lower for w in ["din kod", "verifieringskod", "dela inte"]): return "#SV" # Swedish
    if any(w in text_lower for w in ["bekræftelseskode", "del ikke"]): return "#DA" # Danish
    if any(w in text_lower for w in ["bekreftelseskode", "ikke del"]): return "#NO" # Norwegian
    if any(w in text_lower for w in ["vahvistuskoodi", "älä jaa"]): return "#FI" # Finnish
    if any(w in text_lower for w in ["váš kód", "ověřovací kód", "nesdílejte"]): return "#CS" # Czech
    if any(w in text_lower for w in ["overovací kód", "nezdieľajte"]): return "#SK" # Slovak
    if any(w in text_lower for w in ["ellenőrző kód", "ne oszd meg"]): return "#HU" # Hungarian
    if any(w in text_lower for w in ["codul tău", "codul de verificare", "nu partaja"]): return "#RO" # Romanian
    if any(w in text_lower for w in ["kontrolni kod", "kod za potvrdu", "ne delite"]): return "#HR" # Croatian/Serbian
    if any(w in text_lower for w in ["код за потвърждение", "не споделяйте"]): return "#BG" # Bulgarian
    if any(w in text_lower for w in ["ваш код", "код підтвердження"]): return "#UK" # Ukrainian
    
    # African
    if any(w in text_lower for w in ["msimbo wako", "usishiriki"]): return "#SW" # Swahili
    if any(w in text_lower for w in ["verifikasiekode", "moenie deel nie"]): return "#AF" # Afrikaans
    
    # Use the default language when no pattern matches.
    return "#EN"

def parse_chat_id(text):
    text = text.strip()
    if text.startswith("-100") or (text.startswith("-") and text[1:].isdigit()):
        return text
    if "t.me/" in text:
        parts = text.split("/")
        username = parts[-1]
        if username: return "@" + username if not username.startswith("@") else username
    if text.startswith("@"):
        return text
    return "@" + text

def is_admin(user_id):
    return user_id in bot_settings["admins"] or user_id == OWNER_ID

_fj_ok_cache = {}


def check_force_join(user_id):
    if not bot_settings["fj_on"] or not bot_settings["fj_channels"]: return True
    if is_admin(user_id): return True
    # A user who already joined is remembered for 2 minutes, so every click does not wait for Telegram.
    cache_key = (user_id, tuple(bot_settings["fj_channels"]))
    if _fj_ok_cache.get(cache_key, 0) > time.time(): return True
    for ch in bot_settings["fj_channels"]:
        res = api_call("getChatMember", {"chat_id": ch, "user_id": user_id}, timeout=5)
        if res.get("ok") and res["result"]["status"] not in ["left", "kicked"]: continue
        else:
            _fj_ok_cache.pop(cache_key, None)
            return False
    if len(_fj_ok_cache) > 20000: _fj_ok_cache.clear()
    _fj_ok_cache[cache_key] = time.time() + 120
    return True

def send_force_join_msg(chat_id):
    kb = []
    for ch in bot_settings["fj_channels"]:
        # Private channels are saved by numeric id, which is not a URL; use their invite link (bot must be admin).
        url = f"https://t.me/{ch.replace('@', '')}" if ch.startswith("@") else (api_call("getChat", {"chat_id": ch}).get("result") or {}).get("invite_link")
        if not url: continue  # a bad URL would make Telegram reject the whole message
        kb.append([{"text": f"Join Channel", "icon_custom_emoji_id": "5789428375261023681", "url": url, "style": "primary"}])
    kb.append([{"text": "Check Joined", "icon_custom_emoji_id": "6217575613251719126", "callback_data": "check_fj", "style": "success"}])
    send_message(chat_id, render_body_text(f"{PEM['warn']} <b>Please join our channels to use the bot!</b>"), reply_markup={"inline_keyboard": kb})

def is_user_banned(user_id):
    if is_admin(user_id): return False
    if user_id in user_banned_cache and time.time() - user_banned_cache[user_id]['time'] < 60:
        return user_banned_cache[user_id]['banned']
    banned = False
    if db:
        try:
            doc = db.collection('users').document(str(user_id)).get()
            banned = doc.exists and doc.to_dict().get("banned", False)
        except: pass
    user_banned_cache[user_id] = {'banned': banned, 'time': time.time()}
    return banned

# ==========================================
# Captcha Auto Login & Parsing Core
# ==========================================
def extract_otp_code(text):
    clean_text = re.sub(r'[\u200B-\u200D\uFEFF]', '', str(text))

    # 1. Multi-part OTPs (e.g. 123-456 or 809-761)
    multi_part = re.search(r'(\d{3}[-\s]+\d{3})|(\d{2}[-\s]+\d{2}[-\s]+\d{2})', clean_text)
    if multi_part:
        # Preserve hyphens and remove spaces within the code.
        return multi_part.group(0).replace(" ", "")

    # 2. Keyword-based extraction
    otp_keywords = ['code', 'is', 'otp', 'pin', 'verification', 'auth', '\u0995\u09cb\u09a1', 'رمز', 'your code']
    keywords_pattern = '|'.join(otp_keywords)
    keyword_match = re.search(rf'(?:{keywords_pattern})\s*(?:is|:|-|=)?\s*([a-z0-9]{{4,10}})', clean_text, re.I)
    if keyword_match and keyword_match.group(1).isdigit():
        return keyword_match.group(1)
        
    keyword_match_rev = re.search(rf'([a-z0-9]{{4,10}})\s*(?:is your|is the|\u0995\u09cb\u09a1)', clean_text, re.I)
    if keyword_match_rev and keyword_match_rev.group(1).isdigit():
        return keyword_match_rev.group(1)

    # 3. Google OTP
    g_match = re.search(r'G-(\d{6})', clean_text, re.IGNORECASE)
    if g_match: return g_match.group(1)

    # 4. Digit sequences fallback
    digit_matches = re.findall(r'(?<!\d)\d{4,8}(?!\d)', clean_text)
    if digit_matches: return digit_matches[0]

    return None

def parse_panel_response(response_text, p_config=None):
    results = []
    p_type = p_config.get("type", "API Panel") if p_config else "API Panel"
    
    n_col_name = p_config.get("num_col_name", "number").lower() if p_config else "number"
    m_col_name = p_config.get("msg_col_name", "message").lower() if p_config else "message"
    n_idx = int(p_config.get("num_col_idx", 1)) - 1 if p_config and p_config.get("num_col_idx") else 1
    m_idx = int(p_config.get("msg_col_idx", 2)) - 1 if p_config and p_config.get("msg_col_idx") else 2

    if p_type == "Auto Captcha Panel":
        try:
            soup = BeautifulSoup(response_text, 'html.parser')
            tables = soup.find_all('table')
            
            for table in tables:
                rows = table.find_all('tr')
                if not rows: continue
                
                # Resolve column positions using names and configured indices.
                final_n_idx = n_idx
                final_m_idx = m_idx
                
                # Check the header row for the actual column positions.
                header_cells = rows[0].find_all(['th', 'td'])
                for i, cell in enumerate(header_cells):
                    c_text = cell.get_text(strip=True).lower()
                    if n_col_name in c_text: final_n_idx = i
                    if m_col_name in c_text: final_m_idx = i

                for row in rows:
                    cols = row.find_all(['td', 'th'])
                    
                    # Skip header rows containing only th cells.
                    if all(c.name == 'th' for c in cols): continue
                    
                    if len(cols) > max(final_n_idx, final_m_idx):
                        # Extract text from the HTML table.
                        num_text = cols[final_n_idx].get_text(separator=" ", strip=True)
                        msg_text = cols[final_m_idx].get_text(separator=" ", strip=True)
                        
                        clean_num = re.sub(r'\D', '', num_text)
                        
                        # Accept only numbers containing 5 to 18 digits.
                        if clean_num and 5 <= len(clean_num) <= 18:
                            otp = extract_otp_code(msg_text)
                            if otp and len(msg_text) > 4:
                                results.append({"number": clean_num, "message": msg_text, "otp": otp})
        except Exception as e:
            pass
    else:
        try:
            data = json.loads(response_text)
            temp_results = []
            
            def process_item(item):
                pot_nums_list = []
                pot_msg = None
                values = []
                
                if isinstance(item, dict):
                    # First try known JSON keys such as num, phone and sms.
                    lower_keys = {str(k).lower(): v for k, v in item.items()}
                    for k in ["number", "num", "phone", "msisdn", "sender"]:
                        if k in lower_keys:
                            clean_val = re.sub(r'\D', '', str(lower_keys[k]))
                            if 5 <= len(clean_val) <= 18:
                                if clean_val not in pot_nums_list: pot_nums_list.append(clean_val)
                    for k in ["message", "msg", "sms", "content", "text"]:
                        if k in lower_keys:
                            val = str(lower_keys[k])
                            if len(val) > 4:
                                pot_msg = val
                                break
                    values = list(item.values())
                elif isinstance(item, list):
                    values = item

                # Fall back to scanning all values when known keys are absent.
                for v in values:
                    if isinstance(v, (dict, list)) or v is None: continue
                    v_str = str(v).strip()
                    
                    # Detect numbers containing 7 to 18 digits.
                    clean_v = re.sub(r'\D', '', v_str)
                    if 7 <= len(clean_v) <= 18 and not re.search(r'[a-zA-Z]', v_str):
                        # Exclude dates, times and IP addresses.
                        if not re.search(r'\d{4}[-/]\d{2}[-/]\d{2}', v_str) and not re.search(r'\d{2}:\d{2}:\d{2}', v_str) and "." not in v_str:
                            if clean_v not in pot_nums_list:
                                pot_nums_list.append(clean_v)
                    
                    # Messages must exceed five characters and not be entirely numeric.
                    if len(v_str) > 4 and not v_str.isdigit():
                        if extract_otp_code(v_str):
                            if pot_msg is None or len(v_str) > len(pot_msg):
                                pot_msg = v_str
                                
                # Multiple numbers: prefer an assigned number, then the second, then the first.
                pot_num = None
                if pot_nums_list:
                    matched_user_num = None
                    for n in pot_nums_list:
                        # Check whether this number is assigned to a user.
                        if n in stex_assigned_numbers or any(n in str(key) for key in stex_assigned_numbers.keys()):
                            matched_user_num = n
                            break
                    
                    if matched_user_num:
                        pot_num = matched_user_num
                    elif len(pot_nums_list) >= 2:
                        pot_num = pot_nums_list[1] # Otherwise use the second number.
                    else:
                        pot_num = pot_nums_list[0]
                            
                if pot_num and pot_msg:
                    otp = extract_otp_code(pot_msg)
                    if otp:
                        temp_results.append({"number": pot_num, "message": pot_msg, "otp": otp})
                        
            def traverse_json(node):
                if isinstance(node, list):
                    if len(node) > 0 and not isinstance(node[0], (dict, list)):
                        # It's a flat list representing one record
                        process_item(node)
                    for child in node:
                        if isinstance(child, (dict, list)):
                            traverse_json(child)
                elif isinstance(node, dict):
                    process_item(node)
                    for val in node.values():
                        if isinstance(val, (dict, list)):
                            traverse_json(val)

            traverse_json(data)
            
            # Remove duplicates
            seen = set()
            for r in temp_results:
                uid = f"{r['number']}_{r['otp']}"
                if uid not in seen:
                    seen.add(uid)
                    results.append(r)
        except: pass
        
    return results

# 🌟 Advanced Automated Background Captcha Solver 🌟
def attempt_auto_login(p, idx):
    login_url = p.get("login_url", "").strip()
    if not login_url.startswith("http"):
        login_url = "http://" + login_url
        
    if not login_url.lower().endswith('/login') and not login_url.lower().endswith('.php'):
        login_url = f"{login_url.rstrip('/')}/login"
        
    session = requests.Session()
    session.headers.update({
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8'
    })
    
    try:
        res = session.get(login_url, timeout=15)
        soup = BeautifulSoup(res.text, 'html.parser')
        all_text = res.text
        
        # 1. SOLVE CAPTCHA (Exact bot 3.py logic)
        captcha_match = re.search(r'(\d+\s*[\+\-\*]\s*\d+)\s*[=\?:]', all_text)
        if not captcha_match:
            captcha_match = re.search(r'what is\s*(\d+\s*[\+\-\*]\s*\d+)', all_text, re.I)
        if not captcha_match:
            elements = soup.find_all(["label", "div", "span", "p", "strong"])
            for el in elements:
                txt = el.get_text(separator=" ", strip=True)
                if any(op in txt for op in ["+", "-", "*"]):
                    m = re.search(r'(\d+\s*[\+\-\*]\s*\d+)', txt)
                    if m:
                        captcha_match = m
                        break
                        
        captcha_text = captcha_match.group(1) if captcha_match else "0 + 0"
        answer = "0"
        m2 = re.search(r'(\d+)\s*([\+\-\*])\s*(\d+)', captcha_text)
        if m2:
            a, op, b = int(m2.group(1)), m2.group(2), int(m2.group(3))
            if op == '+': answer = str(a + b)
            elif op == '-': answer = str(a - b)
            elif op == '*': answer = str(a * b)

        # 2. FIND FORM
        form = soup.find("form")
        if not form:
            p["login_status"] = "❌ No login form found"
            return False
            
        action = form.get("action")
        from urllib.parse import urljoin
        post_url = urljoin(login_url, action) if action else login_url

        form_data = {}
        for hidden in form.find_all("input", type="hidden"):
            name = hidden.get("name")
            if name: form_data[name] = hidden.get("value") or ""
        
        user_input = form.find("input", {"name": re.compile(r"user|email|id", re.I)}) or \
                     form.find("input", {"type": "text", "placeholder": re.compile(r"user|email", re.I)}) or \
                     form.find("input", {"type": "text"})
                     
        pass_input = form.find("input", {"name": re.compile(r"pass", re.I)}) or \
                     form.find("input", {"type": "password"})
                     
        captcha_input = form.find("input", {"placeholder": re.compile(r"answer|ans|code|verification|value|captcha", re.I)}) or \
                        form.find("input", {"name": re.compile(r"ans|captcha|ver|code", re.I)})
        
        user_field = user_input.get("name") if user_input else "username"
        pass_field = pass_input.get("name") if pass_input else "password"
        captcha_field = captcha_input.get("name") if captcha_input else "answer"

        form_data[user_field] = p.get("username", "")
        form_data[pass_field] = p.get("password", "")
        if captcha_field:
            form_data[captcha_field] = answer

        # 3. SUBMIT
        login_req = session.post(post_url, data=form_data, allow_redirects=True, timeout=15)
        
        # 4. VERIFY (Exact bot 3.py check logic)
        msg_link = p.get("msg_link", "").strip()
        if not msg_link.startswith("http") and msg_link != "":
            msg_link = "http://" + msg_link
            
        check_url = msg_link if msg_link else f"{login_url.split('/login')[0]}/client/SMSCDRStats"
        
        check_res = session.get(check_url, timeout=10)
        
        if 'logout' in login_req.text.lower() or 'logout' in check_res.text.lower() or 'sms reports' in check_res.text.lower() or 'dashboard' in check_res.text.lower() or 'cdrs' in check_res.text.lower():
            panel_sessions[idx] = session
            p["login_status"] = "✅ Active & Fetching"
            return True
        else:
            # Log the detected arithmetic expression when solving fails.
            p["login_status"] = f"❌ Login Failed (Math: {captcha_text} = {answer})"
            return False
            
    except Exception as e:
        p["login_status"] = f"❌ Error: {str(e)[:20]}"
        
    return False

def panel_monitor_thread():
    global processed_otps, recent_traffic, panel_sessions
    while True:
        try:
            for idx, p in enumerate(bot_settings.get("panels", [])):
                try:
                    if p.get("status") == "ON":
                    
                        if p.get("type") == "Auto Captcha Panel":
                            sess = panel_sessions.get(idx)
                        
                            if not sess:
                                now = time.time()
                                if now - p.get("last_login_attempt", 0) < 30: 
                                    continue 
                                p["last_login_attempt"] = now
                            
                                success = attempt_auto_login(p, idx)
                                save_db() # Save login status text to show in settings
                                if not success:
                                    continue 
                                sess = panel_sessions.get(idx)
                            
                            try:
                                # 🌟 auto sessions with sAjaxSource and Fallback HTML Parser
                                parsed_data, res_text = fetch_cpt_panel_cdrs(p, sess, p["msg_link"])
                                p["login_status"] = "✅ Active & Fetching"
                            except Exception as e:
                                p["login_status"] = "❌ Session Expired (Retrying...)"
                                panel_sessions.pop(idx, None)
                                save_db()
                                continue

                        elif p.get("api_url") or p.get("full_api_url"): 
                            full_url = p.get("full_api_url", "").strip()
                            url = p.get("api_url", "").strip()
                            token = p.get("token", "").strip()
                            if not full_url and not url: continue
                        
                            urls_to_try = []
                            if full_url:
                                urls_to_try.append(full_url)
                            else:
                                if "{token}" in url or "{key}" in url:
                                    urls_to_try.append(url.replace("{token}", token).replace("{key}", token))
                                elif "token=" in url or "key=" in url:
                                    urls_to_try.append(url)
                                else:
                                    sep = '&' if '?' in url else '?'
                                    urls_to_try.append(f"{url}{sep}token={token}")
                                    urls_to_try.append(f"{url}{sep}key={token}&start=0")
                                    urls_to_try.append(f"{url}{sep}key={token}")
                            
                            parsed_data = []
                            # 🌟 Browser Bypass (403 Forbidden Fix)
                            headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'}
                            for try_url in urls_to_try:
                                try:
                                    res = requests.get(try_url, headers=headers, timeout=10)
                                    parsed_data = parse_panel_response(res.text, p)
                                    if parsed_data:
                                        if not full_url and try_url != url and token:
                                            p["api_url"] = try_url.replace(token, "{token}")
                                            save_db()
                                        break
                                except: continue
                            if not parsed_data: continue
                        else:
                            continue
                    
                        if p.get("type") != "Auto Captcha Panel":
                            limit = p.get("records", 0)
                            if limit > 0: parsed_data = parsed_data[:limit]
                        
                        for item in parsed_data:
                            num = item["number"]
                            otp = item["otp"]
                            msg_text = item["message"]
                            unique_id = f"{num}_{otp}"
                        
                            if claim_otp(unique_id, num, otp, "panel"):
                                 
                                char, iso = get_flag_and_code(num)
                                app_full_name, prem_app_html = get_service_info_html(p.get("name", "Panel"), msg_text)
                                current_time = time.time()
                            
                                recent_traffic = [t for t in recent_traffic if current_time - t.get("time", 0) <= 3600]
                                recent_traffic.append({
                                    "service": app_full_name,
                                    "iso": iso,
                                    "flag": char,
                                    "number": num,
                                    "time": current_time
                                })
                                # Save locally to avoid unnecessary Firestore writes.
                                save_local_db()
                                 
                                display_num = f"+{num}" if not str(num).startswith("+") else str(num)
                                masked = mask_number(display_num)
                                lang = detect_language(msg_text)
                            
                                lang_name = LANG_MAP.get(lang, "English") if 'LANG_MAP' in globals() else lang.replace("#", "")
                                display_msg = build_otp_message(display_num, otp, msg_text, app_full_name, prem_app_html, masked=True)
                            
                                for fw in bot_settings.get("fw_groups", []):
                                    fw_dispatch(fw, display_msg, otp, display_num, app_full_name)
                            
                                owners = []
                                clean_api_num = str(num).replace("+", "").replace(" ", "").replace("-", "").strip()
                            
                                # Find owners directly from active sessions.
                                # Assigned numbers are removed from local stock.
                                for uid, session_data in user_active_sessions.items():
                                    for act_num in session_data.get("nums", []):
                                        act_clean = str(act_num).replace("+", "").replace(" ", "").replace("-", "").strip()
                                        if act_clean == clean_api_num or (len(act_clean) >= 8 and act_clean.endswith(clean_api_num[-8:])) or (len(clean_api_num) >= 8 and clean_api_num.endswith(act_clean[-8:])):
                                            owners.append(uid)
                                            break
                                        
                                # Check StexSMS assignments as a fallback.
                                if not owners:
                                    for stex_n, n_owner in stex_assigned_numbers.items():
                                        clean_stex = str(stex_n).replace("+", "").replace(" ", "").replace("-", "").strip()
                                        if clean_stex == clean_api_num or (len(clean_stex) >= 8 and clean_stex.endswith(clean_api_num[-8:])) or (len(clean_api_num) >= 8 and clean_api_num.endswith(clean_stex[-8:])):
                                            owners.append(n_owner)
                                        
                                owners = list(set(owners)) 
                                for owner_id in owners:
                                    lang_name = LANG_MAP.get(lang, "English") if 'LANG_MAP' in globals() else lang.replace("#", "")
                                    deliver_inbox_otp(owner_id, display_num, otp, msg_text, app_full_name, prem_app_html)
                except Exception as exc:
                    logger.error('Panel check failed | %s | %s: %s', p.get('name', idx), type(exc).__name__, exc)
        except Exception as e:
            logger.error('Panel monitor error | %s', e)
        time.sleep(5) 

# ==========================================
# Firebase User Management
# ==========================================
# Cache users locally to reduce repeated Firestore reads.
user_cache = {}

def record_received_otp(user_id):
    try:
        add_daily_otp(user_id)
    except Exception as exc:
        logger.error('Daily OTP count failed | %s', exc)
    if not db:
        return
    try:
        record_otp(db, firestore, user_id)
        lb_totals_add(user_id)
        if user_id in user_cache:
            user_cache[user_id]["total_otps"] = user_cache[user_id].get("total_otps", 0) + 1
    except Exception as exc:
        logger.error('OTP count update failed | User: %s | %s', user_id, exc)


def lb_select_ui():
    """First screen after tapping Leaderboard: choose Weekly or Daily (same flow in both designs)."""
    if d2_ui():
        txt = (f"{d2_emo('6267091732861555879', '🏆')} <b>Leaderboard</b>\n\n"
               f"{d2_emo('5413879192267805083', '📅')} <b>Daily</b> - top OTP receivers of today\n"
               f"{d2_emo('5352585194295564660', '🗓')} <b>Weekly</b> - top OTP receivers of this week\n\n"
               "Choose a leaderboard below:")
    else:
        txt = ("━━━━━━━━━━━━━━━\n《 🏆 <b>LEADERBOARD</b> 》\n━━━━━━━━━━━━━━━\n"
               "📅 <b>DAILY</b> — today's top receivers\n🗓 <b>WEEKLY</b> — this week's top receivers\n━━━━━━━━━━━━━━━\n"
               "<i>Choose a leaderboard below.</i>")
    kb = [[{"text": "Daily", "icon_custom_emoji_id": "5413704112220949842", "callback_data": "lbv_d", "style": "success"},
           {"text": "Weekly", "icon_custom_emoji_id": "5451732530048802485", "callback_data": "lbv_w", "style": "primary"}],
          [{"text": "Close", "icon_custom_emoji_id": "6224185666704511761", "callback_data": "close_msg", "style": "danger"}]]
    return render_body_text(txt), {"inline_keyboard": kb}


def build_leaderboard_ui(user_id=None, kind="weekly"):
    label = LB_KINDS[kind]["label"]
    other = "daily" if kind == "weekly" else "weekly"
    if not lb_config(kind)["on"]:
        return f"🏆 <b>{label} Leaderboard</b>\n<i>This leaderboard is currently turned off.</i>", {"inline_keyboard": [
            [{"text": f"{LB_KINDS[other]['label']} Leaderboard", "callback_data": f"lbv_{LB_KINDS[other]['short']}"}],
            [{"text": "Back", "callback_data": "lbv_sel"}, {"text": "Close", "callback_data": "close_msg"}]]}
    try:
        text = leaderboard_text(db, viewer_id=user_id, kind=kind)
    except Exception as exc:
        logger.error('Leaderboard load failed | %s', exc)
        text = "Leaderboard is temporarily unavailable. Please try again later."
    return text, {"inline_keyboard": [
        [{"text": "Refresh", "icon_custom_emoji_id": "5386367538735104399", "callback_data": f"lbv_{LB_KINDS[kind]['short']}", "style": "success"},
         {"text": f"{LB_KINDS[other]['label']} Board", "icon_custom_emoji_id": "5413704112220949842", "callback_data": f"lbv_{LB_KINDS[other]['short']}", "style": "primary"}],
        [{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "lbv_sel", "style": "danger"},
         {"text": "Close", "icon_custom_emoji_id": "6224185666704511761", "callback_data": "close_msg", "style": "danger"}]
    ]}


# Open leaderboard messages refresh themselves every 60 seconds for 10 minutes.
LB_LIVE = {}  # (chat_id, message_id) -> stop time


def lb_register_live(chat_id, message_id, kind="weekly"):
    if not message_id:
        return
    LB_LIVE[(chat_id, message_id)] = (time.time() + 600, kind)
    if len(LB_LIVE) > 500:
        for key in sorted(LB_LIVE, key=lambda k: LB_LIVE[k][0])[:100]:
            LB_LIVE.pop(key, None)


def lb_unregister_live(chat_id, message_id):
    LB_LIVE.pop((chat_id, message_id), None)


def lb_live_tick():
    now_t = time.time()
    for key, (stop, kind) in list(LB_LIVE.items()):
        chat_id, message_id = key
        if now_t > stop:
            LB_LIVE.pop(key, None)
            continue
        try:
            txt, markup = build_leaderboard_ui(chat_id, kind)
            res = edit_message(chat_id, message_id, txt, reply_markup=markup)
            if res and not res.get("ok") and "not modified" not in str(res.get("description", "")):
                LB_LIVE.pop(key, None)  # message deleted / user blocked the bot
        except Exception as exc:
            logger.error('Leaderboard refresh failed | %s', exc)
            LB_LIVE.pop(key, None)
        time.sleep(0.05)


def lb_live_thread():
    while True:
        time.sleep(60)
        try:
            lb_live_tick()
        except Exception as exc:
            logger.error('Leaderboard live thread error | %s', exc)


def get_user(user_id):
    if user_id in user_cache: return user_cache[user_id]
    if not db: return {"user_id": user_id, "balance": 0.0, "total_refers": 0, "total_otps": 0}
    
    doc_ref = db.collection('users').document(str(user_id))
    doc = doc_ref.get()
    if doc.exists: 
        data = doc.to_dict() or {}
        if "user_id" not in data:
            # created earlier only by the name saver: give it the normal profile fields
            base = {"user_id": user_id, "balance": 0.0, "total_refers": 0, "total_otps": 0, "banned": False, "verified": False}
            missing = {k: v for k, v in base.items() if k not in data}
            try: doc_ref.set(missing, merge=True)
            except Exception: pass
            data.update(missing)
        if "total_otps" not in data: data["total_otps"] = 0
        if "banned" not in data: data["banned"] = False
        if "verified" not in data: data["verified"] = False
        user_cache[user_id] = data
        return data
    else:
        new_user = {"user_id": user_id, "balance": 0.0, "total_refers": 0, "total_otps": 0, "banned": False, "verified": False}
        doc_ref.set(new_user)
        user_cache[user_id] = new_user
        return new_user

def update_balance(user_id, amount):
    if user_id in user_cache:
        user_cache[user_id]["balance"] = user_cache[user_id].get("balance", 0.0) + float(amount)
    if not db: return
    try:
        doc_ref = db.collection('users').document(str(user_id))
        # 🌟 No more .get() before update! Saves 1 Read Cost instantly!
        doc_ref.set({"user_id": user_id, "balance": firestore.Increment(float(amount))}, merge=True)
    except: pass

OTP_TARGETS = {"life": "Lifetime OTP", "week": "Weekly board", "day": "Daily board", "all": "All of them"}


def otp_counts_of(uid):
    """Current OTP numbers of one user: lifetime, this weekly period, this daily period."""
    uid = str(uid)
    out = {"life": 0, "week": 0, "day": 0}
    if not db:
        return out
    try:
        out["life"] = int((db.collection('users').document(uid).get().to_dict() or {}).get("total_otps", 0) or 0)
        for key, kind in (("week", "weekly"), ("day", "daily")):
            period = weekly_period(kind=kind)[0]
            out[key] = int((weekly_users(db, period, kind).document(uid).get().to_dict() or {}).get("count", 0) or 0)
    except Exception as exc:
        logger.error('OTP count read failed | User: %s | %s', uid, exc)
    return out


def otp_count_apply(uid, target, mode, amount):
    """Admin tool: mode 'set' / 'add' / 'sub'. Negative results are clamped to 0. Returns the new numbers."""
    uid = str(uid)
    cur = otp_counts_of(uid)
    keys = ["life", "week", "day"] if target == "all" else [target]
    new = {}
    for k in keys:
        base = cur[k]
        val = amount if mode == "set" else (base + amount if mode == "add" else base - amount)
        new[k] = max(0, int(val))
    if db:
        if "life" in new:
            db.collection('users').document(uid).set({'user_id': int(uid), 'total_otps': new["life"]}, merge=True)
        for key, kind in (("week", "weekly"), ("day", "daily")):
            if key in new:
                period = weekly_period(kind=kind)[0]
                weekly_users(db, period, kind).document(uid).set({'count': new[key]}, merge=True)
                with lb_totals_lock:
                    lb_totals[kind]["period"] = None   # totals are re-read on next view
                LB_CACHE[kind]["sig"] = None            # board is rebuilt on next view
    if "life" in new and int(uid) in user_cache:
        user_cache[int(uid)]["total_otps"] = new["life"]
    if "day" in new:
        today = datetime.now(BANGLADESH).strftime("%Y-%m-%d")
        daily = bot_settings.get("daily_otp")
        if not isinstance(daily, dict) or daily.get("day") != today:
            daily = bot_settings["daily_otp"] = {"day": today, "counts": {}}
        daily.setdefault("counts", {})[uid] = new["day"]
        save_db()
    return otp_counts_of(uid)


# ==========================================
# UI Keyboards & Menu Builders
# ==========================================
def get_cancel_kb():
    return {"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "cancel_state", "style": "danger"}]]}

def main_menu(user_id):
    return {"keyboard": menu_layout(is_admin(user_id)), "resize_keyboard": True}


# ==========================================
# Live system status + group access check
# ==========================================
_BOT_ID_CACHE = {}
_SYS_CACHE = {"t": 0.0, "data": None}
SYS_OK = '<tg-emoji emoji-id="6217575613251719126">✅</tg-emoji>'
SYS_BAD = '<tg-emoji emoji-id="6224185666704511761">❌</tg-emoji>'
SYS_WARN = '<tg-emoji emoji-id="6222095018358740369">⚠️</tg-emoji>'


def _bot_id():
    if "id" not in _BOT_ID_CACHE:
        r = api_call("getMe", timeout=8)
        if r and r.get("ok"):
            _BOT_ID_CACHE["id"] = r["result"]["id"]
    return _BOT_ID_CACHE.get("id")


def check_chat_access(ref):
    """Can the bot post in this group/channel? Returns (ok, chat_id, title, note)."""
    ref = str(ref or "").strip()
    if not ref:
        return False, "", "", "No group set"
    r = api_call("getChat", {"chat_id": ref}, timeout=8)
    if not r or not r.get("ok"):
        desc = (r or {}).get("description", "No answer from Telegram")
        if "not found" in str(desc).lower():
            desc += " - add the bot to the group first (a private invite link cannot be used, send @username or the -100... id)"
        return False, ref, "", desc
    chat = r["result"]
    cid = str(chat["id"])
    title = chat.get("title") or chat.get("username") or cid
    bid = _bot_id()
    m = api_call("getChatMember", {"chat_id": cid, "user_id": bid}, timeout=8) if bid else None
    if not m or not m.get("ok"):
        return False, cid, title, "The bot is not a member of this group"
    mem = m["result"]
    st = mem.get("status")
    if st in ("left", "kicked"):
        return False, cid, title, "The bot was removed from this group"
    if chat.get("type") == "channel":
        if st not in ("administrator", "creator"):
            return False, cid, title, "Make the bot an ADMIN of the channel"
        if st == "administrator" and mem.get("can_post_messages") is False:
            return False, cid, title, "Give the bot the 'Post messages' permission"
    if st == "restricted" and mem.get("can_send_messages") is False:
        return False, cid, title, "The bot is muted in this group - make it an ADMIN"
    return True, cid, title, "ok"


def _group_ref_to_save(ref, cid):
    """Public groups keep their readable @username, private ones use the numeric id."""
    return ref if str(ref).startswith("@") else str(cid)


def _sys_collect():
    d = {"sb_mode": "none", "sb_ok": False, "sb_note": "", "sb_ms": 0, "pending": 0, "docs": 0, "otp": [], "w": None}
    if isinstance(db, SupabaseDB):
        d["sb_mode"] = "supabase"
        t0 = time.time()
        try:
            r = db.http.get(db.endpoint, headers=db.headers, params={"select": "id", "limit": 1}, timeout=5)
            d["sb_ms"] = int((time.time() - t0) * 1000)
            if r.status_code < 400:
                d["sb_ok"] = True
            else:
                d["sb_note"] = db._explain(r)[:90]
        except Exception as exc:
            d["sb_note"] = str(exc)[:90]
        try:
            d["pending"] = len(db._pending)
            d["docs"] = db.count()
        except Exception:
            pass
    else:
        d["sb_mode"] = "local"
        d["sb_note"] = "Supabase is not connected (test mode / wrong URL or key)"
    for fw in bot_settings.get("fw_groups", []) or []:
        ok, cid, title, note = check_chat_access(fw.get("chat_id"))
        d["otp"].append((str(fw.get("chat_id")), ok, note))
    d["dch"] = (data_channel_id(), _dch_state["last_ok"], _dch_state["last_err"])
    wg = str(bot_settings.get("w_group") or "").strip()
    if wg:
        ok, cid, title, note = check_chat_access(wg)
        d["w"] = (wg, ok, note)
    return d


def system_status_text(force=False):
    now = time.time()
    if force or not _SYS_CACHE["data"] or now - _SYS_CACHE["t"] > 20:
        try:
            _SYS_CACHE["data"] = _sys_collect()
            _SYS_CACHE["t"] = now
        except Exception as exc:
            logger.error("System status failed | %s", exc)
            if not _SYS_CACHE["data"]:
                return ""
    d = _SYS_CACHE["data"]
    esc = lambda v: html.escape(str(v), quote=False)
    if d["sb_ok"]:
        lines = [f'💎 <b>Supabase</b>  {SYS_OK} <b>CONNECTED</b> <i>({d["sb_ms"]} ms)</i>']
        if d["pending"]:
            lines.append(f'     {SYS_WARN} <i>{d["pending"]} change(s) waiting to save</i>')
    else:
        lines = [f'🔴 <b>Supabase</b>  {SYS_BAD} <b>NOT CONNECTED</b>']
        if d["sb_note"]:
            lines.append(f'     <i>{esc(d["sb_note"])}</i>')
    if d["otp"]:
        good = sum(1 for _, ok, _ in d["otp"] if ok)
        mark = SYS_OK if good == len(d["otp"]) else SYS_BAD
        lines.append(f'📡 <b>OTP Groups</b>  {mark} <b>{good}/{len(d["otp"])}</b> working')
        for ref, ok, note in d["otp"]:
            if not ok:
                lines.append(f'     {SYS_BAD} <code>{esc(ref)}</code> - <i>{esc(note)}</i>')
    else:
        lines.append(f'📡 <b>OTP Groups</b>  {SYS_BAD} <b>none added</b>')
    _ch, _last, _err = d.get("dch", ("", 0, ""))
    if not _ch:
        lines.append(f'🛡 <b>Data Channel</b>  {SYS_BAD} <b>not set</b>')
    elif _last:
        _ago = int(time.time() - _last)
        lines.append(f'🛡 <b>Data Channel</b>  {SYS_OK} <b>backup OK</b> <i>({_ago}s ago)</i>')
    else:
        lines.append(f'🛡 <b>Data Channel</b>  {SYS_WARN} <i>waiting for first backup</i>' + (f' - <i>{esc(_err)}</i>' if _err else ''))
    if d["w"]:
        ref, ok, note = d["w"]
        lines.append(f'💸 <b>Withdraw Group</b>  {SYS_OK if ok else SYS_BAD} <code>{esc(ref)}</code>' + ("" if ok else f' - <i>{esc(note)}</i>'))
    else:
        lines.append(f'💸 <b>Withdraw Group</b>  {SYS_BAD} <b>not set</b>')
    return "\n".join(lines)


def get_admin_text():
    users_count = len(all_known_users) # 🌟 Zero Cost User Count!
    total_files = len(number_batches)
    available_nums = sum(len(b["numbers"]) for b in number_batches.values())

    sys_block = system_status_text()
    txt = f"""{sys_block}
{DIVIDER}
{PEM['gear']} <b>ADMIN WORKSPACE</b>
<i>Manage your number &amp; OTP service</i>
{DIVIDER}

{PEM['user']} <b>Audience</b>
Users  <b>{users_count}</b>

{PEM['file']} <b>Number inventory</b>
Files  <b>{total_files}</b>
Uploaded  <b>{total_uploaded_stats}</b>
Assigned  <b>{total_assigned_stats}</b>
Available  <b>{available_nums}</b>

{DIVIDER}
<i>Choose a tool below to manage your service.</i>
"""
    return render_body_text(txt)

# ==========================================
# Admin tools: Mask Text, Country Layout, All User Info, Test OTP
# ==========================================
CL_PER_PAGE_OPTIONS = [0, 6, 8, 10, 12, 15]


def get_country_layout():
    try: cols = int(bot_settings.get("country_cols", 2))
    except Exception: cols = 2
    if cols not in (1, 2, 3): cols = 2
    try: per_page = int(bot_settings.get("country_per_page", 0))
    except Exception: per_page = 0
    if per_page != 0: per_page = max(1, min(15, per_page))
    return cols, per_page


def cl_admin_view():
    cols, per_page = get_country_layout()
    txt = render_body_text(
        f"🌍 <b>COUNTRY LAYOUT</b>\n{DIVIDER}\n"
        f"Columns (countries in one row): <b>{cols}</b>\n"
        f"Countries per page: <b>{'All' if not per_page else per_page}</b>\n{DIVIDER}\n"
        f"<i>Users see this after Get Number > service. With a page limit they get Previous / Next buttons.</i>")
    col_row = [{"text": f"{c} Column" + (" (selected)" if c == cols else ""), "callback_data": f"cl_col_{c}", "style": "success" if c == cols else "primary"} for c in (1, 2, 3)]
    pp_rows, row = [], []
    for n in CL_PER_PAGE_OPTIONS:
        row.append({"text": ("All" if n == 0 else str(n)) + (" (selected)" if n == per_page else ""), "callback_data": f"cl_pp_{n}", "style": "success" if n == per_page else "primary"})
        if len(row) == 3:
            pp_rows.append(row)
            row = []
    if row: pp_rows.append(row)
    kb = [[{"text": "Columns", "icon_custom_emoji_id": "6030656587830399914", "callback_data": "ignore", "style": "danger"}], col_row,
          [{"text": "Countries Per Page", "icon_custom_emoji_id": "5336972142066047577", "callback_data": "ignore", "style": "danger"}]] + pp_rows + \
         [[{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "danger"}]]
    return txt, {"inline_keyboard": kb}


def mask_view():
    txt = render_body_text(
        f"🔢 <b>NUMBER MASK</b>\n{DIVIDER}\n"
        f"Hidden numbers in the OTP group show like this:\n\n"
        f"Card: <code>+23762</code><b>{html.escape(get_mask_text('PSADMIN10'), quote=False)}</b><code>1874</code>\n"
        f"Short: <code>880{html.escape(get_mask_text('DXA'), quote=False)}678</code>\n{DIVIDER}\n"
        f"<i>Reset brings back the original marks.</i>")
    return txt, {"inline_keyboard": [
        [{"text": "Change Text", "icon_custom_emoji_id": "5443038326535759644", "callback_data": "mask_set", "style": "success"},
         {"text": "Reset Default", "icon_custom_emoji_id": "5445267414562389170", "callback_data": "mask_reset", "style": "danger"}],
        [{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "danger"}]]}


def export_all_users_info(admin_id):
    status = send_message(admin_id, render_body_text("⏳ <b>Collecting all user info...</b>"))
    status_id = (status.get("result") or {}).get("message_id") if status else None
    info = {}
    if db:
        try:
            for doc in db.collection('users').stream():
                x = doc.to_dict() or {}
                info[str(doc.id)] = {"balance": float(x.get("balance", 0.0) or 0.0), "name": str(x.get("name", "") or "")}
        except Exception as exc:
            logger.error('All user info read failed | %s', exc)
    for uid, data in list(user_cache.items()):
        try: info.setdefault(str(uid), {"name": ""})["balance"] = float(data.get("balance", 0.0) or 0.0)
        except Exception: pass
    for uid in all_known_users:
        info.setdefault(str(uid), {"balance": 0.0, "name": ""})
    ids = sorted((u for u in info if u.lstrip("-").isdigit()), key=int)
    for u in ids:
        if not info[u].get("name"): info[u]["name"] = LEADERBOARD_NAMES.get(u, "")
    missing = [u for u in ids if not info[u]["name"]]
    for n, u in enumerate(missing, 1):
        try:
            chat = api_call("getChat", {"chat_id": int(u)}).get("result") or {}
            info[u]["name"] = ("@" + chat["username"]) if chat.get("username") else (chat.get("first_name") or "")
        except Exception:
            pass
        if status_id and n % 100 == 0:
            edit_message(admin_id, status_id, render_body_text(f"⏳ <b>Fetching names...</b>\n{n} / {len(missing)}"))
        time.sleep(0.04)
    total = sum(info[u]["balance"] for u in ids)
    lines = ["ALL USER INFO", f"Total Users: {len(ids)}", f"Total Balance: {total:.2f} TK",
             f"Generated: {datetime.now(BANGLADESH):%Y-%m-%d %I:%M %p} (Bangladesh time)", "=" * 50, ""]
    for n, u in enumerate(ids, 1):
        lines.append(f"{n}. Chat ID: {u} | Name: {info[u]['name'] or 'Unknown'} | Balance: {info[u]['balance']:.2f} TK")
    send_document(admin_id, "All_Users_Info.txt", "\n".join(lines).encode("utf-8"))
    if status_id:
        edit_message(admin_id, status_id, render_body_text(f"✅ <b>All User Info ready!</b>\nTotal users: {len(ids)}"))


# ==========================================
# Full Backup / Restore (Admin Panel > System > Backup / Restore)
# ==========================================
BACKUP_TYPE = "otp_bot_full_backup"
bk_pending = {}  # chat_id -> backup waiting for "Yes, Restore"


def _bk_encode(v):
    if isinstance(v, datetime):
        return {"__ts__": v.isoformat()}
    if isinstance(v, dict):
        return {str(k): _bk_encode(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, set)):
        return [_bk_encode(x) for x in v]
    if isinstance(v, (str, int, float, bool)) or v is None:
        return v
    return str(v)


def _bk_decode(v):
    if isinstance(v, dict):
        if set(v.keys()) == {"__ts__"}:
            try:
                ts = datetime.fromisoformat(v["__ts__"])
                return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
            except Exception:
                return v["__ts__"]
        return {k: _bk_decode(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_bk_decode(x) for x in v]
    return v


def bk_menu_view():
    txt = render_body_text(
        f"💾 <b>BACKUP / RESTORE</b>\n{DIVIDER}\n"
        "<b>Backup:</b> saves settings, panels, API keys, number files, users, balances, withdrawals and leaderboards into one file.\n"
        "<b>Restore:</b> send that file back and everything returns.\n"
        f"{DIVIDER}\n<i>Keep the file private: it contains API keys and user data.</i>")
    kb = {"inline_keyboard": [
        [{"text": "Backup", "icon_custom_emoji_id": "6026239398650056451", "callback_data": "bk_do", "style": "success"},
         {"text": "Restore", "icon_custom_emoji_id": "5445355530111437729", "callback_data": "bk_restore", "style": "primary"}],
        [{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "danger"}]]}
    return txt, kb


def send_document_caption(chat_id, filename, content, caption=""):
    try:
        r = requests.post(f"{BASE_URL}/sendDocument", data={"chat_id": chat_id, "caption": caption[:1000], "parse_mode": "HTML"},
                          files={"document": (filename, content)}, timeout=120)
        return r.json()
    except Exception as exc:
        return {"ok": False, "description": str(exc)}


def _bk_leaderboards():
    boards = {}
    if db is None:
        return boards
    try:
        if isinstance(db, LocalDB):
            with db.lock:
                for path, docs in db.data.items():
                    if path.startswith("otp_leaderboards/") and path.endswith("/users"):
                        boards[path.split("/")[1]] = deepcopy(docs)
        else:
            for period_ref in db.collection('otp_leaderboards').list_documents():
                boards[period_ref.id] = {d.id: d.to_dict() or {} for d in period_ref.collection('users').stream()}
    except Exception as exc:
        logger.error('Backup leaderboards failed | %s', exc)
    return boards


def create_backup(admin_id):
    status = send_message(admin_id, render_body_text("⏳ <b>Creating backup...</b>"))
    status_id = (status.get("result") or {}).get("message_id") if status else None
    data = {
        "type": BACKUP_TYPE, "version": 1,
        "created": datetime.now(BANGLADESH).strftime("%Y-%m-%d %I:%M %p"),
        "bot_username": str(BOT_USERNAME),
        "local_db": {
            "bot_settings": bot_settings, "number_batches": number_batches, "used_numbers_list": used_numbers_list,
            "total_uploaded_stats": total_uploaded_stats, "total_assigned_stats": total_assigned_stats,
            "recent_traffic": recent_traffic,
            "assigned": {"stex": stex_assigned_numbers, "voltx": voltx_assigned_numbers, "miah": miah_assigned_numbers,
                         "mk": mk_assigned_numbers, "zenex": zenex_assigned_numbers, "mino": mino_assigned_numbers,
                         "zebra": zebra_assigned_numbers, "slv": slv_assigned_numbers, "np": np_assigned_numbers, "arz": arz_assigned_numbers, "tmp": tmp_assigned_numbers, "tx": tx_assigned_numbers, "ivas": ivas_assigned_numbers, "uni": uni_assigned_numbers, "gts": gts_assigned_numbers, "iprn": iprn_assigned_numbers, "ye": ye_assigned_numbers, "nex": nex_assigned_numbers, "shark": shark_assigned_numbers},
            "processed_otps": list(processed_otps)[-20000:],
        },
        "users_list": list(all_known_users),
        "firestore": {"users": {}, "withdrawals": {}, "leaderboards": {}},
    }
    if db:
        for coll in ("users", "withdrawals"):
            try:
                for doc in db.collection(coll).stream():
                    data["firestore"][coll][doc.id] = doc.to_dict() or {}
            except Exception as exc:
                logger.error('Backup %s failed | %s', coll, exc)
        data["firestore"]["leaderboards"] = _bk_leaderboards()
    for uid, ud in list(user_cache.items()):
        if isinstance(ud, dict):
            data["firestore"]["users"][str(uid)] = ud
    content = json.dumps(_bk_encode(data), ensure_ascii=False).encode("utf-8")
    fname = f"Backup_{str(BOT_USERNAME).replace('@', '')}_{datetime.now(BANGLADESH):%Y%m%d_%H%M}.json"
    send_message(admin_id, render_body_text(
        f"📦 <b>Backup created!</b>\n{DIVIDER}\n"
        "1. Download the file below and keep it somewhere safe.\n"
        "2. Do not edit the file.\n"
        "3. To restore: Admin Panel > System > Backup / Restore > Restore, then send the file.\n"
        f"{DIVIDER}\n👥 Users: {len(data['firestore']['users']) or len(data['users_list'])} | 📂 Number files: {len(number_batches)}\n🕒 {data['created']}"))
    res = send_document_caption(admin_id, fname, content, caption="💾 Backup file")
    if status_id:
        delete_message(admin_id, status_id)
    if not res.get("ok"):
        send_message(admin_id, render_body_text(f"❌ Could not send the backup: {html.escape(str(res.get('description', '')))}"))


def restore_backup(admin_id, data):
    global number_batches, used_numbers_list, total_uploaded_stats, total_assigned_stats, recent_traffic
    global stex_assigned_numbers, voltx_assigned_numbers, processed_otps
    status = send_message(admin_id, render_body_text("⏳ <b>Restoring...</b>\nPlease wait and do not stop the bot."))
    status_id = (status.get("result") or {}).get("message_id") if status else None
    try:
        ldb = data.get("local_db", {}) or {}
        for key, val in (ldb.get("bot_settings", {}) or {}).items():
            bot_settings[key] = val
        for m_key, m_val in DEFAULT_CUSTOM_MESSAGES.items():
            bot_settings.setdefault("custom_messages", {}).setdefault(m_key, deepcopy(m_val))
        lb_config(); lb_config("daily")
        if not isinstance(bot_settings.get("btn_design"), dict):
            bot_settings["btn_design"] = {}
        number_batches = ldb.get("number_batches", {}) or {}
        used_numbers_list = ldb.get("used_numbers_list", []) or []
        total_uploaded_stats = ldb.get("total_uploaded_stats", 0) or 0
        total_assigned_stats = ldb.get("total_assigned_stats", 0) or 0
        recent_traffic = ldb.get("recent_traffic", []) or []
        assigned = ldb.get("assigned", {}) or {}
        stex_assigned_numbers = assigned.get("stex", {}) or {}
        voltx_assigned_numbers = assigned.get("voltx", {}) or {}
        for target, key in ((miah_assigned_numbers, "miah"), (mk_assigned_numbers, "mk"), (zenex_assigned_numbers, "zenex"),
                            (mino_assigned_numbers, "mino"), (zebra_assigned_numbers, "zebra"), (slv_assigned_numbers, "slv"), (np_assigned_numbers, "np"), (arz_assigned_numbers, "arz"), (tmp_assigned_numbers, "tmp"), (tx_assigned_numbers, "tx"), (ivas_assigned_numbers, "ivas"), (uni_assigned_numbers, "uni"), (gts_assigned_numbers, "gts"), (iprn_assigned_numbers, "iprn"), (ye_assigned_numbers, "ye"), (nex_assigned_numbers, "nex"), (shark_assigned_numbers, "shark")):
            target.clear()
            target.update(assigned.get(key, {}) or {})
        processed_otps = set(ldb.get("processed_otps", []) or [])
        save_db()
        for uid in data.get("users_list", []) or []:
            all_known_users.add(str(uid))
        fs = data.get("firestore", {}) or {}
        users = fs.get("users", {}) or {}
        all_known_users.update(str(u) for u in users.keys())
        _save_users_list()
        if db:
            for coll in ("users", "withdrawals"):
                items = list((fs.get(coll, {}) or {}).items())
                for i in range(0, len(items), 400):
                    batch = db.batch()
                    for doc_id, doc_data in items[i:i + 400]:
                        batch.set(db.collection(coll).document(str(doc_id)), doc_data)
                    batch.commit()
                    if status_id and coll == "users":
                        edit_message(admin_id, status_id, render_body_text(f"⏳ <b>Restoring users...</b>\n{min(i + 400, len(items))} / {len(items)}"))
            for period, docs in (fs.get("leaderboards", {}) or {}).items():
                for uid, doc_data in (docs or {}).items():
                    weekly_users(db, period).document(str(uid)).set(doc_data)
        user_cache.clear()
        save_db()
        if status_id:
            delete_message(admin_id, status_id)
        send_message(admin_id, render_body_text(
            f"✅ <b>Restore complete!</b>\n{DIVIDER}\n⚙️ Settings: restored\n📂 Number files: {len(number_batches)}\n"
            f"👥 Users: {len(users) or len(data.get('users_list', []))}\n💸 Withdrawals: {len(fs.get('withdrawals', {}) or {})}\n{DIVIDER}\n"
            "<i>Restart the bot once so everything is in sync.</i>"), reply_markup=admin_panel_keyboard())
    except Exception as exc:
        logger.error('Restore failed | %s', exc)
        send_message(admin_id, render_body_text(f"❌ <b>Restore failed:</b> {html.escape(str(exc))}"))


# ==========================================
# Live Support (Normal / Live / Both) and Temp Mail settings
# ==========================================
LS_MSG_MAP = {}   # (admin chat, admin message) -> user id, so admins can swipe-reply
LS_RATE = {}
LS_ACTIVE = {}    # user id -> time of last message
LS_CHAT_BTN = {"text": "Live Chat", "icon_custom_emoji_id": "5443038326535759644", "callback_data": "ls_open", "style": "success"}


def is_live_support():
    return bot_settings.get("support_mode", "normal") == "live"


def ls_enabled():
    return bot_settings.get("support_mode", "normal") in ("live", "both")


def ls_both_mode():
    return bot_settings.get("support_mode", "normal") == "both"


def ls_admin_ids():
    ids = [OWNER_ID]
    for a in bot_settings.get("admins", []):
        try:
            if int(a) not in ids: ids.append(int(a))
        except Exception:
            pass
    return ids


def ls_admin_view():
    mode = bot_settings.get("support_mode", "normal")
    names = {"normal": "NORMAL SUPPORT", "live": "LIVE SUPPORT", "both": "BOTH (Live Chat + Contact Support)"}
    active = len([u for u, t in LS_ACTIVE.items() if time.time() - t < 3600])
    txt = render_body_text(
        f"🎧 <b>SUPPORT SYSTEM</b>\n{DIVIDER}\n"
        f"Mode: <b>{names.get(mode, 'NORMAL SUPPORT')}</b>\nActive chats (last hour): <b>{active}</b>\n{DIVIDER}\n"
        "<b>Normal:</b> users get the Contact Support link.\n"
        "<b>Live:</b> users write inside the bot, every admin is notified and replies from here.\n"
        "<b>Both:</b> users get both buttons.\n"
        f"{DIVIDER}\n<i>To reply: tap Reply under the user's message, or swipe-reply to it.</i>")
    def mode_btn(code, label):
        on = mode == code
        return {"text": label + (" (on)" if on else ""), "callback_data": f"ls_mode_{code}", "style": "success" if on else "primary"}
    kb = [[mode_btn("normal", "Normal"), mode_btn("live", "Live"), mode_btn("both", "Both")],
          [{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "danger"}]]
    return txt, {"inline_keyboard": kb}


def ls_user_open(chat_id):
    user_states[chat_id] = "live_support"
    LS_ACTIVE[str(chat_id)] = time.time()
    send_message(chat_id, render_body_text(
        "🎧 <b>Live Support</b>\n━━━━━━━━━━━━━━━\nWrite your problem here. You can also send photos, voice or files.\nAn admin will reply in this chat."),
        reply_markup={"inline_keyboard": [[{"text": "End Chat", "icon_custom_emoji_id": "6224185666704511761", "callback_data": "ls_uend", "style": "danger"}]]})


def ls_forward_to_admins(msg):
    fr = msg.get("from", {}) or {}
    uid = fr.get("id", msg["chat"]["id"])
    name = html.escape((str(fr.get("first_name", "")) + " " + str(fr.get("last_name", ""))).strip() or "User")
    uname = html.escape(f"@{fr['username']}" if fr.get("username") else "No Username")
    header = f"📩 <b>New Support Message</b>\n👤 <b>{name}</b> | {uname}\n🆔 <code>{uid}</code>"
    LS_ACTIVE[str(uid)] = time.time()
    kb = {"inline_keyboard": [[{"text": "Reply", "icon_custom_emoji_id": "5443038326535759644", "callback_data": f"ls_r_{uid}", "style": "success"},
                               {"text": "End Chat", "icon_custom_emoji_id": "6224185666704511761", "callback_data": f"ls_end_{uid}", "style": "danger"}]]}
    sent_any = False
    for aid in ls_admin_ids():
        try:
            if msg.get("text"):
                res = send_message(aid, f"{header}\n━━━━━━━━━━━━━━━\n💬 {html.escape(msg['text'])}", reply_markup=kb)
            else:
                cap = msg.get("caption", "")
                res = api_call("copyMessage", {"chat_id": aid, "from_chat_id": msg["chat"]["id"], "message_id": msg["message_id"],
                                               "caption": (f"{header}\n━━━━━━━━━━━━━━━\n💬 {html.escape(cap)}" if cap else header)[:1000],
                                               "parse_mode": "HTML", "reply_markup": kb})
                if not res.get("ok"):
                    send_message(aid, header, reply_markup=kb)
                    res = api_call("copyMessage", {"chat_id": aid, "from_chat_id": msg["chat"]["id"], "message_id": msg["message_id"]})
            mid = (res.get("result") or {}).get("message_id") if res else None
            if mid:
                LS_MSG_MAP[(aid, mid)] = uid
                sent_any = True
        except Exception as exc:
            logger.error('Live support forward failed | %s', exc)
    if len(LS_MSG_MAP) > 5000:
        for key in list(LS_MSG_MAP.keys())[:1000]:
            LS_MSG_MAP.pop(key, None)
    return sent_any


def ls_send_reply(admin_id, msg, uid):
    kb = {"inline_keyboard": [[{"text": "Reply to Support", "icon_custom_emoji_id": "5443038326535759644", "callback_data": "ls_open", "style": "success"}]]}
    head = "🎧 <b>Support Reply</b>\n━━━━━━━━━━━━━━━\n"
    if msg.get("text"):
        res = send_message(int(uid), head + html.escape(msg["text"]), reply_markup=kb)
    else:
        cap = msg.get("caption", "")
        res = api_call("copyMessage", {"chat_id": int(uid), "from_chat_id": admin_id, "message_id": msg["message_id"],
                                       "caption": (head + html.escape(cap))[:1000], "parse_mode": "HTML", "reply_markup": kb})
    ok = bool(res and res.get("ok"))
    if ok:
        LS_ACTIVE[str(uid)] = time.time()
        who = html.escape(str((msg.get("from") or {}).get("first_name", "Admin")))
        for aid in ls_admin_ids():
            if aid != admin_id:
                send_message(aid, render_body_text(f"✅ <b>{who}</b> replied to <code>{uid}</code>"))
    return ok


def ls_rate_ok(uid):
    now_t = time.time()
    stamps = [t for t in LS_RATE.get(uid, []) if now_t - t < 60]
    stamps.append(now_t)
    LS_RATE[uid] = stamps
    return len(stamps) <= 10


def get_temp_mail_cfg():
    cfg = bot_settings.get("temp_mail")
    if not isinstance(cfg, dict):
        cfg = bot_settings["temp_mail"] = {"on": True, "api_key": "", "api_url": ""}
    for key, val in (("on", True), ("api_key", ""), ("api_url", "")):
        cfg.setdefault(key, val)
    return cfg


def tm_admin_view():
    cfg = get_temp_mail_cfg()
    key = str(cfg.get("api_key", ""))
    masked = (key[:4] + "••••" + key[-4:]) if len(key) > 8 else ("••••" if key else "Not set")
    on = cfg.get("on", True)
    txt = render_body_text(
        f"📧 <b>TEMP MAIL</b>\n{DIVIDER}\nButton: <b>{'ON' if on else 'OFF'}</b>\nAPI key: <code>{html.escape(masked)}</code>\n"
        f"API URL: {html.escape(cfg.get('api_url') or 'Not set')}\n{DIVIDER}\n"
        "<i>Until an API key is set, users see a short \"not ready yet\" message. Show the Temp Mail button for users from Button Design.</i>")
    kb = [[{"text": f"Temp Mail: {'ON' if on else 'OFF'}", "icon_custom_emoji_id": "6217575613251719126" if on else "6224185666704511761", "callback_data": "tm_toggle", "style": "success" if on else "danger"}],
          [{"text": "Set API Key", "icon_custom_emoji_id": "5353022963132174959", "callback_data": "tm_setkey", "style": "primary"},
           {"text": "Set API URL", "icon_custom_emoji_id": "5271604874419647061", "callback_data": "tm_seturl", "style": "primary"}],
          [{"text": "Delete API Key", "icon_custom_emoji_id": "5445267414562389170", "callback_data": "tm_delkey", "style": "danger"}],
          [{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "danger"}]]
    return txt, {"inline_keyboard": kb}


def tm_user_open(chat_id):
    cfg = get_temp_mail_cfg()
    if not cfg.get("on", True):
        send_message(chat_id, render_body_text("📧 <b>Temp Mail</b>\n\n❌ This service is turned off right now."))
    elif not str(cfg.get("api_key", "")).strip():
        send_message(chat_id, render_body_text("📧 <b>Temp Mail</b>\n\n⚠️ This service is not ready yet. Please check back later."))
    else:
        send_message(chat_id, render_body_text("📧 <b>Temp Mail</b>\n\n⏳ Temp Mail is coming soon. Please check back later!"))


# ==========================================
# Design 2 (new user panel look) + My Profile + daily OTP count
# ==========================================
D2_DEV_URL = "http://t.me/psadmin10"
D2_METHOD_ICONS = {"bkash": ("6084377871265041519", "💗"), "nagad": ("6082388335039351641", "🟠"),
                   "rocket": ("6084843995475742197", "🟣"), "binance": ("6087120955207851591", "🟡")}


def active_design():
    v = str(bot_settings.get("ui_design", 1))
    return int(v) if v.isdigit() and 2 <= int(v) <= DESIGN_COUNT else 1


def d2_ui():
    """Designs 2 to 6 share the same screens (start text, live feed, profile, balance ...)."""
    return active_design() != 1


def d2_emo(eid, char="⭐"):
    return f'<tg-emoji emoji-id="{eid}">{char}</tg-emoji>'


def twofa_prompt_text(error=False):
    """2FA key prompt, in the theme of the active design."""
    if d2_ui():
        t = f"{d2_emo('5197288647275071607', '🔑')} <b>2FA Online</b>\n\nSend your 2FA secret key and I will generate the code for you."
        if error:
            t += "\n\n❌ <b>Invalid secret key. Please try again.</b>"
        return t
    t = ("━━━━━━━━━━━━━━━\n《 🔐 <b>2FA ONLINE</b> 》\n━━━━━━━━━━━━━━━\n"
         "📝 Send your <b>2FA Secret Key</b> to get the code:\n━━━━━━━━━━━━━━━")
    if error:
        t += "\n❌ <b>Invalid Secret Key! Try again.</b>\n━━━━━━━━━━━━━━━"
    return t


def twofa_result_text(code, remaining):
    if d2_ui():
        return (f"{d2_emo('5197288647275071607', '🔑')} <b>2FA Code</b>\n\n"
                f"{d2_emo('5353022963132174959', '🔐')} <b>Code:</b> <code>{code}</code>\n"
                f"{d2_emo('5386367538735104399', '⏳')} <b>Expires in:</b> {remaining}s")
    return (f"━━━━━━━━━━━━━━━\n《 🔐 <b>2FA CODE</b> 》\n━━━━━━━━━━━━━━━\n"
            f"🔐 <b>CODE:</b> <code>{code}</code>\n━━━━━━━━━━━━━━━\n"
            f"🕓 <b>EXPIRES IN:</b> {remaining}s\n━━━━━━━━━━━━━━━")


# ==========================================
# 2FA (TOTP) helpers: tolerant key reader, correct clock, result card
# ==========================================
import base64
from urllib.parse import urlparse, parse_qs
from email.utils import parsedate_to_datetime

_TWOFA_PARAMS = {}
_TWOFA_CLOCK = {"offset": 0.0, "checked": 0.0}
_TWOFA_DIGESTS = {"SHA1": hashlib.sha1, "SHA256": hashlib.sha256, "SHA512": hashlib.sha512}


def twofa_parse_key(raw):
    """Read a 2FA secret typed in any style (lower case, spaces, dashes, 'secret=...') or an otpauth:// link.
    Returns (secret, digits, period, digest). Raises ValueError when the key is not valid."""
    text = str(raw or "").strip()
    digits, period, digest = 6, 30, "SHA1"
    if text.lower().startswith("otpauth://"):
        query = parse_qs(urlparse(text).query)
        text = (query.get("secret") or [""])[0]
        try:
            digits = int((query.get("digits") or ["6"])[0])
            period = int((query.get("period") or ["30"])[0])
        except ValueError:
            digits, period = 6, 30
        digest = (query.get("algorithm") or ["SHA1"])[0].upper().replace("-", "")
    else:
        found = re.search(r"secret\s*[:=]\s*(\S.*)", text, re.I)
        if found:
            text = found.group(1)
    secret = re.sub(r"[\s\-_=\"'`\u200b\u200c\u200d\u2060\ufeff\u00a0]", "", text).upper()
    if len(secret) < 8 or not re.fullmatch(r"[A-Z2-7]+", secret):
        raise ValueError("invalid 2FA secret")
    base64.b32decode(secret + "=" * (-len(secret) % 8))  # raises ValueError on a bad length
    if digits not in (6, 7, 8): digits = 6
    if not 1 <= period <= 300: period = 30
    if digest not in _TWOFA_DIGESTS: digest = "SHA1"
    return secret, digits, period, digest


def twofa_time():
    """Unix time corrected with Telegram's clock (checked every 10 minutes), so a wrong server clock cannot give wrong codes."""
    now = time.time()
    if now - _TWOFA_CLOCK["checked"] > 600:
        _TWOFA_CLOCK["checked"] = now
        try:
            res = tg_session.get(f"{BASE_URL}/getMe", timeout=5)
            skew = parsedate_to_datetime(res.headers["Date"]).timestamp() - time.time()
            _TWOFA_CLOCK["offset"] = skew if abs(skew) > 2 else 0.0
        except Exception:
            pass
    return time.time() + _TWOFA_CLOCK["offset"]


import hmac, struct
_TWOFA_REFS = {}


def twofa_menu_fix(text):
    """The 2FA menu button must always open the key prompt, whatever the label style (2FA Online / 2fa online / with emoji)."""
    flat = re.sub(r"[^a-z0-9]", "", str(text or "").lower())
    return "2FA ONLINE" if flat == "2faonline" else text


def twofa_make_code(secret, digits=6, period=30, digest="SHA1", now=None):
    """Standard TOTP (RFC 6238) computed directly, so a code is always produced for a valid key."""
    key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    counter = int((time.time() if now is None else now) // period)
    mac = hmac.new(key, struct.pack(">Q", counter), _TWOFA_DIGESTS.get(digest, hashlib.sha1)).digest()
    offset = mac[-1] & 0x0F
    value = (struct.unpack(">I", mac[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(value).zfill(digits)


def twofa_ref_data(secret):
    """Telegram allows only 64 bytes in callback_data: long secrets are kept in a short reference."""
    if len(secret) <= 50:
        return f"ref_2fa_{secret}"
    ref = hashlib.md5(secret.encode()).hexdigest()[:16]
    if len(_TWOFA_REFS) > 500: _TWOFA_REFS.clear()
    _TWOFA_REFS[ref] = secret
    return f"ref_2fa_#{ref}"


def twofa_result_view(secret, digits=6, period=30, digest="SHA1"):
    """Build the 2FA code card and its buttons. Returns (text, reply_markup)."""
    secret = re.sub(r"[^A-Za-z2-7]", "", str(secret)).upper()
    now = int(twofa_time())
    code = twofa_make_code(secret, digits, period, digest, now)
    remaining = period - now % period
    if len(_TWOFA_PARAMS) > 500: _TWOFA_PARAMS.clear()
    _TWOFA_PARAMS[secret] = (digits, period, digest)
    kb = [[{"text": f"Click to copy {code}", "icon_custom_emoji_id": "5353022963132174959", "copy_text": {"text": code}, "style": "success"}],
          [{"text": "Refresh", "icon_custom_emoji_id": "5386367538735104399", "callback_data": twofa_ref_data(secret), "style": "primary"},
           {"text": "New Code", "icon_custom_emoji_id": "5325547803936572038", "callback_data": "gen_2fa", "style": "danger"}],
          [{"text": "Close", "icon_custom_emoji_id": "6224185666704511761", "callback_data": "close_msg", "style": "danger"}]]
    return twofa_result_text(code, remaining), {"inline_keyboard": kb}


def tg_edit_ok(res):
    """True when Telegram accepted an edit (or said the text was already the same)."""
    return bool(res) and (res.get("ok") or "not modified" in str(res.get("description", "")))


def d2_start_text(first_name):
    return (f"<b>Welcome! {html.escape(str(first_name))}</b> {d2_emo('6179122444633116924', '🤠')}\n"
            f"We're glad to have you here - enjoy your time with us!")


def get_number_header_text(c_msg):
    """Text above the service list (Design 2 has its own header)."""
    if d2_ui():
        return f"{d2_emo('6267056707403257333', '⭐')} <b>Select Your Service?</b>"
    return c_msg.get("text", f"{PEM['pin']} Select Service")


def add_daily_otp(user_id):
    """Count today's OTPs per user (Bangladesh day) for the Profile screen."""
    today = datetime.now(BANGLADESH).strftime("%Y-%m-%d")
    daily = bot_settings.get("daily_otp")
    if not isinstance(daily, dict) or daily.get("day") != today:
        daily = bot_settings["daily_otp"] = {"day": today, "counts": {}}
    counts = daily.setdefault("counts", {})
    counts[str(user_id)] = counts.get(str(user_id), 0) + 1


def daily_otp_of(user_id):
    daily = bot_settings.get("daily_otp")
    if not isinstance(daily, dict) or daily.get("day") != datetime.now(BANGLADESH).strftime("%Y-%m-%d"):
        return 0
    return int((daily.get("counts") or {}).get(str(user_id), 0))


def d2_country_flag_html(c_name):
    c = re.sub(r'\s+\d+$', '', str(c_name)).strip().upper()
    for code, fdata in bot_settings.get("premium_flags", {}).items():
        iso = str(fdata.get("iso", "")).upper()
        name = str(fdata.get("name", "")).upper()
        short = name.split(",")[0].split("(")[0].strip()
        if c == iso or c == name or c == short or (len(c) > 3 and (c in name or (short in c and len(short) > 3))):
            return d2_emo(fdata["id"], fdata.get("char", "🌍")) if fdata.get("id") else fdata.get("char", "🌍")
    return "🌍"


def d2_live_feed(chat_id):
    """Stock list: only services/countries that had traffic in the last 15 minutes."""
    local_srvs = {b["service"] for b in number_batches.values() if b["numbers"]}
    all_services = local_srvs | set(bot_settings.get("stex_services", {}).keys()) | set(bot_settings.get("voltx_services", {}).keys()) | set(api_all_services())
    now_t = time.time()
    recent = [t for t in list(recent_traffic) if now_t - t.get("time", 0) <= 900]
    iso_names = {}
    def iso_name(iso):
        if iso not in iso_names:
            iso_names[iso] = str(get_flag_info_html(iso, return_full_name=True)).upper().strip()
        return iso_names[iso]
    lines = [f"{d2_emo('6026239398650056451', '📂')} <b>AVAILABLE NUMBER STOCKS</b>"]
    if not all_services:
        lines += ["", "<i>No numbers available right now.</i>"]
    for srv in sorted(all_services):
        local_cnt = {}
        for b in number_batches.values():
            if str(b.get("service", "")).upper() == str(srv).upper():
                valid = [n for n in b.get("numbers", []) if not n.get("to_remove")]
                if valid:
                    key = str(b.get("country", "")).upper().strip()
                    local_cnt[key] = local_cnt.get(key, 0) + len(valid)
        countries = set(local_cnt.keys())
        for key in ("stex_services", "voltx_services"):
            countries |= {str(c).upper().strip() for c in bot_settings.get(key, {}).get(srv, {}).keys()}
        countries |= {str(c).upper().strip() for c in api_countries_for_service(srv)}
        countries = [c for c in countries if c != "XX"]
        srv_u, hits = str(srv).upper().strip(), {}
        for c in countries:
            base = re.sub(r'\s+\d+$', '', c).strip()
            n = 0
            for t in recent:
                tsrv = str(t.get("service", "")).upper().strip()
                if not tsrv or not (tsrv == srv_u or tsrv in srv_u or srv_u in tsrv):
                    continue
                iso = str(t.get("iso", "")).upper()
                if base == iso or base == iso_name(iso):
                    n += 1
            if n > 0:
                hits[c] = n
        countries = sorted((c for c in countries if c in hits), key=lambda c: (-hits[c], c))[:6]
        if not countries:
            continue
        _, prem_app_html = get_service_info_html(srv)
        lines += ["", f"{prem_app_html} <b>{html.escape(str(srv))}</b>"]
        for c in countries:
            stock = str(local_cnt[c]) if local_cnt.get(c) else "Live"
            lines.append(f"• {d2_country_flag_html(c)} {html.escape(str(c).title(), quote=False)} | <b>Stock:</b> {stock}")
    if len(lines) == 1:
        lines += ["", "<i>No live traffic right now. Please check again later.</i>"]
    kb = [[{"text": "Leaderboard", "icon_custom_emoji_id": "6267091732861555879", "callback_data": "d2_lb", "style": "primary"},
           {"text": "Live Traffic", "icon_custom_emoji_id": "5190806721286657692", "callback_data": "d2_traffic", "style": "primary"}]]
    # one message holds at most 100 premium emojis, so a long list is split into several messages
    chunks, cur, cur_emo, cur_len = [], [], 0, 0
    for line in lines:
        rendered = render_body_text(line) if line else ""
        e = len(re.findall(r'<tg-emoji[\s>]', rendered))
        ln = len(re.sub(r'<[^>]+>', '', rendered)) + 1
        if cur and (cur_emo + e > 90 or cur_len + ln > 3500):
            chunks.append("\n".join(cur).strip("\n"))
            cur, cur_emo, cur_len = [], 0, 0
        if not cur and not rendered:
            continue
        cur.append(rendered)
        cur_emo += e
        cur_len += ln
    if cur:
        chunks.append("\n".join(cur).strip("\n"))
    for i, chunk in enumerate(chunks):
        send_message(chat_id, chunk, reply_markup={"inline_keyboard": kb} if i == len(chunks) - 1 else None)


def d2_profile(chat_id, first_name):
    u_data = get_user(chat_id)
    bal = float(u_data.get("balance", 0.0))
    today = daily_otp_of(chat_id)
    ref_link = f"https://t.me/{str(BOT_USERNAME).replace('@', '')}?start={chat_id}"
    ref_reward = fmt_amount(refer_reward_value())
    txt = (
        f"{d2_emo('5940629606540251454', '🥷')} <b>PROFILE DETAILS</b>\n\n"
        f"{d2_emo('6269375366972838934', '📛')} <b>Name:</b> {html.escape(str(first_name))}\n"
        f"{d2_emo('5213403875670765022', '💳')} <b>Uid:</b> <code>{chat_id}</code>\n"
        f"{d2_emo('5814557301196984341', '💵')} <b>Balance:</b> {bal:.2f} ৳\n\n"
        f"{d2_emo('6032678155922181525', '📈')} <b>Your Statistics</b>\n\n"
        f"{d2_emo('5413879192267805083', '📅')} Today's OTP: {today}\n"
        f"{d2_emo('5409048419211682843', '💲')} Today's Earn: {today * float(bot_settings.get('otp_reward', 0.0)):.3f} ৳\n"
        f"🔥 Lifetime OTP: {u_data.get('total_otps', 0)}\n\n"
        f"{d2_emo('6267115986541877538', '🔗')} <b>Your Referral Link:</b>\n{ref_link}\n\n"
        f"{d2_emo('6266887537231402474', '👋')} <i>Share this link with friends! When they join the bot, you will earn {ref_reward} ৳ automatically.</i>")
    send_message(chat_id, render_body_text(txt), reply_markup={"inline_keyboard": [[{"text": "Refer History", "icon_custom_emoji_id": "6239757001916684461", "callback_data": "d2_refhist", "style": "primary"}]]})


def d2_balance(chat_id):
    bal = float(get_user(chat_id).get("balance", 0.0))
    min_w = bot_settings.get("min_withdraw", 30.0)
    lines = ""
    for method in bot_settings.get("w_methods", []):
        name = str(method).strip()
        icon = d2_emo("5190899075968441286", "💳")
        low = name.lower()
        for key, (eid, char) in D2_METHOD_ICONS.items():
            if key in low:
                icon = d2_emo(eid, char)
                break
        lines += f"{icon} <b>{html.escape(name)}</b> : {min_w} ৳\n"
    txt = (f"{d2_emo('6267068789146260253', '💰')} <b>Balance</b>\n\n💳 <b>Current Balance:</b> {bal:.2f} ৳\n"
           f"📉 <b>Minimum withdraw</b> {d2_emo('6278237112865133660', '⤵️')}\n{lines}\nChoose a withdrawal method below:")
    kb = [[{"text": "Withdraw", "icon_custom_emoji_id": "5190576863226933563", "callback_data": "show_withdraw_methods", "style": "primary"},
           {"text": "Status", "icon_custom_emoji_id": "5353032893096567467", "callback_data": "d2_wstatus", "style": "success"}]]
    send_message(chat_id, render_body_text(txt), reply_markup={"inline_keyboard": kb})


def d2_support(chat_id):
    txt = "Welcome To Support 🤝\nWe're here to help you - feel free to ask anything!\nFor OTP problems, please message Support."
    kb = []
    sup_link = bot_settings.get("support_link", "")
    if sup_link:
        kb.append([{"text": "Contact Support", "icon_custom_emoji_id": "6039398100408209720", "url": sup_link, "style": "primary"}])
    kb.append([{"text": "Bot Developer", "icon_custom_emoji_id": "5971831809506282660", "url": bot_settings.get("dev_url") or D2_DEV_URL, "style": "primary"}])
    if ls_both_mode():
        kb.insert(0, [dict(LS_CHAT_BTN)])
    kb.append([{"text": "Close", "icon_custom_emoji_id": "6224185666704511761", "callback_data": "close_msg", "style": "danger"}])
    send_message(chat_id, render_body_text(txt), reply_markup={"inline_keyboard": kb})


def d2_withdraw_status(chat_id):
    rows = []
    for rid, r in list(pending_withdrawals.items()):
        if str(r.get("user_id")) == str(chat_id):
            rows.append({"id": rid, "amount": r.get("amount", 0), "method": r.get("method", ""), "status": "pending", "ts": 9e18})
    if db:
        try:
            for doc in db.collection('withdrawals').where("user_id", "==", str(chat_id)).limit(30).stream():
                x = doc.to_dict() or {}
                if any(r["id"] == doc.id for r in rows): continue
                try: ts = x.get("timestamp").timestamp()
                except Exception: ts = 0
                rows.append({"id": doc.id, "amount": x.get("amount", 0), "method": x.get("method", ""), "status": str(x.get("status", "pending")).lower(), "ts": ts})
        except Exception as exc:
            logger.error('Withdraw status failed | %s', exc)
    rows.sort(key=lambda r: r["ts"], reverse=True)
    txt = f"{PEM['graph']} <b>Withdrawal Status</b>\n━━━━━━━━━━━━━━━\n"
    if not rows:
        txt += "<i>No withdrawal requests yet.</i>"
    for r in rows[:10]:
        icon = PEM['ok'] if r["status"] in ("approved", "success") else PEM['no'] if r["status"] == "rejected" else "⏳"
        txt += f"{icon} <b>{r['amount']} ৳</b> | {html.escape(str(r['method']))} | <code>{r['id']}</code>\n"
    send_message(chat_id, render_body_text(txt), reply_markup={"inline_keyboard": [[{"text": "Close", "icon_custom_emoji_id": "6224185666704511761", "callback_data": "close_msg", "style": "danger"}]]})


def d1_profile_view(chat_id):
    """Design 1 'My Profile' screen."""
    u_data = get_user(chat_id)
    bal = float(u_data.get("balance", 0.0))
    txt = (f'<tg-emoji emoji-id="5244725650526329029">👤</tg-emoji> <b>My Profile</b>\n━━━━━━━━━━━━━━━\n'
           f'<blockquote><tg-emoji emoji-id="5978776771623914876">⭐</tg-emoji> <b>User ID:</b> <code>{chat_id}</code>\n'
           f'<tg-emoji emoji-id="6206344711859345194">📅</tg-emoji> <b>Today\'s OTPs:</b> <code>{daily_otp_of(chat_id)}</code>\n'
           f'🔥 <b>Total OTPs:</b> <code>{u_data.get("total_otps", 0)}</code>\n'
           f'<tg-emoji emoji-id="6206155797722830770">💲</tg-emoji> <b>Earn Per OTP :</b> <code>{bot_settings.get("otp_reward", 0.0)} TK</code>\n'
           f'<tg-emoji emoji-id="5327864135633886155">💳</tg-emoji> <b>Balance:</b> <code>{bal:.2f} TK</code></blockquote>')
    send_message(chat_id, render_body_text(txt), reply_markup={"inline_keyboard": [
        [{"text": "Withdraw", "icon_custom_emoji_id": "5190576863226933563", "callback_data": "show_withdraw_methods", "style": "primary"}]]})


def d2_broadcast_menu(admin_id):
    ok = fail = 0
    txt = render_body_text("🔄 <b>Menu updated!</b>\nPlease use the new menu below.")
    for uid in list(all_known_users):
        try:
            res = send_message(int(uid), txt, reply_markup=main_menu(int(uid)))
            if res and res.get("ok"): ok += 1
            else: fail += 1
        except Exception:
            fail += 1
        time.sleep(0.035)
    send_message(admin_id, render_body_text(f"✅ <b>New menu sent!</b>\n✅ Success: {ok}\n❌ Failed: {fail}"))


# ==========================================
# Inbox OTP message (what the number owner receives): one card + one copy button
# ==========================================
def inbox_country_info(display_num):
    """(flag html, country name, ISO code) of a number, for the inbox card."""
    raw = str(display_num)
    country = get_flag_info_html(raw, return_full_name=True)
    _, iso, _ = get_flag_info_from_num(raw)
    if country == raw:
        _, country, _ = get_flag_info_from_num(raw)
    return get_flag_info_html(raw), html.escape(str(country or "Unknown"), quote=False), html.escape(str(iso or "XX"), quote=False)


def support_contact():
    """(url, label) of the current support admin, taken from the Support link in the admin panel."""
    raw = str(bot_settings.get("support_link") or "").strip() or "t.me/psadmin10"
    handle = re.sub(r"^(?:https?://)?(?:www\.)?t(?:elegram)?\.me/", "", raw, flags=re.I).strip("/ @")
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,}", handle):
        return f"https://t.me/{handle}", f"@{handle}"
    url = raw if raw.lower().startswith("http") else "https://" + raw
    return url, "Admin"


def sell_note_frames(app_full_name):
    """The 'account done, contact admin to sell it' note, in growing steps (used for the typing animation)."""
    name = html.escape(str(app_full_name or "Facebook"), quote=False)
    bn = "ফেসবুক" if "facebook" in name.lower() else name
    url, label = support_contact()
    parts = ["<b>কোড এসেছে!</b>", f"<b>{name} Account</b> করে ফেলেছেন?", f"এখন এই {bn} অ্যাকাউন্টটি বিক্রি করতে", "এডমিনের সাথে যোগাযোগ করুন।"]
    icons = ["🔔", "🎉", "💎", "🔥"]
    frames = [f"<blockquote>{icons[i]} " + " ".join(parts[:i + 1]) + "</blockquote>" for i in range(4)]
    frames.append("<blockquote>✅ " + " ".join(parts) + f"\n👉 <a href=\"{url}\">{html.escape(label, quote=False)}</a></blockquote>")
    return frames


def build_inbox_otp_msg(display_num, otp, msg_text, reward, current_bal, prem_app_html, app_full_name, note_html=""):
    """Compact premium inbox card: country + service, number, OTP, reward/balance, then the sell note."""
    flag, country, iso = inbox_country_info(display_num)
    esc = lambda v: html.escape(str(v), quote=False)
    if d2_ui():
        head = f"<tg-emoji emoji-id='6267291337171670780'>✅</tg-emoji> <b>{coco_heading('OTP RECEIVED')}</b>"
    else:
        head = f"<tg-emoji emoji-id='6204104220694550861'>⚡</tg-emoji> <b>{coco_heading('NEW OTP RECEIVED')}</b>"
    _th = bot_theme()
    if _th:
        head = f"{_th['l']} <b>{coco_heading('NEW OTP RECEIVED')}</b> {_th['r']}\n{_th['bar']}"
    money = []
    if reward > 0:
        money.append(f"<tg-emoji emoji-id='5327864135633886155'>💳</tg-emoji> +{reward:g} ৳")
    if not d2_ui():
        money.append(f"<tg-emoji emoji-id='5190899075968441286'>💰</tg-emoji> {float(current_bal):.2f} BDT")
    try:
        _lang = LANG_MAP.get(detect_language(msg_text), "English")
    except Exception:
        _lang = "English"
    _stamp = datetime.now(BANGLADESH).strftime('%I:%M %p')
    _sms = str(msg_text or "")
    _sms = _sms if len(_sms) <= 300 else _sms[:300] + "…"
    text = (
        f"{head}\n"
        f"<blockquote>{flag} <b>Country</b>  ❯  {country} <code>#{iso}</code>\n"
        f"{prem_app_html} <b>Service</b>  ❯  <b>{esc(app_full_name)}</b>\n"
        f"{_th['pn'] if _th else '📞'} <b>Number</b>  ❯  <code>{esc(plus_num(display_num))}</code>\n"
        f"🌐 <b>Language</b>  ❯  {esc(_lang)}\n"
        f"🕒 <b>Time</b>  ❯  {_stamp}</blockquote>\n"
        f"<blockquote>" + (f"{_th['po']} " if _th else "<tg-emoji emoji-id='5197288647275071607'>🛡</tg-emoji> ") + f"<b>CODE</b>  ❯  <code>{esc(otp)}</code></blockquote>"
        + (f"\n<blockquote expandable>💬 <i>{esc(_sms)}</i></blockquote>" if _sms.strip() else "")
    )
    if money:
        text += "\n" + "  ·  ".join(money)
    if note_html:
        text += "\n" + note_html
    return render_body_text(text)


def send_inbox_card(owner_id, display_num, otp, msg_text, reward, balance, prem_app_html, app_full_name):
    """Send the inbox OTP card, then type the sell note in step by step (edit animation). Runs in its own thread."""
    frames = sell_note_frames(app_full_name)
    url, _label = support_contact()
    _digits = re.sub(r"\D", "", str(display_num))
    kb = {"inline_keyboard": [
        [{"text": "+" + _digits, "icon_custom_emoji_id": "6026114299137626957", "copy_text": {"text": _digits}, "style": "primary"}],
        [{"_bid": "otp_copy", "text": f"{otp}", "icon_custom_emoji_id": "5353022963132174959", "copy_text": {"text": otp}, "style": "success"}],
        [{"text": "Contact Admin", "icon_custom_emoji_id": "5420145051336485498", "url": url, "style": "primary"}]], "_keep_style": True}
    def run():
        try:
            res = send_message(owner_id, build_inbox_otp_msg(display_num, otp, msg_text, reward, balance, prem_app_html, app_full_name, frames[0]), reply_markup=kb)
            mid = ((res or {}).get("result") or {}).get("message_id")
            if not mid:
                return
            for frame in frames[1:]:
                time.sleep(0.04)
                edit_message(owner_id, mid, build_inbox_otp_msg(display_num, otp, msg_text, reward, balance, prem_app_html, app_full_name, frame), reply_markup=kb)
        except Exception as exc:
            logger.error("inbox card | %s", exc)
    threading.Thread(target=run, daemon=True).start()


def deliver_inbox_otp(owner_id, display_num, otp, msg_text, app_full_name, prem_app_html):
    """Pay the reward, then send the owner one card with a single copy button (sent in a thread so the listener never waits)."""
    if not otp_is_real(otp, msg_text):
        return  # Timeout / expired is not an OTP: nothing is sent and no reward is paid
    api_info = api_v1_number_info(display_num, owner_id)   # set only for a number the user took through the API
    if api_info is not None:
        if not api_v1_accept_otp(api_info, otp):
            return  # this exact OTP was already handled for this number
    elif not inbox_otp_allowed(display_num):
        return  # this number already got its OTP: no second inbox message and no second reward
    fx_popup(owner_id, "otp", otp)  # surprise animation starts the very first moment, before anything slow
    chosen = chosen_service_for(display_num)
    if chosen:  # the user took this number for e.g. Facebook: show Facebook, whatever words the SMS contains
        app_full_name, prem_app_html = get_service_info_html(chosen)
    number_history_mark([display_num], "used")
    reward = float(bot_settings.get("otp_reward", 0.0))
    if api_info is not None:
        reward = float(api_info.get("rate", reward))   # API numbers pay the range rate shown by /getnum and /ranges
    if reward > 0:
        update_balance(owner_id, reward)
    if api_info is not None:
        api_v1_on_otp(api_info, display_num, otp, msg_text, app_full_name)   # /otp wait, webhook, /success-otp
    balance = float(get_user(owner_id).get("balance", 0.0))
    send_inbox_card(owner_id, display_num, otp, msg_text, reward, balance, prem_app_html, app_full_name)
    record_received_otp(owner_id)


# ==========================================
# Control Center + one-click Design Presets (admin)
# A preset sets: menu layout (ui_design), OTP format, country columns and the button colour scheme.
# Custom button names / emojis / positions made in Button Design are kept.
# ==========================================
DESIGN_PRESETS = {
    "default": {"name": "Default",  "ui": 1, "otp": "premium", "cols": 2, "style": None},
    "ocean":   {"name": "Ocean",    "ui": 1, "otp": "premium", "cols": 2, "style": ("primary",)},
    "emerald": {"name": "Emerald",  "ui": 2, "otp": "premium", "cols": 2, "style": ("success",)},
    "minimal": {"name": "Minimal",  "ui": 1, "otp": "normal",  "cols": 1, "style": ("none",)},
    "sunset":  {"name": "Sunset",   "ui": 2, "otp": "table",   "cols": 2, "style": ("success", "danger")},
    "royal":   {"name": "Royal",    "ui": 2, "otp": "fuskar",  "cols": 3, "style": ("primary", "success")},
    "premium": {"name": "Premium",  "ui": 3, "otp": "premium", "cols": 2, "style": None},
    "gold":    {"name": "Royal Gold", "ui": 4, "otp": "premium", "cols": 2, "style": None},
    "neon":    {"name": "Neon Rocket", "ui": 5, "otp": "premium", "cols": 2, "style": None},
    "star":    {"name": "Star Elite", "ui": 6, "otp": "premium", "cols": 2, "style": None},
    "classic": {"name": "Classic Blue", "ui": 7, "otp": "premium", "cols": 2, "style": None},
}


def design_preset_apply(key):
    p = DESIGN_PRESETS[key]
    bot_settings["ui_design"] = p["ui"]
    bot_settings["otp_format"] = p["otp"]
    bot_settings["country_cols"] = p["cols"]
    designs = bot_settings.setdefault("btn_design", {})
    for i, (bid, meta) in enumerate(BTN_CATALOG.items()):
        d = designs.get(bid, {})
        if p["style"] is None:
            d.pop("style", None)
        elif meta["group"] in PREMIUM_MENU_GROUPS:
            pass      # the Premium menus keep their own green / blue / red layout
        elif meta.get("style") != "danger":      # Close / Cancel / delete buttons keep their red
            d["style"] = p["style"][i % len(p["style"])]
        if d:
            designs[bid] = d
        else:
            designs.pop(bid, None)
    save_db()


def design_presets_keyboard():
    cur = (str(bot_settings.get("ui_design", 1)), bot_settings.get("otp_format"), bot_settings.get("country_cols"))
    rows, row = [], []
    for key, p in DESIGN_PRESETS.items():
        on = cur == (str(p["ui"]), p["otp"], p["cols"])
        row.append({"text": p["name"] + (" ✓" if on else ""), "callback_data": f"dp_{key}", "style": "success" if on else "primary"})
        if len(row) == 2:
            rows.append(row); row = []
    if row:
        rows.append(row)
    rows.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "ctl_center", "style": "danger"}])
    return {"inline_keyboard": rows}


def design_picker_keyboard(page):
    per = 12
    page = max(0, min(page, (DESIGN_COUNT - 1) // per))
    now, rows, row = active_design(), [], []
    for n in range(page * per + 1, min(DESIGN_COUNT, (page + 1) * per) + 1):
        row.append({"text": f"{n}. {DESIGN_NAMES.get(n, 'Design')}" + (" ✓" if n == now else ""), "callback_data": f"dsg_set_{n}", "style": "success" if n == now else "primary"})
        if len(row) == 2:
            rows.append(row); row = []
    if row:
        rows.append(row)
    nav = []
    if page > 0:
        nav.append({"text": "Previous", "icon_custom_emoji_id": "5217847530439593648", "callback_data": f"dsg_pg_{page - 1}", "style": "primary"})
    if (page + 1) * per < DESIGN_COUNT:
        nav.append({"text": "Next", "icon_custom_emoji_id": "5217665157538270880", "callback_data": f"dsg_pg_{page + 1}", "style": "primary"})
    if nav:
        rows.append(nav)
    rows.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "danger"}])
    return {"inline_keyboard": rows}


def control_center_keyboard():
    def b(t, cb, st="primary"):
        return {"text": t, "callback_data": cb, "style": st}
    return {"inline_keyboard": [
        [b("Bot Control", "dxa_control", "success"), b("Design Presets", "dp_menu", "success")],
        [b("Button Design", "bds_home"), b("Menu Design", "menu_design_list")],
        [b("Bot Themes", "bth_menu", "success")],
        [b("OTP Format", "otpfmt_menu"), b("Country Layout", "cl_menu")],
        [b("Extra Panels", "api_panels", "success"), b("Panel Management", "manage_panels")],
        [b("StexSMS Control", "stex_control"), b("Voltx Control", "voltx_control")],
        [b("Upload Number", "upload_num"), b("Delete files", "delete_files", "danger")],
        [b("Used number", "show_used"), b("Unused number", "show_unused")],
        [b("User Management", "user_management"), b("Broadcast", "broadcast_msg", "success")],
        [b("Force Join", "manage_fj"), b("Admin Management", "manage_admins", "danger")],
        [b("OTP Forward", "fwd_main"), b("OTP Group", "manage_otp_groups")],
        [b("Premium Hub", "ph_main"), b("Premium Emoji", "manage_emojis")],
        [b("Leaderboards", "lb_main"), b("Daily Notice", "daily_notice")],
        [b("Mask Text", "mask_menu"), b("Temp Mail", "tm_menu")],
        [b("Live Support", "ls_menu"), b("Backup / Restore", "bk_menu", "success")],
        [b("All System Settings", "system_settings")],
        [{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "back_to_admin", "style": "danger"}],
    ]}


def admin_panel_keyboard():
    return {"inline_keyboard": [
        [{"text": "Leaderboards", "icon_custom_emoji_id": "5231200819986047254", "callback_data": "lb_main", "style": "success"},
         {"text": "Daily Notice", "icon_custom_emoji_id": "5789428375261023681", "callback_data": "daily_notice", "style": "primary"}],
        [{"text": "Upload Number", "icon_custom_emoji_id": "5445355530111437729", "callback_data": "upload_num", "style": "primary"},
         {"text": "Delete files", "icon_custom_emoji_id": "5445267414562389170", "callback_data": "delete_files", "style": "danger"}],
        [{"text": "Broadcast", "icon_custom_emoji_id": "5789428375261023681", "callback_data": "broadcast_msg", "style": "success"},
         {"text": "System", "icon_custom_emoji_id": "5341715473882955310", "callback_data": "system_settings", "style": "primary"}],
        [{"text": "Used number", "icon_custom_emoji_id": "6217575613251719126", "callback_data": "show_used", "style": "success"},
         {"text": "Unused number", "icon_custom_emoji_id": "6221996895535896347", "callback_data": "show_unused", "style": "success"}],
        [{"text": "OTP Forward (10s)", "icon_custom_emoji_id": "5251203410396458957", "callback_data": "fwd_main", "style": "success"}],
        [{"text": "Premium Hub", "icon_custom_emoji_id": "5231200819986047254", "callback_data": "ph_main", "style": "primary"}],
        [{"text": "Control Center", "icon_custom_emoji_id": "5193100774988617665", "callback_data": "ctl_center", "style": "success"}],
        [{"text": "Refresh Status", "icon_custom_emoji_id": "5465368548702446780", "callback_data": "sys_status_refresh", "style": "primary"}],
        [{"text": "Close", "icon_custom_emoji_id": "6224185666704511761", "callback_data": "close_msg", "style": "danger"}]
    ]}

def system_settings_keyboard():
    return {"inline_keyboard": [
        [{"text": "StexSMS Control", "icon_custom_emoji_id": "5336972142066047577", "callback_data": "stex_control", "style": "success"},
         {"text": "Voltx Control", "icon_custom_emoji_id": "5336972142066047577", "callback_data": "voltx_control", "style": "primary"}],
        [{"text": "Force Join System", "icon_custom_emoji_id": "5271604874419647061", "callback_data": "manage_fj", "style": "primary"},
         {"text": "Admin Management", "icon_custom_emoji_id": "5420145051336485498", "callback_data": "manage_admins", "style": "danger"}],
        [{"text": "OTP Group", "icon_custom_emoji_id": "5251203410396458957", "callback_data": "manage_otp_groups", "style": "danger"},
         {"text": "User Management", "icon_custom_emoji_id": "5193063022226086560", "callback_data": "user_management", "style": "primary"}], 
        [{"text": "Panel Management", "icon_custom_emoji_id": "5336879280578138635", "callback_data": "manage_panels", "style": "danger"},
         {"text": "Extra Panels", "icon_custom_emoji_id": "5336972142066047577", "callback_data": "api_panels", "style": "success"}],
        [{"text": "Bot Control", "icon_custom_emoji_id": "5193100774988617665", "callback_data": "dxa_control", "style": "primary"},
         {"text": "Premium Emoji", "icon_custom_emoji_id": "5325547803936572038", "callback_data": "manage_emojis", "style": "success"}],
        [{"text": "Menu Design", "icon_custom_emoji_id": "5190751148704833975", "callback_data": "menu_design_list", "style": "primary"},
         {"text": "Test", "icon_custom_emoji_id": "5258208871423425369", "callback_data": "test_message_flow", "style": "primary"}], 
        [{"text": "Backup / Restore", "icon_custom_emoji_id": "6026239398650056451", "callback_data": "bk_menu", "style": "success"},
         {"text": "Live Support", "icon_custom_emoji_id": "5420145051336485498", "callback_data": "ls_menu", "style": "primary"}],
        [{"text": "Temp Mail", "icon_custom_emoji_id": "5443038326535759644", "callback_data": "tm_menu", "style": "primary"},
         {"text": f"Switch Design (Now: {active_design()})", "icon_custom_emoji_id": "5190751148704833975", "callback_data": "dsg_pg_0", "style": "success"}],
        [{"text": "Mask Text", "icon_custom_emoji_id": "5391032818111363540", "callback_data": "mask_menu", "style": "primary"},
         {"text": "Country Layout", "icon_custom_emoji_id": "5336972142066047577", "callback_data": "cl_menu", "style": "primary"}],
        [{"text": "All User Info", "icon_custom_emoji_id": "5352861489541714456", "callback_data": "users_export", "style": "success"},
         {"text": "Test OTP", "icon_custom_emoji_id": "5353022963132174959", "callback_data": "test_inbox_otp", "style": "primary"}],
        [{"text": "Button Design", "icon_custom_emoji_id": "5976327845696251345", "callback_data": "bds_home", "style": "success"}],
        [{"text": "API Settings", "icon_custom_emoji_id": "5353022963132174959", "callback_data": "apiv1_adm", "style": "success"},
         {"text": "Data Channel", "icon_custom_emoji_id": "6026239398650056451", "callback_data": "dch_view", "style": "success"}],
        [{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "back_to_admin", "style": "danger"}]
    ]}

def get_user_management_text():
    # 🌟 Fast & Free User Management Stats!
    total = len(all_known_users)
    
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    txt = f"""{PEM['user']} <b>USER MANAGEMENT</b>
{DIVIDER}

Registered users  <b>{total}</b>

Manage balances, access and individual profiles below.

<tg-emoji emoji-id="5336983442125001376">\U0001f553</tg-emoji> Updated: {now_str}"""
    return render_body_text(txt)

def user_management_keyboard():
    return {"inline_keyboard": [
        [{"text": "Manage Balance", "icon_custom_emoji_id": "6221736233970700254", "callback_data": "um_manage_balance", "style": "primary"},
         {"text": "Ban/Unban User", "icon_custom_emoji_id": "5240241223632954241", "callback_data": "um_ban_unban", "style": "danger"}],
        [{"text": "User Profile", "icon_custom_emoji_id": "5352861489541714456", "callback_data": "um_user_profile", "style": "success"},
         {"text": "Manage OTP Count", "icon_custom_emoji_id": "6030656587830399914", "callback_data": "um_otp_count", "style": "primary"}],
        [{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "primary"}]
    ]}

def menu_design_list_keyboard():
    return {"inline_keyboard": [
        [{"text": "Edit /start Menu", "icon_custom_emoji_id": "5395444784611480792", "callback_data": "md_edit_start", "style": "primary"}],
        [{"text": "Edit GET NUMBER", "icon_custom_emoji_id": "6026114299137626957", "callback_data": "md_edit_get_number", "style": "success"},
         {"text": "Edit Search Number", "icon_custom_emoji_id": "6222116634929140568", "callback_data": "md_edit_search_number", "style": "success"}],
        [{"text": "Edit Select Country", "icon_custom_emoji_id": "5336972142066047577", "callback_data": "md_edit_select_country", "style": "primary"}],
        [{"text": "Edit TRAFFIC", "icon_custom_emoji_id": "5231200819986047254", "callback_data": "md_edit_traffic", "style": "primary"},
         {"text": "Edit Refer", "icon_custom_emoji_id": "6230890896632582505", "callback_data": "md_edit_refer", "style": "primary"}],
        [{"text": "Edit WITHDRAWAL", "icon_custom_emoji_id": "5352585194295564660", "callback_data": "md_edit_withdrawal", "style": "danger"},
         {"text": "Edit SUPPORT", "icon_custom_emoji_id": "5420145051336485498", "callback_data": "md_edit_support", "style": "danger"}],
        [{"text": "Reset Defaults", "icon_custom_emoji_id": "5416081784641168838", "callback_data": "md_reset_defaults", "style": "success"}],
        [{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "primary"}]
    ]}

def menu_edit_options_keyboard(menu_key):
    return {"inline_keyboard": [
        [{"text": "Edit Body (Text)", "icon_custom_emoji_id": "5395444784611480792", "callback_data": f"md_text_{menu_key}", "style": "primary"}],
        [{"text": "Edit Inline Buttons", "icon_custom_emoji_id": "5341715473882955310", "callback_data": f"md_btns_{menu_key}", "style": "success"}],
        [{"text": "Back to Menus", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "menu_design_list", "style": "danger"}]
    ]}

def menu_buttons_list_keyboard(menu_key):
    kb = []
    btns = bot_settings["custom_messages"].get(menu_key, {}).get("buttons", [])
    for idx, btn in enumerate(btns):
        kb.append([{"text": f"Del: {btn['text']}", "icon_custom_emoji_id": "6224185666704511761", "callback_data": f"md_delbtn_{menu_key}_{idx}", "style": "danger"}])
    kb.append([{"text": "Add Inline Button", "icon_custom_emoji_id": "5397916757333654639", "callback_data": f"md_addbtn_{menu_key}", "style": "success"}])
    kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"md_edit_{menu_key}", "style": "primary"}])
    return {"inline_keyboard": kb}

def emoji_settings_keyboard():
    return em_home_view()[1]

def fj_settings_keyboard():
    status_text = 'ON' if bot_settings['fj_on'] else 'OFF'
    status_icon = "6217575613251719126" if bot_settings['fj_on'] else "5318840353510408444"
    kb = [[{"text": f"STATUS: {status_text}", "icon_custom_emoji_id": status_icon, "callback_data": "toggle_fj", "style": "primary"}]]
    for idx, ch in enumerate(bot_settings["fj_channels"]):
        kb.append([{"text": f"Delete: {ch}", "icon_custom_emoji_id": "6224185666704511761", "callback_data": f"del_fj_{idx}", "style": "danger"}])
    kb.append([{"text": "Add Channel", "icon_custom_emoji_id": "5397916757333654639", "callback_data": "add_fj", "style": "success"}])
    kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "primary"}])
    return {"inline_keyboard": kb}

def admin_settings_keyboard():
    kb = []
    for idx, adm in enumerate(bot_settings["admins"]):
        text_btn = f"Owner: {adm}" if adm == OWNER_ID else f"Delete: {adm}"
        icon_id = "5231200819986047254" if adm == OWNER_ID else "6224185666704511761"
        cb_data = "ignore" if adm == OWNER_ID else f"del_adm_{idx}"
        kb.append([{"text": text_btn, "icon_custom_emoji_id": icon_id, "callback_data": cb_data, "style": "danger" if adm != OWNER_ID else "primary"}])
    kb.append([{"text": "Add Admin", "icon_custom_emoji_id": "5397916757333654639", "callback_data": "add_adm", "style": "success"}])
    kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "primary"}])
    return {"inline_keyboard": kb}

NUM_USD_RATE = 100.0  # BDT per USD, only for the small "~ [$...]" price hint on the number card
NUM_ICON_FLAG = "5780471598922337683"
NUM_ICON_SERVICE = "5443038326535759644"


def number_country_name(num):
    """Country name of a phone number (for example Cambodia). Never an emoji id."""
    try:
        name = str(get_flag_info_html(str(num), return_full_name=True) or "")
    except Exception:
        name = ""
    if not name or re.sub(r"\D", "", name) == re.sub(r"\D", "", str(num)):
        return "Unknown"
    return name


def number_notice_text(fetched_nums):
    """Admin-editable header shown after a user takes numbers ({country} and {count} are filled in)."""
    tpl = bot_settings.get("sell_msg") or ""
    if not tpl.strip():
        return ""
    name = number_country_name(fetched_nums[0]) if fetched_nums else ""
    return tpl.replace("{country}", html.escape(name, quote=False)).replace("{count}", str(len(fetched_nums)))


def number_price_text():
    """Small reward hint after the country name, e.g.  ┇ ৳0.10 ~ [$0.001]···  (hidden when the OTP reward is 0)."""
    try:
        reward = float(bot_settings.get("otp_reward", 0) or 0)
    except Exception:
        reward = 0.0
    if reward <= 0:
        return ""
    usd = ("%.4f" % (reward / NUM_USD_RATE)).rstrip("0").rstrip(".")
    return " \u2507 \u09f3%.2f ~ [$%s]\u00b7\u00b7\u00b7" % (reward, usd)


def number_service_icon(service, fallback):
    """Premium emoji of the service (Facebook, WhatsApp ...) for the number buttons."""
    if not service:
        return fallback
    up = str(service).upper()
    for app_key, app_data in (bot_settings.get("premium_apps") or {}).items():
        if up == app_key or up in app_key or app_key in up:
            if app_data.get("id"):
                return app_data["id"]
            break
    return NUM_ICON_SERVICE


# ==========================================
# Bot Themes: premium looks for the user-facing number card and OTP inbox card.
# "classic" (default) = the original look, untouched. Admin: Control Center > Bot Themes.
# ==========================================
BOT_THEMES = {
    "royal":   {"name": "Royal Gold",   "title": "NUMBER READY",   "l": "👑", "r": "👑", "bar": "▰▰▰▰▰▰▰▰▰▰▰▰", "num": "👑 <b>{i}</b> ❯ <code>+{n}</code>", "pn": "📞", "po": "💎"},
    "neon":    {"name": "Neon Pulse",   "title": "YOUR NUMBER",    "l": "⚡", "r": "⚡", "bar": "━━━━━━━━━━━━━━", "num": "⚡ <b>{i}</b> ❯ <code>+{n}</code>", "pn": "📱", "po": "🔥"},
    "ocean":   {"name": "Ocean Wave",   "title": "NUMBER READY",   "l": "🌊", "r": "🌊", "bar": "〰️〰️〰️〰️〰️〰️", "num": "🐚 <b>{i}</b> ❯ <code>+{n}</code>", "pn": "📞", "po": "🫧"},
    "galaxy":  {"name": "Galaxy Night", "title": "NUMBER READY",   "l": "🌌", "r": "✨", "bar": "⋆｡°✩━━━━━━━✩°｡⋆", "num": "🪐 <b>{i}</b> ❯ <code>+{n}</code>", "pn": "🛰", "po": "🌠"},
    "fire":    {"name": "Fire Storm",   "title": "HOT NUMBER",     "l": "🔥", "r": "🔥", "bar": "🔥🔥🔥🔥🔥🔥🔥", "num": "🔥 <b>{i}</b> ❯ <code>+{n}</code>", "pn": "📞", "po": "🌋"},
    "emerald": {"name": "Emerald",      "title": "NUMBER READY",   "l": "💎", "r": "💎", "bar": "◈━━━━━━━━━━━◈", "num": "🟢 <b>{i}</b> ❯ <code>+{n}</code>", "pn": "📞", "po": "✅"},
    "sakura":  {"name": "Sakura",       "title": "YOUR NUMBER",    "l": "🌸", "r": "🌸", "bar": "┈┈┈┈┈┈┈┈┈┈┈┈", "num": "🌷 <b>{i}</b> ❯ <code>+{n}</code>", "pn": "📞", "po": "🌺"},
    "cyber":   {"name": "Cyber Grid",   "title": "NUMBER ASSIGNED", "l": "🤖", "r": "🤖", "bar": "▓▒░▓▒░▓▒░▓▒░", "num": "▸ <b>{i}</b> ❯ <code>+{n}</code>", "pn": "📟", "po": "🔑"},
    "minimal": {"name": "Minimal Line", "title": "Number",         "l": "▫️", "r": "▫️", "bar": "· · · · · · · ·", "num": "{i}. <code>+{n}</code>", "pn": "📞", "po": "🔑"},
    "ice":     {"name": "Ice Crystal",  "title": "NUMBER READY",   "l": "❄️", "r": "❄️", "bar": "❄️ ─ ─ ─ ─ ─ ❄️", "num": "🧊 <b>{i}</b> ❯ <code>+{n}</code>", "pn": "📞", "po": "❄️"},
    "candy":   {"name": "Candy Pop",    "title": "YOUR NUMBER",    "l": "🍭", "r": "🍬", "bar": "🎀🎀🎀🎀🎀🎀", "num": "🧁 <b>{i}</b> ❯ <code>+{n}</code>", "pn": "📞", "po": "🍩"},
    "trophy":  {"name": "Champion",     "title": "NUMBER READY",   "l": "🏆", "r": "🏆", "bar": "━━━━ ★ ━━━━", "num": "🥇 <b>{i}</b> ❯ <code>+{n}</code>", "pn": "📞", "po": "🏅"},
}


def bot_theme():
    """The active Bot Theme dict, or None for the original (classic) look."""
    return BOT_THEMES.get(str(bot_settings.get("bot_theme", "classic") or "classic"))


def bot_themes_keyboard():
    cur = str(bot_settings.get("bot_theme", "classic") or "classic")
    items = [("classic", "Classic (original)")] + [(k, v["name"]) for k, v in BOT_THEMES.items()]
    rows, row = [], []
    for key, name in items:
        on = key == cur or (key == "classic" and cur not in BOT_THEMES)
        row.append({"text": name + (" ✓" if on else ""), "callback_data": f"bth_set_{key}", "style": "success" if on else "primary"})
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "ctl_center", "style": "danger"}])
    return {"inline_keyboard": rows}


def bot_theme_preview_text():
    th = bot_theme()
    if not th:
        return "Classic look is active (the original design)."
    return (f"{th['l']} <b>{th['title']}</b> {th['r']}\n{th['bar']}\n" + th["num"].format(i=1, n="8801712345678") +
            "\n" + th["num"].format(i=2, n="8801812345678") + f"\n{th['bar']}")


NUM_SERVICE_HINT = {}      # last 9 digits of a number -> service the user chose when taking it (Facebook, WhatsApp ...)


def _nsh_key(num):
    return re.sub(r"\D", "", str(num or ""))[-9:]


def remember_number_service(nums, service):
    """Remember which service the user picked for these numbers, so the inbox OTP card shows THAT service."""
    svc = str(service or "").strip()
    if not svc or svc.upper().startswith("ANY"):
        return
    for n in nums or []:
        key = _nsh_key(n)
        if key:
            NUM_SERVICE_HINT[key] = svc
    if len(NUM_SERVICE_HINT) > 30000:
        for old_key in list(NUM_SERVICE_HINT)[:10000]:
            NUM_SERVICE_HINT.pop(old_key, None)


def chosen_service_for(num):
    return NUM_SERVICE_HINT.get(_nsh_key(num))


def number_card_view(fetched_nums, service=None, change_cb="", country_cb=None, custom_key="get_number"):
    """Number card used by Get Number, Change Number and Search Number. Returns (text, keyboard rows).
    Text: bold header, flag + country + reward, copy hint, numbered list.
    Buttons: numbers (2 per row) | Change Number + OTP Group | Change Country + Support | FB group | Clear."""
    remember_number_service(fetched_nums, service)
    first = str(fetched_nums[0]) if fetched_nums else ""
    lines = []
    _th = bot_theme()
    if _th:
        lines.append(f"{_th['l']} <b>{_th['title']}</b> {_th['r']}")
        lines.append(_th["bar"])
    notice = number_notice_text(fetched_nums).strip()
    if notice:
        head, _, rest = notice.partition("\n")
        block = "<b>" + head.strip() + "</b>"
        if rest.strip():
            block += "\n" + rest.strip()
        lines.append(block)
        lines.append("")
    flag_html = get_flag_info_html(first) if first else ""
    country = html.escape(number_country_name(first), quote=False)
    lines.append((str(flag_html) + " " + country + number_price_text()).strip())
    lines.append("<blockquote>নিচের বাটনে ক্লিক করে নাম্বার কপি করুন</blockquote>")

    kb, pair = [], []
    for idx, num in enumerate(fetched_nums, 1):
        digits = re.sub(r"\D", "", str(num)) or str(num)
        lines.append(_th["num"].format(i=idx, n=digits) if _th else str(idx) + ". +" + digits)
        _, _, flag_id = get_flag_info_from_num(str(num))
        icon = number_service_icon(service, flag_id or NUM_ICON_FLAG) if service else (flag_id or NUM_ICON_FLAG)
        pair.append({"_bid": "number_copy", "text": "+" + digits, "icon_custom_emoji_id": icon,
                     "copy_text": {"text": digits}, "style": "primary"})
        if len(pair) == 2:
            kb.append(pair)
            pair = []
    if pair:
        kb.append(pair)

    kb.append([
        {"_bid": "change_number", "text": "Change Number", "icon_custom_emoji_id": "5465368548702446780",
         "callback_data": change_cb, "style": "success", "_c": True},
        {"_bid": "otp_group", "text": "OTP Group", "icon_custom_emoji_id": "5251203410396458957",
         "url": bot_settings.get("otp_link") or "https://t.me/alaminanytime007otp", "style": "success", "_c": True},
    ])

    row = []
    if country_cb:
        row.append({"_bid": "change_country", "text": "Change Country", "icon_custom_emoji_id": "5305517382138112561",
                    "callback_data": country_cb, "style": "primary"})
    sup = bot_settings.get("support_link", "")
    if sup:
        row.append({"text": "Support", "icon_custom_emoji_id": "5420145051336485498", "url": sup, "style": "primary"})
    if row:
        kb.append(row)
    grp = bot_settings.get("sell_group_link", "")
    if grp:
        kb.append([{"text": "Messenger Fb Id Buy Sell Group", "icon_custom_emoji_id": "5251203410396458957",
                    "url": grp, "style": "success", "_c": True}])

    for c_b in bot_settings["custom_messages"].get(custom_key, {}).get("buttons", []):
        b_copy = c_b.copy()
        if "style" not in b_copy:
            b_copy["style"] = "primary"
        kb.append([b_copy])

    kb.append([{"_bid": "number_clear", "text": "Clear", "icon_custom_emoji_id": "6224185666704511761",
                "callback_data": "close_msg", "style": "danger", "_c": True}])
    if _th:
        lines.append(_th["bar"])
    return render_body_text("\n".join(lines)), kb


def otp_mgmt_text(note="Manage settings below:"):
    """Header of the OTP Group management screen; also shows the current OTP button link."""
    link = html.escape(str(bot_settings.get("otp_link", "")), quote=False)
    return "🛡 <b>OTP GROUP MANAGEMENT</b>\n" + note + "\n\n🔗 OTP Button Link:\n<code>" + link + "</code>"

def number_extra_rows():
    """Support + Messenger FB ID buy/sell group buttons (links editable from admin panel)."""
    rows = []
    sup = bot_settings.get("support_link", "")
    if sup:
        rows.append({"text": "Support", "icon_custom_emoji_id": "5420145051336485498", "url": sup, "style": "primary"})
    grp = bot_settings.get("sell_group_link", "")
    if grp:
        rows.append({"text": "Messenger Fb Id Buy Sell Group", "icon_custom_emoji_id": "5251203410396458957", "url": grp, "style": "success"})
    return [[r] for r in rows]

def otp_groups_list_keyboard():
    kb = [[{"text": "Edit OTP Button Link", "icon_custom_emoji_id": "5271604874419647061", "callback_data": "edit_otp_link", "style": "primary"}],
          [{"text": "Edit Channel Button Link", "icon_custom_emoji_id": "5352629724516458059", "callback_data": "edit_channel_link", "style": "primary"}],
          [{"text": "Edit Number Message", "icon_custom_emoji_id": "5443038326535759644", "callback_data": "edit_sell_msg", "style": "primary"}],
          [{"text": "Edit FB Sell Group Link", "icon_custom_emoji_id": "5352629724516458059", "callback_data": "edit_sell_link", "style": "primary"}],
          [{"text": "OTP Format: " + OTP_FORMATS.get(bot_settings.get("otp_format", "normal"), "Normal"), "icon_custom_emoji_id": "5341715473882955310", "callback_data": "otpfmt_menu", "style": "primary"}],
          [{"text": "Demo OTP: " + ("ON" if _demo_cfg()["enabled"] else "OFF"), "icon_custom_emoji_id": "5444856076954520455", "callback_data": "demo_main", "style": "success"}]]
    for idx, fg in enumerate(bot_settings["fw_groups"]):
        kb.append([{"text": f"Group: {fg['chat_id']}", "icon_custom_emoji_id": "5193063022226086560", "callback_data": f"manage_fw_{idx}", "style": "primary"}])
    kb.append([{"text": "Add Forward Group", "icon_custom_emoji_id": "5397916757333654639", "callback_data": "add_fw", "style": "success"}])
    kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "danger"}])
    return {"inline_keyboard": kb}

def stex_control_keyboard():
    return {"inline_keyboard": [
        [{"text": "Add StexSMS Key", "icon_custom_emoji_id": "5397916757333654639", "callback_data": "add_stex_key", "style": "success"},
         {"text": "View/Del Keys", "icon_custom_emoji_id": "5445267414562389170", "callback_data": "view_stex_keys", "style": "danger"}],
        [{"text": "Manage StexSMS Services", "icon_custom_emoji_id": "5444856076954520455", "callback_data": "manage_stex_srv", "style": "success"}],
        [{"text": "Search Country", "icon_custom_emoji_id": "5336972142066047577", "callback_data": "stex_search_country", "style": "primary"}],
        [{"text": f"Short Name: {src_short('stex')}", "icon_custom_emoji_id": "5353022963132174959", "callback_data": "apishort_stex", "style": "primary"}],
        [{"text": f"Numbers At Once: {src_limit_label('stex')}", "icon_custom_emoji_id": "6026114299137626957", "callback_data": "apilim_stex", "style": "primary"}],
        [{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "primary"}]
    ]}

def voltx_control_keyboard():
    auto_status = "ON" if bot_settings.get("voltx_auto", False) else "OFF"
    auto_emoji = "6217575613251719126" if auto_status == "ON" else "6224185666704511761"
    return {"inline_keyboard": [
        [{"text": "Add Voltx Key", "icon_custom_emoji_id": "5397916757333654639", "callback_data": "add_voltx_key", "style": "success"},
         {"text": "View/Del Keys", "icon_custom_emoji_id": "5445267414562389170", "callback_data": "view_voltx_keys", "style": "danger"}],
        [{"text": "Manage Voltx Services", "icon_custom_emoji_id": "5444856076954520455", "callback_data": "manage_voltx_srv", "style": "success"}],
        [{"text": f"Auto Range: {auto_status}", "icon_custom_emoji_id": auto_emoji, "callback_data": "toggle_voltx_auto", "style": "primary"},
         {"text": "Search Country", "icon_custom_emoji_id": "5336972142066047577", "callback_data": "voltx_search_country", "style": "primary"}],
        [{"text": f"Short Name: {src_short('voltx')}", "icon_custom_emoji_id": "5353022963132174959", "callback_data": "apishort_voltx", "style": "primary"}],
        [{"text": f"Numbers At Once: {src_limit_label('voltx')}", "icon_custom_emoji_id": "6026114299137626957", "callback_data": "apilim_voltx", "style": "primary"}],
        [{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "primary"}]
    ]}

API_PROV_LABELS = {"miah": "MiahSMS", "mk": "MK Network", "zenex": "Zenex", "mino": "Mino SMS", "zebra": "Zebra SMS", "slv": "SL Virtual", "np": "NP Network", "arz": "ArzenSms", "tmp": "TempNumbers", "tx": "Teleroutex", "ivas": "IVAS SMS", "uni": "UniSMS", "gts": "GTS SMS", "iprn": "IPRN Route", "ye": "YE SMS PRO", "nex": "Nexor SMS", "shark": "SHARK SMS"}

def api_panels_keyboard():
    kb = [[{"text": "Quick Add Panel (API Key)", "icon_custom_emoji_id": "5397916757333654639", "callback_data": "apiquick", "style": "success"}]]
    for pid, label in API_PROV_LABELS.items():
        p = prov(pid)
        st = "🟢 ON" if p["on"] else "🔴 OFF"
        kb.append([{"text": f"{label}: {st}", "icon_custom_emoji_id": "5336972142066047577", "callback_data": f"apiv_{pid}", "style": "primary"}])
    kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "primary"}])
    return {"inline_keyboard": kb}

def api_prov_keyboard(pid):
    p = prov(pid)
    svc_count = sum(len(c) for c in p["services"].values())
    cred_label = "Set Login (email | pass)" if pid == "zenex" else ("Set API Token" if pid in ("tmp", "uni", "gts") else "Set API Key")
    kb = [
        [{"text": "Turn OFF" if p["on"] else "Turn ON", "icon_custom_emoji_id": "5318840353510408444" if p["on"] else "5416081784641168838", "callback_data": f"apitog_{pid}", "style": "danger" if p["on"] else "success"}],
        [{"text": cred_label, "icon_custom_emoji_id": "5353022963132174959", "callback_data": f"apicred_{pid}", "style": "primary"}],
    ] + ([[{"text": "Set Panel URL", "icon_custom_emoji_id": "5353022963132174959", "callback_data": "apiurl_tmp", "style": "primary"},
          {"text": "Last Messages", "icon_custom_emoji_id": "6217575613251719126", "callback_data": "apidbg_tmp", "style": "success"}]] if pid == "tmp" else []) + ([
        [{"text": "Set Numbers URL", "icon_custom_emoji_id": "5353022963132174959", "callback_data": "apiurl_tx_nums", "style": "primary"},
         {"text": "Set Messages URL", "icon_custom_emoji_id": "5353022963132174959", "callback_data": "apiurl_tx_msgs", "style": "primary"}],
        [{"text": "Add Services (Pool)", "icon_custom_emoji_id": "5397916757333654639", "callback_data": "apiadd_tx", "style": "success"},
         {"text": "Last Messages", "icon_custom_emoji_id": "6217575613251719126", "callback_data": "apidbg_tx", "style": "success"}]] if pid == "tx" else []) + ([
        [{"text": "Add Services (Pool)", "icon_custom_emoji_id": "5397916757333654639", "callback_data": "apiadd_ivas", "style": "success"},
         {"text": "Last Messages", "icon_custom_emoji_id": "6217575613251719126", "callback_data": "apidbg_ivas", "style": "success"}]] if pid == "ivas" else []) + ([
        [{"text": "Add Services (Pool)", "icon_custom_emoji_id": "5397916757333654639", "callback_data": "apiadd_uni", "style": "success"},
         {"text": "Last Messages", "icon_custom_emoji_id": "6217575613251719126", "callback_data": "apidbg_uni", "style": "success"}]] if pid == "uni" else []) + ([
        [{"text": "Add Services (Pool)", "icon_custom_emoji_id": "5397916757333654639", "callback_data": "apiadd_gts", "style": "success"},
         {"text": "Last Messages", "icon_custom_emoji_id": "6217575613251719126", "callback_data": "apidbg_gts", "style": "success"}],
        [{"text": "Refresh Pool", "icon_custom_emoji_id": "5386367538735104399", "callback_data": "apigts_refresh", "style": "primary"},
         {"text": f"Pool: {'All Numbers' if p.get('all') else 'Free Only'}", "icon_custom_emoji_id": "5336972142066047577", "callback_data": "apigts_all", "style": "primary"}]] if pid == "gts" else []) + ([
        [{"text": "Set Panel URL", "icon_custom_emoji_id": "5353022963132174959", "callback_data": f"apiurl_{pid}", "style": "primary"},
         {"text": "Last Messages", "icon_custom_emoji_id": "6217575613251719126", "callback_data": f"apidbg_{pid}", "style": "success"}]] if pid in ("iprn", "ye", "shark") else []) + ([
        [{"text": "Add Services (Pool)", "icon_custom_emoji_id": "5397916757333654639", "callback_data": "apiadd_nex", "style": "success"},
         {"text": "Last Messages", "icon_custom_emoji_id": "6217575613251719126", "callback_data": "apidbg_nex", "style": "success"}],
        [{"text": "Refresh Pool", "icon_custom_emoji_id": "5386367538735104399", "callback_data": "apinex_refresh", "style": "primary"}]] if pid == "nex" else []) + [
        [{"text": f"Auto Range: {'ON' if p['auto'] else 'OFF'}", "icon_custom_emoji_id": "6217575613251719126" if p["auto"] else "6224185666704511761", "callback_data": f"apiauto_{pid}", "style": "primary"},
         {"text": f"Clear Learned ({svc_count})", "icon_custom_emoji_id": "5445267414562389170", "callback_data": f"apiclr_{pid}", "style": "danger"}],
        [{"text": f"Manage {API_PROV_LABELS[pid]} Services", "icon_custom_emoji_id": "5444856076954520455", "callback_data": f"apsm_{pid}", "style": "success"}],
        [{"text": "Search Country", "icon_custom_emoji_id": "5336972142066047577", "callback_data": f"apss_{pid}", "style": "primary"}],
        [{"text": f"Short Name: {src_short(pid)}", "icon_custom_emoji_id": "5353022963132174959", "callback_data": f"apishort_{pid}", "style": "primary"}],
        [{"text": f"Numbers At Once: {src_limit_label(pid)}", "icon_custom_emoji_id": "6026114299137626957", "callback_data": f"apilim_{pid}", "style": "primary"}],
        [{"text": "Test Connection", "icon_custom_emoji_id": "6217575613251719126", "callback_data": f"apitest_{pid}", "style": "success"}],
        [{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "api_panels", "style": "primary"}],
    ]
    return {"inline_keyboard": kb}

def api_prov_text(pid):
    p = prov(pid)
    cred = "Set ✅" if (p.get("login", {}).get("email") if pid == "zenex" else p.get("key")) else "Not set ❌"
    svc = ", ".join(sorted(p["services"].keys())[:8]) or "none yet"
    return render_body_text(
        f"🌐 <b>{API_PROV_LABELS[pid]}</b>\n{DIVIDER}\n"
        f"Status: <b>{'🟢 ON' if p['on'] else '🔴 OFF'}</b>\n"
        f"Credentials: <b>{cred}</b>\n"
        + (f"Panel URL: <b>{html.escape(tmp_base(p))}</b>\n" if pid == "tmp" else "")
        + (f"Numbers in pool: <b>{len(tmp_all_numbers())}</b> | In use: <b>{len(tmp_numbers)}</b>\n" if pid == "tmp" else "")
        + (f"Panel URL: <b>{html.escape(tx_base(p))}</b>\nNumbers in pool: <b>{len(tx_all_numbers())}</b> | In use: <b>{len(tx_numbers)}</b>\n" if pid == "tx" else "")
        + (f"Panel URL: <b>{html.escape(ivas_base(p))}</b>\nNumbers in pool: <b>{len(ivas_all_numbers())}</b> | In use: <b>{len(ivas_numbers)}</b>\n" if pid == "ivas" else "")
        + (f"Panel URL: <b>{html.escape(uni_base(p))}</b>\nNumbers in pool: <b>{len(uni_all_numbers())}</b> | In use: <b>{len(uni_numbers)}</b>\n" if pid == "uni" else "")
        + (f"Panel URL: <b>{html.escape(gts_base(p))}</b>\nNumbers in pool: <b>{len(gts_all_numbers())}</b> ({'all numbers' if p.get('all') else 'free numbers only'}) | In use: <b>{len(gts_numbers)}</b>\n" if pid == "gts" else "")
        + (f"Panel URL: <b>{html.escape(iprn_base(p))}</b>\nNumbers in use: <b>{len(iprn_numbers)}</b>\n" if pid == "iprn" else "")
        + (f"Panel URL: <b>{html.escape(shark_base(p))}</b>\nNumbers in use: <b>{len(shark_numbers)}</b> | Ranges learned: <b>{len(p.get('raw') or {})}</b>\n" if pid == "shark" else "")
        + (f"Panel URL: <b>{html.escape(ye_base(p))}</b>\nNumbers in use: <b>{len(ye_numbers)}</b> | Ranges learned: <b>{len(p.get('raw') or {})}</b>\n" if pid == "ye" else "")
        + (f"Panel URL: <b>{html.escape(nex_base(p))}</b>\nNumbers in pool: <b>{len(nex_all_numbers())}</b> | Ranges: <b>{len(nex_ranges)}</b> | In use: <b>{len(nex_numbers)}</b>\n" if pid == "nex" else "") +
        f"Numbers at once: <b>{src_limit_label(pid)}</b>\n"
        f"Auto range: <b>{'ON' if p['auto'] else 'OFF'}</b>\n"
        f"Learned services: <b>{svc}</b>\n"
        f"Allowed search prefixes: <b>{len(p['search'])}</b>")

# ==========================================
# Extra panels: Stex/Voltx style Services Manager + Search Country (admin) and shared icon helpers
# ==========================================
def svc_icon_id(service, default="6217575613251719126"):
    """Premium icon id of a service: exact name first, then a loose match, else the default icon."""
    name = str(service or "").strip().upper()
    apps = bot_settings.get("premium_apps", {}) or {}
    hit = apps.get(name)
    if hit and hit.get("id"):
        return hit["id"]
    for key, data in apps.items():
        if data.get("id") and key and (name == key or name in key or key in name):
            return data["id"]
    return default


def country_flag_id(country, default="5780471598922337683"):
    """Premium flag id of a country given as a name or an ISO code: exact match first, then name lookup, then loose match."""
    c = str(country or "").strip().upper()
    flags = bot_settings.get("premium_flags", {}) or {}
    for fd in flags.values():
        if not fd.get("id"):
            continue
        iso = str(fd.get("iso", "")).upper()
        nm = str(fd.get("name", "")).upper()
        short = nm.split(",")[0].split("(")[0].strip()
        if c and c in (iso, nm, short):
            return fd["id"]
    try:
        info = lookup_country(country)
        if info:
            fid = flag_id_for_char(iso_to_flag(info["iso"]))
            if fid:
                return fid
    except Exception:
        pass
    for fd in flags.values():
        nm = str(fd.get("name", "")).upper()
        if fd.get("id") and c and nm and (c in nm or nm in c):
            return fd["id"]
    return default


SERVICE_FIRST = ["FACEBOOK", "WHATSAPP", "INSTAGRAM", "TELEGRAM"]


def sort_services(services):
    """Popular apps first (Facebook, WhatsApp, Instagram, Telegram), everything else A-Z."""
    first = {n: i for i, n in enumerate(SERVICE_FIRST)}
    return sorted(services, key=lambda x: (first.get(str(x).upper(), len(first)), str(x).upper()))


def service_grid(rows):
    """Design 7: blue service buttons, two per row (a last single one takes the full width)."""
    flat = [b for r in rows for b in r]
    for b in flat:
        b["style"] = "primary"
    return [flat[i:i + 2] for i in range(0, len(flat), 2)]


def service_buttons(all_services):
    """One green button per service with its premium app icon."""
    rows = [[{"text": f"{s}", "icon_custom_emoji_id": svc_icon_id(s), "callback_data": f"g_s_{s}", "style": "success"}]
            for s in sort_services(all_services)]
    return service_grid(rows) if active_design() == 7 else rows


def country_screen_text(service, count, tag=""):
    """Header of the country list: service icon + name, divider, country count, hint line."""
    noun = "country" if count == 1 else "countries"
    return (f"{PEM['world']} {d2_emo(svc_icon_id(service), '📱')} <b>{html.escape(str(service))}</b>{(' · <b>' + html.escape(str(tag)) + '</b>') if tag else ''}\n{DIVIDER}\n"
            f"{PEM['graph']} <b>{count}</b> {noun} available\n\n"
            f"{d2_emo('5247087775164932249', '🛍')} <i>Select a country to get number</i>")


def apx_services(pid):
    return sorted(prov(pid)["services"].keys())


def apx_srv_list_view(pid):
    kb = []
    for i, srv in enumerate(apx_services(pid)):
        kb.append([{"text": srv, "icon_custom_emoji_id": svc_icon_id(srv, "5257969839313526622"), "callback_data": f"apsv_{pid}_{i}", "style": "primary"}])
    kb.append([{"text": "Add New Service", "icon_custom_emoji_id": "5397916757333654639", "callback_data": f"apsa_{pid}", "style": "success"}])
    kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"apiv_{pid}", "style": "danger"}])
    return render_body_text(f"📦 <b>{API_PROV_LABELS[pid]} Services Manager</b>\nManage your API-based dynamic services below:"), {"inline_keyboard": kb}


def apx_srv_view(pid, si):
    srvs = apx_services(pid)
    if not (0 <= si < len(srvs)):
        return None
    srv = srvs[si]
    countries = prov(pid)["services"][srv]
    kb = []
    for ci, c in enumerate(sorted(countries.keys())):
        kb.append([{"text": f"{c} ({len(countries[c])} Ranges)", "icon_custom_emoji_id": country_flag_id(c), "callback_data": f"apcv_{pid}_{si}_{ci}", "style": "primary"}])
    kb.append([{"text": "Add Country", "icon_custom_emoji_id": "5397916757333654639", "callback_data": f"apca_{pid}_{si}", "style": "success"}])
    kb.append([{"text": "Delete Service", "icon_custom_emoji_id": "5445267414562389170", "callback_data": f"apsd_{pid}_{si}", "style": "danger"}])
    kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"apsm_{pid}", "style": "primary"}])
    return render_body_text(f"📂 <b>{API_PROV_LABELS[pid]} | Service: {html.escape(srv)}</b>\nManage countries for this service:"), {"inline_keyboard": kb}


def apx_cnt_view(pid, si, ci):
    srvs = apx_services(pid)
    if not (0 <= si < len(srvs)):
        return None
    srv = srvs[si]
    cnts = sorted(prov(pid)["services"][srv].keys())
    if not (0 <= ci < len(cnts)):
        return None
    cnt = cnts[ci]
    ranges = prov(pid)["services"][srv][cnt]
    kb, row = [], []
    for ri, r in enumerate(ranges):
        row.append({"text": f"Delete {r}", "icon_custom_emoji_id": "6224185666704511761", "callback_data": f"aprd_{pid}_{si}_{ci}_{ri}", "style": "danger"})
        if len(row) == 2:
            kb.append(row)
            row = []
    if row:
        kb.append(row)
    kb.append([{"text": "Add Range", "icon_custom_emoji_id": "5397916757333654639", "callback_data": f"apra_{pid}_{si}_{ci}", "style": "success"}])
    kb.append([{"text": "Delete Entire Country", "icon_custom_emoji_id": "5445267414562389170", "callback_data": f"apcd_{pid}_{si}_{ci}", "style": "danger"}])
    kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"apsv_{pid}_{si}", "style": "primary"}])
    txt = (f"📍 <b>{API_PROV_LABELS[pid]} | Service: {html.escape(srv)} | Country: {html.escape(cnt)}</b>\n\n"
           f"<b>Total Ranges:</b> {len(ranges)}\n<i>Click on a range below to delete it, or add a new one.</i>")
    return render_body_text(txt), {"inline_keyboard": kb}


def apx_search_view(pid):
    kb = []
    for i, c in enumerate(prov(pid)["search"]):
        kb.append([{"text": f"Delete {c}", "icon_custom_emoji_id": "6224185666704511761", "callback_data": f"apsx_{pid}_{i}", "style": "danger"}])
    kb.append([{"text": "Add Country Code", "icon_custom_emoji_id": "5397916757333654639", "callback_data": f"apsn_{pid}", "style": "success"}])
    kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"apiv_{pid}", "style": "primary"}])
    return render_body_text(f"🌍 <b>{API_PROV_LABELS[pid]} Allowed Search Countries:</b>\nOnly these country codes will be allowed in Search Number for this panel. (Empty = every code is allowed.)"), {"inline_keyboard": kb}


GB_COLORS = {"p": ("primary", "Blue"), "s": ("success", "Green"), "d": ("danger", "Red")}


def gb_get(idx, b_idx):
    try:
        return bot_settings["fw_groups"][idx]["buttons"][b_idx]
    except (IndexError, KeyError, TypeError):
        return None


def gb_edit_view(idx, b_idx):
    """Edit screen for one custom button of an OTP group card."""
    btn = gb_get(idx, b_idx)
    eid = btn.get("icon_custom_emoji_id")
    color = {"primary": "Blue", "success": "Green", "danger": "Red"}.get(btn.get("style"), "Automatic")
    emoji_txt = (f'<tg-emoji emoji-id="{eid}">⭐</tg-emoji> <code>{eid}</code>') if eid else "none"
    total = len(bot_settings["fw_groups"][idx]["buttons"])
    txt = render_body_text(
        f"🛡 <b>GROUP BUTTON</b>\n{DIVIDER}\nName: <b>{html.escape(btn['text'])}</b>\nLink: {html.escape(btn['url'])}\n"
        f"Emoji: {emoji_txt}\nColor: <b>{color}</b>\n"
        f"Position: <b>#{b_idx + 1}</b> of {total}")
    tag = f"{idx}_{b_idx}"
    kb = [[{"text": "Rename", "icon_custom_emoji_id": "5443038326535759644", "callback_data": f"gbr_{tag}", "style": "primary"},
           {"text": "Link", "icon_custom_emoji_id": "5271604874419647061", "callback_data": f"gbl_{tag}", "style": "primary"}],
          [{"text": "Emoji", "icon_custom_emoji_id": eid or "5325547803936572038", "callback_data": f"gbi_{tag}", "style": "primary"}],
          [{"text": "Blue", "callback_data": f"gbk_p_{tag}", "style": "primary"}, {"text": "Green", "callback_data": f"gbk_s_{tag}", "style": "success"},
           {"text": "Red", "callback_data": f"gbk_d_{tag}", "style": "danger"}],
          [{"text": "Move Up", "callback_data": f"gbp_{tag}", "style": "primary"}, {"text": "Move Down", "callback_data": f"gbn_{tag}", "style": "primary"}],
          [{"text": "Delete This Button", "icon_custom_emoji_id": "5445267414562389170", "callback_data": f"del_fwbtn_{tag}", "style": "danger"}],
          [{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"manage_fw_{idx}", "style": "danger"}]]
    return txt, {"inline_keyboard": kb}


GB_PROMPTS = {"text": "✏️ Send the new button name (up to 60 characters):",
              "url": "🔗 Send the new link (https://... or @username):",
              "emoji": "✨ Send a <b>premium emoji</b> (or its numeric ID). Send <code>0</code> to remove it."}


def gb_apply_input(idx, b_idx, field, msg, text):
    """Save a rename / link / emoji for a group button. Returns (ok, error)."""
    btn = gb_get(idx, b_idx)
    text = (text or "").strip()
    if btn is None:
        return False, "Button not found."
    if field == "text":
        if not 1 <= len(text) <= 60:
            return False, "Name must be 1 to 60 characters."
        btn["text"] = text
    elif field == "url":
        fixed = _fix_url(text)
        if not fixed:
            return False, "Send a valid link."
        btn["url"] = fixed
    else:
        if text.lower() in ("0", "none", "remove"):
            btn.pop("icon_custom_emoji_id", None)
        else:
            eid = next((str(e["custom_emoji_id"]) for e in msg.get("entities", []) or [] if e.get("type") == "custom_emoji" and e.get("custom_emoji_id")), None)
            if not eid and text.isdigit() and len(text) >= 10:
                eid = text
            if not eid:
                return False, "Send a premium emoji, or its numeric ID."
            btn["icon_custom_emoji_id"] = eid
    save_db()
    return True, ""


def specific_fw_group_keyboard(idx):
    group = bot_settings["fw_groups"][idx]
    kb = []
    for b_idx, btn in enumerate(group.get("buttons", [])):
        kb.append([{"text": f"Edit: {btn['text']}", "icon_custom_emoji_id": btn.get("icon_custom_emoji_id") or "5443038326535759644", "callback_data": f"gbe_{idx}_{b_idx}", "style": "primary"}])
    
    kb.append([{"text": "Add Inline Button", "icon_custom_emoji_id": "5397916757333654639", "callback_data": f"add_fwbtn_{idx}", "style": "success"}])
    kb.append([{"text": "Delete Entire Group", "icon_custom_emoji_id": "5445267414562389170", "callback_data": f"del_fw_{idx}", "style": "danger"}])
    kb.append([{"text": "Back to Groups", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_otp_groups", "style": "primary"}])
    return {"inline_keyboard": kb}

def dxa_control_keyboard():
    w_status = "ON" if bot_settings["withdraw_on"] else "OFF"
    sup_status = "ON" if bot_settings.get("support_link") else "OFF"
    grp_status = "ON" if bot_settings.get("w_group") else "OFF"
    return {"inline_keyboard": [
        [{"text": f"WITHDRAW: {w_status}", "icon_custom_emoji_id": "5332455502917949981", "callback_data": "dxa_toggle_w", "style": "primary"}],
        [{"text": f"MIN WITHDRAW: {bot_settings['min_withdraw']}", "icon_custom_emoji_id": "6221939111045895344", "callback_data": "dxa_min_w", "style": "success"},
         {"text": f"OTP REWARD: {bot_settings['otp_reward']}", "icon_custom_emoji_id": "6221736233970700254", "callback_data": "dxa_otp_r", "style": "primary"}],
        [{"text": f"REFER REWARD: {fmt_amount(refer_reward_value())}", "icon_custom_emoji_id": "6230890896632582505", "callback_data": "dxa_ref_r", "style": "success"},
         {"text": f"COOLDOWN: {bot_settings['cooldown']}s", "icon_custom_emoji_id": "5386367538735104399", "callback_data": "dxa_cool", "style": "primary"}],
        [{"text": f"NUM/REQ: {bot_settings['num_req']}", "icon_custom_emoji_id": "6026114299137626957", "callback_data": "dxa_num_req", "style": "success"},
         {"text": f"NUM/SHARE: {bot_settings['num_share']}", "icon_custom_emoji_id": "6030656587830399914", "callback_data": "dxa_num_share", "style": "primary"}],
        [{"text": f"SUPPORT LINK: {sup_status}", "icon_custom_emoji_id": "5420145051336485498", "callback_data": "dxa_sup_link", "style": "success"},
         {"text": "W. METHODS", "icon_custom_emoji_id": "5445353829304387411", "callback_data": "manage_w_methods", "style": "primary"}],
        [{"text": f"INBOX 1 OTP/NUMBER: {bot_settings.get('dup_window', 20)} min", "icon_custom_emoji_id": "5386367538735104399", "callback_data": "dxa_dup_win", "style": "danger"}],
        [{"text": f"W. GROUP: {grp_status}", "icon_custom_emoji_id": "5271604874419647061", "callback_data": "dxa_w_group", "style": "success"},
         {"text": "BACK", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "danger"}]
    ]}

def w_methods_keyboard():
    kb = []
    for idx, m in enumerate(bot_settings["w_methods"]):
        kb.append([{"text": f"Delete: {m}", "icon_custom_emoji_id": "6224185666704511761", "callback_data": f"del_wm_{idx}", "style": "danger"}])
    kb.append([{"text": "Add Method", "icon_custom_emoji_id": "5397916757333654639", "callback_data": "add_wm", "style": "success"}])
    kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "dxa_control", "style": "primary"}])
    return {"inline_keyboard": kb}

def typed_panels_list_keyboard(p_type):
    kb = []
    for idx, p in enumerate(bot_settings["panels"]):
        if p.get("type", "API Panel") != p_type: continue
        action_text = f"Turn OFF {p['name']}" if p['status'] == 'ON' else f"Turn ON {p['name']}"
        action_icon = "5318840353510408444" if p['status'] == 'ON' else "5416081784641168838"
        icon_id = "5341715473882955310" 
        kb.append([
            {"text": action_text, "icon_custom_emoji_id": action_icon, "callback_data": f"tog_pnl_{idx}", "style": "danger" if p['status'] == 'ON' else "success"},
            {"text": f"{p['name']}", "icon_custom_emoji_id": icon_id, "callback_data": f"conf_pnl_{idx}", "style": "primary"}
        ])
    add_cb = "add_api_panel" if p_type == "API Panel" else "add_cpt_panel"
    kb.append([{"text": "Add New Provider", "icon_custom_emoji_id": "5397916757333654639", "callback_data": add_cb, "style": "success"}])
    kb.append([{"text": "Delete Provider", "icon_custom_emoji_id": "6222095018358740369", "callback_data": f"list_del_{'api' if p_type=='API Panel' else 'cpt'}", "style": "danger"}])
    kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_panels", "style": "primary"}])
    return {"inline_keyboard": kb}

def panel_config_keyboard(idx):
    p = bot_settings["panels"][idx]
    
    kb = []
    action_text = "Turn OFF" if p['status'] == 'ON' else "Turn ON"
    action_icon = "5318840353510408444" if p['status'] == 'ON' else "5416081784641168838"
    kb.append([{"text": action_text, "icon_custom_emoji_id": action_icon, "callback_data": f"tog_pnl_{idx}", "style": "danger" if p['status'] == 'ON' else "success"}])
    
    if p["type"] != "Auto Captcha Panel":
        rec_count_text = "All (Unlimited)" if p.get('records', 0) == 0 else str(p.get('records'))
        kb.append([{"text": "Set API URL", "icon_custom_emoji_id": "5271604874419647061", "callback_data": f"set_p_api_{idx}", "style": "primary"}])
        kb.append([{"text": "Set Token", "icon_custom_emoji_id": "5353022963132174959", "callback_data": f"set_p_tok_{idx}", "style": "primary"}])
        kb.append([{"text": "🌐 Full API (URL+Token)", "icon_custom_emoji_id": "5271604874419647061", "callback_data": f"set_p_fapi_{idx}", "style": "primary"}])
        kb.append([{"text": f"Set Records Count: {rec_count_text}", "icon_custom_emoji_id": "5444856076954520455", "callback_data": f"set_p_rec_{idx}", "style": "primary"}])
        
    kb.append([{"text": "Test Connection", "icon_custom_emoji_id": "6217575613251719126", "callback_data": f"test_p_conn_{idx}", "style": "success"}])
        
    back_data = "manage_api_panels" if p.get("type", "API Panel") == "API Panel" else "manage_cpt_panels"
    kb.append([{"text": "Back to Providers", "icon_custom_emoji_id": "5267490665117275176", "callback_data": back_data, "style": "danger"}])
    return {"inline_keyboard": kb}

def build_traffic_ui():
    """Live traffic screen (last 10 minutes) in the premium style. Buttons are unchanged."""
    stats = ph_traffic_stats(10)
    kb = []
    if not stats:
        txt = render_body_text(f"💎 <b>{ph_bold('LIVE TRAFFIC RADAR')}</b> ✦ {ph_bold('10 MIN')}\n━━━━━━━━━━━━━━━━━━\n"
                               "<i>No recent traffic found in the last 10 minutes...</i>")
    else:
        txt = ph_chunks(ph_traffic_lines(stats, 10, per_service=5, max_services=6))[0]
        for srv, _ in sorted(stats.items(), key=lambda kv: -sum(kv[1].values())):
            safe_srv = srv[:20]
            app_full_name, _ = get_service_info_html(safe_srv, safe_srv)
            kb.append([{"text": f"Explore {app_full_name} Range", "icon_custom_emoji_id": "6222116634929140568", "callback_data": f"exp_rng_{safe_srv}", "style": "success"}])
    kb.append([{"text": "Refresh", "icon_custom_emoji_id": "5386367538735104399", "callback_data": "refresh_traffic", "style": "primary"}])
    kb.append([{"text": "Close", "icon_custom_emoji_id": "6224185666704511761", "callback_data": "close_msg", "style": "danger"}])
    return txt, {"inline_keyboard": kb}

# ==========================================
# Message Handler
# ==========================================
def handle_message(msg):
    global total_uploaded_stats
    chat_id = msg["chat"]["id"]
    chat_type = msg["chat"].get("type", "private")
    
    if chat_type != "private":
        return
        
    text = twofa_menu_fix(menu_text_to_default(msg.get("text", "")))
    # The referral must be saved before remember_name(), because that call creates the user's
    # document and then every new user looked like an old user (refer was never counted).
    if text.startswith("/start") and not is_user_banned(chat_id):
        save_referral_from_start(chat_id, text)
    register_user_local(chat_id) # 🌟 Save User locally for Free Broadcasts!
    remember_name(chat_id, msg.get("from", {}))

    if is_user_banned(chat_id):
        send_message(chat_id, render_body_text("🚫 <b>You are banned from using this bot!</b>\nIf you think this is a mistake, please contact support."))
        return
    
    if not check_force_join(chat_id):
        send_force_join_msg(chat_id)
        return
        
    # Admin swipe-replies to a forwarded support message
    reply_to = msg.get("reply_to_message")
    if reply_to and is_admin(chat_id) and (chat_id, reply_to.get("message_id")) in LS_MSG_MAP and chat_id not in user_states:
        ok = ls_send_reply(chat_id, msg, LS_MSG_MAP[(chat_id, reply_to.get("message_id"))])
        send_message(chat_id, render_body_text("✅ Reply sent!" if ok else "❌ Could not send the reply (the user may have blocked the bot)."))
        return

    MAIN_MENU_CMDS = ["LEADERBOARD", "/leaderboard", "GET NUMBER", "Search Number", "TRAFFIC", "Refer", "WITHDRAWAL", "SUPPORT", "Admin Panel", "2FA ONLINE", "FRESH NUMBER", "CHECK NUMBER",
                      "My Profile", "Temp Mail", "Live Feed", "Profile", "Balance", "GET API"]
    
    is_main_cmd = False
    if (text in MAIN_MENU_CMDS and user_states.get(chat_id) != "bds_input") or text.startswith("/start"):
        if chat_id in user_states: del user_states[chat_id]
        if chat_id in temp_data: del temp_data[chat_id]
        is_main_cmd = True
    
    if chat_id in user_states and not is_main_cmd:
        state = user_states[chat_id]

        if str(state).startswith("em_"):
            if is_admin(chat_id) and em_handle_message(chat_id, msg, state, text):
                return
            user_states.pop(chat_id, None)
            return
        
        if str(state).startswith("wait_apiv1_") and is_admin(chat_id):
            api_v1_admin_input(chat_id, msg, state, text)
            return

        if state == "wait_dch_id" and is_admin(chat_id):
            fwd_id = ((msg.get("forward_from_chat") or {}).get("id"))
            dch_handle_input(chat_id, msg, state, text, forward_chat_id=fwd_id)
            return

        
        # 🌟 Auto Captcha Panel Setup Flow 
        if state == "wait_for_cpanel_url" and text:
            temp_data[chat_id]["p_data"]["login_url"] = text.strip()
            user_states[chat_id] = "wait_for_cpanel_user"
            send_message(chat_id, render_body_text("2️⃣ <b>Username</b>\n➡️ Enter the panel username:"), reply_markup=get_cancel_kb())
            return
            
        elif state == "wait_for_cpanel_user" and text:
            temp_data[chat_id]["p_data"]["username"] = text.strip()
            user_states[chat_id] = "wait_for_cpanel_pass"
            send_message(chat_id, render_body_text("3️⃣ <b>Password</b>\n➡️ Enter the panel password:"), reply_markup=get_cancel_kb())
            return
            
        elif state == "wait_for_cpanel_pass" and text:
            temp_data[chat_id]["p_data"]["password"] = text.strip()
            user_states[chat_id] = "wait_for_cpanel_msg_link"
            send_message(chat_id, render_body_text("4️⃣ <b>Message Link</b>\n➡️ Enter the link that provides SMS/OTP data (JSON):"), reply_markup=get_cancel_kb())
            return
            
        elif state == "wait_for_cpanel_msg_link" and text:
            temp_data[chat_id]["p_data"]["msg_link"] = text.strip()
            user_states[chat_id] = "wait_for_cpanel_num_col_name"
            send_message(chat_id, render_body_text("5️⃣ <b>Number Column Name</b>\n➡️ Enter the number column name (e.g. number, phone):"), reply_markup=get_cancel_kb())
            return
            
        elif state == "wait_for_cpanel_num_col_name" and text:
            temp_data[chat_id]["p_data"]["num_col_name"] = text.strip()
            user_states[chat_id] = "wait_for_cpanel_num_col_idx"
            send_message(chat_id, render_body_text("6️⃣ <b>Number Column Serial</b>\n➡️ Enter the number column position (e.g. 3, 5):"), reply_markup=get_cancel_kb())
            return
            
        elif state == "wait_for_cpanel_num_col_idx" and text:
            if text.isdigit():
                temp_data[chat_id]["p_data"]["num_col_idx"] = int(text)
                user_states[chat_id] = "wait_for_cpanel_msg_col_name"
                send_message(chat_id, render_body_text("7️⃣ <b>Message Column Name</b>\n➡️ Enter the message/OTP column name (e.g. message, sms):"), reply_markup=get_cancel_kb())
            else:
                 send_message(chat_id, render_body_text("❌ Please enter a valid number serial!"), reply_markup=get_cancel_kb())
            return
            
        elif state == "wait_for_cpanel_msg_col_name" and text:
            temp_data[chat_id]["p_data"]["msg_col_name"] = text.strip()
            user_states[chat_id] = "wait_for_cpanel_msg_col_idx"
            send_message(chat_id, render_body_text("8️⃣ <b>Message Column Serial</b>\n➡️ Enter the message column position (e.g. 5, 7):"), reply_markup=get_cancel_kb())
            return
            
        elif state == "wait_for_cpanel_msg_col_idx" and text:
            if text.isdigit():
                temp_data[chat_id]["p_data"]["msg_col_idx"] = int(text)
                temp_data[chat_id]["p_data"]["login_status"] = "⏳ Pending Auto-Login..."
                
                # Save the panel configuration
                bot_settings["panels"].append(temp_data[chat_id]["p_data"])
                save_db()
                
                send_message(chat_id, render_body_text(f"{PEM['ok']} <b>Auto Captcha Panel Added Successfully!</b>\nThe bot will now solve the captcha and log in automatically in the background."), reply_markup=main_menu(chat_id))
                
                msg_id = temp_data[chat_id]["msg_id"]
                handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": "manage_cpt_panels", "id": "internal"})
                
                del user_states[chat_id]
                del temp_data[chat_id]
            else:
                 send_message(chat_id, render_body_text("❌ Please enter a valid number serial!"), reply_markup=get_cancel_kb())
            return

        # --- User Management Flows ---
        elif state == "wait_for_um_bal_uid" and text:
            target_uid_str = text.strip()
            if not target_uid_str.isdigit():
                send_message(chat_id, render_body_text("❌ Invalid ID! Please send a numeric User ID."), reply_markup=get_cancel_kb())
                return
            target_uid = int(target_uid_str)
            if db:
                doc = db.collection('users').document(str(target_uid)).get()
                if not doc.exists:
                    send_message(chat_id, render_body_text("❌ User not found in database!"), reply_markup=get_cancel_kb())
                    return
                current_bal = doc.to_dict().get('balance', 0.0)
                temp_data[chat_id]["target_uid"] = target_uid
                user_states[chat_id] = "wait_for_um_bal_amt"
                send_message(chat_id, render_body_text(f"✅ User found!\n💰 Current Balance: {current_bal} TK\n\n📝 Send the amount to ADD (e.g. 50) or REMOVE (e.g. -50):"), reply_markup=get_cancel_kb())
            return

        elif state == "wait_for_um_bal_amt" and text:
            try:
                amt = float(text.strip())
                target_uid = temp_data[chat_id]["target_uid"]
                update_balance(target_uid, amt)
                send_message(chat_id, render_body_text(f"{PEM['ok']} Balance updated successfully for {target_uid}!"), reply_markup=main_menu(chat_id))
                send_message(target_uid, render_body_text(f"🔔 Your balance has been adjusted by <b>{amt} TK</b> by an Admin."))
                del user_states[chat_id]
                del temp_data[chat_id]
            except ValueError:
                send_message(chat_id, render_body_text("❌ Invalid amount! Please send a number."), reply_markup=get_cancel_kb())
            return

        elif state == "wait_for_um_otp_uid" and text:
            uid_str = text.strip()
            if not uid_str.isdigit():
                send_message(chat_id, render_body_text("❌ Invalid ID! Please send a numeric User ID."), reply_markup=get_cancel_kb())
                return
            if db and not db.collection('users').document(uid_str).get().exists:
                send_message(chat_id, render_body_text("❌ User not found in database!"), reply_markup=get_cancel_kb())
                return
            c = otp_counts_of(uid_str)
            temp_data[chat_id]["otp_uid"] = uid_str
            user_states[chat_id] = "um_otp_pick"
            send_message(chat_id, render_body_text(
                f"🔐 <b>OTP COUNT</b> — <code>{uid_str}</code>\n{DIVIDER}\n"
                f"Lifetime: <b>{c['life']}</b>\nWeekly board: <b>{c['week']}</b>\nDaily board: <b>{c['day']}</b>\n{DIVIDER}\n"
                "Which count do you want to change?"), reply_markup={"inline_keyboard": [
                [{"text": "Lifetime", "callback_data": "um_otp_t_life", "style": "primary"}, {"text": "All", "callback_data": "um_otp_t_all", "style": "danger"}],
                [{"text": "Weekly board", "callback_data": "um_otp_t_week", "style": "success"}, {"text": "Daily board", "callback_data": "um_otp_t_day", "style": "success"}],
                [{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "cancel_state", "style": "danger"}]]})
            return

        elif state == "wait_for_um_otp_val" and text:
            t = text.strip().replace(" ", "")
            try:
                if t.startswith("+"): mode, amount = "add", int(t[1:])
                elif t.startswith("-"): mode, amount = "sub", int(t[1:])
                elif t.startswith("="): mode, amount = "set", int(t[1:])
                else: mode, amount = "set", int(t)
                if amount < 0 or amount > 10_000_000: raise ValueError
            except ValueError:
                send_message(chat_id, render_body_text("❌ Invalid value! Send <code>0</code>, <code>+10</code>, <code>-5</code> or <code>=25</code>."), reply_markup=get_cancel_kb())
                return
            uid_str, target = temp_data[chat_id]["otp_uid"], temp_data[chat_id]["otp_target"]
            c = otp_count_apply(uid_str, target, mode, amount)
            send_message(chat_id, render_body_text(
                f"{PEM['ok']} <b>OTP count updated</b> — <code>{uid_str}</code>\n{DIVIDER}\n"
                f"Lifetime: <b>{c['life']}</b>\nWeekly board: <b>{c['week']}</b>\nDaily board: <b>{c['day']}</b>"), reply_markup=main_menu(chat_id))
            user_states.pop(chat_id, None)
            temp_data.pop(chat_id, None)
            return

        elif state == "wait_for_um_ban_uid" and text:
            target_uid_str = text.strip()
            if not target_uid_str.isdigit():
                send_message(chat_id, render_body_text("❌ Invalid ID!"), reply_markup=get_cancel_kb())
                return
            target_uid = int(target_uid_str)
            if db:
                doc_ref = db.collection('users').document(str(target_uid))
                doc = doc_ref.get()
                if not doc.exists:
                    send_message(chat_id, render_body_text("❌ User not found in database!"), reply_markup=get_cancel_kb())
                    return
                current_status = doc.to_dict().get("banned", False)
                new_status = not current_status
                doc_ref.update({"banned": new_status})
                
                user_banned_cache[target_uid] = {'banned': new_status, 'time': time.time()}
                
                status_text = "BANNED 🚫" if new_status else "UNBANNED ✅"
                send_message(chat_id, render_body_text(f"✅ User {target_uid} has been {status_text}!"), reply_markup=main_menu(chat_id))
                del user_states[chat_id]
                del temp_data[chat_id]
            return

        elif state == "wait_for_um_prof_uid" and text:
            target_uid_str = text.strip()
            if not target_uid_str.isdigit():
                send_message(chat_id, render_body_text("❌ Invalid ID!"), reply_markup=get_cancel_kb())
                return
            target_uid = int(target_uid_str)
            if db:
                doc = db.collection('users').document(str(target_uid)).get()
                if not doc.exists:
                    send_message(chat_id, render_body_text("❌ User not found in database!"), reply_markup=get_cancel_kb())
                    return
                data = doc.to_dict()
                is_verified = True if data.get('total_otps', 0) > 0 else data.get('verified', False)
                prof_text = f"""➖➖➖➖➖➖➖➖
👤 <b>USER PROFILE</b>
➖➖➖➖➖➖➖➖
🆔 ID: <code>{target_uid}</code>
💰 Balance: {data.get('balance', 0.0)} TK
🤝 Total Refers: {data.get('total_refers', 0)}
🔐 Total OTPs: {data.get('total_otps', 0)}
✅ Verified: {is_verified}
🚫 Banned: {data.get('banned', False)}
➖➖➖➖➖➖➖➖"""
                kb = {"inline_keyboard": [[{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "user_management", "style": "primary"}]]}
                send_message(chat_id, render_body_text(prof_text), reply_markup=kb)
                del user_states[chat_id]
                del temp_data[chat_id]
            return

        # --- Menu Design Flow ---
        elif state == "wait_for_menu_text" and text:
            try:
                menu_key = temp_data[chat_id]["menu_key"]
                formatted_html_text = extract_premium_html(msg)
                
                bot_settings["custom_messages"][menu_key]["text"] = formatted_html_text
                save_db()
                
                delete_message(chat_id, msg["message_id"])
                
                preview_text = render_body_text(formatted_html_text)
                success_text = f"{PEM['ok']} <b>Message Body Updated successfully!</b>\n\n🎨 <b>Editing: {menu_key.upper()}</b>\n\nPreview of current Text:\n{preview_text}"
                edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(success_text), reply_markup=menu_edit_options_keyboard(menu_key))
            except Exception as e:
                send_message(chat_id, f"❌ Error saving text: {e}")
            finally:
                if chat_id in user_states: del user_states[chat_id]
                if chat_id in temp_data: del temp_data[chat_id]
            return
            
        elif state == "wait_for_menu_btn" and text:
            try:
                menu_key = temp_data[chat_id]["menu_key"]
                if "-" in text:
                    parts = text.split("-", 1)
                    btn_text = parts[0].strip()
                    btn_url = parts[1].strip()
                    
                    emoji_id = None
                    emoji_char = ""
                    for ent in msg.get("entities", []):
                        if ent.get("type") == "custom_emoji":
                            emoji_id = ent.get("custom_emoji_id")
                            offset = ent.get("offset", 0)
                            length = ent.get("length", 0)
                            b_text = text.encode('utf-16-le')
                            emoji_char = b_text[offset*2:(offset+length)*2].decode('utf-16-le')
                            break
                            
                    if emoji_char:
                        btn_text = btn_text.replace(emoji_char, "").strip()
                        
                    btn_data = {"text": btn_text, "url": btn_url, "style": "primary"}
                    if emoji_id:
                        btn_data["icon_custom_emoji_id"] = emoji_id
                        
                    bot_settings["custom_messages"][menu_key]["buttons"].append(btn_data)
                    save_db()
                    delete_message(chat_id, msg["message_id"])
                    edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(f"{PEM['gear']} <b>Edit Inline Buttons: {menu_key.upper()}</b>"), reply_markup=menu_buttons_list_keyboard(menu_key))
                else:
                    send_message(chat_id, render_body_text(f"{PEM['no']} Invalid format. Use <code>Button Text - https://link.com</code>"))
            except Exception as e:
                 pass
            finally:
                if chat_id in user_states: del user_states[chat_id]
                if chat_id in temp_data: del temp_data[chat_id]
            return

        elif state == "wait_for_test_service" and text:
            temp_data[chat_id]["service"] = text.strip()
            user_states[chat_id] = "wait_for_test_number"
            send_message(chat_id, render_body_text("📝 Send the Number (e.g. +8801712345678):"), reply_markup=get_cancel_kb())
            return
            
        elif state == "wait_for_test_number" and text:
            temp_data[chat_id]["number"] = text.strip()
            user_states[chat_id] = "wait_for_test_otp"
            send_message(chat_id, render_body_text("📝 Send the OTP (e.g. 556677):"), reply_markup=get_cancel_kb())
            return
            
        elif state == "wait_for_test_otp" and text:
            temp_data[chat_id]["otp"] = text.strip()
            user_states[chat_id] = "wait_for_test_lang"
            send_message(chat_id, render_body_text("📝 Send the Language (e.g. EN, AR):"), reply_markup=get_cancel_kb())
            return
            
        elif state == "wait_for_test_lang" and text:
            lang = text.strip().upper()
            if not lang.startswith("#"):
                lang = "#" + lang
                
            srv = temp_data[chat_id]["service"]
            num = temp_data[chat_id]["number"]
            otp = temp_data[chat_id]["otp"]
            
            masked = mask_number(num)
            prem_flag_html = get_flag_info_html(num)
            char, iso = get_flag_and_code(num)
            app_full_name, prem_app_html = get_service_info_html(srv)
            
            lang_name = LANG_MAP.get(lang, "English") if 'LANG_MAP' in globals() else lang.replace("#", "")
            msg_text = build_otp_message(num, otp, f"{otp} is your {app_full_name} code", app_full_name, prem_app_html, masked=True)

            for fw in bot_settings.get("fw_groups", []):
                fw_dispatch(fw, msg_text, otp, num, app_full_name)

            send_message(chat_id, render_body_text(f"{PEM['ok']} Test message formatted and sent to all Forward Groups!"), reply_markup=main_menu(chat_id))
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state in ["wait_for_flag_txt", "wait_for_app_txt"] and "document" in msg:
            doc = msg["document"]
            if not doc["file_name"].endswith(".txt"):
                send_message(chat_id, render_body_text(f"{PEM['no']} Please upload a .txt file only."))
                return
            file_id = doc["file_id"]
            file_info = requests.get(f"{BASE_URL}/getFile?file_id={file_id}").json()
            file_path = file_info["result"]["file_path"]
            content = requests.get(f"{FILE_URL}{file_path}").text
            
            mode = "flags" if state == "wait_for_flag_txt" else "apps"
            count = 0
            
            if mode == "flags":
                for line in content.splitlines():
                    json_match = re.search(r'(\{.*\})', line)
                    if json_match:
                        try:
                            data = json.loads(json_match.group(1))
                            char = data.get("emoji")
                            eid = data.get("id")
                            
                            prefix_str = line[:json_match.start()].strip()
                            code_match = re.search(r'\((\d+)\)', prefix_str)
                            iso_match = re.search(r'\(([A-Za-z]+)\)', prefix_str)
                            
                            if code_match and iso_match and char and eid:
                                code = code_match.group(1)
                                iso = iso_match.group(1).upper()
                                name = prefix_str.replace(f"({code})", "").replace(f"({iso_match.group(1)})", "").replace(char, "").strip()
                                bot_settings["premium_flags"][code] = {"char": char, "iso": iso, "name": name, "id": eid}
                                count += 1
                        except: pass
            else:
                for line in content.splitlines():
                    json_match = re.search(r'(\{.*\})', line)
                    if json_match:
                        try:
                            data = json.loads(json_match.group(1))
                            char = data.get("emoji")
                            eid = data.get("id")
                            
                            name_part = line[:json_match.start()].strip()
                            name = name_part.replace(char, '').strip() if char else name_part
                            
                            if char and eid and name:
                                bot_settings["premium_apps"][name.upper()] = {"char": char, "id": eid, "name": name}
                                count += 1
                        except: pass
            
            _DIAL_CACHE["src"] = None
            save_db()
            send_message(chat_id, render_body_text(f"{PEM['ok']} Successfully loaded {count} Emojis!"), reply_markup=emoji_settings_keyboard())
            del user_states[chat_id]
            return

        elif state == "wait_for_broadcast":
            msg_id = msg["message_id"]
            send_message(chat_id, render_body_text(f"{PEM['ok']} Broadcast started..."))
            threading.Thread(target=broadcast_copymessage, args=(chat_id, msg_id)).start()
            del user_states[chat_id]
            return

        elif state == "wait_for_notice":
            # Keep a pointer to the admin's message; it is copied daily, so it must not be deleted.
            bot_settings["daily_notice"] = {"chat_id": chat_id, "msg_id": msg["message_id"]}
            save_db()
            send_message(chat_id, render_body_text(f"{PEM['ok']} Daily notice saved! It will be sent to all users every day at <b>9:00 PM</b> (Bangladesh).\n<i>Do not delete this message.</i>"))
            del user_states[chat_id]
            return

        elif state == "wait_for_txt" and "document" in msg:
            doc = msg["document"]
            if not doc["file_name"].endswith(".txt"):
                send_message(chat_id, render_body_text(f"{PEM['no']} Please upload a .txt file only."))
                return
            file_id = doc["file_id"]
            file_info = requests.get(f"{BASE_URL}/getFile?file_id={file_id}").json()
            file_path = file_info["result"]["file_path"]
            file_content = requests.get(f"{FILE_URL}{file_path}").text
            
            temp_data[chat_id] = {"numbers": file_content.splitlines(), "filename": doc["file_name"]}
            user_states[chat_id] = "wait_for_service"
            send_message(chat_id, render_body_text(f"{PEM['ok']} File received.\n\n📌 Enter the service name (e.g., WHATSAPP):"), reply_markup=get_cancel_kb())
            return

        elif state == "wait_for_service" and text:
            temp_data[chat_id]["service"] = text.upper()
            user_states[chat_id] = "wait_for_country"
            send_message(chat_id, render_body_text(f"{PEM['ok']} Service set.\n\n🌍 Enter the country name (e.g., YEMEN):"), reply_markup=get_cancel_kb())
            return

        elif state == "wait_for_country" and text:
            country = text.upper()
            service = temp_data[chat_id]["service"]
            raw_numbers = temp_data[chat_id]["numbers"]
            
            clean_nums = []
            for num in raw_numbers:
                num = num.strip()
                if num:
                    if not num.startswith('+'): num = '+' + num
                    clean_nums.append(num)
            
            batch_id = str(uuid.uuid4())[:8]
            number_batches[batch_id] = {"filename": temp_data[chat_id]["filename"], "service": service, "country": country, "numbers": [{"num": n, "shares": 0, "used_by": []} for n in clean_nums]}
            total_uploaded_stats += len(clean_nums)
            save_db()
            
            app_full_name, prem_app_html = get_service_info_html(service)
            prem_flag_html = get_flag_info_html(clean_nums[0]) if clean_nums else f"{PEM['world']} "
            
            broadcast_txt = f"➖➖➖➖➖➖➖➖\n《 NEW NUMBERS 》\n➖➖➖➖➖➖➖➖\n{prem_flag_html} {country} {prem_app_html} {service}\n➖➖➖➖➖➖➖➖\n📤 Total Added: <b>{len(clean_nums)}</b>\n➖➖➖➖➖➖➖➖\nUse /start to get your numbers!"
            broadcast_txt = render_body_text(broadcast_txt)
            
            send_message(chat_id, render_body_text(f"{PEM['ok']} Numbers added to local stock! Starting broadcast..."))
            
            def simple_broadcast(txt):
                b_session = requests.Session()
                url = f"{BASE_URL}/sendMessage"
                for u_id in list(all_known_users):
                    try:
                        b_session.post(url, json={"chat_id": u_id, "text": txt, "parse_mode": "HTML", "disable_web_page_preview": True}, timeout=5)
                    except: pass
                    time.sleep(0.035)
            threading.Thread(target=simple_broadcast, args=(broadcast_txt,)).start()
            
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_for_add_stex_key" and text:
            bot_settings["stex_keys"].append(text.strip())
            save_db()
            delete_message(chat_id, msg["message_id"])
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(f"✅ StexSMS API Key Added! Total Keys: {len(bot_settings.get('stex_keys', []))}"), reply_markup=stex_control_keyboard())
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_for_add_voltx_key" and text:
            bot_settings["voltx_keys"].append(text.strip())
            save_db()
            delete_message(chat_id, msg["message_id"])
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(f"✅ Voltx API Key Added! Total Keys: {len(bot_settings.get('voltx_keys', []))}"), reply_markup=voltx_control_keyboard())
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_for_api_cred" and text:
            pid = temp_data[chat_id]["pid"]
            new_key = text.strip()
            if pid == "tmp" and new_key.lower().startswith("bearer "):
                new_key = new_key[7:].strip()
            if pid == "ivas":
                if new_key.lower().startswith("bearer "):      # "Authorization: Bearer sk_live_..." may be pasted whole
                    new_key = new_key[7:].strip()
                _ivas_state["sig"] = None
            if pid == "uni":
                km = re.search(r'token=([^&\s]+)', new_key, re.I)      # the whole panel URL may be pasted: take the token out of it
                if km:
                    new_key = _tx_unquote(km.group(1)).strip()
                _uni_state["sig"] = None
            if pid == "nex":
                if new_key.lower().startswith("bearer "):      # "Authorization: Bearer <key>" may be pasted whole
                    new_key = new_key[7:].strip()
                km = re.search(r'client_key=([^&\s]+)', new_key, re.I)     # the whole request URL may be pasted: take the key out of it
                if km:
                    new_key = _tx_unquote(km.group(1)).strip()
                _nex_state["sig"] = None
                _nex_state["force"] = True
            if pid == "gts":
                if new_key.lower().startswith("bearer "):      # "Authorization: Bearer sk_..." may be pasted whole
                    new_key = new_key[7:].strip()
                km = re.search(r'token=([^&\s]+)', new_key, re.I)
                if km:
                    new_key = _tx_unquote(km.group(1)).strip()
                _gts_state["sig"] = None
                _gts_state["force"] = True
            if pid == "tx":
                km = re.search(r'apiKey=([^&\s]+)', new_key, re.I)     # the whole panel URL may be pasted: take the key out of it
                if km:
                    new_key = _tx_unquote(km.group(1)).strip()
                _tx_state["sig"] = None
            prov(pid)["key"] = new_key
            save_db()
            delete_message(chat_id, msg["message_id"])
            edit_message(chat_id, temp_data[chat_id]["msg_id"], api_prov_text(pid), reply_markup=api_prov_keyboard(pid))
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_api_quick" and text:
            key = text.strip()
            if key.lower().startswith("bearer "):
                key = key[7:].strip()
            delete_message(chat_id, msg["message_id"])
            mid = temp_data[chat_id]["msg_id"]
            del user_states[chat_id]
            temp_data[chat_id] = {"msg_id": mid, "qkey": key}
            edit_message(chat_id, mid, render_body_text("🔎 <b>Finding the panel...</b>"))
            found = api_quick_detect(key)
            if len(found) == 1:
                api_quick_apply(found[0], key)
                del temp_data[chat_id]
                edit_message(chat_id, mid, api_prov_text(found[0]), reply_markup=api_prov_keyboard(found[0]))
            else:
                names = found or [x for x in API_PROV_LABELS if x != "zenex"]
                note = "✅ This key works with more than one panel. Choose one:" if found else "⚠️ The panel could not be found by itself. Choose the panel for this key:"
                rows = [[{"text": API_PROV_LABELS[x], "icon_custom_emoji_id": "5336972142066047577", "callback_data": f"apiqpick_{x}", "style": "primary"}] for x in names]
                rows.append([{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "api_panels", "style": "danger"}])
                edit_message(chat_id, mid, render_body_text(note), reply_markup={"inline_keyboard": rows})
            return

        elif state == "wait_src_short" and text:
            pid = temp_data[chat_id]["pid"]
            name = re.sub(r"[~_\n]", " ", text.strip())[:10].strip()
            if name:
                bot_settings.setdefault("src_short", {})[pid] = name
                save_db()
            delete_message(chat_id, msg["message_id"])
            if pid in API_PROV_LABELS:
                edit_message(chat_id, temp_data[chat_id]["msg_id"], api_prov_text(pid), reply_markup=api_prov_keyboard(pid))
            else:
                edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(f"✅ Short name saved: <b>{html.escape(src_short(pid))}</b>"),
                             reply_markup=stex_control_keyboard() if pid == "stex" else voltx_control_keyboard())
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_src_limit" and text:
            pid = temp_data[chat_id]["pid"]
            m_lim = re.search(r"\d+", text)
            note = "❌ Send a number, e.g. 5 (0 = use the global NUM/REQ)."
            if m_lim:
                n_lim = max(0, min(int(m_lim.group()), SRC_LIMIT_MAX))
                lim_map = bot_settings.setdefault("src_limit", {})
                if n_lim:
                    lim_map[pid] = n_lim
                else:
                    lim_map.pop(pid, None)
                save_db()
                note = f"✅ Numbers at once saved: <b>{html.escape(src_limit_label(pid))}</b>"
            delete_message(chat_id, msg["message_id"])
            if pid in API_PROV_LABELS:
                edit_message(chat_id, temp_data[chat_id]["msg_id"], api_prov_text(pid), reply_markup=api_prov_keyboard(pid))
            else:
                edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(note),
                             reply_markup=stex_control_keyboard() if pid == "stex" else voltx_control_keyboard())
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_panel_base" and text:
            pid = temp_data[chat_id]["pid"]
            if pid in ("iprn", "ye", "shark"):
                if text.strip().lower() == "auto":
                    prov(pid)["base"] = {"iprn": IPRN_BASE, "ye": YE_BASE, "shark": SHARK_BASE}[pid]
                else:
                    m_url = re.match(r'^\s*(https?://)?([^/\s]+)(/[^\s?#]*)?', text)
                    if m_url:
                        path = (m_url.group(3) or "").rstrip("/") or ("" if pid == "shark" else "/api")
                        prov(pid)["base"] = (m_url.group(1) or ("http://" if pid == "shark" else "https://")) + m_url.group(2) + path
                {"iprn": _iprn_state, "ye": _ye_state, "shark": _shark_state}[pid]["sig"] = None
                save_db()
            delete_message(chat_id, msg["message_id"])
            edit_message(chat_id, temp_data[chat_id]["msg_id"], api_prov_text(pid), reply_markup=api_prov_keyboard(pid))
            del user_states[chat_id]
            del temp_data[chat_id]
        elif state == "wait_tmp_base" and text:
            m_url = re.match(r'^\s*(https?://)?([^/\s]+)', text)
            if m_url:
                prov("tmp")["base"] = (m_url.group(1) or "https://") + m_url.group(2)
                _tmp_state["sig"] = None      # listener restarts from "now" with the new address
                save_db()
            delete_message(chat_id, msg["message_id"])
            edit_message(chat_id, temp_data[chat_id]["msg_id"], api_prov_text("tmp"), reply_markup=api_prov_keyboard("tmp"))
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_ivas_services" and text:
            names = [x for x in re.split(r'[,\n;|]+', text) if x.strip()]
            delete_message(chat_id, msg["message_id"])
            try:
                added, countries = ivas_add_pool_services(names)
                note = f"✅ {added} service(s) added for {countries} countr{'y' if countries == 1 else 'ies'} of the IVAS pool. Users can pick them in Get Number now."
                if not countries:
                    note = "❌ The numbers list could not be read, so no country was found. Check the API key (Test Connection), then try again."
                save_db()
            except Exception as exc:
                note = "❌ " + ivas_clean(f"{type(exc).__name__}: {exc}")[:150]
            send_message(chat_id, render_body_text(html.escape(note)))
            edit_message(chat_id, temp_data[chat_id]["msg_id"], api_prov_text("ivas"), reply_markup=api_prov_keyboard("ivas"))
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_nex_services" and text:
            names = [x for x in re.split(r'[,\n;|]+', text) if x.strip()]
            delete_message(chat_id, msg["message_id"])
            try:
                added, countries = nex_add_pool_services(names)
                note = f"✅ {added} service(s) added for {countries} countr{'y' if countries == 1 else 'ies'} of the Nexor SMS pool. Users can pick them in Get Number now."
                if not countries:
                    note = "❌ No number is known yet. Check the key (Test Connection), press Refresh Pool, then try again."
                save_db()
            except Exception as exc:
                note = "❌ " + nex_clean(f"{type(exc).__name__}: {exc}")[:150]
            send_message(chat_id, render_body_text(html.escape(note)))
            edit_message(chat_id, temp_data[chat_id]["msg_id"], api_prov_text("nex"), reply_markup=api_prov_keyboard("nex"))
            del user_states[chat_id]
            del temp_data[chat_id]

        elif state == "wait_uni_services" and text:
            names = [x for x in re.split(r'[,\n;|]+', text) if x.strip()]
            delete_message(chat_id, msg["message_id"])
            try:
                added, countries = uni_add_pool_services(names)
                note = f"✅ {added} service(s) added for {countries} countr{'y' if countries == 1 else 'ies'} of the UniSMS pool. Users can pick them in Get Number now."
                if not countries:
                    note = "❌ No number is known yet: the pool is learned from received SMS. Check the token (Test Connection), wait for some SMS, then try again."
                save_db()
            except Exception as exc:
                note = "❌ " + uni_clean(f"{type(exc).__name__}: {exc}")[:150]
            send_message(chat_id, render_body_text(html.escape(note)))
            edit_message(chat_id, temp_data[chat_id]["msg_id"], api_prov_text("uni"), reply_markup=api_prov_keyboard("uni"))
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_gts_services" and text:
            names = [x for x in re.split(r'[,\n;|]+', text) if x.strip()]
            delete_message(chat_id, msg["message_id"])
            try:
                added, countries = gts_add_pool_services(names)
                note = f"✅ {added} service(s) added for {countries} countr{'y' if countries == 1 else 'ies'} of the GTS SMS pool. Users can pick them in Get Number now."
                if not countries:
                    note = "❌ The numbers list could not be read, so no country was found. Check the token (Test Connection), then try again."
                save_db()
            except Exception as exc:
                note = "❌ " + gts_clean(f"{type(exc).__name__}: {exc}")[:150]
            send_message(chat_id, render_body_text(html.escape(note)))
            edit_message(chat_id, temp_data[chat_id]["msg_id"], api_prov_text("gts"), reply_markup=api_prov_keyboard("gts"))
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_tx_url" and text:
            kind = temp_data[chat_id].get("kind")
            p_tx = prov("tx")
            raw_url = text.strip()
            field = "nums_path" if kind == "nums" else "msgs_path"
            if raw_url.lower() in ("auto", "default", "reset", "0"):
                p_tx[field] = ""
            else:
                has_host = bool(re.match(r'^https?://', raw_url, re.I))
                sp = _tx_urlsplit(raw_url if has_host else "https://placeholder" + ("" if raw_url.startswith("/") else "/") + raw_url)
                if sp.path.strip("/"):
                    p_tx[field] = "/" + sp.path.strip("/")
                if has_host and sp.netloc:
                    p_tx["base"] = f"{sp.scheme}://{sp.netloc}"
                km = re.search(r'(?:^|&)apiKey=([^&]+)', sp.query, re.I)
                if km and not p_tx.get("key"):
                    p_tx["key"] = _tx_unquote(km.group(1)).strip()
            _tx_state["sig"] = None
            save_db()
            delete_message(chat_id, msg["message_id"])      # the pasted link may hold the API key
            edit_message(chat_id, temp_data[chat_id]["msg_id"], api_prov_text("tx"), reply_markup=api_prov_keyboard("tx"))
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_tx_services" and text:
            names = [x for x in re.split(r'[,\n;|]+', text) if x.strip()]
            delete_message(chat_id, msg["message_id"])
            try:
                added, countries = tx_add_pool_services(names)
                note = f"✅ {added} service(s) added for {countries} countr{'y' if countries == 1 else 'ies'} of the Teleroutex pool. Users can pick them in Get Number now."
                if not countries:
                    note = "❌ The numbers list could not be read, so no country was found. Check the API key / Numbers URL (Test Connection), then try again."
                save_db()
            except Exception as exc:
                note = "❌ " + tx_clean(f"{type(exc).__name__}: {exc}")[:150]
            send_message(chat_id, render_body_text(html.escape(note)))
            edit_message(chat_id, temp_data[chat_id]["msg_id"], api_prov_text("tx"), reply_markup=api_prov_keyboard("tx"))
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_zenex_email" and text:
            temp_data[chat_id]["email"] = text.strip()
            user_states[chat_id] = "wait_zenex_pass"
            delete_message(chat_id, msg["message_id"])
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text("📝 Ekhon Zenex account er <b>password</b> din:"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "apiv_zenex", "style": "danger"}]]})
            return

        elif state == "wait_zenex_pass" and text:
            prov("zenex")["login"] = {"email": temp_data[chat_id]["email"], "password": text.strip()}
            save_db()
            delete_message(chat_id, msg["message_id"])  # don't leave the password in chat
            edit_message(chat_id, temp_data[chat_id]["msg_id"], api_prov_text("zenex"), reply_markup=api_prov_keyboard("zenex"))
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_aps_name" and text:
            pid = temp_data[chat_id]["pid"]
            srv = text.strip().upper()
            if srv:
                prov(pid)["services"].setdefault(srv, {})
                save_db()
            delete_message(chat_id, msg["message_id"])
            vtxt, vkb = apx_srv_list_view(pid)
            edit_message(chat_id, temp_data[chat_id]["msg_id"], vtxt, reply_markup=vkb)
            user_states.pop(chat_id, None)
            temp_data.pop(chat_id, None)
            return

        elif state == "wait_apc_name" and text:
            pid, si = temp_data[chat_id]["pid"], temp_data[chat_id]["si"]
            srvs = apx_services(pid)
            cnt = text.strip()
            if cnt and 0 <= si < len(srvs):
                prov(pid)["services"][srvs[si]].setdefault(cnt, [])
                save_db()
            delete_message(chat_id, msg["message_id"])
            view = apx_srv_view(pid, si) or apx_srv_list_view(pid)
            edit_message(chat_id, temp_data[chat_id]["msg_id"], view[0], reply_markup=view[1])
            user_states.pop(chat_id, None)
            temp_data.pop(chat_id, None)
            return

        elif state == "wait_apr_addr" and text:
            pid, si, ci = temp_data[chat_id]["pid"], temp_data[chat_id]["si"], temp_data[chat_id]["ci"]
            srvs = apx_services(pid)
            new_range = re.sub(r"\D", "", text.strip())
            if new_range and 0 <= si < len(srvs):
                cnts = sorted(prov(pid)["services"][srvs[si]].keys())
                if 0 <= ci < len(cnts):
                    rngs = prov(pid)["services"][srvs[si]][cnts[ci]]
                    if new_range not in rngs:
                        rngs.append(new_range)
                    srch = prov(pid)["search"]
                    # With an allow-list active, the new range must be allowed too (empty list already allows all).
                    if srch and new_range not in srch:
                        srch.append(new_range)
                    save_db()
            delete_message(chat_id, msg["message_id"])
            view = apx_cnt_view(pid, si, ci) or apx_srv_list_view(pid)
            edit_message(chat_id, temp_data[chat_id]["msg_id"], view[0], reply_markup=view[1])
            user_states.pop(chat_id, None)
            temp_data.pop(chat_id, None)
            return

        elif state == "wait_aps_search" and text:
            pid = temp_data[chat_id]["pid"]
            code = re.sub(r"\D", "", text.strip())
            if code and code not in prov(pid)["search"]:
                prov(pid)["search"].append(code)
                save_db()
            delete_message(chat_id, msg["message_id"])
            vtxt, vkb = apx_search_view(pid)
            edit_message(chat_id, temp_data[chat_id]["msg_id"], vtxt, reply_markup=vkb)
            user_states.pop(chat_id, None)
            temp_data.pop(chat_id, None)
            return

        elif state == "wait_for_add_sc" and text:
            code = text.strip().replace("+", "")
            if "search_countries" not in bot_settings: bot_settings["search_countries"] = []
            bot_settings["search_countries"].append(code)
            save_db()
            delete_message(chat_id, msg["message_id"])
            kb = []
            for idx, c in enumerate(bot_settings.get("search_countries", [])):
                kb.append([{"text": f"❌ Delete {c}", "callback_data": f"del_sc_{idx}", "style": "danger"}])
            kb.append([{"text": "➕ Add Country Code", "callback_data": "add_search_country", "style": "success"}])
            kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "stex_control", "style": "primary"}])
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text("🌍 <b>Allowed Search Countries:</b>\nOnly these country codes will be allowed in Search Number."), reply_markup={"inline_keyboard": kb})
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_for_add_vsc" and text:
            code = text.strip().replace("+", "")
            if "voltx_search_countries" not in bot_settings: bot_settings["voltx_search_countries"] = []
            bot_settings["voltx_search_countries"].append(code)
            save_db()
            delete_message(chat_id, msg["message_id"])
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": temp_data[chat_id]["msg_id"]}, "data": "voltx_search_country", "id": "internal"})
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_nx_srv_name" and text:
            srv = text.strip().upper()
            if "stex_services" not in bot_settings: bot_settings["stex_services"] = {}
            if srv not in bot_settings["stex_services"]: bot_settings["stex_services"][srv] = {}
            save_db()
            delete_message(chat_id, msg["message_id"])
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": temp_data[chat_id]["msg_id"]}, "data": "manage_stex_srv", "id": "internal"})
            del user_states[chat_id]
            return

        elif state == "wait_nx_cnt_name" and text:
            cnt = text.strip()
            srv = temp_data[chat_id]["srv"]
            if cnt not in bot_settings["stex_services"][srv]: bot_settings["stex_services"][srv][cnt] = []
            save_db()
            delete_message(chat_id, msg["message_id"])
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": temp_data[chat_id]["msg_id"]}, "data": f"nx_srv_{srv}", "id": "internal"})
            del user_states[chat_id]
            return

        elif state == "wait_nx_addr" and text:
            srv, cnt = temp_data[chat_id]["srv"], temp_data[chat_id]["cnt"]
            new_range = text.strip().replace("+", "")
            
            if new_range not in bot_settings["stex_services"][srv][cnt]:
                bot_settings["stex_services"][srv][cnt].append(new_range)
                
                if "search_countries" not in bot_settings:
                    bot_settings["search_countries"] = []
                if new_range not in bot_settings["search_countries"]:
                    bot_settings["search_countries"].append(new_range)
                    
                save_db()
                
            delete_message(chat_id, msg["message_id"])
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": temp_data[chat_id]["msg_id"]}, "data": f"nx_cnt_{srv}_{cnt}", "id": "internal"})
            del user_states[chat_id]
            return

        elif state == "wait_vx_srv_name" and text:
            srv = text.strip().upper()
            if "voltx_services" not in bot_settings: bot_settings["voltx_services"] = {}
            if srv not in bot_settings["voltx_services"]: bot_settings["voltx_services"][srv] = {}
            save_db()
            delete_message(chat_id, msg["message_id"])
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": temp_data[chat_id]["msg_id"]}, "data": "manage_voltx_srv", "id": "internal"})
            del user_states[chat_id]
            return

        elif state == "wait_vx_cnt_name" and text:
            cnt = text.strip()
            srv = temp_data[chat_id]["srv"]
            if cnt not in bot_settings["voltx_services"][srv]: bot_settings["voltx_services"][srv][cnt] = []
            save_db()
            delete_message(chat_id, msg["message_id"])
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": temp_data[chat_id]["msg_id"]}, "data": f"vx_srv_{srv}", "id": "internal"})
            del user_states[chat_id]
            return

        elif state == "wait_vx_addr" and text:
            srv, cnt = temp_data[chat_id]["srv"], temp_data[chat_id]["cnt"]
            new_range = text.strip().replace("+", "")
            
            if new_range not in bot_settings["voltx_services"][srv][cnt]:
                bot_settings["voltx_services"][srv][cnt].append(new_range)
                
                if "voltx_search_countries" not in bot_settings:
                    bot_settings["voltx_search_countries"] = []
                if new_range not in bot_settings["voltx_search_countries"]:
                    bot_settings["voltx_search_countries"].append(new_range)
                    
                save_db()
                
            delete_message(chat_id, msg["message_id"])
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": temp_data[chat_id]["msg_id"]}, "data": f"vx_cnt_{srv}_{cnt}", "id": "internal"})
            del user_states[chat_id]
            return

        elif state == "wait_for_add_wm" and text:
            bot_settings["w_methods"].append(text.strip())
            save_db()
            delete_message(chat_id, msg["message_id"])
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text("💳 <b>WITHDRAWAL METHODS</b>\n\nManage your withdrawal methods below:"), reply_markup=w_methods_keyboard())
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_for_add_fj" and text:
            ch = parse_chat_id(text)
            delete_message(chat_id, msg["message_id"])
            # Bot API can't resolve "t.me/+..." invite links, and getChatMember needs the bot to be admin.
            error = None
            if ch.startswith("@+"):
                error = "Private invite links can't be checked. Send the channel's numeric ID (-100...) instead."
            elif ch in bot_settings["fj_channels"]:
                error = "This channel is already added."
            elif not api_call("getChat", {"chat_id": ch}).get("ok"):
                error = "Channel not found. Check the username / ID."
            elif not api_call("getChatMember", {"chat_id": ch, "user_id": int(TOKEN.split(":")[0])}).get("ok"):
                error = f"Make the bot ADMIN in {html.escape(ch)} first, then send it again."
            if error:
                edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(f"❌ {error}\n\n📝 Send Channel Username or numeric ID:"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_fj", "style": "danger"}]]})
                return  # stay in this state so the admin can retry
            bot_settings["fj_channels"].append(ch)
            save_db()
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text("🔗 <b>FORCE JOIN SYSTEM</b>\nManage channels below:\n<i>(Note: For private links, use numeric IDs like -100...)</i>"), reply_markup=fj_settings_keyboard())
            del user_states[chat_id]
            del temp_data[chat_id]
            return
            
        elif state == "wait_for_add_adm" and text:
            if text.isdigit():
                bot_settings["admins"].append(int(text))
                save_db()
            delete_message(chat_id, msg["message_id"])
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text("👥 <b>ADMIN MANAGEMENT</b>\nManage your bot admins below:"), reply_markup=admin_settings_keyboard())
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state in ("wait_demo_int", "wait_demo_svc", "wait_demo_iso") and text and is_admin(chat_id):
            c = _demo_cfg()
            vals = [x.strip() for x in re.split(r"[,\n]", text) if x.strip()]
            err = ""
            if state == "wait_demo_int":
                try:
                    v = int(text.strip())
                    if v < 5:
                        raise ValueError
                    c["interval"] = v
                except ValueError:
                    err = "❌ Send a number of seconds (minimum 5), e.g. <b>60</b>."
            elif state == "wait_demo_svc":
                if vals:
                    c["services"] = [v.upper() for v in vals]
                else:
                    err = "❌ Send at least one service, e.g. <b>FACEBOOK,WHATSAPP</b>."
            else:
                iso_list = []
                for v in vals:
                    info = lookup_country(v)
                    iso = (info or {}).get("iso") or ""
                    if iso and iso not in iso_list:
                        iso_list.append(iso)
                if iso_list:
                    c["countries"] = iso_list
                else:
                    err = "❌ No valid country found. Send ISO codes like <b>US,BD,RU</b>."
            delete_message(chat_id, msg["message_id"])
            if err:
                send_message(chat_id, render_body_text(err))
                return
            save_db()
            edit_message(chat_id, temp_data.get(chat_id, {}).get("msg_id"), demo_view_text(), reply_markup=demo_view_kb())
            user_states.pop(chat_id, None); temp_data.pop(chat_id, None)
            return

        elif state.startswith("wait_ph_") and text and is_admin(chat_id):
            ph_handle_input(chat_id, msg, state, text)
            return

        elif state in ("wait_fwd_c", "wait_fwd_s") and text and is_admin(chat_id):
            c = _fwd_cfg()
            vals = [x.strip() for x in re.split(r"[,\n]", text) if x.strip()]
            if any(v.upper() == "ALL" for v in vals): vals = []
            elif state == "wait_fwd_c":
                iso_list = []
                for v in vals:
                    info = lookup_country(v)
                    iso = (info or {}).get("iso") or (v.upper() if len(v) == 2 and v.isalpha() else "")
                    if iso and iso not in iso_list: iso_list.append(iso)
                if not iso_list:
                    delete_message(chat_id, msg["message_id"])
                    send_message(chat_id, render_body_text("❌ No valid country found. Send ISO codes like <b>BD,US,IN</b> or send <b>ALL</b>."))
                    return
                vals = iso_list
            c["countries" if state == "wait_fwd_c" else "services"] = vals
            save_db()
            delete_message(chat_id, msg["message_id"])
            edit_message(chat_id, temp_data.get(chat_id, {}).get("msg_id"), fwd_view_text(), reply_markup=fwd_view_kb())
            user_states.pop(chat_id, None); temp_data.pop(chat_id, None)
            return

        elif state == "wait_for_add_fw_id" and text:
            new_ref = normalize_chat_ref(text) or text.strip()
            _ok, _cid, _title, _note = check_chat_access(new_ref)
            _result = ""
            if _ok:
                _save_ref = _group_ref_to_save(new_ref, _cid)
                if _save_ref.lower() not in [str(g.get("chat_id", "")).lower() for g in bot_settings["fw_groups"]]:
                    bot_settings["fw_groups"].append({"chat_id": _save_ref, "buttons": []})
                    _result = f"\n\n{SYS_OK} <b>{html.escape(str(_title), quote=False)}</b> added - the bot can post there."
                else:
                    _result = "\n\n" + SYS_WARN + " This group was already added."
                save_db()
                system_status_text(force=True)
            else:
                _result = f"\n\n{SYS_BAD} <b>Group NOT added</b>\n<i>{html.escape(str(_note), quote=False)}</i>\n\nAdd the bot to the group, make it ADMIN (Post messages), then try again."
            delete_message(chat_id, msg["message_id"])
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(otp_mgmt_text() + _result), reply_markup=otp_groups_list_keyboard())
            del user_states[chat_id]
            del temp_data[chat_id]
            return
            
        elif state == "gb_input" and (text or msg.get("entities")) and is_admin(chat_id):
            info = temp_data.get(chat_id, {})
            idx, b_idx, field, gb_msg = info.get("gb_idx"), info.get("gb_b"), info.get("gb_field"), info.get("msg_id")
            if field not in GB_PROMPTS or gb_get(idx, b_idx) is None:
                user_states.pop(chat_id, None)
                temp_data.pop(chat_id, None)
                return
            ok, err = gb_apply_input(idx, b_idx, field, msg, text)
            delete_message(chat_id, msg.get("message_id"))
            if ok:
                user_states.pop(chat_id, None)
                temp_data.pop(chat_id, None)
                t, k = gb_edit_view(idx, b_idx)
                edit_message(chat_id, gb_msg, t, reply_markup=k)
            else:
                edit_message(chat_id, gb_msg, render_body_text(GB_PROMPTS[field] + f"\n\n❌ {err}"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"gbe_{idx}_{b_idx}", "style": "danger"}]]})
            return

        elif state == "wait_for_add_fw_btn" and text:
            fw_idx = temp_data[chat_id]["fw_idx"]
            if "-" in text:
                parts = text.split("-", 1)
                btn_text = parts[0].strip()
                btn_url = parts[1].strip()
                
                emoji_id = None
                emoji_char = ""
                for ent in msg.get("entities", []):
                    if ent.get("type") == "custom_emoji":
                        emoji_id = ent.get("custom_emoji_id")
                        offset = ent.get("offset", 0)
                        length = ent.get("length", 0)
                        b_text = text.encode('utf-16-le')
                        emoji_char = b_text[offset*2:(offset+length)*2].decode('utf-16-le')
                        break
                
                if emoji_char:
                    btn_text = btn_text.replace(emoji_char, "").strip()
                    
                btn_data = {"text": btn_text, "url": btn_url}
                if emoji_id:
                    btn_data["icon_custom_emoji_id"] = emoji_id
                    
                bot_settings["fw_groups"][fw_idx]["buttons"].append(btn_data)
                save_db()
            delete_message(chat_id, msg["message_id"])
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(f"🛡 <b>Manage Group:</b> {bot_settings['fw_groups'][fw_idx]['chat_id']}"), reply_markup=specific_fw_group_keyboard(fw_idx))
            del user_states[chat_id]
            del temp_data[chat_id]
            return
            
        elif state == "wait_for_channel_link" and text:
            bot_settings["channel_link"] = text.strip()
            save_db()
            delete_message(chat_id, msg["message_id"])
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text("🛡 <b>OTP GROUP MANAGEMENT</b>\nChannel button link updated."), reply_markup=otp_groups_list_keyboard())
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state in ("wait_for_sell_msg", "wait_for_sell_link") and text:
            bot_settings["sell_msg" if state == "wait_for_sell_msg" else "sell_group_link"] = text.strip()
            save_db()
            delete_message(chat_id, msg["message_id"])
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text("🛡 <b>OTP GROUP MANAGEMENT</b>\nUpdated."), reply_markup=otp_groups_list_keyboard())
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_for_otp_link" and text:
            new_link = _fix_url(text)
            delete_message(chat_id, msg["message_id"])
            if not new_link:
                edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text("❌ Invalid link.\nSend it like <code>https://t.me/yourgroup</code> or <code>@yourgroup</code>:"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_otp_groups", "style": "danger"}]]})
                return
            bot_settings["otp_link"] = new_link
            bot_settings["otp_link_v2"] = True
            save_db()
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(otp_mgmt_text("✅ OTP Group link updated.")), reply_markup=otp_groups_list_keyboard())
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_for_panel_name" and text:
            p_name = text.strip()
            t_key = temp_data[chat_id].get("add_type", "api")
            msg_id = temp_data[chat_id]["msg_id"]
            delete_message(chat_id, msg["message_id"])
            
            if t_key == "logc":
                user_states[chat_id] = "wait_for_cpanel_url"
                temp_data[chat_id] = {"msg_id": msg_id, "p_data": {
                    "name": p_name, "type": "Auto Captcha Panel", "status": "ON", "records": 0, "login_status": "⏳ Pending First Login"
                }}
                edit_message(chat_id, msg_id, render_body_text("1️⃣ <b>Login URL</b>\n➡️ Enter the panel login link:"), reply_markup=get_cancel_kb())
                return
            else:
                bot_settings["panels"].append({
                    "name": p_name, "type": "API Panel", "status": "OFF", "api_url": "", "token": "", "records": 0
                })
                save_db()
                handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": "manage_api_panels", "id": "internal"})
                if chat_id in user_states: del user_states[chat_id]
                if chat_id in temp_data: del temp_data[chat_id]
                return

        elif state == "wait_for_p_api" and text:
            idx = temp_data[chat_id]["p_idx"]
            bot_settings["panels"][idx]["api_url"] = text.strip()
            save_db()
            delete_message(chat_id, msg["message_id"])
            p = bot_settings["panels"][idx]
            ui_text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>Type:</b> {p['type']}\n<b>Status:</b> {'🟢 Monitoring' if p['status'] == 'ON' else '🔴 Stopped'}\n<b>API URL:</b> <code>{p.get('api_url', 'None')}</code>\n<b>Token:</b> <code>{p.get('token', 'None')}</code>"
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(ui_text), reply_markup=panel_config_keyboard(idx))
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_for_p_tok" and text:
            idx = temp_data[chat_id]["p_idx"]
            bot_settings["panels"][idx]["token"] = text.strip()
            save_db()
            delete_message(chat_id, msg["message_id"])
            p = bot_settings["panels"][idx]
            ui_text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>Type:</b> {p['type']}\n<b>Status:</b> {'🟢 Monitoring' if p['status'] == 'ON' else '🔴 Stopped'}\n<b>API URL:</b> <code>{p.get('api_url', 'None')}</code>\n<b>Token:</b> <code>{p.get('token', 'None')}</code>"
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(ui_text), reply_markup=panel_config_keyboard(idx))
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_for_p_fapi" and text:
            idx = temp_data[chat_id]["p_idx"]
            bot_settings["panels"][idx]["full_api_url"] = text.strip()
            save_db()
            delete_message(chat_id, msg["message_id"])
            p = bot_settings["panels"][idx]
            ui_text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>Type:</b> {p['type']}\n<b>Status:</b> {'🟢 Monitoring' if p['status'] == 'ON' else '🔴 Stopped'}\n<b>API URL:</b> <code>{p.get('api_url', 'None')}</code>\n<b>Full API URL:</b> <code>{p.get('full_api_url', 'None')}</code>"
            edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(ui_text), reply_markup=panel_config_keyboard(idx))
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_for_p_rec" and text:
            if text.isdigit():
                idx = temp_data[chat_id]["p_idx"]
                bot_settings["panels"][idx]["records"] = int(text)
                save_db()
                delete_message(chat_id, msg["message_id"])
                p = bot_settings["panels"][idx]
                
                ui_text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>Type:</b> {p['type']}\n<b>Status:</b> {'🟢 Monitoring' if p['status'] == 'ON' else '🔴 Stopped'}\n<b>API URL:</b> <code>{p.get('api_url', 'None')}</code>\n<b>Token:</b> <code>{p.get('token', 'None')}</code>"
                edit_message(chat_id, temp_data[chat_id]["msg_id"], render_body_text(ui_text), reply_markup=panel_config_keyboard(idx))
            else:
                send_message(chat_id, render_body_text("❌ Please enter a valid number! Try again."), reply_markup=get_cancel_kb())
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "live_support":
            if not ls_enabled():
                user_states.pop(chat_id, None)
                send_message(chat_id, render_body_text("ℹ️ Live Support is off right now. Please use the Support button."), reply_markup=main_menu(chat_id))
                return
            if not ls_rate_ok(str(chat_id)):
                send_message(chat_id, render_body_text("⏳ You are sending messages too fast. Please wait a moment."))
                return
            if ls_forward_to_admins(msg):
                send_message(chat_id, render_body_text("✅ <b>Message sent to support!</b>\nAn admin will reply here soon. You can send more messages."),
                             reply_markup={"inline_keyboard": [[{"text": "End Chat", "icon_custom_emoji_id": "6224185666704511761", "callback_data": "ls_uend", "style": "danger"}]]})
            else:
                send_message(chat_id, render_body_text("❌ Could not send your message. Please try again later."))
            return

        elif state == "ls_reply" and is_admin(chat_id):
            target = temp_data.get(chat_id, {}).get("ls_uid")
            user_states.pop(chat_id, None)
            temp_data.pop(chat_id, None)
            if target:
                ok = ls_send_reply(chat_id, msg, target)
                send_message(chat_id, render_body_text(f"✅ Reply sent to <code>{target}</code>!" if ok else "❌ Could not send the reply (the user may have blocked the bot)."))
            return

        elif state in ("wait_tm_key", "wait_tm_url") and text and is_admin(chat_id):
            cfg = get_temp_mail_cfg()
            cfg["api_key" if state == "wait_tm_key" else "api_url"] = text.strip()
            save_db()
            tm_msg = temp_data.get(chat_id, {}).get("msg_id")
            delete_message(chat_id, msg.get("message_id"))
            user_states.pop(chat_id, None)
            temp_data.pop(chat_id, None)
            t, k = tm_admin_view()
            edit_message(chat_id, tm_msg, t, reply_markup=k)
            return

        elif state == "wait_restore_file" and is_admin(chat_id):
            cancel = {"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "bk_menu", "style": "danger"}]]}
            doc = msg.get("document")
            if not doc:
                send_message(chat_id, render_body_text("❌ Please send the backup <b>file</b> (.json)."), reply_markup=cancel)
                return
            if int(doc.get("file_size", 0) or 0) > 20 * 1024 * 1024:
                send_message(chat_id, render_body_text("❌ The file is over 20 MB; Telegram bots cannot download it."), reply_markup=cancel)
                return
            try:
                info = requests.get(f"{BASE_URL}/getFile", params={"file_id": doc["file_id"]}, timeout=30).json()
                raw = requests.get(f"{FILE_URL}{info['result']['file_path']}", timeout=120).content
                bdata = _bk_decode(json.loads(raw.decode("utf-8")))
            except Exception as exc:
                send_message(chat_id, render_body_text(f"❌ Could not read the file. Send a correct backup file.\n<code>{html.escape(str(exc))[:200]}</code>"), reply_markup=cancel)
                return
            if not isinstance(bdata, dict) or bdata.get("type") != BACKUP_TYPE:
                send_message(chat_id, render_body_text("❌ This is not a backup file of this bot."), reply_markup=cancel)
                return
            fsd = bdata.get("firestore", {}) or {}
            bk_pending[chat_id] = bdata
            user_states.pop(chat_id, None)
            temp_data.pop(chat_id, None)
            send_message(chat_id, render_body_text(
                f"📥 <b>Backup checked</b>\n{DIVIDER}\n🕒 Created: {html.escape(str(bdata.get('created', '?')))}\n🤖 Bot: {html.escape(str(bdata.get('bot_username', '?')))}\n"
                f"👥 Users: {len(fsd.get('users', {}) or {}) or len(bdata.get('users_list', []))}\n📂 Number files: {len((bdata.get('local_db', {}) or {}).get('number_batches', {}) or {})}\n{DIVIDER}\n"
                "Restoring replaces your current data with this backup."), reply_markup={"inline_keyboard": [
                [{"text": "Yes, Restore", "icon_custom_emoji_id": "6217575613251719126", "callback_data": "bk_yes", "style": "success"}],
                [{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "bk_menu", "style": "danger"}]]})
            return

        elif state == "wait_mask_text" and text and is_admin(chat_id):
            mask_msg = temp_data.get(chat_id, {}).get("msg_id")
            delete_message(chat_id, msg.get("message_id"))
            clean = text.strip()
            if not clean or len(clean) > 12 or "\n" in clean or "http" in clean.lower() or "t.me" in clean.lower():
                edit_message(chat_id, mask_msg, render_body_text("❌ Up to 12 characters, one line, no links. Send again:"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "mask_menu", "style": "danger"}]]})
            else:
                bot_settings["mask_text"] = clean
                save_db()
                user_states.pop(chat_id, None)
                temp_data.pop(chat_id, None)
                t, k = mask_view()
                edit_message(chat_id, mask_msg, t, reply_markup=k)
            return

        elif state == "bds_restore" and is_admin(chat_id):
            cancel_kb = {"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "bds_home", "style": "danger"}]]}
            doc = msg.get("document")
            if not doc or not str(doc.get("file_name", "")).lower().endswith(".json") or doc.get("file_size", 0) > 200000:
                send_message(chat_id, render_body_text("❌ Please send the <b>.json</b> backup file (max 200 KB)."), reply_markup=cancel_kb)
                return
            try:
                info = requests.get(f"{BASE_URL}/getFile", params={"file_id": doc["file_id"]}, timeout=20).json()
                raw = requests.get(f"{FILE_URL}{info['result']['file_path']}", timeout=20).content
            except Exception:
                send_message(chat_id, render_body_text("❌ Could not download the file. Please send it again."), reply_markup=cancel_kb)
                return
            design, ignored, err = bds_validate_backup(raw)
            if err:
                send_message(chat_id, render_body_text(f"❌ {err}"), reply_markup=cancel_kb)
                return
            bds_pending[chat_id] = design
            user_states.pop(chat_id, None)
            temp_data.pop(chat_id, None)
            note = f"\n({ignored} invalid items were ignored)" if ignored else ""
            send_message(chat_id, render_body_text(f"📥 <b>Backup checked</b>\n\n{len(design)} customised buttons found.{note}\n\nRestoring replaces your current button designs."), reply_markup={"inline_keyboard": [
                [{"text": "Yes, Restore", "icon_custom_emoji_id": "6217575613251719126", "callback_data": "bds_rsy", "style": "success"}],
                [{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "bds_home", "style": "danger"}]]})
            return

        elif state == "bds_input" and (text or msg.get("entities")) and is_admin(chat_id):
            info = temp_data.get(chat_id, {})
            bid, field, msg_id_to_edit = info.get("bd_id"), info.get("bd_field"), info.get("msg_id")
            if bid not in BTN_CATALOG or field not in ("text", "emoji"):
                user_states.pop(chat_id, None)
                temp_data.pop(chat_id, None)
                return
            ok, err = bds_apply_input(bid, field, msg, msg.get("text", ""))
            delete_message(chat_id, msg.get("message_id"))
            if ok:
                user_states.pop(chat_id, None)
                temp_data.pop(chat_id, None)
                edit_message(chat_id, msg_id_to_edit, bds_detail_text(bid), reply_markup=bds_detail_kb(bid))
            else:
                edit_message(chat_id, msg_id_to_edit, bds_prompt(bid, field) + f"\n\n❌ {err}", reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"bds_b_{bid}", "style": "danger"}]]})
            return

        elif state == "lbs_input" and text and is_admin(chat_id):
            field = temp_data.get(chat_id, {}).get("lb_field")
            msg_id_to_edit = temp_data.get(chat_id, {}).get("msg_id")
            if field not in LB_PROMPTS:
                user_states.pop(chat_id, None)
                temp_data.pop(chat_id, None)
                return
            lbk = ADMIN_LB_KIND.get(chat_id, "weekly")
            ok, err = lb_apply_input(field, text, lbk)
            delete_message(chat_id, msg.get("message_id"))
            if ok:
                user_states.pop(chat_id, None)
                temp_data.pop(chat_id, None)
                edit_message(chat_id, msg_id_to_edit, lb_settings_text(lbk), reply_markup=lb_settings_keyboard(lbk))
            else:
                edit_message(chat_id, msg_id_to_edit, render_body_text(LB_PROMPTS[field] + f"\n\n❌ {err}"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "lbs_menu", "style": "danger"}]]})
            return

        elif state == "set_dxa":
            msg_id = temp_data[chat_id]["msg_id"]
            key = temp_data[chat_id]["key"]
            try:
                _dxa_note = ""
                if key in ["min_withdraw", "otp_reward", "refer_reward"]: bot_settings[key] = round(parse_amount(text), 4)
                elif key in ["cooldown", "num_req", "num_share", "dup_window"]: bot_settings[key] = max(0, int(text))
                elif key == "w_group":
                    _v = text.strip()
                    if _v.lower() in ("off", "none", "0", "-", "remove"):
                        bot_settings[key] = ""
                        _dxa_note = f"\n\n{SYS_WARN} Withdraw group removed."
                    else:
                        _ref = normalize_chat_ref(_v) or _v
                        _ok, _cid, _title, _why = check_chat_access(_ref)
                        if _ok:
                            bot_settings[key] = _group_ref_to_save(_ref, _cid)
                            _dxa_note = f"\n\n{SYS_OK} Withdraw group set: <b>{html.escape(str(_title), quote=False)}</b>"
                        else:
                            _dxa_note = f"\n\n{SYS_BAD} <b>Withdraw group NOT saved</b>\n<i>{html.escape(str(_why), quote=False)}</i>\nAdd the bot to the group, make it ADMIN, then try again."
                else: bot_settings[key] = text
                save_db()
                system_status_text(force=True)
                delete_message(chat_id, msg["message_id"])
                edit_message(chat_id, msg_id, render_body_text("🕹 <b>BOT CONTROL PANEL</b>" + _dxa_note), reply_markup=dxa_control_keyboard())
            except:
                delete_message(chat_id, msg["message_id"])
                edit_message(chat_id, msg_id, render_body_text("🕹 <b>BOT CONTROL PANEL</b>\n\n❌ Invalid value!"), reply_markup=dxa_control_keyboard())
            del user_states[chat_id]
            del temp_data[chat_id]
            return

        elif state == "wait_for_check_number" and text:
            digits = re.sub(r"\D", "", text)
            if len(digits) < 7 or len(digits) > 15:
                send_message(chat_id, render_body_text("❌ সঠিক নম্বর দিন (দেশের কোডসহ)।"))
                return
            status, info = check_number_status(digits)
            if status == "used":
                res = "⚠️ <b>নম্বরটি আগে আমাদের সিস্টেমে ব্যবহার করা হয়েছে।</b>"
            elif status == "new":
                res = "✅ <b>নম্বরটি নতুন এবং আগে ব্যবহার করা হয়নি।</b>"
                if info == "ours":
                    res += "\n<i>(শুধু আমাদের সিস্টেমের রেকর্ড অনুযায়ী)</i>"
            else:
                res = "❓ <b>নম্বরটির অবস্থা যাচাই করা সম্ভব হয়নি।</b>"
            send_message(chat_id, render_body_text(res + "\n📞 <code>" + plus_num(digits) + "</code>"))
            del user_states[chat_id]
            return

        elif state == "wait_for_search" and text:
            query = text.strip().replace("+", "")
            if not query.isdigit() or len(query) < 3 or len(query) > 9:
                send_message(chat_id, render_body_text("❌ Please enter a valid 3 to 9 digit number!"))
                return
                
            wait_msg = send_message(chat_id, render_body_text("⌛ <i>Processing... Finding Number...</i>"))
            wait_msg_id = wait_msg.get("result", {}).get("message_id")
            
            # Search local stock first for any country.
            found_indices = []
            for b_id, b_data in number_batches.items():
                for idx, n_obj in enumerate(b_data["numbers"]):
                    if n_obj["num"].replace("+", "").startswith(query) and chat_id not in n_obj.get("used_by", []):
                        found_indices.append((b_id, idx))
            
            fetched_nums = []
            if not found_indices:
                # If local stock is empty, try Voltx or StexSMS.
                stex_allowed = bot_settings.get("search_countries", [])
                voltx_allowed = bot_settings.get("voltx_search_countries", [])
                
                # Reject countries that have not been enabled by an admin.
                is_stex_allowed = any(query.startswith(c) for c in stex_allowed) if stex_allowed else False
                is_voltx_allowed = any(query.startswith(c) for c in voltx_allowed) if voltx_allowed else False
                is_api_allowed = any(prov(pid)["on"] and (not prov(pid)["search"] or any(query.startswith(c) for c in prov(pid)["search"])) for pid in tuple(API_PROV_LABELS))

                if not is_stex_allowed and not is_voltx_allowed and not is_api_allowed:
                    if wait_msg_id: delete_message(chat_id, wait_msg_id)
                    send_message(chat_id, render_body_text("❌ This country code is not allowed!"), reply_markup=main_menu(chat_id))
                    del user_states[chat_id]
                    return
                    
                if wait_msg_id: edit_message(chat_id, wait_msg_id, render_body_text("⌛ <i>Processing... Finding Number via API...</i>"))
                
                is_voltx_used = False
                req_count = src_req_total()
                
                # Try Voltx first.
                if is_voltx_allowed:
                    voltx_keys = bot_settings.get("voltx_keys", [])
                    for _ in range(src_count("voltx")):
                        if len(fetched_nums) >= src_count("voltx"): break
                        for api_key in voltx_keys:
                            try:
                                headers = {"mauthapi": api_key}
                                res = requests.post(f"{VOLTX_BASE_URL}/getnum", json={"rid": query}, headers=headers, timeout=10)
                                resp_data = res.json()
                                if resp_data.get("meta", {}).get("code") == 200 and resp_data.get("data"):
                                    num_str = str(resp_data["data"].get("no_plus_number", "")).replace("+", "")
                                    if not num_str: num_str = str(resp_data["data"].get("national_number", ""))
                                    fetched_nums.append(num_str)
                                    voltx_assigned_numbers[num_str] = chat_id 
                                    is_voltx_used = True
                                    global total_assigned_stats
                                    total_assigned_stats += 1
                                    break # Exit only the API-key loop so more numbers can be fetched.
                            except: continue

                # Try StexSMS if Voltx is empty or more numbers are needed.
                if len(fetched_nums) < req_count and is_stex_allowed:
                    stex_keys = bot_settings.get("stex_keys", [])
                    
                    for _ in range(min(src_count("stex"), req_count - len(fetched_nums))): 
                        for api_key in stex_keys:
                            try:
                                headers = {"mauthapi": api_key}
                                res = requests.post(f"{STEX_BASE_URL}/getnum", json={"rid": query}, headers=headers, timeout=10)
                                data = res.json()
                                if data.get("meta", {}).get("code") == 200 and data.get("data"):
                                    num_str = str(data["data"].get("no_plus_number", "")).replace("+", "")
                                    if not num_str: num_str = str(data["data"].get("national_number", ""))
                                    fetched_nums.append(num_str)
                                    stex_assigned_numbers[num_str] = chat_id 
                                    total_assigned_stats += 1
                                    break 
                            except: continue

                # Try the extra API panels (MiahSMS / MK Network / Zenex / Mino SMS / Zebra SMS).
                _api_cnt = {}
                while len(fetched_nums) < req_count:
                    num_api, _pid = api_take_number(query, chat_id, counts=_api_cnt)
                    if not num_api:
                        break
                    fetched_nums.append(num_api)
                    total_assigned_stats += 1

                if not fetched_nums:
                    if wait_msg_id: delete_message(chat_id, wait_msg_id)
                    send_message(chat_id, render_body_text("❌ Number out of stock!"), reply_markup=main_menu(chat_id))
                    del user_states[chat_id]
                    return
                save_db()
            else:
                random.shuffle(found_indices)
                for b_id, idx in found_indices:
                    if len(fetched_nums) >= bot_settings.get("num_req", 1): break
                    n_obj = number_batches[b_id]["numbers"][idx]
                    num_str = n_obj["num"]
                    
                    fetched_nums.append(num_str)
                    
                    n_obj["shares"] += 1
                    n_obj["used_by"].append(chat_id)
                    total_assigned_stats += 1
                    
                    if n_obj["shares"] >= bot_settings.get("num_share", 1):
                        n_obj["to_remove"] = True
                        used_numbers_list.append(num_str)
                
                for b_id in number_batches:
                    number_batches[b_id]["numbers"] = [n for n in number_batches[b_id]["numbers"] if not n.get("to_remove")]
                save_db()
                
            vtx_ext = "_vtx" if 'is_voltx_used' in locals() and is_voltx_used else ""
            text_numbers, kb = number_card_view(fetched_nums, None, f"c_n_s_{query}{vtx_ext}", None, "search_number")
            fx_popup(chat_id, "number", fetched_nums[0] if fetched_nums else "")
            
            if wait_msg_id:
                edit_message(chat_id, wait_msg_id, text_numbers, reply_markup={"inline_keyboard": kb})
                otp_window_reset(fetched_nums); user_active_sessions[chat_id] = {"msg_id": wait_msg_id, "nums": fetched_nums}
            else:
                msg_res = send_message(chat_id, text_numbers, reply_markup={"inline_keyboard": kb})
                if msg_res and "result" in msg_res:
                    otp_window_reset(fetched_nums); user_active_sessions[chat_id] = {"msg_id": msg_res["result"]["message_id"], "nums": fetched_nums}
            return
            
        elif state == "wait_for_withdraw_amount" and text:
            msg_id_to_edit = temp_data[chat_id].get("msg_id")
            try:
                amount = float(text.strip())
                if amount != amount: raise ValueError("nan")
                bal = temp_data[chat_id]["balance"]
                min_w = bot_settings['min_withdraw']
                
                if amount < min_w:
                    if msg_id_to_edit: edit_message(chat_id, msg_id_to_edit, render_body_text(f"❌ Minimum withdrawal is {min_w} TK!\n💰 Balance: {bal} TK\n\n📝 Enter again:"), reply_markup=get_cancel_kb())
                    return
                if amount > bal:
                    if msg_id_to_edit: edit_message(chat_id, msg_id_to_edit, render_body_text(f"❌ You don't have enough balance!\n💰 Balance: {bal} TK\n\n📝 Enter again:"), reply_markup=get_cancel_kb())
                    return
                    
                temp_data[chat_id]["amount"] = amount
                user_states[chat_id] = "wait_for_withdraw_number"
                if msg_id_to_edit:
                    edit_message(chat_id, msg_id_to_edit, render_body_text(f"✅ Amount: {amount} TK\n\n📱 Now send your <b>{temp_data[chat_id]['method']}</b> account number:"), reply_markup=get_cancel_kb())
            except ValueError:
                if msg_id_to_edit: edit_message(chat_id, msg_id_to_edit, render_body_text("❌ Invalid amount!\n\n📝 Please send a valid number:"), reply_markup=get_cancel_kb())
            return
            
        elif state == "wait_for_2fa_key" and text:
            msg_id_to_edit = temp_data.get(chat_id, {}).get("msg_id")
            delete_message(chat_id, msg.get("message_id")) # Delete the user message (keeps the secret key out of the chat).

            try:
                secret, digits, period, digest = twofa_parse_key(text)
                result_txt, result_kb = twofa_result_view(secret, digits, period, digest)
            except Exception as exc:
                logger.error("2FA | %s: %s", type(exc).__name__, exc)
                error_txt = twofa_prompt_text(error=True)
                cancel_kb = {"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "cancel_2fa", "style": "danger"}]]}
                done = edit_message(chat_id, msg_id_to_edit, render_body_text(error_txt), reply_markup=cancel_kb) if msg_id_to_edit else None
                if not tg_edit_ok(done):
                    sent_err = send_message(chat_id, render_body_text(error_txt), reply_markup=cancel_kb)
                    new_id = ((sent_err or {}).get("result") or {}).get("message_id")
                    if new_id: temp_data[chat_id] = {"msg_id": new_id}
                return

            done = edit_message(chat_id, msg_id_to_edit, render_body_text(result_txt), reply_markup=result_kb) if msg_id_to_edit else None
            if not tg_edit_ok(done):
                if msg_id_to_edit: delete_message(chat_id, msg_id_to_edit)
                send_message(chat_id, render_body_text(result_txt), reply_markup=result_kb)
            user_states.pop(chat_id, None)
            temp_data.pop(chat_id, None)
            return

        elif state == "wait_for_withdraw_number":
            msg_id_to_edit = temp_data[chat_id].get("msg_id")
            
            method = temp_data[chat_id]["method"]
            amount = temp_data[chat_id]["amount"]
            number = text.strip()
            if not number:
                send_message(chat_id, render_body_text("❌ Please send your account number as text!"), reply_markup=get_cancel_kb())
                return
            req_id = f"W_{str(uuid.uuid4())[:6].upper()}"
            
            first_name = msg.get("from", {}).get("first_name", "User")
            last_name = msg.get("from", {}).get("last_name", "")
            full_name = f"{first_name} {last_name}".strip()
            
            with withdraw_lock:
                enough = get_user(chat_id).get("balance", 0.0) >= amount
                if enough: update_balance(chat_id, -amount)
            if not enough:
                send_message(chat_id, render_body_text("❌ You don't have enough balance!"), reply_markup=main_menu(chat_id))
                user_states.pop(chat_id, None)
                temp_data.pop(chat_id, None)
                return
            pending_withdrawals[req_id] = {"user_id": chat_id, "amount": amount, "method": method, "number": number, "full_name": full_name}
            
            # Save to Firestore for History
            if db:
                try:
                    db.collection('withdrawals').document(req_id).set({
                        "user_id": str(chat_id),
                        "amount": amount,
                        "method": method,
                        "number": number,
                        "full_name": full_name,
                        "status": "pending",
                        "timestamp": firestore.SERVER_TIMESTAMP
                    })
                except: pass
                
            if bot_settings["w_group"]:
                admin_msg = f"🎙 <b>NEW WITHDRAWAL REQUEST</b>\n\n👤 <b>USER:</b> <a href='tg://user?id={chat_id}'>{html.escape(full_name)}</a>\n💳 <b>WITHDRAWAL:</b> {amount} TK\n🍏 <b>NUMBER:</b> <code>{html.escape(number)}</code>\n🏦 <b>METHOD:</b> {method}\n\n🧾 <b>REQ ID:</b> {req_id}\n👨‍⚖️ <b>PROCESSED BY ADMIN</b>"
                kb = {"inline_keyboard": [[{"text": "APPROVE", "icon_custom_emoji_id": "6217575613251719126", "callback_data": f"wapp_{req_id}", "style": "success"}, {"text": "REJECT", "icon_custom_emoji_id": "6224185666704511761", "callback_data": f"wrej_{req_id}", "style": "danger"}]]}
                _wr = send_message(bot_settings["w_group"], render_body_text(admin_msg), reply_markup=kb)
                if _wr and not _wr.get("ok") and (_wr.get("parameters") or {}).get("migrate_to_chat_id"):
                    bot_settings["w_group"] = str(_wr["parameters"]["migrate_to_chat_id"])
                    save_db()
                    _wr = send_message(bot_settings["w_group"], render_body_text(admin_msg), reply_markup=kb)
                if not (_wr and _wr.get("ok")):
                    logger.error("Withdraw group send failed | %s | %s", bot_settings.get("w_group"), (_wr or {}).get("description"))
                    _fwd_alert_owner({"chat_id": "W.GROUP " + str(bot_settings.get("w_group"))}, (_wr or {}).get("description", "no answer from Telegram"))
            
            kb = {"inline_keyboard": [[{"text": "Close", "icon_custom_emoji_id": "6224185666704511761", "callback_data": "close_msg", "style": "danger"}]]}
            success_text = f"{PEM['ok']} Your withdrawal request has been submitted!\n\n🧾 <b>Req ID:</b> {req_id}\n💰 <b>Amount:</b> {amount} TK\n🏦 <b>Method:</b> {method}\n📱 <b>Number:</b> <code>{html.escape(number)}</code>"
            
            if msg_id_to_edit:
                edit_message(chat_id, msg_id_to_edit, render_body_text(success_text), reply_markup=kb)
            else:
                send_message(chat_id, render_body_text(success_text), reply_markup=kb)
                
            del user_states[chat_id]
            del temp_data[chat_id]
            return

    # --- Regular Commands ---
    if text.startswith("/start"):
        get_user(chat_id)
        
        # --- PROCESS PENDING REFERRAL ---
        process_pending_referral(chat_id)
                    
        c_msg = bot_settings["custom_messages"].get("start", {})
        name = html.escape(msg.get("from", {}).get("first_name", "User"))
        txt = render_body_text(c_msg.get("text", f"{PEM['hi']} Welcome!").replace("{name}", name).replace("{bot_name}", html.escape(BOT_DISPLAY_NAME)))
        if d2_ui():
            txt = render_body_text(d2_start_text(msg.get("from", {}).get("first_name", "User")))
        kb = []
        for b in c_msg.get("buttons", []):
            b_copy = b.copy()
            if "style" not in b_copy: b_copy["style"] = "primary"
            kb.append([b_copy])
        
        if kb:
            send_message(chat_id, txt, reply_markup={"inline_keyboard": kb})
            send_message(chat_id, render_body_text(f"{PEM['gear']} Navigation Menu:"), reply_markup=main_menu(chat_id))
        else:
            send_message(chat_id, txt, reply_markup=main_menu(chat_id))
            
    elif text in ("LEADERBOARD", "/leaderboard"):
        txt, markup = lb_select_ui()
        send_message(chat_id, txt, reply_markup=markup)

    elif text == "TRAFFIC":
        txt, markup = build_traffic_ui()
        send_message(chat_id, txt, reply_markup=markup)
        
    elif text == "Refer":
        u_data = get_user(chat_id)
        ref_link = f"https://t.me/{BOT_USERNAME}?start={chat_id}"
        c_msg = bot_settings["custom_messages"].get("refer", {})
        
        raw_txt = c_msg.get("text", f"{PEM['gift']} Refer").replace("{ref_link}", ref_link).replace("{total_ref}", str(u_data.get('total_refers', 0))).replace("{ref_reward}", fmt_amount(refer_reward_value()))
        txt = render_body_text(raw_txt)
        
        kb = [[{"text": "COPY LINK", "icon_custom_emoji_id": "5444856076954520455", "copy_text": {"text": ref_link}, "style": "success"}]]
        for b in c_msg.get("buttons", []): 
            b_copy = b.copy()
            if "style" not in b_copy: b_copy["style"] = "primary"
            kb.append([b_copy])
        kb.append([{"text": "CLOSE", "icon_custom_emoji_id": "6224185666704511761", "callback_data": "close_msg", "style": "danger"}])
        
        send_message(chat_id, txt, reply_markup={"inline_keyboard": kb})

    elif text == "WITHDRAWAL":
        if not bot_settings["withdraw_on"]:
            send_message(chat_id, render_body_text(f"{PEM['no']} Withdrawals are currently disabled."))
            return
        
        u_data = get_user(chat_id)
        bal = u_data.get('balance', 0.0)
        
        c_msg = bot_settings["custom_messages"].get("withdrawal", {})
        raw_txt = c_msg.get("text", "Withdrawal").replace("{bal}", str(bal)).replace("{total_otp}", str(u_data.get('total_otps', 0))).replace("{total_ref}", str(u_data.get('total_refers', 0))).replace("{min_w}", str(bot_settings['min_withdraw']))
        txt = render_body_text(raw_txt)
        
        kb = []
        for m in bot_settings["w_methods"]:
            icon = bot_settings.get("premium_apps", {}).get(m.strip().upper(), {}).get("id", "5445353829304387411")
            kb.append([{"text": m.strip(), "icon_custom_emoji_id": icon, "callback_data": f"sel_wm_{m.strip()}", "style": "primary"}])
        
        for b in c_msg.get("buttons", []): 
            b_copy = b.copy()
            if "style" not in b_copy: b_copy["style"] = "primary"
            kb.append([b_copy])
        kb.append([{"text": "Cancel", "icon_custom_emoji_id": "6224185666704511761", "callback_data": "close_msg", "style": "danger"}])
        send_message(chat_id, txt, reply_markup={"inline_keyboard": kb})

    elif text == "Admin Panel" and is_admin(chat_id):
        send_message(chat_id, get_admin_text(), reply_markup=admin_panel_keyboard())

    elif text == "GET NUMBER":
        local_srvs = set([b["service"] for b in number_batches.values() if b["numbers"]])
        stex_srvs = set(bot_settings.get("stex_services", {}).keys())
        voltx_srvs = set(bot_settings.get("voltx_services", {}).keys())
        all_services = local_srvs.union(stex_srvs).union(voltx_srvs).union(api_all_services())
        
        if not all_services:
            send_message(chat_id, render_body_text(f"{PEM['no']} No numbers or services available!"))
        else:
            c_msg = bot_settings["custom_messages"].get("get_number", {})
            txt = render_body_text(get_number_header_text(c_msg))
            
            kb = service_buttons_multi() or service_buttons(all_services)
            
            for b in c_msg.get("buttons", []): 
                b_copy = b.copy()
                if "style" not in b_copy: b_copy["style"] = "primary"
                kb.append([b_copy])
            kb.append([{"text": "Close", "icon_custom_emoji_id": "6224185666704511761", "callback_data": "close_msg", "style": "danger"}])
            
            send_message(chat_id, txt, reply_markup={"inline_keyboard": kb})

    elif text == "Search Number":
        user_states[chat_id] = "wait_for_search"
        c_msg = bot_settings["custom_messages"].get("search_number", {})
        txt = render_body_text(c_msg.get("text", f"{PEM['num']} Search Number"))
        kb = [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "cancel_state", "style": "danger"}]]
        for b in c_msg.get("buttons", []): 
            b_copy = b.copy()
            if "style" not in b_copy: b_copy["style"] = "primary"
            kb.append([b_copy])
        send_message(chat_id, txt, reply_markup={"inline_keyboard": kb})

    elif text == "FRESH NUMBER":
        counts = fresh_stock_counts(chat_id)
        for key in fresh_panel_catalog():
            counts.setdefault(key, 0)   # panel-only service/country: stock size unknown until collected
        if not counts:
            send_message(chat_id, render_body_text("❌ <b>এই মুহূর্তে কোনো ফ্রেশ নম্বর নেই।</b>"))
        else:
            kb = [[{"text": f"{s} · {ph_strip_rate(c)} ({n})" if n else f"{s} · {ph_strip_rate(c)}", "icon_custom_emoji_id": svc_icon_id(s),
                    "callback_data": f"frn_{s}_{c}", "style": "success"}] for (s, c), n in sorted(counts.items(), key=lambda x: (-x[1], x[0]))]
            kb.append([{"text": "Close", "icon_custom_emoji_id": "6224185666704511761", "callback_data": "close_msg", "style": "danger"}])
            send_message(chat_id, render_body_text("🆕 <b>নতুন অ্যাকাউন্টের জন্য ফ্রেশ নম্বর নিন</b>\n<i>যে নম্বর আগে কখনো ব্যবহার হয়নি — সার্ভিস ও দেশ বেছে নিন</i>"), reply_markup={"inline_keyboard": kb})

    elif text == "CHECK NUMBER":
        user_states[chat_id] = "wait_for_check_number"
        kb = [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "cancel_state", "style": "danger"}]]
        send_message(chat_id, render_body_text("🔎 <b>নম্বর চেক করুন</b>\nযে নম্বরটি যাচাই করতে চান সেটি দেশের কোডসহ পাঠান।"), reply_markup={"inline_keyboard": kb})

    elif text == "2FA ONLINE" or text == "🔐 2FA ONLINE":
        # One tap: ask for the secret key right away (no extra "Generate 2fa code" button)
        prompt = twofa_prompt_text()
        cancel_kb = {"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "cancel_2fa", "style": "danger"}]]}
        sent_prompt = send_message(chat_id, render_body_text(prompt), reply_markup=cancel_kb)
        prompt_id = ((sent_prompt or {}).get("result") or {}).get("message_id")
        user_states[chat_id] = "wait_for_2fa_key"
        temp_data[chat_id] = {"msg_id": prompt_id}

    elif text == "SUPPORT" and is_live_support():
        ls_user_open(chat_id)

    elif text == "SUPPORT" and d2_ui():
        d2_support(chat_id)

    elif text in ("GET API", "/api"):
        api_v1_user_open(chat_id)
    elif text == "My Profile":
        d1_profile_view(chat_id)

    elif text == "Temp Mail":
        tm_user_open(chat_id)

    elif text == "Live Feed":
        d2_live_feed(chat_id)

    elif text == "Profile":
        d2_profile(chat_id, msg.get("from", {}).get("first_name", "User"))

    elif text == "Balance":
        d2_balance(chat_id)

    elif text == "SUPPORT":
        c_msg = bot_settings["custom_messages"].get("support", {})
        txt = render_body_text(c_msg.get("text", f"{PEM['msg']} Support"))
        if not txt.strip(): txt = render_body_text(f"{PEM['msg']} Support")
        kb = []
        for b in c_msg.get("buttons", []):
            b_copy = b.copy()
            if "style" not in b_copy: b_copy["style"] = "primary"
            kb.append([b_copy])
            
        sup_link = bot_settings.get("support_link", "")
        if sup_link:
            kb.insert(0, [{"text": "Contact Support", "icon_custom_emoji_id": "5443038326535759644", "url": sup_link, "style": "success"}])
        if ls_both_mode():
            kb.insert(0, [dict(LS_CHAT_BTN)])
            
        kb.append([{"text": "Close", "icon_custom_emoji_id": "6224185666704511761", "callback_data": "close_msg", "style": "danger"}])
        send_message(chat_id, txt, reply_markup={"inline_keyboard": kb} if kb else None)

def expire_previous_number(chat_id):
    if chat_id in user_active_sessions:
        prev_data = user_active_sessions[chat_id]
        prev_msg_id = prev_data["msg_id"]
        nums = prev_data["nums"]
        
        # Remove the StexSMS assignment to stop inbox delivery.
        for num in nums:
            if num in stex_assigned_numbers:
                del stex_assigned_numbers[num]
            if re.sub(r'\D', '', str(num)) in slv_rentals:
                threading.Thread(target=slv_cancel, args=(num,), daemon=True).start()
            if re.sub(r'\D', '', str(num)) in arz_numbers:
                threading.Thread(target=arz_cancel, args=(num,), daemon=True).start()
            if re.sub(r'\D', '', str(num)) in tmp_numbers:
                tmp_cancel(num)
            if re.sub(r'\D', '', str(num)) in tx_numbers:
                tx_cancel(num)
            if re.sub(r'\D', '', str(num)) in ivas_numbers:
                ivas_cancel(num)
            if re.sub(r'\D', '', str(num)) in uni_numbers:
                uni_cancel(num)
            if re.sub(r'\D', '', str(num)) in gts_numbers:
                gts_cancel(num)
            if re.sub(r'\D', '', str(num)) in nex_numbers:
                nex_cancel(num)
        save_db()
        
        # Edit the previous message to show the expired button.
        kb = [[{"text": "Number Expired", "icon_custom_emoji_id": "5336997731481193790", "callback_data": "ignore", "style": "danger"}]]
        try:
            edit_message(chat_id, prev_msg_id, "NEW NUMBER\n", reply_markup={"inline_keyboard": kb})
        except:
            pass
        del user_active_sessions[chat_id]

# ==========================================
# Callback Query Handler
# ==========================================
def handle_callback(call):
    global total_assigned_stats
    chat_id = call["message"]["chat"]["id"]
    chat_type = call["message"]["chat"].get("type", "private")
    data = call.get("data", "")
    data = LONG_CB_MAP.get(data, data)  # long callback data that was shortened by Safe Send
    if chat_type == "private":
        remember_name(chat_id, call.get("from", {}) or {})

    # Answer callbacks immediately to clear the button loading indicator.
    if not data.startswith(("test_p_conn_", "c_n_", "g_c_", "bk_c_")) and data != "toggle_fj":
        try: threading.Thread(target=answer_callback, args=(call["id"],)).start()
        except: pass

    if chat_type != "private" and not (data.startswith("wapp_") or data.startswith("wrej_")):
        return

    msg_id = call["message"]["message_id"]

    if chat_type == "private":
        if is_user_banned(chat_id):
            answer_callback(call["id"], "🚫 You are banned from using this bot!", show_alert=True)
            return

        if not check_force_join(chat_id) and data != "check_fj":
            send_force_join_msg(chat_id)
            return

        # Admin-only screens: Emoji Manager and bot money settings (a modified client must not reach them)
        if data.startswith(("em_", "dxa_")) or data in ("manage_emojis", "up_flags_txt", "up_apps_txt", "dl_flags_txt", "dl_apps_txt", "del_all_flags", "cancel_dxa_edit"):
            if not is_admin(chat_id):
                return
            if (data.startswith("em_") or data == "manage_emojis") and em_handle_callback(chat_id, msg_id, data, call):
                return

    if data == "lbv_sel":
        lb_unregister_live(chat_id, msg_id)
        txt, markup = lb_select_ui()
        edit_message(chat_id, msg_id, txt, reply_markup=markup)
        return

    if data in ("weekly_leaderboard", "lb_top_otps", "lbv_w", "lbv_d"):
        kind = "daily" if data == "lbv_d" else "weekly"
        txt, markup = build_leaderboard_ui(chat_id, kind)
        edit_message(chat_id, msg_id, txt, reply_markup=markup)
        lb_register_live(chat_id, msg_id, kind)
        return

    if data == "check_fj":
        if check_force_join(chat_id):
            delete_message(chat_id, msg_id)
            send_message(chat_id, render_body_text(f"{PEM['ok']} Thanks for joining! You can now use the bot."), reply_markup=main_menu(chat_id))
            
            # --- PROCESS PENDING REFERRAL ---
            process_pending_referral(chat_id)
        else:
            answer_callback(call["id"], "❌ You haven't joined all channels yet!", show_alert=True)
        return

    if data == "close_msg":
        delete_message(chat_id, msg_id)
        
    elif data == "cancel_state":
        if chat_id in user_states: del user_states[chat_id]
        if chat_id in temp_data: del temp_data[chat_id]
        delete_message(chat_id, msg_id)

    elif data == "cancel_2fa":
        user_states.pop(chat_id, None)
        temp_data.pop(chat_id, None)
        delete_message(chat_id, msg_id)
        answer_callback(call["id"])

    elif data == "gen_2fa":
        user_states[chat_id] = "wait_for_2fa_key"
        temp_data[chat_id] = {"msg_id": msg_id}
        txt = twofa_prompt_text()
        kb = {"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "cancel_2fa", "style": "danger"}]]}
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup=kb)
        answer_callback(call["id"])

    elif data.startswith("ref_2fa_"):
        secret = data[len("ref_2fa_"):]
        if secret.startswith("#"):
            secret = _TWOFA_REFS.get(secret[1:], "")
        try:
            digits, period, digest = _TWOFA_PARAMS.get(secret.upper(), (6, 30, "SHA1"))
            result_txt, result_kb = twofa_result_view(secret, digits, period, digest)
            res = edit_message(chat_id, msg_id, render_body_text(result_txt), reply_markup=result_kb)
            if not tg_edit_ok(res):
                answer_callback(call["id"], "❌ Error refreshing code!", show_alert=True)
        except Exception:
            answer_callback(call["id"], "❌ Error refreshing code!", show_alert=True)

    elif data == "cancel_dxa_edit":
        if chat_id in user_states: del user_states[chat_id]
        if chat_id in temp_data: del temp_data[chat_id]
        edit_message(chat_id, msg_id, render_body_text("🕹 <b>BOT CONTROL PANEL</b>"), reply_markup=dxa_control_keyboard())
        
    elif data == "dummy_alert":
        answer_callback(call["id"], "This feature will be added later!", show_alert=True)
        
    elif data == "refresh_traffic":
        txt, markup = build_traffic_ui()
        edit_message(chat_id, msg_id, txt, reply_markup=markup)
        answer_callback(call["id"], "✅ Traffic Refreshed!", show_alert=False)

    elif data.startswith("exp_rng_"):
        srv_query = data.replace("exp_rng_", "")
        
        country_stats = {}
        current_time = time.time()
        for t in recent_traffic:
            if current_time - t.get("time", 0) <= 3600:
                if t.get("service", "").startswith(srv_query):
                    iso = t.get("iso", "XX")
                    flag = t.get("flag", "🌍")
                    if iso not in country_stats:
                        country_stats[iso] = {"count": 0, "flag": flag}
                    country_stats[iso]["count"] += 1
        
        if not country_stats:
            answer_callback(call["id"], "❌ No recent traffic found for this service!", show_alert=True)
            return
            
        kb = []
        for iso, c_data in sorted(country_stats.items(), key=lambda x: x[1]["count"], reverse=True):
            count = c_data["count"]
            c_name = iso
            emoji_id = "5780471598922337683"
            for code, fdata in bot_settings.get("premium_flags", {}).items():
                if fdata.get("iso") == iso:
                    c_name = fdata.get("name", iso)
                    if "id" in fdata: emoji_id = fdata["id"]
                    break
            
            btn_text = f"{c_name} ({iso}) - {count} OTP"
            kb.append([{"text": btn_text, "icon_custom_emoji_id": emoji_id, "callback_data": f"exp_c_{srv_query}_{iso}", "style": "primary"}])
            
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "refresh_traffic", "style": "danger"}])
        
        app_full_name, prem_app_html = get_service_info_html(srv_query)
        edit_message(chat_id, msg_id, render_body_text(f"📊 <b>Explore Service: {prem_app_html} {app_full_name}</b>\n\nSelect a country to view available ranges:"), reply_markup={"inline_keyboard": kb})
        answer_callback(call["id"])

    elif data.startswith("exp_c_"):
        parts = data.split("_")
        srv_query = parts[2]
        iso_query = parts[3]
        
        nums = []
        current_time = time.time()
        for t in recent_traffic:
            if current_time - t.get("time", 0) <= 3600:
                if t.get("service", "").startswith(srv_query) and t.get("iso") == iso_query:
                    # Remove X placeholders from the range.
                    num = t.get("real_range", t.get("number", "").replace("X", "").replace("x", "")).replace("+", "").strip()
                    if num: nums.append(num)
        
        if not nums:
            answer_callback(call["id"], "❌ No recent numbers found for this country!", show_alert=True)
            return
            
        # Use StexSMS service ranges; search countries contain only country codes.
        known_ranges = set()
        for s_name, c_dict in bot_settings.get("stex_services", {}).items():
            for c_name, r_list in c_dict.items():
                for r in r_list:
                    # Remove X placeholders from saved ranges.
                    known_ranges.add(r.replace("X", "").replace("x", ""))
                    
        sorted_known = sorted(list(known_ranges), key=len, reverse=True)
        
        r_counts = Counter()
        for num in nums:
            matched = False
            for r in sorted_known:
                if num.startswith(r):
                    r_counts[r] += 1
                    matched = True
                    break
            if not matched:
                if len(num) >= 7:
                    r_counts[num[:7]] += 1
                else:
                    r_counts[num] += 1
                    
        r_list = r_counts.most_common(12)
        
        kb = []
        temp_row = []
        for r, count in r_list:
            # Keep X placeholders out of button labels and callback data.
            clean_r = str(r).replace("X", "").replace("x", "")
            temp_row.append({"text": f"{clean_r} ({count})", "icon_custom_emoji_id": "6030656587830399914", "callback_data": f"c_n_s_{clean_r}_{srv_query}", "style": "primary"})
            if len(temp_row) == 2:
                kb.append(temp_row)
                temp_row = []
        if temp_row:
            kb.append(temp_row)
            
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"exp_rng_{srv_query}", "style": "danger"}])
        
        app_full_name, prem_app_html = get_service_info_html(srv_query)
        prem_flag_html = get_flag_info_html(iso_query)
        
        edit_message(chat_id, msg_id, render_body_text(f"📊 <b>Ranges for {prem_app_html} {app_full_name} - {prem_flag_html} {iso_query}</b>\n\nClick on any range to copy it."), reply_markup={"inline_keyboard": kb})
        answer_callback(call["id"])

    # --- User Management Flows Integration ---
    elif data == "user_management":
        edit_message(chat_id, msg_id, get_user_management_text(), reply_markup=user_management_keyboard())

    elif data == "um_manage_balance":
        user_states[chat_id] = "wait_for_um_bal_uid"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the User ID to Manage Balance:"), reply_markup=get_cancel_kb())
        
    elif data == "um_ban_unban":
        user_states[chat_id] = "wait_for_um_ban_uid"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the User ID to Ban or Unban:"), reply_markup=get_cancel_kb())

    elif data == "um_otp_count":
        user_states[chat_id] = "wait_for_um_otp_uid"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the User ID to manage OTP count:"), reply_markup=get_cancel_kb())

    elif data.startswith("um_otp_t_") and is_admin(chat_id):
        target = data.replace("um_otp_t_", "")
        if target in OTP_TARGETS and temp_data.get(chat_id, {}).get("otp_uid"):
            temp_data[chat_id]["otp_target"] = target
            user_states[chat_id] = "wait_for_um_otp_val"
            edit_message(chat_id, msg_id, render_body_text(
                f"🔐 Changing: <b>{OTP_TARGETS[target]}</b> of <code>{temp_data[chat_id]['otp_uid']}</code>\n{DIVIDER}\n"
                "Send the new value:\n• <code>0</code> → reset to zero\n• <code>+10</code> → add 10\n• <code>-5</code> → reduce 5\n• <code>=25</code> → set exactly 25"), reply_markup=get_cancel_kb())

    elif data == "um_user_profile":
        user_states[chat_id] = "wait_for_um_prof_uid"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the User ID to View Profile:"), reply_markup=get_cancel_kb())

    # --- Menu Design Integration ---
    elif data == "menu_design_list":
        edit_message(chat_id, msg_id, render_body_text(f"🎨 <b>Menu Design Editor</b>\n\nSelect a menu block to edit its Body Text and Inline Buttons. You can use Premium Emojis too!"), reply_markup=menu_design_list_keyboard())

    elif data == "md_reset_defaults":
        bot_settings["custom_messages"] = DEFAULT_CUSTOM_MESSAGES.copy()
        save_db()
        answer_callback(call["id"], "✅ Resetted to Premium Defaults!", show_alert=True)

    elif data.startswith("md_edit_"):
        answer_callback(call["id"])
        if chat_id in user_states: del user_states[chat_id]
        if chat_id in temp_data: del temp_data[chat_id]
        key = data.replace("md_edit_", "")
        cm_text = render_body_text(bot_settings["custom_messages"].get(key, {}).get("text", "..."))
        try:
            edit_message(chat_id, msg_id, render_body_text(f"🎨 <b>Editing: {key.upper()}</b>\n\nPreview of current Text:\n{cm_text}"), reply_markup=menu_edit_options_keyboard(key))
        except: pass

    elif data.startswith("md_text_"):
        key = data.replace("md_text_", "")
        user_states[chat_id] = "wait_for_menu_text"
        temp_data[chat_id] = {"msg_id": msg_id, "menu_key": key}
        edit_message(chat_id, msg_id, render_body_text(f"📝 <b>Edit Body: {key.upper()}</b>\n\nSend the new text. You can use Premium Emojis directly here.\n(Use standard HTML like <b>bold</b>, <i>italic</i> for formatting)"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"md_edit_{key}", "style": "danger"}]]})

    elif data.startswith("md_btns_"):
        answer_callback(call["id"]) 
        if chat_id in user_states: del user_states[chat_id] 
        if chat_id in temp_data: del temp_data[chat_id]
        key = data.replace("md_btns_", "")
        try:
            edit_message(chat_id, msg_id, render_body_text(f"⚙️ <b>Edit Inline Buttons: {key.upper()}</b>"), reply_markup=menu_buttons_list_keyboard(key))
        except: pass

    elif data.startswith("md_addbtn_"):
        key = data.replace("md_addbtn_", "")
        user_states[chat_id] = "wait_for_menu_btn"
        temp_data[chat_id] = {"msg_id": msg_id, "menu_key": key}
        edit_message(chat_id, msg_id, render_body_text(f"➕ <b>Add Button: {key.upper()}</b>\n\nSend custom button in this format:\n<code>Button Text - https://link.com</code>\n\n<i>(Only normal Emojis supported here!)</i>"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"md_btns_{key}", "style": "danger"}]]})

    elif data.startswith("md_delbtn_"):
        parts = data.split("_")
        key = parts[2]
        b_idx = int(parts[3])
        if b_idx < len(bot_settings["custom_messages"][key]["buttons"]):
            del bot_settings["custom_messages"][key]["buttons"][b_idx]
            save_db()
            answer_callback(call["id"], "✅ Button Deleted!", show_alert=True)
            edit_message(chat_id, msg_id, render_body_text(f"⚙️ <b>Edit Inline Buttons: {key.upper()}</b>"), reply_markup=menu_buttons_list_keyboard(key))

    elif data.startswith("sel_wm_"):
        method = data.replace("sel_wm_", "")
        bal = get_user(chat_id).get('balance', 0.0)
        min_w = bot_settings['min_withdraw']
        
        if bal < min_w:
            answer_callback(call["id"], f"❌ Insufficient balance! A minimum of {min_w} TK is required.", show_alert=True)
            return
            
        temp_data[chat_id] = {"method": method, "balance": bal, "msg_id": msg_id}
        user_states[chat_id] = "wait_for_withdraw_amount"
        edit_message(chat_id, msg_id, render_body_text(f"{PEM['ok']} Method: {method}\n💰 Available Balance: {bal} TK\n\n📝 Enter the amount you want to withdraw (Min: {min_w} TK):"), reply_markup=get_cancel_kb())
        answer_callback(call["id"])

    elif data == "test_message_flow":
        user_states[chat_id] = "wait_for_test_service"
        temp_data[chat_id] = {}
        edit_message(chat_id, msg_id, render_body_text("🧪 <b>Test Mode</b>\n\n📝 Send the Service Name (e.g., IG):"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "danger"}]]})

    elif data == "up_flags_txt":
        user_states[chat_id] = "wait_for_flag_txt"
        edit_message(chat_id, msg_id, render_body_text("📂 Please upload the <b>Flag Emojis</b> <code>.txt</code> file."), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_emojis", "style": "danger"}]]})

    elif data == "up_apps_txt":
        user_states[chat_id] = "wait_for_app_txt"
        edit_message(chat_id, msg_id, render_body_text("📂 Please upload the <b>Service Apps</b> <code>.txt</code> file."), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_emojis", "style": "danger"}]]})

    elif data == "dl_flags_txt":
        content = generate_emoji_txt("flags")
        if content:
            send_document(chat_id, "Flag_Emojis.txt", content)
            answer_callback(call["id"], "✅ Downloaded!")
        else:
            answer_callback(call["id"], "❌ No Flag Emojis found!", show_alert=True)

    elif data == "dl_apps_txt":
        content = generate_emoji_txt("apps")
        if content:
            send_document(chat_id, "Service_Apps.txt", content)
            answer_callback(call["id"], "✅ Downloaded!")
        else:
            answer_callback(call["id"], "❌ No App Emojis found!", show_alert=True)

    elif data == "del_all_flags":
        bot_settings["premium_flags"] = {}
        custom = bot_settings.get("custom_emojis") or {}
        for ch in [c for c in custom if is_flag_char(c)]:
            custom.pop(ch, None)
        _DIAL_CACHE["src"] = None
        save_db()
        answer_callback(call["id"], "✅ All Premium Flags Deleted Successfully!", show_alert=True)
        txt, kb = em_home_view()
        edit_message(chat_id, msg_id, txt, reply_markup=kb)

    elif data == "broadcast_msg":
        user_states[chat_id] = "wait_for_broadcast"
        edit_message(chat_id, msg_id, render_body_text("📢 <b>Broadcast Mode</b>\n\nSend the message you want to broadcast (Text, Photo, Video, File etc)."), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "back_to_admin", "style": "danger"}]]})

    elif data == "daily_notice_test" and is_admin(chat_id):
        notice = bot_settings.get("daily_notice")
        if not notice or not api_call("copyMessage", {"chat_id": chat_id, "from_chat_id": notice["chat_id"], "message_id": notice["msg_id"]}).get("ok"):
            send_message(chat_id, render_body_text("❌ No notice found. Send a new one from Daily Notice."))

    elif data in ("daily_notice", "daily_notice_off") and is_admin(chat_id):
        if data == "daily_notice_off":
            bot_settings.pop("daily_notice", None)
            save_db()
        user_states[chat_id] = "wait_for_notice"
        status = "🟢 ON" if bot_settings.get("daily_notice") else "🔴 OFF"
        kb = [[{"text": "Preview (only me)", "callback_data": "daily_notice_test", "style": "primary"},
               {"text": "Turn OFF", "callback_data": "daily_notice_off", "style": "danger"}]] if bot_settings.get("daily_notice") else []
        kb.append([{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "back_to_admin", "style": "danger"}])
        action = "replace it" if bot_settings.get("daily_notice") else "turn it ON"
        edit_message(chat_id, msg_id, render_body_text(f"📢 <b>Daily Notice</b> ({status})\n\nSent to all users every day at <b>9:00 PM</b> (Bangladesh).\n\n👉 Send your notice message now (Text, Photo, Video etc) to {action}."), reply_markup={"inline_keyboard": kb})

    elif data == "upload_num":
        user_states[chat_id] = "wait_for_txt"
        edit_message(chat_id, msg_id, render_body_text("📂 Please upload the numbers in a <b>.txt</b> file."), reply_markup={"inline_keyboard": [[{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "back_to_admin", "style": "danger"}]]})

    elif data == "delete_files":
        kb = []
        for b_id, b_data in number_batches.items():
            kb.append([{"text": f"{b_data['filename']} ({len(b_data['numbers'])})", "icon_custom_emoji_id": "5445267414562389170", "callback_data": f"del_b_{b_id}", "style": "danger"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "back_to_admin", "style": "primary"}])
        txt = "🗑 Select a file to delete:" if len(kb) > 1 else f"{PEM['no']} No files found."
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup={"inline_keyboard": kb})

    elif data.startswith("del_b_"):
        b_id = data.split("del_b_")[1]
        if b_id in number_batches:
            del number_batches[b_id]
            save_db()
            answer_callback(call["id"], "✅ File deleted!", show_alert=True)
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": "delete_files", "id": call["id"]})

    elif data == "show_used":
        kb = {"inline_keyboard": [[{"text": "Download TXT", "icon_custom_emoji_id": "5257969839313526622", "callback_data": "dl_used", "style": "primary"}], [{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "back_to_admin", "style": "danger"}]]}
        edit_message(chat_id, msg_id, render_body_text(f"{PEM['ok']} <b>Total Used Numbers:</b> {len(used_numbers_list)}"), reply_markup=kb)

    elif data == "show_unused":
        unused_count = sum(len(b["numbers"]) for b in number_batches.values())
        kb = {"inline_keyboard": [[{"text": "Download TXT", "icon_custom_emoji_id": "5257969839313526622", "callback_data": "dl_unused", "style": "primary"}], [{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "back_to_admin", "style": "danger"}]]}
        edit_message(chat_id, msg_id, render_body_text(f"{PEM['rocket']} <b>Total Unused Numbers:</b> {unused_count}"), reply_markup=kb)

    elif data == "dl_used":
        if not used_numbers_list:
            answer_callback(call["id"], "❌ No used numbers found!", show_alert=True)
            return
        content = "\n".join(used_numbers_list).encode('utf-8')
        send_document(chat_id, "used_numbers.txt", content)
        answer_callback(call["id"])

    elif data == "dl_unused":
        unused_list = [n["num"] for b in number_batches.values() for n in b["numbers"]]
        if not unused_list:
            answer_callback(call["id"], "❌ No unused numbers found!", show_alert=True)
            return
        content = "\n".join(unused_list).encode('utf-8')
        send_document(chat_id, "unused_numbers.txt", content)
        answer_callback(call["id"])

    elif data == "ctl_center" and is_admin(chat_id):
        edit_message(chat_id, msg_id, render_body_text("🕹 <b>CONTROL CENTER</b>\n\nEvery admin control in one place. Tap a section to change it."), reply_markup=control_center_keyboard())

    elif (data == "bth_menu" or data.startswith("bth_set_")) and is_admin(chat_id):
        if data.startswith("bth_set_") and (data[8:] == "classic" or data[8:] in BOT_THEMES):
            bot_settings["bot_theme"] = data[8:]
            save_db()
        edit_message(chat_id, msg_id, render_body_text("🎭 <b>BOT THEMES</b>\n\nChoose a premium look for the number card and the OTP inbox card. It applies at once; menus, buttons and features stay the same.\n\n" + bot_theme_preview_text()), reply_markup=bot_themes_keyboard())

    elif data == "dp_menu" and is_admin(chat_id):
        edit_message(chat_id, msg_id, render_body_text("🎨 <b>DESIGN PRESETS</b>\n\nOne tap changes the menu layout, OTP format, country columns and button colors."), reply_markup=design_presets_keyboard())

    elif data.startswith("dp_") and data[3:] in DESIGN_PRESETS and is_admin(chat_id):
        design_preset_apply(data[3:])
        kb = design_presets_keyboard()
        kb["inline_keyboard"].insert(-1, [{"text": "Send New Menu To All Users", "icon_custom_emoji_id": "6230890896632582505", "callback_data": "d2_bc_menu", "style": "success"}])
        edit_message(chat_id, msg_id, render_body_text(f"✅ <b>{DESIGN_PRESETS[data[3:]]['name']} design is now active!</b>\nUsers get it when they send /start or when you send the menu to everyone."), reply_markup=kb)

    elif data.startswith("dsg_pg_") and data[7:].isdigit() and is_admin(chat_id):
        edit_message(chat_id, msg_id, render_body_text(f"🎨 <b>CHOOSE DESIGN</b>\n{DIVIDER}\nActive now: <b>Design {active_design()} ({html.escape(DESIGN_NAMES.get(active_design(), ''))})</b>\nTap a design to use it. Colors, names and emojis of every design can be changed in Button Design."),
                     reply_markup=design_picker_keyboard(int(data[7:])))

    elif data.startswith("dsg_set_") and data[8:].isdigit() and 1 <= int(data[8:]) <= DESIGN_COUNT and is_admin(chat_id):
        bot_settings["ui_design"] = int(data[8:])
        save_db()
        kb = design_picker_keyboard((int(data[8:]) - 1) // 12)
        kb["inline_keyboard"].insert(0, [{"text": "Send New Menu To All Users", "icon_custom_emoji_id": "6230890896632582505", "callback_data": "d2_bc_menu", "style": "success"}])
        edit_message(chat_id, msg_id, render_body_text(f"✅ <b>Design {active_design()} ({html.escape(DESIGN_NAMES.get(active_design(), ''))}) is now active!</b>\nUsers get the new menu when they send /start or when you send it to everyone."), reply_markup=kb)

    elif data == "sw_design" and is_admin(chat_id):
        bot_settings["ui_design"] = active_design() % DESIGN_COUNT + 1
        save_db()
        edit_message(chat_id, msg_id, render_body_text(f"✅ <b>Design {active_design()} is now active!</b>\nUsers get the new menu when they send /start or when you send it to everyone."),
                     reply_markup={"inline_keyboard": [
                         [{"text": "Send New Menu To All Users", "icon_custom_emoji_id": "6230890896632582505", "callback_data": "d2_bc_menu", "style": "success"}],
                         [{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "danger"}]]})

    elif data == "d2_bc_menu" and is_admin(chat_id):
        edit_message(chat_id, msg_id, render_body_text("📢 <b>Sending the new menu to all users...</b>"))
        threading.Thread(target=d2_broadcast_menu, args=(chat_id,)).start()

    elif data == "d2_lb":
        txt, markup = lb_select_ui()
        send_message(chat_id, txt, reply_markup=markup)

    elif data == "d2_traffic":
        txt, markup = build_traffic_ui()
        send_message(chat_id, txt, reply_markup=markup)

    elif data == "d2_refhist":
        u_data = get_user(chat_id)
        total_ref = u_data.get("total_refers", 0)
        ref_reward = refer_reward_value()
        earned = u_data.get("ref_earned")
        if earned is None: earned = total_ref * ref_reward
        answer_callback(call["id"], f"Total referred: {total_ref}\nReward per refer: {fmt_amount(ref_reward)} TK\nTotal earned: {float(earned):.2f} TK", show_alert=True)

    elif data == "d2_wstatus":
        d2_withdraw_status(chat_id)

    elif data == "show_withdraw_methods":
        if not bot_settings.get("withdraw_on", True):
            answer_callback(call["id"], "Withdrawals are currently disabled.", show_alert=True)
            return
        u_data = get_user(chat_id)
        bal = float(u_data.get("balance", 0.0))
        txt = (f'<tg-emoji emoji-id="5244725650526329029">👤</tg-emoji> <b>Withdraw</b>\n\n'
               f'<tg-emoji emoji-id="5978776771623914876">⭐</tg-emoji> <b>User ID:</b> <code>{chat_id}</code>\n'
               f'<tg-emoji emoji-id="5327864135633886155">💳</tg-emoji> <b>Balance:</b> {bal:.2f} TK\n'
               f'📉 <b>Minimum withdraw:</b> {bot_settings.get("min_withdraw", 30.0)} TK\n\nChoose a method:')
        kb = []
        for method in bot_settings.get("w_methods", []):
            name = str(method).strip()
            icon = bot_settings.get("premium_apps", {}).get(name.upper(), {}).get("id", "5445353829304387411")
            for key, (eid, _) in D2_METHOD_ICONS.items():
                if key in name.lower():
                    icon = eid
                    break
            kb.append([{"text": name, "icon_custom_emoji_id": icon, "callback_data": f"sel_wm_{name}", "style": "primary"}])
        kb.append([{"text": "Cancel", "icon_custom_emoji_id": "6224185666704511761", "callback_data": "close_msg", "style": "danger"}])
        edit_message(chat_id, msg_id, txt, reply_markup={"inline_keyboard": kb})

    elif data in ("ls_uend", "ls_open"):
        if data == "ls_uend":
            if user_states.get(chat_id) == "live_support":
                user_states.pop(chat_id, None)
            edit_message(chat_id, msg_id, render_body_text("✅ <b>Support chat ended.</b>\nPress Support again if you need help."))
        elif ls_enabled():
            ls_user_open(chat_id)
        else:
            send_message(chat_id, render_body_text("ℹ️ Live Support is off right now. Please use the Support button in the menu."))

    elif data.startswith("ls_") and is_admin(chat_id):
        if data.startswith("ls_mode_") and data[8:] in ("normal", "live", "both"):
            bot_settings["support_mode"] = data[8:]
            save_db()
            t, k = ls_admin_view()
            edit_message(chat_id, msg_id, t, reply_markup=k)
        elif data == "ls_menu":
            t, k = ls_admin_view()
            edit_message(chat_id, msg_id, t, reply_markup=k)
        elif data.startswith("ls_r_"):
            target = data[5:]
            user_states[chat_id] = "ls_reply"
            temp_data[chat_id] = {"ls_uid": target}
            send_message(chat_id, render_body_text(f"✏️ Write your reply to <code>{target}</code> (text, photo or file):"),
                         reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "ls_cancel", "style": "danger"}]]})
        elif data == "ls_cancel":
            user_states.pop(chat_id, None)
            temp_data.pop(chat_id, None)
            edit_message(chat_id, msg_id, render_body_text("❌ Reply cancelled."))
        elif data.startswith("ls_end_"):
            target = data[7:]
            try:
                if user_states.get(int(target)) == "live_support":
                    user_states.pop(int(target), None)
                send_message(int(target), render_body_text("✅ <b>Support chat closed by admin.</b>\nPress Support again if you need help."))
            except Exception:
                pass
            LS_ACTIVE.pop(str(target), None)
            send_message(chat_id, render_body_text(f"✅ Chat with <code>{target}</code> ended."))

    elif data.startswith("bk_") and is_admin(chat_id):
        if data == "bk_menu":
            user_states.pop(chat_id, None)
            temp_data.pop(chat_id, None)
            bk_pending.pop(chat_id, None)
            t, k = bk_menu_view()
            edit_message(chat_id, msg_id, t, reply_markup=k)
        elif data == "bk_do":
            threading.Thread(target=create_backup, args=(chat_id,)).start()
        elif data == "bk_restore":
            user_states[chat_id] = "wait_restore_file"
            temp_data[chat_id] = {"msg_id": msg_id}
            edit_message(chat_id, msg_id, render_body_text("📤 <b>Restore</b>\n\nSend the backup file (.json) here. You will be asked to confirm before anything changes."),
                         reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "bk_menu", "style": "danger"}]]})
        elif data == "bk_yes":
            bdata = bk_pending.pop(chat_id, None)
            if not bdata:
                edit_message(chat_id, msg_id, render_body_text("❌ No backup is waiting. Send the file again."))
            else:
                edit_message(chat_id, msg_id, render_body_text("⏳ Restore started..."))
                threading.Thread(target=restore_backup, args=(chat_id, bdata)).start()

    elif data.startswith("tm_") and is_admin(chat_id):
        cfg = get_temp_mail_cfg()
        if data in ("tm_setkey", "tm_seturl"):
            user_states[chat_id] = "wait_tm_key" if data == "tm_setkey" else "wait_tm_url"
            temp_data[chat_id] = {"msg_id": msg_id}
            ask = "🔑 Send the <b>Temp Mail API key</b>:" if data == "tm_setkey" else "🌐 Send the <b>Temp Mail API URL</b> (base URL):"
            edit_message(chat_id, msg_id, render_body_text(ask), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "tm_menu", "style": "danger"}]]})
        else:
            if data == "tm_toggle":
                cfg["on"] = not cfg.get("on", True)
                save_db()
            elif data == "tm_delkey":
                cfg["api_key"] = ""
                save_db()
            user_states.pop(chat_id, None)
            temp_data.pop(chat_id, None)
            t, k = tm_admin_view()
            edit_message(chat_id, msg_id, t, reply_markup=k)

    elif data in ("mask_menu", "mask_set", "mask_reset") and is_admin(chat_id):
        if data == "mask_set":
            user_states[chat_id] = "wait_mask_text"
            temp_data[chat_id] = {"msg_id": msg_id}
            edit_message(chat_id, msg_id, render_body_text("✏️ Send the new text for the middle of hidden numbers (up to 12 characters, no links)."), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "mask_menu", "style": "danger"}]]})
        else:
            if data == "mask_reset":
                bot_settings["mask_text"] = ""
                save_db()
            user_states.pop(chat_id, None)
            temp_data.pop(chat_id, None)
            t, k = mask_view()
            edit_message(chat_id, msg_id, t, reply_markup=k)

    elif data.startswith("cl_") and is_admin(chat_id):
        parts = data.split("_")
        if len(parts) == 3 and parts[2].isdigit():
            v = int(parts[2])
            if parts[1] == "col" and v in (1, 2, 3):
                bot_settings["country_cols"] = v
                save_db()
            elif parts[1] == "pp" and v in CL_PER_PAGE_OPTIONS:
                bot_settings["country_per_page"] = v
                save_db()
        t, k = cl_admin_view()
        edit_message(chat_id, msg_id, t, reply_markup=k)

    elif data == "users_export" and is_admin(chat_id):
        threading.Thread(target=export_all_users_info, args=(chat_id,)).start()

    elif data == "test_inbox_otp" and is_admin(chat_id):
        otp, number = "63492", "+4915182382777"
        svc_name, svc_html = get_service_info_html("FACEBOOK")
        reward = float(bot_settings.get("otp_reward", 0.0))
        balance = float(get_user(chat_id).get("balance", 0.0))
        send_inbox_card(chat_id, number, otp, f"FB-{otp} is your Facebook confirmation code", reward, balance, svc_html, svc_name)
        answer_callback(call["id"], "✅ Test OTP sent to your inbox")

    elif data.startswith("bds_") and is_admin(chat_id):
        user_states.pop(chat_id, None)
        temp_data.pop(chat_id, None)
        if data not in ("bds_rsy",):
            bds_pending.pop(chat_id, None)
        kind, _, tail = data[4:].partition("_")
        bid = tail
        if kind == "cs":
            code, _, bid = tail.partition("_")
        if kind in ("b", "t", "e", "c", "cs", "u", "d", "w", "h", "r") and bid not in BTN_CATALOG:
            return
        show_detail = False
        if kind == "home":
            edit_message(chat_id, msg_id, bds_home_text(), reply_markup=bds_home_kb())
        elif kind == "g" and tail in dict(BTN_GROUPS):
            edit_message(chat_id, msg_id, bds_group_text(tail), reply_markup=bds_group_kb(tail))
        elif kind == "b":
            show_detail = True
        elif kind in ("t", "e"):
            field = "text" if kind == "t" else "emoji"
            temp_data[chat_id] = {"msg_id": msg_id, "bd_id": bid, "bd_field": field}
            user_states[chat_id] = "bds_input"
            edit_message(chat_id, msg_id, bds_prompt(bid, field), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"bds_b_{bid}", "style": "danger"}]]})
        elif kind == "c":
            edit_message(chat_id, msg_id, render_body_text(f"🎨 <b>Color: {html.escape(BTN_CATALOG[bid]['name'])}</b>\n\nChoose a color:"), reply_markup=bds_color_kb(bid))
        elif kind == "cs":
            bds_set(bid, style=None if code == "o" else {"p": "primary", "s": "success", "d": "danger", "n": "none"}.get(code))
            show_detail = True
        elif kind in ("u", "d"):
            bds_move(bid, -1 if kind == "u" else 1)
            show_detail = True
        elif kind == "w":
            cur = bds_effective(bid)[1].get("width", BTN_CATALOG[bid]["width"])
            bds_set(bid, width=1 if cur == 2 else 2)
            show_detail = True
        elif kind == "h":
            if BTN_CATALOG[bid]["can_hide"]:
                meta_h, d_h = bds_effective(bid)
                bds_set(bid, hidden=not btn_hidden(meta_h, d_h))
            show_detail = True
        elif kind == "r":
            (bot_settings.get("btn_design") or {}).pop(bid, None)
            save_db()
            show_detail = True
        elif kind == "bk":
            send_document(chat_id, "button_design_backup.json", bds_backup_bytes())
            send_message(chat_id, render_body_text("✅ Backup file sent. Keep it safe; use <b>Restore Backup</b> to load it again."))
        elif kind == "rs":
            user_states[chat_id] = "bds_restore"
            edit_message(chat_id, msg_id, render_body_text("📥 <b>Restore Backup</b>\n\nSend the <b>button_design_backup.json</b> file here."), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "bds_home", "style": "danger"}]]})
            temp_data[chat_id] = {"msg_id": msg_id}
        elif kind == "rsy":
            design = bds_pending.pop(chat_id, None)
            if design is None:
                edit_message(chat_id, msg_id, bds_home_text(), reply_markup=bds_home_kb())
            else:
                bot_settings["btn_design"] = design
                save_db()
                edit_message(chat_id, msg_id, render_body_text(f"✅ <b>Backup restored.</b> {len(design)} buttons loaded."), reply_markup=bds_home_kb())
        elif kind == "ra":
            edit_message(chat_id, msg_id, render_body_text("⚠️ <b>Reset all button designs?</b>\n\nEvery button goes back to its original name, color, emoji and position."), reply_markup={"inline_keyboard": [
                [{"text": "Yes, Reset All", "callback_data": "bds_ray", "style": "danger"}],
                [{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "bds_home", "style": "primary"}]]})
        elif kind == "ray":
            bot_settings["btn_design"] = {}
            save_db()
            edit_message(chat_id, msg_id, bds_home_text(), reply_markup=bds_home_kb())
        elif kind == "refresh":
            send_message(chat_id, render_body_text("🎨 Menu refreshed."), reply_markup=main_menu(chat_id))
        if show_detail:
            edit_message(chat_id, msg_id, bds_detail_text(bid), reply_markup=bds_detail_kb(bid))

    elif data in ("lbsk_weekly", "lbsk_daily") and is_admin(chat_id):
        ADMIN_LB_KIND[chat_id] = data[5:]
        user_states.pop(chat_id, None)
        temp_data.pop(chat_id, None)
        edit_message(chat_id, msg_id, lb_settings_text(data[5:]), reply_markup=lb_settings_keyboard(data[5:]))

    elif data.startswith("lbs_") and is_admin(chat_id):
        action = data[4:]
        lbk = ADMIN_LB_KIND.get(chat_id, "weekly")
        cfg = lb_config(lbk)
        if action in ("on", "id", "reset", "rew"):
            key = {"on": "on", "id": "show_id", "reset": "show_reset", "rew": "rewards_on"}[action]
            if key == "rewards_on" and not cfg["rewards_on"] and not cfg["rewards"]:
                answer_callback(call["id"], "❌ Set the reward amounts first!", show_alert=True)
                return
            cfg[key] = not cfg[key]
            save_db()
            edit_message(chat_id, msg_id, lb_settings_text(lbk), reply_markup=lb_settings_keyboard(lbk))
        elif action in LB_PROMPTS:
            temp_data[chat_id] = {"msg_id": msg_id, "lb_field": action}
            user_states[chat_id] = "lbs_input"
            edit_message(chat_id, msg_id, render_body_text(LB_PROMPTS[action]), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "lbs_menu", "style": "danger"}]]})
        elif action == "reset_ask":
            edit_message(chat_id, msg_id, render_body_text("⚠️ <b>Reset leaderboard now?</b>\n\nA new period starts right now and the board becomes empty. Future resets follow from this moment.\nIf Rewards are ON, the finished period's rewards are paid now."), reply_markup={"inline_keyboard": [
                [{"text": "Yes, Reset Now", "icon_custom_emoji_id": "6217575613251719126", "callback_data": "lbs_reset_yes", "style": "danger"}],
                [{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "lbs_menu", "style": "primary"}]]})
        elif action == "reset_yes":
            cfg["anchor"] = datetime.now(BANGLADESH).replace(second=0, microsecond=0).isoformat()
            save_db()
            edit_message(chat_id, msg_id, lb_settings_text(lbk), reply_markup=lb_settings_keyboard(lbk))
            leaderboard_period_check()
        else:  # "menu"
            user_states.pop(chat_id, None)
            temp_data.pop(chat_id, None)
            edit_message(chat_id, msg_id, lb_settings_text(lbk), reply_markup=lb_settings_keyboard(lbk))

    elif data == "lb_main":
        txt = f"━━━━━━━━━━━━━━━\n《 {PEM['admin']} <b>LEADER BOARD MENU</b> 》\n━━━━━━━━━━━━━━━\n<i>Select a category to view the top performers or history.</i>\n━━━━━━━━━━━━━━━"
        kb = [
            [{"text": "Top Referrers", "icon_custom_emoji_id": "5420145051336485498", "callback_data": "lb_top_refs", "style": "primary"}],
            [{"text": "Top Weekly OTP Users", "icon_custom_emoji_id": "5445355530111437729", "callback_data": "lb_top_otps", "style": "primary"},
             {"text": "Top Daily OTP Users", "icon_custom_emoji_id": "5445355530111437729", "callback_data": "lbv_d", "style": "primary"}],
            [{"text": "Withdrawal History", "icon_custom_emoji_id": "5332455502917949981", "callback_data": "lb_w_history", "style": "success"}],
            [{"text": "Weekly Settings", "icon_custom_emoji_id": "5341715473882955310", "callback_data": "lbsk_weekly", "style": "primary"},
             {"text": "Daily Settings", "icon_custom_emoji_id": "5341715473882955310", "callback_data": "lbsk_daily", "style": "success"}],
            [{"text": "Back to Admin", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "back_to_admin", "style": "danger"}]
        ]
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup={"inline_keyboard": kb})

    elif data.startswith("lb_"):
        sub = data.replace("lb_", "")
        edit_message(chat_id, msg_id, render_body_text("⌛ <i>Fetching Data...</i>"))
        
        num_map = {"1": "1️⃣", "2": "2️⃣", "3": "3️⃣", "4": "4️⃣", "5": "5️⃣", "6": "6️⃣", "7": "7️⃣", "8": "8️⃣", "9": "9️⃣", "0": "0️⃣"}
        def get_p_num(n): return "".join([num_map.get(c, c) for c in str(n)])
        
        try:
            if sub == "top_refs":
                title, field, limit, icon = "TOP 5 REFERRERS", "total_refers", 5, PEM.get('user', '👥')
                users = db.collection('users').order_by(field, direction="DESCENDING").limit(limit).stream()
                res_txt = ""
                count = 1
                for u in users:
                    d = u.to_dict()
                    if d.get(field, 0) > 0:
                        p = "└" if count == limit else "├"
                        res_txt += f"{p} {get_p_num(count)} <a href='tg://user?id={u.id}'>{u.id}</a> ➔ <b>{d.get(field,0)}</b>\n"
                        count += 1
                if not res_txt: res_txt = "└ <i>No data found.</i>\n"

            elif sub == "w_history":
                title, limit, icon = "LAST 10 WITHDRAWALS", 10, PEM.get('money', '💸')
                ws = db.collection('withdrawals').order_by('timestamp', direction="DESCENDING").limit(limit).stream()
                res_txt = ""
                count = 1
                for w in ws:
                    d = w.to_dict()
                    s = str(d.get('status','Pending')).lower()
                    stat_icon = PEM.get('ok','✅') if s in ["approved","success"] else PEM.get('no','❌') if s=="rejected" else "⏳"
                    uid = d.get('user_id','User')
                    p = "└" if count == limit else "├"
                    res_txt += f"{p} {get_p_num(count)} <a href='tg://user?id={uid}'>{uid}</a> ➔ <b>{d.get('amount',0)} TK</b> {stat_icon}\n"
                    count += 1
                if not res_txt: res_txt = "└ <i>No history found.</i>\n"

            final_msg = f"━━━━━━━━━━━━━━━\n{icon} <b>{title}</b>\n━━━━━━━━━━━━━━━\n{res_txt}━━━━━━━━━━━━━━━"
            kb = [[{"text": "Refresh", "icon_custom_emoji_id": "5386367538735104399", "callback_data": data, "style": "success"}, {"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "lb_main", "style": "danger"}]]
            edit_message(chat_id, msg_id, render_body_text(final_msg), reply_markup={"inline_keyboard": kb})

        except Exception as e:
            edit_message(chat_id, msg_id, render_body_text(f"❌ Error: {e}"), reply_markup={"inline_keyboard": [[{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "lb_main", "style": "danger"}]]})

    elif data == "lb_main":
        txt = f"━━━━━━━━━━━━━━━\n《 {PEM['admin']} <b>LEADER BOARD MENU</b> 》\n━━━━━━━━━━━━━━━\n<i>Select a category to view the top performers or history.</i>\n━━━━━━━━━━━━━━━"
        kb = [
            [{"text": "Top Referrers", "icon_custom_emoji_id": "5420145051336485498", "callback_data": "lb_top_refs", "style": "primary"}],
            [{"text": "Top Weekly OTP Users", "icon_custom_emoji_id": "5445355530111437729", "callback_data": "lb_top_otps", "style": "primary"},
             {"text": "Top Daily OTP Users", "icon_custom_emoji_id": "5445355530111437729", "callback_data": "lbv_d", "style": "primary"}],
            [{"text": "Withdrawal History", "icon_custom_emoji_id": "5332455502917949981", "callback_data": "lb_w_history", "style": "success"}],
            [{"text": "Weekly Settings", "icon_custom_emoji_id": "5341715473882955310", "callback_data": "lbsk_weekly", "style": "primary"},
             {"text": "Daily Settings", "icon_custom_emoji_id": "5341715473882955310", "callback_data": "lbsk_daily", "style": "success"}],
            [{"text": "Back to Admin", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "back_to_admin", "style": "danger"}]
        ]
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup={"inline_keyboard": kb})

    elif data.startswith("lb_"):
        sub = data.replace("lb_", "")
        edit_message(chat_id, msg_id, render_body_text("⌛ <i>Fetching Data...</i>"))
        
        num_map = {"1": "1️⃣", "2": "2️⃣", "3": "3️⃣", "4": "4️⃣", "5": "5️⃣", "6": "6️⃣", "7": "7️⃣", "8": "8️⃣", "9": "9️⃣", "0": "0️⃣"}
        def get_p_num(n): return "".join([num_map.get(c, c) for c in str(n)])
        
        try:
            if sub == "top_refs":
                title, field, limit, icon = "TOP 5 REFERRERS", "total_refers", 5, PEM.get('user', '👥')
                users = db.collection('users').order_by(field, direction="DESCENDING").limit(limit).stream()
                res_txt = ""
                count = 1
                for u in users:
                    d = u.to_dict()
                    if d.get(field, 0) > 0:
                        p = "└" if count == limit else "├"
                        res_txt += f"{p} {get_p_num(count)} <a href='tg://user?id={u.id}'>{u.id}</a> ➔ <b>{d.get(field,0)}</b>\n"
                        count += 1
                if not res_txt: res_txt = "└ <i>No data found.</i>\n"

            elif sub == "w_history":
                title, limit, icon = "LAST 10 WITHDRAWALS", 10, PEM.get('money', '💸')
                ws = db.collection('withdrawals').order_by('timestamp', direction="DESCENDING").limit(limit).stream()
                res_txt = ""
                count = 1
                for w in ws:
                    d = w.to_dict()
                    s = str(d.get('status','Pending')).lower()
                    stat_icon = PEM.get('ok','✅') if s in ["approved","success"] else PEM.get('no','❌') if s=="rejected" else "⏳"
                    uid = d.get('user_id','User')
                    p = "└" if count == limit else "├"
                    res_txt += f"{p} {get_p_num(count)} <a href='tg://user?id={uid}'>{uid}</a> ➔ <b>{d.get('amount',0)} TK</b> {stat_icon}\n"
                    count += 1
                if not res_txt: res_txt = "└ <i>No history found.</i>\n"

            final_msg = f"━━━━━━━━━━━━━━━\n{icon} <b>{title}</b>\n━━━━━━━━━━━━━━━\n{res_txt}━━━━━━━━━━━━━━━"
            kb = [[{"text": "Refresh", "icon_custom_emoji_id": "5386367538735104399", "callback_data": data, "style": "success"}, {"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "lb_main", "style": "danger"}]]
            edit_message(chat_id, msg_id, render_body_text(final_msg), reply_markup={"inline_keyboard": kb})

        except Exception as e:
            edit_message(chat_id, msg_id, render_body_text(f"❌ Error: {e}"), reply_markup={"inline_keyboard": [[{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "lb_main", "style": "danger"}]]})

    elif data == "sys_status_refresh":
        system_status_text(force=True)
        edit_message(chat_id, msg_id, get_admin_text(), reply_markup=admin_panel_keyboard())

    elif data == "back_to_admin":
        if chat_id in user_states: del user_states[chat_id]
        edit_message(chat_id, msg_id, get_admin_text(), reply_markup=admin_panel_keyboard())
        
    elif data.startswith("apiv1"):
        api_v1_handle_callback(chat_id, msg_id, data, call)
    elif data.startswith("dch_"):
        dch_handle_callback(chat_id, msg_id, data, call)
    elif data == "system_settings":
        edit_message(chat_id, msg_id, render_body_text(f"{PEM['gear']} <b>System Settings</b>\nManage advanced bot configurations below:"), reply_markup=system_settings_keyboard())

    elif data == "stex_control":
        edit_message(chat_id, msg_id, render_body_text(f"🌐 <b>StexSMS Control Panel</b>\n\nTotal API Keys: {len(bot_settings.get('stex_keys', []))}\nManage your StexSMS API Keys below:"), reply_markup=stex_control_keyboard())

    elif data == "add_stex_key":
        user_states[chat_id] = "wait_for_add_stex_key"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the new StexSMS API Key (e.g. nxa_...):"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "stex_control", "style": "danger"}]]})

    elif data == "view_stex_keys":
        kb = []
        for idx, key in enumerate(bot_settings.get("stex_keys", [])):
            safe_name = key[:10] + "..." if len(key)>10 else key
            kb.append([{"text": f"Delete {safe_name}", "icon_custom_emoji_id": "6224185666704511761", "callback_data": f"del_nxa_{idx}", "style": "danger"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "stex_control", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text("🗑 <b>Select StexSMS Key to Delete:</b>"), reply_markup={"inline_keyboard": kb})

    elif data.startswith("del_nxa_"):
        idx = int(data.split("_")[2])
        if 0 <= idx < len(bot_settings.get("stex_keys", [])):
            del bot_settings["stex_keys"][idx]
            save_db()
            answer_callback(call["id"], "✅ StexSMS Key Deleted!", show_alert=True)
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": "view_stex_keys", "id": call["id"]})

    elif data == "stex_search_country":
        kb = []
        for idx, c in enumerate(bot_settings.get("search_countries", [])):
            kb.append([{"text": f"Delete {c}", "icon_custom_emoji_id": "6224185666704511761", "callback_data": f"del_sc_{idx}", "style": "danger"}])
        kb.append([{"text": "Add Country Code", "icon_custom_emoji_id": "5397916757333654639", "callback_data": "add_search_country", "style": "success"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "stex_control", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text("🌍 <b>Allowed Search Countries:</b>\nOnly these country codes will be allowed in Search Number."), reply_markup={"inline_keyboard": kb})

    elif data == "add_search_country":
        user_states[chat_id] = "wait_for_add_sc"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the Country Code (e.g. 880 or 92):"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "stex_search_country", "style": "danger"}]]})

    elif data.startswith("del_sc_"):
        idx = int(data.split("_")[2])
        if 0 <= idx < len(bot_settings.get("search_countries", [])):
            del bot_settings["search_countries"][idx]
            save_db()
            answer_callback(call["id"], "✅ Country Deleted!", show_alert=True)
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": "stex_search_country", "id": call["id"]})

    elif data == "manage_stex_srv":
        kb = []
        srvs = bot_settings.get("stex_services", {})
        apps_db = bot_settings.get("premium_apps", {})
        for srv in srvs:
            emoji_id = "5257969839313526622"
            for app_key, app_data in apps_db.items():
                if srv.upper() == app_key or srv.upper() in app_key or app_key in srv.upper():
                    if "id" in app_data:
                        emoji_id = app_data["id"]
                        break
            kb.append([{"text": f"{srv}", "icon_custom_emoji_id": emoji_id, "callback_data": f"nx_srv_{srv}", "style": "primary"}])
        kb.append([{"text": "Add New Service", "icon_custom_emoji_id": "5397916757333654639", "callback_data": "nx_add_srv", "style": "success"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "stex_control", "style": "danger"}])
        edit_message(chat_id, msg_id, render_body_text("📦 <b>StexSMS Services Manager</b>\nManage your API-based dynamic services below:"), reply_markup={"inline_keyboard": kb})

    elif data == "nx_add_srv":
        user_states[chat_id] = "wait_nx_srv_name"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Enter Service Name (e.g. TELEGRAM):"), reply_markup=get_cancel_kb())

    elif data.startswith("nx_srv_"):
        srv = data.replace("nx_srv_", "")
        kb = []
        countries = bot_settings["stex_services"].get(srv, {})
        flags_db = bot_settings.get("premium_flags", {})
        for c in countries:
            emoji_id = "5780471598922337683"
            for flag_code, flag_data in flags_db.items():
                iso = flag_data.get("iso", "").upper()
                name = flag_data.get("name", "").upper()
                if c.upper() == iso or c.upper() == name or c.upper() in name or name in c.upper():
                    if "id" in flag_data:
                        emoji_id = flag_data["id"]
                        break
            kb.append([{"text": f"{c} ({len(countries[c])} Ranges)", "icon_custom_emoji_id": emoji_id, "callback_data": f"nx_cnt_{srv}_{c}", "style": "primary"}])
        kb.append([{"text": "Add Country", "icon_custom_emoji_id": "5397916757333654639", "callback_data": f"nx_add_cnt_{srv}", "style": "success"}])
        kb.append([{"text": "Delete Service", "icon_custom_emoji_id": "5445267414562389170", "callback_data": f"nx_del_srv_{srv}", "style": "danger"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_stex_srv", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text(f"📂 <b>Service: {srv}</b>\nManage countries for this service:"), reply_markup={"inline_keyboard": kb})

    elif data.startswith("nx_add_cnt_"):
        srv = data.replace("nx_add_cnt_", "")
        user_states[chat_id] = "wait_nx_cnt_name"
        temp_data[chat_id] = {"msg_id": msg_id, "srv": srv}
        edit_message(chat_id, msg_id, render_body_text(f"🌍 Enter Country Name for <b>{srv}</b> (e.g. BD, INDIA):"), reply_markup=get_cancel_kb())

    elif data.startswith("nx_cnt_"):
        parts = data.split("_")
        srv, cnt = parts[2], parts[3]
        ranges = bot_settings["stex_services"][srv].get(cnt, [])
        
        kb = []
        row = []
        for r in ranges:
            row.append({"text": f"Delete {r}", "icon_custom_emoji_id": "6224185666704511761", "callback_data": f"nx_dr_{srv}_{cnt}_{r}", "style": "danger"})
            if len(row) == 2:
                kb.append(row)
                row = []
        if row: kb.append(row)
        
        kb.append([{"text": "Add Range", "icon_custom_emoji_id": "5397916757333654639", "callback_data": f"nx_addr_{srv}_{cnt}", "style": "success"}])
        kb.append([{"text": "Delete Entire Country", "icon_custom_emoji_id": "5445267414562389170", "callback_data": f"nx_del_cnt_{srv}_{cnt}", "style": "danger"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"nx_srv_{srv}", "style": "primary"}])
        
        txt = f"📍 <b>Service: {srv} | Country: {cnt}</b>\n\n<b>Total Ranges:</b> {len(ranges)}\n<i>Click on a range below to delete it, or add a new one.</i>"
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup={"inline_keyboard": kb})

    elif data.startswith("nx_addr_"):
        parts = data.split("_")
        srv, cnt = parts[2], parts[3]
        user_states[chat_id] = "wait_nx_addr"
        temp_data[chat_id] = {"msg_id": msg_id, "srv": srv, "cnt": cnt}
        edit_message(chat_id, msg_id, render_body_text(f"📝 Send the new Range for <b>{cnt}</b> (e.g. 88017):"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"nx_cnt_{srv}_{cnt}", "style": "danger"}]]})

    elif data.startswith("nx_dr_"):
        parts = data.split("_")
        srv, cnt, rng = parts[2], parts[3], parts[4]
        if rng in bot_settings["stex_services"].get(srv, {}).get(cnt, []):
            bot_settings["stex_services"][srv][cnt].remove(rng)
            save_db()
            answer_callback(call["id"], f"✅ Range {rng} deleted!", show_alert=True)
        handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": f"nx_cnt_{srv}_{cnt}", "id": call["id"]})

    elif data.startswith("nx_del_srv_"):
        srv = data.replace("nx_del_srv_", "")
        if srv in bot_settings["stex_services"]: del bot_settings["stex_services"][srv]
        save_db()
        handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": "manage_stex_srv", "id": call["id"]})

    elif data.startswith("nx_del_cnt_"):
        parts = data.split("_")
        srv, cnt = parts[3], parts[4]
        if cnt in bot_settings["stex_services"].get(srv, {}): del bot_settings["stex_services"][srv][cnt]
        save_db()
        handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": f"nx_srv_{srv}", "id": call["id"]})

    elif data == "apiquick" and is_admin(chat_id):
        temp_data[chat_id] = {"msg_id": msg_id}
        user_states[chat_id] = "wait_api_quick"
        edit_message(chat_id, msg_id, render_body_text("➕ <b>QUICK ADD PANEL</b>\n" + DIVIDER + "\nSend the <b>API Key</b>. The bot finds the panel by itself, saves the key and turns the panel ON."),
                     reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "api_panels", "style": "danger"}]]})

    elif data.startswith("apiqpick_") and is_admin(chat_id):
        pid, key = data.split("_", 1)[1], (temp_data.get(chat_id) or {}).get("qkey")
        if pid in API_PROV_LABELS and pid != "zenex" and key:
            api_quick_apply(pid, key)
            temp_data.pop(chat_id, None)
            edit_message(chat_id, msg_id, api_prov_text(pid), reply_markup=api_prov_keyboard(pid))
        else:
            answer_callback(call["id"], "❌ Send the key again.", show_alert=True)

    elif data == "api_panels":
        user_states.pop(chat_id, None)
        edit_message(chat_id, msg_id, render_body_text("🌐 <b>Extra API Panels</b>\nMiahSMS, MK Network, Zenex, Mino SMS, Zebra SMS, SL Virtual, NP Network, ArzenSms, TempNumbers, Teleroutex, IVAS, UniSMS, GTS SMS, IPRN Route, YE SMS PRO, Nexor SMS & SHARK SMS. Turn one on, set its key/login, and numbers + OTPs work like Stex/Voltx."), reply_markup=api_panels_keyboard())

    elif data.startswith("apiv_"):
        pid = data.split("_", 1)[1]
        if pid in API_PROV_LABELS:
            edit_message(chat_id, msg_id, api_prov_text(pid), reply_markup=api_prov_keyboard(pid))

    elif data.startswith("apitog_"):
        pid = data.split("_", 1)[1]
        p = prov(pid)
        has_cred = (p.get("login", {}).get("email") if pid == "zenex" else p.get("key"))
        if not p["on"] and not has_cred:
            answer_callback(call["id"], "❌ Set the API key / login first!", show_alert=True)
            return
        p["on"] = not p["on"]
        save_db()
        edit_message(chat_id, msg_id, api_prov_text(pid), reply_markup=api_prov_keyboard(pid))

    elif data.startswith("apiauto_"):
        pid = data.split("_", 1)[1]
        prov(pid)["auto"] = not prov(pid)["auto"]
        save_db()
        edit_message(chat_id, msg_id, api_prov_text(pid), reply_markup=api_prov_keyboard(pid))

    elif data.startswith("apiclr_"):
        pid = data.split("_", 1)[1]
        prov(pid)["services"] = {}
        prov(pid)["search"] = []
        if pid in ("ye", "shark"):
            prov(pid)["raw"] = {}
        save_db()
        answer_callback(call["id"], "✅ Learned services cleared!", show_alert=True)
        edit_message(chat_id, msg_id, api_prov_text(pid), reply_markup=api_prov_keyboard(pid))

    elif data.startswith("apishort_") and is_admin(chat_id):
        pid = data.split("_", 1)[1]
        back_cb = f"apiv_{pid}" if pid in API_PROV_LABELS else f"{pid}_control"
        temp_data[chat_id] = {"msg_id": msg_id, "pid": pid}
        user_states[chat_id] = "wait_src_short"
        edit_message(chat_id, msg_id, render_body_text(f"📝 Send a short name (max 10 letters) for this panel. It is shown next to the services, e.g. <code>{html.escape(src_short(pid))}</code>"),
                     reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": back_cb, "style": "danger"}]]})

    elif data.startswith("apicred_"):
        pid = data.split("_", 1)[1]
        temp_data[chat_id] = {"msg_id": msg_id, "pid": pid}
        if pid == "zenex":
            user_states[chat_id] = "wait_zenex_email"
            prompt = "📝 Zenex account er <b>email</b> din:"
        else:
            user_states[chat_id] = "wait_for_api_cred"
            prompt = "📝 Send the API Token:" if pid in ("tmp", "uni", "gts") else "📝 Send the API Key:"
        edit_message(chat_id, msg_id, render_body_text(prompt), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"apiv_{pid}", "style": "danger"}]]})

    elif data == "apiurl_tmp":
        if not is_admin(chat_id):
            return
        temp_data[chat_id] = {"msg_id": msg_id, "pid": "tmp"}
        user_states[chat_id] = "wait_tmp_base"
        edit_message(chat_id, msg_id, render_body_text("📝 Send the panel address (e.g. <code>https://tempnumbers.net</code>):"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "apiv_tmp", "style": "danger"}]]})

    elif data == "apidbg_tmp":
        if not is_admin(chat_id):
            return
        answer_callback(call["id"], "Checking…")
        try:
            dbg = tmp_debug_text()
        except Exception as exc:
            dbg = f"Error: {exc}"
        send_message(chat_id, render_body_text("🔎 <b>TempNumbers | Last Messages</b>\n<pre>" + html.escape(dbg) + "</pre>"))

    elif data in ("apiurl_tx_nums", "apiurl_tx_msgs"):
        if not is_admin(chat_id):
            return
        kind = "nums" if data.endswith("nums") else "msgs"
        temp_data[chat_id] = {"msg_id": msg_id, "pid": "tx", "kind": kind}
        user_states[chat_id] = "wait_tx_url"
        what = "numbers list (My Numbers)" if kind == "nums" else "SMS records (viewstats)"
        edit_message(chat_id, msg_id, render_body_text(f"📝 Send the full URL (or just the path) of the Teleroutex <b>{what}</b>, copied from the panel.\n"
                                                       f"Example: <code>https://server.teleroutex.com/api/number/my-numbers</code>\n"
                                                       f"Send <code>auto</code> to go back to the default."),
                     reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "apiv_tx", "style": "danger"}]]})

    elif data in ("apiurl_iprn", "apiurl_ye", "apiurl_shark"):
        if not is_admin(chat_id):
            return
        pid = data.split("_", 1)[1]
        temp_data[chat_id] = {"msg_id": msg_id, "pid": pid}
        user_states[chat_id] = "wait_panel_base"
        dflt = {"iprn": IPRN_BASE, "ye": YE_BASE, "shark": SHARK_BASE}[pid]
        edit_message(chat_id, msg_id, render_body_text(f"📝 Send the API base address of {API_PROV_LABELS[pid]} (example: <code>{html.escape(dflt)}</code>).\nSend <code>auto</code> to go back to the default."),
                     reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"apiv_{pid}", "style": "danger"}]]})

    elif data in ("apidbg_iprn", "apidbg_ye", "apidbg_shark"):
        if not is_admin(chat_id):
            return
        pid = data.split("_", 1)[1]
        answer_callback(call["id"], "Checking…")
        try:
            dbg = {"iprn": iprn_debug_text, "ye": ye_debug_text, "shark": shark_debug_text}[pid]()
        except Exception as exc:
            dbg = f"Error: {type(exc).__name__}"
        send_message(chat_id, render_body_text(f"🔎 <b>{API_PROV_LABELS[pid]} | Last Messages</b>\n<pre>" + html.escape(dbg) + "</pre>"))

    elif data == "apiadd_tx":
        if not is_admin(chat_id):
            return
        temp_data[chat_id] = {"msg_id": msg_id, "pid": "tx"}
        user_states[chat_id] = "wait_tx_services"
        edit_message(chat_id, msg_id, render_body_text("📝 Send the service names these numbers can receive, separated by commas.\n"
                                                       "Example: <code>WHATSAPP, FACEBOOK, TELEGRAM</code>\n"
                                                       "Every country found in your Teleroutex numbers gets these services, so users can pick them in Get Number."),
                     reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "apiv_tx", "style": "danger"}]]})

    elif data == "apidbg_tx":
        if not is_admin(chat_id):
            return
        answer_callback(call["id"], "Checking…")
        try:
            dbg = tx_debug_text()
        except Exception as exc:
            dbg = tx_clean(f"Error: {exc}")
        send_message(chat_id, render_body_text("🔎 <b>Teleroutex | Last Messages</b>\n<pre>" + html.escape(dbg) + "</pre>"))

    elif data.startswith("apilim_") and is_admin(chat_id):
        pid = data.split("_", 1)[1]
        back_cb = f"apiv_{pid}" if pid in API_PROV_LABELS else f"{pid}_control"
        temp_data[chat_id] = {"msg_id": msg_id, "pid": pid}
        user_states[chat_id] = "wait_src_limit"
        edit_message(chat_id, msg_id, render_body_text(f"📝 একজন ইউজার এই প্যানেল থেকে একসাথে কয়টি নাম্বার (OTP) নিতে পারবে? 1 থেকে {SRC_LIMIT_MAX} এর মধ্যে সংখ্যা লিখুন।\n"
                                                       f"<code>0</code> = গ্লোবাল NUM/REQ ({bot_settings.get('num_req', 1)}) ব্যবহার হবে।\nNow: <b>{html.escape(src_limit_label(pid))}</b>"),
                     reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": back_cb, "style": "danger"}]]})

    elif data == "apigts_refresh":
        if not is_admin(chat_id):
            return
        _gts_state["force"] = True
        _gts_state["pool_try"] = 0.0
        answer_callback(call["id"], "Reading the numbers… open this panel again in a few seconds to see the pool size.", show_alert=True)

    elif data == "apigts_all":
        if not is_admin(chat_id):
            return
        gp = prov("gts")
        gp["all"] = not gp.get("all", False)
        _gts_state["force"] = True
        _gts_state["pool_try"] = 0.0
        save_db()
        answer_callback(call["id"], "Pool: " + ("all numbers" if gp["all"] else "free numbers only") + " (reloading)")
        edit_message(chat_id, msg_id, api_prov_text("gts"), reply_markup=api_prov_keyboard("gts"))

    elif data == "apiadd_gts":
        if not is_admin(chat_id):
            return
        temp_data[chat_id] = {"msg_id": msg_id, "pid": "gts"}
        user_states[chat_id] = "wait_gts_services"
        edit_message(chat_id, msg_id, render_body_text("📝 Send the service names these numbers can receive, separated by commas.\n"
                                                       "Example: <code>WHATSAPP, FACEBOOK, TELEGRAM</code>\n"
                                                       "Every range found in your GTS SMS numbers gets these services, so users can pick them in Get Number."),
                     reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "apiv_gts", "style": "danger"}]]})

    elif data == "apidbg_gts":
        if not is_admin(chat_id):
            return
        answer_callback(call["id"], "Checking…")
        try:
            dbg = gts_debug_text()
        except Exception as exc:
            dbg = gts_clean(f"Error: {exc}")
        send_message(chat_id, render_body_text("🔎 <b>GTS SMS | Last Messages</b>\n<pre>" + html.escape(dbg) + "</pre>"))

    elif data == "apiadd_nex":
        if not is_admin(chat_id):
            return
        temp_data[chat_id] = {"msg_id": msg_id, "pid": "nex"}
        user_states[chat_id] = "wait_nex_services"
        edit_message(chat_id, msg_id, render_body_text("📝 Send the service names these numbers can receive, separated by commas.\n"
                                                       "Example: <code>WHATSAPP, FACEBOOK, TELEGRAM</code>\n"
                                                       "Every country found in your Nexor SMS numbers gets these services, so users can pick them in Get Number."),
                     reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "apiv_nex", "style": "danger"}]]})

    elif data == "apidbg_nex":
        if not is_admin(chat_id):
            return
        answer_callback(call["id"], "Checking…")
        try:
            dbg = nex_debug_text()
        except Exception as exc:
            dbg = nex_clean(f"Error: {exc}")
        send_message(chat_id, render_body_text("🔎 <b>Nexor SMS | Last Messages</b>\n<pre>" + html.escape(dbg) + "</pre>"))

    elif data == "apinex_refresh":
        if not is_admin(chat_id):
            return
        _nex_state["force"] = True
        _nex_state["pool_try"] = 0.0
        _nex_state["svc_at"] = 0.0
        answer_callback(call["id"], "🔄 Refreshing the Nexor pool…", show_alert=True)

    elif data == "apiadd_uni":
        if not is_admin(chat_id):
            return
        temp_data[chat_id] = {"msg_id": msg_id, "pid": "uni"}
        user_states[chat_id] = "wait_uni_services"
        edit_message(chat_id, msg_id, render_body_text("📝 Send the service names these numbers can receive, separated by commas.\n"
                                                       "Example: <code>WHATSAPP, FACEBOOK, TELEGRAM</code>\n"
                                                       "Every country found in your UniSMS numbers gets these services, so users can pick them in Get Number."),
                     reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "apiv_uni", "style": "danger"}]]})

    elif data == "apidbg_uni":
        if not is_admin(chat_id):
            return
        answer_callback(call["id"], "Checking…")
        try:
            dbg = uni_debug_text()
        except Exception as exc:
            dbg = uni_clean(f"Error: {exc}")
        send_message(chat_id, render_body_text("🔎 <b>UniSMS | Last Messages</b>\n<pre>" + html.escape(dbg) + "</pre>"))

    elif data == "apiadd_ivas":
        if not is_admin(chat_id):
            return
        temp_data[chat_id] = {"msg_id": msg_id, "pid": "ivas"}
        user_states[chat_id] = "wait_ivas_services"
        edit_message(chat_id, msg_id, render_body_text("📝 Send the service names these numbers can receive, separated by commas.\n"
                                                       "Example: <code>WHATSAPP, FACEBOOK, TELEGRAM</code>\n"
                                                       "Every country found in your IVAS numbers gets these services, so users can pick them in Get Number."),
                     reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "apiv_ivas", "style": "danger"}]]})

    elif data == "apidbg_ivas":
        if not is_admin(chat_id):
            return
        answer_callback(call["id"], "Checking…")
        try:
            dbg = ivas_debug_text()
        except Exception as exc:
            dbg = ivas_clean(f"Error: {exc}")
        send_message(chat_id, render_body_text("🔎 <b>IVAS | Last Messages</b>\n<pre>" + html.escape(dbg) + "</pre>"))

    elif data.startswith("apitest_"):
        pid = data.split("_", 1)[1]
        answer_callback(call["id"], "Testing…")
        ok, info = api_test_provider(pid)
        send_message(chat_id, render_body_text(f"{'✅' if ok else '❌'} <b>{API_PROV_LABELS[pid]}</b>\n{html.escape(info)}"))

    elif data.startswith(("apsm_", "apsa_", "apsv_", "apsd_", "apca_", "apcv_", "apcd_", "apra_", "aprd_", "apss_", "apsx_", "apsn_")):
        # Extra panels: Services Manager + Search Country (same flow as Stex / Voltx)
        if not is_admin(chat_id):
            return
        act, _, rest = data.partition("_")
        bits = rest.split("_")
        pid = bits[0]
        if pid not in API_PROV_LABELS:
            return
        try:
            nums = [int(x) for x in bits[1:]]
        except ValueError:
            return
        p = prov(pid)
        stale = lambda: answer_callback(call["id"], "⚠️ List changed, please open it again.", show_alert=True)
        if act == "apsm":
            user_states.pop(chat_id, None)
            txt, kb = apx_srv_list_view(pid)
            edit_message(chat_id, msg_id, txt, reply_markup=kb)
        elif act == "apsa":
            user_states[chat_id] = "wait_aps_name"
            temp_data[chat_id] = {"msg_id": msg_id, "pid": pid}
            edit_message(chat_id, msg_id, render_body_text("📝 Enter Service Name (e.g. TELEGRAM):"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"apsm_{pid}", "style": "danger"}]]})
        elif act == "apsv":
            user_states.pop(chat_id, None)
            view = apx_srv_view(pid, nums[0]) if nums else None
            if not view:
                return stale()
            edit_message(chat_id, msg_id, view[0], reply_markup=view[1])
        elif act == "apsd":
            srvs = apx_services(pid)
            if not nums or not (0 <= nums[0] < len(srvs)):
                return stale()
            p["services"].pop(srvs[nums[0]], None)
            save_db()
            txt, kb = apx_srv_list_view(pid)
            edit_message(chat_id, msg_id, txt, reply_markup=kb)
        elif act == "apca":
            srvs = apx_services(pid)
            if not nums or not (0 <= nums[0] < len(srvs)):
                return stale()
            user_states[chat_id] = "wait_apc_name"
            temp_data[chat_id] = {"msg_id": msg_id, "pid": pid, "si": nums[0]}
            edit_message(chat_id, msg_id, render_body_text(f"🌍 Enter Country Name for <b>{html.escape(srvs[nums[0]])}</b> (e.g. BD, INDIA):"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"apsv_{pid}_{nums[0]}", "style": "danger"}]]})
        elif act == "apcv":
            user_states.pop(chat_id, None)
            view = apx_cnt_view(pid, *nums[:2]) if len(nums) >= 2 else None
            if not view:
                return stale()
            edit_message(chat_id, msg_id, view[0], reply_markup=view[1])
        elif act == "apcd":
            srvs = apx_services(pid)
            if len(nums) < 2 or not (0 <= nums[0] < len(srvs)):
                return stale()
            cnts = sorted(p["services"][srvs[nums[0]]].keys())
            if not (0 <= nums[1] < len(cnts)):
                return stale()
            p["services"][srvs[nums[0]]].pop(cnts[nums[1]], None)
            save_db()
            view = apx_srv_view(pid, nums[0])
            edit_message(chat_id, msg_id, view[0], reply_markup=view[1])
        elif act == "apra":
            view = apx_cnt_view(pid, *nums[:2]) if len(nums) >= 2 else None
            if not view:
                return stale()
            user_states[chat_id] = "wait_apr_addr"
            temp_data[chat_id] = {"msg_id": msg_id, "pid": pid, "si": nums[0], "ci": nums[1]}
            edit_message(chat_id, msg_id, render_body_text("📝 Send the new Range (e.g. 88017):"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"apcv_{pid}_{nums[0]}_{nums[1]}", "style": "danger"}]]})
        elif act == "aprd":
            srvs = apx_services(pid)
            if len(nums) < 3 or not (0 <= nums[0] < len(srvs)):
                return stale()
            cnts = sorted(p["services"][srvs[nums[0]]].keys())
            if not (0 <= nums[1] < len(cnts)):
                return stale()
            rngs = p["services"][srvs[nums[0]]][cnts[nums[1]]]
            if not (0 <= nums[2] < len(rngs)):
                return stale()
            gone = rngs.pop(nums[2])
            save_db()
            answer_callback(call["id"], f"✅ Range {gone} deleted!", show_alert=True)
            view = apx_cnt_view(pid, nums[0], nums[1])
            edit_message(chat_id, msg_id, view[0], reply_markup=view[1])
        elif act == "apss":
            user_states.pop(chat_id, None)
            txt, kb = apx_search_view(pid)
            edit_message(chat_id, msg_id, txt, reply_markup=kb)
        elif act == "apsn":
            user_states[chat_id] = "wait_aps_search"
            temp_data[chat_id] = {"msg_id": msg_id, "pid": pid}
            edit_message(chat_id, msg_id, render_body_text("📝 Send the Country Code (e.g. 880 or 92):"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"apss_{pid}", "style": "danger"}]]})
        elif act == "apsx":
            if not nums or not (0 <= nums[0] < len(p["search"])):
                return stale()
            p["search"].pop(nums[0])
            save_db()
            answer_callback(call["id"], "✅ Country Deleted!", show_alert=True)
            txt, kb = apx_search_view(pid)
            edit_message(chat_id, msg_id, txt, reply_markup=kb)

    elif data == "voltx_control":
        edit_message(chat_id, msg_id, render_body_text(f"⚡ <b>Voltx Control Panel</b>\n\nTotal API Keys: {len(bot_settings.get('voltx_keys', []))}\nManage your Voltx API Keys below:"), reply_markup=voltx_control_keyboard())

    elif data == "toggle_voltx_auto":
        bot_settings["voltx_auto"] = not bot_settings.get("voltx_auto", False)
        save_db()
        edit_message(chat_id, msg_id, render_body_text(f"⚡ <b>Voltx Control Panel</b>\n\nTotal API Keys: {len(bot_settings.get('voltx_keys', []))}\nManage your Voltx API Keys below:"), reply_markup=voltx_control_keyboard())
        answer_callback(call["id"], f"✅ Voltx Auto Range is now {'ON' if bot_settings['voltx_auto'] else 'OFF'}!", show_alert=False)

    elif data == "add_voltx_key":
        user_states[chat_id] = "wait_for_add_voltx_key"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the new Voltx API Key:"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "voltx_control", "style": "danger"}]]})

    elif data == "view_voltx_keys":
        kb = []
        for idx, key in enumerate(bot_settings.get("voltx_keys", [])):
            safe_name = key[:10] + "..." if len(key)>10 else key
            kb.append([{"text": f"Delete {safe_name}", "icon_custom_emoji_id": "6224185666704511761", "callback_data": f"del_vtx_{idx}", "style": "danger"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "voltx_control", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text("🗑 <b>Select Voltx Key to Delete:</b>"), reply_markup={"inline_keyboard": kb})

    elif data.startswith("del_vtx_"):
        idx = int(data.split("_")[2])
        if 0 <= idx < len(bot_settings.get("voltx_keys", [])):
            del bot_settings["voltx_keys"][idx]
            save_db()
            answer_callback(call["id"], "✅ Voltx Key Deleted!", show_alert=True)
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": "view_voltx_keys", "id": call["id"]})

    elif data == "voltx_search_country":
        kb = []
        for idx, c in enumerate(bot_settings.get("voltx_search_countries", [])):
            kb.append([{"text": f"Delete {c}", "icon_custom_emoji_id": "6224185666704511761", "callback_data": f"del_vsc_{idx}", "style": "danger"}])
        kb.append([{"text": "Add Country Code", "icon_custom_emoji_id": "5397916757333654639", "callback_data": "add_voltx_search_country", "style": "success"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "voltx_control", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text("🌍 <b>Voltx Allowed Ranges:</b>\nOnly these ranges/codes will be allowed in Voltx Search Number."), reply_markup={"inline_keyboard": kb})

    elif data == "add_voltx_search_country":
        user_states[chat_id] = "wait_for_add_vsc"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the Voltx Range Code (e.g. 26134):"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "voltx_search_country", "style": "danger"}]]})

    elif data.startswith("del_vsc_"):
        idx = int(data.split("_")[2])
        if 0 <= idx < len(bot_settings.get("voltx_search_countries", [])):
            del bot_settings["voltx_search_countries"][idx]
            save_db()
            answer_callback(call["id"], "✅ Voltx Range Deleted!", show_alert=True)
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": "voltx_search_country", "id": call["id"]})

    elif data == "manage_voltx_srv":
        kb = []
        srvs = bot_settings.get("voltx_services", {})
        apps_db = bot_settings.get("premium_apps", {})
        for srv in srvs:
            emoji_id = "5257969839313526622"
            for app_key, app_data in apps_db.items():
                if srv.upper() == app_key or srv.upper() in app_key or app_key in srv.upper():
                    if "id" in app_data: emoji_id = app_data["id"]; break
            kb.append([{"text": f"{srv}", "icon_custom_emoji_id": emoji_id, "callback_data": f"vx_srv_{srv}", "style": "primary"}])
        kb.append([{"text": "Add New Service", "icon_custom_emoji_id": "5397916757333654639", "callback_data": "vx_add_srv", "style": "success"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "voltx_control", "style": "danger"}])
        edit_message(chat_id, msg_id, render_body_text("⚡ <b>Voltx Services Manager</b>\nManage your API-based dynamic services below:"), reply_markup={"inline_keyboard": kb})

    elif data == "vx_add_srv":
        user_states[chat_id] = "wait_vx_srv_name"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Enter Service Name (e.g. TELEGRAM):"), reply_markup=get_cancel_kb())

    elif data.startswith("vx_srv_"):
        srv = data.replace("vx_srv_", "")
        kb = []
        countries = bot_settings["voltx_services"].get(srv, {})
        flags_db = bot_settings.get("premium_flags", {})
        for c in countries:
            emoji_id = "5780471598922337683"
            for flag_code, flag_data in flags_db.items():
                iso = flag_data.get("iso", "").upper()
                name = flag_data.get("name", "").upper()
                if c.upper() == iso or c.upper() == name or c.upper() in name or name in c.upper():
                    if "id" in flag_data: emoji_id = flag_data["id"]; break
            kb.append([{"text": f"{c} ({len(countries[c])} Ranges)", "icon_custom_emoji_id": emoji_id, "callback_data": f"vx_cnt_{srv}_{c}", "style": "primary"}])
        kb.append([{"text": "Add Country", "icon_custom_emoji_id": "5397916757333654639", "callback_data": f"vx_add_cnt_{srv}", "style": "success"}])
        kb.append([{"text": "Delete Service", "icon_custom_emoji_id": "5445267414562389170", "callback_data": f"vx_del_srv_{srv}", "style": "danger"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_voltx_srv", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text(f"📂 <b>Service: {srv}</b>\nManage countries for this service:"), reply_markup={"inline_keyboard": kb})

    elif data.startswith("vx_add_cnt_"):
        srv = data.replace("vx_add_cnt_", "")
        user_states[chat_id] = "wait_vx_cnt_name"
        temp_data[chat_id] = {"msg_id": msg_id, "srv": srv}
        edit_message(chat_id, msg_id, render_body_text(f"🌍 Enter Country Name for <b>{srv}</b> (e.g. BD, INDIA):"), reply_markup=get_cancel_kb())

    elif data.startswith("vx_cnt_"):
        parts = data.split("_")
        srv, cnt = parts[2], parts[3]
        ranges = bot_settings["voltx_services"][srv].get(cnt, [])
        kb = []
        row = []
        for r in ranges:
            row.append({"text": f"Delete {r}", "icon_custom_emoji_id": "6224185666704511761", "callback_data": f"vx_dr_{srv}_{cnt}_{r}", "style": "danger"})
            if len(row) == 2:
                kb.append(row)
                row = []
        if row: kb.append(row)
        kb.append([{"text": "Add Range", "icon_custom_emoji_id": "5397916757333654639", "callback_data": f"vx_addr_{srv}_{cnt}", "style": "success"}])
        kb.append([{"text": "Delete Entire Country", "icon_custom_emoji_id": "5445267414562389170", "callback_data": f"vx_del_cnt_{srv}_{cnt}", "style": "danger"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"vx_srv_{srv}", "style": "primary"}])
        txt = f"📍 <b>Service: {srv} | Country: {cnt}</b>\n\n<b>Total Ranges:</b> {len(ranges)}\n<i>Click on a range below to delete it, or add a new one.</i>"
        edit_message(chat_id, msg_id, render_body_text(txt), reply_markup={"inline_keyboard": kb})

    elif data.startswith("vx_addr_"):
        parts = data.split("_")
        srv, cnt = parts[2], parts[3]
        user_states[chat_id] = "wait_vx_addr"
        temp_data[chat_id] = {"msg_id": msg_id, "srv": srv, "cnt": cnt}
        edit_message(chat_id, msg_id, render_body_text(f"📝 Send the new Range for <b>{cnt}</b> (e.g. 26134):"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"vx_cnt_{srv}_{cnt}", "style": "danger"}]]})

    elif data.startswith("vx_dr_"):
        parts = data.split("_")
        srv, cnt, rng = parts[2], parts[3], parts[4]
        if rng in bot_settings["voltx_services"].get(srv, {}).get(cnt, []):
            bot_settings["voltx_services"][srv][cnt].remove(rng)
            save_db()
            answer_callback(call["id"], f"✅ Range {rng} deleted!", show_alert=True)
        handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": f"vx_cnt_{srv}_{cnt}", "id": call["id"]})

    elif data.startswith("vx_del_srv_"):
        srv = data.replace("vx_del_srv_", "")
        if srv in bot_settings["voltx_services"]: del bot_settings["voltx_services"][srv]
        save_db()
        handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": "manage_voltx_srv", "id": call["id"]})

    elif data.startswith("vx_del_cnt_"):
        parts = data.split("_")
        srv, cnt = parts[3], parts[4]
        if cnt in bot_settings["voltx_services"].get(srv, {}): del bot_settings["voltx_services"][srv][cnt]
        save_db()
        handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": f"vx_srv_{srv}", "id": call["id"]})

    elif data == "manage_fj":
        user_states.pop(chat_id, None)  # Cancel from "Add Channel" lands here
        edit_message(chat_id, msg_id, render_body_text(f"{PEM['link']} <b>FORCE JOIN SYSTEM</b>\nManage channels below:"), reply_markup=fj_settings_keyboard())

    elif data == "toggle_fj":
        if not bot_settings["fj_on"]:
            # getChatMember only works where the bot is admin; turning ON otherwise would block every user.
            bot_id = int(TOKEN.split(":")[0])
            blind = [ch for ch in bot_settings["fj_channels"] if not api_call("getChatMember", {"chat_id": ch, "user_id": bot_id}).get("ok")]
            if blind:
                answer_callback(call["id"], "❌ Make the bot ADMIN in these channels first:\n" + "\n".join(blind), show_alert=True)
                return
        bot_settings["fj_on"] = not bot_settings["fj_on"]
        save_db()
        answer_callback(call["id"])
        edit_message(chat_id, msg_id, render_body_text(f"{PEM['link']} <b>FORCE JOIN SYSTEM</b>\nManage channels below:"), reply_markup=fj_settings_keyboard())

    elif data == "add_fj":
        user_states[chat_id] = "wait_for_add_fj"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Send Channel Username or Invite Link:\n<i>(Note: For private channels, use the numeric ID like -100...)</i>"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_fj", "style": "danger"}]]})

    elif data.startswith("del_fj_"):
        idx = int(data.split("_")[2])
        if 0 <= idx < len(bot_settings["fj_channels"]):
            del bot_settings["fj_channels"][idx]
            save_db()
            answer_callback(call["id"], "✅ Channel deleted!", show_alert=True)
            edit_message(chat_id, msg_id, render_body_text(f"{PEM['link']} <b>FORCE JOIN SYSTEM</b>\nManage channels below:"), reply_markup=fj_settings_keyboard())

    elif data == "manage_admins":
        edit_message(chat_id, msg_id, render_body_text(f"{PEM['user']} <b>ADMIN MANAGEMENT</b>\nManage your bot admins below:"), reply_markup=admin_settings_keyboard())

    elif data == "add_adm":
        user_states[chat_id] = "wait_for_add_adm"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the User ID of the new Admin:"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_admins", "style": "danger"}]]})

    elif data.startswith("del_adm_"):
        idx = int(data.split("_")[2])
        if 0 <= idx < len(bot_settings["admins"]):
            del bot_settings["admins"][idx]
            save_db()
            answer_callback(call["id"], "✅ Admin deleted!", show_alert=True)
            edit_message(chat_id, msg_id, render_body_text(f"{PEM['user']} <b>ADMIN MANAGEMENT</b>\nManage your bot admins below:"), reply_markup=admin_settings_keyboard())

    elif data.startswith("ph_") and is_admin(chat_id):
        ph_handle_callback(chat_id, msg_id, data)

    elif data.startswith("fwd_") and is_admin(chat_id):
        c = _fwd_cfg()
        if data == "fwd_main":
            user_states.pop(chat_id, None); temp_data.pop(chat_id, None)  # Cancel / back leaves the typing mode
        if data == "fwd_toggle":
            c["enabled"] = not c["enabled"]
            with _fwd_lock: _fwd_queue.clear()
        elif data == "fwd_int":
            seq = [5, 10, 15, 20, 30, 60]
            c["interval"] = seq[(seq.index(c["interval"]) + 1) % len(seq)] if c["interval"] in seq else 10
        elif data in ("fwd_c", "fwd_s"):
            user_states[chat_id] = "wait_fwd_" + data[4]
            temp_data[chat_id] = {"msg_id": msg_id}
            what = "country ISO codes (e.g. BD,US,IN)" if data == "fwd_c" else "service names (e.g. Facebook,Instagram,WhatsApp)"
            edit_message(chat_id, msg_id, render_body_text(f"📝 Send {what}\nSend <b>ALL</b> for everything."), reply_markup={"inline_keyboard": [[{"text": "Cancel", "callback_data": "fwd_main", "style": "danger"}]]})
            return
        elif data == "fwd_clear":
            c["countries"], c["services"] = [], []
        save_db()
        edit_message(chat_id, msg_id, fwd_view_text(), reply_markup=fwd_view_kb())

    elif data.startswith("demo_") and is_admin(chat_id):
        c = _demo_cfg()
        if data == "demo_main":
            user_states.pop(chat_id, None); temp_data.pop(chat_id, None)  # Cancel / back leaves the typing mode
        elif data == "demo_toggle":
            c["enabled"] = not c["enabled"]
            _demo_state["last"] = 0.0
        elif data == "demo_test":
            if not (bot_settings.get("fw_groups") or []):
                answer_callback(call["id"], "❌ Add an OTP forward group first (OTP Group > Add Forward Group).", show_alert=True)
                return
            sent = demo_send_one()
            answer_callback(call["id"], f"✅ Test OTP sent to {sent} group(s)." if sent else "❌ Could not send. Make the bot an ADMIN of the group.", show_alert=True)
            return
        elif data in ("demo_int", "demo_svc", "demo_iso"):
            user_states[chat_id] = "wait_" + data
            temp_data[chat_id] = {"msg_id": msg_id}
            what = {"demo_int": "the interval in seconds (minimum 5), e.g. <b>60</b>",
                    "demo_svc": "service names, e.g. <b>FACEBOOK</b> or <b>FACEBOOK,WHATSAPP,TELEGRAM</b>",
                    "demo_iso": "country ISO codes, e.g. <b>US</b> or <b>US,BD,RU</b>"}[data]
            edit_message(chat_id, msg_id, render_body_text(f"📝 Send {what}"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "callback_data": "demo_main", "style": "danger"}]]})
            return
        save_db()
        edit_message(chat_id, msg_id, demo_view_text(), reply_markup=demo_view_kb())

    elif data == "manage_otp_groups":
        edit_message(chat_id, msg_id, render_body_text(otp_mgmt_text()), reply_markup=otp_groups_list_keyboard())

    elif data == "add_fw":
        user_states[chat_id] = "wait_for_add_fw_id"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the Group ID/Username to forward messages to:"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_otp_groups", "style": "danger"}]]})

    elif data.startswith("manage_fw_"):
        idx = int(data.split("_")[2])
        if 0 <= idx < len(bot_settings["fw_groups"]):
            grp_id = bot_settings["fw_groups"][idx]["chat_id"]
            edit_message(chat_id, msg_id, render_body_text(f"🛡 <b>Manage Group:</b> {grp_id}"), reply_markup=specific_fw_group_keyboard(idx))

    elif data.startswith(("gbe_", "gbr_", "gbl_", "gbi_", "gbk_", "gbp_", "gbn_")) and is_admin(chat_id):
        parts = data.split("_")
        kind = parts[0]
        color = parts[1] if kind == "gbk" else None
        try:
            idx, b_idx = int(parts[-2]), int(parts[-1])
        except ValueError:
            return
        btn = gb_get(idx, b_idx)
        if btn is None:
            edit_message(chat_id, msg_id, render_body_text("❌ Button not found."), reply_markup=specific_fw_group_keyboard(idx) if 0 <= idx < len(bot_settings["fw_groups"]) else None)
            return
        user_states.pop(chat_id, None)
        temp_data.pop(chat_id, None)
        if kind in ("gbr", "gbl", "gbi"):
            field = {"gbr": "text", "gbl": "url", "gbi": "emoji"}[kind]
            user_states[chat_id] = "gb_input"
            temp_data[chat_id] = {"msg_id": msg_id, "gb_idx": idx, "gb_b": b_idx, "gb_field": field}
            edit_message(chat_id, msg_id, render_body_text(GB_PROMPTS[field]), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"gbe_{idx}_{b_idx}", "style": "danger"}]]})
            return
        if kind == "gbk" and color in GB_COLORS:
            btn["style"] = GB_COLORS[color][0]
            save_db()
        elif kind in ("gbp", "gbn"):
            buttons = bot_settings["fw_groups"][idx]["buttons"]
            j = b_idx + (-1 if kind == "gbp" else 1)
            if 0 <= j < len(buttons):
                buttons[b_idx], buttons[j] = buttons[j], buttons[b_idx]
                b_idx = j
                save_db()
        t, k = gb_edit_view(idx, b_idx)
        edit_message(chat_id, msg_id, t, reply_markup=k)

    elif data.startswith("add_fwbtn_"):
        idx = int(data.split("_")[2])
        user_states[chat_id] = "wait_for_add_fw_btn"
        temp_data[chat_id] = {"msg_id": msg_id, "fw_idx": idx}
        edit_message(chat_id, msg_id, render_body_text("📝 Send Custom Inline Button format:\n<code>Button Text - https://link.com</code>"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"manage_fw_{idx}", "style": "danger"}]]})

    elif data.startswith("del_fwbtn_"):
        parts = data.split("_")
        idx, b_idx = int(parts[2]), int(parts[3])
        if 0 <= idx < len(bot_settings["fw_groups"]):
            if 0 <= b_idx < len(bot_settings["fw_groups"][idx]["buttons"]):
                del bot_settings["fw_groups"][idx]["buttons"][b_idx]
                save_db()
                answer_callback(call["id"], "✅ Button deleted!", show_alert=True)
                edit_message(chat_id, msg_id, render_body_text(f"🛡 <b>Manage Group:</b> {bot_settings['fw_groups'][idx]['chat_id']}"), reply_markup=specific_fw_group_keyboard(idx))

    elif data.startswith("del_fw_"):
        idx = int(data.split("_")[2])
        if 0 <= idx < len(bot_settings["fw_groups"]):
            del bot_settings["fw_groups"][idx]
            save_db()
            answer_callback(call["id"], "✅ Group deleted!", show_alert=True)
            edit_message(chat_id, msg_id, render_body_text(otp_mgmt_text()), reply_markup=otp_groups_list_keyboard())

    elif (data == "otpfmt_menu" or data.startswith("otpfmt_pg_") or (data.startswith("otpfmt_") and data[7:] in OTP_FORMATS)) and is_admin(chat_id):
        fmt_keys, per_page = list(OTP_FORMATS), 8
        cur = bot_settings.get("otp_format", "normal")
        page = 0
        if data.startswith("otpfmt_pg_"):
            page = arz_int(data[10:])
        elif data == "otpfmt_menu":
            page = fmt_keys.index(cur) // per_page if cur in fmt_keys else 0
        else:
            bot_settings["otp_format"] = cur = data[7:]
            save_db()
            page = fmt_keys.index(cur) // per_page
            otp_format_preview(chat_id)
        pages = (len(fmt_keys) + per_page - 1) // per_page
        page = max(0, min(page, pages - 1))
        kb = [[{"text": OTP_FORMATS[key] + (" (selected)" if key == cur else ""), "icon_custom_emoji_id": "5341715473882955310", "callback_data": f"otpfmt_{key}", "style": "success" if key == cur else "primary"}] for key in fmt_keys[page * per_page:(page + 1) * per_page]]
        nav = []
        if page > 0:
            nav.append({"text": "◀ Prev", "callback_data": f"otpfmt_pg_{page - 1}", "style": "primary"})
        if page < pages - 1:
            nav.append({"text": "Next ▶", "callback_data": f"otpfmt_pg_{page + 1}", "style": "primary"})
        if nav:
            kb.append(nav)
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_otp_groups", "style": "danger"}])
        edit_message(chat_id, msg_id, render_body_text(f"🎨 <b>OTP GROUP FORMAT</b>  ({page + 1}/{pages})\nChoose how OTP messages look in the OTP groups. Tap a format to apply it and see a preview:"), reply_markup={"inline_keyboard": kb})

    elif data == "edit_channel_link":
        user_states[chat_id] = "wait_for_channel_link"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the new Channel button link (shown in every OTP group message):"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_otp_groups", "style": "danger"}]]})

    elif data in ("edit_sell_msg", "edit_sell_link"):
        user_states[chat_id] = "wait_for_" + data[5:]
        temp_data[chat_id] = {"msg_id": msg_id}
        if data == "edit_sell_msg":
            prompt = "📝 Send the new message shown after a user takes numbers.\nUse {country} for country name and {count} for number count.\n\nCurrent:\n" + str(bot_settings.get("sell_msg", ""))
        else:
            prompt = "📝 Send the new Messenger FB ID Buy/Sell group link.\n\nCurrent:\n" + str(bot_settings.get("sell_group_link", ""))
        edit_message(chat_id, msg_id, render_body_text(prompt), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_otp_groups", "style": "danger"}]]})

    elif data == "edit_otp_link":
        user_states[chat_id] = "wait_for_otp_link"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the new OTP Group Link:\n\nCurrent:\n" + html.escape(str(bot_settings.get("otp_link", "")))), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_otp_groups", "style": "danger"}]]})

    elif data == "manage_panels":
        api_count = len([p for p in bot_settings["panels"] if p.get("type") == "API Panel"])
        cpt_count = len([p for p in bot_settings["panels"] if p.get("type", "API Panel") == "Auto Captcha Panel"])
        text = f"{PEM['gear']} <b>Panel Management</b>\n\nSelect which type of panel system you want to manage:"
        kb = {"inline_keyboard": [
            [{"text": f"Manage API Panels ({api_count})", "icon_custom_emoji_id": "5336972142066047577", "callback_data": "manage_api_panels", "style": "primary"}],
            [{"text": f"Manage Auto Captcha Panels ({cpt_count})", "icon_custom_emoji_id": "5353022963132174959", "callback_data": "manage_cpt_panels", "style": "success"}],
            [{"text": "Back to System", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "system_settings", "style": "danger"}]
        ]}
        edit_message(chat_id, msg_id, render_body_text(text), reply_markup=kb)

    elif data in ["manage_api_panels", "manage_cpt_panels"]:
        p_type = "API Panel" if data == "manage_api_panels" else "Auto Captcha Panel"
        p_list = [p for p in bot_settings["panels"] if p.get("type", "API Panel") == p_type]
        icon = f"{PEM['world']} API" if p_type == 'API Panel' else f"{PEM['lock']} Auto Captcha"
        
        text = f"{icon} <b>{p_type}s Management</b>\n\n👀 <b>Active Monitors:</b> {len(p_list)}\n\n🟢 <b>Available Providers:</b>\n"
        for p in p_list:
            status = "Monitoring" if p['status'] == 'ON' else "Stopped"
            login_state = p.get('login_status', '')
            if p['type'] == 'Auto Captcha Panel':
                conf = f" {login_state}" if login_state else f"{PEM['ok']} Configured"
            else:
                conf = f"{PEM['ok']} Configured" if p.get('api_url') else f"{PEM['no']} Not Configured"
            text += f"• {p['name']}: {PEM['ok'] if p['status']=='ON' else PEM['no']} {status} | {conf}\n"
        edit_message(chat_id, msg_id, render_body_text(text), reply_markup=typed_panels_list_keyboard(p_type))

    elif data in ["add_api_panel", "add_cpt_panel"]:
        user_states[chat_id] = "wait_for_panel_name"
        p_type = "api" if data == "add_api_panel" else "logc"
        temp_data[chat_id] = {"msg_id": msg_id, "add_type": p_type}
        edit_message(chat_id, msg_id, render_body_text("📝 Please send the name of the New Provider:"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"manage_{'api' if p_type=='api' else 'cpt'}_panels", "style": "danger"}]]})

    elif data.startswith("add_ptype_"):
        pass

    elif data in ["list_del_api", "list_del_cpt"]:
        p_type = "API Panel" if data == "list_del_api" else "Auto Captcha Panel"
        kb = []
        for idx, p in enumerate(bot_settings["panels"]):
            if p.get("type", "API Panel") == p_type:
                kb.append([{"text": f"Delete {p['name']}", "icon_custom_emoji_id": "6224185666704511761", "callback_data": f"do_del_pnl_{idx}", "style": "danger"}])
        kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"manage_{'api' if p_type=='API Panel' else 'cpt'}_panels", "style": "primary"}])
        edit_message(chat_id, msg_id, render_body_text(f"{PEM['trash']} <b>Select a Provider to Delete:</b>"), reply_markup={"inline_keyboard": kb})

    elif data.startswith("do_del_pnl_"):
        idx = int(data.split("_")[3])
        if 0 <= idx < len(bot_settings["panels"]):
            p_type = bot_settings["panels"][idx].get("type", "API Panel")
            del bot_settings["panels"][idx]
            old_sessions = dict(panel_sessions)
            panel_sessions.clear()
            for s_idx, s_val in old_sessions.items():
                if s_idx < idx: panel_sessions[s_idx] = s_val
                elif s_idx > idx: panel_sessions[s_idx - 1] = s_val
            save_db()
            answer_callback(call["id"], "✅ Provider Deleted!", show_alert=True)
            handle_callback({"message": {"chat": {"id": chat_id}, "message_id": msg_id}, "data": f"manage_{'api' if p_type=='API Panel' else 'cpt'}_panels", "id": "internal"})

    elif data.startswith("tog_pnl_"):
        idx = int(data.split("_")[2])
        if 0 <= idx < len(bot_settings["panels"]):
            p = bot_settings["panels"][idx]
            
            p["status"] = "ON" if p["status"] == "OFF" else "OFF"
            save_db()
            
            if p["type"] == "Auto Captcha Panel":
                text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>Type:</b> {p['type']}\n<b>Status:</b> {'🟢 Monitoring' if p['status'] == 'ON' else '🔴 Stopped'}\n<b>Login Status:</b> {p.get('login_status', 'Unknown')}\n<b>Login URL:</b> <code>{p.get('login_url', 'None')}</code>\n<b>User:</b> <code>{p.get('username', 'None')}</code>"
            else:
                text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>Type:</b> {p['type']}\n<b>Status:</b> {'🟢 Monitoring' if p['status'] == 'ON' else '🔴 Stopped'}\n<b>API URL:</b> <code>{p.get('api_url', 'None')}</code>\n<b>Token:</b> <code>{p.get('token', 'None')}</code>"
            edit_message(chat_id, msg_id, render_body_text(text), reply_markup=panel_config_keyboard(idx))

    elif data.startswith("conf_pnl_"):
        idx = int(data.split("_")[2])
        if 0 <= idx < len(bot_settings["panels"]):
            p = bot_settings["panels"][idx]
            if p["type"] == "Auto Captcha Panel":
                text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>Type:</b> {p['type']}\n<b>Status:</b> {'🟢 Monitoring' if p['status'] == 'ON' else '🔴 Stopped'}\n<b>Login Status:</b> {p.get('login_status', 'Unknown')}\n<b>Login URL:</b> <code>{p.get('login_url', 'None')}</code>\n<b>User:</b> <code>{p.get('username', 'None')}</code>\n<b>Num Col:</b> {p.get('num_col_name')} (Idx: {p.get('num_col_idx')})\n<b>Msg Col:</b> {p.get('msg_col_name')} (Idx: {p.get('msg_col_idx')})"
            else:
                text = f"⚙️ <b>Configure {p['name']}</b>\n\n<b>Type:</b> {p['type']}\n<b>Status:</b> {'🟢 Monitoring' if p['status'] == 'ON' else '🔴 Stopped'}\n<b>API URL:</b> <code>{p.get('api_url', 'None')}</code>\n<b>Token:</b> <code>{p.get('token', 'None')}</code>\n<b>Full API URL:</b> <code>{p.get('full_api_url', 'None')}</code>"
            edit_message(chat_id, msg_id, render_body_text(text), reply_markup=panel_config_keyboard(idx))

    elif data.startswith("set_p_api_"):
        idx = int(data.split("_")[3])
        user_states[chat_id] = "wait_for_p_api"
        temp_data[chat_id] = {"msg_id": msg_id, "p_idx": idx}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the API URL for this provider:"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"conf_pnl_{idx}", "style": "danger"}]]})

    elif data.startswith("set_p_tok_"):
        idx = int(data.split("_")[3])
        user_states[chat_id] = "wait_for_p_tok"
        temp_data[chat_id] = {"msg_id": msg_id, "p_idx": idx}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the Token for this provider:"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"conf_pnl_{idx}", "style": "danger"}]]})

    elif data.startswith("set_p_fapi_"):
        idx = int(data.split("_")[3])
        user_states[chat_id] = "wait_for_p_fapi"
        temp_data[chat_id] = {"msg_id": msg_id, "p_idx": idx}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the FULL API URL (Example: http://api.com/get?key=YOUR_TOKEN&start=0):"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"conf_pnl_{idx}", "style": "danger"}]]})

    elif data.startswith("set_p_rec_"):
        idx = int(data.split("_")[3])
        user_states[chat_id] = "wait_for_p_rec"
        temp_data[chat_id] = {"msg_id": msg_id, "p_idx": idx}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the number of records to fetch (e.g. 10).\nType <code>0</code> for Unlimited:"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": f"conf_pnl_{idx}", "style": "danger"}]]})

    elif data.startswith("test_p_conn_"):
        idx = int(data.split("_")[3])
        p = bot_settings["panels"][idx]
        wait_msg = send_message(chat_id, render_body_text("⏳ Testing connection. Please wait..."))
        wait_msg_id = wait_msg.get("result", {}).get("message_id") if wait_msg else None
        answer_callback(call["id"])
        
        try:
            parsed = []
            raw_text = ""
            
            if p["type"] == "Auto Captcha Panel":
                sess = panel_sessions.get(idx)
                if not sess:
                    success = attempt_auto_login(p, idx)
                    if not success:
                        if wait_msg_id: delete_message(chat_id, wait_msg_id)
                        send_message(chat_id, render_body_text(f"❌ <b>Auto Login Failed!</b>\nReason: {html.escape(str(p.get('login_status', 'Unknown')))}"))
                        return
                    sess = panel_sessions.get(idx)
                    
                login_url = p.get("login_url", "").strip()
                if not login_url.startswith("http"): login_url = "http://" + login_url
                msg_link = p.get("msg_link", "").strip()
                if not msg_link.startswith("http") and msg_link != "": msg_link = "http://" + msg_link
                check_url = msg_link if msg_link else f"{login_url.split('/login')[0]}/client/SMSCDRStats"
                
                # 🌟 test connection supports sAjaxSource & HTML table parser
                parsed, raw_text = fetch_cpt_panel_cdrs(p, sess, check_url)
                
            else:
                full_url = p.get("full_api_url", "").strip()
                url = p.get("api_url", "").strip()
                token = p.get("token", "").strip()
                if not full_url and not url:
                    if wait_msg_id: delete_message(chat_id, wait_msg_id)
                    send_message(chat_id, render_body_text("❌ Please Set API URL or Full API URL first!"))
                    return
                
                urls_to_try = []
                if full_url:
                    urls_to_try.append(full_url)
                else:
                    if "{token}" in url or "{key}" in url:
                        urls_to_try.append(url.replace("{token}", token).replace("{key}", token))
                    elif "token=" in url or "key=" in url:
                        urls_to_try.append(url)
                    else:
                        sep = '&' if '?' in url else '?'
                        urls_to_try.append(f"{url}{sep}token={token}")
                        urls_to_try.append(f"{url}{sep}key={token}&start=0")
                        urls_to_try.append(f"{url}{sep}key={token}")
                    
                parsed = []
                raw_text = ""
                headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'}
                for try_url in urls_to_try:
                    try:
                        res = requests.get(try_url, headers=headers, timeout=10)
                        raw_text = res.text
                        parsed = parse_panel_response(raw_text, p)
                        if parsed:
                            if not full_url and try_url != url and token:
                                p["api_url"] = try_url.replace(token, "{token}")
                                save_db()
                            break
                    except: pass
                 
            if wait_msg_id: delete_message(chat_id, wait_msg_id)
                 
            if parsed:
                txt = f"✅ <b>Connection Successful!</b>\n\n🎯 <b>Parsed Data Sample (Max 3):</b>\n\n"
                
                for i, sample in enumerate(parsed[:3]):
                    num = sample['number']
                    msg = sample['message']
                    otp = sample['otp']
                    
                    detected_app = detect_service(msg)
                    app_name = detected_app if detected_app else p.get("name", "Unknown")
                    app_full_name, prem_app_html = get_service_info_html(app_name, msg)
                    
                    txt += f"<b>{i+1}.</b> {prem_app_html} <b>{app_full_name}</b>\n"
                    txt += f"📱 Number: <code>{num}</code>\n"
                    txt += f"📝 Full Msg: <code>{html.escape(msg)}</code>\n"
                    txt += f"🔐 OTP: <code>{otp}</code>\n"
                    txt += "➖" * 12 + "\n"
                    
                send_message(chat_id, render_body_text(txt))
            else:
                if p["type"] == "Auto Captcha Panel":
                    try:
                        soup = BeautifulSoup(raw_text, 'html.parser')
                        tables = soup.find_all('table')
                        if tables:
                            full_table_data = "🔍 FULL TABLE DATA (A-Z)\n" + "="*50 + "\n\n"
                            for t_idx, table in enumerate(tables):
                                full_table_data += f"--- Table {t_idx+1} ---\n"
                                rows = table.find_all('tr')
                                for r_idx, row in enumerate(rows):
                                    cols = row.find_all(['th', 'td'])
                                    col_texts = [f"[{c_idx+1}] {c.get_text(separator=' ', strip=True)}" for c_idx, c in enumerate(cols)]
                                    full_table_data += f"Row {r_idx+1}: {' | '.join(col_texts)}\n"
                                full_table_data += "\n" + "="*50 + "\n"
                            
                            send_document(chat_id, f"Full_Panel_Data_{idx}.txt", full_table_data.encode('utf-8'))
                            fail_txt = f"⚠️ <b>Connected, but couldn't parse OTP data!</b>\n\n<i>The complete response has been sent as a text file. Open it, check the correct column positions (e.g. [1], [3]), and update the panel settings.</i>"
                            send_message(chat_id, render_body_text(fail_txt))
                        else:
                            send_message(chat_id, render_body_text(f"⚠️ <b>Connected, but no HTML Table found!</b>\nMake sure the message link is correct."))
                    except Exception as e:
                        send_message(chat_id, render_body_text(f"❌ <b>Error parsing HTML:</b> {html.escape(str(e))}"))
                else:
                    safe_html = html.escape(str(raw_text)[:300])
                    send_message(chat_id, render_body_text(f"⚠️ <b>Connected, but couldn't find/parse OTP data.</b>\n\n<i>Make sure your API config is correct.</i>\n\nRaw HTML/Data (excerpt):\n<code>{safe_html}...</code>"))
        except Exception as e:
            if wait_msg_id: delete_message(chat_id, wait_msg_id)
            send_message(chat_id, render_body_text(f"❌ <b>Connection Failed!</b>\nError: {html.escape(str(e))}"))

    elif data == "dxa_control":
        if chat_id in user_states: del user_states[chat_id]
        edit_message(chat_id, msg_id, render_body_text("🕹 <b>BOT CONTROL PANEL</b>"), reply_markup=dxa_control_keyboard())

    elif data == "dxa_toggle_w":
        bot_settings["withdraw_on"] = not bot_settings["withdraw_on"]
        save_db()
        edit_message(chat_id, msg_id, render_body_text("🕹 <b>BOT CONTROL PANEL</b>"), reply_markup=dxa_control_keyboard())

    elif data == "manage_w_methods":
        edit_message(chat_id, msg_id, render_body_text("💳 <b>WITHDRAWAL METHODS</b>\n\nManage your withdrawal methods below:"), reply_markup=w_methods_keyboard())

    elif data == "add_wm":
        user_states[chat_id] = "wait_for_add_wm"
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text("📝 Send the name of the new Withdrawal Method:"), reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "manage_w_methods", "style": "danger"}]]})

    elif data.startswith("del_wm_"):
        idx = int(data.split("_")[2])
        if 0 <= idx < len(bot_settings["w_methods"]):
            del bot_settings["w_methods"][idx]
            save_db()
            answer_callback(call["id"], "✅ Method deleted!", show_alert=True)
            edit_message(chat_id, msg_id, render_body_text("💳 <b>WITHDRAWAL METHODS</b>\n\nManage your withdrawal methods below:"), reply_markup=w_methods_keyboard())

    elif data.startswith("dxa_"):
        key = data.replace("dxa_", "")
        key_map = {"min_w": "min_withdraw", "otp_r": "otp_reward", "ref_r": "refer_reward", "cool": "cooldown", "num_req": "num_req", "num_share": "num_share", "sup_link": "support_link", "w_group": "w_group", "dup_win": "dup_window"}
        if key in key_map:
            temp_data[chat_id] = {"msg_id": msg_id, "key": key_map[key]}
            user_states[chat_id] = "set_dxa"
            cancel_kb = {"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "cancel_dxa_edit", "style": "danger"}]]}
            edit_message(chat_id, msg_id, render_body_text(f"📝 Please send the new value for <code>{key_map[key]}</code>:"), reply_markup=cancel_kb)
            answer_callback(call["id"])

    elif data == "back_to_services":
        local_srvs = set([b["service"] for b in number_batches.values() if b["numbers"]])
        stex_srvs = set(bot_settings.get("stex_services", {}).keys())
        voltx_srvs = set(bot_settings.get("voltx_services", {}).keys())
        all_services = local_srvs.union(stex_srvs).union(voltx_srvs).union(api_all_services())
        
        if not all_services:
            answer_callback(call["id"], "❌ No numbers or services available!", show_alert=True)
            return
            
        c_msg = bot_settings["custom_messages"].get("get_number", {})
        txt = render_body_text(get_number_header_text(c_msg))
        
        kb = service_buttons_multi() or service_buttons(all_services)
        
        for b in c_msg.get("buttons", []): 
            b_copy = b.copy()
            if "style" not in b_copy: b_copy["style"] = "primary"
            kb.append([b_copy])
        kb.append([{"text": "Close", "icon_custom_emoji_id": "6224185666704511761", "callback_data": "close_msg", "style": "danger"}])
        
        edit_message(chat_id, msg_id, txt, reply_markup={"inline_keyboard": kb})

    elif data.startswith("g_s_"):
        service = data.split("g_s_")[1]
        page = 1
        m_pg = re.match(r'^(.*)_pg(\d+)$', service)
        if m_pg:
            service, page = m_pg.group(1), int(m_pg.group(2))
        service, src_pid = split_src(service)
        tok = f"{service}~{src_pid}" if src_pid else service
        if src_pid:
            all_countries = set(source_services(src_pid).get(service, set()))
        else:
            local_cnts = set([b["country"] for b in number_batches.values() if b["service"] == service and b["numbers"]])
            stex_cnts = set(bot_settings.get("stex_services", {}).get(service, {}).keys())
            voltx_cnts = set(bot_settings.get("voltx_services", {}).get(service, {}).keys())
            all_countries = local_cnts.union(stex_cnts).union(voltx_cnts).union(api_countries_for_service(service))
        
        # Busiest countries (last 15 minutes) first, then A-Z, so the pages stay in a stable order.
        hit_now, hits = time.time(), {c: 0 for c in all_countries}
        for t in recent_traffic:
            if hit_now - t.get("time", 0) <= 900 and str(t.get("service", "")).upper() == service.upper():
                iso = str(t.get("iso", "XX")).upper()
                full = str(get_flag_info_html(iso, return_full_name=True)).upper()
                for c in all_countries:
                    if c.upper() in (iso, full):
                        hits[c] += 1
                        break
        sorted_countries = sorted(all_countries, key=lambda c: (-hits[c], str(c)))
        
        c_msg = bot_settings["custom_messages"].get("select_country", {})
        txt = country_screen_text(service, len(sorted_countries), src_short(src_pid) if src_pid else "")

        btns = [{"text": ph_strip_rate(c), "icon_custom_emoji_id": country_flag_id(c), "callback_data": f"g_c_{tok}_{c}", "style": "success"} for c in sorted_countries]
        c_cols, per_page = get_country_layout()
        total_pages = max(1, -(-len(btns) // per_page)) if per_page else 1
        page = min(max(page, 1), total_pages)
        shown = btns[(page - 1) * per_page: page * per_page] if per_page else btns
        kb = [shown[i:i + c_cols] for i in range(0, len(shown), c_cols)]  # admin-chosen columns per row
        if total_pages > 1:
            nav = []
            if page > 1:
                nav.append({"_bid": "page_nav", "text": "Previous", "icon_custom_emoji_id": "5217847530439593648", "callback_data": f"g_s_{tok}_pg{page - 1}", "style": "success"})
            nav.append({"_bid": "page_nav", "text": f"Page {page} / {total_pages}", "icon_custom_emoji_id": "5224450179368767019", "callback_data": "ignore", "style": "success"})
            if page < total_pages:
                nav.append({"_bid": "page_nav", "text": "Next", "icon_custom_emoji_id": "5217665157538270880", "callback_data": f"g_s_{tok}_pg{page + 1}", "style": "success"})
            kb.append(nav)

        for b in c_msg.get("buttons", []): 
            b_copy = b.copy()
            if "style" not in b_copy: b_copy["style"] = "primary"
            kb.append([b_copy])
            
        refresh_cb = f"g_s_{tok}_pg{page}" if total_pages > 1 else f"g_s_{tok}"
        kb.append([{"text": "Refresh", "icon_custom_emoji_id": "5386367538735104399", "callback_data": refresh_cb, "style": "success", "_c": True},
                   {"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "back_to_services", "style": "primary", "_c": True}])
        edit_message(chat_id, msg_id, txt, reply_markup={"inline_keyboard": kb})

    elif data.startswith("frn_"):
        now = time.time()
        if now - user_cooldowns.get(chat_id, 0) < bot_settings["cooldown"]:
            answer_callback(call["id"], f"⌛ Please wait {int(bot_settings['cooldown'] - (now - user_cooldowns.get(chat_id, 0)))}s.", show_alert=True)
            return
        user_cooldowns[chat_id] = now
        expire_previous_number(chat_id)
        f_parts = data.split("_")
        f_service, f_country = f_parts[1], f_parts[2]
        fetched_nums = take_fresh_numbers(chat_id, f_service, f_country, bot_settings["num_req"])
        if len(fetched_nums) < bot_settings["num_req"]:
            fetched_nums += take_fresh_panel_numbers(chat_id, f_service, f_country, bot_settings["num_req"] - len(fetched_nums))
        save_db()
        if not fetched_nums:
            answer_callback(call["id"], "❌ এই মুহূর্তে কোনো ফ্রেশ নম্বর নেই!", show_alert=True)
            return
        text_numbers, kb = number_card_view(fetched_nums, f_service, f"frn_{f_service}_{f_country}", None, "get_number")
        fx_popup(chat_id, "number", fetched_nums[0])
        try:
            edit_message(chat_id, msg_id, text_numbers, reply_markup={"inline_keyboard": kb})
            otp_window_reset(fetched_nums); user_active_sessions[chat_id] = {"msg_id": msg_id, "nums": fetched_nums}
        except Exception:
            msg_res = send_message(chat_id, text_numbers, reply_markup={"inline_keyboard": kb})
            if msg_res and "result" in msg_res:
                otp_window_reset(fetched_nums); user_active_sessions[chat_id] = {"msg_id": msg_res["result"]["message_id"], "nums": fetched_nums}

    elif data.startswith("g_c_") or data.startswith("c_n_"):
        # Check the global cooldown for all number assignment methods.
        now = time.time()
        if now - user_cooldowns.get(chat_id, 0) < bot_settings["cooldown"]:
            answer_callback(call["id"], f"⌛ Please wait {int(bot_settings['cooldown'] - (now - user_cooldowns.get(chat_id, 0)))}s.", show_alert=True)
            return
        
        # Update the cooldown.
        user_cooldowns[chat_id] = now
        
        # Expire the previous numbers.
        expire_previous_number(chat_id)

        # Handle requests from number search.
        if data.startswith("c_n_s_"):
            is_voltx_req = data.endswith("_vtx")
            clean_data = data[:-4] if is_voltx_req else data
            parts_s = clean_data.split("_", 4)
            
            query = parts_s[3] if len(parts_s) > 3 else ""
            service_from_cb = parts_s[4] if len(parts_s) > 4 else None
            
            allowed_countries = bot_settings.get("search_countries", [])
            voltx_allowed = bot_settings.get("voltx_search_countries", [])
            
            is_stex_allowed = any(query.startswith(c) for c in allowed_countries) if allowed_countries else False
            is_voltx_allowed = any(query.startswith(c) for c in voltx_allowed) if voltx_allowed else False
            is_api_allowed = any(prov(pid)["on"] and (not prov(pid)["search"] or any(query.startswith(c) for c in prov(pid)["search"])) for pid in tuple(API_PROV_LABELS))

            if not is_voltx_req and not is_stex_allowed and not is_voltx_allowed and not is_api_allowed:
                answer_callback(call["id"], "❌ This country code is not allowed for search!", show_alert=True)
                return
                
            edit_message(chat_id, msg_id, render_body_text("⌛ <i>Processing... Finding Number...</i>"))
            wait_msg_id = msg_id
            
            found_indices = []
            for b_id, b_data in number_batches.items():
                for idx, n_obj in enumerate(b_data["numbers"]):
                    if n_obj["num"].replace("+", "").startswith(query) and chat_id not in n_obj.get("used_by", []):
                        found_indices.append((b_id, idx))
            
            fetched_nums = []
            if not found_indices:
                api_found = False
                req_count = src_req_total()
                
                # Try Voltx first.
                if is_voltx_allowed or is_voltx_req:
                    voltx_keys = bot_settings.get("voltx_keys", [])
                    for _ in range(src_count("voltx")):
                        if len(fetched_nums) >= src_count("voltx"): break
                        for api_key in voltx_keys:
                            try:
                                headers = {"mauthapi": api_key}
                                payload = {"rid": query}
                                res = requests.post(f"{VOLTX_BASE_URL}/getnum", json=payload, headers=headers, timeout=10)
                                resp_data = res.json()
                                if resp_data.get("meta", {}).get("code") == 200 and resp_data.get("data"):
                                    num_str = str(resp_data["data"].get("no_plus_number", "")).replace("+", "")
                                    if not num_str: num_str = str(resp_data["data"].get("national_number", ""))
                                    fetched_nums.append(num_str)
                                    voltx_assigned_numbers[num_str] = chat_id 
                                    api_found = True
                                    global total_assigned_stats
                                    total_assigned_stats += 1
                                    is_voltx_req = True # Mark this request as a Voltx assignment.
                                    break
                            except: continue

                # Try StexSMS if Voltx is empty or more numbers are needed.
                if len(fetched_nums) < req_count and (is_stex_allowed and not is_voltx_req):
                    stex_keys = bot_settings.get("stex_keys", [])
                    for _ in range(min(src_count("stex"), req_count - len(fetched_nums))):
                        for api_key in stex_keys:
                            try:
                                headers = {"mauthapi": api_key}
                                res = requests.post(f"{STEX_BASE_URL}/getnum", json={"rid": query}, headers=headers, timeout=10)
                                resp_data = res.json()
                                if resp_data.get("meta", {}).get("code") == 200 and resp_data.get("data"):
                                    num_str = str(resp_data["data"].get("no_plus_number", "")).replace("+", "")
                                    if not num_str: num_str = str(resp_data["data"].get("national_number", ""))
                                    fetched_nums.append(num_str)
                                    stex_assigned_numbers[num_str] = chat_id 
                                    api_found = True
                                    total_assigned_stats += 1
                                    break
                            except: continue

                # Try the extra API panels (MiahSMS / MK Network / Zenex / Mino SMS / Zebra SMS).
                need_api = req_count - len(fetched_nums)
                _api_cnt = {}
                if need_api > 0:
                    with ThreadPoolExecutor(max_workers=need_api) as pool:
                        for num_api, _pid in pool.map(lambda _: api_take_number(query, chat_id, counts=_api_cnt), range(need_api)):
                            if num_api:
                                fetched_nums.append(num_api)
                                api_found = True
                                total_assigned_stats += 1

                if not api_found:
                    answer_callback(call["id"], "❌ Number out of stock!", show_alert=True)
                    delete_message(chat_id, wait_msg_id)
                    return
                save_db()
            else:
                random.shuffle(found_indices)
                for b_id, idx in found_indices:
                    if len(fetched_nums) >= bot_settings.get("num_req", 1): break
                    n_obj = number_batches[b_id]["numbers"][idx]
                    num_str = n_obj["num"]
                    fetched_nums.append(num_str)
                    n_obj["shares"] += 1
                    n_obj["used_by"].append(chat_id)
                    total_assigned_stats += 1
                    if n_obj["shares"] >= bot_settings.get("num_share", 1):
                        n_obj["to_remove"] = True
                        used_numbers_list.append(num_str)
                for b_id in number_batches:
                    number_batches[b_id]["numbers"] = [n for n in number_batches[b_id]["numbers"] if not n.get("to_remove")]
                save_db()
                
            vtx_ext = "_vtx" if is_voltx_req else ""
            srv_ext = f"_{service_from_cb}" if service_from_cb else ""
            text_numbers, kb = number_card_view(fetched_nums, service_from_cb or None, f"c_n_s_{query}{srv_ext}{vtx_ext}",
                                                f"g_s_{service_from_cb}" if service_from_cb else None, "search_number")
            fx_popup(chat_id, "number", fetched_nums[0] if fetched_nums else "")
            edit_message(chat_id, wait_msg_id, text_numbers, reply_markup={"inline_keyboard": kb})
            otp_window_reset(fetched_nums); user_active_sessions[chat_id] = {"msg_id": wait_msg_id, "nums": fetched_nums}
            return

        # Handle requests from uploaded stock or service selection.
        parts = data.split("_")
        service = parts[2]
        country = parts[3]
        service, src_pid = split_src(service)
        local_only = src_pid == "local"
        if src_pid and not local_only:
            # A button of ONE chosen panel ("Facebook MK"): numbers come only from that panel.
            nums_p = take_source_numbers(src_pid, service, country, chat_id, src_count(src_pid))
            if not nums_p:
                user_cooldowns[chat_id] = 0
                answer_callback(call["id"], f"❌ {src_short(src_pid)}: Number out of stock!", show_alert=True)
                return
            save_db()
            tok_p = f"{service}~{src_pid}"
            text_numbers, kb = number_card_view(nums_p, service, f"c_n_{tok_p}_{country}", f"g_s_{tok_p}", "get_number")
            fx_popup(chat_id, "number", nums_p[0])
            try:
                edit_message(chat_id, msg_id, text_numbers, reply_markup={"inline_keyboard": kb})
                otp_window_reset(nums_p); user_active_sessions[chat_id] = {"msg_id": msg_id, "nums": nums_p}
            except Exception:
                msg_res = send_message(chat_id, text_numbers, reply_markup={"inline_keyboard": kb})
                if msg_res and "result" in msg_res:
                    otp_window_reset(nums_p); user_active_sessions[chat_id] = {"msg_id": msg_res["result"]["message_id"], "nums": nums_p}
            return

        available_indices = []
        # Check Local Stock First
        for b_id, b_data in number_batches.items():
            if b_data["service"] == service and b_data["country"] == country:
                for idx, n_obj in enumerate(b_data["numbers"]):
                    if chat_id not in n_obj.get("used_by", []):
                        available_indices.append((b_id, idx))

        # IF NO LOCAL STOCK, Check StexSMS & Voltx Services
        if not available_indices and local_only:
            answer_callback(call["id"], "❌ Stock is empty!", show_alert=True)
            return
        if not available_indices:
            stex_srv_data = bot_settings.get("stex_services", {}).get(service, {}).get(country)
            voltx_srv_data = bot_settings.get("voltx_services", {}).get(service, {}).get(country)
            
            target_range = None
            is_voltx = False
            
            if stex_srv_data and len(stex_srv_data) > 0:
                target_range = random.choice(stex_srv_data)
            elif voltx_srv_data and len(voltx_srv_data) > 0:
                target_range = random.choice(voltx_srv_data)
                is_voltx = True
            else:
                target_range = api_pick_range(service, country)  # extra API panels

            if target_range:
                user_cooldowns[chat_id] = 0
                vtx_flag = "_vtx" if is_voltx else ""
                handle_callback({"message": call["message"], "data": f"c_n_s_{target_range}_{service}{vtx_flag}", "id": call["id"]})
                return
            else:
                answer_callback(call["id"], "❌ Number out of stock or range missing!", show_alert=True)
                if data.startswith("c_n_"): delete_message(chat_id, msg_id)
                return

        random.shuffle(available_indices)
        
        fetched_nums = []
        for b_id, idx in available_indices:
            if len(fetched_nums) >= bot_settings["num_req"]: break
            n_obj = number_batches[b_id]["numbers"][idx]
            
            fetched_nums.append(n_obj["num"])
            n_obj["shares"] += 1
            n_obj["used_by"].append(chat_id)
            total_assigned_stats += 1
            
            if n_obj["shares"] >= bot_settings.get("num_share", 1):
                n_obj["to_remove"] = True
                used_numbers_list.append(n_obj["num"])

        for b_id in number_batches:
            number_batches[b_id]["numbers"] = [n for n in number_batches[b_id]["numbers"] if not n.get("to_remove")]
        save_db()

        if not fetched_nums:
            answer_callback(call["id"], "❌ You have already taken all numbers or stock is empty!", show_alert=True)
            if data.startswith("c_n_"): delete_message(chat_id, msg_id)
            return

        tok_l = f"{service}~local" if local_only else service
        text_numbers, kb = number_card_view(fetched_nums, service, f"c_n_{tok_l}_{country}", f"g_s_{tok_l}", "get_number")
        fx_popup(chat_id, "number", fetched_nums[0] if fetched_nums else "")
        # Reuse the existing message when changing numbers.
        try:
            edit_message(chat_id, msg_id, text_numbers, reply_markup={"inline_keyboard": kb})
            otp_window_reset(fetched_nums); user_active_sessions[chat_id] = {"msg_id": msg_id, "nums": fetched_nums}
        except:
            # Send a new message if the existing message cannot be edited.
            msg_res = send_message(chat_id, text_numbers, reply_markup={"inline_keyboard": kb})
            if msg_res and "result" in msg_res:
                otp_window_reset(fetched_nums); user_active_sessions[chat_id] = {"msg_id": msg_res["result"]["message_id"], "nums": fetched_nums}

    elif data.startswith("wapp_") or data.startswith("wrej_"):
        # Check admin access using the user ID.
        user_id_clicked = call["from"]["id"]
        if not is_admin(user_id_clicked):
            answer_callback(call["id"], "🚫 Only Bot Admins can process withdrawals!", show_alert=True)
            return
            
        action = "APPROVE" if data.startswith("wapp_") else "REJECT"
        req_id = data.replace("wapp_", "").replace("wrej_", "")
        
        with withdraw_lock:
            req_data = pending_withdrawals.pop(req_id, None)
            if req_data is None and req_id not in withdraw_handled:
                req_data = load_pending_withdrawal(req_id)
            if req_data is not None:
                withdraw_handled.add(req_id)
        if req_data is not None:
            u_id, amt = req_data["user_id"], req_data["amount"]
            num = req_data["number"]
            full_name = html.escape(str(req_data.get("full_name", u_id)))
            
            if action == "APPROVE" and len(num) >= 7:
                masked_num = f"{num[:4]}❖DXA❖{num[-3:]}"
            else:
                masked_num = num
            masked_num = html.escape(masked_num)
            
            status_text = "APPROVED" if action == "APPROVE" else "REJECTED"
            emoji_icon_id = "6217575613251719126" if action == "APPROVE" else "6224185666704511761"
            new_text = f"🎙 <b>WITHDRAWAL {status_text}</b>\n\n👤 <b>USER:</b> <a href='tg://user?id={u_id}'>{full_name}</a>\n💳 <b>WITHDRAWAL:</b> {amt} TK\n🍏 <b>NUMBER:</b> <code>{masked_num}</code>\n🏦 <b>METHOD:</b> {req_data['method']}\n\n🧾 <b>REQ ID:</b> {req_id}\n👨‍⚖️ <b>PROCESSED BY ADMIN</b>"
            
            kb = {"inline_keyboard": [[{"text": status_text, "icon_custom_emoji_id": emoji_icon_id, "callback_data": "ignore", "style": "success" if action == "APPROVE" else "danger"}]]}
            edit_message(chat_id, msg_id, render_body_text(new_text), reply_markup=kb)
            
            if action == "REJECT":
                update_balance(u_id, amt) 
                send_message(u_id, render_body_text(f"❌ Your {amt} TK withdrawal request was rejected. Balance refunded."))
            else:
                send_message(u_id, render_body_text(f"{PEM['ok']} Your {amt} TK withdrawal request has been paid successfully!"))
            
            if db:
                try: db.collection('withdrawals').document(req_id).update({"status": "approved" if action == "APPROVE" else "rejected"})
                except: pass
        else:
            answer_callback(call["id"], "❌ Request already processed!", show_alert=True)

# ==========================================
# Polling Loop
# ==========================================
def poll_otp_with_status(number_id, num_str, owner_id, api_key):
    headers = {"X-API-Key": api_key}
    for _ in range(150): # 150 * 4 seconds = 10 Minutes Polling
        try:
            res = requests.get(f"{STEX_BASE_URL}/api/v1/numbers/{number_id}/sms", headers=headers, timeout=10)
            data = res.json()
            if data.get("success") and data.get("otp"):
                otp = str(data["otp"])
                msg_text = data.get("message", f"Your code is {otp}")
                
                # Extract long or hyphenated OTPs from the full message.
                extracted_otp = extract_otp_code(msg_text)
                if extracted_otp and (len(extracted_otp) > len(otp) or not otp_is_real(otp, msg_text)):
                    otp = extracted_otp

                # "Timeout" / expired placeholder is not the code: keep waiting, do not end the polling.
                if not otp_is_real(otp, msg_text):
                    time.sleep(4)
                    continue

                # Detect the service or app from the full message.
                app_name = data.get("service", "StexSMS Service")
                detected_app = detect_service(msg_text)
                if detected_app:
                    app_name = detected_app
                
                unique_id = f"POLL_{number_id}_{otp}"
                if claim_otp(unique_id, num_str, otp, "poll"):
                    
                    char, iso = get_flag_and_code(num_str)
                    app_full_name, prem_app_html = get_service_info_html(app_name, msg_text)
                    
                    global recent_traffic
                    current_time = time.time()
                    recent_traffic = [t for t in recent_traffic if current_time - t.get("time", 0) <= 3600]
                    recent_traffic.append({"service": app_full_name, "iso": iso, "flag": char, "number": num_str, "time": current_time})
                    save_local_db()
                    
                    display_num = f"+{num_str}" if not str(num_str).startswith("+") else str(num_str)
                    masked = mask_number(display_num)
                    lang = detect_language(msg_text)
                    
                    display_msg = build_otp_message(display_num, otp, msg_text, app_full_name, prem_app_html, masked=True)
                    
                    for fw in bot_settings.get("fw_groups", []):
                        fw_dispatch(fw, display_msg, otp, display_num, app_full_name)
                    
                    deliver_inbox_otp(owner_id, display_num, otp, msg_text, app_full_name, prem_app_html)
                break
        except: pass
        time.sleep(4)

def voltx_console_listener():
    global recent_traffic, bot_settings
    seen_console_hits = set()
    last_auto_update = time.time()
    
    while True:
        try:
            if not bot_settings.get("voltx_on", True):
                time.sleep(5)
                continue
            voltx_keys = bot_settings.get("voltx_keys", [])
            if voltx_keys:
                api_key = voltx_keys[0]
                headers = {"mauthapi": api_key}
                res = requests.get(f"{VOLTX_BASE_URL}/console", headers=headers, timeout=10)
                data = res.json()
                
                if data.get("meta", {}).get("code") == 200 and data.get("data", {}).get("hits"):
                    current_time = time.time()
                    new_hits = False
                    
                    for hit in data["data"]["hits"]:
                        range_str = str(hit.get("range", "")).replace("X", "")
                        if len(range_str) > 9:
                            range_str = range_str[:9] # Limit the range to its first nine digits.
                        sid = str(hit.get("sid", "Unknown"))
                        msg = str(hit.get("message", ""))
                        hit_time = hit.get("time", current_time * 1000) / 1000.0
                        
                        unique_hit = f"{range_str}_{sid}_{hit.get('time', 0)}"
                        if unique_hit not in seen_console_hits and range_str:
                            seen_console_hits.add(unique_hit)
                            if len(seen_console_hits) > 2000: seen_console_hits.clear()
                            
                            char, iso = get_flag_and_code(range_str)
                            app_full_name, _ = get_service_info_html(sid, msg)
                            
                            recent_traffic.append({
                                "service": app_full_name,
                                "iso": iso,
                                "flag": char,
                                "number": f"{range_str}XXX", 
                                "time": hit_time,
                                "real_range": range_str
                            })
                            new_hits = True
                            
                    if new_hits:
                        recent_traffic = [t for t in recent_traffic if current_time - t.get("time", 0) <= 3600]
                        save_local_db()
                        
                    # 🌟 Auto ADD and DELETE logic every 2 minutes (120 seconds)
                    if bot_settings.get("voltx_auto", False) and current_time - last_auto_update > 120:
                        last_auto_update = current_time
                        changed = False
                        
                        if "voltx_services" not in bot_settings: bot_settings["voltx_services"] = {}
                        if "voltx_search_countries" not in bot_settings: bot_settings["voltx_search_countries"] = []
                        
                        # Automatically add active services and ranges.
                        srv_counts = Counter(t["service"].upper() for t in recent_traffic if "real_range" in t)
                        top_srvs = [s for s, c in srv_counts.most_common(6)] # Top 6 Services
                        
                        for srv in top_srvs:
                            if srv not in bot_settings["voltx_services"]:
                                bot_settings["voltx_services"][srv] = {}
                                changed = True
                                
                            iso_counts = Counter(t["iso"] for t in recent_traffic if t.get("service", "").upper() == srv and "real_range" in t)
                            top_isos = [i for i, c in iso_counts.most_common(3)] # Top 3 Countries
                            
                            for iso in top_isos:
                                full_country_name = get_flag_info_html(iso, return_full_name=True).title()
                                if full_country_name not in bot_settings["voltx_services"][srv]:
                                    bot_settings["voltx_services"][srv][full_country_name] = []
                                    changed = True
                                    
                                rng_counts = Counter(t["real_range"] for t in recent_traffic if t.get("service", "").upper() == srv and t.get("iso") == iso and "real_range" in t)
                                top_rngs = [r for r, c in rng_counts.most_common(2)] # Top 2 Ranges
                                
                                for rng in top_rngs:
                                    if rng not in bot_settings["voltx_services"][srv][full_country_name]:
                                        bot_settings["voltx_services"][srv][full_country_name].append(rng)
                                        changed = True
                                        
                                    # Add only the three-digit country code.
                                    country_code = rng[:3]
                                    if country_code not in bot_settings["voltx_search_countries"]:
                                        bot_settings["voltx_search_countries"].append(country_code)
                                        changed = True

                        # Automatically remove entries with no traffic in the last 120 seconds.
                        services_to_remove = []
                        for srv, countries in list(bot_settings["voltx_services"].items()):
                            # Check for service traffic within the last 120 seconds.
                            srv_hit = sum(1 for t in recent_traffic if t.get("service", "").upper() == srv.upper() and "real_range" in t and current_time - t.get("time", 0) <= 120)
                            if srv_hit < 1:
                                services_to_remove.append(srv)
                                continue
                            
                            countries_to_remove = []
                            for country, ranges in list(countries.items()):
                                c_hit = sum(1 for t in recent_traffic if t.get("service", "").upper() == srv.upper() and get_flag_info_html(t.get("iso"), return_full_name=True).title() == country and "real_range" in t and current_time - t.get("time", 0) <= 120)
                                if c_hit < 1:
                                    countries_to_remove.append(country)
                                    continue
                                
                                ranges_to_remove = []
                                for rng in ranges:
                                    r_hit = sum(1 for t in recent_traffic if t.get("service", "").upper() == srv.upper() and t.get("real_range") == rng and current_time - t.get("time", 0) <= 120)
                                    if r_hit < 1: 
                                        ranges_to_remove.append(rng)
                                
                                for r in ranges_to_remove:
                                    ranges.remove(r)
                                    changed = True
                                    
                            for c in countries_to_remove:
                                del bot_settings["voltx_services"][srv][c]
                                changed = True
                                
                        for s in services_to_remove:
                            del bot_settings["voltx_services"][s]
                            changed = True
                            
                        if changed:
                            save_db()
                            
        except Exception as e:
            pass
        time.sleep(10)

def voltx_sms_listener():
    global processed_otps, recent_traffic, voltx_assigned_numbers
    while True:
        try:
            voltx_keys = bot_settings.get("voltx_keys", [])
            for api_key in voltx_keys:
                try:
                    headers = {"mauthapi": api_key}
                    res = requests.get(f"{VOLTX_BASE_URL}/success-otp", headers=headers, timeout=10)
                    resp_data = res.json()
                    
                    if resp_data.get("meta", {}).get("code") == 200 and "data" in resp_data and "otps" in resp_data["data"]:
                        for item in resp_data["data"]["otps"]:
                            num = str(item.get("number", "")).replace("+", "")
                            msg_text = str(item.get("message", ""))
                            otp = extract_otp_code(msg_text) or "CODE"
                            otp_id = str(item.get("otp_id", otp))
                            
                            app_name = "Voltx Service"
                            detected_app = detect_service(msg_text)
                            if detected_app: app_name = detected_app
                                
                            unique_id = f"VOLTX_{num}_{otp_id}"
                            
                            if num and claim_otp(unique_id, num, otp, "voltx"):
                                
                                char, iso = get_flag_and_code(num)
                                app_full_name, prem_app_html = get_service_info_html(app_name, msg_text)
                                current_time = time.time()
                                
                                recent_traffic = [t for t in recent_traffic if current_time - t.get("time", 0) <= 3600]
                                recent_traffic.append({"service": app_full_name, "iso": iso, "flag": char, "number": num, "time": current_time})
                                save_local_db()
                                
                                display_num = f"+{num}" if not str(num).startswith("+") else str(num)
                                masked = mask_number(display_num)
                                lang = detect_language(msg_text)
                                
                                lang_name = LANG_MAP.get(lang, "English") if 'LANG_MAP' in globals() else lang.replace("#", "")
                                display_msg = build_otp_message(display_num, otp, msg_text, app_full_name, prem_app_html, masked=True)
                                
                                for fw in bot_settings.get("fw_groups", []):
                                    fw_dispatch(fw, display_msg, otp, display_num, app_full_name)
                                    
                                owner_id = None
                                clean_api_num = str(num).replace("+", "").replace(" ", "").replace("-", "").strip()
                                
                                for uid, session_data in user_active_sessions.items():
                                    for act_num in session_data.get("nums", []):
                                        act_clean = str(act_num).replace("+", "").replace(" ", "").replace("-", "").strip()
                                        if act_clean == clean_api_num or (len(act_clean) >= 8 and act_clean.endswith(clean_api_num[-8:])) or (len(clean_api_num) >= 8 and clean_api_num.endswith(act_clean[-8:])):
                                            owner_id = uid
                                            break
                                    if owner_id: break
                                    
                                if not owner_id:
                                    for vtx_n, n_owner in voltx_assigned_numbers.items():
                                        clean_vtx = str(vtx_n).replace("+", "").replace(" ", "").replace("-", "").strip()
                                        if clean_vtx == clean_api_num or (len(clean_vtx) >= 8 and clean_vtx.endswith(clean_api_num[-8:])) or (len(clean_api_num) >= 8 and clean_api_num.endswith(clean_vtx[-8:])):
                                            owner_id = n_owner
                                            break
                                        
                                if owner_id:
                                    lang_name = LANG_MAP.get(lang, "English") if 'LANG_MAP' in globals() else lang.replace("#", "")
                                    deliver_inbox_otp(owner_id, display_num, otp, msg_text, app_full_name, prem_app_html)
                except: pass
        except: pass
        time.sleep(5)

def global_sms_listener():
    global processed_otps, recent_traffic, stex_assigned_numbers
    while True:
        try:
            stex_keys = bot_settings.get("stex_keys", [])
            for api_key in stex_keys:
                try:
                    headers = {"mauthapi": api_key}
                    res = requests.get(f"{STEX_BASE_URL}/success-otp", headers=headers, timeout=10)
                    resp_data = res.json()
                    
                    if resp_data.get("meta", {}).get("code") == 200 and "data" in resp_data and "otps" in resp_data["data"]:
                        for item in resp_data["data"]["otps"]:
                            num = str(item.get("number", "")).replace("+", "")
                            msg_text = str(item.get("message", ""))
                            otp = extract_otp_code(msg_text) or "CODE"
                            otp_id = str(item.get("otp_id", otp))
                            
                            app_name = "Stex Service"
                            detected_app = detect_service(msg_text)
                            if detected_app: app_name = detected_app
                                
                            unique_id = f"STEX_{num}_{otp_id}"
                            
                            if num and claim_otp(unique_id, num, otp, "stex"):
                                
                                char, iso = get_flag_and_code(num)
                                app_full_name, prem_app_html = get_service_info_html(app_name, msg_text)
                                current_time = time.time()
                                
                                recent_traffic = [t for t in recent_traffic if current_time - t.get("time", 0) <= 3600]
                                recent_traffic.append({"service": app_full_name, "iso": iso, "flag": char, "number": num, "time": current_time})
                                save_local_db()
                                
                                display_num = f"+{num}" if not str(num).startswith("+") else str(num)
                                masked = mask_number(display_num)
                                lang = detect_language(msg_text)
                                
                                lang_name = LANG_MAP.get(lang, "English") if 'LANG_MAP' in globals() else lang.replace("#", "")
                                display_msg = build_otp_message(display_num, otp, msg_text, app_full_name, prem_app_html, masked=True)
                                
                                for fw in bot_settings.get("fw_groups", []):
                                    fw_dispatch(fw, display_msg, otp, display_num, app_full_name)
                                    
                                owner_id = None
                                clean_api_num = str(num).replace("+", "").replace(" ", "").replace("-", "").strip()
                                
                                for uid, session_data in user_active_sessions.items():
                                    for act_num in session_data.get("nums", []):
                                        act_clean = str(act_num).replace("+", "").replace(" ", "").replace("-", "").strip()
                                        if act_clean == clean_api_num or (len(act_clean) >= 8 and act_clean.endswith(clean_api_num[-8:])) or (len(clean_api_num) >= 8 and clean_api_num.endswith(act_clean[-8:])):
                                            owner_id = uid
                                            break
                                    if owner_id: break
                                    
                                if not owner_id:
                                    for stex_n, n_owner in stex_assigned_numbers.items():
                                        clean_stex = str(stex_n).replace("+", "").replace(" ", "").replace("-", "").strip()
                                        if clean_stex == clean_api_num or (len(clean_stex) >= 8 and clean_stex.endswith(clean_api_num[-8:])) or (len(clean_api_num) >= 8 and clean_api_num.endswith(clean_stex[-8:])):
                                            owner_id = n_owner
                                            break
                                        
                                if owner_id:
                                    lang_name = LANG_MAP.get(lang, "English") if 'LANG_MAP' in globals() else lang.replace("#", "")
                                    deliver_inbox_otp(owner_id, display_num, otp, msg_text, app_full_name, prem_app_html)
                except: pass
        except: pass
        time.sleep(5)

# ==========================================
# Extra API Panels — MiahSMS, MK Network, Zenex, Mino SMS
# Full number + OTP + traffic, in the Stex/Voltx style. Existing Stex/Voltx code is left untouched.
# ==========================================
mk_seen_radar = set()

def prov(pid):
    """Provider settings, filling any missing keys so older saved configs keep working."""
    p = bot_settings.setdefault("api_prov", {}).setdefault(pid, {})
    p.setdefault("on", pid == "shark")      # SHARK SMS is ready to use (key + URL pre-filled)
    
    p.setdefault("auto", pid != "zenex")
    p.setdefault("services", {})
    p.setdefault("search", [])
    p.setdefault("login", {}) if pid == "zenex" else p.setdefault("key", SLV_DEFAULT_KEY if pid == "slv" else SHARK_DEFAULT_KEY if pid == "shark" else "")
    if pid == "slv":
        p.setdefault("tags", {})
    if pid == "tmp":
        p.setdefault("base", TMP_BASE)
    if pid == "tx":
        p.setdefault("base", TX_BASE)
        p.setdefault("nums_path", "")
        p.setdefault("msgs_path", "")
    if pid == "ivas":
        p.setdefault("base", IVAS_BASE)
    if pid == "uni":
        p.setdefault("base", UNI_BASE)
    if pid == "gts":
        p.setdefault("base", GTS_BASE)
        p.setdefault("all", False)
    if pid == "iprn":
        p.setdefault("base", IPRN_BASE)
    if pid == "ye":
        p.setdefault("base", YE_BASE)
        p.setdefault("raw", {})
    if pid == "nex":
        p.setdefault("base", NEX_BASE)
    if pid == "shark":
        p.setdefault("base", SHARK_BASE)
        p.setdefault("raw", {})
    return p

def find_otp_owners(num, assigned_map):
    """Owners of a number: active sessions first, then the provider's assigned map (last-8-digit match)."""
    clean = re.sub(r'\D', '', str(num))
    owners = []
    for uid, sd in list(user_active_sessions.items()):
        for act in sd.get("nums", []):
            ac = re.sub(r'\D', '', str(act))
            if ac == clean or (len(ac) >= 8 and ac.endswith(clean[-8:])) or (len(clean) >= 8 and clean.endswith(ac[-8:])):
                owners.append(uid)
                break
    if not owners and assigned_map:
        for n, owner in list(assigned_map.items()):
            cn = re.sub(r'\D', '', str(n))
            if cn == clean or (len(cn) >= 8 and cn.endswith(clean[-8:])) or (len(clean) >= 8 and clean.endswith(cn[-8:])):
                owners.append(owner)
    return list(set(owners))

def deliver_panel_otp(num, otp, msg_text, app_name, assigned_map):
    """Shared delivery for the extra panels: group card + owner inbox + reward + traffic row."""
    global recent_traffic
    clean = re.sub(r'\D', '', str(num))
    char, iso = get_flag_and_code(clean)
    app_full_name, prem_app_html = get_service_info_html(app_name, msg_text)
    now = time.time()
    recent_traffic = [t for t in recent_traffic if now - t.get("time", 0) <= 3600]
    recent_traffic.append({"service": app_full_name, "iso": iso, "flag": char, "number": clean, "time": now})
    save_local_db()
    display_num = "+" + clean
    display_msg = build_otp_message(display_num, otp, msg_text, app_full_name, prem_app_html, masked=True)
    for fw in bot_settings.get("fw_groups", []):
        fw_dispatch(fw, display_msg, otp, display_num, app_full_name)
    for owner_id in find_otp_owners(clean, assigned_map):
        deliver_inbox_otp(owner_id, display_num, otp, msg_text, app_full_name, prem_app_html)

def auto_learn_service(pid, service, iso, rng):
    """Record a discovered service->country->range for a provider and allow its search prefix (like Voltx auto)."""
    rng = re.sub(r'\D', '', str(rng))
    if not rng:
        return
    p = prov(pid)
    svc = (service or "OTHER").upper()
    country = get_flag_info_html(iso, return_full_name=True).title() if iso else "Unknown"
    p["services"].setdefault(svc, {}).setdefault(country, [])
    if rng not in p["services"][svc][country]:
        p["services"][svc][country].append(rng)
    code = rng[:4]
    if code and code not in p["search"]:
        p["search"].append(code)

# ---- Get-number per provider (sets the owner map so the listener can route the OTP back) ----
def miah_getnum(query, chat_id):
    p = prov("miah")
    if not p["key"]:
        return None
    try:
        d = requests.post(f"{MIAH_BASE}/getnum", json={"range": query}, headers={"X-API-Key": p["key"]}, timeout=12).json()
        if d.get("meta", {}).get("code") == 200 and d.get("data"):
            num = re.sub(r'\D', '', str(d["data"].get("no_plus_number") or d["data"].get("national_number") or ""))
            if num:
                miah_assigned_numbers[num] = chat_id
                return num
    except Exception:
        pass
    return None

def mk_headers(key):
    return {"mknetwork-key": key, "Content-Type": "application/json"}


def mk_getnum(query, chat_id):
    """MK Network API v3: POST /getnum/number {"range": "23276345XXX"} (the X's are optional)."""
    p = prov("mk")
    if not p["key"]:
        return None
    try:
        r = requests.post(f"{MK_BASE}/getnum/number", json={"range": str(query)}, headers=mk_headers(p["key"]), timeout=12)
        if r.status_code in (401, 403, 429, 503):
            logger.error("MK getnum | HTTP %s", r.status_code)
            return None
        d = r.json()
        if (d.get("meta") or {}).get("code") == 200 and d.get("data"):
            data = d["data"]
            num = re.sub(r"\D", "", str(data.get("full_number") or data.get("number") or ""))
            rid = data.get("request_id")
            if num and rid is not None:
                mk_assigned_numbers[num] = chat_id
                mk_pending[rid] = (chat_id, num)
                mk_booked_at[rid] = time.time()
                return num
    except Exception as exc:
        logger.error("MK getnum | %s", exc)
    return None


def zenex_login():
    lg = prov("zenex")["login"]
    if not lg.get("email"):
        return False
    try:
        r = zenex_session.post(f"{ZENEX_BASE}/login", json={"emailOrPhone": lg["email"], "password": lg.get("password", "")}, timeout=12)
        return r.ok and "zenex_token" in zenex_session.cookies.get_dict()
    except Exception:
        return False

def zenex_getnum(query, chat_id):
    if not prov("zenex")["login"].get("email"):
        return None
    for attempt in (1, 2):
        try:
            r = zenex_session.post(f"{ZENEX_BASE}/getnum", json={"range": query, "is_national": False, "remove_plus": True}, timeout=12)
            if r.status_code in (401, 403) or r.headers.get("content-type", "").startswith("text/html"):
                if attempt == 1 and zenex_login():
                    continue
                return None
            d = r.json()
            if d.get("success") and d.get("data"):
                num = re.sub(r'\D', '', str(d["data"].get("full_number") or d["data"].get("number") or d["data"].get("copy") or ""))
                if num:
                    zenex_assigned_numbers[num] = chat_id
                    return num
            return None
        except Exception:
            if attempt == 1 and zenex_login():
                continue
            return None
    return None

# ---- Multi-panel: every ON panel is its own source, shown as "Facebook MK", "Facebook Voltx" ... ----
SRC_DEFAULT_SHORT = {"local": "Stock", "stex": "Stex", "voltx": "Voltx", "miah": "Miah", "mk": "MK", "zenex": "Zenex",
                     "mino": "Mino", "zebra": "Zebra", "slv": "SLV", "np": "NP", "arz": "Arzen", "tmp": "Temp", "tx": "Tx", "ivas": "IVAS", "uni": "Uni", "gts": "GTS", "iprn": "IPRN", "ye": "YE", "nex": "Nexor", "shark": "Shark"}


def src_short(pid):
    """Short panel name shown next to the service (admin can change it in the panel's settings)."""
    return str((bot_settings.get("src_short") or {}).get(pid) or SRC_DEFAULT_SHORT.get(pid, pid)).strip()[:12]


# ---- Numbers at once, per panel: how many numbers (= OTP waits) one user can take from this panel in one go.
# 0 / not set = the global NUM/REQ. The admin sets it in each panel's menu ("Numbers At Once").
SRC_LIMIT_MAX = 50
_src_cnt_lock = threading.Lock()


def src_limit_raw(pid):
    try:
        return max(0, min(int((bot_settings.get("src_limit") or {}).get(pid) or 0), SRC_LIMIT_MAX))
    except (TypeError, ValueError):
        return 0


def src_count(pid):
    """Numbers one user gets from this panel per request."""
    n = src_limit_raw(pid)
    if n <= 0:
        try:
            n = int(bot_settings.get("num_req", 1) or 1)
        except (TypeError, ValueError):
            n = 1
    return max(1, min(n, SRC_LIMIT_MAX))


def src_limit_label(pid):
    n = src_limit_raw(pid)
    return str(n) if n else f"Global ({bot_settings.get('num_req', 1)})"


def src_req_total():
    """Overall number of numbers a mixed request may collect: the global NUM/REQ or the biggest panel limit."""
    try:
        base = int(bot_settings.get("num_req", 1) or 1)
    except (TypeError, ValueError):
        base = 1
    return max([base] + [src_limit_raw(k) for k in list((bot_settings.get("src_limit") or {}).keys())])


def split_src(token):
    """'Facebook~mk' -> ('Facebook', 'mk'); a plain service stays ('Facebook', None)."""
    s, sep, pid = str(token).rpartition("~")
    if sep and s and (pid in API_PROV_LABELS or pid in ("local", "stex", "voltx")):
        return s, pid
    return str(token), None


def source_services(pid):
    """{service: {countries}} that ONE source can hand out right now."""
    if pid == "local":
        out = {}
        for b in number_batches.values():
            if b["numbers"]:
                out.setdefault(b["service"], set()).add(b["country"])
        return out
    if pid in ("stex", "voltx"):
        if not bot_settings.get(f"{pid}_keys"):
            return {}
        data = bot_settings.get(f"{pid}_services", {}) or {}
    elif pid in API_PROV_LABELS and prov(pid)["on"]:
        data = prov(pid)["services"]
    else:
        return {}
    out = {}
    for s, cmap in data.items():
        cs = {c for c, rngs in (cmap or {}).items() if rngs}
        if cs:
            out[s] = cs
    return out


def source_catalog():
    """{pid: {service: {countries}}} for every source that has something to offer."""
    out = {}
    for pid in ("local", "stex", "voltx") + tuple(API_PROV_LABELS):
        s = source_services(pid)
        if s:
            out[pid] = s
    return out


def service_buttons_multi():
    """Service list. One source -> plain buttons. Two or more sources -> one button per panel with its short name."""
    cat = source_catalog()
    if not cat:
        return []
    services = set()
    for s in cat.values():
        services |= set(s)
    if len(cat) == 1:
        return service_buttons(services)
    rows = []
    for srv in sort_services(services):
        for pid in cat:
            if srv in cat[pid]:
                rows.append([{"text": f"{srv} {src_short(pid)}", "icon_custom_emoji_id": svc_icon_id(srv),
                              "callback_data": f"g_s_{srv}~{pid}", "style": "success"}])
    return service_grid(rows) if active_design() == 7 else rows


def source_getnum(pid, rng, chat_id):
    if pid in ("stex", "voltx"):
        return fresh_panel_getnum(pid, rng, chat_id)
    fn = {"miah": miah_getnum, "mk": mk_getnum, "zenex": zenex_getnum, "mino": minosms_getnum, "zebra": zebra_getnum,
          "slv": slv_getnum, "np": np_getnum, "arz": arz_getnum, "tmp": tmp_getnum, "tx": tx_getnum, "ivas": ivas_getnum, "uni": uni_getnum, "gts": gts_getnum, "iprn": iprn_getnum, "ye": ye_getnum, "nex": nex_getnum, "shark": shark_getnum}.get(pid)
    return fn(re.sub(r"\D", "", str(rng)), chat_id) if fn else None


def take_source_numbers(pid, service, country, chat_id, count):
    """Up to `count` numbers from ONE chosen panel (several requests run together)."""
    global total_assigned_stats
    count = max(1, int(count or 1))
    if pid in ("stex", "voltx"):
        ranges = ((bot_settings.get(f"{pid}_services", {}).get(service, {}) or {}).get(country, []) or [])
    elif pid in API_PROV_LABELS and prov(pid)["on"]:
        p = prov(pid)
        ranges = [r for r in (p["services"].get(service, {}).get(country, []) or [])
                  if not p["search"] or any(re.sub(r"\D", "", str(r)).startswith(c) for c in p["search"])]
    else:
        ranges = []
    if not ranges:
        return []
    nums = []
    for _round in range(2):
        need = count - len(nums)
        if need <= 0:
            break
        with ThreadPoolExecutor(max_workers=need) as pool:
            for n in pool.map(lambda _: source_getnum(pid, random.choice(ranges), chat_id), range(need)):
                if n and n not in nums:
                    nums.append(n)
    total_assigned_stats += len(nums)
    return nums


# ---- Dispatch helpers used by Search Number and the GET NUMBER flow ----
def api_take_number(query, chat_id, only=None, counts=None, allowed=None):
    """Try each enabled extra panel's get-number for this prefix. Returns (num, pid) or (None, None)."""
    q = re.sub(r'\D', '', str(query))
    order = [("miah", miah_getnum), ("mk", mk_getnum), ("zenex", zenex_getnum), ("mino", minosms_getnum), ("zebra", zebra_getnum), ("slv", slv_getnum), ("np", np_getnum), ("arz", arz_getnum), ("tmp", tmp_getnum), ("tx", tx_getnum), ("ivas", ivas_getnum), ("uni", uni_getnum), ("gts", gts_getnum), ("iprn", iprn_getnum), ("ye", ye_getnum), ("nex", nex_getnum), ("shark", shark_getnum)]
    random.shuffle(order)    # every ON panel gets its turn (the first panel no longer wins every time)
    for pid, fn in order:
        if only and pid != only:
            continue
        if allowed is not None and pid not in allowed:     # switched OFF for the API
            continue
        p = prov(pid)
        if not p["on"]:
            continue
        if p["search"] and not any(q.startswith(c) for c in p["search"]):
            continue
        if counts is not None:          # this panel already gave its "numbers at once" limit to this request
            with _src_cnt_lock:
                if counts.get(pid, 0) >= src_count(pid):
                    continue
                counts[pid] = counts.get(pid, 0) + 1
        num = fn(q, chat_id)
        if num:
            return num, pid
        if counts is not None:
            with _src_cnt_lock:
                counts[pid] = max(0, counts.get(pid, 1) - 1)
    return None, None

def api_all_services():
    out = set()
    for pid in tuple(API_PROV_LABELS):
        if prov(pid)["on"]:
            out |= set(prov(pid)["services"].keys())
    return out

def api_countries_for_service(service):
    out = set()
    for pid in tuple(API_PROV_LABELS):
        if prov(pid)["on"]:
            out |= set(prov(pid)["services"].get(service, {}).keys())
    return out

def api_pick_range(service, country):
    """A range string for a service+country across enabled panels, or None."""
    for pid in tuple(API_PROV_LABELS):
        p = prov(pid)
        if not p["on"]:
            continue
        ranges = p["services"].get(service, {}).get(country)
        if ranges:
            return random.choice(ranges)
    return None

# ---- Background listeners ----
def miah_listener():
    global recent_traffic
    last_id = 0
    while True:
        try:
            p = prov("miah")
            if p["on"] and p["key"]:
                h = {"X-API-Key": p["key"]}
                d = requests.get(f"{MIAH_BASE}/success-otp-info", headers=h, timeout=12).json()
                for item in (d.get("data", {}) or {}).get("otps", []) or []:
                    num = re.sub(r'\D', '', str(item.get("number", "")))
                    otp = item.get("otp") or extract_otp_code(item.get("sms", "")) or "CODE"
                    oid = str(item.get("otp_id", otp))
                    if num and claim_otp(f"MIAH_{num}_{oid}", num, otp, "miah"):
                        deliver_panel_otp(num, otp, item.get("sms", ""), item.get("platform", "Miah"), miah_assigned_numbers)
                d = requests.get(f"{MIAH_BASE}/live-console?since={last_id}&limit=100", headers=h, timeout=12).json()
                data = d.get("data", {}) or {}
                try:
                    last_id = max(last_id, int(data.get("max_id", last_id) or last_id))
                except Exception:
                    pass
                now = time.time()
                changed = False
                new = False
                for item in data.get("otps", []) or []:
                    if item.get("hidden"):
                        continue
                    rng = re.sub(r'\D', '', str(item.get("range", "")))
                    iso = item.get("iso", "")
                    app_full_name, _ = get_service_info_html(item.get("platform", ""), item.get("message", ""))
                    char, c_iso = get_flag_and_code(rng)
                    recent_traffic.append({"service": app_full_name, "iso": iso or c_iso, "flag": char,
                                           "number": f"{rng}XXX", "time": now, "real_range": rng})
                    new = True
                    if p["auto"] and rng:
                        auto_learn_service("miah", app_full_name, iso or c_iso, rng)
                        changed = True
                if new:
                    recent_traffic = [t for t in recent_traffic if now - t.get("time", 0) <= 3600]
                    save_local_db()
                    if changed:
                        save_db()
        except Exception as exc:
            logger.error("Miah listener | %s", exc)
        time.sleep(6)

def mk_items(d):
    """The list inside a /radar answer."""
    data = d.get("data") if isinstance(d, dict) else d
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in ("items", "feed", "messages", "rows", "results", "list", "data"):
            if isinstance(data.get(k), list):
                return data[k]
    return []


def mk_radar_range(item):
    """Range digits of a radar row (its number is masked: keep the digits before the mask)."""
    if item.get("range"):
        return re.sub(r"\D", "", str(item["range"]))
    raw = re.sub(r"[\s\-()+]", "", str(item.get("number") or item.get("masked_number") or item.get("full_number") or ""))
    m = re.match(r"\d+", raw)
    digits = m.group(0) if m else ""
    if digits and digits == raw and len(digits) > 8:   # not masked: cut the last 3 digits to get the range
        digits = digits[:-3]
    return digits


def mk_handle_result(res):
    """One entry of /check/status: pending | success | multiple | expired | not_found."""
    rid = res.get("request_id")
    st = res.get("status")
    if st in ("success", "multiple"):
        owner = mk_pending.get(rid)
        num = re.sub(r"\D", "", str(res.get("number") or (owner[1] if owner else "") or ""))
        msgs = res.get("messages") or []
        if not msgs and res.get("otp_code"):
            msgs = [{"sms_id": f"{rid}_{res.get('otp_code')}", "otp_code": res.get("otp_code"), "full_sms": res.get("full_sms", "")}]
        for m in msgs:    # oldest first; keep polling until expiry to catch every SMS
            sid = str(m.get("sms_id") or f"{rid}_{m.get('otp_code')}")
            if sid in mk_seen_sms:
                continue
            mk_seen_sms.add(sid)
            text = m.get("full_sms") or ""
            otp = m.get("otp_code") or extract_otp_code(text)
            if num and otp and claim_otp(f"MK_{sid}", num, otp, "mk"):
                deliver_panel_otp(num, otp, text, "MK", mk_assigned_numbers)
        if len(mk_seen_sms) > 5000:
            mk_seen_sms.clear()      # claim_otp keeps its own 24h memory, so nothing is delivered twice
    elif st in ("expired", "not_found"):
        mk_pending.pop(rid, None)
        mk_booked_at.pop(rid, None)


def mk_radar_cycle(p):
    global recent_traffic
    r = requests.get(f"{MK_BASE}/radar?limit=100", headers={"mknetwork-key": p["key"]}, timeout=12)
    if r.status_code != 200:
        return
    now = time.time()
    changed = new = False
    for item in mk_items(r.json()):
        if not isinstance(item, dict):
            continue
        hid = item.get("id") or item.get("sms_id") or hashlib.md5(str(sorted(item.items())).encode("utf-8")).hexdigest()
        if hid in mk_seen_radar:
            continue
        mk_seen_radar.add(hid)
        rng = mk_radar_range(item)
        if not rng:
            continue
        svc = item.get("service") or item.get("app") or item.get("platform") or item.get("sender") or ""
        sms = item.get("sms") or item.get("full_sms") or item.get("message") or item.get("text") or ""
        app_full_name, _ = get_service_info_html(svc, sms)
        char, iso = get_flag_and_code(rng)
        recent_traffic.append({"service": app_full_name, "iso": iso, "flag": char,
                               "number": f"{rng}XXX", "time": now, "real_range": rng})
        new = True
        if p["auto"]:
            auto_learn_service("mk", app_full_name, iso, rng)
            changed = True
    if len(mk_seen_radar) > 4000:
        mk_seen_radar.clear()
    if new:
        recent_traffic = [t for t in recent_traffic if now - t.get("time", 0) <= 3600]
        save_local_db()
        if changed:
            save_db()


def mk_listener():
    last_radar = 0
    while True:
        wait = 4      # the guide: poll /check/status every 3-5 seconds
        try:
            p = prov("mk")
            if p["on"] and p["key"]:
                now = time.time()
                for rid in list(mk_pending):
                    mk_booked_at.setdefault(rid, now)
                for rid in [r for r, t in list(mk_booked_at.items()) if now - t > 16 * 60]:   # 15-minute life is over
                    mk_pending.pop(rid, None)
                    mk_booked_at.pop(rid, None)
                ids = list(mk_pending.keys())
                for i in range(0, len(ids), 100):     # max 100 ids per call
                    r = requests.post(f"{MK_BASE}/check/status", json={"request_ids": ids[i:i + 100]},
                                      headers=mk_headers(p["key"]), timeout=12)
                    if r.status_code == 429:
                        wait = 12     # rate limit: wait and retry
                        break
                    if r.status_code in (401, 403, 503):
                        logger.error("MK listener | HTTP %s (key / API access)", r.status_code)
                        wait = 30
                        break
                    for res in ((r.json().get("data") or {}).get("results") or []):
                        mk_handle_result(res)
                if wait == 4 and now - last_radar >= 10:
                    last_radar = now
                    mk_radar_cycle(p)
        except Exception as exc:
            logger.error("MK listener | %s", exc)
        time.sleep(wait)


def api_test_provider(pid, p=None):
    """Quick read-only credential check for the Extra Panels UI. Returns (ok, info)."""
    p = p if p is not None else prov(pid)
    try:
        if pid == "miah":
            if not p["key"]:
                return False, "No API key set."
            d = requests.get(f"{MIAH_BASE}/liveaccess", headers={"X-API-Key": p["key"]}, timeout=12).json()
            return (d.get("status") == "ok"), f"liveaccess OK — {len(d.get('services', []) or [])} service groups."
        if pid == "mk":
            if not p["key"]:
                return False, "No API key set."
            r = requests.get(f"{MK_BASE}/whoami", headers=mk_headers(p["key"]), timeout=12)
            d = r.json()
            code = (d.get("meta") or {}).get("code", r.status_code)
            data = d.get("data") or {}
            u = data.get("user") or data.get("account") or {}
            if code != 200:
                return False, f"HTTP {code}: {d.get('message', 'failed')}"
            who = u.get("full_name") or u.get("name") or u.get("username") or "?"
            extra = f" | rate limit {data['rate_limit']}" if data.get("rate_limit") else ""
            return True, f"{who} | balance {u.get('balance', '?')}{extra}"
        if pid == "zebra":
            if not p["key"]:
                return False, "No API key set."
            d = requests.get(f"{ZEBRA_BASE}/publicapi/liveaccess", headers={"MAuth": p["key"]}, timeout=12).json()
            meta = d.get("meta") or {}
            if meta.get("code") == 0:
                return True, f"OK | {(d.get('data') or {}).get('count', 0)} live senders"
            return False, f"code {meta.get('code')} | {meta.get('error') or d.get('message') or 'error'}"
        if pid == "slv":
            if not p["key"]:
                return False, "No API key set."
            r = requests.get(f"{SLV_BASE}/balance", headers=slv_headers(p["key"]), timeout=12)
            d = r.json() if r.content else {}
            if d.get("status") == "success":
                u = d.get("data") or {}
                return True, f"{u.get('username', '?')} | balance ${u.get('balanceUsd', '?')}"
            return False, f"HTTP {r.status_code} | {d.get('message') or d.get('error') or 'invalid key'}"
        if pid == "np":
            if not p["key"]:
                return False, "No API key set."
            r = requests.get(NP_BASE, params={"action": "liveaccess"}, headers=np_headers(p["key"]), timeout=12)
            d = r.json() if r.content else {}
            if (d.get("meta") or {}).get("code") == 200:
                return True, f"OK | {len((d.get('data') or {}).get('services') or [])} live services"
            return False, f"HTTP {r.status_code} | {d.get('message') or d.get('error') or 'invalid key'}"
        if pid == "iprn":
            if not p["key"]:
                return False, "No API key set."
            r, d = iprn_request("GET", "/liveaccess", p, timeout=12)
            if iprn_ok(r, d):
                return True, f"OK ({iprn_base(p)}) | {len((d.get('data') or {}).get('services') or [])} live services"
            return False, iprn_err(r, d)
        if pid == "shark":
            if not p["key"]:
                return False, "No API key set."
            r, d = shark_request("/liveaccess", p, timeout=12)
            if shark_ok(r, d):
                return True, f"OK ({shark_base(p)}) | {len(shark_services(d))} live services"
            return False, shark_err(r, d)
        if pid == "ye":
            if not p["key"]:
                return False, "No API key set."
            r, d = ye_request("GET", "/live_access_data", p, timeout=12)
            if r.status_code == 200 and isinstance(d, dict) and ("services" in d or "ranges" in d or d.get("success")):
                return True, f"OK ({ye_base(p)}) | {len(d.get('services') or [])} live services"
            return False, ye_err(r, d)
        if pid == "tmp":
            if not p["key"]:
                return False, "No API token set."
            r, d = tmp_request("/api/v1/messages", p, params={"limit": 1})
            if r.status_code != 200:
                return False, tmp_err(r, d)
            info = f"Token OK ({tmp_base(p)})"
            try:
                r2, d2 = tmp_request("/api/v1/numbers", p, params={"limit": 1})
                if r2.status_code == 200:
                    tmp_refresh_pool(p)
                    info += f" | Extended API ON | numbers in pool: {len(tmp_pool)}"
                elif r2.status_code == 403:
                    info += " | Extended API is OFF -> numbers can only be learned from received SMS (ask your provider/admin to enable Extended API)"
                else:
                    info += " | numbers: " + tmp_err(r2, d2)
            except RuntimeError as exc:
                info += f" | numbers: {exc}"
            return True, info
        if pid == "tx":
            if not p["key"]:
                return False, "No API key set."
            r, d, _docs, _pages = tx_page(tx_msg_path(p), p, 1)
            if not tx_ok(r, d):
                return False, "SMS records: " + tx_err(r, d)
            info = f"Key OK ({tx_base(p)}) | SMS records: {tx_int((d.get('data') or {}).get('docsCount'))}"
            if tx_refresh_pool(p):
                info += f" | numbers in pool: {len(tx_pool)} ({_tx_state['nums_ok']})"
            else:
                info += " | numbers list: " + (_tx_state["pool_err"] or "not reachable") + " -> use Set Numbers URL"
            return True, info
        if pid == "ivas":
            if not p["key"]:
                return False, "No API key set."
            r, d = ivas_request("/numbers", p, params={"per_page": 1}, wait=True)
            if not ivas_ok(r, d):
                return False, ivas_err(r, d)
            total = (d.get("pagination") or {}).get("total", "?")
            info = f"Key OK ({ivas_base(p)}) | numbers on the account: {total}"
            if ivas_refresh_pool(p):
                info += f" | numbers in pool: {len(ivas_pool)}"
            else:
                info += " | numbers list: " + (_ivas_state["pool_err"] or "not reachable")
            return True, info
        if pid == "gts":
            if not p["key"]:
                return False, "No API token set."
            rngs, err = gts_load_ranges(p)
            if rngs is None:
                return False, err
            total = sum(gts_int(x.get("numbers")) for x in rngs)
            free = sum(gts_int(x.get("unassignedNumbers")) for x in rngs)
            _gts_state["force"] = True
            _gts_state["pool_try"] = 0.0
            return True, f"Token OK ({gts_base(p)}) | ranges: {len(rngs)} | numbers: {total} (free: {free}) | in pool now: {len(gts_all_numbers())} (reloading)"
        if pid == "nex":
            if not p["key"]:
                return False, "No API key set."
            rows, err = nex_fetch(p)
            if rows is None:
                return False, err
            _nex_state["force"] = True
            _nex_state["pool_try"] = 0.0
            return True, f"Key OK ({nex_base(p)}) | numbers: {len(rows)} | ranges: {len({str(x.get('range')) for x in rows if isinstance(x, dict)})} (reloading)"
        if pid == "uni":
            if not p["key"]:
                return False, "No API token set."
            r, d = uni_request(p, 1)
            if not uni_ok(r, d):
                return False, uni_err(r, d)
            info = f"Token OK ({uni_base(p)}) | numbers in pool: {len(uni_all_numbers())} (learned from SMS records)"
            return True, info
        if pid == "arz":
            if not p["key"]:
                return False, "No API key set."
            r, d = arz_request("GET", "/me", p["key"], timeout=12)
            if arz_ok(r, d):
                u = d.get("data") or {}
                extra = ""
                try:
                    if float(u.get("balance")) <= 0:
                        extra += " | WARNING: balance is 0, numbers cannot be booked"
                except (TypeError, ValueError):
                    pass
                try:
                    r2, d2 = arz_request("GET", "/ranges", p["key"], params={"per_page": 1, "page": 1}, timeout=12)
                    if arz_ok(r2, d2):
                        dd = d2.get("data") or {}
                        extra += f" | live ranges: {dd.get('total') or dd.get('count') or len(dd.get('items') or [])}"
                    else:
                        extra += " | ranges: " + arz_err(r2, d2)
                except Exception as exc:
                    extra += f" | ranges error: {str(exc)[:60]}"
                if _arz_last["err"] and time.time() - _arz_last["at"] < 3600:
                    extra += f" | last booking error: {_arz_last['err'][:90]}"
                return True, f"{u.get('username', '?')} | balance ${u.get('balance', '?')}{extra}"
            return False, arz_err(r, d)
        if pid == "mino":
            if not p["key"]:
                return False, "No API key set."
            r = requests.get(f"{MINO_BASE}/check.php", params={"api_key": p["key"], "number": "+0000000000"}, timeout=12)
            txt = (r.text or "")[:150].replace(p["key"], "***")
            low = txt.lower()
            bad = r.status_code in (401, 403) or any(w in low for w in ("invalid api", "unauthor", "forbidden", "invalid key"))
            if not bad and "allocation not found" in low:
                return True, "API key accepted. (The test number has no booking, so this reply is normal.)"
            return (not bad), f"HTTP {r.status_code} | {txt}"
        if pid == "zenex":
            if not p["login"].get("email"):
                return False, "No login set."
            ok = zenex_login()
            return ok, "Login OK." if ok else "Login failed (check email / password)."
    except Exception as exc:
        return False, (tx_clean(exc) if pid == "tx" else ivas_clean(exc) if pid == "ivas" else uni_clean(exc) if pid == "uni" else gts_clean(exc) if pid == "gts" else str(exc))[:120]
    return False, "Unknown provider."

QUICK_PIDS = ("miah", "mk", "zebra", "slv", "np", "arz", "mino", "iprn", "ye", "nex", "shark")


def api_quick_detect(key):
    """Which key-based panel accepts this API key? All panels are checked at the same time (the saved settings are not touched)."""
    def probe(pid):
        try:
            p = dict(prov(pid))
            p["key"] = key
            ok, info = api_test_provider(pid, p)
            if pid == "mino":
                ok = ok and str(info).startswith("API key accepted")
            return pid if ok else None
        except Exception:
            return None
    with ThreadPoolExecutor(max_workers=len(QUICK_PIDS)) as ex:
        return [x for x in ex.map(probe, QUICK_PIDS) if x]


def api_quick_apply(pid, key):
    """Save the key for a panel and turn the panel ON."""
    key = key.strip()
    if key.lower().startswith("bearer "):
        key = key[7:].strip()
    if pid in ("uni", "gts"):
        km = re.search(r'token=([^&\s]+)', key, re.I)
        if km:
            key = _tx_unquote(km.group(1)).strip()
    if pid == "nex":
        km = re.search(r'client_key=([^&\s]+)', key, re.I)
        if km:
            key = _tx_unquote(km.group(1)).strip()
    if pid == "tx":
        km = re.search(r'apiKey=([^&\s]+)', key, re.I)
        if km:
            key = _tx_unquote(km.group(1)).strip()
    for st in {"gts": (_gts_state,), "nex": (_nex_state,), "uni": (_uni_state,), "ivas": (_ivas_state,), "tx": (_tx_state,)}.get(pid, ()):
        st["sig"] = None
        if pid in ("gts", "nex"):
            st["force"] = True
    p = prov(pid)
    p["key"] = key
    p["on"] = True
    save_db()


def zenex_listener():
    primed = False  # skip the order history present on the first fetch so a restart can't replay old OTPs
    while True:
        try:
            p = prov("zenex")
            if p["on"] and p["login"].get("email"):
                r = zenex_session.post(f"{ZENEX_BASE}/sync-orders", json={"action": "FETCH", "email": p["login"]["email"]}, timeout=12)
                if r.status_code in (401, 403) or r.headers.get("content-type", "").startswith("text/html"):
                    zenex_login()
                else:
                    for o in (r.json().get("orders") or []):
                        text = o.get("fullMessage") or ""
                        if not text:  # FAIL/pending orders carry an empty message
                            continue
                        num = re.sub(r'\D', '', str(o.get("searchNumber") or o.get("displayNumber") or ""))
                        otp = extract_otp_code(text) or str(o.get("otp") or "").strip() or "CODE"
                        event = f"ZNX_{o.get('id') or num}_{otp}"
                        if not num:
                            continue
                        if not primed:
                            claim_otp(event, num, otp, "zenex", window=False)  # record without delivering
                            continue
                        if claim_otp(event, num, otp, "zenex"):
                            deliver_panel_otp(num, otp, text, o.get("service", ""), zenex_assigned_numbers)
                    primed = True
        except Exception as exc:
            logger.error("Zenex listener | %s", exc)
        time.sleep(6)


# ---- Mino SMS (minosms.com): getnumber.php + check.php polling ----
mino_debug_left = 6    # first few raw responses are logged so the real format is visible
mino_pool = ThreadPoolExecutor(max_workers=6)   # checks run in parallel so OTPs are not queued behind each other
mino_pause_until = 0.0                          # set when the panel answers HTTP 429 (rate limit)

MINO_NUM_KEYS = {"number", "phone", "msisdn", "mobile", "full_number", "no_plus_number", "national_number", "num"}
MINO_OTP_KEYS = {"otp", "otp_code", "code"}
MINO_SMS_KEYS = {"sms", "text", "full_sms", "fullmessage", "body", "content"}
MINO_OK = {"success", "ok", "received", "completed", "done", "delivered"}
MINO_SERVICE_KEYS = {"service", "platform", "app", "sender"}
MINO_STATUS_KEYS = {"status", "state"}
MINO_DEAD = {"expired", "cancelled", "canceled", "failed", "timeout", "timed_out", "released", "not_found"}


def _mino_json(resp):
    try:
        return resp.json()
    except Exception:
        return None


def _mino_find(obj, keys):
    """Nested dict/list-er bhitore keys-er je kono ekta-r prothom non-empty (scalar) value khuje."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in keys and v not in (None, "", [], {}) and not isinstance(v, (dict, list)):
                return v
        for v in obj.values():
            found = _mino_find(v, keys)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _mino_find(v, keys)
            if found is not None:
                return found
    return None


def minosms_getnum(query, chat_id):
    global mino_debug_left
    p = prov("mino")
    if not p["key"]:
        return None
    rid = re.sub(r'[^0-9Xx]', '', str(query)).upper()
    if not rid:
        return None
    if not rid.endswith("X"):
        rid += "XXX"   # docs-er example: 88017XXX
    try:
        r = requests.post(f"{MINO_BASE}/getnumber.php", json={"rid": rid},
                          headers={"mauthapi": p["key"]}, timeout=12)
        d = _mino_json(r)
        raw = (r.text or "")[:300].replace(p["key"], "***")
        if mino_debug_left > 0:
            mino_debug_left -= 1
            logger.info("Mino getnumber | rid=%s | HTTP %s | %s", rid, r.status_code, raw)
        val = _mino_find(d, MINO_NUM_KEYS) if d is not None else None
        num = re.sub(r'\D', '', str(val or ""))
        if len(num) >= 8:
            mino_assigned_numbers[num] = chat_id
            mino_pending[num] = (chat_id, re.sub(r'\D', '', rid), time.time())
            return num
        logger.error("Mino getnumber | no number found | HTTP %s | %s", r.status_code, raw)
    except Exception as exc:
        logger.error("Mino getnumber | %s", exc)
    return None


def mino_check_number(num):
    """check.php ekbar call kore. Return: (otp, sms_text, service, status)."""
    global mino_debug_left, mino_pause_until
    p = prov("mino")
    r = requests.get(f"{MINO_BASE}/check.php", params={"api_key": p["key"], "number": "+" + num}, timeout=12)
    if r.status_code == 429:
        mino_pause_until = time.time() + 8
    d = _mino_json(r)
    raw = (r.text or "")[:300].replace(p["key"], "***")
    if mino_debug_left > 0:
        mino_debug_left -= 1
        logger.info("Mino check | %s | HTTP %s | %s", num, r.status_code, raw)
    if d is None:
        return None, "", "", ""
    status = str(_mino_find(d, MINO_STATUS_KEYS) or "").lower()
    if r.status_code >= 400 or status == "error":
        # e.g. {"status":"error","message":"Number allocation not found for this user."}
        msg = str(_mino_find(d, {"message", "error"}) or "").lower()
        return None, "", "", ("expired" if "not found" in msg else "error")
    sms = _mino_find(d, MINO_SMS_KEYS)
    if not sms and status in MINO_OK:
        sms = _mino_find(d, {"message"})
    otp = _mino_find(d, MINO_OTP_KEYS)
    if otp is not None and not re.search(r'\d{3,}', str(otp)):
        otp = None    # "waiting" / "pending" jatiyo lekha OTP na
    if sms and not otp:
        otp = extract_otp_code(str(sms))
    service = _mino_find(d, MINO_SERVICE_KEYS)
    return (str(otp).strip() if otp else None), (str(sms) if sms else ""), (str(service) if service else ""), status


def mino_learn(service, iso, rng):
    """OTP ashar por service -> country -> range shikhe rakhe (search prefix bondho kore na)."""
    rng = re.sub(r'\D', '', str(rng))
    if not rng:
        return
    p = prov("mino")
    svc = (service or "OTHER").upper()
    country = get_flag_info_html(iso, return_full_name=True).title() if iso else "Unknown"
    lst = p["services"].setdefault(svc, {}).setdefault(country, [])
    if rng not in lst:
        lst.append(rng)
        save_db()


def _mino_poll_one(num, meta, p):
    chat_id, rng, booked = meta
    try:
        otp, sms, service, status = mino_check_number(num)
        if otp and claim_otp(f"MINO_{num}_{otp}", num, otp, "mino"):
            deliver_panel_otp(num, otp, sms, service, mino_assigned_numbers)
            mino_pending.pop(num, None)
            if p["auto"] and rng:
                app_full_name, _ = get_service_info_html(service, sms)
                _c, iso = get_flag_and_code(num)
                mino_learn(app_full_name, iso, rng)
        elif status in MINO_DEAD:
            mino_misses[num] = mino_misses.get(num, 0) + 1
            if mino_misses[num] >= 5 or status not in ("expired", "timeout", "timed_out"):
                mino_pending.pop(num, None)
                mino_misses.pop(num, None)
    except Exception as exc:
        logger.error("Mino poll | %s | %s", num, exc)


def mino_poll_cycle():
    """Ekbar shob pending number check kore (parallel, newest first). Panel 429 dile kichukkhon thame."""
    p = prov("mino")
    if not (p["on"] and p["key"] and mino_pending) or time.time() < mino_pause_until:
        return
    now = time.time()
    for num, meta in list(mino_pending.items()):
        if now - meta[2] > 1200:    # 20 minute por bad
            mino_pending.pop(num, None)
    newest = sorted(mino_pending.items(), key=lambda kv: kv[1][2], reverse=True)[:60]
    futures = [mino_pool.submit(_mino_poll_one, num, meta, p) for num, meta in newest]
    from concurrent.futures import wait as _mino_wait
    _mino_wait(futures, timeout=40)


def mino_listener():
    while True:
        try:
            mino_poll_cycle()
        except Exception as exc:
            logger.error("Mino listener | %s", exc)
        time.sleep(2)


# ---- Zebra SMS (api.zebrasms.com): getnum + getupdate (all my codes in one call) + liveaccess ----
def zebra_getnum(query, chat_id):
    p = prov("zebra")
    if not p["key"]:
        return None
    rng = re.sub(r'[^0-9Xx]', '', str(query)).upper()
    if not rng:
        return None
    if not rng.endswith("X"):
        rng += "XXX"
    try:
        r = requests.post(f"{ZEBRA_BASE}/publicapi/getnum", json={"range": rng}, headers={"MAuth": p["key"]}, timeout=12)
        d = r.json()
        meta = d.get("meta") or {}
        if meta.get("code") == 0:
            rows = (d.get("data") or {}).get("rows") or []
            if rows:
                row = rows[0]
                num = re.sub(r'\D', '', str(row.get("number", "")))
                if num:
                    now_ms = int(time.time() * 1000)
                    zebra_assigned_numbers[num] = chat_id
                    zebra_numbers[num] = (chat_id, re.sub(r'\D', '', str(row.get("range") or rng)),
                                          int(row.get("at_ms") or now_ms), int(row.get("expires_ms") or now_ms + 21600000))
                    return num
        logger.error("Zebra getnum | code=%s | %s | HTTP %s", meta.get("code"), meta.get("error") or d.get("message"), r.status_code)
    except Exception as exc:
        logger.error("Zebra getnum | %s", exc)
    return None


_zebra_err_at = {}


def zebra_log_error(tag, d):
    """Ekoi error console bhore na dey: protyek tag-er jonno 60 second-e ekbar log."""
    if time.time() - _zebra_err_at.get(tag, 0) < 60:
        return
    _zebra_err_at[tag] = time.time()
    meta = d.get("meta") or {}
    logger.error("Zebra %s | code=%s | %s", tag, meta.get("code"), meta.get("error") or d.get("message"))


def zebra_known_service(sender):
    """liveaccess-e onek sender ashe; shudhu cena service (Facebook, WhatsApp...) menu-te rakhi."""
    s = str(sender or "").upper().strip()
    if not s:
        return None
    for app_name, data in bot_settings.get("premium_apps", {}).items():
        if app_name == s or re.search(rf'\b{re.escape(app_name)}\b', s):
            return data.get("name", app_name.title())
    low = s.lower()
    for key, kws in SERVICE_SMS_KEYWORDS.items():
        if any(kw in low for kw in kws):
            return get_service_info_html(key, "")[0]
    return None


def zebra_poll_updates(p):
    """getupdate (2s cache): shob number-er last 50 code ekbar-e. Amader number-er notun code-gulo deliver kore."""
    r = requests.get(f"{ZEBRA_BASE}/publicapi/getupdate", headers={"MAuth": p["key"]}, timeout=12)
    d = r.json()
    meta = d.get("meta") or {}
    if meta.get("code") != 0:
        zebra_log_error("getupdate", d)
        return
    now_ms = int(time.time() * 1000)
    for num in [n for n, v in zebra_numbers.items() if v[3] < now_ms]:
        zebra_numbers.pop(num, None)
    for row in reversed((d.get("data") or {}).get("rows") or []):    # purono theke notun
        num = re.sub(r'\D', '', str(row.get("number", "")))
        info = zebra_numbers.get(num)
        if not info:
            continue
        chat_id, rng, booked_ms, _exp = info
        at_ms = int(row.get("at_ms") or 0)
        if at_ms and at_ms < booked_ms:
            continue    # number nenoar age-r code
        msg = str(row.get("message") or "")
        sender = str(row.get("sender") or "Zebra")
        otp = extract_otp_code(msg) or "CODE"
        if claim_otp(f"ZEBRA_{num}_{at_ms}_{otp}", num, otp, "zebra"):
            deliver_panel_otp(num, otp, msg, sender, zebra_assigned_numbers)
            if p["auto"] and rng:
                app_full_name, _ = get_service_info_html(sender, msg)
                _c, iso = get_flag_and_code(num)
                auto_learn_service("zebra", app_full_name, iso, rng)
                save_db()


def zebra_refresh_ranges(p):
    """liveaccess (60s cache): kon sender-er kon range-e ekhon OTP ashche, shey shikhe menu-te rakhe."""
    r = requests.get(f"{ZEBRA_BASE}/publicapi/liveaccess", headers={"MAuth": p["key"]}, timeout=15)
    d = r.json()
    meta = d.get("meta") or {}
    if meta.get("code") != 0:
        zebra_log_error("liveaccess", d)
        return
    def total():
        return sum(len(v) for svc in p["services"].values() for v in svc.values())
    before = total()
    for row in (d.get("data") or {}).get("rows") or []:
        name = zebra_known_service(row.get("sender"))
        if not name:
            continue
        for rng in row.get("ranges") or []:
            digits = re.sub(r'\D', '', str(rng))
            if len(digits) >= 3:
                _c, iso = get_flag_and_code(digits)
                auto_learn_service("zebra", name, iso, digits)
    if total() != before:
        save_db()


def zebra_listener():
    next_ranges = 0.0
    while True:
        try:
            p = prov("zebra")
            if p["on"] and p["key"]:
                if zebra_numbers:
                    zebra_poll_updates(p)
                if p["auto"] and time.time() >= next_ranges:
                    next_ranges = time.time() + 60
                    zebra_refresh_ranges(p)
        except Exception as exc:
            logger.error("Zebra listener | %s", exc)
        time.sleep(2.5)

# ==========================================
# SL Virtual Number panel (slvirtualnumber.com developer API, header x-api-key)
# rent -> number for a range prefix | otp-monitor -> all our received OTPs | available-services -> ranges
# ==========================================
slv_assigned_numbers = {}   # number -> owner chat_id
slv_rentals = {}            # number -> {"rid", "chat_id", "booked", "expires", "got"}
_slv_err_at = {}


def slv_headers(key):
    return {"x-api-key": key, "Content-Type": "application/json", "Accept": "application/json"}


def slv_log_error(tag, info):
    """One log line per tag per minute, so a dead key does not flood the console."""
    if time.time() - _slv_err_at.get(tag, 0) < 60:
        return
    _slv_err_at[tag] = time.time()
    logger.error("SL Virtual %s | %s", tag, str(info)[:200])


def slv_iso_ts(text):
    """'2026-10-27T18:15:30.000Z' -> unix seconds (0 when missing/bad)."""
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def slv_getnum(query, chat_id):
    p = prov("slv")
    if not p["key"]:
        return None
    rng = re.sub(r'\D', '', str(query))
    if not rng:
        return None
    body = {"rangePrefix": rng}
    try:
        r = requests.post(f"{SLV_BASE}/rent", json=body, headers=slv_headers(p["key"]), timeout=15)
        if r.status_code == 429:
            slv_log_error("rent", "rate limit (HTTP 429)")
            return None
        d = r.json()
        data = d.get("data") or {}
        num = re.sub(r'\D', '', str(data.get("phoneNumber", "")))
        if d.get("status") == "success" and num:
            exp = slv_iso_ts(data.get("expiresAt")) or time.time() + 1800
            slv_assigned_numbers[num] = chat_id
            slv_rentals[num] = {"rid": str(data.get("rentalId", "")), "chat_id": chat_id, "booked": time.time(), "expires": exp, "got": False}
            return num
        slv_log_error("rent", f"HTTP {r.status_code} | {d.get('message') or d.get('error') or d}")
    except Exception as exc:
        slv_log_error("rent", exc)
    return None


def slv_cancel(num):
    """Release a number the user left without an OTP (keeps the panel pool clean)."""
    info = slv_rentals.pop(re.sub(r'\D', '', str(num)), None)
    p = prov("slv")
    if not info or info.get("got") or not info.get("rid") or not p["key"]:
        return
    try:
        requests.post(f"{SLV_BASE}/cancel/{info['rid']}", headers=slv_headers(p["key"]), timeout=12)
    except Exception as exc:
        slv_log_error("cancel", exc)


def slv_poll_otps(p, since_iso):
    """otp-monitor: last 100 received OTPs of our account; new ones go to the group + the number owner."""
    r = requests.get(f"{SLV_BASE}/otp-monitor", params={"limit": 100, "since": since_iso},
                     headers=slv_headers(p["key"]), timeout=15)
    if r.status_code == 429:
        slv_log_error("otp-monitor", "rate limit (HTTP 429)")
        time.sleep(10)
        return
    d = r.json()
    if d.get("status") != "success":
        slv_log_error("otp-monitor", d.get("message") or d.get("error") or d)
        return
    learned = False
    for row in sorted(d.get("data") or [], key=lambda x: str(x.get("receivedAt", ""))):
        num = re.sub(r'\D', '', str(row.get("phoneNumber", "")))
        if not num:
            continue
        msg = str(row.get("fullSms") or "")
        otp = str(row.get("otpCode") or "").strip() or extract_otp_code(msg) or "CODE"
        sender = str(row.get("service") or row.get("senderCli") or "SL Virtual")
        if sender.upper().startswith("ANY"):
            sender = str(row.get("senderCli") or "SL Virtual")
        event = f"SLV_{row.get('rentalId', num)}_{row.get('receivedAt', '')}_{otp}"
        if claim_otp(event, num, otp, "slv"):
            if num in slv_rentals:
                slv_rentals[num]["got"] = True
            deliver_panel_otp(num, otp, msg, sender, slv_assigned_numbers)
            if p["auto"] and len(num) > 7:
                app_full_name, _ = get_service_info_html(sender, msg)
                _c, iso = get_flag_and_code(num)
                auto_learn_service("slv", app_full_name, iso, num[:6])
                learned = True
    if learned:
        save_db()


def slv_refresh_ranges(p):
    """available-services: which service has numbers in which country/prefix (+ batch tag) right now."""
    r = requests.get(f"{SLV_BASE}/available-services", params={"service": "any"}, headers=slv_headers(p["key"]), timeout=20)
    if r.status_code == 429:
        slv_log_error("catalog", "rate limit (HTTP 429)")
        return
    d = r.json()
    if d.get("status") != "success":
        slv_log_error("catalog", d.get("message") or d.get("error") or d)
        return
    before = json.dumps(p["services"], sort_keys=True)
    tags = p.setdefault("tags", {})
    for svc in d.get("data") or []:
        name = str(svc.get("service") or svc.get("code") or "").strip()
        if not name:
            continue
        name = "ANY SERVICE" if name.upper().startswith("ANY") else get_service_info_html(name, "")[0]
        for c in svc.get("countries") or []:
            prefix = re.sub(r'\D', '', str(c.get("prefix", "")))
            if not prefix:
                continue
            iso = str(c.get("countryCode") or "").upper() or get_flag_and_code(prefix)[1]
            auto_learn_service("slv", name, iso, prefix)
            tag = c.get("tag") or (c.get("tags") or [None])[0]
            if tag:
                tags[prefix] = str(tag)
    if json.dumps(p["services"], sort_keys=True) != before:
        save_db()


def slv_listener():
    started = datetime.now(timezone.utc) - timedelta(minutes=2)
    next_ranges = 0.0
    next_poll = 0.0
    while True:
        try:
            p = prov("slv")
            if p["on"] and p["key"]:
                now = time.time()
                for num in [n for n, v in slv_rentals.items() if v["expires"] + 300 < now]:
                    slv_rentals.pop(num, None)
                if now >= next_poll:
                    # waiting numbers: every 3 s (20 req/min of the 160 allowed); otherwise every 15 s
                    next_poll = now + (3 if any(not v["got"] for v in slv_rentals.values()) else 15)
                    since = max(started, datetime.now(timezone.utc) - timedelta(minutes=40))
                    slv_poll_otps(p, since.strftime("%Y-%m-%dT%H:%M:%SZ"))
                if p["auto"] and now >= next_ranges:
                    next_ranges = now + 300
                    slv_refresh_ranges(p)
        except Exception as exc:
            slv_log_error("listener", exc)
        time.sleep(1.5)

# ==========================================
# NP Network panel (npnetworkbd.cam developer API, header mauthapi)
# getnum -> number for a range | otp -> received SMS of our numbers | liveaccess -> live ranges
# ==========================================
np_assigned_numbers = {}   # number -> owner chat_id
np_numbers = {}            # number -> (chat_id, range_digits, booked_ms, expires_ms)
_np_err_at = {}


def np_headers(key):
    return {"mauthapi": key, "Content-Type": "application/json", "Accept": "application/json"}


def np_log_error(tag, info):
    """One log line per tag per minute, so a dead key does not flood the console."""
    if time.time() - _np_err_at.get(tag, 0) < 60:
        return
    _np_err_at[tag] = time.time()
    logger.error("NP Network %s | %s", tag, str(info)[:200])


def np_getnum(query, chat_id):
    p = prov("np")
    if not p["key"]:
        return None
    rng = re.sub(r'[^0-9Xx]', '', str(query)).upper()
    if not rng:
        return None
    try:
        r = requests.post(NP_BASE, json={"action": "getnum", "range": rng, "requestId": uuid.uuid4().hex},
                          headers=np_headers(p["key"]), timeout=15)
        if r.status_code == 429:
            np_log_error("getnum", "rate limit (HTTP 429)")
            return None
        d = r.json()
        if (d.get("meta") or {}).get("code") == 200:
            data = d.get("data") or {}
            num = re.sub(r'\D', '', str(data.get("no_plus_number") or data.get("full_number") or ""))
            if num:
                now_ms = int(time.time() * 1000)
                np_assigned_numbers[num] = chat_id
                np_numbers[num] = (chat_id, re.sub(r'\D', '', rng), now_ms, now_ms + 7200000)
                return num
        np_log_error("getnum", f"HTTP {r.status_code} | code={(d.get('meta') or {}).get('code')} | {d.get('message') or d.get('error') or d}")
    except Exception as exc:
        np_log_error("getnum", exc)
    return None


def np_poll_otps(p):
    """action=otp: all SMS received on our numbers. Delivers the new ones for numbers this bot booked."""
    r = requests.get(NP_BASE, params={"action": "otp"}, headers=np_headers(p["key"]), timeout=15)
    if r.status_code == 429:
        np_log_error("otp", "rate limit (HTTP 429)")
        return
    d = r.json()
    if (d.get("meta") or {}).get("code") != 200:
        np_log_error("otp", d.get("message") or d.get("error") or d)
        return
    now_ms = int(time.time() * 1000)
    for num in [n for n, v in np_numbers.items() if v[3] < now_ms]:
        np_numbers.pop(num, None)
    for row in reversed((d.get("data") or {}).get("otps") or []):
        num = re.sub(r'\D', '', str(row.get("number", "")))
        info = np_numbers.get(num)
        if not info:
            continue
        chat_id, rng, booked_ms, _exp = info
        at_ms = int(row.get("time") or 0)
        if at_ms and at_ms < booked_ms - 5000:
            continue    # code that came before we took this number
        msg = str(row.get("message") or "")
        sender = str(row.get("sid") or "NP Network")
        otp = str(row.get("otp") or "") or extract_otp_code(msg) or "CODE"
        if claim_otp(f"NP_{num}_{at_ms}_{otp}", num, otp, "np"):
            deliver_panel_otp(num, otp, msg, sender, np_assigned_numbers)
            if p["auto"] and rng:
                app_full_name, _ = get_service_info_html(sender, msg)
                _c, iso = get_flag_and_code(num)
                auto_learn_service("np", app_full_name, iso, rng)
                save_db()


def np_refresh_ranges(p):
    """liveaccess: which service has live OTPs on which range right now; learned into the menu."""
    r = requests.get(NP_BASE, params={"action": "liveaccess"}, headers=np_headers(p["key"]), timeout=15)
    if r.status_code == 429:
        np_log_error("liveaccess", "rate limit (HTTP 429)")
        return
    d = r.json()
    if (d.get("meta") or {}).get("code") != 200:
        np_log_error("liveaccess", d.get("message") or d.get("error") or d)
        return
    def total():
        return sum(len(v) for svc in p["services"].values() for v in svc.values())
    before = total()
    for row in (d.get("data") or {}).get("services") or []:
        name = zebra_known_service(row.get("sid"))
        if not name:
            continue
        for rng in row.get("ranges") or []:
            digits = re.sub(r'\D', '', str(rng))
            if len(digits) >= 3:
                _c, iso = get_flag_and_code(digits)
                auto_learn_service("np", name, iso, digits)
    if total() != before:
        save_db()


def np_listener():
    next_ranges = 0.0
    while True:
        try:
            p = prov("np")
            if p["on"] and p["key"]:
                if np_numbers:
                    np_poll_otps(p)
                if p["auto"] and time.time() >= next_ranges:
                    next_ranges = time.time() + 60
                    np_refresh_ranges(p)
        except Exception as exc:
            np_log_error("listener", exc)
        time.sleep(3)



# ==========================================
# IPRN Route panel (API header mauthapi, base https://iprnroute.169.58.1.41.nip.io/api)
# POST /getnum {"rid": "26134"} -> number | GET /success-otp -> our last 50 OTPs | GET /liveaccess -> live ranges
# Limit: 30 calls / minute / endpoint (HTTP 429 + Retry-After is respected). Min balance 0.01.
# ==========================================
IPRN_HOLD_MS = 2 * 3600 * 1000      # a number given to a user stays reserved this long (when the panel sends no expiry)
IPRN_GRACE_MS = 5 * 60 * 1000       # OTP is still accepted this long after the panel's own expiry
iprn_assigned_numbers = {}   # number -> owner chat_id
iprn_numbers = {}            # number -> (chat_id, range_digits, booked_ms, expires_ms)
_iprn_err_at = {}
_iprn_state = {"block": {}, "last_err": "", "sig": None}
_iprn_recent = []            # last handled OTPs for the admin "Last Messages" view


def iprn_base(p):
    b = str(p.get("base") or IPRN_BASE).strip().rstrip("/")
    if not b.lower().startswith("http"):
        b = "https://" + b
    return b


def iprn_headers(key):
    return {"mauthapi": key, "Content-Type": "application/json", "Accept": "application/json"}


def iprn_clean(text, p=None):
    out = str(text)
    key = str((p or prov("iprn")).get("key") or "")
    if key:
        out = out.replace(key, "***")
    return out


def iprn_log_error(tag, info):
    """One log line per tag per minute, so a dead key does not flood the console."""
    _iprn_state["last_err"] = iprn_clean(info)[:200]
    if time.time() - _iprn_err_at.get(tag, 0) < 60:
        return
    _iprn_err_at[tag] = time.time()
    logger.error("IPRN Route %s | %s", tag, iprn_clean(info)[:200])


def iprn_int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def iprn_request(method, path, p, timeout=15, **kw):
    """One IPRN call. Returns (response, json_dict). A 429 (meta.code 2960) blocks this endpoint for Retry-After seconds."""
    wait = _iprn_state["block"].get(path, 0) - time.time()
    if wait > 0:
        raise RuntimeError(f"rate limit, retry in {int(wait) + 1}s")
    try:
        r = requests.request(method, iprn_base(p) + path, headers=iprn_headers(p["key"]), timeout=timeout, **kw)
    except requests.RequestException as exc:
        raise RuntimeError(iprn_clean(f"network: {type(exc).__name__}", p)) from None
    try:
        d = r.json()
        if not isinstance(d, dict):
            d = {}
    except ValueError:
        d = {}
    if r.status_code == 429 or (d.get("meta") or {}).get("code") == 2960:
        _iprn_state["block"][path] = time.time() + max(1, min(iprn_int(r.headers.get("Retry-After") or 5), 120))
    return r, d


def iprn_ok(r, d):
    return r.status_code == 200 and (d.get("meta") or {}).get("code") == 200


def iprn_err(r, d):
    meta = d.get("meta") or {}
    code = meta.get("code")
    hint = {2944: "inactive user", 2945: "invalid app", 2946: "out of stock", 2947: "invalid number", 2948: "app not found",
            2950: "server error", 2951: "invalid request", 2960: "rate limit"}.get(code, "")
    if r.status_code == 401:
        hint = "invalid API key"
    elif r.status_code == 403:
        hint = "account suspended"
    return iprn_clean(f"HTTP {r.status_code} | code={code} | {meta.get('status') or ''} | {d.get('message') or hint or 'error'}")


def iprn_note(num, sender, result):
    _iprn_recent.append((time.time(), num, sender, result))
    del _iprn_recent[:-20]


def iprn_getnum(query, chat_id):
    """POST /getnum {"rid": range digits without the trailing XXX}."""
    p = prov("iprn")
    if not p["key"]:
        return None
    rid = re.sub(r'\D', '', str(query))
    if not rid:
        return None
    try:
        r, d = iprn_request("POST", "/getnum", p, json={"rid": rid})
        if iprn_ok(r, d):
            data = d.get("data") or {}
            num = re.sub(r'\D', '', str(data.get("full_number") or data.get("number") or ""))
            if num:
                now_ms = int(time.time() * 1000)
                exp = iprn_int(data.get("expires_at"))
                hold_until = exp + IPRN_GRACE_MS if exp > now_ms else now_ms + IPRN_HOLD_MS
                iprn_assigned_numbers[num] = chat_id
                iprn_numbers[num] = (chat_id, rid, now_ms, hold_until)
                return num
        iprn_log_error("getnum", f"rid={rid} | " + iprn_err(r, d))
    except Exception as exc:
        iprn_log_error("getnum", exc)
    return None


def iprn_poll_otps(p):
    """GET /success-otp: our own last 50 OTPs. Delivers the new ones for numbers this bot booked."""
    r, d = iprn_request("GET", "/success-otp", p)
    if not iprn_ok(r, d):
        iprn_log_error("success-otp", iprn_err(r, d))
        return
    now_ms = int(time.time() * 1000)
    for num in [n for n, v in iprn_numbers.items() if v[3] < now_ms]:
        iprn_numbers.pop(num, None)
    for row in reversed((d.get("data") or {}).get("otps") or []):
        num = re.sub(r'\D', '', str(row.get("number", "")))
        info = iprn_numbers.get(num)
        if not info:
            continue
        chat_id, rng, booked_ms, _exp = info
        at_ms = iprn_int(row.get("time"))
        if at_ms and at_ms < booked_ms - 5000:
            continue    # code that came before we took this number
        msg = str(row.get("message") or "")
        sender = str(row.get("sender") or row.get("service_name") or "IPRN Route")
        otp = str(row.get("code") or "").strip()
        if not otp or "*" in otp:
            otp = extract_otp_code(msg) or "CODE"
        if claim_otp(f"IPRN_{num}_{at_ms}_{otp}", num, otp, "iprn"):
            deliver_panel_otp(num, otp, msg, sender, iprn_assigned_numbers)
            iprn_note(num, sender, "delivered")
            if p["auto"] and rng:
                app_full_name, _ = get_service_info_html(sender, msg)
                _c, iso = get_flag_and_code(num)
                auto_learn_service("iprn", app_full_name, iso, rng)
                save_db()


def iprn_refresh_ranges(p):
    """GET /liveaccess: which service has live OTPs on which range right now; learned into the menu."""
    r, d = iprn_request("GET", "/liveaccess", p)
    if not iprn_ok(r, d):
        iprn_log_error("liveaccess", iprn_err(r, d))
        return

    def total():
        return sum(len(v) for svc in p["services"].values() for v in svc.values())
    before = total()
    for row in (d.get("data") or {}).get("services") or []:
        name = zebra_known_service(row.get("sid"))
        if not name:
            continue
        for rng in row.get("ranges") or []:
            digits = re.sub(r'\D', '', str(rng))      # 88017XXX -> 88017
            if len(digits) >= 3:
                _c, iso = get_flag_and_code(digits)
                auto_learn_service("iprn", name, iso, digits)
    if total() != before:
        save_db()


def iprn_debug_text():
    p = prov("iprn")
    lines = [f"Panel: {iprn_base(p)}",
             f"Key: {'set' if p['key'] else 'NOT set'} | Status: {'ON' if p['on'] else 'OFF'} | in use now: {len(iprn_numbers)}"]
    if _iprn_state["last_err"]:
        lines.append("Last error: " + _iprn_state["last_err"])
    try:
        r, d = iprn_request("GET", "/success-otp", p, timeout=12)
        if iprn_ok(r, d):
            rows = (d.get("data") or {}).get("otps") or []
            lines.append(f"success-otp OK | rows: {len(rows)}")
            for row in rows[:5]:
                num = re.sub(r'\D', '', str(row.get("number", "")))
                mine = "RESERVED" if num in iprn_numbers else "not reserved"
                lines.append(f"- {num[:4]}***{num[-3:]} | {row.get('sender') or row.get('service_name') or '?'} | {mine}")
        else:
            lines.append("success-otp: " + iprn_err(r, d))
    except Exception as exc:
        lines.append("success-otp: " + iprn_clean(exc))
    if _iprn_recent:
        lines.append("Handled by the bot:")
        for t, num, sender, res in _iprn_recent[-6:]:
            lines.append(f"- {time.strftime('%H:%M:%S', time.localtime(t))} | {num[:4]}***{num[-3:]} | {sender} | {res}")
    return iprn_clean("\n".join(lines), p)


def iprn_listener():
    next_poll = 0.0
    next_ranges = 0.0
    while True:
        try:
            p = prov("iprn")
            if p["on"] and p["key"]:
                sig = (p["key"], iprn_base(p))
                if _iprn_state["sig"] != sig:
                    _iprn_state.update(sig=sig, block={})
                    next_ranges = 0.0
                if iprn_numbers and time.time() >= next_poll:
                    next_poll = time.time() + 3          # 20 calls / min, limit is 30
                    iprn_poll_otps(p)
                if p["auto"] and time.time() >= next_ranges:
                    next_ranges = time.time() + 60
                    iprn_refresh_ranges(p)
            else:
                _iprn_state["sig"] = None
        except Exception as exc:
            iprn_log_error("listener", exc)
        time.sleep(1)


# ==========================================
# SHARK SMS panel (API header mauthapi / X-API-Key, base http://bot.sharksms.dpdns.org)
# GET /getnum?rid=88017XXX -> number | GET /success-otp -> our received OTPs (latest 100) | GET /liveaccess -> live ranges
# One request to /success-otp covers every waiting user; keep-alive connection, no extra waiting anywhere.
# ==========================================
SHARK_HOLD_MS = 2 * 3600 * 1000      # a number given to a user stays reserved this long
SHARK_POLL_EVERY = 2.0               # seconds between two OTP checks while numbers are waiting
shark_assigned_numbers = {}   # number -> owner chat_id
shark_numbers = {}            # number -> (chat_id, range_digits, booked_ms, expires_ms, alloc_id, baseline_otp_id)
_shark_err_at = {}
_shark_state = {"block": 0.0, "last_err": "", "sig": None, "max_id": 0, "max_at": 0.0}
_shark_recent = []            # last handled OTPs for the admin "Last Messages" view
shark_http = requests.Session()
try:
    from requests.adapters import HTTPAdapter
    shark_http.mount("http://", HTTPAdapter(pool_connections=16, pool_maxsize=32))
    shark_http.mount("https://", HTTPAdapter(pool_connections=16, pool_maxsize=32))
except Exception:
    pass


def shark_base(p):
    b = str(p.get("base") or SHARK_BASE).strip().rstrip("/")
    if not b.lower().startswith("http"):
        b = "http://" + b
    return b


def shark_headers(key):
    return {"mauthapi": key, "X-API-Key": key, "Accept": "application/json"}


def shark_clean(text, p=None):
    out = str(text)
    key = str((p or prov("shark")).get("key") or "")
    if key:
        out = out.replace(key, "***")
    return out


def shark_log_error(tag, info):
    """One log line per tag per minute, so a dead key does not flood the console."""
    _shark_state["last_err"] = shark_clean(info)[:200]
    if time.time() - _shark_err_at.get(tag, 0) < 60:
        return
    _shark_err_at[tag] = time.time()
    logger.error("SHARK SMS %s | %s", tag, shark_clean(info)[:200])


def shark_int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def shark_request(path, p, params=None, timeout=15):
    """One SHARK SMS call. Returns (response, json_dict). A 429 blocks the panel for Retry-After seconds."""
    wait = _shark_state["block"] - time.time()
    if wait > 0:
        raise RuntimeError(f"rate limit, retry in {int(wait) + 1}s")
    try:
        r = shark_http.get(shark_base(p) + path, params=params or {}, headers=shark_headers(p["key"]), timeout=timeout)
    except requests.RequestException as exc:
        raise RuntimeError(shark_clean(f"network: {type(exc).__name__}", p)) from None
    try:
        d = r.json()
        if not isinstance(d, dict):
            d = {"data": d}
    except ValueError:
        d = {}
    if r.status_code == 429:
        _shark_state["block"] = time.time() + max(1, min(shark_int(r.headers.get("Retry-After") or 5), 120))
    return r, d


def shark_ok(r, d):
    return r.status_code == 200 and (d.get("meta") or {}).get("code", 200) == 200 and d.get("success", True) is not False


def shark_err(r, d):
    meta = d.get("meta") or {}
    hint = {401: "invalid API key", 403: "API access disabled / account suspended", 404: "stock out"}.get(r.status_code, "")
    return shark_clean(f"HTTP {r.status_code} | {meta.get('status') or ''} | {d.get('message') or hint or 'error'}")


def shark_note(num, sender, result):
    _shark_recent.append((time.time(), num, sender, result))
    del _shark_recent[:-20]


def shark_rows(d):
    data = d.get("data")
    if isinstance(data, dict):
        data = data.get("otps")
    return [x for x in (data if isinstance(data, list) else []) if isinstance(x, dict)]


def shark_services(d):
    data = d.get("data")
    if isinstance(data, dict):
        data = data.get("services")
    return [x for x in (data if isinstance(data, list) else []) if isinstance(x, dict)]


def shark_baseline(p):
    """Highest OTP id the panel has shown so far: OTPs up to it belong to earlier users of a number."""
    if time.time() - _shark_state["max_at"] > 20:
        try:
            r, d = shark_request("/success-otp", p, timeout=6)
            if shark_ok(r, d):
                ids = [shark_int(x.get("otp_id")) for x in shark_rows(d)]
                _shark_state["max_id"] = max([_shark_state["max_id"]] + ids)
                _shark_state["max_at"] = time.time()
        except Exception:
            pass
    return _shark_state["max_id"]


def shark_getnum(query, chat_id):
    """GET /getnum?rid=<range>: one number from the range (the panel's own range name is used when known)."""
    p = prov("shark")
    if not p["key"]:
        return None
    digits = re.sub(r'\D', '', str(query))
    if not digits:
        return None
    rid = (p.get("raw") or {}).get(digits) or digits
    try:
        r, d = shark_request("/getnum", p, params={"rid": rid}, timeout=10)
        if shark_ok(r, d):
            data = d.get("data")
            rows = data.get("allocations") if isinstance(data, dict) else None
            if not (isinstance(rows, list) and rows and isinstance(rows[0], dict)):
                rows = [data] if isinstance(data, dict) else []
            row = rows[0] if rows else {}
            num = re.sub(r'\D', '', str(row.get("no_plus_number") or row.get("full_number") or row.get("number") or ""))
            if num:
                now_ms = int(time.time() * 1000)
                shark_assigned_numbers[num] = chat_id
                shark_numbers[num] = (chat_id, digits, now_ms, now_ms + SHARK_HOLD_MS, row.get("id"), shark_baseline(p))
                return num
        shark_log_error("getnum", f"rid={rid} | " + shark_err(r, d))
    except Exception as exc:
        shark_log_error("getnum", exc)
    return None


def shark_poll_otps(p):
    """GET /success-otp (latest 100 of the account). Delivers every new OTP of a number this bot gave out."""
    r, d = shark_request("/success-otp", p, timeout=10)
    if not shark_ok(r, d):
        shark_log_error("success-otp", shark_err(r, d))
        return
    now_ms = int(time.time() * 1000)
    for num in [n for n, v in shark_numbers.items() if v[3] < now_ms]:
        shark_numbers.pop(num, None)
    rows = shark_rows(d)
    rows.sort(key=lambda x: shark_int(x.get("otp_id")))
    for row in rows:
        num = re.sub(r'\D', '', str(row.get("number") or row.get("full_number") or ""))
        info = shark_numbers.get(num)
        if not info:
            continue
        chat_id, rng, _booked, _exp, alloc, base_id = info
        oid = shark_int(row.get("otp_id"))
        row_alloc = row.get("allocation_id")
        if alloc is not None and row_alloc is not None:
            if str(alloc) != str(row_alloc):
                continue    # OTP of an older booking of the same number
        elif oid and oid <= base_id:
            continue        # OTP that came before we took this number
        msg = str(row.get("message") or "")
        sender = str(row.get("service") or row.get("sender") or row.get("service_name") or "SHARK SMS")
        otp = str(row.get("otp") or "").strip()
        if not otp or "*" in otp:
            otp = extract_otp_code(msg) or "CODE"
        eid = f"SHARK_{oid or hashlib.md5(msg.encode('utf-8', 'ignore')).hexdigest()[:12]}_{num}_{otp}"
        if claim_otp(eid, num, otp, "shark"):
            deliver_panel_otp(num, otp, msg, sender, shark_assigned_numbers)
            shark_note(num, sender, "delivered")
            if p["auto"] and rng:
                app_full_name, _ = get_service_info_html(sender, msg)
                _c, iso = get_flag_and_code(num)
                auto_learn_service("shark", app_full_name, iso, rng)
                save_db()
    ids = [shark_int(x.get("otp_id")) for x in rows]
    _shark_state["max_id"] = max([_shark_state["max_id"]] + ids)
    _shark_state["max_at"] = time.time()


def shark_refresh_ranges(p):
    """GET /liveaccess: which service has live OTPs on which range right now; learned into the menu."""
    r, d = shark_request("/liveaccess", p)
    if not shark_ok(r, d):
        shark_log_error("liveaccess", shark_err(r, d))
        return

    def total():
        return sum(len(v) for svc in p["services"].values() for v in svc.values())
    before = total()
    raw = p.setdefault("raw", {})
    for row in shark_services(d):
        name = zebra_known_service(row.get("sid") or row.get("name") or row.get("service"))
        if not name:
            continue
        for rng in row.get("ranges") or []:
            digits = re.sub(r'\D', '', str(rng))      # 88017XXX -> 88017
            if len(digits) >= 3:
                _c, iso = get_flag_and_code(digits)
                auto_learn_service("shark", name, iso, digits)
                text = re.sub(r'[^0-9A-Za-z.\- ]', '', str(rng).strip().upper().replace("*", "X")).strip()
                if re.fullmatch(r'[0-9X]+', text):
                    raw[digits] = text      # the panel's own spelling of the range, sent back as rid
    if total() != before:
        save_db()


def shark_debug_text():
    p = prov("shark")
    lines = [f"Panel: {shark_base(p)}",
             f"Key: {'set' if p['key'] else 'NOT set'} | Status: {'ON' if p['on'] else 'OFF'} | in use now: {len(shark_numbers)}"]
    if _shark_state["last_err"]:
        lines.append("Last error: " + _shark_state["last_err"])
    try:
        r, d = shark_request("/success-otp", p, timeout=12)
        if shark_ok(r, d):
            rows = shark_rows(d)
            lines.append(f"success-otp OK | rows: {len(rows)}")
            for row in rows[:5]:
                num = re.sub(r'\D', '', str(row.get("number") or row.get("full_number") or ""))
                mine = "RESERVED" if num in shark_numbers else "not reserved"
                lines.append(f"- {num[:4]}***{num[-3:]} | {row.get('service') or row.get('sender') or '?'} | {mine}")
        else:
            lines.append("success-otp: " + shark_err(r, d))
    except Exception as exc:
        lines.append("success-otp: " + shark_clean(exc))
    if _shark_recent:
        lines.append("Handled by the bot:")
        for t, num, sender, res in _shark_recent[-6:]:
            lines.append(f"- {time.strftime('%H:%M:%S', time.localtime(t))} | {num[:4]}***{num[-3:]} | {sender} | {res}")
    return shark_clean("\n".join(lines), p)


def shark_listener():
    next_poll = 0.0
    next_ranges = 0.0
    while True:
        try:
            p = prov("shark")
            if p["on"] and p["key"]:
                sig = (p["key"], shark_base(p))
                if _shark_state["sig"] != sig:
                    _shark_state.update(sig=sig, block=0.0, max_id=0, max_at=0.0)
                    next_ranges = 0.0
                now = time.time()
                if now >= next_poll and (shark_numbers or now - _shark_state["max_at"] > 10):
                    next_poll = now + (SHARK_POLL_EVERY if shark_numbers else 10)
                    shark_poll_otps(p)
                if p["auto"] and time.time() >= next_ranges:
                    next_ranges = time.time() + 60
                    shark_refresh_ranges(p)
            else:
                _shark_state["sig"] = None
        except Exception as exc:
            shark_log_error("listener", exc)
        time.sleep(0.25)



# ==========================================
# YE SMS PRO panel (developer API, header authkey, base https://ye-sms.com/api)
# POST /allocate_number {"range_id": "880X01"} | GET /user_numbers (last 50 OTPs) | GET /live_access_data | GET /console_data
# The range id keeps its X positions (880X01), so the raw id is remembered next to the digit-only range the menu uses.
# ==========================================
YE_HOLD_MS = 2 * 3600 * 1000     # a number given to a user stays reserved this long
ye_assigned_numbers = {}   # number -> owner chat_id
ye_numbers = {}            # number -> (chat_id, range_digits, booked_ms, expires_ms, raw_range_id)
_ye_err_at = {}
_ye_state = {"seen": {}, "primed": False, "sig": None, "block": 0.0, "last_err": ""}
_ye_recent = []            # last handled OTPs for the admin "Last Messages" view
YE_RAW_MAX = 5000


def ye_base(p):
    b = str(p.get("base") or YE_BASE).strip().rstrip("/")
    if not b.lower().startswith("http"):
        b = "https://" + b
    return b


def ye_headers(key):
    return {"authkey": key, "Content-Type": "application/json", "Accept": "application/json"}


def ye_clean(text, p=None):
    out = str(text)
    key = str((p or prov("ye")).get("key") or "")
    if key:
        out = out.replace(key, "***")
    return out


def ye_log_error(tag, info):
    _ye_state["last_err"] = ye_clean(info)[:200]
    if time.time() - _ye_err_at.get(tag, 0) < 60:
        return
    _ye_err_at[tag] = time.time()
    logger.error("YE SMS PRO %s | %s", tag, ye_clean(info)[:200])


def ye_request(method, path, p, timeout=15, **kw):
    """One YE SMS call. Returns (response, json_dict); json_dict is {} when the answer is not JSON."""
    wait = _ye_state["block"] - time.time()
    if wait > 0:
        raise RuntimeError(f"rate limit, retry in {int(wait) + 1}s")
    try:
        r = requests.request(method, ye_base(p) + path, headers=ye_headers(p["key"]), timeout=timeout, **kw)
    except requests.RequestException as exc:
        raise RuntimeError(ye_clean(f"network: {type(exc).__name__}", p)) from None
    try:
        d = r.json()
        if not isinstance(d, dict):
            d = {}
    except ValueError:
        d = {}
    if r.status_code == 429:
        try:
            wait_s = int(float(r.headers.get("Retry-After") or 10))
        except (TypeError, ValueError):
            wait_s = 10
        _ye_state["block"] = time.time() + max(1, min(wait_s, 120))
    return r, d


def ye_ok(r, d):
    return r.status_code == 200 and d.get("success") is True


def ye_err(r, d):
    msg = d.get("message") or d.get("error") or d.get("msg") or ""
    if not msg:
        msg = {401: "invalid authkey", 403: "forbidden / suspended", 429: "rate limit"}.get(r.status_code, "")
    if not msg and not d:
        msg = (r.text or "")[:80].replace("\n", " ")
    return ye_clean(f"HTTP {r.status_code} | {msg or 'error'}")


def ye_note(num, sender, result):
    _ye_recent.append((time.time(), num, sender, result))
    del _ye_recent[:-20]


def ye_range_token(item):
    """'🔥 🏳️ Bangladesh | 880X01' (or a dict / plain '880X01') -> '880X01'. '' when no range is inside."""
    if isinstance(item, dict):
        item = item.get("range_id") or item.get("range") or item.get("name") or ""
    part = str(item or "").rsplit("|", 1)[-1]
    m = re.search(r'\d[\dXx]{2,}', part)
    return m.group(0).upper() if m else ""


def ye_learn(service, raw):
    """Learn service -> country -> range (digits) and keep the raw range id (X positions) for allocate_number."""
    raw = str(raw or "").upper()
    digits = re.sub(r'\D', '', raw)
    if len(digits) < 3 or not service:
        return
    p = prov("ye")
    _c, iso = get_flag_and_code(digits)
    auto_learn_service("ye", service, iso, digits)
    raw_map = p.setdefault("raw", {})
    if digits not in raw_map and len(raw_map) < YE_RAW_MAX:
        raw_map[digits] = raw
    lead = re.match(r'\d+', raw)
    if lead and len(lead.group(0)) >= 3 and lead.group(0)[:4] not in p["search"]:
        p["search"].append(lead.group(0)[:4])      # 880X01 -> search prefix 880 (not 8800)


def ye_resolve_range(p, query):
    """Digits the bot works with -> the raw range_id the panel understands."""
    q = re.sub(r'\D', '', str(query))
    if not q:
        return ""
    raw_map = p.get("raw") or {}
    if q in raw_map:
        return raw_map[q]
    cands = [raw for dg, raw in raw_map.items() if dg.startswith(q) or q.startswith(dg)]
    if cands:
        return random.choice(cands)
    return q


def ye_getnum(query, chat_id):
    """POST /allocate_number {"range_id": "880X01"}."""
    p = prov("ye")
    if not p["key"]:
        return None
    rid = ye_resolve_range(p, query)
    if not rid:
        return None
    try:
        r, d = ye_request("POST", "/allocate_number", p, json={"range_id": rid})
        if ye_ok(r, d):
            data = d.get("data") or {}
            if isinstance(data, list):
                data = data[0] if data else {}
            num = re.sub(r'\D', '', str((data or {}).get("full_number") or (data or {}).get("national_number") or (data or {}).get("number") or ""))
            if num:
                now_ms = int(time.time() * 1000)
                ye_assigned_numbers[num] = chat_id
                ye_numbers[num] = (chat_id, re.sub(r'\D', '', rid), now_ms, now_ms + YE_HOLD_MS, rid)
                return num
        ye_log_error("getnum", f"range {rid} | " + ye_err(r, d))
    except Exception as exc:
        ye_log_error("getnum", exc)
    return None


def ye_lookup(num):
    info = ye_numbers.get(num)
    if info:
        return num, info
    if len(num) >= 9:
        for n, v in ye_numbers.items():
            if n.endswith(num[-9:]) or num.endswith(n[-9:]):
                return n, v
    return num, None


def ye_poll_otps(p):
    """GET /user_numbers: our last 50 OTPs. New ones for numbers this bot booked are delivered.
    The first read after start (or after the key changes) only remembers what is already there."""
    r, d = ye_request("GET", "/user_numbers", p)
    if not ye_ok(r, d):
        ye_log_error("user_numbers", ye_err(r, d))
        return
    now_ms = int(time.time() * 1000)
    for num in [n for n, v in ye_numbers.items() if v[3] < now_ms]:
        ye_numbers.pop(num, None)
    first = not _ye_state["primed"]
    seen = _ye_state["seen"]
    for row in reversed(d.get("logs") or []):
        num = re.sub(r'\D', '', str(row.get("number", "")))
        msg = str(row.get("full_message") or row.get("message") or "")
        otp = str(row.get("otp_code") or row.get("code") or "").strip()
        eid = f"YE_{num}_{row.get('time') or ''}_{hashlib.md5(msg.encode('utf-8', 'ignore')).hexdigest()[:10]}"
        if eid in seen:
            continue
        seen[eid] = time.time()
        if first:
            continue
        key, info = ye_lookup(num)
        if not info:
            continue
        chat_id, rng, _booked, _exp, raw_rid = info
        if not otp or "*" in otp:
            otp = extract_otp_code(msg) or otp or "CODE"
        sender = zebra_known_service(msg) or "YE SMS PRO"
        if claim_otp(eid, key, otp, "ye"):
            deliver_panel_otp(key, otp, msg, sender, ye_assigned_numbers)
            ye_note(key, sender, "delivered")
            if p["auto"] and raw_rid:
                app_full_name, _ = get_service_info_html(sender, msg)
                ye_learn(app_full_name, raw_rid)
                save_db()
        else:
            ye_note(key, sender, "not sent: duplicate / not an OTP")
    _ye_state["primed"] = True
    while len(seen) > 20000:
        seen.pop(next(iter(seen)), None)


def ye_refresh_ranges(p):
    """GET /live_access_data: {"ranges": {"WhatsApp": ["🔥 🏳️ Bangladesh | 880X01"]}} learned into the menu."""
    r, d = ye_request("GET", "/live_access_data", p)
    if r.status_code != 200 or not d:
        ye_log_error("live_access_data", ye_err(r, d))
        return

    def total():
        return sum(len(v) for svc in p["services"].values() for v in svc.values()) + len(p.get("raw") or {})
    before = total()
    for svc, items in (d.get("ranges") or {}).items():
        name = zebra_known_service(svc)
        if not name:
            continue
        for item in items or []:
            tok = ye_range_token(item)
            if tok:
                ye_learn(name, tok)
    if total() != before:
        save_db()


def ye_refresh_console(p):
    """GET /console_data: [[range, country, message, service, time_ms], ...] - ranges that produced OTPs just now."""
    r, d = ye_request("GET", "/console_data", p)
    if r.status_code != 200 or not d:
        ye_log_error("console_data", ye_err(r, d))
        return

    def total():
        return sum(len(v) for svc in p["services"].values() for v in svc.values()) + len(p.get("raw") or {})
    before = total()
    for row in d.get("table") or []:
        if not isinstance(row, (list, tuple)) or len(row) < 4:
            continue
        tok = ye_range_token(row[0])
        name = zebra_known_service(row[3]) or zebra_known_service(row[2])
        if tok and name:
            ye_learn(name, tok)
    if total() != before:
        save_db()


def ye_debug_text():
    p = prov("ye")
    lines = [f"Panel: {ye_base(p)}",
             f"Key: {'set' if p['key'] else 'NOT set'} | Status: {'ON' if p['on'] else 'OFF'} | in use now: {len(ye_numbers)} | ranges learned: {len(p.get('raw') or {})}"]
    if _ye_state["last_err"]:
        lines.append("Last error: " + _ye_state["last_err"])
    try:
        r, d = ye_request("GET", "/user_numbers", p, timeout=12)
        if ye_ok(r, d):
            rows = d.get("logs") or []
            lines.append(f"user_numbers OK | rows: {len(rows)}")
            for row in rows[:5]:
                num = re.sub(r'\D', '', str(row.get("number", "")))
                mine = "RESERVED" if ye_lookup(num)[1] else "not reserved"
                lines.append(f"- {num[:4]}***{num[-3:]} | {row.get('time') or '?'} | {mine}")
        else:
            lines.append("user_numbers: " + ye_err(r, d))
    except Exception as exc:
        lines.append("user_numbers: " + ye_clean(exc))
    if _ye_recent:
        lines.append("Handled by the bot:")
        for t, num, sender, res in _ye_recent[-6:]:
            lines.append(f"- {time.strftime('%H:%M:%S', time.localtime(t))} | {num[:4]}***{num[-3:]} | {sender} | {res}")
    return ye_clean("\n".join(lines), p)


def ye_listener():
    next_poll = 0.0
    next_ranges = 0.0
    next_console = 0.0
    while True:
        try:
            p = prov("ye")
            if p["on"] and p["key"]:
                sig = (p["key"], ye_base(p))
                if _ye_state["sig"] != sig:         # first start / key or address changed: remember current SMS, never replay them
                    _ye_state.update(sig=sig, primed=False, block=0.0)
                    next_poll = next_ranges = next_console = 0.0
                if time.time() >= next_poll:
                    next_poll = time.time() + (4 if ye_numbers else 20)     # idle reads keep the "already seen" list fresh
                    ye_poll_otps(p)
                if p["auto"] and time.time() >= next_ranges:
                    next_ranges = time.time() + 60
                    ye_refresh_ranges(p)
                if p["auto"] and time.time() >= next_console:
                    next_console = time.time() + 120
                    ye_refresh_console(p)
            else:
                _ye_state["sig"] = None
        except Exception as exc:
            ye_log_error("listener", exc)
        time.sleep(1)


# ==========================================
# ArzenSms panel (arzensms.com/api/v1, header X-API-Key)
# POST /numbers -> number for a range | GET /otps?after_id= (cursor) -> OTPs of our numbers | GET /ranges -> live ranges
# ==========================================
arz_assigned_numbers = {}   # number -> owner chat_id
arz_numbers = {}            # number -> (chat_id, range_digits, booked_ms, expires_ms, number_id)
_arz_err_at = {}
_arz_cursor = {"key": None, "id": 0}   # highest otp_id already handled for this API key


def arz_headers(key):
    return {"X-API-Key": key, "Content-Type": "application/json", "Accept": "application/json"}


def arz_request(method, path, key, timeout=15, **kw):
    """One ArzenSms call. Returns (response, json_dict); json_dict is {} when the answer is not JSON."""
    r = requests.request(method, ARZ_BASE + path, headers=arz_headers(key), timeout=timeout, **kw)
    try:
        d = r.json()
        if not isinstance(d, dict):
            d = {}
    except ValueError:
        d = {}
    return r, d


def arz_err(r, d):
    e = d.get("error") or {}
    if isinstance(e, dict):
        return f"HTTP {r.status_code} | {e.get('code') or '-'} | {e.get('message') or 'error'}"
    return f"HTTP {r.status_code} | {e}"


def arz_log_error(tag, info):
    """One log line per tag per minute, so a dead key does not flood the console."""
    if time.time() - _arz_err_at.get(tag, 0) < 60:
        return
    _arz_err_at[tag] = time.time()
    logger.error("ArzenSms %s | %s", tag, str(info)[:200])


_arz_last = {"err": "", "at": 0.0}   # last number-booking problem (shown in Test Connection)
ARZ_FATAL_WORDS = ("invalid_api", "invalid api", "unauthor", "forbidden", "insufficient", "balance",
                   "suspend", "disabled", "banned", "blocked", "expired key")


def arz_ok(r, d):
    """True when ArzenSms accepted the call (ok / success flag, or status text)."""
    return bool(d.get("ok") or d.get("success") or str(d.get("status") or "").lower() in ("ok", "success"))


def arz_int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def arz_ts_ms(v):
    """Any timestamp ArzenSms may send (seconds, milliseconds or ISO text) -> milliseconds; 0 when unknown."""
    if v in (None, "", 0):
        return 0
    try:
        f = float(v)
        return int(f if f > 1e12 else f * 1000)
    except (TypeError, ValueError):
        pass
    try:
        import datetime as _dt
        t = _dt.datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=_dt.timezone.utc)
        return int(t.timestamp() * 1000)
    except Exception:
        return 0


def arz_set_err(msg):
    _arz_last["err"] = str(msg)[:220]
    _arz_last["at"] = time.time()
    arz_log_error("getnum", msg)


def arz_extract_number(data):
    """The phone number (digits) inside a /numbers reply, whatever the field is called."""
    if isinstance(data, list):
        data = data[0] if data else {}
    if not isinstance(data, dict):
        return ""
    for k in ("no_plus_number", "full_number", "number", "phone_number", "phone", "msisdn", "e164"):
        v = data.get(k)
        if isinstance(v, dict):
            v = v.get("full") or v.get("number") or v.get("e164")
        digits = re.sub(r'\D', '', str(v or ""))
        if digits:
            return digits
    return ""


def arz_range_candidates(p, digits):
    """The wanted range first, then the other learned ranges of the same service + country, then a wider 5-digit pool."""
    out = [digits]
    siblings = []
    for _svc, countries in p["services"].items():
        for _c, ranges in (countries or {}).items():
            if digits in ranges:
                siblings += [x for x in ranges if x != digits and x not in siblings]
    random.shuffle(siblings)
    out += siblings[:3]
    if len(digits) > 5 and digits[:5] not in out:
        out.append(digits[:5])
    return out


def arz_getnum(query, chat_id):
    """Book one number. Tries the range, then sibling ranges; retries on 429/5xx; stops at once on key / balance
    problems. The real reason of a failure is kept in _arz_last (Admin > ArzenSms > Test Connection)."""
    p = prov("arz")
    if not p["key"]:
        arz_set_err("No API key set.")
        return None
    digits = re.sub(r'\D', '', str(query))
    if len(digits) < 3:
        return None     # ArzenSms needs 3-14 digits before the X
    for cand in arz_range_candidates(p, digits[:14]):
        rng = cand[:14] + "XXX"
        for attempt in range(2):
            try:
                r, d = arz_request("POST", "/numbers", p["key"], json={"range": rng})
            except Exception as exc:
                arz_set_err(f"{rng} | network: {exc}")
                time.sleep(0.6)
                continue
            if arz_ok(r, d):
                data = d.get("data") or {}
                num = arz_extract_number(data)
                if num:
                    now_ms = int(time.time() * 1000)
                    exp_ms = arz_ts_ms(data.get("expires_at") if isinstance(data, dict) else None)
                    if not exp_ms or exp_ms < now_ms:
                        exp_ms = now_ms + 600000
                    nid = data.get("id") if isinstance(data, dict) else None
                    arz_assigned_numbers[num] = chat_id
                    arz_numbers[num] = (chat_id, cand, now_ms, exp_ms + 60000, nid)
                    return num
                arz_set_err(f"{rng} | booked but no number in reply: {str(d)[:120]}")
                try:    # free the slot we just paid for
                    nid = data.get("id") if isinstance(data, dict) else None
                    if nid:
                        arz_request("POST", f"/numbers/{nid}/cancel", p["key"], timeout=10)
                except Exception:
                    pass
                break
            msg = arz_err(r, d)
            arz_set_err(f"{rng} | {msg}")
            low = msg.lower()
            if r.status_code == 429 or r.status_code >= 500:
                if attempt == 0:
                    time.sleep(1.0)
                    continue
                break
            if r.status_code in (401, 403) or any(w in low for w in ARZ_FATAL_WORDS):
                return None     # another range cannot fix a bad key / empty balance
            break               # no stock on this range: try the next one
    return None


def arz_cancel(num):
    """Give the slot back at ArzenSms and stop tracking the number."""
    clean = re.sub(r'\D', '', str(num))
    info = arz_numbers.pop(clean, None)
    arz_assigned_numbers.pop(clean, None)
    p = prov("arz")
    if not info or not info[4] or not p["key"]:
        return
    try:
        arz_request("POST", f"/numbers/{info[4]}/cancel", p["key"], timeout=10)
    except Exception as exc:
        arz_log_error("cancel", exc)


def arz_prime_cursor(p):
    """Start the OTP cursor at the newest OTP, so old codes are never replayed."""
    r, d = arz_request("GET", "/otps", p["key"], params={"limit": 1})
    if not arz_ok(r, d):
        arz_log_error("otps", arz_err(r, d))
        return
    rows = d.get("data") or []
    _arz_cursor["id"] = max([arz_int(x.get("otp_id")) for x in rows] or [0])
    _arz_cursor["key"] = p["key"]


def arz_poll_otps(p):
    """GET /otps?after_id=cursor (oldest first): delivers the new codes for numbers this bot booked."""
    limit = 100
    for _ in range(10):
        r, d = arz_request("GET", "/otps", p["key"], params={"after_id": _arz_cursor["id"], "limit": limit})
        if not arz_ok(r, d):
            arz_log_error("otps", arz_err(r, d))
            return
        rows = d.get("data") or []
        now_ms = int(time.time() * 1000)
        for num in [n for n, v in arz_numbers.items() if v[3] < now_ms]:
            arz_numbers.pop(num, None)
        for row in rows:
            oid = arz_int(row.get("otp_id"))
            _arz_cursor["id"] = max(_arz_cursor["id"], oid)
            num = re.sub(r'\D', '', str(row.get("no_plus_number") or row.get("full_number") or row.get("number") or ""))
            info = arz_numbers.get(num)
            if not info:
                continue
            chat_id, rng, booked_ms, _exp, _nid = info
            at_ms = arz_ts_ms(row.get("ts"))
            if at_ms and at_ms < booked_ms - 5000:
                continue    # code that came before we took this number
            msg = str(row.get("message") or "")
            sender = str(row.get("service") or "ArzenSms")
            otp = str(row.get("otp") or "") or extract_otp_code(msg) or "CODE"
            if claim_otp(f"ARZ_{oid}_{num}", num, otp, "arz"):
                deliver_panel_otp(num, otp, msg, sender, arz_assigned_numbers)
                if p["auto"] and rng:
                    app_full_name, _ = get_service_info_html(sender, msg)
                    _c, iso = get_flag_and_code(num)
                    auto_learn_service("arz", app_full_name, iso, rng)
                    save_db()
        if len(rows) < limit:
            return


def arz_refresh_ranges(p):
    """GET /ranges (60s cache): which service has live OTPs on which range right now; learned into the menu."""
    def total():
        return sum(len(v) for svc in p["services"].values() for v in svc.values())
    before = total()
    for page in range(1, 6):
        r, d = arz_request("GET", "/ranges", p["key"], params={"per_page": 200, "page": page})
        if not arz_ok(r, d):
            arz_log_error("ranges", arz_err(r, d))
            break
        data = d.get("data") or {}
        for row in data.get("items") or []:
            name = zebra_known_service(row.get("service"))
            if not name:
                continue
            digits = re.sub(r'\D', '', str(row.get("prefix") or row.get("range") or ""))
            if len(digits) >= 3:
                _c, iso = get_flag_and_code(digits)
                auto_learn_service("arz", name, iso, digits)
        if page >= arz_int(data.get("pages")) or 1:
            break
    if total() != before:
        save_db()


def arz_listener():
    next_ranges = 0.0
    while True:
        try:
            p = prov("arz")
            if p["on"] and p["key"]:
                if _arz_cursor["key"] != p["key"]:
                    arz_prime_cursor(p)
                if arz_numbers and _arz_cursor["key"] == p["key"]:
                    arz_poll_otps(p)
                if p["auto"] and time.time() >= next_ranges:
                    next_ranges = time.time() + 60
                    arz_refresh_ranges(p)
            else:
                _arz_cursor["key"] = None    # re-prime when it is switched back on
        except Exception as exc:
            arz_log_error("listener", exc)
        time.sleep(3)


# ==========================================
# TempNumbers panel (REST API v1, header Authorization: Bearer <token>)
# This panel has no "book a number" call: the bot HOLDS numbers there, so
#   GET /api/v1/numbers  -> the pool of numbers we hold (needs the Extended API)
#   GET /api/v1/ranges   -> range name -> prefix (needs the Extended API)
#   GET /api/v1/messages -> received SMS of our numbers (works with any token)
# Get Number picks a free number from the pool, reserves it for the user, and the listener
# delivers the OTP from /messages. Without the Extended API the pool is learned from /messages.
# Rate limit: 1 request/second and 40/minute PER endpoint -> calls are spaced and 429 is honoured.
# ==========================================
TMP_HOLD_MS = 2 * 3600 * 1000    # a number given to a user stays reserved this long (2 h)
TMP_LATE_MS = 45 * 60 * 1000     # after release, a late OTP still goes to the last holder for this long
TMP_POOL_EVERY = 300             # seconds between pool / range refreshes
tmp_assigned_numbers = {}   # number -> owner chat_id
tmp_numbers = {}            # number -> (chat_id, range_digits, taken_ms, expires_ms)
tmp_late = {}               # number -> (chat_id, range_digits, taken_ms, released_ms): just released, a late SMS still reaches the user
tmp_pool = {}               # number -> range digits (from GET /numbers)
tmp_learned = {}            # number -> range digits (seen in GET /messages; used when the Extended API is off)
tmp_given_at = {}           # number -> last time it was given (ms): the least recently used number goes first
tmp_range_prefix = {}       # range name -> prefix digits (from GET /ranges)
tmp_range_off = set()       # names of ranges the operator switched off
tmp_lock = threading.Lock()
_tmp_err_at = {}
_tmp_state = {"sig": None, "primed": False, "pool_at": 0.0, "pool_try": 0.0, "extended": None}
_tmp_seen = {}              # event id -> time (each SMS is handled once; insertion ordered)
_tmp_recent = []            # last handled SMS for the admin "Last Messages" view: (time, number, sender, result)
_tmp_path_lock = {}
_tmp_path_last = {}
_tmp_block = {}             # path -> time until which the panel asked us to wait (429)
_tmp_rate_lock = threading.Lock()


def tmp_base(p):
    b = str(p.get("base") or TMP_BASE).strip().rstrip("/")
    return b if re.match(r'^https?://', b) else "https://" + b


def tmp_log_error(tag, info):
    """One log line per tag per minute, so a dead token does not flood the console."""
    if time.time() - _tmp_err_at.get(tag, 0) < 60:
        return
    _tmp_err_at[tag] = time.time()
    logger.error("TempNumbers %s | %s", tag, str(info)[:200])


def tmp_err(r, d):
    code = d.get("error") if isinstance(d, dict) else None
    extra = f" | retry in {d.get('retryAfterSeconds')}s" if isinstance(d, dict) and d.get("retryAfterSeconds") else ""
    return f"HTTP {r.status_code} | {code or 'error'}{extra}"


def tmp_request(path, p, params=None, timeout=15):
    """One GET. Calls to the same endpoint are spaced 1.1 s apart (the limit is 1/s per endpoint) and a 429 is
    remembered for Retry-After seconds. Returns (response, json_dict); json_dict is {} when the answer is not JSON."""
    wait_left = _tmp_block.get(path, 0) - time.time()
    if wait_left > 0:
        raise RuntimeError(f"rate limited, waiting {int(wait_left) + 1}s")
    with _tmp_rate_lock:
        plock = _tmp_path_lock.setdefault(path, threading.Lock())
    with plock:
        gap = 1.1 - (time.time() - _tmp_path_last.get(path, 0))
        if gap > 0:
            time.sleep(gap)
        try:
            r = requests.get(tmp_base(p) + path, params=params, timeout=timeout,
                             headers={"Authorization": f"Bearer {p['key']}", "Accept": "application/json"})
        finally:
            _tmp_path_last[path] = time.time()
    try:
        d = r.json()
        if not isinstance(d, dict):
            d = {}
    except ValueError:
        d = {}
    if r.status_code == 429:
        try:
            retry = int(float(r.headers.get("Retry-After") or d.get("retryAfterSeconds") or 30))
        except (TypeError, ValueError):
            retry = 30
        _tmp_block[path] = time.time() + max(1, min(retry, 300))
    return r, d


def tmp_ts_ms(v):
    """ISO 8601 (UTC) -> milliseconds; 0 when unknown."""
    if not v:
        return 0
    try:
        t = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return int(t.timestamp() * 1000)
    except Exception:
        return 0


def tmp_iso(ms):
    return datetime.fromtimestamp(max(0, ms) / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def tmp_range_digits(name, number=""):
    """Range prefix (digits) of a record: /ranges prefix by name, else the digits at the end of the name, else the number's start."""
    name = str(name or "").strip()
    if name in tmp_range_prefix:
        return tmp_range_prefix[name]
    for nm, pre in tmp_range_prefix.items():
        if nm and nm in name:
            return pre
    m = re.search(r'(\d{3,})\s*$', name)
    if m:
        return m.group(1)
    return re.sub(r'\D', '', str(number))[:5]


def tmp_all_numbers():
    with tmp_lock:
        merged = dict(tmp_learned)
        merged.update(tmp_pool)
    return merged


def tmp_expire():
    """Reservations that ran out move to the 'late' list; old late entries are dropped."""
    now_ms = int(time.time() * 1000)
    with tmp_lock:
        for n, v in list(tmp_numbers.items()):
            if v[3] < now_ms:
                tmp_numbers.pop(n, None)
                tmp_late[n] = (v[0], v[1], v[2], now_ms)
                tmp_assigned_numbers.pop(n, None)
        for n, v in list(tmp_late.items()):
            if now_ms - v[3] > TMP_LATE_MS:
                tmp_late.pop(n, None)


def tmp_refresh_ranges(p):
    """GET /ranges: name -> prefix, and which ranges are switched off."""
    r, d = tmp_request("/api/v1/ranges", p)
    if r.status_code == 403:
        _tmp_state["extended"] = False
        tmp_log_error("ranges", "Extended API is OFF for this panel/account | " + tmp_err(r, d))
        return False
    if r.status_code != 200:
        tmp_log_error("ranges", tmp_err(r, d))
        return False
    _tmp_state["extended"] = True
    prefix, off = {}, set()
    for row in d.get("ranges") or []:
        name = str(row.get("name") or "").strip()
        digits = re.sub(r'\D', '', str(row.get("prefix") or ""))
        if name and digits:
            prefix[name] = digits
            if row.get("active") is False:
                off.add(name)
    with tmp_lock:
        tmp_range_prefix.clear()
        tmp_range_prefix.update(prefix)
        tmp_range_off.clear()
        tmp_range_off.update(off)
    return True


def tmp_refresh_pool(p):
    """GET /numbers (keyset pages of 500): the numbers we hold. Falls back to learning numbers from /messages."""
    _tmp_state["pool_at"] = time.time()
    tmp_refresh_ranges(p)
    if _tmp_state["extended"] is not False:
        pool, after, complete = {}, None, False
        for _ in range(60):
            params = {"limit": 500}
            if after:
                params["after"] = after
            r, d = tmp_request("/api/v1/numbers", p, params=params)
            if r.status_code == 403:
                _tmp_state["extended"] = False
                tmp_log_error("numbers", "Extended API is OFF for this panel/account | " + tmp_err(r, d))
                break
            if r.status_code != 200:
                tmp_log_error("numbers", tmp_err(r, d))
                break
            for rec in d.get("records") or []:
                num = re.sub(r'\D', '', str(rec.get("number") or ""))
                if not num or rec.get("client"):                  # held by one of our clients: not ours to give
                    continue
                st = str(rec.get("status") or "active").lower()
                if st not in ("active", "assigned", ""):
                    continue
                if str(rec.get("range") or "").strip() in tmp_range_off:
                    continue
                pool[num] = tmp_range_digits(rec.get("range"), num)
            after = d.get("nextCursor")
            if not after:
                complete = True
                break
        if pool:
            with tmp_lock:
                tmp_pool.clear()
                tmp_pool.update(pool)
        elif complete:
            with tmp_lock:
                tmp_pool.clear()
    if _tmp_state["extended"] is False:
        # No /numbers: learn the numbers from the received messages.
        r, d = tmp_request("/api/v1/messages", p, params={"limit": 1000})
        if r.status_code == 200:
            with tmp_lock:
                for row in d.get("records") or []:
                    num = re.sub(r'\D', '', str(row.get("number") or ""))
                    if num:
                        tmp_learned[num] = tmp_range_digits(row.get("range"), num)
        else:
            tmp_log_error("messages", tmp_err(r, d))


def tmp_getnum(query, chat_id):
    """Reserve one free number of the pool whose start matches the wanted range; records the owner for OTP delivery."""
    p = prov("tmp")
    if not p["key"]:
        tmp_log_error("getnum", "No API token set.")
        return None
    digits = re.sub(r'\D', '', str(query))
    if len(digits) < 3:
        return None
    if not tmp_all_numbers() and time.time() - _tmp_state["pool_try"] > 20:
        _tmp_state["pool_try"] = time.time()
        try:
            tmp_refresh_pool(p)
        except Exception as exc:
            tmp_log_error("pool", exc)
    cands = [digits]
    if len(digits) > 5:
        cands.append(digits[:5])
    pool = tmp_all_numbers()
    tmp_expire()
    for cand in cands:
        with tmp_lock:
            now_ms = int(time.time() * 1000)
            free = [n for n in pool if n.startswith(cand) and n not in tmp_numbers]
            if not free:
                continue
            random.shuffle(free)
            free.sort(key=lambda n: (n in tmp_late, tmp_given_at.get(n, 0)))   # not recently released, never given / longest ago first
            num = free[0]
            tmp_late.pop(num, None)
            tmp_assigned_numbers[num] = chat_id
            tmp_numbers[num] = (chat_id, cand, now_ms, now_ms + TMP_HOLD_MS)
            tmp_given_at[num] = now_ms
            return num
    tmp_log_error("getnum", f"no free number for range {digits} (pool: {len(pool)})")
    return None


def tmp_cancel(num, late=True):
    """The user changed number / the number expired. It goes back to the pool; with late=True an SMS that is
    still on its way (they are often slow) is delivered to the last holder for TMP_LATE_MS."""
    clean = re.sub(r'\D', '', str(num))
    with tmp_lock:
        info = tmp_numbers.pop(clean, None)
        if info and late:
            tmp_late[clean] = (info[0], info[1], info[2], int(time.time() * 1000))
    tmp_assigned_numbers.pop(clean, None)


def tmp_note(num, sender, result):
    _tmp_recent.append((time.time(), num, sender, result))
    del _tmp_recent[:-20]


def tmp_poll_messages(p):
    """GET /messages (latest 100, newest first). Each SMS is handled once (no clock needed): codes for numbers this bot
    gave out are delivered; the rest feeds traffic + auto range learning. The first poll only remembers what is there."""
    global recent_traffic
    r, d = tmp_request("/api/v1/messages", p, params={"limit": 100})
    if r.status_code != 200:
        tmp_log_error("messages", tmp_err(r, d))
        return
    first = not _tmp_state["primed"]
    tmp_expire()
    now_ms = int(time.time() * 1000)
    new_traffic, learned = False, False
    for row in reversed(d.get("records") or []):              # oldest first
        num = re.sub(r'\D', '', str(row.get("number") or ""))
        if not num:
            continue
        at_ms = tmp_ts_ms(row.get("time"))
        msg = str(row.get("content") or "")
        sender = str(row.get("cli") or "")
        eid = f"TMP_{num}_{at_ms}_{hashlib.md5(msg.encode('utf-8', 'ignore')).hexdigest()[:8]}"
        if eid in _tmp_seen:
            continue
        _tmp_seen[eid] = time.time()
        rng = tmp_range_digits(row.get("range"), num)
        with tmp_lock:
            tmp_learned[num] = rng
        if first:
            continue    # old SMS from before the bot looked: never replayed
        info, owners, how = tmp_numbers.get(num), tmp_assigned_numbers, "delivered"
        if not info and num in tmp_late:
            info, how = tmp_late[num], "delivered (late, number already released)"
            owners = {num: info[0]}
        # Any number a user holds right now gets its OTP, wherever the number came from (pool, uploaded file, other source).
        holders = find_otp_owners(num, owners if info else {})
        if info or holders:
            if info and at_ms and at_ms < info[2] - 600000:
                tmp_note(num, sender, "skipped: SMS is older than the booking")
                continue
            otp = extract_otp_code(msg) or "CODE"
            if claim_otp(eid, num, otp, "tmp"):
                who = info[0] if info else holders[0]
                logger.info("TempNumbers OTP | %s | %s | user %s | %s", num, sender, who, how)
                deliver_panel_otp(num, otp, msg, sender or "TempNumbers", owners if info else {})
                tmp_note(num, sender, f"{how} to {who}")
                if p["auto"]:
                    name = zebra_known_service(sender)
                    if name:
                        _c, iso = get_flag_and_code(num)
                        auto_learn_service("tmp", name, iso, (info[1] if info else rng))
                        learned = True
            else:
                tmp_note(num, sender, "not sent: duplicate / not an OTP")
        else:
            tmp_note(num, sender, "number was not booked by any user")
            if not at_ms or abs(now_ms - at_ms) <= 3 * 3600000:
                app_full_name, _ = get_service_info_html(sender, msg)
                char, iso = get_flag_and_code(rng or num)
                recent_traffic.append({"service": app_full_name, "iso": iso, "flag": char,
                                       "number": f"{rng}XXX", "time": time.time(), "real_range": rng})
                new_traffic = True
                if p["auto"] and rng:
                    name = zebra_known_service(sender)
                    if name:
                        auto_learn_service("tmp", name, iso, rng)
                        learned = True
    _tmp_state["primed"] = True
    while len(_tmp_seen) > 20000:
        _tmp_seen.pop(next(iter(_tmp_seen)), None)
    if new_traffic:
        recent_traffic = [t for t in recent_traffic if time.time() - t.get("time", 0) <= 3600]
        save_local_db()
    if learned:
        save_db()


def tmp_debug_text():
    """Admin view: what the API returns right now, and what the bot did with each SMS."""
    p = prov("tmp")
    if not p["key"]:
        return "No API token set."
    now_ms = int(time.time() * 1000)
    lines = [f"Panel: {tmp_base(p)}", f"Extended API: {_tmp_state['extended']} | pool: {len(tmp_all_numbers())}",
             f"Numbers booked now: {len(tmp_numbers)} | just released: {len(tmp_late)}"]
    for n, v in list(tmp_numbers.items())[:6]:
        lines.append(f"  booked +{n} -> user {v[0]} ({max(0, now_ms - v[2]) // 60000} min ago)")
    r, d = tmp_request("/api/v1/messages", p, params={"limit": 5})
    if r.status_code != 200:
        lines.append("messages: " + tmp_err(r, d))
        return "\n".join(lines)
    rows = d.get("records") or []
    lines.append(f"\nLatest SMS in the API: {len(rows)}")
    for row in rows:
        num = re.sub(r'\D', '', str(row.get("number") or ""))
        at = tmp_ts_ms(row.get("time"))
        age = f"{max(0, now_ms - at) // 60000} min ago" if at else "?"
        who = "BOOKED by user " + str(tmp_numbers[num][0]) if num in tmp_numbers else ("just released" if num in tmp_late else "not booked")
        lines.append(f"+{num} | {row.get('cli')} | {age} | {row.get('status')} | {who}")
    if _tmp_recent:
        lines.append("\nWhat the bot did:")
        for t, num, sender, res in _tmp_recent[-6:]:
            lines.append(f"{int(time.time() - t)}s ago | +{num} | {sender} | {res}")
    return "\n".join(lines)


def tmp_listener():
    next_poll = 0.0
    while True:
        try:
            p = prov("tmp")
            if p["on"] and p["key"]:
                sig = (p["key"], tmp_base(p))
                if _tmp_state["sig"] != sig:      # first start, or token / URL changed: remember the current SMS, never replay them
                    _tmp_state.update(sig=sig, primed=False, extended=None, pool_at=0.0)
                    with tmp_lock:
                        tmp_pool.clear()
                        tmp_learned.clear()
                if time.time() - _tmp_state["pool_at"] >= TMP_POOL_EVERY:
                    tmp_refresh_pool(p)
                if time.time() >= next_poll:
                    next_poll = time.time() + (2 if (tmp_numbers or tmp_late or user_active_sessions) else 6)
                    tmp_poll_messages(p)
            else:
                _tmp_state["sig"] = None
        except RuntimeError as exc:
            tmp_log_error("wait", exc)
        except Exception as exc:
            tmp_log_error("listener", exc)
        time.sleep(1)


# ==========================================
# Teleroutex panel (server.teleroutex.com, the API key goes in the query string: ?apiKey=...)
# This panel gives the account a FIXED set of numbers (there is no "book a number" call), so it works like TempNumbers:
#   GET /api/number/my-numbers              -> the numbers we hold: {"data": {"docs": [{"number", "termination", ...}], "docsCount", "pages"}}
#   GET /api/message-data-record/viewstats  -> received SMS records of our numbers (same paged shape)
# Get Number picks a free number of the pool, reserves it for the user, and the listener delivers the OTP
# (inbox + OTP forward groups + reward) exactly like the other extra panels.
# Both paths can be changed from the admin panel: Extra Panels > Teleroutex > Set Numbers URL / Set Messages URL.
# The API key is never written to a log line or a Telegram message.
# ==========================================
TX_NUMBERS_PATHS = ("/api/number/my-numbers", "/api/number/my-number", "/api/number/mynumbers")   # tried in this order until one answers
TX_MSG_PATH = "/api/message-data-record/viewstats"
TX_HOLD_MS = 2 * 3600 * 1000     # a number given to a user stays reserved this long (2 h)
TX_LATE_MS = 45 * 60 * 1000      # after release, a late OTP still goes to the last holder for this long
TX_POOL_EVERY = 300              # seconds between refreshes of the numbers list
TX_PAGE_SIZE = 100               # records asked per page (dropped automatically if the panel refuses `limit`)
TX_MAX_PAGES = 100
TX_KEYS_NUM = ("number", "phone", "phoneNumber", "msisdn", "to", "destination", "recipient")
TX_KEYS_MSG = ("message", "text", "content", "body", "sms", "smsText", "messageText", "msg", "fullMessage", "messageContent")
TX_KEYS_SND = ("cli", "sender", "senderId", "sid", "from", "service", "serviceName", "app", "source", "senderName", "originator")
TX_KEYS_TIME = ("receivedAt", "createdAt", "time", "date", "timestamp", "dateTime", "datetime", "sentAt", "updatedAt")
TX_KEYS_OTP = ("otp", "code", "verificationCode", "pin")
tx_assigned_numbers = {}   # number -> owner chat_id
tx_numbers = {}            # number -> (chat_id, range_digits, taken_ms, expires_ms)
tx_late = {}               # number -> (chat_id, range_digits, taken_ms, released_ms): just released, a late SMS still reaches the user
tx_pool = {}               # number -> (range digits, country code, termination) from the numbers list
tx_learned = {}            # number -> same, learned from received SMS (used while the numbers list cannot be read)
tx_given_at = {}           # number -> last time it was given (ms): the least recently used number goes first
tx_lock = threading.Lock()
_tx_err_at = {}
_tx_state = {"sig": None, "primed": False, "pool_at": 0.0, "pool_try": 0.0, "nums_ok": None, "limit_ok": True, "pool_err": "", "block": 0.0}
_tx_seen = {}              # event id -> time (each SMS is handled once; insertion ordered)
_tx_recent = []            # last handled SMS for the admin "Last Messages" view: (time, number, sender, result)
_tx_rate_lock = threading.Lock()
_tx_last_call = [0.0]


def tx_base(p):
    b = str(p.get("base") or TX_BASE).strip().rstrip("/")
    return b if re.match(r'^https?://', b) else "https://" + b


def tx_clean(text, p=None):
    """Hide the API key (plain, URL-encoded, or as apiKey=...) in any text that may be logged or shown."""
    out = str(text)
    key = str((p or prov("tx")).get("key") or "")
    for k in {key, _tx_quote(key, safe=""), _tx_quote(key)}:
        if k:
            out = out.replace(k, "***")
    return re.sub(r'(?i)(apikey=)[^&\s\'")]+', r'\1***', out)


def tx_log_error(tag, info):
    """One log line per tag per minute, so a dead key does not flood the console."""
    if time.time() - _tx_err_at.get(tag, 0) < 60:
        return
    _tx_err_at[tag] = time.time()
    logger.error("Teleroutex %s | %s", tag, tx_clean(info)[:200])


def tx_int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def tx_err(r, d):
    msg = ""
    if isinstance(d, dict):
        msg = d.get("message") or d.get("error") or ""
        if isinstance(msg, (dict, list)):
            msg = json.dumps(msg, ensure_ascii=False)
    return tx_clean(f"HTTP {r.status_code} | {str(msg)[:120] or 'error'}")


def tx_ok(r, d):
    return r.status_code == 200 and isinstance(d, dict) and (d.get("success") is True or str(d.get("status", "")).lower() == "success")


def tx_numbers_paths(p):
    custom = str(p.get("nums_path") or "").strip()
    if custom:
        return [custom]
    ok = _tx_state.get("nums_ok")
    return ([ok] if ok else []) + [x for x in TX_NUMBERS_PATHS if x != ok]


def tx_msg_path(p):
    return str(p.get("msgs_path") or "").strip() or TX_MSG_PATH


def tx_request(path, p, params=None, timeout=15):
    """One GET with the apiKey in the query. Calls are spaced 0.4 s apart and a 429 is remembered for Retry-After seconds.
    Returns (response, json_dict); json_dict is {} when the answer is not JSON. Network errors come out as RuntimeError without the key."""
    wait_left = _tx_state["block"] - time.time()
    if wait_left > 0:
        raise RuntimeError(f"rate limited, waiting {int(wait_left) + 1}s")
    q = dict(params or {})
    q["apiKey"] = p["key"]
    with _tx_rate_lock:
        gap = 0.4 - (time.time() - _tx_last_call[0])
        if gap > 0:
            time.sleep(gap)
        _tx_last_call[0] = time.time()
    try:
        r = requests.get(tx_base(p) + path, params=q, timeout=timeout, headers={"Accept": "application/json"})
    except requests.RequestException as exc:
        raise RuntimeError(tx_clean(f"network: {type(exc).__name__}: {exc}", p)) from None
    try:
        d = r.json()
        if not isinstance(d, dict):
            d = {}
    except ValueError:
        d = {}
    if r.status_code == 429:
        try:
            retry = int(float(r.headers.get("Retry-After") or 30))
        except (TypeError, ValueError):
            retry = 30
        _tx_state["block"] = time.time() + max(1, min(retry, 300))
    return r, d


def tx_page(path, p, page):
    """One page of a list endpoint -> (response, json, docs, total_pages). `limit` asks for bigger pages; if the panel refuses it, it is not sent again."""
    params = {"page": page}
    if _tx_state["limit_ok"]:
        params["limit"] = TX_PAGE_SIZE
    r, d = tx_request(path, p, params=params)
    if r.status_code in (400, 422) and _tx_state["limit_ok"]:
        _tx_state["limit_ok"] = False
        r, d = tx_request(path, p, params={"page": page})
    data = d.get("data") if isinstance(d.get("data"), dict) else {}
    docs = data.get("docs")
    docs = [x for x in docs if isinstance(x, dict)] if isinstance(docs, list) else []
    return r, d, docs, tx_int(data.get("pages"))


def tx_text(v):
    """A field value as plain text; a nested object (populated reference) gives its own number / text / name."""
    if v is None:
        return ""
    if isinstance(v, dict):
        for k in ("number", "text", "message", "name", "value"):
            if v.get(k) not in (None, "", {}, []):
                return tx_text(v.get(k))
        return ""
    if isinstance(v, (list, tuple)):
        return ""
    return str(v).strip()


def tx_pick(row, keys):
    """First non-empty value among the candidate field names (exact name first, then case-insensitive)."""
    for k in keys:
        s = tx_text(row.get(k))
        if s:
            return s
    low = {str(k).lower(): v for k, v in row.items()}
    for k in keys:
        s = tx_text(low.get(k.lower()))
        if s:
            return s
    return ""


def tx_ts_ms(v):
    """Seconds, milliseconds or ISO text -> milliseconds; 0 when unknown."""
    s = str(v or "").strip()
    if not s:
        return 0
    try:
        f = float(s)
        return int(f if f > 1e12 else f * 1000)
    except ValueError:
        pass
    for cand in (s, re.sub(r'\.\d+', '', s)):
        try:
            t = datetime.fromisoformat(cand.replace("Z", "+00:00"))
            if t.tzinfo is None:
                t = t.replace(tzinfo=timezone.utc)
            return int(t.timestamp() * 1000)
        except Exception:
            continue
    return 0


def tx_row_ms(row):
    """Time of a record in ms: its time field, else the time inside a Mongo _id (first 4 bytes); 0 when unknown."""
    ms = tx_ts_ms(tx_pick(row, TX_KEYS_TIME))
    if ms:
        return ms
    oid = str(row.get("_id") or "")
    return int(oid[:8], 16) * 1000 if re.fullmatch(r'[0-9a-fA-F]{24}', oid) else 0


def tx_range_info(num, term=""):
    """(range digits, country code, termination) of one number. The code comes from the termination name (..._212_C1_...), else the first 3 digits."""
    num = re.sub(r'\D', '', str(num))
    cc = ""
    for tok in re.split(r'[^0-9A-Za-z]+', str(term or "")):
        if tok.isdigit() and 1 <= len(tok) <= 4 and num.startswith(tok):
            cc = tok
            break
    return num[:5], cc or num[:3], str(term or "")


def tx_all_numbers():
    with tx_lock:
        merged = dict(tx_learned)
        merged.update(tx_pool)
    return merged


def tx_expire():
    """Reservations that ran out move to the 'late' list; old late entries are dropped."""
    now_ms = int(time.time() * 1000)
    with tx_lock:
        for n, v in list(tx_numbers.items()):
            if v[3] < now_ms:
                tx_numbers.pop(n, None)
                tx_late[n] = (v[0], v[1], v[2], now_ms)
                tx_assigned_numbers.pop(n, None)
        for n, v in list(tx_late.items()):
            if now_ms - v[3] > TX_LATE_MS:
                tx_late.pop(n, None)


def tx_refresh_pool(p):
    """Read every page of the numbers list. The first path that answers is remembered. Returns True when a list was read."""
    _tx_state["pool_at"] = time.time()
    last_err = ""
    for path in tx_numbers_paths(p):
        pool, pg, total, failed, r = {}, 1, 1, "", None
        while pg <= min(total, TX_MAX_PAGES):
            r, d, docs, pages = tx_page(path, p, pg)
            if not tx_ok(r, d):
                failed = tx_err(r, d)
                break
            total = max(total, pages)
            if not docs:
                break
            for rec in docs:
                num = re.sub(r'\D', '', tx_text(rec.get("number")))
                if num:
                    pool[num] = tx_range_info(num, rec.get("termination"))
            pg += 1
        if failed:
            last_err = f"{path} -> {failed}"
            if r is not None and r.status_code in (401, 403):
                break          # wrong key: the other paths will not help
            continue
        _tx_state["nums_ok"] = path
        _tx_state["pool_err"] = ""
        with tx_lock:
            tx_pool.clear()
            tx_pool.update(pool)
        return True
    _tx_state["pool_err"] = last_err
    tx_log_error("numbers", last_err)
    return False


def tx_getnum(query, chat_id):
    """Reserve one free number of the pool whose start matches the wanted range (then its first 5 digits, then its country code);
    records the owner for OTP delivery."""
    p = prov("tx")
    if not p["key"]:
        tx_log_error("getnum", "No API key set.")
        return None
    digits = re.sub(r'\D', '', str(query))
    if len(digits) < 3:
        return None
    if not tx_all_numbers() and time.time() - _tx_state["pool_try"] > 20:
        _tx_state["pool_try"] = time.time()
        try:
            tx_refresh_pool(p)
        except Exception as exc:
            tx_log_error("pool", exc)
    pool = tx_all_numbers()
    tx_expire()
    cands = [digits]
    if len(digits) > 5:
        cands.append(digits[:5])
    for code in sorted({v[1] for v in pool.values() if v[1]}, key=len, reverse=True):
        if digits.startswith(code) and code not in cands:
            cands.append(code)
    for cand in cands:
        with tx_lock:
            now_ms = int(time.time() * 1000)
            free = [n for n in pool if n.startswith(cand) and n not in tx_numbers]
            if not free:
                continue
            random.shuffle(free)
            free.sort(key=lambda n: (n in tx_late, tx_given_at.get(n, 0)))   # not recently released, never given / longest ago first
            num = free[0]
            tx_late.pop(num, None)
            tx_assigned_numbers[num] = chat_id
            tx_numbers[num] = (chat_id, cand, now_ms, now_ms + TX_HOLD_MS)
            tx_given_at[num] = now_ms
            return num
    tx_log_error("getnum", f"no free number for range {digits} (pool: {len(pool)})")
    return None


def tx_cancel(num, late=True):
    """The user changed number / the number expired. It goes back to the pool; with late=True an SMS that is
    still on its way is delivered to the last holder for TX_LATE_MS."""
    clean = re.sub(r'\D', '', str(num))
    with tx_lock:
        info = tx_numbers.pop(clean, None)
        if info and late:
            tx_late[clean] = (info[0], info[1], info[2], int(time.time() * 1000))
    tx_assigned_numbers.pop(clean, None)


def tx_note(num, sender, result):
    _tx_recent.append((time.time(), num, sender, result))
    del _tx_recent[:-20]


def tx_fetch_recent(p):
    """Newest SMS records, oldest first -> (rows, error). Works whichever way the panel sorts: when page 1 holds the oldest
    records, the last pages are read as well."""
    path = tx_msg_path(p)
    r, d, docs, pages = tx_page(path, p, 1)
    if not tx_ok(r, d):
        return None, tx_err(r, d)
    rows = list(docs)
    if pages > 1 and len(docs) > 1:
        first_ms, last_ms = tx_row_ms(docs[0]), tx_row_ms(docs[-1])
        if first_ms and last_ms and first_ms < last_ms:
            for pg in (pages, pages - 1):
                if pg > 1:
                    r2, d2, docs2, _ = tx_page(path, p, pg)
                    if tx_ok(r2, d2):
                        rows += docs2
    if any(tx_row_ms(x) for x in rows):
        rows.sort(key=tx_row_ms)
    else:
        rows.reverse()      # no time anywhere: assume the panel lists the newest first
    return rows, ""


def tx_poll_messages(p):
    """Read the newest SMS records. Each SMS is handled once: codes for numbers this bot gave out are delivered; the rest
    feeds traffic + auto range learning. The first poll only remembers what is already there."""
    global recent_traffic
    rows, err = tx_fetch_recent(p)
    if rows is None:
        tx_log_error("messages", err)
        return
    first = not _tx_state["primed"]
    tx_expire()
    now_ms = int(time.time() * 1000)
    new_traffic, learned = False, False
    for row in rows:                                            # oldest first
        num = re.sub(r'\D', '', tx_pick(row, TX_KEYS_NUM))
        if not num:
            continue
        at_ms = tx_row_ms(row)
        msg = tx_pick(row, TX_KEYS_MSG)
        otp_field = tx_pick(row, TX_KEYS_OTP)
        sender = tx_pick(row, TX_KEYS_SND)
        if not msg and otp_field:
            msg = f"Your verification code is {otp_field}"
        eid = f"TX_{str(row.get('_id') or num)}_{at_ms}_{hashlib.md5(msg.encode('utf-8', 'ignore')).hexdigest()[:8]}"
        if eid in _tx_seen:
            continue
        _tx_seen[eid] = time.time()
        rng = num[:5]
        with tx_lock:
            if not tx_pool:          # the numbers list could not be read: learn the numbers from the received SMS instead
                tx_learned[num] = tx_range_info(num)
        if first:
            continue    # old SMS from before the bot looked: never replayed
        if not msg:
            tx_note(num, sender, "skipped: record has no SMS text")
            continue
        info, owners, how = tx_numbers.get(num), tx_assigned_numbers, "delivered"
        if not info and num in tx_late:
            info, how = tx_late[num], "delivered (late, number already released)"
            owners = {num: info[0]}
        # Any number a user holds right now gets its OTP, wherever the number came from (pool, uploaded file, other source).
        holders = find_otp_owners(num, owners if info else {})
        if info or holders:
            if info and at_ms and at_ms < info[2] - 600000:
                tx_note(num, sender, "skipped: SMS is older than the booking")
                continue
            otp = otp_field or extract_otp_code(msg) or "CODE"
            if claim_otp(eid, num, otp, "tx"):
                who = info[0] if info else holders[0]
                logger.info("Teleroutex OTP | %s | %s | user %s | %s", num, sender, who, how)
                deliver_panel_otp(num, otp, msg, sender or "Teleroutex", owners if info else {})
                tx_note(num, sender, f"{how} to {who}")
                if p["auto"]:
                    name = zebra_known_service(sender) or zebra_known_service(msg)
                    if name:
                        _c, iso = get_flag_and_code(num)
                        auto_learn_service("tx", name, iso, (info[1] if info else rng))
                        learned = True
            else:
                tx_note(num, sender, "not sent: duplicate / not an OTP")
        else:
            tx_note(num, sender, "number was not booked by any user")
            if not at_ms or abs(now_ms - at_ms) <= 3 * 3600000:
                app_full_name, _ = get_service_info_html(sender, msg)
                char, iso = get_flag_and_code(rng or num)
                recent_traffic.append({"service": app_full_name, "iso": iso, "flag": char,
                                       "number": f"{rng}XXX", "time": time.time(), "real_range": rng})
                new_traffic = True
                if p["auto"] and rng:
                    name = zebra_known_service(sender) or zebra_known_service(msg)
                    if name:
                        auto_learn_service("tx", name, iso, rng)
                        learned = True
    _tx_state["primed"] = True
    while len(_tx_seen) > 20000:
        _tx_seen.pop(next(iter(_tx_seen)), None)
    if new_traffic:
        recent_traffic = [t for t in recent_traffic if time.time() - t.get("time", 0) <= 3600]
        save_local_db()
    if learned:
        save_db()


def tx_add_pool_services(names):
    """Admin helper: every service name x every country found in the pool becomes a range (the country code) of this panel,
    so users can pick the service and get a number. Returns (services added, countries in the pool)."""
    p = prov("tx")
    if not tx_all_numbers():
        tx_refresh_pool(p)
    seen = {}
    for num, (_rng, cc, _term) in tx_all_numbers().items():
        _c, iso = get_flag_and_code(num)
        seen.setdefault(cc, iso)
    added = 0
    for name in names:
        name = re.sub(r'\s+', ' ', str(name)).strip().upper()
        if not name:
            continue
        for cc, iso in seen.items():
            auto_learn_service("tx", name, iso, cc)
        added += 1
    return added, len(seen)


def tx_debug_text():
    """Admin view: what the API returns right now (the newest record in raw form), and what the bot did with each SMS."""
    p = prov("tx")
    if not p["key"]:
        return "No API key set."
    now_ms = int(time.time() * 1000)
    lines = [f"Panel: {tx_base(p)}",
             f"Numbers URL: {tx_numbers_paths(p)[0]}{' (custom)' if p.get('nums_path') else ''}",
             f"Messages URL: {tx_msg_path(p)}{' (custom)' if p.get('msgs_path') else ''}",
             f"Pool: {len(tx_all_numbers())} | booked now: {len(tx_numbers)} | just released: {len(tx_late)}"]
    if _tx_state["pool_err"]:
        lines.append("Numbers list error: " + _tx_state["pool_err"])
    for n, v in list(tx_numbers.items())[:6]:
        lines.append(f"  booked +{n} -> user {v[0]} ({max(0, now_ms - v[2]) // 60000} min ago)")
    rows, err = tx_fetch_recent(p)
    if rows is None:
        lines.append("messages: " + err)
        return tx_clean("\n".join(lines), p)
    lines.append(f"\nRecords read from the API: {len(rows)}")
    for row in rows[-4:][::-1]:
        num = re.sub(r'\D', '', tx_pick(row, TX_KEYS_NUM))
        at = tx_row_ms(row)
        age = f"{max(0, now_ms - at) // 60000} min ago" if at else "time ?"
        who = ("BOOKED by user " + str(tx_numbers[num][0])) if num in tx_numbers else ("just released" if num in tx_late else "not booked")
        has_text = "yes" if (tx_pick(row, TX_KEYS_MSG) or tx_pick(row, TX_KEYS_OTP)) else "NO"
        lines.append(f"+{num or '?'} | sender: {tx_pick(row, TX_KEYS_SND) or '-'} | {age} | text: {has_text} | {who}")
    if rows:
        lines.append("\nNewest record (raw):\n" + json.dumps(rows[-1], ensure_ascii=False)[:700])
    else:
        lines.append("No SMS records yet. Send a test SMS to one of the numbers, then press this button again.")
    if _tx_recent:
        lines.append("\nWhat the bot did:")
        for t, num, sender, res in _tx_recent[-6:]:
            lines.append(f"{int(time.time() - t)}s ago | +{num} | {sender} | {res}")
    return tx_clean("\n".join(lines), p)


def tx_listener():
    next_poll = 0.0
    while True:
        try:
            p = prov("tx")
            if p["on"] and p["key"]:
                sig = (p["key"], tx_base(p), p.get("nums_path"), p.get("msgs_path"))
                if _tx_state["sig"] != sig:      # first start, or key / URL changed: remember the current SMS, never replay them
                    _tx_state.update(sig=sig, primed=False, pool_at=0.0, nums_ok=None, limit_ok=True)
                    with tx_lock:
                        tx_pool.clear()
                        tx_learned.clear()
                if time.time() - _tx_state["pool_at"] >= TX_POOL_EVERY:
                    tx_refresh_pool(p)
                if time.time() >= next_poll:
                    next_poll = time.time() + (3 if (tx_numbers or tx_late or user_active_sessions) else 8)
                    tx_poll_messages(p)
            else:
                _tx_state["sig"] = None
        except RuntimeError as exc:
            tx_log_error("wait", exc)
        except Exception as exc:
            tx_log_error("listener", f"{type(exc).__name__}: {exc}")
        time.sleep(1)


# ==========================================
# IVAS SMS panel (https://www.ivasms.com/api/v1, key: "Authorization: Bearer sk_live_...")
# Like Teleroutex / TempNumbers this account holds a FIXED set of numbers (no "book a number" call):
#   GET /numbers   -> numbers assigned to the account: {"data": [{"number", "range_name", ...}], "pagination": {...}}
#   GET /messages  -> delivered SMS of those numbers, newest first (no ids: each SMS is told apart by a fingerprint)
# Get Number picks a free number of the pool, reserves it for the user, and the listener delivers the OTP
# (inbox + OTP forward groups + reward) exactly like the other extra panels.
# IVAS allows only 10 requests per minute per account (all endpoints together), so this panel keeps its own
# 9-per-minute budget and also obeys a 429 Retry-After. The API key is never written to a log line or a message.
# ==========================================
IVAS_HOLD_MS = 2 * 3600 * 1000     # a number given to a user stays reserved this long (2 h)
IVAS_LATE_MS = 45 * 60 * 1000      # after release, a late OTP still goes to the last holder for this long
IVAS_POOL_EVERY = 300              # seconds between refreshes of the numbers list
IVAS_NUM_PAGE = 100                # /numbers per_page (max 100)
IVAS_MAX_NUM_PAGES = 30
IVAS_MSG_PAGE = 200                # /messages per_page (max 200)
IVAS_RATE_MAX = 9                  # own limit per 60 s (the account limit is 10)
IVAS_SEEN_KEEP = 3 * 86400         # fingerprints are forgotten after ~3 days
ivas_assigned_numbers = {}   # number -> owner chat_id
ivas_numbers = {}            # number -> (chat_id, range_digits, taken_ms, expires_ms)
ivas_late = {}               # number -> (chat_id, range_digits, taken_ms, released_ms): just released, a late SMS still reaches the user
ivas_pool = {}               # number -> (range digits, country code, range_name) from the numbers list
ivas_given_at = {}           # number -> last time it was given (ms): the least recently used number goes first
ivas_lock = threading.Lock()
_ivas_err_at = {}
_ivas_state = {"sig": None, "primed": False, "pool_at": 0.0, "pool_try": 0.0, "pool_err": "", "block": 0.0}
_ivas_seen = {}              # fingerprint -> time (each SMS is handled once; insertion ordered)
_ivas_recent = []            # last handled SMS for the admin "Last Messages" view: (time, number, sender, result)
_ivas_calls = []             # times of the latest requests (sliding 60 s window)
_ivas_rate_lock = threading.Lock()


def ivas_base(p):
    b = str(p.get("base") or IVAS_BASE).strip().rstrip("/")
    return b if re.match(r'^https?://', b) else "https://" + b


def ivas_clean(text, p=None):
    """Hide the API key (plain or as a Bearer token) in any text that may be logged or shown."""
    out = str(text)
    key = str((p or prov("ivas")).get("key") or "")
    if key:
        out = out.replace(key, "***")
    return re.sub(r'sk_live_[A-Za-z0-9]+', 'sk_live_***', re.sub(r'(?i)(bearer\s+)[^\s\'")]+', r'\1***', out))


def ivas_log_error(tag, info):
    """One log line per tag per minute, so a dead key does not flood the console."""
    if time.time() - _ivas_err_at.get(tag, 0) < 60:
        return
    _ivas_err_at[tag] = time.time()
    logger.error("IVAS %s | %s", tag, ivas_clean(info)[:200])


def ivas_ok(r, d):
    return r.status_code == 200 and isinstance(d, dict) and d.get("success") is True


def ivas_err(r, d):
    code, msg = "", ""
    if isinstance(d, dict):
        e = d.get("error")
        if isinstance(e, dict):
            code, msg = str(e.get("code") or ""), str(e.get("message") or "")
        elif e:
            msg = str(e)
        else:
            msg = str(d.get("message") or "")
    return ivas_clean(f"HTTP {r.status_code} | {code + ': ' if code else ''}{msg[:120] or 'error'}")


def ivas_request(path, p, params=None, timeout=15, wait=False):
    """One GET with the Bearer key. At most IVAS_RATE_MAX calls per minute: when the budget is used up the call either
    waits (wait=True) or raises RuntimeError. A 429 is remembered for Retry-After seconds.
    Returns (response, json_dict); json_dict is {} when the answer is not JSON."""
    while True:
        left = _ivas_state["block"] - time.time()
        if left > 0:
            if not wait:
                raise RuntimeError(f"rate limited, waiting {int(left) + 1}s")
            time.sleep(min(left, 30))
            continue
        with _ivas_rate_lock:
            now = time.time()
            _ivas_calls[:] = [t for t in _ivas_calls if now - t < 60]
            if len(_ivas_calls) < IVAS_RATE_MAX:
                _ivas_calls.append(now)
                break
            gap = 60 - (now - _ivas_calls[0]) + 0.2
        if not wait:
            raise RuntimeError(f"own rate budget used, waiting {int(gap) + 1}s")
        time.sleep(min(max(gap, 0.5), 30))
    try:
        r = requests.get(ivas_base(p) + path, params=params or {}, timeout=timeout,
                         headers={"Authorization": "Bearer " + str(p["key"]), "Accept": "application/json"})
    except requests.RequestException as exc:
        raise RuntimeError(ivas_clean(f"network: {type(exc).__name__}: {exc}", p)) from None
    try:
        d = r.json()
        if not isinstance(d, dict):
            d = {}
    except ValueError:
        d = {}
    if r.status_code == 429:
        retry = 30
        try:
            retry = int(float((d.get("error") or {}).get("retry_after") or r.headers.get("Retry-After") or 30))
        except (TypeError, ValueError, AttributeError):
            pass
        _ivas_state["block"] = time.time() + max(1, min(retry, 300))
    return r, d


def ivas_range_info(num, range_name=""):
    """(range digits, country code, range name) of one number. The code is the dial code of its country."""
    num = re.sub(r'\D', '', str(num))
    info = country_from_number(num)
    return num[:5], (info["code"] if info else num[:3]), str(range_name or "")


def ivas_all_numbers():
    with ivas_lock:
        return dict(ivas_pool)


def ivas_expire():
    """Reservations that ran out move to the 'late' list; old late entries are dropped."""
    now_ms = int(time.time() * 1000)
    with ivas_lock:
        for n, v in list(ivas_numbers.items()):
            if v[3] < now_ms:
                ivas_numbers.pop(n, None)
                ivas_late[n] = (v[0], v[1], v[2], now_ms)
                ivas_assigned_numbers.pop(n, None)
        for n, v in list(ivas_late.items()):
            if now_ms - v[3] > IVAS_LATE_MS:
                ivas_late.pop(n, None)


def ivas_refresh_pool(p):
    """Read every page of /numbers. Returns True when the list was read completely."""
    _ivas_state["pool_at"] = time.time()
    pool, pg, last = {}, 1, 1
    while pg <= min(last, IVAS_MAX_NUM_PAGES):
        r, d = ivas_request("/numbers", p, params={"per_page": IVAS_NUM_PAGE, "page": pg}, wait=True)
        if not ivas_ok(r, d):
            _ivas_state["pool_err"] = ivas_err(r, d)
            ivas_log_error("numbers", _ivas_state["pool_err"])
            return False
        pagination = d.get("pagination") if isinstance(d.get("pagination"), dict) else {}
        try:
            last = max(last, int(pagination.get("last_page") or 1))
        except (TypeError, ValueError):
            pass
        rows = d.get("data") if isinstance(d.get("data"), list) else []
        for rec in rows:
            if isinstance(rec, dict):
                num = re.sub(r'\D', '', str(rec.get("number") or ""))
                if num:
                    pool[num] = ivas_range_info(num, rec.get("range_name"))
        if not rows:
            break
        pg += 1
    _ivas_state["pool_err"] = ""
    with ivas_lock:
        ivas_pool.clear()
        ivas_pool.update(pool)
    return True


def ivas_getnum(query, chat_id):
    """Reserve one free number of the pool whose start matches the wanted range (then its first 5 digits, then its country code);
    records the owner for OTP delivery."""
    p = prov("ivas")
    if not p["key"]:
        ivas_log_error("getnum", "No API key set.")
        return None
    digits = re.sub(r'\D', '', str(query))
    if len(digits) < 3:
        return None
    if not ivas_all_numbers() and time.time() - _ivas_state["pool_try"] > 20:
        _ivas_state["pool_try"] = time.time()
        try:
            ivas_refresh_pool(p)
        except Exception as exc:
            ivas_log_error("pool", exc)
    pool = ivas_all_numbers()
    ivas_expire()
    cands = [digits]
    if len(digits) > 5:
        cands.append(digits[:5])
    for code in sorted({v[1] for v in pool.values() if v[1]}, key=len, reverse=True):
        if digits.startswith(code) and code not in cands:
            cands.append(code)
    for cand in cands:
        with ivas_lock:
            now_ms = int(time.time() * 1000)
            free = [n for n in pool if n.startswith(cand) and n not in ivas_numbers]
            if not free:
                continue
            random.shuffle(free)
            free.sort(key=lambda n: (n in ivas_late, ivas_given_at.get(n, 0)))   # not recently released, never given / longest ago first
            num = free[0]
            ivas_late.pop(num, None)
            ivas_assigned_numbers[num] = chat_id
            ivas_numbers[num] = (chat_id, cand, now_ms, now_ms + IVAS_HOLD_MS)
            ivas_given_at[num] = now_ms
            return num
    ivas_log_error("getnum", f"no free number for range {digits} (pool: {len(pool)})")
    return None


def ivas_cancel(num, late=True):
    """The user changed number / the number expired. It goes back to the pool; with late=True an SMS that is
    still on its way is delivered to the last holder for IVAS_LATE_MS."""
    clean = re.sub(r'\D', '', str(num))
    with ivas_lock:
        info = ivas_numbers.pop(clean, None)
        if info and late:
            ivas_late[clean] = (info[0], info[1], info[2], int(time.time() * 1000))
    ivas_assigned_numbers.pop(clean, None)


def ivas_note(num, sender, result):
    _ivas_recent.append((time.time(), num, sender, result))
    del _ivas_recent[:-20]


def ivas_fp(row):
    """Fingerprint of one SMS (the API gives no id): md5(received_at + number + source + message)."""
    raw = f"{row.get('received_at', '')}{row.get('number', '')}{row.get('source', '')}{row.get('message', '')}"
    return hashlib.md5(raw.encode("utf-8", "ignore")).hexdigest()


def ivas_fetch_recent(p):
    """Yesterday + today (UTC) so nothing is lost around midnight -> (rows oldest first, error).
    Page 2.. is read only when page 1 holds nothing seen before (a burst bigger than one page)."""
    today = datetime.now(timezone.utc).date()
    base = {"per_page": IVAS_MSG_PAGE, "start_date": (today - timedelta(days=1)).isoformat(), "end_date": today.isoformat()}
    pages, pg, last = [], 1, 1
    while pg <= min(last, 4):
        r, d = ivas_request("/messages", p, params=dict(base, page=pg))
        if not ivas_ok(r, d):
            return None, ivas_err(r, d)
        rows = [x for x in (d.get("data") if isinstance(d.get("data"), list) else []) if isinstance(x, dict)]
        pages.append(rows)
        pagination = d.get("pagination") if isinstance(d.get("pagination"), dict) else {}
        try:
            last = max(last, int(pagination.get("last_page") or 1))
        except (TypeError, ValueError):
            pass
        if not _ivas_state["primed"] or not rows or any(ivas_fp(x) in _ivas_seen for x in rows):
            break
        pg += 1
    allrows = [x for rows in pages for x in rows]
    allrows.reverse()          # the API gives the newest first: process the oldest first
    return allrows, ""


def ivas_poll_messages(p):
    """Read the newest SMS. Each SMS is handled once: codes for numbers this bot gave out are delivered; the rest
    feeds traffic + auto range learning. The first poll only remembers what is already there."""
    global recent_traffic
    rows, err = ivas_fetch_recent(p)
    if rows is None:
        ivas_log_error("messages", err)
        return
    first = not _ivas_state["primed"]
    ivas_expire()
    now_ms = int(time.time() * 1000)
    new_traffic, learned = False, False
    for row in rows:                                            # oldest first
        num = re.sub(r'\D', '', str(row.get("number") or ""))
        if not num:
            continue
        eid = "IVAS_" + ivas_fp(row)
        if eid in _ivas_seen:
            continue
        _ivas_seen[eid] = time.time()
        if first:
            continue    # old SMS from before the bot looked: never replayed
        at_ms = tx_ts_ms(row.get("received_at"))
        msg = str(row.get("message") or "").strip()
        sender = str(row.get("source") or "").strip()
        rng = num[:5]
        if not msg:
            ivas_note(num, sender, "skipped: record has no SMS text")
            continue
        info, owners, how = ivas_numbers.get(num), ivas_assigned_numbers, "delivered"
        if not info and num in ivas_late:
            info, how = ivas_late[num], "delivered (late, number already released)"
            owners = {num: info[0]}
        # Any number a user holds right now gets its OTP, wherever the number came from.
        holders = find_otp_owners(num, owners if info else {})
        if info or holders:
            if info and at_ms and at_ms < info[2] - 600000:
                ivas_note(num, sender, "skipped: SMS is older than the booking")
                continue
            otp = extract_otp_code(msg) or "CODE"
            if claim_otp(eid, num, otp, "ivas"):
                who = info[0] if info else holders[0]
                logger.info("IVAS OTP | %s | %s | user %s | %s", num, sender, who, how)
                deliver_panel_otp(num, otp, msg, sender or "IVAS", owners if info else {})
                ivas_note(num, sender, f"{how} to {who}")
                if p["auto"]:
                    name = zebra_known_service(sender) or zebra_known_service(msg)
                    if name:
                        _c, iso = get_flag_and_code(num)
                        auto_learn_service("ivas", name, iso, (info[1] if info else rng))
                        learned = True
            else:
                ivas_note(num, sender, "not sent: duplicate / not an OTP")
        else:
            ivas_note(num, sender, "number was not booked by any user")
            if not at_ms or abs(now_ms - at_ms) <= 3 * 3600000:
                app_full_name, _ = get_service_info_html(sender, msg)
                char, iso = get_flag_and_code(rng or num)
                recent_traffic.append({"service": app_full_name, "iso": iso, "flag": char,
                                       "number": f"{rng}XXX", "time": time.time(), "real_range": rng})
                new_traffic = True
                if p["auto"] and rng:
                    name = zebra_known_service(sender) or zebra_known_service(msg)
                    if name:
                        auto_learn_service("ivas", name, iso, rng)
                        learned = True
    _ivas_state["primed"] = True
    cutoff = time.time() - IVAS_SEEN_KEEP
    while _ivas_seen and (len(_ivas_seen) > 20000 or next(iter(_ivas_seen.values())) < cutoff):
        _ivas_seen.pop(next(iter(_ivas_seen)), None)
    if new_traffic:
        recent_traffic = [t for t in recent_traffic if time.time() - t.get("time", 0) <= 3600]
        save_local_db()
    if learned:
        save_db()


def ivas_add_pool_services(names):
    """Admin helper: every service name x every country found in the pool becomes a range (the country code) of this panel,
    so users can pick the service and get a number. Returns (services added, countries in the pool)."""
    p = prov("ivas")
    if not ivas_all_numbers():
        ivas_refresh_pool(p)
    seen = {}
    for num, (_rng, cc, _name) in ivas_all_numbers().items():
        _c, iso = get_flag_and_code(num)
        seen.setdefault(cc, iso)
    added = 0
    for name in names:
        name = re.sub(r'\s+', ' ', str(name)).strip().upper()
        if not name:
            continue
        for cc, iso in seen.items():
            auto_learn_service("ivas", name, iso, cc)
        added += 1
    return added, len(seen)


def ivas_debug_text():
    """Admin view: the newest record the API returns right now (raw), and what the bot did with each SMS."""
    p = prov("ivas")
    if not p["key"]:
        return "No API key set."
    now_ms = int(time.time() * 1000)
    used = len([t for t in _ivas_calls if time.time() - t < 60])
    lines = [f"Panel: {ivas_base(p)}",
             f"Requests used in the last minute: {used}/{IVAS_RATE_MAX} (account limit 10)",
             f"Pool: {len(ivas_all_numbers())} | booked now: {len(ivas_numbers)} | just released: {len(ivas_late)}"]
    if _ivas_state["pool_err"]:
        lines.append("Numbers list error: " + _ivas_state["pool_err"])
    for n, v in list(ivas_numbers.items())[:6]:
        lines.append(f"  booked +{n} -> user {v[0]} ({max(0, now_ms - v[2]) // 60000} min ago)")
    rows, err = ivas_fetch_recent(p)
    if rows is None:
        lines.append("messages: " + err)
        return ivas_clean("\n".join(lines), p)
    lines.append(f"\nRecords read from the API (yesterday + today): {len(rows)}")
    for row in rows[-4:][::-1]:
        num = re.sub(r'\D', '', str(row.get("number") or ""))
        at = tx_ts_ms(row.get("received_at"))
        age = f"{max(0, now_ms - at) // 60000} min ago" if at else "time ?"
        who = ("BOOKED by user " + str(ivas_numbers[num][0])) if num in ivas_numbers else ("just released" if num in ivas_late else "not booked")
        lines.append(f"+{num or '?'} | sender: {row.get('source') or '-'} | {age} | {who}")
    if rows:
        lines.append("\nNewest record (raw):\n" + json.dumps(rows[-1], ensure_ascii=False)[:700])
    else:
        lines.append("No SMS records yet. Send a test SMS to one of the numbers, then press this button again.")
    if _ivas_recent:
        lines.append("\nWhat the bot did:")
        for t, num, sender, res in _ivas_recent[-6:]:
            lines.append(f"{int(time.time() - t)}s ago | +{num} | {sender} | {res}")
    return ivas_clean("\n".join(lines), p)


def ivas_listener():
    next_poll = 0.0
    while True:
        try:
            p = prov("ivas")
            if p["on"] and p["key"]:
                sig = (p["key"], ivas_base(p))
                if _ivas_state["sig"] != sig:      # first start, or key changed: remember the current SMS, never replay them
                    _ivas_state.update(sig=sig, primed=False, pool_at=0.0)
                    with ivas_lock:
                        ivas_pool.clear()
                if time.time() - _ivas_state["pool_at"] >= IVAS_POOL_EVERY:
                    ivas_refresh_pool(p)
                if time.time() >= next_poll:
                    # 10 s while somebody waits for a code (6 calls/min), 30 s otherwise; the 10/min account limit stays safe
                    next_poll = time.time() + (10 if (ivas_numbers or ivas_late or user_active_sessions) else 30)
                    ivas_poll_messages(p)
            else:
                _ivas_state["sig"] = None
        except RuntimeError as exc:
            ivas_log_error("wait", exc)
        except Exception as exc:
            ivas_log_error("listener", f"{type(exc).__name__}: {exc}")
        time.sleep(1)


# ==========================================
# UniSMS panel (https://unisms.cc/crapi/viewstats?token=...&records=200)
# This API only READS the inbound SMS of the account's numbers: there is no "numbers list" and no "book a number" call.
# So the pool of numbers is learned from the SMS records (every number that ever received an SMS) and kept in uni_pool.json.
# Get Number reserves free pool numbers for the user; the listener delivers the OTP
# (inbox + OTP forward groups + reward) exactly like the other extra panels.
# The panel allows ONE call per 5 seconds per IP address (every token used from that IP shares it), so this panel keeps its
# own 5.5 s gap and obeys "retry_after". The token is never written to a log line or a Telegram message.
# ==========================================
UNI_PATH = "/crapi/viewstats"
UNI_HOLD_MS = 2 * 3600 * 1000      # a number given to a user stays reserved this long (2 h)
UNI_LATE_MS = 45 * 60 * 1000       # after release, a late OTP still goes to the last holder for this long
UNI_GAP = 5.5                      # seconds between two API calls (the panel limit is 5 s per IP)
UNI_RECORDS = 200                  # records asked per call (the panel maximum)
UNI_POOL_MAX = 50000
UNI_POOL_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "uni_pool.json")
uni_assigned_numbers = {}   # number -> owner chat_id
uni_numbers = {}            # number -> (chat_id, range_digits, taken_ms, expires_ms)
uni_late = {}               # number -> (chat_id, range_digits, taken_ms, released_ms): just released, a late SMS still reaches the user
uni_pool = {}               # number -> (range digits, country code, "") learned from the SMS records
uni_svc = {}                # number -> set of service names (UPPER) it has received an SMS from
uni_given_at = {}           # number -> last time it was given (ms): the least recently used number goes first
uni_lock = threading.Lock()
_uni_err_at = {}
_uni_state = {"sig": None, "primed": False, "block": 0.0, "pool_saved": 0.0, "pool_dirty": False, "last_err": ""}
_uni_seen = {}              # event id -> time (each SMS is handled once; insertion ordered)
_uni_recent = []            # last handled SMS for the admin "Last Messages" view: (time, number, sender, result)
_uni_rate_lock = threading.Lock()
_uni_last_call = [0.0]


def uni_base(p):
    b = str(p.get("base") or UNI_BASE).strip().rstrip("/")
    return b if re.match(r'^https?://', b) else "https://" + b


def uni_clean(text, p=None):
    """Hide the token (plain, URL-encoded, or as token=...) in any text that may be logged or shown."""
    out = str(text)
    key = str((p or prov("uni")).get("key") or "")
    for k in {key, _tx_quote(key, safe=""), _tx_quote(key)}:
        if k:
            out = out.replace(k, "***")
    return re.sub(r'(?i)(token=)[^&\s\'")]+', r'\1***', out)


def uni_log_error(tag, info):
    """One log line per tag per minute, so a dead token does not flood the console."""
    _uni_state["last_err"] = uni_clean(info)[:200]
    if time.time() - _uni_err_at.get(tag, 0) < 60:
        return
    _uni_err_at[tag] = time.time()
    logger.error("UniSMS %s | %s", tag, uni_clean(info)[:200])


def uni_ok(r, d):
    return r.status_code == 200 and isinstance(d, dict) and str(d.get("status", "")).lower() == "success"


def uni_err(r, d):
    msg = ""
    if isinstance(d, dict):
        msg = d.get("message") or d.get("error") or ""
        if isinstance(msg, (dict, list)):
            msg = json.dumps(msg, ensure_ascii=False)
    return uni_clean(f"HTTP {r.status_code} | {str(msg)[:120] or 'error'}")


def uni_request(p, records=UNI_RECORDS):
    """One GET of viewstats. Calls are spaced UNI_GAP seconds apart and a 'Too many requests' answer is remembered for
    retry_after seconds. Returns (response, json_dict); network errors come out as RuntimeError without the token."""
    wait_left = _uni_state["block"] - time.time()
    if wait_left > 0:
        raise RuntimeError(f"rate limited, waiting {int(wait_left) + 1}s")
    with _uni_rate_lock:
        gap = UNI_GAP - (time.time() - _uni_last_call[0])
        if gap > 0:
            time.sleep(gap)
        _uni_last_call[0] = time.time()
    try:
        r = requests.get(uni_base(p) + UNI_PATH, params={"token": p["key"], "records": max(1, min(int(records), 200))},
                         timeout=20, headers={"Accept": "application/json"})
    except requests.RequestException as exc:
        raise RuntimeError(uni_clean(f"network: {type(exc).__name__}: {exc}", p)) from None
    try:
        d = r.json()
        if not isinstance(d, dict):
            d = {}
    except ValueError:
        d = {}
    msg = str(d.get("message") or "")
    if r.status_code == 429 or "too many" in msg.lower() or d.get("retry_after"):
        try:
            retry = int(float(d.get("retry_after") or r.headers.get("Retry-After") or 0))
        except (TypeError, ValueError):
            retry = 0
        _uni_state["block"] = time.time() + max(1, min(retry or 6, 120)) + 1
    return r, d


def uni_fetch_recent(p, records=UNI_RECORDS):
    """SMS records, oldest first -> (rows, error)."""
    r, d = uni_request(p, records)
    if not uni_ok(r, d):
        return None, uni_err(r, d)
    data = d.get("data")
    rows = [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []
    if any(str(x.get("dt") or "") for x in rows):
        rows.sort(key=lambda x: str(x.get("dt") or ""))     # "YYYY-MM-DD HH:MM:SS" sorts as text
    else:
        rows.reverse()      # no time anywhere: assume the panel lists the newest first
    return rows, ""


def uni_range_info(num):
    """(range digits, country dial code, '') of one number."""
    num = re.sub(r'\D', '', str(num))
    c = country_from_number(num)
    return num[:5], (c["code"] if c else num[:3]), ""


def uni_label_for(num, cache):
    """Country name of a number, in the same form the learned services use (auto_learn_service). Cached per 4-digit prefix."""
    key = num[:4]
    lab = cache.get(key)
    if lab is None:
        _c, iso = get_flag_and_code(num)
        lab = cache[key] = (get_flag_info_html(iso, return_full_name=True).title() if iso else "Unknown")
    return lab


def uni_key_tag(p=None):
    return hashlib.md5(str((p or prov("uni")).get("key") or "").encode("utf-8")).hexdigest()[:12]


def uni_load_pool():
    """Numbers learned earlier (uni_pool.json). Ignored when the file belongs to another token."""
    try:
        with open(UNI_POOL_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or data.get("key") != uni_key_tag():
            return
        with uni_lock:
            for n, svcs in (data.get("numbers") or {}).items():
                n = re.sub(r'\D', '', str(n))
                if n:
                    uni_pool[n] = uni_range_info(n)
                    if isinstance(svcs, list) and svcs:
                        uni_svc[n] = {str(s).upper() for s in svcs}
        logger.info("UniSMS pool loaded | numbers: %s", len(uni_pool))
    except FileNotFoundError:
        pass
    except Exception as exc:
        logger.error("UniSMS pool load failed | %s", type(exc).__name__)


def uni_save_pool():
    try:
        with uni_lock:
            numbers = {n: sorted(uni_svc.get(n, ()))[:8] for n in uni_pool}
        tmp = UNI_POOL_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"key": uni_key_tag(), "numbers": numbers}, f)
        os.replace(tmp, UNI_POOL_FILE)
        _uni_state["pool_saved"], _uni_state["pool_dirty"] = time.time(), False
    except Exception as exc:
        logger.error("UniSMS pool save failed | %s", type(exc).__name__)


def uni_learn(num, service=""):
    """Remember a number of the account (and the service it received an SMS from)."""
    changed = False
    with uni_lock:
        if num not in uni_pool:
            uni_pool[num] = uni_range_info(num)
            changed = True
            while len(uni_pool) > UNI_POOL_MAX:
                old = next((n for n in uni_pool if n not in uni_numbers), None)
                if old is None:
                    break
                uni_pool.pop(old, None)
                uni_svc.pop(old, None)
        if service:
            s = uni_svc.setdefault(num, set())
            if service not in s and len(s) < 8:
                s.add(service)
                changed = True
    if changed:
        _uni_state["pool_dirty"] = True


def uni_all_numbers():
    with uni_lock:
        return dict(uni_pool)


def uni_expire():
    """Reservations that ran out move to the 'late' list; old late entries are dropped."""
    now_ms = int(time.time() * 1000)
    with uni_lock:
        for n, v in list(uni_numbers.items()):
            if v[3] < now_ms:
                uni_numbers.pop(n, None)
                uni_late[n] = (v[0], v[1], v[2], now_ms)
                uni_assigned_numbers.pop(n, None)
        for n, v in list(uni_late.items()):
            if now_ms - v[3] > UNI_LATE_MS:
                uni_late.pop(n, None)


def uni_getnum(query, chat_id):
    """Reserve one free number of the pool whose start matches the wanted range (then its first 5 digits, then its country code);
    records the owner for OTP delivery."""
    p = prov("uni")
    if not p["key"]:
        uni_log_error("getnum", "No API token set.")
        return None
    digits = re.sub(r'\D', '', str(query))
    if len(digits) < 3:
        return None
    pool = uni_all_numbers()
    uni_expire()
    cands = [digits]
    if len(digits) > 5:
        cands.append(digits[:5])
    for code in sorted({v[1] for v in pool.values() if v[1]}, key=len, reverse=True):
        if digits.startswith(code) and code not in cands:
            cands.append(code)
    for cand in cands:
        with uni_lock:
            now_ms = int(time.time() * 1000)
            free = [n for n in pool if n.startswith(cand) and n not in uni_numbers]
            if not free:
                continue
            random.shuffle(free)
            free.sort(key=lambda n: (n in uni_late, uni_given_at.get(n, 0)))   # not recently released, never given / longest ago first
            num = free[0]
            uni_late.pop(num, None)
            uni_assigned_numbers[num] = chat_id
            uni_numbers[num] = (chat_id, cand, now_ms, now_ms + UNI_HOLD_MS)
            uni_given_at[num] = now_ms
            return num
    uni_log_error("getnum", f"no free number for range {digits} (pool: {len(pool)})")
    return None


def uni_cancel(num, late=True):
    """The user changed number / the number expired. It goes back to the pool; with late=True an SMS that is
    still on its way is delivered to the last holder for UNI_LATE_MS."""
    clean = re.sub(r'\D', '', str(num))
    with uni_lock:
        info = uni_numbers.pop(clean, None)
        if info and late:
            uni_late[clean] = (info[0], info[1], info[2], int(time.time() * 1000))
    uni_assigned_numbers.pop(clean, None)


def uni_note(num, sender, result):
    _uni_recent.append((time.time(), num, sender, result))
    del _uni_recent[:-20]


def uni_poll_messages(p):
    """Read the newest SMS records. Each SMS is handled once: codes for numbers this bot gave out are delivered; the rest
    feeds traffic + auto service learning. Every number seen is added to the pool. The first poll only remembers what is already there."""
    global recent_traffic
    rows, err = uni_fetch_recent(p)
    if rows is None:
        uni_log_error("messages", err)
        return
    first = not _uni_state["primed"]
    uni_expire()
    new_traffic, learned = False, False
    for row in rows:                                            # oldest first
        num = re.sub(r'\D', '', str(row.get("num") or ""))
        if not num:
            continue
        msg = str(row.get("message") or "").strip()
        sender = str(row.get("cli") or "").strip()
        svc_name = zebra_known_service(sender) or zebra_known_service(msg) or ""
        uni_learn(num, svc_name.upper())
        eid = f"UNI_{num}_{row.get('dt') or ''}_{hashlib.md5(msg.encode('utf-8', 'ignore')).hexdigest()[:10]}"
        if eid in _uni_seen:
            continue
        _uni_seen[eid] = time.time()
        if first:
            continue    # old SMS from before the bot looked: never replayed
        if not msg:
            uni_note(num, sender, "skipped: record has no SMS text")
            continue
        rng = num[:5]
        info, owners, how = uni_numbers.get(num), uni_assigned_numbers, "delivered"
        if not info and num in uni_late:
            info, how = uni_late[num], "delivered (late, number already released)"
            owners = {num: info[0]}
        # Any number a user holds right now gets its OTP, wherever the number came from (pool, uploaded file, other source).
        holders = find_otp_owners(num, owners if info else {})
        if info or holders:
            otp = extract_otp_code(msg) or "CODE"
            if claim_otp(eid, num, otp, "uni"):
                who = info[0] if info else holders[0]
                logger.info("UniSMS OTP | %s | %s | user %s | %s", num, sender, who, how)
                deliver_panel_otp(num, otp, msg, sender or "UniSMS", owners if info else {})
                uni_note(num, sender, f"{how} to {who}")
                if p["auto"] and svc_name:
                    _c, iso = get_flag_and_code(num)
                    auto_learn_service("uni", svc_name, iso, (info[1] if info else rng))
                    learned = True
            else:
                uni_note(num, sender, "not sent: duplicate / not an OTP")
        else:
            uni_note(num, sender, "number was not booked by any user")
            app_full_name, _ = get_service_info_html(sender, msg)
            char, iso = get_flag_and_code(rng or num)
            recent_traffic.append({"service": app_full_name, "iso": iso, "flag": char,
                                   "number": f"{rng}XXX", "time": time.time(), "real_range": rng})
            new_traffic = True
            if p["auto"] and rng and svc_name:
                auto_learn_service("uni", svc_name, iso, rng)
                learned = True
    _uni_state["primed"] = True
    while len(_uni_seen) > 20000:
        _uni_seen.pop(next(iter(_uni_seen)), None)
    if new_traffic:
        recent_traffic = [t for t in recent_traffic if time.time() - t.get("time", 0) <= 3600]
        save_local_db()
    if learned:
        save_db()
    if _uni_state["pool_dirty"] and time.time() - _uni_state["pool_saved"] > 20:
        uni_save_pool()


def uni_add_pool_services(names):
    """Admin helper: every service name x every country found in the pool becomes a range (the country code) of this panel,
    so users can pick the service and get a number. Returns (services added, countries in the pool)."""
    p = prov("uni")
    if not uni_all_numbers():
        uni_poll_messages(p)
    seen = {}
    for num, (_rng, cc, _term) in uni_all_numbers().items():
        _c, iso = get_flag_and_code(num)
        seen.setdefault(cc, iso)
    added = 0
    for name in names:
        name = re.sub(r'\s+', ' ', str(name)).strip().upper()
        if not name:
            continue
        for cc, iso in seen.items():
            auto_learn_service("uni", name, iso, cc)
        added += 1
    return added, len(seen)


def uni_debug_text():
    """Admin view: what the API returns right now (the newest record in raw form), and what the bot did with each SMS."""
    p = prov("uni")
    if not p["key"]:
        return "No API token set."
    now = time.time()
    lines = [f"Panel: {uni_base(p)}{UNI_PATH}",
             f"Pool: {len(uni_all_numbers())} | reserved now: {len(uni_numbers)} | just released: {len(uni_late)}"]
    if _uni_state["last_err"]:
        lines.append("Last error: " + _uni_state["last_err"])
    for n, v in list(uni_numbers.items())[:6]:
        lines.append(f"  reserved +{n} -> user {v[0]} ({max(0, int(now * 1000) - v[2]) // 60000} min ago)")
    rows, err = uni_fetch_recent(p, 10)
    if rows is None:
        lines.append("messages: " + err)
        return uni_clean("\n".join(lines), p)
    lines.append(f"\nRecords read from the API: {len(rows)}")
    for row in rows[-4:][::-1]:
        num = re.sub(r'\D', '', str(row.get("num") or ""))
        who = ("RESERVED by user " + str(uni_numbers[num][0])) if num in uni_numbers else ("just released" if num in uni_late else "free")
        lines.append(f"+{num or '?'} | sender: {row.get('cli') or '-'} | {row.get('dt') or 'time ?'} | text: {'yes' if row.get('message') else 'NO'} | {who}")
    if rows:
        lines.append("\nNewest record (raw):\n" + json.dumps(rows[-1], ensure_ascii=False)[:700])
    else:
        lines.append("No SMS records yet. Send a test SMS to one of the numbers, then press this button again.")
    if _uni_recent:
        lines.append("\nWhat the bot did:")
        for t, num, sender, res in _uni_recent[-6:]:
            lines.append(f"{int(now - t)}s ago | +{num} | {sender} | {res}")
    return uni_clean("\n".join(lines), p)


def uni_listener():
    next_poll = 0.0
    while True:
        try:
            p = prov("uni")
            if p["on"] and p["key"]:
                sig = (p["key"], uni_base(p))
                if _uni_state["sig"] != sig:      # first start, or token / URL changed: remember the current SMS, never replay them
                    if _uni_state["sig"] is not None and _uni_state["sig"][0] != p["key"]:
                        with uni_lock:                 # another token = another account: its numbers are not ours
                            uni_pool.clear()
                            uni_svc.clear()
                        uni_save_pool()
                    _uni_state.update(sig=sig, primed=False, block=0.0)
                if time.time() >= next_poll:
                    # every ~6 s while somebody holds a number or waits for one, every 15 s otherwise (panel limit: 1 call / 5 s per IP)
                    next_poll = time.time() + (6 if (uni_numbers or uni_late or user_active_sessions) else 15)
                    uni_poll_messages(p)
            else:
                _uni_state["sig"] = None
        except RuntimeError as exc:
            uni_log_error("wait", exc)
        except Exception as exc:
            uni_log_error("listener", f"{type(exc).__name__}: {exc}")
        time.sleep(1)


uni_load_pool()


# ==========================================
# Nexor SMS panel (https://nexor-iprn.com/api - client_key query parameter or "Authorization: Bearer <key>")
# GET /sms/numbers -> every number of the account with its range (one response, 30 requests a minute; ?cli=facebook filters ranges by sender)
# GET /sms/message?number= -> newest SMS of the last 10 minutes of one number (404 = nothing yet)
# The numbers are already allocated to the account, so this panel works as a pool: Get Number reserves a free number of the wanted range.
# ==========================================
NEX_HOLD_MS = 2 * 3600 * 1000      # a number given to a user stays reserved this long (2 h)
NEX_LATE_MS = 45 * 60 * 1000       # after release, a late OTP still goes to the last holder for this long
NEX_POOL_EVERY = 600               # seconds between two full pool refreshes
NEX_SVC_EVERY = 1800               # seconds between two service discoveries (cli filter)
NEX_NUM_GAP = 2.4                  # seconds between two /sms/numbers calls (limit: 30 a minute)
NEX_MSG_GAP = 0.3                  # seconds between two /sms/message calls
NEX_CLIS = ("whatsapp", "facebook", "telegram", "instagram", "tiktok", "google", "twitter", "snapchat", "imo", "discord",
            "viber", "microsoft", "amazon", "paypal", "uber", "netflix", "linkedin", "apple", "line", "wechat")
nex_assigned_numbers = {}   # number -> owner chat_id
nex_numbers = {}            # number -> (chat_id, range_digits, taken_ms, expires_ms)
nex_late = {}               # number -> (chat_id, range_digits, taken_ms, released_ms): just released, a late SMS still reaches the user
nex_pool = {}               # number -> (range digits, country code, range name)
nex_ranges = {}             # range name -> range digits
nex_given_at = {}           # number -> last time it was given (ms): the least recently used number goes first
nex_lock = threading.Lock()
_nex_err_at = {}
_nex_state = {"sig": None, "force": True, "block": 0.0, "last_err": "", "pool_err": "", "pool_at": 0.0, "pool_try": 0.0, "svc_at": 0.0}
_nex_seen = {}              # event id -> time (each SMS is handled once; insertion ordered)
_nex_recent = []            # last handled SMS for the admin "Last Messages" view: (time, number, sender, result)
_nex_polled = {}            # number -> last time its SMS was read
_nex_rate_lock = threading.Lock()
_nex_last_call = {}


def nex_base(p):
    b = str(p.get("base") or NEX_BASE).strip().rstrip("/")
    if not b.lower().startswith("http"):
        b = "https://" + b
    return b


def nex_clean(text, p=None):
    out = str(text)
    key = str((p or prov("nex")).get("key") or "")
    if key:
        out = out.replace(key, "***")
    return out


def nex_log_error(tag, info):
    _nex_state["last_err"] = nex_clean(info)[:200]
    if time.time() - _nex_err_at.get(tag, 0) < 60:
        return
    _nex_err_at[tag] = time.time()
    logger.error("Nexor SMS %s | %s", tag, nex_clean(info)[:200])


def nex_request(p, path, params=None, timeout=20, gap=0.0):
    """One GET (Bearer header, so the key never shows in a URL). Calls to the same path are spaced `gap` seconds apart and a 429 is
    remembered for Retry-After seconds. Returns (response, json_dict); json_dict is {} when the answer is not a JSON object."""
    wait_left = _nex_state["block"] - time.time()
    if wait_left > 0:
        raise RuntimeError(f"rate limit, retry in {int(wait_left) + 1}s")
    with _nex_rate_lock:
        wait = gap - (time.time() - _nex_last_call.get(path, 0.0))
        if wait > 0:
            time.sleep(wait)
        _nex_last_call[path] = time.time()
    try:
        r = requests.get(nex_base(p) + path, params=params or {}, timeout=timeout,
                         headers={"Authorization": "Bearer " + str(p.get("key") or ""), "Accept": "application/json"})
    except requests.RequestException as exc:
        raise RuntimeError(nex_clean(f"network: {type(exc).__name__}", p)) from None
    try:
        d = r.json()
        if not isinstance(d, dict):
            d = {}
    except ValueError:
        d = {}
    if r.status_code == 429:
        try:
            retry = int(float(r.headers.get("Retry-After") or 10))
        except (TypeError, ValueError):
            retry = 10
        _nex_state["block"] = time.time() + max(1, min(retry, 120))
    return r, d


def nex_err(r, d):
    msg = d.get("error") or d.get("message") or ""
    if not msg:
        msg = {401: "Invalid client_key", 403: "forbidden", 429: "rate limit"}.get(r.status_code, "")
    if not msg and not d:
        msg = (r.text or "")[:80].replace("\n", " ")
    return nex_clean(f"HTTP {r.status_code} | {msg or 'error'}")


def nex_fetch(p, cli=""):
    """All numbers of the account (optionally only the ranges where `cli` arrives). Returns (rows, error)."""
    r, d = nex_request(p, "/sms/numbers", {"cli": cli} if cli else None, timeout=45, gap=NEX_NUM_GAP)
    if r.status_code != 200:
        return None, nex_err(r, d)
    rows = d.get("data")
    return (rows if isinstance(rows, list) else []), ""


def nex_build(rows):
    """rows -> (pool, ranges). A range is identified by the digits all its numbers start with."""
    groups = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        num = re.sub(r'\D', '', str(row.get("number") or ""))
        if len(num) >= 6:
            groups.setdefault(str(row.get("range") or "").strip(), []).append(num)
    pool, ranges = {}, {}
    for name, nums in groups.items():
        pre = os.path.commonprefix(nums)
        c = country_from_number(nums[0])
        cc = c["code"] if c else nums[0][:3]
        digits = pre[:8] if len(pre) >= 3 else nums[0][:5]
        ranges[name] = digits
        for n in nums:
            pool[n] = (digits, cc, name)
    return pool, ranges


def nex_apply_pool(rows):
    pool, ranges = nex_build(rows)
    with nex_lock:
        nex_pool.clear()
        nex_pool.update(pool)
        nex_ranges.clear()
        nex_ranges.update(ranges)
    return len(pool), len(ranges)


def nex_all_numbers():
    with nex_lock:
        return dict(nex_pool)


def nex_refresh_pool(p):
    _nex_state["pool_try"] = time.time()
    try:
        rows, err = nex_fetch(p)
    except RuntimeError as exc:
        nex_log_error("numbers", exc)
        _nex_state["pool_err"] = nex_clean(exc)
        return False
    if rows is None:
        _nex_state["pool_err"] = err
        nex_log_error("numbers", err)
        return False
    n, rg = nex_apply_pool(rows)
    _nex_state.update(pool_at=time.time(), pool_err="", force=False)
    logger.info("Nexor SMS pool loaded | numbers: %s | ranges: %s", n, rg)
    return True


def nex_discover(p):
    """Every sender in NEX_CLIS: the ranges where it arrives become service -> country -> range of this panel."""
    _nex_state["svc_at"] = time.time()
    learned = False
    for cli in NEX_CLIS:
        if not (prov("nex")["on"] and prov("nex")["key"]):
            return
        try:
            rows, err = nex_fetch(p, cli)
        except RuntimeError as exc:
            nex_log_error("discover", exc)
            return
        if rows is None:
            nex_log_error("discover", err)
            return
        name = zebra_known_service(cli) or cli.upper()
        seen = set()
        for row in rows:
            rng = str((row or {}).get("range") or "").strip() if isinstance(row, dict) else ""
            digits = nex_ranges.get(rng)
            if not digits or digits in seen:
                continue
            seen.add(digits)
            _c, iso = get_flag_and_code(digits)
            auto_learn_service("nex", name, iso, digits)
            learned = True
    if learned:
        save_db()


def nex_expire():
    now_ms = int(time.time() * 1000)
    with nex_lock:
        for n, v in list(nex_numbers.items()):
            if v[3] < now_ms:
                nex_numbers.pop(n, None)
                nex_late[n] = (v[0], v[1], v[2], now_ms)
                nex_assigned_numbers.pop(n, None)
        for n, v in list(nex_late.items()):
            if now_ms - v[3] > NEX_LATE_MS:
                nex_late.pop(n, None)


def nex_getnum(query, chat_id):
    """Reserve one free number of the pool whose start matches the wanted range (then its first 5 digits, then its country code);
    records the owner for OTP delivery."""
    p = prov("nex")
    if not p["key"]:
        nex_log_error("getnum", "No API key set.")
        return None
    digits = re.sub(r'\D', '', str(query))
    if len(digits) < 3:
        return None
    pool = nex_all_numbers()
    nex_expire()
    cands = [digits]
    if len(digits) > 5:
        cands.append(digits[:5])
    for code in sorted({v[1] for v in pool.values() if v[1]}, key=len, reverse=True):
        if digits.startswith(code) and code not in cands:
            cands.append(code)
    for cand in cands:
        with nex_lock:
            now_ms = int(time.time() * 1000)
            free = [n for n in pool if n.startswith(cand) and n not in nex_numbers]
            if not free:
                continue
            random.shuffle(free)
            free.sort(key=lambda n: (n in nex_late, nex_given_at.get(n, 0)))   # not recently released, never given / longest ago first
            num = free[0]
            nex_late.pop(num, None)
            nex_assigned_numbers[num] = chat_id
            nex_numbers[num] = (chat_id, cand, now_ms, now_ms + NEX_HOLD_MS)
            nex_given_at[num] = now_ms
            _nex_polled.pop(num, None)
            return num
    nex_log_error("getnum", f"no free number for range {digits} (pool: {len(pool)})")
    return None


def nex_cancel(num, late=True):
    """The user changed number / the number expired. It goes back to the pool; with late=True an SMS that is
    still on its way is delivered to the last holder for NEX_LATE_MS."""
    clean = re.sub(r'\D', '', str(num))
    with nex_lock:
        info = nex_numbers.pop(clean, None)
        if info and late:
            nex_late[clean] = (info[0], info[1], info[2], int(time.time() * 1000))
    nex_assigned_numbers.pop(clean, None)


def nex_note(num, sender, result):
    _nex_recent.append((time.time(), num, sender, result))
    del _nex_recent[:-20]


def nex_ts(date):
    """ISO date of the API -> unix seconds (0 when it cannot be read)."""
    try:
        return datetime.fromisoformat(str(date).replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def nex_poll_messages(p):
    """Read the newest SMS of every number a user holds. Only SMS that arrived after the number was given are delivered,
    so an older code of the same number is never sent to a new user. Each SMS is handled once."""
    nex_expire()
    now = time.time()
    with nex_lock:
        targets = [(n, v, False) for n, v in nex_numbers.items()] + [(n, v, True) for n, v in nex_late.items()]
    due = []
    for n, v, late in targets:
        age = now - v[2] / 1000.0
        every = 4 if age < 900 else 30         # fresh numbers every 4 s, older ones every 30 s
        if now - _nex_polled.get(n, 0) >= every:
            due.append((n, v, late))
    learned = False
    for num, info, late in due[:80]:
        _nex_polled[num] = time.time()
        try:
            r, d = nex_request(p, "/sms/message", {"number": num}, timeout=12, gap=NEX_MSG_GAP)
        except RuntimeError as exc:
            nex_log_error("message", exc)
            break
        if r.status_code == 404:
            continue
        if r.status_code != 200:
            nex_log_error("message", nex_err(r, d))
            if r.status_code in (401, 403, 429):
                break
            continue
        msg = str(d.get("msg") or "").strip()
        if not msg:
            continue
        sender = str(d.get("from") or "").strip()
        date = str(d.get("date") or "")
        ts = nex_ts(date)
        if ts and ts < info[2] / 1000.0 - 5:
            continue        # SMS from before this number was given to the user
        eid = f"NEX_{num}_{date}_{hashlib.md5(msg.encode('utf-8', 'ignore')).hexdigest()[:10]}"
        if eid in _nex_seen:
            continue
        _nex_seen[eid] = time.time()
        svc_name = zebra_known_service(sender) or zebra_known_service(msg) or ""
        owners = {num: info[0]} if late else nex_assigned_numbers
        otp = extract_otp_code(msg) or "CODE"
        if claim_otp(eid, num, otp, "nex"):
            logger.info("Nexor SMS OTP | %s | %s | user %s%s", num, sender, info[0], " | late" if late else "")
            deliver_panel_otp(num, otp, msg, sender or "Nexor SMS", owners)
            nex_note(num, sender, f"delivered to {info[0]}" + (" (late, number already released)" if late else ""))
            if p["auto"] and svc_name:
                _c, iso = get_flag_and_code(num)
                auto_learn_service("nex", svc_name, iso, info[1])
                learned = True
        else:
            nex_note(num, sender, "not sent: duplicate / not an OTP")
    while len(_nex_seen) > 20000:
        _nex_seen.pop(next(iter(_nex_seen)), None)
    if learned:
        save_db()


def nex_add_pool_services(names):
    """Admin helper: every service name x every country found in the pool becomes a range (the country code) of this panel.
    Returns (services added, countries in the pool)."""
    p = prov("nex")
    if not nex_all_numbers():
        nex_refresh_pool(p)
    seen = {}
    for num, (_rng, cc, _name) in nex_all_numbers().items():
        _c, iso = get_flag_and_code(num)
        seen.setdefault(cc, iso)
    added = 0
    for name in names:
        name = re.sub(r'\s+', ' ', str(name)).strip().upper()
        if not name:
            continue
        for cc, iso in seen.items():
            auto_learn_service("nex", name, iso, cc)
        added += 1
    return added, len(seen)


def nex_debug_text():
    p = prov("nex")
    if not p["key"]:
        return "No API key set."
    now = time.time()
    lines = [f"Panel: {nex_base(p)}",
             f"Status: {'ON' if p['on'] else 'OFF'} | Pool: {len(nex_all_numbers())} numbers, {len(nex_ranges)} ranges | reserved now: {len(nex_numbers)} | just released: {len(nex_late)}"]
    if _nex_state["pool_at"]:
        lines.append(f"Pool loaded {int(now - _nex_state['pool_at'])}s ago")
    if _nex_state["pool_err"]:
        lines.append("Pool error: " + _nex_state["pool_err"])
    if _nex_state["last_err"]:
        lines.append("Last error: " + _nex_state["last_err"])
    for n, v in list(nex_numbers.items())[:6]:
        lines.append(f"  reserved +{n} -> user {v[0]} ({max(0, int(now * 1000) - v[2]) // 60000} min ago)")
    if _nex_recent:
        lines.append("\nWhat the bot did:")
        for t, num, sender, res in _nex_recent[-6:]:
            lines.append(f"{int(now - t)}s ago | +{num} | {sender} | {res}")
    else:
        lines.append("\nNo SMS handled yet. Get a number in the bot, send an SMS to it, then press this button again.")
    return nex_clean("\n".join(lines), p)


def nex_listener():
    while True:
        try:
            p = prov("nex")
            if p["on"] and p["key"] and (nex_numbers or nex_late):
                nex_poll_messages(p)
        except Exception as exc:
            nex_log_error("listener", f"{type(exc).__name__}: {exc}")
        time.sleep(1)


def nex_pool_worker():
    """Keeps the number list fresh (every 10 minutes, or at once after a key change / Refresh Pool) and finds the services of each range."""
    while True:
        try:
            p = prov("nex")
            if p["on"] and p["key"]:
                sig = (p["key"], nex_base(p))
                if _nex_state["sig"] != sig:        # first start / key changed: another key = another account
                    if _nex_state["sig"] is not None and _nex_state["sig"][0] != p["key"]:
                        with nex_lock:
                            nex_pool.clear()
                            nex_ranges.clear()
                    _nex_state.update(sig=sig, force=True, block=0.0, pool_try=0.0, svc_at=0.0)
                now = time.time()
                if (_nex_state["force"] or now - _nex_state["pool_at"] > NEX_POOL_EVERY) and now - _nex_state["pool_try"] > 20:
                    nex_refresh_pool(p)
                if p["auto"] and nex_ranges and time.time() - _nex_state["svc_at"] > NEX_SVC_EVERY:
                    nex_discover(p)
            else:
                _nex_state["sig"] = None
        except Exception as exc:
            nex_log_error("pool", f"{type(exc).__name__}: {exc}")
        time.sleep(2)


# ==========================================
# GTS SMS panel (https://gts-sms.org/api/v1 - Agent REST API, header "Authorization: Bearer <token>")
# GET /numbers lists the numbers of the agent, GET /messages the received SMS, GET /ranges the ranges with their prefixes.
# The API has no "book a number" call, so Get Number reserves a free pool number for the user (like UniSMS) and the
# listener delivers the OTP (inbox + OTP forward groups + reward) exactly like the other extra panels.
# Panel limits: 1 request / second and 40 requests / minute per endpoint and token. Every endpoint keeps its own
# 1.7 s gap here and obeys Retry-After. The token is never written to a log line or a Telegram message.
# ==========================================
GTS_HOLD_MS = 2 * 3600 * 1000      # a number given to a user stays reserved this long (2 h)
GTS_LATE_MS = 45 * 60 * 1000       # after release, a late OTP still goes to the last holder for this long
GTS_GAP = 1.7                      # seconds between two calls to the same endpoint
GTS_POOL_EVERY = 600               # seconds between two full pool refreshes
GTS_POOL_PAGES = 80                # pages (500 numbers each) read per refresh
GTS_POOL_MAX = 40000
gts_assigned_numbers = {}   # number -> owner chat_id
gts_numbers = {}            # number -> (chat_id, range_digits, taken_ms, expires_ms)
gts_late = {}               # number -> (chat_id, range_digits, taken_ms, released_ms): just released, a late SMS still reaches the user
gts_pool = {}               # number -> (range prefix, country dial code, range name)
gts_given_at = {}           # number -> last time it was given (ms): the least recently used number goes first
gts_lock = threading.Lock()
_gts_err_at = {}
_gts_state = {"sig": None, "primed": False, "block": {}, "last_err": "", "pool_at": 0.0, "pool_try": 0.0, "pool_err": "",
              "force": False, "since": "", "limit": 200, "prefixes": [], "ranges": []}
_gts_seen = {}              # event id -> time (each SMS is handled once; insertion ordered)
_gts_recent = []            # last handled SMS for the admin "Last Messages" view: (time, number, sender, result)
_gts_path_locks = {}
_gts_last_call = {}


def gts_base(p):
    b = str(p.get("base") or GTS_BASE).strip().rstrip("/")
    return b if re.match(r'^https?://', b) else "https://" + b


def gts_clean(text, p=None):
    """Hide the token (plain, or as Bearer ... / token=...) in any text that may be logged or shown."""
    out = str(text)
    key = str((p or prov("gts")).get("key") or "")
    if key:
        out = out.replace(key, "***")
    out = re.sub(r'(?i)(token=)[^&\s\'")]+', r'\1***', out)
    return re.sub(r'(?i)(bearer\s+)[^\s\'")]+', r'\1***', out)


def gts_log_error(tag, info):
    """One log line per tag per minute, so a dead token does not flood the console."""
    _gts_state["last_err"] = gts_clean(info)[:200]
    if time.time() - _gts_err_at.get(tag, 0) < 60:
        return
    _gts_err_at[tag] = time.time()
    logger.error("GTS SMS %s | %s", tag, gts_clean(info)[:200])


def gts_int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def gts_ok(r, d):
    return r.status_code == 200 and isinstance(d, dict) and not d.get("error")


def gts_err(r, d):
    code = str(d.get("error") or "") if isinstance(d, dict) else ""
    hint = {"missing_token": "no token sent", "invalid_token": "token is wrong, revoked, or the account is disabled",
            "rate_limited": "too many requests", "invalid_request": "a parameter is missing or malformed",
            "internal_error": "panel side error"}.get(code, "")
    return gts_clean(f"HTTP {r.status_code} | {code or 'error'}" + (f" ({hint})" if hint else ""))


def gts_request(p, path, params=None):
    """One GET. Calls to the same endpoint are spaced GTS_GAP seconds apart and a 429 is remembered for Retry-After seconds.
    Returns (response, json_dict); network errors come out as RuntimeError without the token."""
    wait_left = _gts_state["block"].get(path, 0) - time.time()
    if wait_left > 0:
        raise RuntimeError(f"rate limited, waiting {int(wait_left) + 1}s")
    with _gts_path_locks.setdefault(path, threading.Lock()):
        gap = GTS_GAP - (time.time() - _gts_last_call.get(path, 0.0))
        if gap > 0:
            time.sleep(gap)
        _gts_last_call[path] = time.time()
    try:
        r = requests.get(gts_base(p) + path, params=params or {}, timeout=20,
                         headers={"Authorization": "Bearer " + p["key"], "Accept": "application/json"})
    except requests.RequestException as exc:
        raise RuntimeError(gts_clean(f"network: {type(exc).__name__}: {exc}", p)) from None
    try:
        d = r.json()
        if not isinstance(d, dict):
            d = {}
    except ValueError:
        d = {}
    if r.status_code == 429 or d.get("error") == "rate_limited":
        retry = gts_int(r.headers.get("Retry-After") or d.get("retryAfterSeconds") or 0)
        _gts_state["block"][path] = time.time() + max(1, min(retry or 2, 120))
    return r, d


def gts_load_ranges(p):
    """GET /ranges. Remembers the active range prefixes (longest first) so a number maps to its real range."""
    r, d = gts_request(p, "/ranges")
    if not gts_ok(r, d):
        return None, gts_err(r, d)
    rngs = [x for x in (d.get("ranges") or []) if isinstance(x, dict)]
    pre = {re.sub(r'\D', '', str(x.get("prefix") or "")) for x in rngs if x.get("active", True)} - {""}
    _gts_state["prefixes"] = sorted(pre, key=len, reverse=True)
    _gts_state["ranges"] = rngs
    return rngs, ""


def gts_range_info(num, name=""):
    """(range prefix, country dial code, range name) of one number."""
    num = re.sub(r'\D', '', str(num))
    c = country_from_number(num)
    cc = c["code"] if c else num[:3]
    for pre in _gts_state["prefixes"]:
        if num.startswith(pre):
            return pre, cc, name
    return num[:5], cc, name


def gts_refresh_pool(p):
    """Read the numbers of the account (GET /numbers, 500 per page) into the pool. Only ACTIVE numbers, and only the free
    ones (no client holds them) unless the admin switched the pool to 'All Numbers'. True when the list was read."""
    try:
        gts_load_ranges(p)
    except RuntimeError as exc:
        gts_log_error("ranges", exc)
    found, cursor, pages = {}, None, 0
    while pages < GTS_POOL_PAGES:
        params = {"limit": 500}
        if not p.get("all"):
            params["assigned"] = "false"
        if cursor:
            params["after"] = cursor
        r, d = gts_request(p, "/numbers", params)
        if not gts_ok(r, d):
            _gts_state["pool_err"] = gts_err(r, d)
            gts_log_error("numbers", _gts_state["pool_err"])
            return False
        for rec in d.get("records") or []:
            if not isinstance(rec, dict):
                continue
            num = re.sub(r'\D', '', str(rec.get("number") or ""))
            if num and str(rec.get("status") or "active").lower() == "active":
                found[num] = str(rec.get("range") or "")
        pages += 1
        cursor = d.get("nextCursor")
        if not cursor:
            break
    with gts_lock:
        gts_pool.clear()
        for num, name in list(found.items())[:GTS_POOL_MAX]:
            gts_pool[num] = gts_range_info(num, name)
    _gts_state.update(pool_at=time.time(), pool_err="")
    logger.info("GTS SMS pool loaded | numbers: %s", len(gts_pool))
    return True


def gts_all_numbers():
    with gts_lock:
        return dict(gts_pool)


def gts_expire():
    """Reservations that ran out move to the 'late' list; old late entries are dropped."""
    now_ms = int(time.time() * 1000)
    with gts_lock:
        for n, v in list(gts_numbers.items()):
            if v[3] < now_ms:
                gts_numbers.pop(n, None)
                gts_late[n] = (v[0], v[1], v[2], now_ms)
                gts_assigned_numbers.pop(n, None)
        for n, v in list(gts_late.items()):
            if now_ms - v[3] > GTS_LATE_MS:
                gts_late.pop(n, None)


def gts_getnum(query, chat_id):
    """Reserve one free number of the pool whose start matches the wanted range (then its first 5 digits, then the real range
    prefix, then its country code); records the owner for OTP delivery."""
    p = prov("gts")
    if not p["key"]:
        gts_log_error("getnum", "No API token set.")
        return None
    digits = re.sub(r'\D', '', str(query))
    if len(digits) < 3:
        return None
    pool = gts_all_numbers()
    gts_expire()
    cands = [digits]
    if len(digits) > 5:
        cands.append(digits[:5])
    for pre in _gts_state["prefixes"]:
        if digits.startswith(pre) and pre not in cands:
            cands.append(pre)
    for code in sorted({v[1] for v in pool.values() if v[1]}, key=len, reverse=True):
        if digits.startswith(code) and code not in cands:
            cands.append(code)
    for cand in cands:
        with gts_lock:
            now_ms = int(time.time() * 1000)
            free = [n for n in pool if n.startswith(cand) and n not in gts_numbers]
            if not free:
                continue
            random.shuffle(free)
            free.sort(key=lambda n: (n in gts_late, gts_given_at.get(n, 0)))   # not recently released, never given / longest ago first
            num = free[0]
            gts_late.pop(num, None)
            gts_assigned_numbers[num] = chat_id
            gts_numbers[num] = (chat_id, cand, now_ms, now_ms + GTS_HOLD_MS)
            gts_given_at[num] = now_ms
            return num
    gts_log_error("getnum", f"no free number for range {digits} (pool: {len(pool)})")
    return None


def gts_cancel(num, late=True):
    """The user changed number / the number expired. It goes back to the pool; with late=True an SMS that is
    still on its way is delivered to the last holder for GTS_LATE_MS."""
    clean = re.sub(r'\D', '', str(num))
    with gts_lock:
        info = gts_numbers.pop(clean, None)
        if info and late:
            gts_late[clean] = (info[0], info[1], info[2], int(time.time() * 1000))
    gts_assigned_numbers.pop(clean, None)


def gts_note(num, sender, result):
    _gts_recent.append((time.time(), num, sender, result))
    del _gts_recent[:-20]


def gts_fetch_messages(p, since="", limit=200):
    """GET /messages (newest first from the API) -> (rows oldest first, error)."""
    params = {"limit": max(1, min(int(limit), 1000))}
    if since:
        params["from"] = since
    r, d = gts_request(p, "/messages", params)
    if not gts_ok(r, d):
        return None, gts_err(r, d)
    rows = [x for x in (d.get("records") or []) if isinstance(x, dict)]
    rows.sort(key=lambda x: str(x.get("time") or ""))
    return rows, ""


def gts_since_from(rows):
    """Start of the next poll window: the newest SMS time minus 2 minutes (repeats are filtered by the event id)."""
    newest = max((str(x.get("time") or "") for x in rows), default="")
    if not newest:
        return None
    try:
        dt = datetime.fromisoformat(newest.replace("Z", "+00:00"))
        return (dt - timedelta(seconds=120)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    except Exception:
        return None


def gts_poll_messages(p):
    """Read the newest SMS. Each SMS is handled once: codes for numbers this bot gave out are delivered (whatever the payout
    status is); the rest feeds traffic + auto service learning. The first poll only remembers what is already there."""
    global recent_traffic
    rows, err = gts_fetch_messages(p, _gts_state["since"], _gts_state["limit"])
    if rows is None:
        gts_log_error("messages", err)
        return
    _gts_state["limit"] = 1000 if len(rows) >= _gts_state["limit"] else 200
    first = not _gts_state["primed"]
    gts_expire()
    new_traffic, learned = False, False
    for row in rows:                                            # oldest first
        num = re.sub(r'\D', '', str(row.get("number") or ""))
        if not num:
            continue
        msg = str(row.get("content") or "").strip()
        sender = str(row.get("cli") or "").strip()
        svc_name = zebra_known_service(sender) or zebra_known_service(msg) or ""
        eid = f"GTS_{num}_{row.get('time') or ''}_{hashlib.md5(msg.encode('utf-8', 'ignore')).hexdigest()[:10]}"
        if eid in _gts_seen:
            continue
        _gts_seen[eid] = time.time()
        if first:
            continue    # old SMS from before the bot looked: never replayed
        if not msg:
            gts_note(num, sender, "skipped: record has no SMS text")
            continue
        rng = gts_range_info(num)[0]
        info, owners, how = gts_numbers.get(num), gts_assigned_numbers, "delivered"
        if not info and num in gts_late:
            info, how = gts_late[num], "delivered (late, number already released)"
            owners = {num: info[0]}
        # Any number a user holds right now gets its OTP, wherever the number came from (pool, uploaded file, other source).
        holders = find_otp_owners(num, owners if info else {})
        if info or holders:
            otp = extract_otp_code(msg) or "CODE"
            if claim_otp(eid, num, otp, "gts"):
                who = info[0] if info else holders[0]
                logger.info("GTS SMS OTP | %s | %s | user %s | %s", num, sender, who, how)
                deliver_panel_otp(num, otp, msg, sender or "GTS SMS", owners if info else {})
                gts_note(num, sender, f"{how} to {who} (status: {row.get('status') or '?'})")
                if p["auto"] and svc_name:
                    _c, iso = get_flag_and_code(num)
                    auto_learn_service("gts", svc_name, iso, (info[1] if info else rng))
                    learned = True
            else:
                gts_note(num, sender, "not sent: duplicate / not an OTP")
        else:
            gts_note(num, sender, "number was not booked by any user")
            app_full_name, _ = get_service_info_html(sender, msg)
            char, iso = get_flag_and_code(rng or num)
            recent_traffic.append({"service": app_full_name, "iso": iso, "flag": char,
                                   "number": f"{rng}XXX", "time": time.time(), "real_range": rng})
            new_traffic = True
            if p["auto"] and rng and svc_name:
                auto_learn_service("gts", svc_name, iso, rng)
                learned = True
    _gts_state["primed"] = True
    since = gts_since_from(rows)
    if since:
        _gts_state["since"] = since
    while len(_gts_seen) > 20000:
        _gts_seen.pop(next(iter(_gts_seen)), None)
    if new_traffic:
        recent_traffic = [t for t in recent_traffic if time.time() - t.get("time", 0) <= 3600]
        save_local_db()
    if learned:
        save_db()


def gts_add_pool_services(names):
    """Admin helper: every service name x every range found in the pool becomes a range of this panel (grouped by country),
    so users can pick the service and get a number. Returns (services added, countries in the pool)."""
    p = prov("gts")
    if not gts_all_numbers():
        gts_refresh_pool(p)
    seen = {}
    for num, (rng, _cc, _name) in gts_all_numbers().items():
        if rng not in seen:
            _c, iso = get_flag_and_code(num)
            seen[rng] = iso
    added = 0
    for name in names:
        name = re.sub(r'\s+', ' ', str(name)).strip().upper()
        if not name:
            continue
        for rng, iso in seen.items():
            auto_learn_service("gts", name, iso, rng)
        added += 1
    return added, len({iso for iso in seen.values()})


def gts_debug_text():
    """Admin view: pool state, what the API returns right now (newest records) and what the bot did with each SMS."""
    p = prov("gts")
    if not p["key"]:
        return "No API token set."
    now = time.time()
    lines = [f"Panel: {gts_base(p)}",
             f"Pool: {len(gts_all_numbers())} ({'all numbers' if p.get('all') else 'free numbers only'}) | reserved now: {len(gts_numbers)} | just released: {len(gts_late)}",
             f"Ranges: {len(_gts_state['ranges'])} | pool read: " + (f"{int(now - _gts_state['pool_at']) // 60} min ago" if _gts_state["pool_at"] else "not yet")]
    if _gts_state["pool_err"]:
        lines.append("Pool error: " + _gts_state["pool_err"])
    if _gts_state["last_err"]:
        lines.append("Last error: " + _gts_state["last_err"])
    for n, v in list(gts_numbers.items())[:6]:
        lines.append(f"  reserved +{n} -> user {v[0]} ({max(0, int(now * 1000) - v[2]) // 60000} min ago)")
    rows, err = gts_fetch_messages(p, "", 5)
    if rows is None:
        lines.append("messages: " + err)
        return gts_clean("\n".join(lines), p)
    lines.append(f"\nNewest records read from the API: {len(rows)}")
    for row in rows[-4:][::-1]:
        num = re.sub(r'\D', '', str(row.get("number") or ""))
        who = ("RESERVED by user " + str(gts_numbers[num][0])) if num in gts_numbers else ("just released" if num in gts_late else "free")
        lines.append(f"+{num or '?'} | sender: {row.get('cli') or '-'} | {row.get('time') or 'time ?'} | status: {row.get('status') or '-'} | text: {'yes' if row.get('content') else 'NO'} | {who}")
    if rows:
        lines.append("\nNewest record (raw):\n" + json.dumps(rows[-1], ensure_ascii=False)[:700])
    else:
        lines.append("No SMS records yet. Send a test SMS to one of the numbers, then press this button again.")
    if _gts_recent:
        lines.append("\nWhat the bot did:")
        for t, num, sender, res in _gts_recent[-6:]:
            lines.append(f"{int(now - t)}s ago | +{num} | {sender} | {res}")
    return gts_clean("\n".join(lines), p)


def gts_listener():
    next_poll = 0.0
    while True:
        try:
            p = prov("gts")
            if p["on"] and p["key"]:
                sig = (p["key"], gts_base(p))
                if _gts_state["sig"] != sig:      # first start, or token / URL changed: remember the current SMS, never replay them
                    if _gts_state["sig"] is not None and _gts_state["sig"][0] != p["key"]:
                        with gts_lock:             # another token = another account: its numbers are not ours
                            gts_pool.clear()
                        _gts_state["pool_at"] = 0.0
                    _gts_state.update(sig=sig, primed=False, since="", limit=200)
                if time.time() >= next_poll:
                    # every 3 s while somebody holds a number or waits for one (20 calls/min, the limit is 40), every 10 s otherwise
                    next_poll = time.time() + (3 if (gts_numbers or gts_late or user_active_sessions) else 10)
                    gts_poll_messages(p)
            else:
                _gts_state["sig"] = None
        except RuntimeError as exc:
            gts_log_error("wait", exc)
        except Exception as exc:
            gts_log_error("listener", f"{type(exc).__name__}: {exc}")
        time.sleep(1)


def gts_pool_worker():
    """Keeps the number pool fresh in its own thread (a page of numbers takes ~2 s, so a long refresh never delays an OTP)."""
    while True:
        try:
            p = prov("gts")
            if p["on"] and p["key"]:
                due = _gts_state["force"] or time.time() - _gts_state["pool_at"] > GTS_POOL_EVERY
                if due and time.time() - _gts_state["pool_try"] > 20:
                    _gts_state["force"] = False
                    _gts_state["pool_try"] = time.time()
                    gts_refresh_pool(p)
        except RuntimeError as exc:
            gts_log_error("pool", exc)
        except Exception as exc:
            gts_log_error("pool", f"{type(exc).__name__}: {exc}")
        time.sleep(2)


def daily_notice_thread():
    """Copy the admin's saved notice to every user once a day during the 21:00 hour (Bangladesh)."""
    while True:
        try:
            now = datetime.now(BANGLADESH)
            notice = bot_settings.get("daily_notice")
            today = now.date().isoformat()
            if notice and now.hour == 21 and bot_settings.get("notice_sent_on") != today:
                bot_settings["notice_sent_on"] = today  # saved first so a restart can't resend
                save_db()
                broadcast_copymessage(notice["chat_id"], notice["msg_id"])
        except Exception as exc:
            logger.error('Daily notice failed | %s', exc)
        time.sleep(30)

# ==========================================
# Popup animation (message effect) + timed OTP forward
# ==========================================
FX_EFFECT = {"number": "5104841245755180586", "otp": "5104841245755180586"}  # 🔥 fire full-screen effect for both (private chats)
FX_STEPS = {"number": 0.08, "otp": 0.03}   # seconds between animation frames (no countdown any more)
FX_HOLD = {"number": 0.8, "otp": 0.8}     # how long the last frame stays before it is removed


def fx_frames(kind):
    """Instant animation frames. The OTP one ends with the admin-editable fire text (Premium Hub)."""
    if kind == "otp":
        return ["🔥", "🔥🔥🔥\n🔥🔥🔥🔥🔥", "🔥🔥🔥🔥🔥🔥🔥\n🔥 <b>OTP</b> 🔥\n🔥🔥🔥🔥🔥🔥🔥"]
    return ["💥", "💥💥💥\n🔥🔥🔥🔥🔥", "💎✨ <b>𝗡𝗨𝗠𝗕𝗘𝗥 𝗥𝗘𝗔𝗗𝗬</b> ✨💎\n▰▰▰▰▰▰▰▰▰▰"]


def _fx_api(method, payload):
    payload = dict(payload, parse_mode="HTML")
    res = api_call(method, payload, timeout=8)
    if res and not res.get("ok") and "parse" in str(res.get("description", "")).lower():
        payload.pop("parse_mode", None)
        payload["text"] = re.sub(r"<[^>]+>", "", payload.get("text", ""))
        res = api_call(method, payload, timeout=8)
    return res


def fx_popup(chat_id, kind, value=""):
    """Instant fire popup with a full-screen effect. No fuse, no 1-2-3 countdown. The real number / OTP message stays.
    Runs in its own thread so it never slows the bot."""
    if not bot_settings.get("fx_popup", True) or not isinstance(chat_id, int) or chat_id < 0:
        return
    if kind == "otp" and not _ph()["fire"]["on"]:
        return
    def run():
        mid = None
        try:
            frames, step = fx_frames(kind), FX_STEPS.get(kind, 0.15)
            payload = {"chat_id": chat_id, "text": frames[0], "message_effect_id": FX_EFFECT.get(kind)}
            r = _fx_api("sendMessage", payload)
            if not (r and r.get("ok")):
                payload.pop("message_effect_id", None)
                r = _fx_api("sendMessage", payload)
            mid = ((r or {}).get("result") or {}).get("message_id")
            if not mid:
                return
            for frame in frames[1:]:
                time.sleep(step)
                _fx_api("editMessageText", {"chat_id": chat_id, "message_id": mid, "text": frame})
            time.sleep(FX_HOLD.get(kind, 1.0))
            delete_message(chat_id, mid)
            mid = None
        except Exception as exc:
            logger.error("fx_popup | %s", exc)
            if mid:
                try: delete_message(chat_id, mid)
                except Exception: pass
    threading.Thread(target=run, daemon=True).start()


_fwd_queue = []
_fwd_lock = threading.Lock()
_fwd_state = {"last_sent": 0.0}


def _fwd_cfg():
    c = bot_settings.setdefault("otp_fwd", {})
    c.setdefault("enabled", True); c.setdefault("interval", 10)
    c.setdefault("countries", []); c.setdefault("services", [])
    return c


def _fwd_norm(text):
    """Lower case letters and digits only, so 'Face-Book' and 'facebook' match."""
    return re.sub(r"[^a-z0-9]", "", re.sub(r"<[^>]+>", "", str(text or "")).lower())


_fwd_alerted = {}


def _fwd_alert_owner(fw, reason):
    """Tell the owner (at most once per 30 minutes per group) why a group does not receive OTPs."""
    key = str(fw.get("chat_id"))
    if time.time() - _fwd_alerted.get(key, 0) < 1800:
        return
    _fwd_alerted[key] = time.time()
    hint = ""
    low = str(reason).lower()
    if "chat not found" in low or "forbidden" in low or "not enough rights" in low or "administrator" in low:
        hint = "\n\nFix: add the bot to the group/channel and make it an ADMIN with permission to post messages."
    try:
        api_call("sendMessage", {"chat_id": OWNER_ID, "text": f"⚠️ OTP forward failed\nGroup: {fw.get('chat_id')}\nReason: {reason}{hint}"}, timeout=8)
    except Exception:
        pass


def _fwd_send(fw, text, otp):
    """Send one OTP card to one forward group. Waits and retries when Telegram says 'too many requests' or the network blinks,
    follows a group that was upgraded to a supergroup, and reports permanent problems to the owner."""
    if not otp_is_real(otp, text):
        return False
    for _ in range(4):
        try:
            res = send_message(fw["chat_id"], text, reply_markup=otp_group_kb(otp, fw))
        except Exception as exc:
            logger.error("OTP forward error | %s | %s", fw.get("chat_id"), exc)
            return False
        if res and res.get("ok"):
            return True
        if not res:
            time.sleep(1)
            continue
        params = res.get("parameters") or {}
        if params.get("migrate_to_chat_id"):
            fw["chat_id"] = str(params["migrate_to_chat_id"])
            try: save_db()
            except Exception: pass
            continue
        wait = params.get("retry_after")
        if res.get("error_code") == 429 and wait:
            time.sleep(min(int(wait), 30))
            continue
        logger.error("OTP forward failed | %s | %s", fw.get("chat_id"), res.get("description"))
        _fwd_alert_owner(fw, res.get("description"))
        return False
    return False


def fw_dispatch(fw, text, otp, number="", service=""):
    """ON: only the chosen countries/services are queued and one OTP goes out every N seconds (the first one right away). OFF: instant forwarding."""
    if not otp_is_real(otp, text):
        return
    c = _fwd_cfg()
    if not c["enabled"]:
        threading.Thread(target=_fwd_send, args=(fw, text, otp), daemon=True).start()
        return
    if c["countries"]:
        info = country_from_number(number) or {}
        if str(info.get("iso", "")).upper() not in [str(x).upper() for x in c["countries"]]:
            return
    if c["services"]:
        sv = _fwd_norm(service)
        if not sv or not any(_fwd_norm(x) and (_fwd_norm(x) in sv or sv in _fwd_norm(x)) for x in c["services"]):
            return
    key = (str(fw.get("chat_id")), text)
    with _fwd_lock:
        if any((str(q[0].get("chat_id")), q[1]) == key for q in _fwd_queue):
            return  # the same OTP card is already waiting for this group
        _fwd_queue.append((fw, text, otp, time.time()))
        del _fwd_queue[:-100]


def fwd_worker():
    while True:
        try:
            time.sleep(0.5)
            c = _fwd_cfg()
            if not c["enabled"]: continue
            gap = max(3, int(c.get("interval", 10)))
            if time.time() - _fwd_state["last_sent"] < gap: continue
            with _fwd_lock:
                if not _fwd_queue: continue
                first_text = _fwd_queue[0][1]
                batch = [it for it in _fwd_queue if it[1] == first_text]  # same OTP for every forward group
                _fwd_queue[:] = [it for it in _fwd_queue if it[1] != first_text]
            _fwd_state["last_sent"] = time.time()
            for fw, text, otp, _queued_at in batch:
                threading.Thread(target=_fwd_send, args=(fw, text, otp), daemon=True).start()
        except Exception as exc:
            logger.error("fwd_worker | %s", exc)


def fwd_view_text():
    c = _fwd_cfg()
    return render_body_text(
        "⚡ <b>OTP FORWARD CONTROL</b>\n━━━━━━━━━━━━━━\n"
        f"Status: {'🟢 ON' if c['enabled'] else '🔴 OFF'}\n⏱ Every: <b>{c['interval']}s</b>\n"
        f"🌍 Countries: <b>{html.escape(', '.join(c['countries']) or 'ALL')}</b>\n"
        f"📱 Services: <b>{html.escape(', '.join(c['services']) or 'ALL')}</b>\n📦 Waiting: <b>{len(_fwd_queue)}</b>\n\n"
        "<i>ON = one OTP goes to the forward group(s) every few seconds, only for the chosen country/service. OFF = normal instant forwarding.</i>")


def fwd_view_kb():
    c = _fwd_cfg()
    return {"inline_keyboard": [
        [{"text": "Turn OFF" if c["enabled"] else "Turn ON", "callback_data": "fwd_toggle", "style": "danger" if c["enabled"] else "success"},
         {"text": f"Interval {c['interval']}s", "callback_data": "fwd_int", "style": "primary"}],
        [{"text": "Set Countries", "callback_data": "fwd_c", "style": "primary"},
         {"text": "Set Services", "callback_data": "fwd_s", "style": "primary"}],
        [{"text": "Reset Filters (ALL)", "callback_data": "fwd_clear", "style": "primary"}],
        [{"text": "Back", "callback_data": "back_to_admin", "style": "danger"}]]}


# Premium menu colours (only defaults; colours the admin set in the button designer still win)
for _k, _st in {"get_number": "success", "withdrawal": "success", "d2_get_number": "success", "d2_balance": "success"}.items():
    if _k in BTN_CATALOG: BTN_CATALOG[_k]["style"] = _st


# ═══════════════ DEMO OTP (admin controlled) ═══════════════
# Posts sample OTP cards (same card as real OTPs) to every forward group on a timer. Admin: OTP Group > Demo OTP.
_demo_state = {"last": 0.0}
DEMO_NAT_LEN = {"US": 10, "RU": 10, "BD": 10, "IN": 10, "PK": 10, "GB": 10, "BR": 11, "ID": 10, "NG": 10, "EG": 10,
                "PH": 10, "MX": 10, "DE": 10, "IT": 10, "TR": 10, "CI": 10, "ZA": 9, "VN": 9, "TH": 9, "KE": 9,
                "FR": 9, "ES": 9, "CM": 9, "ET": 9, "SA": 9}


def _demo_cfg():
    c = bot_settings.setdefault("demo_otp", {})
    c.setdefault("enabled", False); c.setdefault("interval", 60)
    c.setdefault("services", ["FACEBOOK"]); c.setdefault("countries", ["US"])
    return c


def _demo_number(iso):
    info = lookup_country(iso) or {}
    code = str(info.get("code") or "1")
    n = DEMO_NAT_LEN.get(str(iso).upper(), 9)
    return code + str(random.randint(1, 9)) + "".join(random.choice("0123456789") for _ in range(n - 1))


def _demo_sms(service, otp):
    s_up = str(service).upper()
    if "WHATSAPP" in s_up:
        return f"Your WhatsApp code: {otp[:3]}-{otp[3:]}\nDon't share this code with others."
    if "TELEGRAM" in s_up:
        return f"Telegram code: {otp}\nDo not give this code to anyone, even if they say they are from Telegram!"
    if "FACEBOOK" in s_up:
        return f"{otp} is your Facebook confirmation code"
    if "INSTAGRAM" in s_up:
        return f"{otp} is your Instagram code. Don't share it."
    if "GOOGLE" in s_up or "GMAIL" in s_up:
        return f"G-{otp} is your Google verification code."
    if "TIKTOK" in s_up:
        return f"{otp} is your TikTok verification code. Valid for 5 minutes."
    if s_up in ("X", "TWITTER"):
        return f"Your X confirmation code is {otp}."
    return f"{service} verification code: {otp}. Do not share this code with anyone."


def demo_send_one():
    """Build one sample OTP card and post it to every forward group. Returns how many groups got it."""
    c = _demo_cfg()
    groups = bot_settings.get("fw_groups", []) or []
    if not groups:
        return 0
    service = random.choice([str(v).upper() for v in c["services"]] or ["FACEBOOK"])
    iso = random.choice([str(v).upper() for v in c["countries"]] or ["US"])
    n_digits = 5 if "TELEGRAM" in service else 6
    otp = str(random.randint(10 ** (n_digits - 1), 10 ** n_digits - 1))
    display_num = "+" + _demo_number(iso)
    msg_text = _demo_sms(service, otp)
    app_full_name, prem_app_html = get_service_info_html(service, msg_text)
    text = build_otp_message(display_num, otp, msg_text, app_full_name, prem_app_html, masked=True)
    ok = 0
    for fw in groups:
        if _fwd_send(fw, text, otp):
            ok += 1
    return ok


def demo_worker():
    while True:
        try:
            time.sleep(3)
            c = _demo_cfg()
            if not c["enabled"]:
                continue
            if time.time() - _demo_state["last"] < max(5, int(c.get("interval", 60))):
                continue
            _demo_state["last"] = time.time()
            demo_send_one()
        except Exception as exc:
            logger.error("demo_worker | %s", exc)


def demo_view_text():
    c = _demo_cfg()
    groups = ", ".join(str(g.get("chat_id")) for g in (bot_settings.get("fw_groups", []) or [])) or "none - add one in OTP Group"
    return render_body_text(
        "🤖 <b>DEMO OTP</b>\n━━━━━━━━━━━━━━\n"
        f"Status: {'🟢 ON' if c['enabled'] else '🔴 OFF'}\n⏱ Every: <b>{c['interval']}s</b>\n"
        f"📱 Services: <b>{html.escape(', '.join(c['services']))}</b>\n"
        f"🌍 Countries: <b>{html.escape(', '.join(c['countries']))}</b>\n"
        f"📡 Sends to: <b>{html.escape(groups)}</b>\n\n"
        "<i>Posts a sample OTP card to every forward group on the timer, in the same format as real OTPs. "
        "Several services or countries (comma separated) are picked at random.</i>")


def demo_view_kb():
    c = _demo_cfg()
    return {"inline_keyboard": [
        [{"text": "Turn OFF" if c["enabled"] else "Turn ON", "callback_data": "demo_toggle", "style": "danger" if c["enabled"] else "success"},
         {"text": f"Interval {c['interval']}s", "callback_data": "demo_int", "style": "primary"}],
        [{"text": "Set Services", "callback_data": "demo_svc", "style": "primary"},
         {"text": "Set Countries", "callback_data": "demo_iso", "style": "primary"}],
        [{"text": "Send Test Now", "callback_data": "demo_test", "style": "success"}],
        [{"text": "Back", "callback_data": "manage_otp_groups", "style": "danger"}]]}


# ==========================================
# PREMIUM HUB
#   1. Fire OTP animation (instant, no countdown)
#   2. Premium live-traffic report (real traffic only) + auto post to every user
#   3. Champion spotlight (photo + username of #1) every N minutes + 7-day streak reward
#   Everything is controlled from Admin Panel > Premium Hub.
# ==========================================
PH_FIRE_TEXT = "🔥 <b>কাম সারছে! বাংলার জমিনে আপনার কোড এসে পড়েছে!</b> 🔥\nওই কেউ ৯৯৯ কল দেন 😁"
PH_CHAMP_CAPTION_V1 = (
    "👑 <b>𝗗𝗔𝗜𝗟𝗬 𝗖𝗛𝗔𝗠𝗣𝗜𝗢𝗡</b> 👑\n"
    "<blockquote>🥇 <b>{name}</b>\n"
    "🔗 {username}\n"
    "⚡ <b>{count}</b> 𝗢𝗧𝗣 𝗧𝗢𝗗𝗔𝗬  ·  🔥 𝗗𝗔𝗬 <b>{day}/{max_days}</b></blockquote>\n"
    "💎 টানা <b>{max_days} দিন</b> ১ম স্থান ধরে রাখলে প্রতিদিন <b>৳{reward}</b> পুরস্কার!\n\n"
    "🔥 আপনিও কি চান আপনার ছবি এভাবে সবার ইনবক্সে পোস্ট হোক? তাহলে কাজ করুন উরাধুরা! 🚀"
)
PH_CHAMP_CAPTION = (
    "👑 <b>𝗗𝗔𝗜𝗟𝗬 𝗖𝗛𝗔𝗠𝗣𝗜𝗢𝗡</b> 👑\n"
    "<blockquote>🥇 <b>{name}</b>\n"
    "🔗 {username}\n"
    "⚡ <b>{count}</b> 𝗢𝗧𝗣 𝗧𝗢𝗗𝗔𝗬  ·  🔥 𝗗𝗔𝗬 <b>{day}/{days_en}</b></blockquote>\n"
    "👑 <b>বিশেষ পুরস্কার ঘোষণা!</b>\n\n"
    "💎 {days} দিন শেষে যে ব্যক্তি ১ম স্থান অধিকার করবেন, তাকে {reward} টাকা পুরস্কার দেওয়া হবে। "
    "তবে পুরস্কারটি পাওয়ার জন্য {days} দিন মিলিয়ে কমপক্ষে {target}টি OTP আনতে হবে।\n\n"
    "🔥 আপনিও কি চান আপনার ছবি এভাবে সবার ইনবক্সে পোস্ট হোক? তাহলে কাজ করুন উরাধুরা! 🚀"
)
PH_WIN_MSG = ("👑 <b>অভিনন্দন! আপনি বিজয়ী!</b>\n🥇 {days} দিনে আপনি ১ম স্থান অধিকার করেছেন ({count}টি OTP)।\n"
              "💰 <b>+{reward} TK</b> আপনার ব্যালেন্সে যোগ হয়েছে।")
PH_DEFAULTS = {
    "fire": {"on": True, "text": PH_FIRE_TEXT},
    "traffic": {"on": True, "interval_min": 60, "window_min": 60, "silent": True, "last": 0},
    "champ": {"on": True, "interval_min": 30, "last": 0, "reward": 200.0, "pay_on": True,
              "caption": PH_CHAMP_CAPTION, "target": 550, "win_msg": PH_WIN_MSG, "last_paid": ""},
}
_ph_send_lock = threading.Lock()
_ph_name_cache = {}


def _ph():
    cfg = bot_settings.get("premium_hub")
    if not isinstance(cfg, dict):
        cfg = bot_settings["premium_hub"] = {}
    for sec, defaults in PH_DEFAULTS.items():
        part = cfg.get(sec)
        if not isinstance(part, dict):
            part = cfg[sec] = {}
        for key, val in defaults.items():
            if key not in part:
                part[key] = deepcopy(val)
    if cfg["champ"].get("caption") == PH_CHAMP_CAPTION_V1:
        cfg["champ"]["caption"] = PH_CHAMP_CAPTION  # old default text -> new prize announcement
    return cfg


def ph_bold(text):
    """Premium sans-serif bold letters for English headings (A-Z, a-z, 0-9)."""
    out = []
    for ch in str(text):
        if "A" <= ch <= "Z": out.append(chr(0x1D5D4 + ord(ch) - 65))
        elif "a" <= ch <= "z": out.append(chr(0x1D5EE + ord(ch) - 97))
        elif "0" <= ch <= "9": out.append(chr(0x1D7EC + ord(ch) - 48))
        else: out.append(ch)
    return "".join(out)


def ph_bn(value):
    """Bengali digits for a number or text."""
    return str(value).translate(str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯"))


def ph_days_bn(days):
    words = {1: "এক", 2: "দুই", 3: "তিন", 4: "চার", 5: "পাঁচ", 6: "ছয়", 7: "সাত", 10: "দশ", 14: "চৌদ্দ", 15: "পনেরো", 30: "ত্রিশ"}
    return words.get(int(days), ph_bn(int(days)))


def ph_contest_days():
    """Contest length in days = the weekly leaderboard period (admin can change it in Premium Hub)."""
    return max(1, int(round(lb_interval(lb_config("weekly")).total_seconds() / 86400)))


def ph_contest_day_no():
    _, reset_at = weekly_period(kind="weekly")
    start = reset_at - lb_interval(lb_config("weekly"))
    return max(1, min(ph_contest_days(), (datetime.now(BANGLADESH) - start).days + 1))


def ph_fill(template, **values):
    for key, val in values.items():
        template = template.replace("{" + key + "}", str(val))
    return template


def ph_chunks(lines, max_emoji=90, max_len=3500):
    """Split raw lines into messages under Telegram's 100 custom-emoji / length limits, then render each message once."""
    def emoji_count(line):
        plain = re.sub(r"<tg-emoji\b[^>]*>.*?</tg-emoji>", "", line)
        return len(re.findall(r"<tg-emoji\b", line)) + len(EMOJI_PATTERN.findall(plain))
    chunks, cur, cur_emo, cur_len = [], [], 0, 0
    for line in lines:
        emo, ln = emoji_count(line), len(re.sub(r"<[^>]+>", "", line)) + 1
        if cur and (cur_emo + emo > max_emoji or cur_len + ln > max_len):
            chunks.append("\n".join(cur).strip("\n"))
            cur, cur_emo, cur_len = [], 0, 0
        if not cur and not line.strip():
            continue
        cur.append(line); cur_emo += emo; cur_len += ln
    if cur:
        chunks.append("\n".join(cur).strip("\n"))
    return [render_body_text(c) for c in chunks]


PH_RATE_RE = re.compile(r"\s*[-–—|:]?\s*[৳$]?\s*\d+(?:\.\d+)?\s*(?:paisa|poisha|পয়সা|taka|tk|৳|\$)\b.*$|\s*[-–—|:]\s*[৳$]\s*\d.*$", re.I)


def ph_strip_rate(text):
    """Remove any price / rate text (for example '- 0.1 Paisa/OTP') from a country button label."""
    return PH_RATE_RE.sub("", str(text)).strip() or str(text)


# ---------- 2. premium traffic report (real data from recent_traffic) ----------
PH_LEVEL = {
    "HIGH": '<tg-emoji emoji-id="5416081784641168838">🟢</tg-emoji>',
    "MEDIUM": '<tg-emoji emoji-id="5409220909393290791">🟡</tg-emoji>',
    "LOW": '<tg-emoji emoji-id="5408846744727334338">🔴</tg-emoji>',
}


def ph_traffic_stats(window_min):
    cutoff = time.time() - window_min * 60
    stats = {}
    for t in list(recent_traffic):
        if t.get("time", 0) < cutoff:
            continue
        srv = str(t.get("service") or "Unknown")
        iso = str(t.get("iso") or "XX").upper()
        stats.setdefault(srv, {})
        stats[srv][iso] = stats[srv].get(iso, 0) + 1
    return stats


def ph_level(count, window_min):
    per10 = count * 10.0 / max(1, window_min)  # same LOW / MEDIUM / HIGH scale as the 10-minute feed
    return "LOW" if per10 < 20 else "MEDIUM" if per10 < 30 else "HIGH"


def ph_country_name(iso):
    name = str(get_flag_info_html(iso, return_full_name=True) or iso)
    return html.escape(name.split(",")[0].strip().upper(), quote=False)


def ph_traffic_lines(stats, window_min, per_service=6, max_services=12, auto=False):
    """Premium formatted lines of the traffic report (one string per line)."""
    total = sum(sum(c.values()) for c in stats.values())
    countries = {iso for c in stats.values() for iso in c}
    span = "𝟲𝟬 𝗠𝗜𝗡" if window_min == 60 else ph_bold(f"{window_min} MIN")
    lines = [f"💎 <b>{ph_bold('LIVE TRAFFIC RADAR')}</b> ✦ {span}",
             "━━━━━━━━━━━━━━━━━━",
             f"📊 {ph_bold('TOTAL')} ➜ <b>{total:,}</b> OTP   🌍 <b>{len(countries)}</b> {ph_bold('COUNTRIES')}",
             ""]
    ranked = sorted(stats.items(), key=lambda kv: -sum(kv[1].values()))[:max_services]
    for srv, by_iso in ranked:
        app_full_name, prem_app_html = get_service_info_html(srv)
        srv_total = sum(by_iso.values())
        lines.append(f"{prem_app_html} <b>{html.escape(ph_bold(app_full_name.upper()), quote=False)}</b> ➜ <b>{srv_total:,}</b> 🔥")
        top = max(by_iso.values())
        rows = sorted(by_iso.items(), key=lambda kv: -kv[1])[:per_service]
        for i, (iso, count) in enumerate(rows):
            branch = "└" if i == len(rows) - 1 else "├"
            filled = max(1, round(8 * count / top))
            bar = "▰" * filled + "▱" * (8 - filled)
            lvl = ph_level(count, window_min)
            lines.append(f"<code> {branch}</code> {get_flag_info_html(iso)} {ph_country_name(iso)}  {bar}  <b>{count:,}</b> · {lvl} {PH_LEVEL[lvl]}")
        lines.append("")
    stamp = datetime.now(BANGLADESH).strftime("%I:%M %p")
    lines.append("━━━━━━━━━━━━━━━━━━")
    lines.append(f"🕒 {ph_bold('UPDATED')} {stamp} · BD")
    if auto:
        lines.append(f"⚡ {ph_bold('AUTO UPDATE EVERY')} {_ph()['traffic']['interval_min']} {ph_bold('MIN')}")
    return lines


def ph_traffic_broadcast(only_chat=None):
    """Post the real traffic report to every user (or only to one chat for testing). Skips when there is no traffic."""
    cfg = _ph()["traffic"]
    stats = ph_traffic_stats(int(cfg["window_min"]))
    if not stats:
        return -1
    chunks = ph_chunks(ph_traffic_lines(stats, int(cfg["window_min"]), auto=True))
    targets = [only_chat] if only_chat else list(all_known_users)
    return ph_send_all(targets, lambda uid, s: [s.post(f"{BASE_URL}/sendMessage", json={
        "chat_id": uid, "text": chunk, "parse_mode": "HTML", "disable_notification": bool(cfg["silent"]),
        "link_preview_options": {"is_disabled": True}}, timeout=8).json() for chunk in chunks][-1])


def ph_send_all(targets, send_one):
    """Send to many users politely (about 28 messages/second) and handle flood-wait once per user."""
    if not _ph_send_lock.acquire(blocking=False):
        return -2  # a previous broadcast is still running
    ok = 0
    try:
        session = requests.Session()
        for uid in targets:
            try:
                res = send_one(uid, session)
                if isinstance(res, dict) and res.get("error_code") == 429:
                    time.sleep(min(int((res.get("parameters") or {}).get("retry_after", 2)), 30))
                    res = send_one(uid, session)
                if isinstance(res, dict) and res.get("ok"):
                    ok += 1
            except Exception:
                pass
            time.sleep(0.035)
    finally:
        _ph_send_lock.release()
    return ok


# ---------- 3. champion spotlight ----------
def ph_champion_now():
    """Current #1 of the daily leaderboard: dict or None."""
    if not db:
        return None
    rows = lb_board_data(kind="daily").get("rows") or []
    if not rows:
        return None
    return {"uid": rows[0]["uid"], "count": rows[0]["count"], "name": rows[0]["name"]}


def ph_user_card(uid):
    """(username, full name, photo file_id) with a 10 minute cache."""
    hit = _ph_name_cache.get(uid)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    chat = api_call("getChat", {"chat_id": int(uid)}, timeout=6).get("result") or {}
    photos = api_call("getUserProfilePhotos", {"user_id": int(uid), "limit": 1}, timeout=6).get("result") or {}
    file_id = ""
    if photos.get("photos"):
        file_id = photos["photos"][0][-1]["file_id"]
    card = (chat.get("username") or "", display_name(chat) or "", file_id)
    _ph_name_cache[uid] = (time.time(), card)
    return card


def ph_champion_caption(champ):
    cfg = _ph()["champ"]
    username, full, _ = ph_user_card(champ["uid"])
    name = html.escape(full or champ["name"], quote=False)
    handle = f"@{html.escape(username)}" if username else f'<a href="tg://user?id={champ["uid"]}">{name}</a>'
    days = ph_contest_days()
    text = ph_fill(cfg["caption"], name=name, username=handle, count=champ["count"], day=ph_contest_day_no(),
                   days_en=days, max_days=days, days=ph_days_bn(days),
                   reward=ph_bn(f"{float(cfg['reward']):g}"), target=ph_bn(int(cfg["target"])))
    return render_body_text(text)


def ph_champion_post(only_chat=None):
    champ = ph_champion_now()
    if not champ:
        return -1
    _, _, file_id = ph_user_card(champ["uid"])
    caption = ph_champion_caption(champ)
    targets = [only_chat] if only_chat else list(all_known_users)

    def send_one(uid, s):
        if file_id:
            res = s.post(f"{BASE_URL}/sendPhoto", json={"chat_id": uid, "photo": file_id, "caption": caption[:1024],
                                                        "parse_mode": "HTML", "disable_notification": True}, timeout=8).json()
            if res.get("ok") or res.get("error_code") == 429:
                return res
        return s.post(f"{BASE_URL}/sendMessage", json={"chat_id": uid, "text": caption, "parse_mode": "HTML",
                                                        "disable_notification": True,
                                                        "link_preview_options": {"is_disabled": True}}, timeout=8).json()
    return ph_send_all(targets, send_one)


def ph_champion_close(period):
    """Called once when a weekly period (the contest) ends: the #1 gets the prize if the OTP target is reached."""
    cfg = _ph()["champ"]
    if not db or cfg.get("last_paid") == period:
        return
    cfg["last_paid"] = period
    save_db()
    top = None
    for doc in weekly_users(db, period, "weekly").order_by("count", direction="DESCENDING").limit(1).stream():
        top = (str(doc.id), int((doc.to_dict() or {}).get("count", 0)))
    reward, target, days = float(cfg["reward"]), int(cfg["target"]), ph_contest_days()
    if not top:
        send_message(OWNER_ID, render_body_text(f"👑 <b>Prize contest ended</b>\nPeriod: <code>{period}</code>\nNo OTP in this period."))
        return
    uid, count = top
    if count < target:
        send_message(OWNER_ID, render_body_text(
            f"👑 <b>Prize contest ended</b>\nPeriod: <code>{period}</code>\n#1: <code>{uid}</code> with <b>{count}</b> OTP\n"
            f"❌ Target <b>{target}</b> not reached, no prize paid."))
        return
    if not cfg["pay_on"] or reward <= 0:
        send_message(OWNER_ID, render_body_text(
            f"👑 <b>Prize contest ended</b>\nPeriod: <code>{period}</code>\nWinner: <code>{uid}</code> with <b>{count}</b> OTP\n"
            "ℹ️ Auto pay is OFF, nothing was paid."))
        return
    update_balance(int(uid), reward)
    send_message(int(uid), render_body_text(ph_fill(cfg["win_msg"], count=count, days=ph_days_bn(days), reward=ph_bn(f"{reward:g}"), target=ph_bn(target))))
    send_message(OWNER_ID, render_body_text(
        f"👑 <b>Prize paid</b>\nPeriod: <code>{period}</code>\nWinner: <code>{uid}</code>\nOTP: <b>{count}</b> (target {target})\nAmount: <b>{reward:g} TK</b>"))


def ph_worker():
    """One scheduler for the traffic report and the champion post. Last-sent times are saved, so a restart never double-posts."""
    while True:
        try:
            time.sleep(20)
            cfg = _ph()
            now_t = time.time()
            for key, action in (("traffic", ph_traffic_broadcast), ("champ", ph_champion_post)):
                part = cfg[key]
                if not part["on"] or now_t - float(part.get("last", 0)) < max(1, int(part["interval_min"])) * 60:
                    continue
                part["last"] = now_t
                save_db()
                threading.Thread(target=action, daemon=True).start()
        except Exception as exc:
            logger.error("ph_worker | %s", exc)


# ---------- admin control (Admin Panel > Premium Hub) ----------
def ph_view_text():
    c = _ph()
    onoff = lambda v: "🟢 ON" if v else "🔴 OFF"
    champ = ph_champion_now()
    return render_body_text(
        f"💎 <b>{ph_bold('PREMIUM HUB')}</b>\n━━━━━━━━━━━━━━\n"
        f"🔥 <b>Fire OTP animation:</b> {onoff(c['fire']['on'])}\n\n"
        f"📊 <b>Traffic auto post:</b> {onoff(c['traffic']['on'])}\n"
        f"⏱ Every <b>{c['traffic']['interval_min']} min</b> · Window <b>{c['traffic']['window_min']} min</b> · "
        f"Silent: <b>{'yes' if c['traffic']['silent'] else 'no'}</b>\n\n"
        f"🏆 <b>Champion post:</b> {onoff(c['champ']['on'])}\n"
        f"⏱ Every <b>{c['champ']['interval_min']} min</b>\n"
        f"💰 Prize <b>{c['champ']['reward']:g} TK</b> after <b>{ph_contest_days()} days</b> · Target <b>{c['champ']['target']} OTP</b> · "
        f"Auto pay: <b>{onoff(c['champ']['pay_on'])}</b>\n"
        f"👑 Today's #1: <b>{html.escape(champ['name'], quote=False) if champ else '—'}</b> · Contest day <b>{ph_contest_day_no()}/{ph_contest_days()}</b>\n\n"
        "<i>Traffic report uses only real OTP traffic. Nothing is posted when there is no traffic.</i>")


def ph_view_kb():
    c = _ph()
    t = lambda v: "ON" if v else "OFF"
    sty = lambda v: "success" if v else "danger"
    return {"inline_keyboard": [
        [{"text": f"Fire OTP: {t(c['fire']['on'])}", "callback_data": "ph_fire_t", "style": sty(c["fire"]["on"])},
         {"text": "Edit Fire Text", "callback_data": "ph_fire_txt", "style": "primary"}],
        [{"text": f"Traffic: {t(c['traffic']['on'])}", "callback_data": "ph_tr_t", "style": sty(c["traffic"]["on"])},
         {"text": f"Every {c['traffic']['interval_min']} min", "callback_data": "ph_tr_int", "style": "primary"}],
        [{"text": f"Window {c['traffic']['window_min']} min", "callback_data": "ph_tr_win", "style": "primary"},
         {"text": f"Silent: {'yes' if c['traffic']['silent'] else 'no'}", "callback_data": "ph_tr_sil", "style": "primary"}],
        [{"text": "Send Traffic Now", "callback_data": "ph_tr_now", "style": "success"},
         {"text": "Preview to me", "callback_data": "ph_tr_prev", "style": "primary"}],
        [{"text": f"Champion: {t(c['champ']['on'])}", "callback_data": "ph_ch_t", "style": sty(c["champ"]["on"])},
         {"text": f"Every {c['champ']['interval_min']} min", "callback_data": "ph_ch_int", "style": "primary"}],
        [{"text": f"Reward {c['champ']['reward']:g} TK", "callback_data": "ph_ch_rew", "style": "primary"},
         {"text": f"Period {ph_contest_days()} days", "callback_data": "ph_ch_days", "style": "primary"}],
        [{"text": f"OTP target {c['champ']['target']}", "callback_data": "ph_ch_tgt", "style": "primary"},
         {"text": f"Auto pay: {t(c['champ']['pay_on'])}", "callback_data": "ph_ch_pay", "style": sty(c["champ"]["pay_on"])}],
        [{"text": "Edit Caption", "callback_data": "ph_ch_cap", "style": "primary"},
         {"text": "Edit Win Message", "callback_data": "ph_ch_win", "style": "primary"}],
        [{"text": "Send Champion Now", "callback_data": "ph_ch_now", "style": "success"},
         {"text": "Preview to me", "callback_data": "ph_ch_prev", "style": "primary"}],
        [{"text": "Back", "callback_data": "back_to_admin", "style": "danger"}]]}


PH_PROMPTS = {
    "fire_txt": "✏️ Send the new fire animation text (HTML like <b>bold</b> allowed). Send <b>RESET</b> for the default.",
    "tr_int": "⏱ Send how often the traffic report is posted, in minutes (5 - 1440).",
    "tr_win": "📊 Send the traffic window in minutes (5 - 1440). The report counts only OTP traffic from this window.",
    "ch_int": "⏱ Send how often the champion is posted, in minutes (5 - 1440).",
    "ch_rew": "💰 Send the prize amount in TK (example: 200).",
    "ch_days": "📅 Send the contest length in days (1 - 30). This is also the weekly leaderboard period.",
    "ch_tgt": "🎯 Send the minimum OTP count the winner needs in the whole period (example: 550).",
    "ch_win": ("✏️ Send the new message the winner receives.\nPlaceholders: <code>{count}</code> <code>{days}</code> <code>{reward}</code> "
               "<code>{target}</code>\nSend <b>RESET</b> for the default."),
    "ch_cap": ("✏️ Send the new champion caption.\nPlaceholders: <code>{name}</code> <code>{username}</code> <code>{count}</code> "
               "<code>{day}</code> <code>{days}</code> <code>{days_en}</code> <code>{reward}</code> <code>{target}</code>\nSend <b>RESET</b> for the default."),
}


def ph_handle_input(chat_id, msg, state, text):
    """Typed answers for Premium Hub settings. Returns after editing the hub screen."""
    c, key = _ph(), state[len("wait_ph_"):]
    try:
        if text.strip().upper() == "RESET" and key in ("fire_txt", "ch_cap", "ch_win"):
            if key == "fire_txt": c["fire"]["text"] = PH_FIRE_TEXT
            elif key == "ch_cap": c["champ"]["caption"] = PH_CHAMP_CAPTION
            else: c["champ"]["win_msg"] = PH_WIN_MSG
        elif key == "fire_txt": c["fire"]["text"] = text.strip()[:600]
        elif key == "ch_cap": c["champ"]["caption"] = text.strip()[:900]
        elif key == "ch_win": c["champ"]["win_msg"] = text.strip()[:700]
        else:
            val = float(text.strip().replace(",", ""))
            if key == "tr_int": c["traffic"]["interval_min"] = int(max(5, min(val, 1440)))
            elif key == "tr_win": c["traffic"]["window_min"] = int(max(5, min(val, 1440)))
            elif key == "ch_int": c["champ"]["interval_min"] = int(max(5, min(val, 1440)))
            elif key == "ch_rew": c["champ"]["reward"] = round(max(0.0, val), 2)
            elif key == "ch_days": lb_config("weekly")["interval_hours"] = int(max(1, min(val, 30))) * 24
            elif key == "ch_tgt": c["champ"]["target"] = int(max(1, val))
    except ValueError:
        send_message(chat_id, render_body_text("❌ Please send a valid number."))
        return
    save_db()
    delete_message(chat_id, msg["message_id"])
    edit_message(chat_id, temp_data.get(chat_id, {}).get("msg_id"), ph_view_text(), reply_markup=ph_view_kb())
    user_states.pop(chat_id, None); temp_data.pop(chat_id, None)


def ph_handle_callback(chat_id, msg_id, data):
    c = _ph()
    if data == "ph_main":
        user_states.pop(chat_id, None); temp_data.pop(chat_id, None)
    elif data == "ph_fire_t": c["fire"]["on"] = not c["fire"]["on"]
    elif data == "ph_tr_t": c["traffic"]["on"] = not c["traffic"]["on"]; c["traffic"]["last"] = 0
    elif data == "ph_tr_sil": c["traffic"]["silent"] = not c["traffic"]["silent"]
    elif data == "ph_ch_t": c["champ"]["on"] = not c["champ"]["on"]; c["champ"]["last"] = 0
    elif data == "ph_ch_pay": c["champ"]["pay_on"] = not c["champ"]["pay_on"]
    elif data in ("ph_tr_now", "ph_tr_prev", "ph_ch_now", "ph_ch_prev"):
        preview = data.endswith("prev")
        def job():
            fn = ph_traffic_broadcast if data.startswith("ph_tr") else ph_champion_post
            res = fn(only_chat=chat_id) if preview else fn()
            note = {-1: "ℹ️ Nothing to post yet (no real traffic / no champion).", -2: "⏳ A previous broadcast is still running."}.get(
                res, f"✅ Sent to <b>{res}</b> user(s).")
            send_message(chat_id, render_body_text(note))
        threading.Thread(target=job, daemon=True).start()
        return
    elif data[3:] in PH_PROMPTS:
        user_states[chat_id] = "wait_ph_" + data[3:]
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text(PH_PROMPTS[data[3:]]),
                     reply_markup={"inline_keyboard": [[{"text": "Cancel", "callback_data": "ph_main", "style": "danger"}]]})
        return
    save_db()
    edit_message(chat_id, msg_id, ph_view_text(), reply_markup=ph_view_kb())


# ==========================================================================================
# API v1  -  "NUMBER & OTP API (StexSMS-compatible)" served by THIS bot
#
#   * Users press  GET API  (or send /api) in the bot  ->  Generate Key / Regenerate Key.
#   * Their own website / app / bot then calls  <BASE>/getnum, /otp, /success-otp, /balance, /ranges ...
#     with the header  mauthapi: <key>  (also X-API-Key, or ?key=).
#   * Every OTP that arrives on a number the user took through the API adds that range's rate to the user's
#     bot balance, and the number + OTP are also sent to the user's bot inbox (same as a normal bot number).
#   * Numbers come from the SAME sources the bot already uses: Voltx / StexSMS / every enabled Extra Panel,
#     and - new - the bot's own manually-added number stock (number_batches), so a range the admin has
#     already uploaded numbers for is served automatically with no extra setup.
#
# Server: standard library only (no new package). It listens on $PORT (Render) or $API_PORT, default 8080.
# Admin: System -> API Settings  (ON/OFF, public base URL, default rate, per-range rate, limits, revoke key,
#        and "Add From Added Numbers" to turn an already-uploaded service/country into a priced API range).
# ==========================================================================================
import secrets
import ipaddress
import socket
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit as _api_urlsplit, parse_qsl as _api_parse_qsl

API_V1_HOLD_SEC = 30 * 60          # a number stays linked to the API user for 30 minutes
API_V1_DEFAULTS = {
    "on": True,                    # API + GET API button
    "base_url": "",                # public address of this server, e.g. https://mybot.onrender.com
    "prefix": "tgz_",              # first letters of every new key
    "default_rate": 0.0,           # 0 = use the bot's normal OTP reward
    "rates": {},                   # range digits -> rate (longest matching range wins)
    "one_per_number": False,       # False = every different OTP on a number pays (as in the API document)
    "max_active": 0,               # 0 = no limit of numbers per key
    "sources": {},                 # source id -> False when switched OFF for the API only (missing = ON)
}

api_v1_lock = threading.RLock()
api_v1_cond = threading.Condition(api_v1_lock)   # wakes the "wait=" requests the moment an OTP arrives
api_v1_keys = {}          # user id -> {"user_id","key","created","regen"}
api_v1_key_index = {}     # key -> user id
api_v1_numbers = {}       # digits -> {"uid","exp","rate","range","pid","cb","raw","last","seen"}
api_v1_otps = {}          # user id -> deque of the last 50 OTP records
api_v1_fail = {}          # ip -> [timestamps of wrong keys]
api_v1_state = {"started": False, "public_base": ""}  # public_base learned from Host header / env (no admin needed)

API_V1_DOC_TEMPLATE = """NUMBER & OTP API  (StexSMS-compatible)
==========================================
Base URL : @@BASE@@
Your Key : @@KEY@@

AUTH   header  mauthapi: <your_api_key>      (also: X-API-Key header, or ?key=<your_api_key>)
FORMAT every response = { "meta": {"code","status"}, "data", "message", "rid" }
MONEY  every OTP that arrives on a number YOU took adds that range's rate to YOUR bot balance.
       The number and its OTP are also sent to your bot inbox automatically.
LIMITS none. Request as many numbers as you want. A number stays linked to you for 30 minutes.

----------------------------------------------------------------------
1) GET NUMBER           POST @@BASE@@/getnum
----------------------------------------------------------------------
Body: { "rid": "26134" }                  range digits WITHOUT the trailing XXX
Optional: "callback_url": "https://your-site.com/hook"   (OTP is pushed here instantly)
OK    : { "meta":{"code":200,"status":"ok"},
          "data":{ "full_number":"+447404333228", "national_number":"7404333228",
                   "no_plus_number":"447404333228", "country":"United Kingdom",
                   "operator":"EE", "rate":0.5 },
          "message":"number allocated", "rid":"..." }
Out of stock / unknown range -> meta.code 2946, status "not_found", data null  (HTTP 200, like StexSMS)

----------------------------------------------------------------------
2) GET OTP              GET @@BASE@@/otp?number=447404333228&wait=25
----------------------------------------------------------------------
wait = seconds (0-30). The request is held open and returns THE MOMENT the OTP arrives
(no polling loop needed => fastest). Without OTP in time: meta.status "waiting", data null.
OK    : data = { "number","otp","message","service","time" }

----------------------------------------------------------------------
3) LAST 50 OTPs         GET @@BASE@@/success-otp        (same shape as StexSMS)
----------------------------------------------------------------------
data = { "cached":false, "otps":[ {"otp_id","number","message","time","otp","service"} ] }

----------------------------------------------------------------------
4) BALANCE              GET @@BASE@@/balance
5) RANGES + RATES       GET @@BASE@@/ranges             data.ranges[] = {range, rate}
6) LIVE ACCESS          GET @@BASE@@/liveaccess         recently active services/ranges
7) CONSOLE (15 min)     GET @@BASE@@/console            recent hits (OTP digits masked)
----------------------------------------------------------------------

WEBHOOK (push, zero delay)
If getnum had callback_url, we POST JSON when the OTP arrives:
{ "event":"otp", "otp_id":"...", "number":"447404333228", "otp":"123456",
  "message":"...", "service":"TELEGRAM", "time":1779460000000 }
Only public http(s) URLs are accepted. Reply 2xx quickly.

ERRORS  400 bad request | 401 invalid key | 403 banned | 404 unknown/expired number | meta.code 2946 stock out

======================================================================
FASTEST PATTERN (any bot / app / website backend)
 1. POST /getnum              -> number
 2. GET  /otp?number=..&wait=25   (or webhook)  -> OTP
 Reuse one HTTP connection (keep-alive / Session) and run requests in parallel.
======================================================================

cURL
  curl -X POST @@BASE@@/getnum -H "mauthapi: @@KEY@@" -H "Content-Type: application/json" -d '{"rid":"26134"}'
  curl "@@BASE@@/otp?number=447404333228&wait=25" -H "mauthapi: @@KEY@@"

Python (requests, keep-alive)
  import requests
  s = requests.Session(); s.headers["mauthapi"] = "@@KEY@@"
  B = "@@BASE@@"
  r = s.post(B + "/getnum", json={"rid": "26134"}).json()
  if r["meta"]["code"] == 200:
      num = r["data"]["no_plus_number"]
      while True:
          o = s.get(B + "/otp", params={"number": num, "wait": 25}).json()
          if o["data"]:
              print(o["data"]["otp"]); break

Node.js (18+)
  const H = { mauthapi: "@@KEY@@", "Content-Type": "application/json" }, B = "@@BASE@@";
  const r = await (await fetch(B + "/getnum", { method: "POST", headers: H, body: JSON.stringify({ rid: "26134" }) })).json();
  if (r.meta.code === 200) {
    const num = r.data.no_plus_number;
    let o; do { o = await (await fetch(`${B}/otp?number=${num}&wait=25`, { headers: H })).json(); } while (!o.data);
    console.log(o.data.otp);
  }

PHP
  $B = "@@BASE@@"; $H = ["mauthapi: @@KEY@@", "Content-Type: application/json"];
  $c = curl_init("$B/getnum"); curl_setopt_array($c, [CURLOPT_POST=>1, CURLOPT_HTTPHEADER=>$H,
       CURLOPT_POSTFIELDS=>json_encode(["rid"=>"26134"]), CURLOPT_RETURNTRANSFER=>1]);
  $r = json_decode(curl_exec($c), true);
  if ($r["meta"]["code"] == 200) { $num = $r["data"]["no_plus_number"];
    do { $o = json_decode(file_get_contents("$B/otp?number=$num&wait=25", false,
         stream_context_create(["http"=>["header"=>"mauthapi: @@KEY@@"]])), true); } while (!$o["data"]);
    echo $o["data"]["otp"]; }

TELEGRAM BOT (python-telegram-bot / aiogram): in your /number handler call POST /getnum, send
  data.full_number to the user, then await GET /otp?wait=25 (use aiohttp) and send data.otp.

WEBSITE / APP: call these endpoints from YOUR BACKEND (never put the key in public JavaScript/app code,
  anyone could read it and spend your numbers). Your frontend talks to your backend, the backend talks to this API.
  (CORS is enabled for server-less tools, but keep the key private.)

Lost/leaked key? Bot -> GET API -> Regenerate Key (the old key dies instantly).
"""


# ---------------------------------------------------------------- settings
def api_v1_cfg():
    cfg = bot_settings.get("api_v1")
    if not isinstance(cfg, dict):
        cfg = bot_settings["api_v1"] = {}
    for k, v in API_V1_DEFAULTS.items():
        if k not in cfg:
            cfg[k] = deepcopy(v)
    if not isinstance(cfg.get("rates"), dict):
        cfg["rates"] = {}
    return cfg


def api_v1_enabled():
    return bool(api_v1_cfg().get("on", True))


def api_v1_normalize_base(raw):
    """Turn any host/URL string into https://host (no path, no trailing slash). Empty if unusable."""
    raw = str(raw or "").strip().strip('"').strip("'")
    if not raw or raw.lower() in ("none", "null", "-", "undefined"):
        return ""
    if "://" not in raw:
        raw = "https://" + raw
    try:
        u = _api_urlsplit(raw)
    except Exception:
        return ""
    host = (u.hostname or "").strip().lower()
    if not host:
        return ""
    if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1") or host.endswith(".local"):
        return ""
    try:
        ip = ipaddress.ip_address(host)
        if not ip.is_global:
            return ""
    except ValueError:
        pass  # real hostname
    scheme = u.scheme if u.scheme in ("http", "https") else "https"
    if scheme == "http" and (not u.port or u.port in (80, 443)):
        scheme = "https"
    if u.port and u.port not in (80, 443):
        return f"{scheme}://{host}:{u.port}"
    return f"{scheme}://{host}"


def api_v1_port():
    """Port of the API web server: SERVER_PORT (Zero-Bot) -> PORT (Render, Railway...) -> API_PORT -> 8080."""
    for key in ("SERVER_PORT", "PORT", "API_PORT"):
        try:
            val = int(str(os.environ.get(key) or "").strip())
            if 0 < val < 65536:
                return val
        except ValueError:
            pass
    return 8080


def api_v1_env_public_base():
    """Detect the public website URL from common hosting platforms - works on any host that injects env."""
    env = os.environ
    candidates = []
    for key in (
        "API_BASE_URL", "PUBLIC_URL", "PUBLIC_BASE_URL", "APP_URL", "WEB_URL",
        "BASE_URL", "SITE_URL", "ROOT_URL", "DOMAIN_URL", "HOST_URL",
    ):
        if env.get(key):
            candidates.append(env[key])
    for key in ("PUBLIC_DOMAIN", "DOMAIN", "APP_DOMAIN", "PRIMARY_DOMAIN", "VIRTUAL_HOST"):
        if env.get(key):
            candidates.append(env[key])
    for key in ("zeropsSubdomain", "ZEROPS_SUBDOMAIN", "zerops_subdomain"):
        if env.get(key):
            candidates.append(env[key])
    if env.get("RENDER_EXTERNAL_URL"):
        candidates.append(env["RENDER_EXTERNAL_URL"])
    for key in ("RAILWAY_PUBLIC_DOMAIN", "RAILWAY_STATIC_URL"):
        if env.get(key):
            candidates.append(env[key])
    if env.get("FLY_APP_NAME"):
        candidates.append(f"https://{env['FLY_APP_NAME']}.fly.dev")
    for key in ("KOYEB_PUBLIC_DOMAIN", "KOYEB_APP_DOMAIN"):
        if env.get(key):
            candidates.append(env[key])
    if env.get("HEROKU_APP_NAME"):
        candidates.append(f"https://{env['HEROKU_APP_NAME']}.herokuapp.com")
    if env.get("WEBSITE_HOSTNAME"):
        candidates.append(env["WEBSITE_HOSTNAME"])
    if env.get("COOLIFY_FQDN"):
        candidates.append(env["COOLIFY_FQDN"])
    if env.get("COOLIFY_URL"):
        candidates.append(env["COOLIFY_URL"])
    if env.get("CAPROVER_DOMAIN"):
        candidates.append(env["CAPROVER_DOMAIN"])
    for raw in candidates:
        base = api_v1_normalize_base(raw)
        if base:
            return base
    return ""


def api_v1_parse_forwarded(header):
    """RFC 7239 Forwarded: host=...;proto=... (first hop)."""
    host = proto = ""
    for part in str(header or "").split(","):
        for item in part.split(";"):
            item = item.strip()
            if "=" not in item:
                continue
            k, v = item.split("=", 1)
            k, v = k.strip().lower(), v.strip().strip('"')
            if k == "host" and not host:
                host = v
            elif k == "proto" and not proto:
                proto = v
        if host:
            break
    return host, proto


def api_v1_remember_public_base(host_header=None, proto_header=None, forwarded_header=None):
    """Learn the public URL from an incoming HTTP request - works on any reverse proxy / CDN / host."""
    host = ""
    proto = ""
    for h in (host_header,):
        if h:
            host = str(h).split(",")[0].strip()
            break
    proto = str(proto_header or "").split(",")[0].strip().lower()
    if not host or not proto:
        fh, fp = api_v1_parse_forwarded(forwarded_header)
        host = host or fh
        proto = proto or fp
    if not host:
        return
    if proto not in ("http", "https"):
        proto = "https"
    base = api_v1_normalize_base(f"{proto}://{host}")
    if not base:
        return
    with api_v1_lock:
        prev = api_v1_state.get("public_base")
        if prev != base:
            api_v1_state["public_base"] = base
            logger.info("API public base learned from request | %s", base)


def api_v1_base_url():
    """Public API base (.../api/v1). Fully automatic on any host - no admin setting required."""
    with api_v1_lock:
        learned = str(api_v1_state.get("public_base") or "").strip()
    env_base = api_v1_env_public_base()
    admin_base = api_v1_normalize_base(api_v1_cfg().get("base_url"))
    base = learned or env_base or admin_base
    if not base and FIREBASE_MODE == "offline":      # Termux / local test
        base = f"http://127.0.0.1:{api_v1_port()}"
    if not base:
        return ""
    if base.endswith("/api/v1"):
        return base
    return base.rstrip("/") + "/api/v1"


def api_v1_sources():
    """Every number source the API can use: [(id, label)]."""
    return [("voltx", "Voltx"), ("stex", "StexSMS")] + list(API_PROV_LABELS.items()) + [("local", "Added Numbers")]


def api_v1_src_on(pid):
    """False only when the admin switched this source OFF for the API (API Settings > API Sources)."""
    src = api_v1_cfg().get("sources")
    if isinstance(src, dict) and pid in src:
        return bool(src[pid])
    if pid in API_PROV_LABELS:                 # never touched in API Sources: follows the panel's own ON/OFF
        try:
            return bool(prov(pid)["on"])
        except Exception:
            return False
    return True


def api_v1_src_set(pid, on):
    src = api_v1_cfg().get("sources")
    if not isinstance(src, dict):
        src = api_v1_cfg()["sources"] = {}
    src[pid] = bool(on)


def api_v1_src_has_cred(pid):
    """Does this source have a key / login so it can really give numbers?"""
    try:
        if pid in ("voltx", "stex"):
            return bool(bot_settings.get(pid + "_keys"))
        if pid == "local":
            return True
        p = prov(pid)
        return bool(p.get("key") or p.get("login"))
    except Exception:
        return False


def api_v1_src_turn_on(pid):
    """API Sources switch ON = numbers really go out: the panel itself is switched ON too (its OTP listener needs that).
    Returns False when the panel has no key / login yet."""
    if pid in ("voltx", "stex", "local"):
        api_v1_src_set(pid, True)
        return True
    api_v1_src_set(pid, True)
    if not api_v1_src_has_cred(pid):
        return False
    prov(pid)["on"] = True
    return True


def api_v1_src_ready(pid):
    """Is the source itself usable in the bot (key set / panel ON)? Only for the admin screen hint."""
    try:
        if pid in ("voltx", "stex"):
            return bool(bot_settings.get(pid + "_keys"))
        if pid == "local":
            return any(b.get("numbers") for b in number_batches.values())
        return bool(prov(pid)["on"]) and api_v1_src_has_cred(pid)
    except Exception:
        return False


def api_v1_rate_for(rng):
    """Rate paid for one OTP on this range: custom range rate (longest match) -> API default rate -> bot OTP reward."""
    cfg = api_v1_cfg()
    rng = re.sub(r"\D", "", str(rng or ""))
    best = None
    for k, v in (cfg.get("rates") or {}).items():
        kd = re.sub(r"\D", "", str(k))
        if kd and rng.startswith(kd) and (best is None or len(kd) > len(best[0])):
            best = (kd, v)
    if best is not None:
        try:
            return max(0.0, float(best[1]))
        except (TypeError, ValueError):
            pass
    try:
        dflt = float(cfg.get("default_rate") or 0)
    except (TypeError, ValueError):
        dflt = 0.0
    if dflt > 0:
        return dflt
    try:
        return max(0.0, float(bot_settings.get("otp_reward", 0.0) or 0.0))
    except (TypeError, ValueError):
        return 0.0


# ---------------------------------------------------------------- keys
def api_v1_load_keys():
    found = {}
    try:
        if db:
            for doc in db.collection("api_keys").stream():
                d = doc.to_dict() or {}
                if str(doc.id).isdigit() and d.get("key"):
                    found[int(doc.id)] = d
    except Exception as exc:
        logger.error("API keys load failed | %s", exc)
    for uid, d in (bot_settings.get("api_v1_keys") or {}).items():     # used when no database is connected
        if str(uid).isdigit() and isinstance(d, dict) and d.get("key"):
            found.setdefault(int(uid), d)
    with api_v1_lock:
        api_v1_keys.clear()
        api_v1_key_index.clear()
        for uid, d in found.items():
            api_v1_keys[uid] = d
            api_v1_key_index[d["key"]] = uid
    return len(found)


def api_v1_store(uid, rec):
    if db:
        try:
            db.collection("api_keys").document(str(uid)).set(rec)
        except Exception as exc:
            logger.error("API key save failed | %s", exc)
    else:
        bot_settings.setdefault("api_v1_keys", {})[str(uid)] = rec
        save_local_db()


def api_v1_generate(uid):
    """New key for a user. The old key (if any) stops working at once."""
    prefix = re.sub(r"[^A-Za-z0-9_-]", "", str(api_v1_cfg().get("prefix") or ""))[:8]
    with api_v1_lock:
        old = api_v1_keys.get(uid) or {}
        had = bool(old.get("key"))
        if had:
            api_v1_key_index.pop(old["key"], None)
        while True:
            key = prefix + secrets.token_urlsafe(24)
            if key not in api_v1_key_index:
                break
        rec = {"user_id": uid, "key": key, "created": int(time.time()), "regen": int(old.get("regen", 0)) + (1 if had else 0)}
        api_v1_keys[uid] = rec
        api_v1_key_index[key] = uid
    api_v1_store(uid, rec)
    return key


def api_v1_revoke(uid):
    with api_v1_lock:
        old = api_v1_keys.pop(uid, None)
        if old and old.get("key"):
            api_v1_key_index.pop(old["key"], None)
    if old and old.get("key"):
        api_v1_store(uid, {"user_id": uid, "key": "", "revoked": int(time.time())})
        return True
    return False


def api_v1_key_of(uid):
    with api_v1_lock:
        return str((api_v1_keys.get(uid) or {}).get("key") or "")


def api_v1_auth(key):
    key = str(key or "").strip()
    if not key:
        return None
    with api_v1_lock:
        return api_v1_key_index.get(key)


# ---------------------------------------------------------------- numbers
def api_v1_public_url_ok(url):
    """Only public http(s) addresses are accepted for callback_url (no localhost / private network)."""
    try:
        u = _api_urlsplit(str(url))
        if u.scheme not in ("http", "https") or not u.hostname or len(str(url)) > 500:
            return False
        infos = socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
        if not infos:
            return False
        return all(ipaddress.ip_address(sa[0]).is_global for _f, _t, _p, _c, sa in infos)
    except Exception:
        return False


def api_v1_listed(svc_map, q):
    """Is q (or a longer / shorter form of it) one of the ranges of this {service:{country:[ranges]}} map?"""
    try:
        for cmap in (svc_map or {}).values():
            for rngs in (cmap or {}).values():
                for r in rngs or []:
                    d = re.sub(r"\D", "", str(r))
                    if d and (q.startswith(d) or d.startswith(q)):
                        return True
    except Exception:
        pass
    return False


def api_v1_upstream_getnum(base, key, q):
    try:
        res = requests.post(f"{base}/getnum", json={"rid": q}, headers={"mauthapi": key}, timeout=10)
        d = res.json()
        if d.get("meta", {}).get("code") == 200 and d.get("data"):
            data = d["data"]
            num = re.sub(r"\D", "", str(data.get("no_plus_number") or data.get("national_number") or ""))
            return num or None
    except Exception:
        pass
    return None


def api_v1_pick_local_batch(uid, q):
    """Fall back to the bot's own manually-added number stock (number_batches) when no external
    source has this range: the same consumption bookkeeping as the normal Get Number flow
    (number_history, shares, used_by, num_share), so API use and bot use never double-count."""
    try:
        with number_history_lock:
            pool = [(b_id, n) for b_id, b in number_batches.items()
                    for n in b.get("numbers", [])
                    if re.sub(r"\D", "", str(n.get("num") or "")).startswith(q)
                    and nh_key(n["num"]) not in number_history]
        random.shuffle(pool)
        for b_id, n_obj in pool:
            clean = re.sub(r"\D", "", str(n_obj["num"]))
            with number_history_lock:
                if nh_key(n_obj["num"]) in number_history:   # taken by someone else meanwhile
                    continue
                number_history[nh_key(n_obj["num"])] = {"s": "taken", "t": time.time(), "n": 0}
            n_obj["shares"] = n_obj.get("shares", 0) + 1
            n_obj.setdefault("used_by", []).append(uid)
            if n_obj["shares"] >= bot_settings.get("num_share", 1):
                n_obj["to_remove"] = True
                used_numbers_list.append(n_obj["num"])
                number_batches[b_id]["numbers"] = [x for x in number_batches[b_id]["numbers"] if not x.get("to_remove")]
            save_local_db()
            return clean
    except Exception as exc:
        logger.error("API getnum | local batches | %s", exc)
    return None


def api_v1_stex_like_getnum(pid, uid, q):
    """Stex / Voltx: number from one of its keys (only when the range is allowed for that source)."""
    keys = list(bot_settings.get(pid + "_keys") or [])
    if not keys:
        return None
    search = bot_settings.get("voltx_search_countries" if pid == "voltx" else "search_countries") or []
    if not (any(q.startswith(str(c)) for c in search if str(c)) or api_v1_listed(bot_settings.get(pid + "_services"), q)):
        return None
    random.shuffle(keys)
    base = VOLTX_BASE_URL if pid == "voltx" else STEX_BASE_URL
    owners = voltx_assigned_numbers if pid == "voltx" else stex_assigned_numbers
    for k in keys:
        n = api_v1_upstream_getnum(base, k, q)
        if n:
            owners[n] = uid
            return n
    return None


def api_v1_pick_number(uid, q):
    """Every source the admin left ON (Stex, Voltx and each ON extra panel) takes its turn: the order is
    shuffled for every request, and when one has no number the next one is tried. Sources switched OFF
    (API Settings > API Sources, or the panel itself OFF) are never used. The bot's own added numbers are
    the last fallback. Returns (number, source) or (None, None)."""
    sources = [p for p in ("voltx", "stex") if api_v1_src_on(p) and bot_settings.get(p + "_keys")]
    sources += [p for p in API_PROV_LABELS if api_v1_src_on(p) and prov(p)["on"]]
    random.shuffle(sources)
    deadline = time.time() + 25
    for pid in sources:
        if time.time() > deadline:
            break
        try:
            if pid in ("voltx", "stex"):
                n = api_v1_stex_like_getnum(pid, uid, q)
                if n:
                    return n, pid
            else:
                num, got = api_take_number(q, uid, only=pid, allowed={pid})
                if num:
                    return num, got or pid
        except Exception as exc:
            logger.error("API getnum | %s | %s: %s", pid, type(exc).__name__, exc)
    local = api_v1_pick_local_batch(uid, q) if api_v1_src_on("local") else None
    if local:
        return local, "local"
    return None, None


def api_v1_release_number(num):
    """The 30 minutes are over: give the number back the same way the bot does when a user changes number."""
    clean = re.sub(r"\D", "", str(num))
    try:
        for key in (num, clean):
            stex_assigned_numbers.pop(key, None)
        if clean in slv_rentals:
            threading.Thread(target=slv_cancel, args=(num,), daemon=True).start()
        if clean in arz_numbers:
            threading.Thread(target=arz_cancel, args=(num,), daemon=True).start()
        if clean in tmp_numbers:
            tmp_cancel(num)
        if clean in tx_numbers:
            tx_cancel(num)
        if clean in ivas_numbers:
            ivas_cancel(num)
        if clean in uni_numbers:
            uni_cancel(num)
        if clean in gts_numbers:
            gts_cancel(num)
        if clean in nex_numbers:
            nex_cancel(num)
    except Exception as exc:
        logger.error("API number release | %s", exc)


def api_v1_notify_number(uid, clean, country, rate):
    """The user also sees the number in their own bot chat (the OTP follows there too). Runs in a thread: the API never waits for Telegram."""
    try:
        text = ("📲 API NUMBER\n" + DIVIDER + "\n"
                f"☎️ +{clean}\n🌍 {html.escape(str(country))}\n"
                f"💰 Rate per OTP: {fmt_amount(rate)}\n"
                "⏳ Linked to you for 30 minutes. The OTP arrives here and through the API.")
        send_message(uid, text)    # plain text on purpose (render_body_text would make the first line bold)
    except Exception as exc:
        logger.error("API number notice | %s", exc)


def api_v1_do_getnum(uid, q, callback_url=""):
    """-> ("ok", data) | ("stock", None) | ("limit", None)"""
    global total_assigned_stats
    cfg = api_v1_cfg()
    now = time.time()
    try:
        cap = int(cfg.get("max_active") or 0)
    except (TypeError, ValueError):
        cap = 0
    if cap > 0:
        with api_v1_lock:
            active = sum(1 for i in api_v1_numbers.values() if i["uid"] == uid and i["exp"] > now)
        if active >= cap:
            return "limit", None
    num, pid = api_v1_pick_number(uid, q)
    clean = re.sub(r"\D", "", str(num or ""))
    if not clean:
        return "stock", None
    with api_v1_lock:
        total_assigned_stats += 1
    otp_window_reset([clean])
    rate = api_v1_rate_for(q)
    c = country_from_number(clean) or {}
    code = str(c.get("code") or "")
    national = clean[len(code):] if code and clean.startswith(code) else clean
    info = {"uid": uid, "exp": now + API_V1_HOLD_SEC, "rate": rate, "range": q, "pid": pid, "cb": callback_url or "",
            "raw": str(num), "last": None, "seen": set()}
    with api_v1_lock:
        api_v1_numbers[clean] = info
    save_local_db()
    threading.Thread(target=api_v1_notify_number, args=(uid, clean, c.get("name") or "Unknown", rate), daemon=True).start()
    return "ok", {"full_number": "+" + clean, "national_number": national, "no_plus_number": clean,
                  "country": c.get("name") or "Unknown", "operator": "", "rate": rate}


def api_v1_number_info(display_num, owner_id=None):
    """The API record of a number (None when it was not taken through the API, or the 30 minutes are
    over, or it belongs to someone else). Exact digits only - no fuzzy suffix matching, so two numbers
    that happen to share their last digits can never be confused with each other."""
    clean = re.sub(r"\D", "", str(display_num))
    if not clean:
        return None
    now = time.time()
    with api_v1_lock:
        info = api_v1_numbers.get(clean)
        if info is None or info["exp"] < now or (owner_id is not None and info["uid"] != owner_id):
            return None
        return info


def api_v1_accept_otp(info, otp):
    """True when this OTP is new for the number (the same OTP is never paid twice)."""
    otp = str(otp).strip()
    with api_v1_lock:
        if otp in info["seen"]:
            return False
        if api_v1_cfg().get("one_per_number") and info["seen"]:
            return False
        info["seen"].add(otp)
        return True


def api_v1_webhook(url, rec):
    payload = dict(rec)
    payload["event"] = "otp"
    for attempt in range(3):
        try:
            if not api_v1_public_url_ok(url):
                return
            r = requests.post(url, json=payload, timeout=6, allow_redirects=False)
            if 200 <= r.status_code < 300:
                return
        except Exception:
            pass
        time.sleep(1 + attempt)


def api_v1_on_otp(info, display_num, otp, msg_text, app_name):
    """Called by deliver_inbox_otp for a number taken through the API: keep the OTP, wake the waiting request, push the webhook."""
    clean = re.sub(r"\D", "", str(display_num))
    text = re.sub(r"<[^>]+>", "", html.unescape(str(msg_text or ""))).strip()
    rec = {"otp_id": uuid.uuid4().hex, "number": clean, "message": text, "time": int(time.time() * 1000),
           "otp": str(otp).strip(), "service": str(app_name or "").upper()}
    with api_v1_cond:
        info["last"] = rec
        api_v1_otps.setdefault(info["uid"], deque(maxlen=50)).appendleft(rec)
        api_v1_cond.notify_all()
    if info.get("cb"):
        threading.Thread(target=api_v1_webhook, args=(info["cb"], rec), daemon=True).start()


def api_v1_wait_otp(uid, number, wait):
    """-> ("ok", record) | ("waiting", None) | ("unknown", None). Held open until the OTP arrives or `wait` seconds pass."""
    clean = re.sub(r"\D", "", str(number or ""))
    deadline = time.time() + max(0.0, min(30.0, wait))
    with api_v1_cond:
        while True:
            info = api_v1_numbers.get(clean)
            if not info or info["uid"] != uid or info["exp"] < time.time():
                return "unknown", None
            if info.get("last"):
                return "ok", info["last"]
            left = deadline - time.time()
            if left <= 0:
                return "waiting", None
            api_v1_cond.wait(timeout=min(left, 1.0))


# ---------------------------------------------------------------- read-only data
def api_v1_batches_ranges():
    """{digit code: {"name": country, "count": numbers in stock}} derived from the bot's OWN
    manually-added number stock (number_batches) - used by the admin 'Add From Added Numbers' picker."""
    out = {}
    try:
        for b in number_batches.values():
            for n in b.get("numbers", []):
                num = re.sub(r"\D", "", str(n.get("num") or ""))
                if not num:
                    continue
                c = country_from_number(num) or {}
                code = str(c.get("code") or num[:3])
                row = out.setdefault(code, {"name": c.get("name") or b.get("country") or "Unknown", "count": 0})
                row["count"] += 1
    except Exception as exc:
        logger.error("API batches ranges | %s", exc)
    return out


def api_v1_all_ranges():
    """{range digits: country name} of every range the bot can hand out right now."""
    out = {}

    def add(svc_map, allowed=None):
        for cmap in (svc_map or {}).values():
            for country, rngs in (cmap or {}).items():
                for r in rngs or []:
                    d = re.sub(r"\D", "", str(r))
                    if not d or d in out:
                        continue
                    if allowed and not any(d.startswith(a) for a in allowed):
                        continue
                    out[d] = (country_from_number(d) or {}).get("name") or str(country)
    try:
        if bot_settings.get("stex_keys") and api_v1_src_on("stex"):
            add(bot_settings.get("stex_services"))
        if bot_settings.get("voltx_keys") and api_v1_src_on("voltx"):
            add(bot_settings.get("voltx_services"))
        for pid in tuple(API_PROV_LABELS):
            p = prov(pid)
            if p["on"] and api_v1_src_on(pid):
                add(p["services"], [re.sub(r"\D", "", str(c)) for c in p["search"]])
        if api_v1_src_on("local"):
            for code, row in api_v1_batches_ranges().items():
                out.setdefault(code, row["name"])
    except Exception as exc:
        logger.error("API ranges | %s", exc)
    return out


def api_v1_ranges_data():
    rows = [{"range": r, "rate": api_v1_rate_for(r), "country": c} for r, c in sorted(api_v1_all_ranges().items())]
    return {"ranges": rows, "count": len(rows)}


def api_v1_liveaccess_data():
    now = time.time()
    known = sorted(api_v1_all_ranges(), key=len, reverse=True)
    agg = {}
    for t in list(recent_traffic):
        try:
            ts = float(t.get("time", 0))
            if now - ts > 1800:
                continue
            num = re.sub(r"\D", "", str(t.get("number", "")))
            svc = str(t.get("service") or "Unknown")
            rng = next((r for r in known if num.startswith(r)), num[:5])
            a = agg.setdefault((svc, rng), {"service": svc, "range": rng, "country": (country_from_number(num) or {}).get("name") or "Unknown", "hits": 0, "last": 0})
            a["hits"] += 1
            a["last"] = max(a["last"], int(ts * 1000))
        except Exception:
            continue
    items = sorted(agg.values(), key=lambda a: (-a["hits"], -a["last"]))
    return {"items": items[:100], "window_minutes": 30}


def api_v1_console_data():
    now = time.time()
    rows = []
    for t in list(recent_traffic):
        try:
            ts = float(t.get("time", 0))
            if now - ts > 900:
                continue
            num = re.sub(r"\D", "", str(t.get("number", "")))
            rows.append({"time": int(ts * 1000), "number": f"{num[:4]}***{num[-3:]}" if len(num) > 8 else "***",
                         "service": str(t.get("service") or ""), "country": (country_from_number(num) or {}).get("name") or "",
                         "iso": str(t.get("iso") or ""), "otp": "******"})
        except Exception:
            continue
    rows.sort(key=lambda r: -r["time"])
    return {"hits": rows[:200], "window_minutes": 15}


# ---------------------------------------------------------------- HTTP server
def api_v1_fail_blocked(ip):
    now = time.time()
    with api_v1_lock:
        hits = [t for t in api_v1_fail.get(ip, []) if now - t < 60]
        api_v1_fail[ip] = hits
        return len(hits) >= 30


def api_v1_fail_note(ip):
    with api_v1_lock:
        api_v1_fail.setdefault(ip, []).append(time.time())


class _ApiV1Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "NumberAPI"
    sys_version = ""
    timeout = 60

    def log_message(self, fmt, *args):
        pass

    def _ip(self):
        fwd = self.headers.get("X-Forwarded-For", "")
        return (fwd.split(",")[0].strip() if fwd else self.client_address[0]) or "?"

    def _send(self, http_code, meta_code, status, data=None, message=""):
        body = json.dumps({"meta": {"code": meta_code, "status": status}, "data": data, "message": message, "rid": self._rid},
                          ensure_ascii=False).encode("utf-8")
        self.send_response(http_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "mauthapi, X-API-Key, Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_OPTIONS(self):
        self._rid = uuid.uuid4().hex[:12]
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "mauthapi, X-API-Key, Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):
        self._route("GET")

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def _read_body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0:
            return {}
        if n > 65536:
            self.close_connection = True
            return {}
        raw = self.rfile.read(n)
        try:
            body = json.loads(raw.decode("utf-8"))
            if isinstance(body, dict):
                return body
        except Exception:
            pass
        try:
            return dict(_api_parse_qsl(raw.decode("utf-8")))
        except Exception:
            return {}

    def _route(self, method):
        self._rid = uuid.uuid4().hex[:12]
        try:
            api_v1_remember_public_base(
                self.headers.get("X-Forwarded-Host")
                or self.headers.get("X-Original-Host")
                or self.headers.get("X-Host")
                or self.headers.get("Host"),
                self.headers.get("X-Forwarded-Proto")
                or self.headers.get("X-Forwarded-Scheme")
                or self.headers.get("X-Scheme"),
                self.headers.get("Forwarded"),
            )
            body = self._read_body() if method == "POST" else {}
            parts = _api_urlsplit(self.path)
            path = parts.path.rstrip("/") or "/"
            query = dict(_api_parse_qsl(parts.query))
            if path in ("/", "/health", "/api/v1/health"):
                return self._send(200, 200, "ok", {
                    "service": "number-otp-api",
                    "api": api_v1_enabled(),
                    "base": api_v1_base_url() or None,
                }, "alive")
            if not path.startswith("/api/v1/"):
                return self._send(404, 404, "not_found", None, "unknown path")
            ep = path[len("/api/v1/"):]
            if not api_v1_enabled():
                return self._send(503, 503, "disabled", None, "API is turned off")
            key = (self.headers.get("mauthapi") or self.headers.get("X-API-Key") or query.get("key") or "").strip()
            uid = api_v1_auth(key)
            if uid is None:
                ip = self._ip()
                if api_v1_fail_blocked(ip):
                    return self._send(429, 429, "too_many_requests", None, "too many wrong keys, wait a minute")
                api_v1_fail_note(ip)
                return self._send(401, 401, "unauthorized", None, "invalid key")
            if is_user_banned(uid):
                return self._send(403, 403, "banned", None, "account banned")
            self._dispatch(method, ep, uid, query, body)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception as exc:
            logger.error("API request failed | %s | %s: %s", self.path.split("?")[0], type(exc).__name__, exc)
            try:
                self._send(500, 500, "error", None, "server error")
            except Exception:
                self.close_connection = True

    def _dispatch(self, method, ep, uid, query, body):
        if ep == "getnum":
            if method != "POST":
                return self._send(405, 405, "method_not_allowed", None, "use POST")
            q = re.sub(r"\D", "", str(body.get("rid") or query.get("rid") or ""))
            if len(q) < 3:
                return self._send(400, 400, "bad_request", None, "rid (range digits) is required")
            cb = str(body.get("callback_url") or "").strip()
            if cb and not api_v1_public_url_ok(cb):
                return self._send(400, 400, "bad_request", None, "callback_url must be a public http(s) address")
            state, data = api_v1_do_getnum(uid, q, cb)
            if state == "ok":
                return self._send(200, 200, "ok", data, "number allocated")
            if state == "limit":
                return self._send(429, 429, "too_many_requests", None, "too many active numbers")
            return self._send(200, 2946, "not_found", None, "out of stock or unknown range")
        if ep == "otp":
            number = re.sub(r"\D", "", str(query.get("number") or body.get("number") or ""))
            if not number:
                return self._send(400, 400, "bad_request", None, "number is required")
            try:
                wait = float(query.get("wait") or 0)
            except ValueError:
                wait = 0.0
            state, rec = api_v1_wait_otp(uid, number, wait)
            if state == "unknown":
                return self._send(404, 404, "not_found", None, "unknown or expired number")
            if state == "waiting":
                return self._send(200, 200, "waiting", None, "no OTP yet")
            return self._send(200, 200, "ok", {"number": rec["number"], "otp": rec["otp"], "message": rec["message"],
                                               "service": rec["service"], "time": rec["time"]}, "otp received")
        if ep == "success-otp":
            with api_v1_lock:
                rows = list(api_v1_otps.get(uid, []))
            return self._send(200, 200, "ok", {"cached": False, "otps": rows[:50]}, "ok")
        if ep == "balance":
            bal = float(get_user(uid).get("balance", 0.0) or 0.0)
            return self._send(200, 200, "ok", {"balance": round(bal, 4), "currency": "BDT"}, "ok")
        if ep == "ranges":
            return self._send(200, 200, "ok", api_v1_ranges_data(), "ok")
        if ep == "liveaccess":
            return self._send(200, 200, "ok", api_v1_liveaccess_data(), "ok")
        if ep == "console":
            return self._send(200, 200, "ok", api_v1_console_data(), "ok")
        return self._send(404, 404, "not_found", None, "unknown endpoint")


def api_v1_server_thread():
    host = os.environ.get("API_HOST", "0.0.0.0")
    port = api_v1_port()

    class _Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True
        request_queue_size = 256

    try:
        server = _Server((host, port), _ApiV1Handler)
    except OSError as exc:
        logger.error("API server NOT started | %s:%s | %s (set another port in SERVER_PORT or API_PORT)", host, port, exc)
        return
    logger.info("API v1 server ready | %s:%s | base: %s", host, port, api_v1_base_url() or "(auto from host env / first request)")
    server.serve_forever(poll_interval=0.5)


def api_v1_janitor():
    while True:
        time.sleep(20)
        try:
            now = time.time()
            dead = []
            with api_v1_lock:
                for n, i in list(api_v1_numbers.items()):
                    if now > i["exp"]:
                        dead.append(api_v1_numbers.pop(n)["raw"])
                for ip in list(api_v1_fail):
                    if not [t for t in api_v1_fail[ip] if now - t < 60]:
                        api_v1_fail.pop(ip, None)
            for raw in dead:
                api_v1_release_number(raw)
        except Exception as exc:
            logger.error("API janitor | %s", exc)


def api_v1_start():
    if api_v1_state["started"]:
        return
    api_v1_state["started"] = True
    env_base = api_v1_env_public_base()
    with api_v1_lock:
        if not api_v1_state.get("public_base") and env_base:
            api_v1_state["public_base"] = env_base
    logger.info("API public base | %s", api_v1_state.get("public_base") or "(waiting for first request)")
    try:
        logger.info("API v1 keys loaded | %s", api_v1_load_keys())
    except Exception as exc:
        logger.error("API v1 keys load failed | %s", exc)
    threading.Thread(target=api_v1_janitor, daemon=True).start()
    threading.Thread(target=api_v1_server_thread, daemon=True).start()


# ---------------------------------------------------------------- bot screens: user
def api_v1_doc_text(key, base):
    return (API_V1_DOC_TEMPLATE
            .replace("@@BASE@@", base or "https://YOUR-SERVER/api/v1")
            .replace("@@KEY@@", key or "(press Generate Key in the bot first)"))


def api_v1_user_view(uid):
    key = api_v1_key_of(uid)
    base = api_v1_base_url()
    lines = ["🛡 <b>API DOCUMENT</b>", DIVIDER,
             "Get numbers and OTPs from your own website, app or bot.",
             f"🌐 Base URL: <code>{html.escape(base)}</code>" if base else "🌐 Base URL: <i>Waiting for hosting URL detection</i>",
             f"🔐 Your key: <code>{html.escape(key)}</code>" if key else "🔐 Your key: <i>none yet, press Generate Key</i>",
             DIVIDER,
             "⬆️⬇️ Header: <code>mauthapi: &lt;your_api_key&gt;</code>",
             "✨ <code>POST /getnum</code> → number",
             "✨ <code>GET /otp?number=..&amp;wait=25</code> → OTP",
             "✨ <code>/success-otp</code> · <code>/balance</code> · <code>/ranges</code> · <code>/liveaccess</code> · <code>/console</code>",
             "💰 Every OTP on a number you took adds that range's rate to your bot balance. The number and OTP also come to this inbox.",
             "⚠️ Keep the key on your server only. Never put it in public JavaScript or app code."]
    kb = []
    if key:
        kb.append([{"text": "Regenerate Key", "icon_custom_emoji_id": "5386367538735104399", "callback_data": "apiv1_regen", "style": "danger"},
                   {"text": "Full Document", "icon_custom_emoji_id": "5444856076954520455", "callback_data": "apiv1_doc", "style": "primary"}])
    else:
        kb.append([{"text": "Generate Key", "icon_custom_emoji_id": "5353022963132174959", "callback_data": "apiv1_gen", "style": "success"}])
    kb.append([{"text": "Close", "icon_custom_emoji_id": "6224185666704511761", "callback_data": "close_msg", "style": "danger"}])
    return render_body_text("\n".join(lines)), {"inline_keyboard": kb}


def api_v1_user_open(chat_id):
    if not api_v1_enabled():
        send_message(chat_id, render_body_text("🛡 <b>API DOCUMENT</b>\n\n❌ The API is turned off right now."))
        return
    t, k = api_v1_user_view(chat_id)
    send_message(chat_id, t, reply_markup=k)


def api_v1_user_callback(chat_id, msg_id, data, call):
    cid = call.get("id", "")
    if not api_v1_enabled():
        answer_callback(cid, "❌ The API is turned off right now.", show_alert=True)
        return
    if data == "apiv1_home":
        t, k = api_v1_user_view(chat_id)
        edit_message(chat_id, msg_id, t, reply_markup=k)
    elif data == "apiv1_gen":
        if not api_v1_key_of(chat_id):
            api_v1_generate(chat_id)
        t, k = api_v1_user_view(chat_id)
        edit_message(chat_id, msg_id, t, reply_markup=k)
    elif data == "apiv1_regen":
        kb = {"inline_keyboard": [[{"text": "Yes, regenerate", "icon_custom_emoji_id": "5386367538735104399", "callback_data": "apiv1_regen_yes", "style": "danger"},
                                   {"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "apiv1_home", "style": "primary"}]]}
        edit_message(chat_id, msg_id, render_body_text("⚠️ <b>Regenerate key?</b>\n\nThe old key stops working <b>instantly</b>. "
                                                         "Update it in your website / app / bot right after."), reply_markup=kb)
    elif data == "apiv1_regen_yes":
        api_v1_generate(chat_id)
        t, k = api_v1_user_view(chat_id)
        edit_message(chat_id, msg_id, t, reply_markup=k)
    elif data == "apiv1_doc":
        key = api_v1_key_of(chat_id)
        if not key:
            answer_callback(cid, "Generate a key first.", show_alert=True)
            return
        send_document(chat_id, "API_DOCUMENT.txt", api_v1_doc_text(key, api_v1_base_url()).encode("utf-8"))


# ---------------------------------------------------------------- bot screens: admin
def api_v1_admin_view():
    cfg = api_v1_cfg()
    with api_v1_lock:
        n_keys = len(api_v1_keys)
        n_nums = sum(1 for i in api_v1_numbers.values() if i["exp"] > time.time())
    try:
        dflt = float(cfg.get("default_rate") or 0)
    except (TypeError, ValueError):
        dflt = 0.0
    rates = cfg.get("rates") or {}
    rate_lines = "\n".join(f"• <code>{html.escape(str(k))}</code> → {fmt_amount(v)}" for k, v in list(rates.items())[:12]) or "none"
    try:
        cap = int(cfg.get("max_active") or 0)
    except (TypeError, ValueError):
        cap = 0
    on = bool(cfg.get("on", True))
    one = bool(cfg.get("one_per_number", False))
    text = (f"🛡 <b>API CONTROL</b>\n{DIVIDER}\nAPI: <b>{'ON' if on else 'OFF'}</b>\n"
            f"Base URL: <code>{html.escape(api_v1_base_url() or 'auto-detect pending')}</code>\n"
            f"Key prefix: <code>{html.escape(str(cfg.get('prefix') or ''))}</code>\n"
            f"Default rate: <b>{fmt_amount(dflt) if dflt > 0 else 'bot OTP reward (' + fmt_amount(bot_settings.get('otp_reward', 0)) + ')'}</b>\n"
            f"Max numbers per key: <b>{cap if cap else 'no limit'}</b>\n"
            f"One OTP per number: <b>{'ON' if one else 'OFF (every OTP pays)'}</b>\n"
            f"Keys issued: <b>{n_keys}</b> · Active API numbers: <b>{n_nums}</b>\n"
            f"Sources ON for API: <b>{sum(1 for s, _l in api_v1_sources() if api_v1_src_on(s))}/{len(api_v1_sources())}</b>\n{DIVIDER}\n"
            f"<b>Range rates</b> (longest match wins):\n{rate_lines}\n{DIVIDER}\n"
            "<i>Base URL is detected automatically from the host (Zerops / Render / Railway / env). The server listens on SERVER_PORT / PORT (default 8080).</i>")
    b = lambda t, cb, st="primary", ic="5353022963132174959": {"text": t, "icon_custom_emoji_id": ic, "callback_data": cb, "style": st}
    kb = [[b(f"API: {'ON' if on else 'OFF'}", "apiv1_adm_toggle", "success" if on else "danger", "6217575613251719126" if on else "6224185666704511761")],
          [b("API Sources ON / OFF", "apiv1_adm_src", "success", "5336972142066047577")],
          [b("Add From Added Numbers", "apiv1_adm_pick", "success", "6026239398650056451")],
          [b("Default Rate", "apiv1_adm_rate")],
          [b("Set Range Rate", "apiv1_adm_range", "success"), b("Remove Range Rate", "apiv1_adm_unrange", "danger", "5445267414562389170")],
          [b("Max Numbers / Key", "apiv1_adm_max"), b(f"One OTP/Number: {'ON' if one else 'OFF'}", "apiv1_adm_onep")],
          [b("Key Prefix", "apiv1_adm_prefix"), b("Revoke User Key", "apiv1_adm_revoke", "danger", "5445267414562389170")],
          [b("Back", "system_settings", "danger", "5267490665117275176")]]
    return text, {"inline_keyboard": kb}


def api_v1_admin_src_view():
    """One ON/OFF per number source, for the API only. OFF = no number from that source goes through the API."""
    kb, row = [], []
    for pid, label in api_v1_sources():
        on = api_v1_src_on(pid)
        warn = "" if api_v1_src_ready(pid) else " ·idle"
        row.append({"text": f"{label}: {'🟢 ON' if on else '🔴 OFF'}{warn}", "callback_data": f"apiv1_admsrc_{pid}",
                    "style": "success" if on else "danger"})
        if len(row) == 2:
            kb.append(row)
            row = []
    if row:
        kb.append(row)
    kb.append([{"text": "All ON", "callback_data": "apiv1_admsrc_allon", "style": "success"},
               {"text": "All OFF", "callback_data": "apiv1_admsrc_alloff", "style": "danger"}])
    kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "apiv1_adm", "style": "primary"}])
    text = ("🛡 <b>API SOURCES</b>\n" + DIVIDER + "\n"
            "One switch for every number source.\n"
            "🟢 ON = API numbers come from that source (its panel is switched ON in the bot too).\n"
            "🔴 OFF = no API number comes from that source. The bot's own Get Number is <b>not</b> changed.\n"
            "<i>·idle = the source has no key / login, or its panel was switched OFF in Extra API Panels.</i>")
    return render_body_text(text), {"inline_keyboard": kb}


def api_v1_admin_pick_view():
    """Shows the bot's own already-added number stock (number_batches), grouped by country code,
    so the admin can turn any of them into a priced API range with one tap - no typing needed."""
    rows = api_v1_batches_ranges()
    cfg = api_v1_cfg()
    kb = []
    if not rows:
        text = ("🛡 <b>Add From Added Numbers</b>\n" + DIVIDER +
                "\nNo manually-added numbers in stock right now. Upload numbers first (Panel Management), "
                "or use <b>Set Range Rate</b> to price a range from Voltx / StexSMS / an Extra Panel instead.")
    else:
        text = ("🛡 <b>Add From Added Numbers</b>\n" + DIVIDER +
                "\nTap any range below to make it available through the API at once, priced at the bot's "
                "normal OTP reward. Fine-tune the price afterwards with <b>Set Range Rate</b>.\n" + DIVIDER)
        for code, row in sorted(rows.items(), key=lambda kv: -kv[1]["count"])[:30]:
            already = code in (cfg.get("rates") or {})
            label = f"{row['name']} ({code}) · {row['count']} nums" + (" ✓" if already else "")
            kb.append([{"text": label, "icon_custom_emoji_id": "6217575613251719126" if already else "5353022963132174959",
                        "callback_data": f"apiv1_pickrng_{code}", "style": "success" if already else "primary"}])
    kb.append([{"text": "Back", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "apiv1_adm", "style": "danger"}])
    return render_body_text(text), {"inline_keyboard": kb}


API_V1_PROMPTS = {
    "base": ("wait_apiv1_base", "🌐 Send the <b>public address</b> of this server, for example <code>https://mybot.onrender.com</code>\nSend <code>-</code> to clear it."),
    "rate": ("wait_apiv1_rate", "💰 Send the <b>default rate</b> paid per OTP on API numbers (for example <code>0.5</code>).\nSend <code>0</code> to use the bot's normal OTP reward."),
    "range": ("wait_apiv1_range", "📍 Send the <b>range and its rate</b>, for example <code>26134 0.8</code>"),
    "unrange": ("wait_apiv1_unrange", "🗑 Send the <b>range digits</b> whose custom rate you want to remove."),
    "max": ("wait_apiv1_max", "🔢 Send the <b>maximum active numbers per key</b> (<code>0</code> = no limit)."),
    "prefix": ("wait_apiv1_prefix", "🔤 Send the <b>key prefix</b> (up to 8 letters, digits, _ or -), for example <code>tgz_</code>. Send <code>-</code> for no prefix.\nOld keys keep working."),
    "revoke": ("wait_apiv1_revoke", "🚫 Send the <b>Telegram user ID</b> whose API key must be deleted."),
}


def api_v1_admin_callback(chat_id, msg_id, data, call):
    cfg = api_v1_cfg()
    if data == "apiv1_adm_src" or data.startswith("apiv1_admsrc_"):
        arg = data[len("apiv1_admsrc_"):] if data.startswith("apiv1_admsrc_") else ""
        if arg in ("allon", "alloff"):
            for pid, _lbl in api_v1_sources():
                if arg == "allon":
                    api_v1_src_turn_on(pid)
                else:
                    api_v1_src_set(pid, False)
            save_db()
        elif arg in {pid for pid, _lbl in api_v1_sources()}:
            if api_v1_src_on(arg):
                api_v1_src_set(arg, False)
            elif not api_v1_src_turn_on(arg):
                try:
                    answer_callback(call["id"], "⚠️ This panel has no key / login yet. Add it in Extra API Panels first, then turn it ON.", show_alert=True)
                except Exception:
                    pass
            save_db()
        t, k = api_v1_admin_src_view()
        edit_message(chat_id, msg_id, t, reply_markup=k)
        return
    if data == "apiv1_adm_pick":
        t, k = api_v1_admin_pick_view()
        edit_message(chat_id, msg_id, t, reply_markup=k)
        return
    if data.startswith("apiv1_pickrng_"):
        code = data[len("apiv1_pickrng_"):]
        cfg.setdefault("rates", {})[code] = round(float(bot_settings.get("otp_reward", 0.0) or 0.0), 4)
        save_db()
        t, k = api_v1_admin_pick_view()
        edit_message(chat_id, msg_id, t, reply_markup=k)
        return
    action = data[len("apiv1_adm_"):] if data.startswith("apiv1_adm_") else ""
    if action in API_V1_PROMPTS:
        state, ask = API_V1_PROMPTS[action]
        user_states[chat_id] = state
        temp_data[chat_id] = {"msg_id": msg_id}
        edit_message(chat_id, msg_id, render_body_text(ask),
                     reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "apiv1_adm", "style": "danger"}]]})
        return
    if action == "toggle":
        cfg["on"] = not cfg.get("on", True)
        save_db()
    elif action == "onep":
        cfg["one_per_number"] = not cfg.get("one_per_number", False)
        save_db()
    user_states.pop(chat_id, None)
    temp_data.pop(chat_id, None)
    t, k = api_v1_admin_view()
    edit_message(chat_id, msg_id, t, reply_markup=k)


def api_v1_admin_input(chat_id, msg, state, text):
    """Admin typed a value for one of the API Control prompts."""
    cfg = api_v1_cfg()
    text = str(text or "").strip()
    note = ""
    try:
        if state == "wait_apiv1_base":
            if text == "-":
                cfg["base_url"] = ""
            elif re.match(r"^https?://[^\s]+$", text, re.I):
                cfg["base_url"] = text.rstrip("/")
            else:
                raise ValueError("The address must start with http:// or https://")
        elif state == "wait_apiv1_rate":
            cfg["default_rate"] = round(parse_amount(text), 4)
        elif state == "wait_apiv1_range":
            parts = text.split()
            rng = re.sub(r"\D", "", parts[0]) if parts else ""
            if len(rng) < 3 or len(parts) < 2:
                raise ValueError("Send it like this: 26134 0.8")
            cfg.setdefault("rates", {})[rng] = round(parse_amount(parts[1]), 4)
        elif state == "wait_apiv1_unrange":
            rng = re.sub(r"\D", "", text)
            if rng not in (cfg.get("rates") or {}):
                raise ValueError("That range has no custom rate.")
            cfg["rates"].pop(rng, None)
        elif state == "wait_apiv1_max":
            if not text.isdigit():
                raise ValueError("Send a whole number (0 = no limit).")
            cfg["max_active"] = int(text)
        elif state == "wait_apiv1_prefix":
            val = "" if text == "-" else text
            if not re.match(r"^[A-Za-z0-9_-]{0,8}$", val):
                raise ValueError("Use up to 8 letters, digits, _ or -.")
            cfg["prefix"] = val
        elif state == "wait_apiv1_revoke":
            if not text.isdigit():
                raise ValueError("Send the numeric Telegram user ID.")
            note = "\n\n✅ Key deleted." if api_v1_revoke(int(text)) else "\n\nℹ️ That user has no key."
        save_db()
    except ValueError as exc:
        send_message(chat_id, render_body_text(f"❌ {html.escape(str(exc))}"),
                     reply_markup={"inline_keyboard": [[{"text": "Cancel", "icon_custom_emoji_id": "5267490665117275176", "callback_data": "apiv1_adm", "style": "danger"}]]})
        return
    panel_msg = temp_data.get(chat_id, {}).get("msg_id")
    delete_message(chat_id, msg.get("message_id"))
    user_states.pop(chat_id, None)
    temp_data.pop(chat_id, None)
    t, k = api_v1_admin_view()
    edit_message(chat_id, panel_msg, t + note, reply_markup=k)


def api_v1_handle_callback(chat_id, msg_id, data, call):
    if data.startswith("apiv1_adm") or data.startswith("apiv1_pickrng_"):
        if not is_admin(chat_id):
            return
        if data == "apiv1_adm":
            user_states.pop(chat_id, None)
            temp_data.pop(chat_id, None)
            t, k = api_v1_admin_view()
            edit_message(chat_id, msg_id, t, reply_markup=k)
        else:
            api_v1_admin_callback(chat_id, msg_id, data, call)
        return
    api_v1_user_callback(chat_id, msg_id, data, call)


def main():
    global BOT_USERNAME, BOT_DISPLAY_NAME
    res = api_call("getMe")
    if res.get("ok"):
        BOT_USERNAME = res["result"]["username"]
        BOT_DISPLAY_NAME = BOT_NAME_OVERRIDE or res["result"].get("first_name") or BOT_DISPLAY_NAME
    logger.info('Starting bot | @%s | %s', BOT_USERNAME.lstrip('@'), BOT_DISPLAY_NAME)
    sync_flag_pack()
    sync_app_emojis()
    
    threading.Thread(target=panel_monitor_thread, daemon=True).start()
    threading.Thread(target=global_sms_listener, daemon=True).start()
    threading.Thread(target=voltx_sms_listener, daemon=True).start()
    threading.Thread(target=voltx_console_listener, daemon=True).start()
    threading.Thread(target=miah_listener, daemon=True).start()
    threading.Thread(target=mk_listener, daemon=True).start()
    threading.Thread(target=zenex_listener, daemon=True).start()
    threading.Thread(target=mino_listener, daemon=True).start()
    threading.Thread(target=zebra_listener, daemon=True).start()
    threading.Thread(target=slv_listener, daemon=True).start()
    threading.Thread(target=np_listener, daemon=True).start()
    threading.Thread(target=arz_listener, daemon=True).start()
    threading.Thread(target=tmp_listener, daemon=True).start()
    threading.Thread(target=tx_listener, daemon=True).start()
    threading.Thread(target=ivas_listener, daemon=True).start()
    threading.Thread(target=uni_listener, daemon=True).start()
    threading.Thread(target=gts_listener, daemon=True).start()
    threading.Thread(target=gts_pool_worker, daemon=True).start()
    threading.Thread(target=iprn_listener, daemon=True).start()
    threading.Thread(target=shark_listener, daemon=True).start()
    threading.Thread(target=ye_listener, daemon=True).start()
    threading.Thread(target=nex_listener, daemon=True).start()
    threading.Thread(target=nex_pool_worker, daemon=True).start()
    threading.Thread(target=daily_notice_thread, daemon=True).start()
    threading.Thread(target=fwd_worker, daemon=True).start()
    threading.Thread(target=demo_worker, daemon=True).start()
    threading.Thread(target=leaderboard_period_thread, daemon=True).start()
    threading.Thread(target=lb_live_thread, daemon=True).start()
    threading.Thread(target=ph_worker, daemon=True).start()
    threading.Thread(target=lambda: (lb_board_data(), lb_board_data(kind="daily")), daemon=True).start()  # warm up the leaderboards
    api_v1_start()   # NUMBER & OTP API server + API key generation (GET API button)
    logger.info('Background listeners started | Panel, Stex, Voltx and traffic')
    
    # 🌟 PRO-LEVEL FAST SYSTEM: 500 Workers Pool
    executor = ThreadPoolExecutor(max_workers=500)
    
    offset = None
    while True:
        try:
            payload = {"timeout": 50}
            if offset is not None:
                payload['offset'] = offset
            updates = api_call('getUpdates', payload, timeout=60)
            if updates and "result" in updates:
                offset = dispatch_updates(updates['result'], offset, executor)
            elif updates.get('error_code') == 409:
                logger.error('Polling conflict | Another bot poller or webhook is active. Stop the other deployment before restarting.')
                raise SystemExit(1)
            else:
                time.sleep(2)
        except Exception as e:
            logger.error('Polling loop error | %s', e)
            time.sleep(2)

if __name__ == "__main__":
    main()    
