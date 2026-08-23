"""
Telegram Exam Monitor
----------------------
Watches your Telegram channels/chats (including muted ones — mute is just a
notification setting, it does not affect API access) for messages from
teachers announcing exams, tries to figure out the exam date from free-form
text, and pushes detected exams to a shared jsonbin.io "bin" so your
Study Tracker app (running in the browser) can pick them up automatically.

SETUP
-----
1. Install dependencies:
     pip install telethon dateparser requests

2. Get Telegram API credentials (one-time, free):
     - Go to https://my.telegram.org -> API development tools
     - Create an app, copy the api_id and api_hash

3. Get a free jsonbin.io account:
     - Sign up at https://jsonbin.io
     - Create a new bin with initial content: []
     - Copy your X-Master-Key and the Bin ID

4. Fill in the CONFIG section below.

5. Run it:
     python exam_monitor.py
   First run will ask you to log in to Telegram (phone + code) once;
   after that it stays logged in via a local session file and keeps running,
   listening for new messages in real time.

6. Keep this running (e.g. in a terminal window, or as a background
   process / service) on your always-on computer.
"""

import asyncio
import json
import re
from datetime import datetime, date

import dateparser
from dateparser.search import search_dates
import requests
from telethon import TelegramClient, events

# ============ CONFIG — fill these in ============
API_ID = 35887221              # from my.telegram.org
API_HASH = "ec35616d93afcd00160292a01d34204c"     # from my.telegram.org
SESSION_NAME = "exam_monitor_session"

# Channels/chats to watch. Use @username, or the numeric chat id.
# Leave empty list to watch ALL chats you're a member of.
WATCHED_CHATS = []             # e.g. ["@my_class_channel", "@another_channel"]

JSONBIN_BIN_ID = "6a67ceeef5f4af5e29ca01a1"
JSONBIN_MASTER_KEY = "$2a$10$bi/rcC49hV5RqsrXJzbxOuy.Lkws023ecP.8lwtCVa/gIsV.JXPBS"
JSONBIN_URL = f"https://api.jsonbin.io/v3/b/{JSONBIN_BIN_ID}"
# ==================================================

EXAM_KEYWORDS = [
    # English
    "exam", "quiz", "test", "midterm", "final", "assessment",
    "examination", "written test", "oral exam", "evaluation",
    # Arabic
    "امتحان", "الامتحان", "امتحانات", "اختبار", "الاختبار", "اختبارات",
    "فحص", "تقييم", "كويز", "مذاكرة", "نصفي", "نهائي", "استحقاقي",
]


def looks_like_exam_announcement(text: str) -> bool:
    lowered = text.lower()
    return any(kw in lowered for kw in EXAM_KEYWORDS)


def extract_date(text: str):
    """Try to find a future-ish date (and time, if mentioned) in free-form text."""
    result = search_dates(
        text,
        languages=["ar", "en"],
        settings={
            "PREFER_DATES_FROM": "future",
            "RETURN_AS_TIMEZONE_AWARE": False,
        },
    )
    if not result:
        return None, None
    # Take the first date-like phrase found
    matched_text, dt = result[0]
    date_str = dt.date().isoformat()
    # Heuristic: only treat it as having a real time if the matched phrase
    # actually contains a time-like pattern, or the parsed time isn't midnight.
    has_time_pattern = bool(re.search(r'\d{1,2}\s*(:\d{2})?\s*(am|pm|ص|م)', matched_text, re.IGNORECASE))
    if has_time_pattern or (dt.hour != 0 or dt.minute != 0):
        time_str = dt.strftime("%H:%M")
    else:
        time_str = None
    return date_str, time_str


def guess_subject(text: str, chat_title: str) -> str:
    """Best-effort subject guess: use chat/channel title, or first line of text."""
    first_line = text.strip().split("\n")[0]
    if len(first_line) <= 60:
        return first_line
    return chat_title or "Exam"


def fetch_existing_exams():
    try:
        r = requests.get(
            JSONBIN_URL + "/latest",
            headers={"X-Master-Key": JSONBIN_MASTER_KEY},
            timeout=10,
        )
        r.raise_for_status()
        record = r.json().get("record", [])
        # jsonbin can return the array double-encoded as a string; unwrap it
        if isinstance(record, str):
            try:
                record = json.loads(record) if record.strip() else []
            except json.JSONDecodeError:
                record = []
        if not isinstance(record, list):
            record = []
        return record
    except Exception as e:
        print(f"[warn] could not fetch existing exams: {e}")
        return []


def push_exam(exam: dict):
    exams = fetch_existing_exams()
    # some malformed/legacy entries in the bin may not be dicts — skip those safely
    exams = [e for e in exams if isinstance(e, dict)]
    if any(e.get("id") == exam["id"] for e in exams):
        return
    exams.append(exam)
    try:
        r = requests.put(
            JSONBIN_URL,
            json=exams,
            headers={
                "Content-Type": "application/json",
                "X-Master-Key": JSONBIN_MASTER_KEY,
            },
            timeout=10,
        )
        r.raise_for_status()
        when = f"{exam['date']} {exam['time']}" if exam.get('time') else exam['date']
        print(f"[ok] pushed exam: {exam['subject']} on {when}")
    except Exception as e:
        print(f"[error] failed to push exam: {e}")


client = TelegramClient(SESSION_NAME, API_ID, API_HASH)

BACKFILL_DAYS = 3  # how many days back to scan on startup


async def backfill_recent_history():
    from datetime import timedelta
    cutoff = datetime.now().astimezone() - timedelta(days=BACKFILL_DAYS)
    print(f"[backfill] scanning messages from the last {BACKFILL_DAYS} day(s)...")

    dialogs = await client.get_dialogs()
    for dialog in dialogs:
        if WATCHED_CHATS and dialog.name not in WATCHED_CHATS and str(dialog.id) not in WATCHED_CHATS:
            continue
        async for message in client.iter_messages(dialog.id, offset_date=None, limit=200):
            if message.date < cutoff:
                break
            text = message.raw_text or ""
            if not text or not looks_like_exam_announcement(text):
                continue
            exam_date, exam_time = extract_date(text)
            if not exam_date:
                continue
            exam = {
                "id": f"{message.chat_id}-{message.id}",
                "subject": guess_subject(text, dialog.name or "Exam"),
                "date": exam_date,
                "time": exam_time,
                "channel": dialog.name,
                "raw_text": text[:300],
                "detected_at": datetime.now().isoformat(),
            }
            push_exam(exam)
    print("[backfill] done.")


@client.on(events.NewMessage(chats=WATCHED_CHATS or None))
async def handler(event):
    text = event.raw_text or ""
    if not text or not looks_like_exam_announcement(text):
        return

    chat = await event.get_chat()
    chat_title = getattr(chat, "title", None) or getattr(chat, "first_name", "") or "Unknown"

    exam_date, exam_time = extract_date(text)
    if not exam_date:
        print(f"[skip] exam keyword found but no date detected: {text[:80]!r}")
        return

    exam = {
        "id": f"{event.chat_id}-{event.id}",
        "subject": guess_subject(text, chat_title),
        "date": exam_date,
        "time": exam_time,
        "channel": chat_title,
        "raw_text": text[:300],
        "detected_at": datetime.now().isoformat(),
    }
    push_exam(exam)


async def main():
    await client.start()
    await backfill_recent_history()
    print("Exam monitor running. Watching:", WATCHED_CHATS or "ALL chats")
    await client.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
