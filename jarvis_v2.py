"""
Jarvis-Bhaiya v2: Unified bot.

One long-running process that handles everything:
  - Listens for your voice dumps (any text message you send to the bot)
    and appends them to your Google Sheet
  - Runs the morning briefing at your configured BRIEFING_HOUR
  - Handles approval button taps with final confirmation before executing
  - Executes approved actions (send email, create calendar event, open browser)

Run it once:
    python jarvis_v2.py

Keep it running. That's it. One terminal window, one bot, the full loop.
"""

import os
import json
import time
import base64
import webbrowser
import threading
from datetime import datetime, timedelta
from email.mime.text import MIMEText

import requests
from dotenv import load_dotenv
from anthropic import Anthropic
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaInMemoryUpload

# ---------- CONFIG ----------
load_dotenv()

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
SHEET_ID = os.getenv("VOICE_DUMP_SHEET_ID")
DRAFTS_FOLDER_ID = os.getenv("DRAFTS_FOLDER_ID")
BRIEFING_HOUR = int(os.getenv("BRIEFING_HOUR", "7"))
BRIEFING_MINUTE = int(os.getenv("BRIEFING_MINUTE", "0"))

# ElevenLabs voice (optional — falls back to text-only if not configured)
ELEVENLABS_API_KEY = os.getenv("ELEVENLABS_API_KEY")
ELEVENLABS_VOICE_ID = os.getenv("ELEVENLABS_VOICE_ID")
VOICE_ENABLED = bool(ELEVENLABS_API_KEY and ELEVENLABS_VOICE_ID)

SCOPES = [
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

CREDENTIALS_FILE = "credentials.json"
TOKEN_FILE = "token.json"

claude = Anthropic(api_key=ANTHROPIC_API_KEY)

# ---------- SHARED STATE ----------
# These are populated when the morning briefing runs, and read by the
# button-tap handler.
current_priorities = []
awaiting_final_confirm = {}


# ---------- GOOGLE AUTH ----------
def get_google_creds():
    """OAuth flow. First run opens browser; subsequent runs use cached token."""
    creds = None
    if os.path.exists(TOKEN_FILE):
        creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(CREDENTIALS_FILE, SCOPES)
            creds = flow.run_local_server(port=0)
        with open(TOKEN_FILE, "w") as token:
            token.write(creds.to_json())
    return creds


# ---------- TELEGRAM HELPERS ----------
def tg_send(text, buttons=None):
    """Send a text message (optionally with inline buttons)."""
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "Markdown",
    }
    if buttons:
        payload["reply_markup"] = json.dumps({"inline_keyboard": buttons})
    try:
        return requests.post(url, json=payload, timeout=10).json()
    except Exception as e:
        print(f"Telegram send failed: {e}")
        return None


def tg_answer_callback(callback_id, text=""):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/answerCallbackQuery"
    try:
        requests.post(url, json={"callback_query_id": callback_id, "text": text}, timeout=5)
    except Exception as e:
        print(f"Telegram callback answer failed: {e}")


def tg_get_updates(offset=None):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates"
    params = {"timeout": 30}
    if offset:
        params["offset"] = offset
    try:
        return requests.get(url, params=params, timeout=35).json()
    except requests.exceptions.Timeout:
        return {"result": []}
    except Exception as e:
        print(f"Telegram getUpdates failed: {e}")
        return {"result": []}


# ---------- ELEVENLABS (VOICE) ----------
def text_to_speech_bytes(text):
    """
    Convert text to audio using ElevenLabs Flash v2.5 Multilingual model.
    Returns raw MP3 bytes, or None if TTS fails or is disabled.
    """
    if not VOICE_ENABLED:
        return None

    url = f"https://api.elevenlabs.io/v1/text-to-speech/{ELEVENLABS_VOICE_ID}"
    headers = {
        "xi-api-key": ELEVENLABS_API_KEY,
        "Content-Type": "application/json",
        "Accept": "audio/mpeg",
    }
    payload = {
        "text": text,
        "model_id": "eleven_flash_v2_5",  # fastest + cheapest (0.5 credits/char)
        "voice_settings": {
            "stability": 0.5,
            "similarity_boost": 0.75,
            "style": 0.0,
            "use_speaker_boost": True,
        },
    }
    try:
        r = requests.post(url, json=payload, headers=headers, timeout=30)
        if r.status_code != 200:
            print(f"⚠️ ElevenLabs TTS failed ({r.status_code}): {r.text[:200]}")
            return None
        return r.content
    except Exception as e:
        print(f"⚠️ ElevenLabs TTS error: {e}")
        return None


def tg_send_voice(text, caption=None):
    """
    Send a voice message to Telegram by converting text via ElevenLabs first.
    Falls back to a regular text message if voice generation fails.
    """
    audio_bytes = text_to_speech_bytes(text)
    if not audio_bytes:
        # Voice fallback — just send the text
        tg_send(caption or text)
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendVoice"
    files = {"voice": ("briefing.ogg", audio_bytes, "audio/ogg")}
    data = {"chat_id": TELEGRAM_CHAT_ID}
    if caption:
        data["caption"] = caption
        data["parse_mode"] = "Markdown"
    try:
        requests.post(url, data=data, files=files, timeout=30)
    except Exception as e:
        print(f"Telegram voice send failed: {e}")
        # Fall back to text
        tg_send(caption or text)


# ---------- SHEET: READ & APPEND ----------
def append_voice_dump(creds, dump_text):
    """Add a new row to the voice dump sheet."""
    service = build("sheets", "v4", credentials=creds)
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    new_row = [[timestamp, dump_text, "", "", ""]]
    service.spreadsheets().values().append(
        spreadsheetId=SHEET_ID,
        range="Sheet1!A:E",
        valueInputOption="RAW",
        insertDataOption="INSERT_ROWS",
        body={"values": new_row},
    ).execute()


def read_unprocessed_dumps(creds):
    """Return all sheet rows that haven't been marked processed=yes."""
    service = build("sheets", "v4", credentials=creds)
    result = service.spreadsheets().values().get(
        spreadsheetId=SHEET_ID,
        range="Sheet1!A:E",
    ).execute()
    rows = result.get("values", [])
    unprocessed = []
    for i, row in enumerate(rows[1:], start=2):  # skip header
        processed = row[2].lower() if len(row) > 2 else ""
        if processed != "yes":
            unprocessed.append({
                "row_num": i,
                "timestamp": row[0] if len(row) > 0 else "",
                "raw_dump": row[1] if len(row) > 1 else "",
            })
    return unprocessed, service


def mark_rows_processed(service, row_nums):
    """Set column C to 'yes' for each processed row."""
    if not row_nums:
        return
    updates = [
        {"range": f"Sheet1!C{r}", "values": [["yes"]]}
        for r in row_nums
    ]
    service.spreadsheets().values().batchUpdate(
        spreadsheetId=SHEET_ID,
        body={"valueInputOption": "RAW", "data": updates},
    ).execute()


# ---------- CLAUDE: ORGANIZE PRIORITIES ----------
def organize_priorities(dumps):
    """Send raw voice dumps to Claude; get back structured prioritized actions."""
    if not dumps:
        return []

    dump_text = "\n\n".join([f"[{d['timestamp']}] {d['raw_dump']}" for d in dumps])

    prompt = f"""You are Jarvis, Nimrat's personal AI assistant. She voice-dumped these thoughts:

{dump_text}

Organize these into her TOP 3 PRIORITIES for today. For each, decide the action_type:
- "email" — needs to send an email
- "calendar" — needs to schedule a meeting/event
- "browser_booking" — needs to book something online (restaurant, flight, hotel)
- "reminder" — just a to-do item, no action to execute

ALSO write a short "spoken_briefing" — a warm, human-sounding narration of her priorities,
as if you were a personal assistant briefing her in the morning. 2-4 sentences max.
IMPORTANT: Match the language Nimrat used in her dumps. If she dumped in English, narrate
in English. If she dumped in Hindi, narrate in Hindi. If mixed, use whichever language
dominated. Keep the tone warm but direct — no fluff, no "I hope you have a great day"
filler. Address her by name at the start.

Return ONLY valid JSON (no markdown fences, no commentary) in this exact format:
{{
  "spoken_briefing": "Good morning, Nimrat. Three things today: follow up with your realtor, schedule dinner with Sarah for Friday, and submit the DataGrid survey by Monday. Let's get it done.",
  "priorities": [
    {{
      "action_type": "email",
      "title": "Follow up with realtor",
      "details": "Check on house inspection status",
      "draft": "Hi [name], wanted to check in on the status of the inspection. Can we hop on a call tomorrow?",
      "recipient": "realtor@example.com",
      "subject": "House inspection follow-up"
    }},
    {{
      "action_type": "calendar",
      "title": "Dinner with Sarah",
      "details": "Friday 7pm",
      "start_iso": "2026-04-24T19:00:00",
      "end_iso": "2026-04-24T21:00:00"
    }},
    {{
      "action_type": "browser_booking",
      "title": "Book restaurant for Friday",
      "details": "OpenTable booking",
      "url": "https://www.opentable.com"
    }}
  ]
}}

Rules:
- Return at most 3 priorities
- Calendar events MUST have start_iso and end_iso in ISO 8601 format (use tomorrow's date if user says "tomorrow", interpret relative dates against today)
- If recipient email is unknown, use "UNKNOWN@example.com" as placeholder
- Keep tone professional but warm, direct, no fluff
- Do NOT include markdown code fences in your response"""

    response = claude.messages.create(
        model="claude-opus-4-7",
        max_tokens=2000,
        messages=[{"role": "user", "content": prompt}],
    )

    text = response.content[0].text.strip()
    # Strip markdown fences defensively
    if text.startswith("```"):
        text = text.split("```")[1]
        if text.startswith("json"):
            text = text[4:]
        text = text.strip()

    try:
        parsed = json.loads(text)
        return {
            "priorities": parsed.get("priorities", []),
            "spoken_briefing": parsed.get("spoken_briefing", ""),
        }
    except json.JSONDecodeError as e:
        print(f"⚠️ Claude returned malformed JSON: {e}")
        print(f"Raw output:\n{text}")
        return {"priorities": [], "spoken_briefing": ""}


# ---------- ACTION EXECUTORS ----------
def send_email(creds, recipient, subject, body):
    service = build("gmail", "v1", credentials=creds)
    msg = MIMEText(body)
    msg["to"] = recipient
    msg["subject"] = subject
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    return service.users().messages().send(userId="me", body={"raw": raw}).execute()


def create_calendar_event(creds, title, start_iso, end_iso, description=""):
    service = build("calendar", "v3", credentials=creds)
    event = {
        "summary": title,
        "description": description,
        "start": {"dateTime": start_iso, "timeZone": "America/Vancouver"},
        "end": {"dateTime": end_iso, "timeZone": "America/Vancouver"},
    }
    return service.events().insert(calendarId="primary", body=event).execute()


def open_browser_page(url):
    webbrowser.open(url)


def save_draft_to_drive(creds, priority, status="pending"):
    service = build("drive", "v3", credentials=creds)
    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M")
    safe_title = "".join(c for c in priority["title"] if c.isalnum() or c in "_-")[:30]
    filename = f"{timestamp}_{priority['action_type']}_{safe_title}_{status}.json"

    content = json.dumps(priority, indent=2).encode("utf-8")
    media = MediaInMemoryUpload(content, mimetype="application/json")
    file_metadata = {"name": filename, "parents": [DRAFTS_FOLDER_ID]}
    return service.files().create(body=file_metadata, media_body=media, fields="id").execute()


# ---------- BRIEFING FLOW ----------
def run_morning_briefing(creds):
    """Build and send today's priority briefing. Populates shared state."""
    global current_priorities
    print(f"\n☀️ [{datetime.now().strftime('%H:%M')}] Running morning briefing...")

    dumps, sheet_service = read_unprocessed_dumps(creds)
    if not dumps:
        tg_send("☀️ *Good morning!* No voice dumps to process today. Enjoy a quiet start.")
        print("No unprocessed dumps found.")
        return

    print(f"📝 Found {len(dumps)} unprocessed voice dumps")

    result = organize_priorities(dumps)
    priorities = result["priorities"]
    spoken = result["spoken_briefing"]
    if not priorities:
        tg_send("⚠️ I had trouble organizing your dumps this morning. Check the terminal output.")
        return

    print(f"🎯 Claude identified {len(priorities)} priorities")

    # Save drafts to Drive
    for p in priorities:
        try:
            save_draft_to_drive(creds, p, status="pending")
        except Exception as e:
            print(f"Drive save failed: {e}")

    # Build the text version of the briefing (always sent as readable backup)
    text_msg = "☀️ *Good morning, Nimrat!*\n\nHere are your top priorities for today:\n\n"
    for i, p in enumerate(priorities, 1):
        emoji = {"email": "📧", "calendar": "📅", "browser_booking": "🌐", "reminder": "⏰"}.get(
            p["action_type"], "•"
        )
        text_msg += f"{emoji} *{i}. {p['title']}*\n_{p['details']}_\n\n"
    text_msg += "Tap to approve or skip each:"

    # Send voice briefing first (if enabled), then the interactive text + buttons
    if VOICE_ENABLED and spoken:
        print("🔊 Generating voice briefing...")
        tg_send_voice(spoken)

    buttons = []
    for i, p in enumerate(priorities):
        buttons.append([
            {"text": f"✅ #{i+1}", "callback_data": f"approve_{i}"},
            {"text": f"⏭ #{i+1}", "callback_data": f"skip_{i}"},
        ])

    tg_send(text_msg, buttons=buttons)

    # Mark dumps processed, store priorities in shared state
    mark_rows_processed(sheet_service, [d["row_num"] for d in dumps])
    current_priorities = priorities
    print("✅ Briefing sent. Awaiting approvals.")


# ---------- CALLBACK (BUTTON TAP) HANDLING ----------
def show_final_confirmation(priority, idx):
    """Second-stage 'are you sure?' prompt before executing."""
    action = priority["action_type"]

    if action == "email":
        preview = (
            f"📧 *Final check — send this email?*\n\n"
            f"*To:* `{priority.get('recipient', 'UNKNOWN')}`\n"
            f"*Subject:* {priority.get('subject', '(no subject)')}\n\n"
            f"```\n{priority.get('draft', '')}\n```"
        )
    elif action == "calendar":
        preview = (
            f"📅 *Final check — create this event?*\n\n"
            f"*Event:* {priority['title']}\n"
            f"*Start:* {priority.get('start_iso', 'TBD')}\n"
            f"*End:* {priority.get('end_iso', 'TBD')}\n"
            f"*Details:* {priority.get('details', '')}"
        )
    elif action == "browser_booking":
        preview = (
            f"🌐 *Open this booking page?*\n\n"
            f"*{priority['title']}*\n"
            f"URL: {priority.get('url', '')}"
        )
    else:
        preview = f"Mark '{priority['title']}' as done?"

    buttons = [[
        {"text": "✅ Yes, do it", "callback_data": f"confirm_{idx}"},
        {"text": "❌ Cancel", "callback_data": f"cancel_{idx}"},
    ]]
    tg_send(preview, buttons=buttons)


def execute_priority(priority, creds):
    """Run the actual action."""
    action = priority["action_type"]
    if action == "email":
        recipient = priority.get("recipient", "")
        if "UNKNOWN" in recipient or not recipient:
            return "⚠️ Can't send — recipient email unknown. Add to draft and retry."
        send_email(creds, recipient, priority.get("subject", ""), priority.get("draft", ""))
        return f"✅ Email sent to {recipient}"
    elif action == "calendar":
        create_calendar_event(
            creds,
            priority["title"],
            priority.get("start_iso"),
            priority.get("end_iso"),
            priority.get("details", ""),
        )
        return f"✅ Calendar event created: {priority['title']}"
    elif action == "browser_booking":
        open_browser_page(priority.get("url", ""))
        return f"🌐 Opened: {priority['title']}"
    elif action == "reminder":
        return f"⏰ Acknowledged: {priority['title']}"
    return f"⚠️ Unknown action: {action}"


def handle_callback(callback, creds):
    """Process a button tap."""
    data = callback["data"]
    cb_id = callback["id"]

    if data.startswith("approve_"):
        idx = int(data.split("_")[1])
        if idx < len(current_priorities):
            awaiting_final_confirm[idx] = current_priorities[idx]
            tg_answer_callback(cb_id, "Showing final confirmation...")
            show_final_confirmation(current_priorities[idx], idx)

    elif data.startswith("skip_"):
        idx = int(data.split("_")[1])
        if idx < len(current_priorities):
            save_draft_to_drive(creds, current_priorities[idx], status="skipped")
            tg_answer_callback(cb_id, "Skipped")
            tg_send(f"⏭ Skipped: {current_priorities[idx]['title']}")

    elif data.startswith("confirm_"):
        idx = int(data.split("_")[1])
        priority = awaiting_final_confirm.get(idx)
        if priority:
            try:
                result = execute_priority(priority, creds)
                save_draft_to_drive(creds, priority, status="executed")
                tg_send(result)
                tg_answer_callback(cb_id, "Done!")
            except Exception as e:
                tg_send(f"❌ Error executing: {e}")
                tg_answer_callback(cb_id, "Failed")
            finally:
                awaiting_final_confirm.pop(idx, None)

    elif data.startswith("cancel_"):
        idx = int(data.split("_")[1])
        awaiting_final_confirm.pop(idx, None)
        if idx < len(current_priorities):
            save_draft_to_drive(creds, current_priorities[idx], status="cancelled")
            tg_send(f"❌ Cancelled: {current_priorities[idx]['title']}")
        tg_answer_callback(cb_id, "Cancelled")


# ---------- VOICE DUMP HANDLING ----------
def handle_voice_dump(msg, creds):
    """Append a text message from the user as a new voice dump row."""
    dump_text = msg.get("text", "").strip()
    if not dump_text:
        return
    try:
        append_voice_dump(creds, dump_text)
        preview = dump_text[:60] + ("..." if len(dump_text) > 60 else "")
        tg_send(f"✅ Dumped: \"{preview}\"")
        print(f"[{datetime.now().strftime('%H:%M')}] Captured: {preview}")
    except Exception as e:
        tg_send(f"⚠️ Failed to save dump: {e}")
        print(f"Failed to append dump: {e}")


# ---------- SCHEDULER THREAD ----------
def scheduler_loop(creds):
    """Background thread. Wakes up every minute and checks if it's briefing time."""
    last_briefing_date = None
    print(f"⏰ Scheduler running. Briefings at {BRIEFING_HOUR:02d}:{BRIEFING_MINUTE:02d} daily.")
    while True:
        now = datetime.now()
        if (
            now.hour == BRIEFING_HOUR
            and now.minute == BRIEFING_MINUTE
            and last_briefing_date != now.date()
        ):
            try:
                run_morning_briefing(creds)
                last_briefing_date = now.date()
            except Exception as e:
                print(f"Briefing failed: {e}")
                tg_send(f"⚠️ Briefing failed: {e}")
        time.sleep(30)


# ---------- MAIN ----------
def main():
    print("🤖 Jarvis-Bhaiya v2 starting up...")

    creds = get_google_creds()
    print("✅ Google auth OK")

    # Start scheduler in background thread
    scheduler = threading.Thread(target=scheduler_loop, args=(creds,), daemon=True)
    scheduler.start()

    voice_status = "🔊 Voice briefings: ON" if VOICE_ENABLED else "🔇 Voice briefings: OFF (add ELEVENLABS_API_KEY and ELEVENLABS_VOICE_ID to .env to enable)"

    tg_send(
        f"🤖 *Jarvis is online.*\n\n"
        f"Voice dumps: send any message here.\n"
        f"Morning briefing: {BRIEFING_HOUR:02d}:{BRIEFING_MINUTE:02d} daily.\n"
        f"{voice_status}\n"
        f"Commands: `/brief` to run briefing now."
    )

    last_update_id = None
    print("🎧 Main loop listening for messages and button taps...")

    while True:
        try:
            updates = tg_get_updates(offset=last_update_id)
            for update in updates.get("result", []):
                last_update_id = update["update_id"] + 1

                # Button taps
                if "callback_query" in update:
                    handle_callback(update["callback_query"], creds)
                    continue

                # Messages
                msg = update.get("message", {})
                if not msg:
                    continue

                chat_id = str(msg.get("chat", {}).get("id", ""))
                if chat_id != TELEGRAM_CHAT_ID:
                    continue  # ignore messages from other chats

                text = msg.get("text", "")

                # Commands
                if text == "/brief":
                    tg_send("⏳ Running briefing on demand...")
                    try:
                        run_morning_briefing(creds)
                    except Exception as e:
                        tg_send(f"⚠️ Briefing failed: {e}")
                    continue

                if text == "/start":
                    tg_send(
                        "👋 Hi Nimrat! Send any text message to dump a thought. "
                        "I'll organize everything into your morning briefing."
                    )
                    continue

                if text.startswith("/"):
                    tg_send(f"Unknown command: {text}")
                    continue

                # Regular text → treat as voice dump
                handle_voice_dump(msg, creds)

        except KeyboardInterrupt:
            print("\n👋 Jarvis shutting down.")
            tg_send("👋 Jarvis is offline. See you next time.")
            break
        except Exception as e:
            print(f"Main loop error: {e}")
            time.sleep(5)


if __name__ == "__main__":
    main()
