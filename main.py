
import os
import re
import csv
import io
import socket
import sqlite3
import ipaddress
from datetime import datetime, timezone
from urllib.parse import urlparse, quote
from urllib.robotparser import RobotFileParser

import httpx
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import PlainTextResponse

# =========================
# CONFIGURATION
# =========================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
SETUP_KEY = os.getenv("SETUP_KEY", "").strip()

DATABASE = os.getenv(
    "DATABASE_PATH",
    "/tmp/sweet_bulk_index_bot.db"
)

NORMAL_UA = "SweetBulkIndexBot/3.0"
GOOGLEBOT_UA = (
    "Mozilla/5.0 (compatible; Googlebot/2.1; "
    "+http://www.google.com/bot.html)"
)

app = FastAPI(title="Sweet Bulk Index Bot 3.0")


# =========================
# DATABASE
# =========================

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

    # Upgrade older database tables safely
    existing = {
        row[1] for row in
        conn.execute("PRAGMA table_info(urls)").fetchall()
    }

    columns = {
        "robots": "TEXT",
        "noindex": "TEXT",
        "canonical": "TEXT",
        "google_status": "TEXT DEFAULT 'unknown'"
    }

    for name, definition in columns.items():
        if name not in existing:
            conn.execute(
                f"ALTER TABLE urls ADD COLUMN {name} {definition}"
            )

    conn.commit()
    return conn


def now():
    return datetime.now(timezone.utc).isoformat()


# =========================
# URL SECURITY
# =========================

def valid_url(value):
    try:
        p = urlparse(value.strip())

        if p.scheme not in ("http", "https"):
            return False

        if not p.hostname or p.username or p.password:
            return False

        port = p.port or (443 if p.scheme == "https" else 80)

        addresses = socket.getaddrinfo(
            p.hostname,
            port,
            type=socket.SOCK_STREAM
        )

        if not addresses:
            return False

        for item in addresses:
            ip = ipaddress.ip_address(item[4][0])

            if not ip.is_global:
                return False

        return True

    except Exception:
        return False


# =========================
# TELEGRAM
# =========================

async def telegram(method, payload=None, files=None):
    if not BOT_TOKEN:
        return None

    async with httpx.AsyncClient(timeout=30) as client:
        if files:
            response = await client.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
                data=payload or {},
                files=files
            )
        else:
            response = await client.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
                json=payload or {}
            )

        return response


async def send(chat_id, message):
    await telegram("sendMessage", {
        "chat_id": chat_id,
        "text": str(message)[:4000]
    })


async def send_csv(chat_id, content):
    data = content.encode("utf-8-sig")

    await telegram(
        "sendDocument",
        {"chat_id": chat_id},
        {
            "document": (
                "sweet_bulk_index_report.csv",
                data,
                "text/csv"
            )
        }
    )


# =========================
# URL MANAGEMENT
# =========================

def add_urls(chat_id, lines):
    added = 0
    skipped = 0

    conn = db()

    for line in lines[:500]:
        url = line.strip().strip("<>")

        if not valid_url(url):
            skipped += 1
            continue

        try:
            conn.execute(
                "INSERT INTO urls(chat_id, url) VALUES (?, ?)",
                (chat_id, url)
            )
            added += 1

        except sqlite3.IntegrityError:
            skipped += 1

    conn.commit()
    conn.close()

    return added, skipped


def save_result(chat_id, url, result):
    status = "checked" if result["code"] is not None else "error"

    conn = db()

    conn.execute("""
        UPDATE urls
        SET status=?,
            http_code=?,
            checked_at=?,
            robots=?,
            noindex=?,
            canonical=?
        WHERE chat_id=? AND url=?
    """, (
        status,
        result["code"],
        now(),
        result["robots"],
        result["noindex"],
        result["canonical"],
        chat_id,
        url
    ))

    conn.commit()
    conn.close()


# =========================
# ROBOTS.TXT CHECKER
# =========================

async def check_robots(url):
    parsed = urlparse(url)

    robots_url = (
        f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    )

    result = {
        "permission": "UNKNOWN",
        "sitemaps": []
    }

    if not valid_url(robots_url):
        return result

    try:
        async with httpx.AsyncClient(
            timeout=15,
            follow_redirects=False,
            headers={"User-Agent": NORMAL_UA}
        ) as client:

            response = await client.get(robots_url)

        if response.status_code == 404:
            result["permission"] = "ALLOWED"
            return result

        if response.status_code != 200:
            result["permission"] = (
                f"UNKNOWN (HTTP {response.status_code})"
            )
            return result

        parser = RobotFileParser()
        parser.set_url(robots_url)
        parser.parse(response.text.splitlines())

        allowed = parser.can_fetch(
            "Googlebot",
            url
        )

        result["permission"] = (
            "ALLOWED" if allowed else "DISALLOWED"
        )

        for line in response.text.splitlines():
            line = line.strip()

            if line.lower().startswith("sitemap:"):
                sitemap = line.split(":", 1)[1].strip()

                if sitemap.startswith(("http://", "https://")):
                    result["sitemaps"].append(sitemap)

    except Exception:
        result["permission"] = "UNKNOWN"

    return result


# =========================
# PAGE INSPECTOR
# =========================

async def inspect_url(url, user_agent=NORMAL_UA):

    result = {
        "code": None,
        "robots": "UNKNOWN",
        "noindex": "UNKNOWN",
        "canonical": "not found",
        "error": "",
        "sitemaps": []
    }

    if not valid_url(url):
        result["error"] = "Invalid or non-public URL"
        return result

    # Robots.txt check
    robots = await check_robots(url)

    result["robots"] = robots["permission"]
    result["sitemaps"] = robots["sitemaps"]

    # Page check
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

        # X-Robots-Tag
        x_robots = response.headers.get(
            "X-Robots-Tag", ""
        )

        if re.search(r"\bnoindex\b", x_robots, re.I):
            result["noindex"] = "NOINDEX in X-Robots-Tag"

        # Meta robots
        elif re.search(
            r'<meta\b(?=[^>]*\bname\s*=\s*["\'](?:robots|googlebot)["\'])'
            r'(?=[^>]*\bcontent\s*=\s*["\'][^"\']*noindex)[^>]*>',
            html,
            re.I
        ):
            result["noindex"] = "NOINDEX in meta tag"

        else:
            result["noindex"] = "No noindex found in scanned HTML"

        # Canonical
        canonical = re.search(
            r'<link\b[^>]*\brel\s*=\s*["\']canonical["\'][^>]*>',
            html,
            re.I
        )

        if canonical:
            href = re.search(
                r'\bhref\s*=\s*["\']([^"\']+)',
                canonical.group(0),
                re.I
            )

            if href:
                result["canonical"] = href.group(1)

    except Exception as exc:
        result["error"] = type(exc).__name__

    return result


# =========================
# GOOGLE SEARCH DISCOVERY
# =========================

def google_search_url(url):
    return (
        "https://www.google.com/search?q="
        + quote("site:" + url)
    )


async def discover_urls(chat_id):

    conn = db()

    rows = conn.execute(
        "SELECT url FROM urls WHERE chat_id=? "
        "ORDER BY id DESC LIMIT 10",
        (chat_id,)
    ).fetchall()

    conn.close()

    if not rows:
        return "আগে /add দিয়ে URL যোগ করুন।"

    output = ["Google Search Discovery:\n"]

    for (url,) in rows:
        output.append(
            f"URL: {url}\n"
            f"Search: {google_search_url(url)}"
        )

    output.append(
        "\nমনে রাখবেন: site: সার্চে ফল না পাওয়া "
        "মানে নিশ্চিতভাবে Not Indexed নয়।"
    )

    return "\n\n".join(output)


# =========================
# CRAWL QUEUE
# =========================

async def process_queue(chat_id, googlebot=False):

    conn = db()

    rows = conn.execute("""
        SELECT url FROM urls
        WHERE chat_id=? AND status='queued'
        ORDER BY id
        LIMIT 10
    """, (chat_id,)).fetchall()

    conn.close()

    if not rows:
        return "নতুন পরীক্ষার URL নেই। আগে /add দিয়ে URL যোগ করুন।"

    ua = GOOGLEBOT_UA if googlebot else NORMAL_UA

    results = []

    for (url,) in rows:

        result = await inspect_url(url, ua)

        save_result(chat_id, url, result)

        http_code = result["code"] or result["error"] or "FAILED"

        results.append(
            f"URL: {url}\n"
            f"HTTP: {http_code}\n"
            f"Googlebot Robots: {result['robots']}\n"
            f"Noindex: {result['noindex']}\n"
            f"Canonical: {result['canonical']}"
        )

    heading = (
        "Googlebot User-Agent পরীক্ষা সম্পন্ন:\n\n"
        if googlebot
        else "Crawl পরীক্ষা সম্পন্ন:\n\n"
    )

    return heading + "\n\n".join(results)


# =========================
# TELEGRAM COMMAND HANDLER
# =========================

async def handle_message(message):

    chat_id = message.get("chat", {}).get("id")
    text = (message.get("text") or "").strip()

    if not chat_id or not text:
        return

    first, _, rest = text.partition("\n")

    command_parts = first.split(maxsplit=1)
    command = command_parts[0].split("@")[0].lower()

    inline_arg = (
        command_parts[1] if len(command_parts) > 1 else ""
    )

    argument = inline_arg.strip()

    if rest.strip():
        argument = (
            argument + "\n" + rest.strip()
            if argument else rest.strip()
        )

    # START / HELP
    if command in ("/start", "/help"):

        await send(
            chat_id,
            "স্বাগতম Sweet Bulk Index Bot 3.0!\n\n"
            "কমান্ড তালিকা:\n\n"
            "/add - URL যোগ করুন\n"
            "/bulk - Bulk URL যোগ করুন\n"
            "/crawl - URL Crawl পরীক্ষা\n"
            "/googlebot - Googlebot Permission পরীক্ষা\n"
            "/discover - Google Search Discovery\n"
            "/indexstatus - Index Status Search\n"
            "/check URL - একটি URL পরীক্ষা\n"
            "/mark indexed URL - Indexed চিহ্নিত\n"
            "/mark not_indexed URL - Not Indexed চিহ্নিত\n"
            "/mark unknown URL - Unknown চিহ্নিত\n"
            "/recheck - পরীক্ষিত URL আবার Queue করুন\n"
            "/status - Queue Status\n"
            "/report - CSV Report\n\n"
            "সতর্কতা: Google Indexing নিশ্চিত করা যায় না।"
        )

    # ADD / BULK
    elif command in ("/add", "/bulk"):

        if not argument:
            await send(
                chat_id,
                "উদাহরণ:\n"
                "/add\n"
                "https://example.com/page1\n"
                "https://example.com/page2"
            )
            return

        added, skipped = add_urls(
            chat_id,
            argument.splitlines()
        )

        await send(
            chat_id,
            f"নতুন URL যোগ হয়েছে: {added}\n"
            f"বাদ/আগে ছিল: {skipped}"
        )

    # CRAWL
    elif command == "/crawl":

        result = await process_queue(
            chat_id,
            googlebot=False
        )

        await send(chat_id, result)

    # GOOGLEBOT
    elif command == "/googlebot":

        result = await process_queue(
            chat_id,
            googlebot=True
        )

        await send(
            chat_id,
            result +
            "\n\nনোট: এটি Googlebot User-Agent দিয়ে পরীক্ষা, "
            "প্রকৃত Googlebot Crawl নয়।"
        )

    # DISCOVER
    elif command in ("/discover", "/indexstatus"):

        result = await discover_urls(chat_id)
        await send(chat_id, result)

    # CHECK ONE URL
    elif command == "/check":

        url = argument.strip()

        if not valid_url(url):
            await send(
                chat_id,
                "ব্যবহার:\n/check https://example.com/"
            )
            return

        result = await inspect_url(url)

        await send(
            chat_id,
            f"URL: {url}\n"
            f"HTTP: {result['code'] or result['error']}\n"
            f"Googlebot Robots: {result['robots']}\n"
            f"Noindex: {result['noindex']}\n"
            f"Canonical: {result['canonical']}"
        )

    # MANUAL GOOGLE STATUS
    elif command == "/mark":

        parts = argument.split(maxsplit=1)

        if len(parts) != 2:
            await send(
                chat_id,
                "ব্যবহার:\n"
                "/mark indexed https://example.com/"
            )
            return

        mark = parts[0].lower()
        url = parts[1].strip()

        if mark not in (
            "indexed",
            "not_indexed",
            "unknown"
        ):
            await send(
                chat_id,
                "Status: indexed, not_indexed অথবা unknown"
            )
            return

        conn = db()

        cur = conn.execute(
            "UPDATE urls SET google_status=? "
            "WHERE chat_id=? AND url=?",
            (mark, chat_id, url)
        )

        conn.commit()
        changed = cur.rowcount
        conn.close()

        if changed:
            await send(chat_id, "Google Status আপডেট হয়েছে।")
        else:
            await send(
                chat_id,
                "URL তালিকায় পাওয়া যায়নি। আগে /add করুন।"
            )

    # RECHECK
    elif command == "/recheck":

        conn = db()

        cur = conn.execute("""
            UPDATE urls
            SET status='queued'
            WHERE chat_id=?
        """, (chat_id,))

        conn.commit()
        count = cur.rowcount
        conn.close()

        await send(
            chat_id,
            f"{count}টি URL আবার পরীক্ষার Queue-তে যোগ হয়েছে।\n"
            "এখন /crawl অথবা /googlebot পাঠান।"
        )

    # STATUS
    elif command == "/status":

        conn = db()

        total = conn.execute(
            "SELECT COUNT(*) FROM urls WHERE chat_id=?",
            (chat_id,)
        ).fetchone()[0]

        queued = conn.execute(
            "SELECT COUNT(*) FROM urls "
            "WHERE chat_id=? AND status='queued'",
            (chat_id,)
        ).fetchone()[0]

        checked = conn.execute(
            "SELECT COUNT(*) FROM urls "
            "WHERE chat_id=? AND status='checked'",
            (chat_id,)
        ).fetchone()[0]

        errors = conn.execute(
            "SELECT COUNT(*) FROM urls "
            "WHERE chat_id=? AND status='error'",
            (chat_id,)
        ).fetchone()[0]

        conn.close()

        await send(
            chat_id,
            f"Sweet Bulk Index Bot Status\n\n"
            f"মোট URL: {total}\n"
            f"অপেক্ষমাণ: {queued}\n"
            f"পরীক্ষিত: {checked}\n"
            f"ব্যর্থ: {errors}"
        )

    # CSV REPORT
    elif command == "/report":

        conn = db()

        rows = conn.execute("""
            SELECT
                url,
                status,
                http_code,
                checked_at,
                robots,
                noindex,
                canonical,
                google_status
            FROM urls
            WHERE chat_id=?
            ORDER BY id
        """, (chat_id,)).fetchall()

        conn.close()

        if not rows:
            await send(chat_id, "রিপোর্ট তৈরি করার মতো URL নেই।")
            return

        output = io.StringIO()
        writer = csv.writer(output)

        writer.writerow([
            "URL",
            "Check Status",
            "HTTP Code",
            "Checked At",
            "Googlebot Permission",
            "Noindex",
            "Canonical",
            "Google Index Status"
        ])

        writer.writerows(rows)

        await send_csv(chat_id, output.getvalue())

        await send(
            chat_id,
            f"CSV রিপোর্ট তৈরি হয়েছে।\nমোট URL: {len(rows)}"
        )

    else:

        await send(
            chat_id,
            "কমান্ড বুঝতে পারিনি। /help লিখুন।"
        )


# =========================
# WEB SERVER
# =========================

@app.get("/", response_class=PlainTextResponse)
async def home():
    return "Sweet Bulk Index Bot 3.0 is running."


@app.get("/health", response_class=PlainTextResponse)
async def health():
    return "OK"


@app.get("/setup-webhook/{key}")
async def setup_webhook(key: str, request: Request):

    if not SETUP_KEY or key != SETUP_KEY:
        raise HTTPException(
            status_code=403,
            detail="Forbidden"
        )

    if not BOT_TOKEN or not WEBHOOK_SECRET:
        raise HTTPException(
            status_code=500,
            detail="Missing environment variables"
        )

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
            "X-Telegram-Bot-Api-Secret-Token",
            ""
        )

        if received != WEBHOOK_SECRET:
            raise HTTPException(
                status_code=403,
                detail="Forbidden"
            )

    update = await request.json()
    message = update.get("message")

    if message:
        await handle_message(message)

    return {"ok": True}
