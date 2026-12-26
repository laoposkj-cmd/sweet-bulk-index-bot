
import os
import re
import csv
import io
import socket
import sqlite3
import ipaddress
from datetime import datetime, timezone
from urllib.parse import urlparse, quote

import httpx
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import PlainTextResponse

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
SETUP_KEY = os.getenv("SETUP_KEY", "").strip()
DATABASE = os.getenv("DATABASE_PATH", "/tmp/sweet_bulk_index_bot.db")

app = FastAPI(title="Sweet Bulk Index Bot")

NORMAL_UA = "SweetBulkIndexBot/2.0"
GOOGLEBOT_UA = (
    "Mozilla/5.0 (compatible; Googlebot/2.1; "
    "+http://www.google.com/bot.html)"
)


def db():
    conn = sqlite3.connect(DATABASE)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS urls (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            url TEXT NOT NULL,
            status TEXT DEFAULT 'queued',
            http_code INTEGER,
            checked_at TEXT,
            robots TEXT,
            noindex TEXT,
            canonical TEXT,
            google_status TEXT DEFAULT 'unknown',
            UNIQUE(chat_id, url)
        )
    """)
    conn.commit()
    return conn


def valid_url(value):
    try:
        p = urlparse(value.strip())
        if p.scheme not in ("http", "https") or not p.hostname:
            return False
        if p.username or p.password:
            return False
        if p.port and not (1 <= p.port <= 65535):
            return False

        addresses = socket.getaddrinfo(
            p.hostname, p.port or (443 if p.scheme == "https" else 80)
        )
        for item in addresses:
            ip = ipaddress.ip_address(item[4][0])
            if not ip.is_global:
                return False
        return bool(addresses)
    except Exception:
        return False


async def telegram(method, payload=None, files=None):
    if not BOT_TOKEN:
        return None
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
            data=payload if files else None,
            json=payload if not files else None,
            files=files
        )
        return response


async def send(chat_id, text):
    await telegram("sendMessage", {
        "chat_id": chat_id,
        "text": str(text)[:4000]
    })


async def send_csv(chat_id, content):
    data = content.encode("utf-8-sig")
    await telegram(
        "sendDocument",
        {"chat_id": chat_id},
        {"document": ("index_report.csv", data, "text/csv")}
    )


def add_urls(chat_id, lines):
    added, skipped = 0, 0
    conn = db()

    for line in lines:
        url = line.strip().strip("<>")
        if not valid_url(url):
            skipped += 1
            continue
        try:
            conn.execute(
                "INSERT INTO urls(chat_id,url) VALUES(?,?)",
                (chat_id, url)
            )
            added += 1
        except sqlite3.IntegrityError:
            skipped += 1

    conn.commit()
    conn.close()
    return added, skipped


async def inspect_url(url, user_agent=NORMAL_UA):
    result = {
        "code": None,
        "robots": "unknown",
        "noindex": "unknown",
        "canonical": "not found",
        "error": ""
    }

    if not valid_url(url):
        result["error"] = "Invalid or non-public URL"
        return result

    try:
        async with httpx.AsyncClient(
            timeout=20,
            follow_redirects=False,
            headers={"User-Agent": user_agent}
        ) as client:
            response = await client.get(url)

        result["code"] = response.status_code
        html = response.text[:1000000]
        lower = html.lower()

        if re.search(
            r'<meta[^>]+name=["\']robots["\'][^>]+content=["\'][^"\']*noindex',
            lower
        ) or re.search(
            r'<meta[^>]+content=["\'][^"\']*noindex[^"\']*["\'][^>]+name=["\']robots',
            lower
        ):
            result["noindex"] = "noindex found"
        else:
            result["noindex"] = "no noindex found in scanned HTML"

        match = re.search(
            r'<link[^>]+rel=["\']canonical["\'][^>]+href=["\']([^"\']+)',
            html,
            re.I
        )
        if not match:
            match = re.search(
                r'<link[^>]+href=["\']([^"\']+)["\'][^>]+rel=["\']canonical',
                html,
                re.I
            )
        if match:
            result["canonical"] = match.group(1)

        parsed = urlparse(url)
        robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"

        if valid_url(robots_url):
            async with httpx.AsyncClient(
                timeout=15,
                follow_redirects=False,
                headers={"User-Agent": user_agent}
            ) as client:
                rr = await client.get(robots_url)

            if rr.status_code == 200:
                result["robots"] = (
                    "robots.txt found; manual review needed"
                )
            elif rr.status_code == 404:
                result["robots"] = "robots.txt not found"
            else:
                result["robots"] = f"robots.txt HTTP {rr.status_code}"

    except Exception as exc:
        result["error"] = type(exc).__name__

    return result


async def handle_message(message):
    chat_id = message.get("chat", {}).get("id")
    text = (message.get("text") or "").strip()

    if not chat_id or not text:
        return

    first, _, rest = text.partition("\n")
    command = first.split("@")[0].lower()

    if command in ("/start", "/help"):
        await send(chat_id,
            "স্বাগতম Sweet Bulk Index Bot 2.0!\n\n"
            "কমান্ড:\n"
            "/add - URL যোগ করুন\n"
            "/bulk - একসঙ্গে অনেক URL যোগ করুন\n"
            "/crawl - সর্বোচ্চ ১০টি URL পরীক্ষা\n"
            "/googlebot - Googlebot User-Agent পরীক্ষা\n"
            "/discover - Google site: সার্চ লিংক\n"
            "/indexstatus - Index status লিংক\n"
            "/mark indexed URL - Indexed হিসেবে চিহ্নিত\n"
            "/mark not_indexed URL - Not indexed চিহ্নিত\n"
            "/mark unknown URL - Unknown চিহ্নিত\n"
            "/check URL - একটি URL পরীক্ষা\n"
            "/status - Queue অবস্থা\n"
            "/report - CSV রিপোর্ট\n\n"
            "সতর্কতা: এই বট Google indexing নিশ্চিত করে না।"
        )

    elif command in ("/add", "/bulk"):
        if not rest.strip():
            await send(chat_id,
                "উদাহরণ:\n/add\nhttps://example.com/page1\nhttps://example.com/page2"
            )
            return
        added, skipped = add_urls(chat_id, rest.splitlines()[:500])
        await send(chat_id,
            f"যোগ হয়েছে: {added}\nবাদ/আগে ছিল: {skipped}"
        )

    elif command in ("/crawl", "/googlebot"):
        ua = GOOGLEBOT_UA if command == "/googlebot" else NORMAL_UA
        conn = db()
        rows = conn.execute(
            "SELECT id,url FROM urls WHERE chat_id=? AND status='queued' "
            "ORDER BY id LIMIT 10",
            (chat_id,)
        ).fetchall()
        conn.close()

        if not rows:
            await send(chat_id, "নতুন পরীক্ষা করার URL নেই। আগে /add দিন।")
            return

        results = []
        for row_id, url in rows:
            data = await inspect_url(url, ua)
            code = data["code"]
            status = "checked" if code is not None else "error"

            conn = db()
            conn.execute("""
                UPDATE urls
                SET status=?, http_code=?, checked_at=?,
                    robots=?, noindex=?, canonical=?
                WHERE id=?
            """, (
                status,
                code,
                datetime.now(timezone.utc).isoformat(),
                data["robots"],
                data["noindex"],
                data["canonical"],
                row_id
            ))
            conn.commit()
            conn.close()

            results.append(
                f"URL: {url}\n"
                f"HTTP: {code or data['error']}\n"
                f"Robots: {data['robots']}\n"
                f"Noindex: {data['noindex']}\n"
                f"Canonical: {data['canonical']}"
            )

        heading = (
            "Googlebot User-Agent পরীক্ষা:\n\n"
            if command == "/googlebot"
            else "Crawl রিপোর্ট:\n\n"
        )
        await send(chat_id, heading + "\n\n".join(results))

    elif command in ("/discover", "/indexstatus"):
        conn = db()
        rows = conn.execute(
            "SELECT url FROM urls WHERE chat_id=? ORDER BY id DESC LIMIT 10",
            (chat_id,)
        ).fetchall()
        conn.close()

        if not rows:
            await send(chat_id, "আগে /add দিয়ে URL যোগ করুন।")
            return

        links = []
        for (url,) in rows:
            search_url = (
                "https://www.google.com/search?q="
                + quote("site:" + url)
            )
            links.append(url + "\n" + search_url)

        await send(
            chat_id,
            "Google site: সার্চ লিংক:\n\n" + "\n\n".join(links)
            + "\n\nসার্চে ফল না পাওয়া মানেই নিশ্চিতভাবে Not Indexed নয়।"
        )

    elif command == "/mark":
        parts = rest.split(maxsplit=1)
        if len(parts) != 2:
            await send(chat_id,
                "ব্যবহার:\n/mark indexed https://example.com/page"
            )
            return

        mark = parts[0].lower()
        url = parts[1].strip()

        if mark not in ("indexed", "not_indexed", "unknown"):
            await send(chat_id, "ব্যবহার: indexed, not_indexed অথবা unknown")
            return

        conn = db()
        cur = conn.execute(
            "UPDATE urls SET google_status=? WHERE chat_id=? AND url=?",
            (mark, chat_id, url)
        )
        conn.commit()
        changed = cur.rowcount
        conn.close()

        await send(chat_id,
            "স্ট্যাটাস আপডেট হয়েছে।" if changed
            else "এই URL তালিকায় নেই। আগে /add করুন।"
        )

    elif command == "/check":
        url = rest.strip()
        if not valid_url(url):
            await send(chat_id, "ব্যবহার: /check https://example.com")
            return

        data = await inspect_url(url)
        await send(chat_id,
            f"URL: {url}\n"
            f"HTTP: {data['code'] or data['error']}\n"
            f"Robots: {data['robots']}\n"
            f"Noindex: {data['noindex']}\n"
            f"Canonical: {data['canonical']}"
        )

    elif command == "/status":
        conn = db()
        total = conn.execute(
            "SELECT COUNT(*) FROM urls WHERE chat_id=?", (chat_id,)
        ).fetchone()[0]
        queued = conn.execute(
            "SELECT COUNT(*) FROM urls WHERE chat_id=? AND status='queued'",
            (chat_id,)
        ).fetchone()[0]
        checked = conn.execute(
            "SELECT COUNT(*) FROM urls WHERE chat_id=? AND status='checked'",
            (chat_id,)
        ).fetchone()[0]
        errors = conn.execute(
            "SELECT COUNT(*) FROM urls WHERE chat_id=? AND status='error'",
            (chat_id,)
        ).fetchone()[0]
        conn.close()

        await send(chat_id,
            f"মোট URL: {total}\n"
            f"অপেক্ষমাণ: {queued}\n"
            f"পরীক্ষিত: {checked}\n"
            f"ব্যর্থ: {errors}"
        )

    elif command == "/report":
        conn = db()
        rows = conn.execute("""
            SELECT url, status, http_code, checked_at, robots,
                   noindex, canonical, google_status
            FROM urls WHERE chat_id=? ORDER BY id
        """, (chat_id,)).fetchall()
        conn.close()

        if not rows:
            await send(chat_id, "কোনো রিপোর্ট নেই।")
            return

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "URL", "Check Status", "HTTP Code", "Checked At",
            "Robots", "Noindex", "Canonical", "Google Status"
        ])
        writer.writerows(rows)

        await send_csv(chat_id, output.getvalue())
        await send(chat_id, f"CSV রিপোর্ট তৈরি হয়েছে। মোট URL: {len(rows)}")

    else:
        await send(chat_id, "কমান্ড বুঝতে পারিনি। /help লিখুন।")


@app.get("/", response_class=PlainTextResponse)
async def home():
    return "Sweet Bulk Index Bot 2.0 is running."


@app.get("/health", response_class=PlainTextResponse)
async def health():
    return "OK"


@app.get("/setup-webhook/{key}")
async def setup_webhook(key: str, request: Request):
    if not SETUP_KEY or key != SETUP_KEY:
        raise HTTPException(status_code=403, detail="Forbidden")

    if not BOT_TOKEN or not WEBHOOK_SECRET:
        raise HTTPException(status_code=500, detail="Missing environment variables")

    base_url = str(request.base_url).rstrip("/")
    webhook_url = f"{base_url}/telegram/webhook"

    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/setWebhook",
            json={
                "url": webhook_url,
                "secret_token": WEBHOOK_SECRET,
                "allowed_updates": ["message"]
            }
        )

    return response.json()


@app.post("/telegram/webhook")
async def telegram_webhook(request: Request):
    if WEBHOOK_SECRET:
        received = request.headers.get(
            "X-Telegram-Bot-Api-Secret-Token", ""
        )
        if received != WEBHOOK_SECRET:
            raise HTTPException(status_code=403, detail="Forbidden")

    update = await request.json()
    message = update.get("message")

    if message:
        await handle_message(message)

    return {"ok": True}
