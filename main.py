import os
import sqlite3
from datetime import datetime, timezone
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import PlainTextResponse

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
SETUP_KEY = os.getenv("SETUP_KEY", "").strip()
DATABASE = os.getenv("DATABASE_PATH", "/tmp/sweet_bulk_index_bot.db")

app = FastAPI(title="Sweet Bulk Index Bot")

def db():
    conn = sqlite3.connect(DATABASE)
    conn.execute("""CREATE TABLE IF NOT EXISTS urls (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id INTEGER NOT NULL,
        url TEXT NOT NULL,
        status TEXT DEFAULT 'queued',
        http_code INTEGER,
        checked_at TEXT,
        UNIQUE(chat_id, url)
    )""")
    return conn

def valid_url(value):
    try:
        p = urlparse(value.strip())
        return p.scheme in ("http", "https") and bool(p.netloc)
    except Exception:
        return False

async def telegram(method, payload):
    if not BOT_TOKEN:
        return
    async with httpx.AsyncClient(timeout=20) as client:
        await client.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", json=payload)

async def send(chat_id, text):
    await telegram("sendMessage", {"chat_id": chat_id, "text": text})

def add_urls(chat_id, lines):
    added, skipped = 0, 0
    conn = db()
    for line in lines:
        url = line.strip().strip("<>")
        if not valid_url(url):
            skipped += 1
            continue
        try:
            conn.execute("INSERT INTO urls(chat_id,url) VALUES(?,?)", (chat_id, url))
            added += 1
        except sqlite3.IntegrityError:
            skipped += 1
    conn.commit()
    conn.close()
    return added, skipped

async def handle_message(message):
    chat = message.get("chat", {})
    chat_id = chat.get("id")
    text = (message.get("text") or "").strip()
    if not chat_id or not text:
        return
    first, _, rest = text.partition("\n")
    command = first.split("@")[0].lower()

    if command in ("/start", "/help"):
        await send(chat_id,
            "স্বাগতম Sweet Bulk Index Bot-এ!\n\n"
            "ব্যবহার:\n"
            "/add এর পর URL দিন (প্রতি লাইনে একটি)\n"
            "/bulk একইভাবে একাধিক URL যোগ করুন\n"
            "/status - Queue-এর অবস্থা\n"
            "/crawl - সর্বোচ্চ ১০টি URL-এর HTTP status পরীক্ষা\n"
            "/check URL - একটি URL পরীক্ষা\n"
            "/report - রিপোর্ট\n\n"
            "নোট: এই বট URL-এর HTTP response পরীক্ষা করে। Google-এ index করাতে বা index নিশ্চিত করতে পারে না।")
    elif command in ("/add", "/bulk"):
        urls_text = rest.strip()
        if not urls_text:
            await send(chat_id, "উদাহরণ:\n/add\nhttps://example.com/page1\nhttps://example.com/page2")
            return
        added, skipped = add_urls(chat_id, urls_text.splitlines()[:500])
        await send(chat_id, f"যোগ হয়েছে: {added}টি\nবাদ/আগে ছিল: {skipped}টি")
    elif command == "/status":
        conn = db()
        total = conn.execute("SELECT COUNT(*) FROM urls WHERE chat_id=?", (chat_id,)).fetchone()[0]
        queued = conn.execute("SELECT COUNT(*) FROM urls WHERE chat_id=? AND status='queued'", (chat_id,)).fetchone()[0]
        checked = total - queued
        conn.close()
        await send(chat_id, f"মোট URL: {total}\nঅপেক্ষমাণ: {queued}\nপরীক্ষা হয়েছে: {checked}")
    elif command == "/crawl":
        conn = db()
        rows = conn.execute("SELECT id,url FROM urls WHERE chat_id=? AND status='queued' ORDER BY id LIMIT 10", (chat_id,)).fetchall()
        conn.close()
        if not rows:
            await send(chat_id, "পরীক্ষার জন্য নতুন URL নেই। আগে /add দিয়ে URL যোগ করুন।")
            return
        results = []
        async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers={"User-Agent": "SweetBulkIndexBot/1.0"}) as client:
            for row_id, url in rows:
                code, status = None, "error"
                try:
                    response = await client.get(url)
                    code = response.status_code
                    status = "checked"
                except Exception:
                    pass
                conn = db()
                conn.execute("UPDATE urls SET status=?,http_code=?,checked_at=? WHERE id=?",
                             (status, code, datetime.now(timezone.utc).isoformat(), row_id))
                conn.commit()
                conn.close()
                results.append(f"{code if code is not None else 'ব্যর্থ'} — {url}")
        await send(chat_id, "HTTP পরীক্ষা সম্পন্ন:\n" + "\n".join(results))
    elif command == "/check":
        url = rest.strip()
        if not valid_url(url):
            await send(chat_id, "ব্যবহার: /check https://example.com")
            return
        try:
            async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
                response = await client.get(url, headers={"User-Agent": "SweetBulkIndexBot/1.0"})
            await send(chat_id, f"HTTP Status: {response.status_code}\nURL: {url}")
        except Exception as exc:
            await send(chat_id, f"URL পরীক্ষা করা যায়নি: {type(exc).__name__}")
    elif command == "/report":
        conn = db()
        rows = conn.execute(
            "SELECT status, COUNT(*) FROM urls WHERE chat_id=? GROUP BY status", (chat_id,)
        ).fetchall()
        total = conn.execute("SELECT COUNT(*) FROM urls WHERE chat_id=?", (chat_id,)).fetchone()[0]
        conn.close()
        counts = dict(rows)
        await send(chat_id, f"রিপোর্ট\nমোট: {total}\nঅপেক্ষমাণ: {counts.get('queued',0)}\nপরীক্ষিত: {counts.get('checked',0)}\nব্যর্থ: {counts.get('error',0)}")
    else:
        await send(chat_id, "কমান্ড বুঝতে পারিনি। /help লিখুন।")

@app.get("/", response_class=PlainTextResponse)
async def home():
    return "Sweet Bulk Index Bot is running."

@app.get("/health", response_class=PlainTextResponse)
async def health():
    return "OK"

@app.get("/setup-webhook/{key}")
async def setup_webhook(key: str, request: Request):
    if not SETUP_KEY or key != SETUP_KEY:
        raise HTTPException(status_code=403, detail="Forbidden")
    if not BOT_TOKEN or not WEBHOOK_SECRET:
        raise HTTPException(status_code=500, detail="Missing BOT_TOKEN or WEBHOOK_SECRET")
    base_url = str(request.base_url).rstrip("/")
    webhook_url = f"{base_url}/telegram/webhook"
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/setWebhook",
            json={"url": webhook_url, "secret_token": WEBHOOK_SECRET, "allowed_updates": ["message"]}
        )
    return response.json()

@app.post("/telegram/webhook")
async def telegram_webhook(request: Request):
    if WEBHOOK_SECRET:
        received = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if received != WEBHOOK_SECRET:
            raise HTTPException(status_code=403, detail="Forbidden")
    update = await request.json()
    message = update.get("message")
    if message:
        await handle_message(message)
    return {"ok": True}
