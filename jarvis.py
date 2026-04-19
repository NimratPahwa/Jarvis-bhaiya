"""
Jarvis-Bhaiya: Personal AI assistant
Reads voice dumps from Google Sheet → organizes priorities with Claude →
sends Telegram briefing → executes approved actions (email, calendar, browser)
"""

import os
import json
import webbrowser
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from anthropic import Anthropic
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from email.mime.text import MIMEText
import base64
import requests

# ---------- CONFIG ----------
load_dotenv()

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
SHEET_ID = os.getenv("VOICE_DUMP_SHEET_ID")
DRAFTS_FOLDER_ID = os.getenv("DRAFTS_FOLDER_ID")
BRIEFING_HOUR = int(os.getenv("BRIEFING_HOUR", "7"))  # adjustable

SCOPES = [
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

CREDENTIALS_FILE = "credentials.json"
TOKEN_FILE = "token.json"

claude = Anthropic(api_key=ANTHROPIC_API_KEY)


# ---------- GOOGLE AUTH ----------
def get_google_creds():
    """Handle Google OAuth - first run opens browser, then caches token."""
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


# ---------- VOICE DUMP READER ----------
def read_unprocessed_dumps(creds):
    """Pulls rows from sheet that haven't been processed yet."""
    service = build("sheets", "v4", credentials=creds)
    result = service.spreadsheets().values().get(
        spreadsheetId=SHEET_ID,
        range="Sheet1!A:E"
    ).execute()
    rows = result.get("values", [])
    
    # Expected columns: timestamp | raw_dump | processed (yes/no) | priority | draft
    unprocessed = []
    for i, row in enumerate(rows[1:], start=2):  # skip header
        if len(row) < 3 or row[2].lower() != "yes":
            unprocessed.append({
                "row_num": i,
                "timestamp": row[0] if len(row) > 0 else "",
                "raw_dump": row[1] if len(row) > 1 else "",
            })
    return unprocessed, service


# ---------- CLAUDE: ORGANIZE PRIORITIES ----------
def organize_priorities(dumps):
    """Send raw voice dumps to Claude, get back prioritized actions."""
    if not dumps:
        return []
    
    dump_text = "\n\n".join([
        f"[{d['timestamp']}] {d['raw_dump']}" for d in dumps
    ])
    
    prompt = f"""You are Jarvis, Nimrat's personal AI assistant. She voice-dumped these thoughts:

{dump_text}

Organize these into her TOP 3 PRIORITIES for tomorrow. For each, decide:
- action_type: "email" | "calendar" | "browser_booking" | "reminder"
- title: short label
- details: what needs to happen
- draft: if email/text, write the actual draft. If calendar, propose date/time/title.
- url: if browser_booking, the URL to open

Return ONLY valid JSON in this exact format:
{{
  "priorities": [
    {{
      "action_type": "email",
      "title": "Follow up with realtor",
      "details": "Check on house inspection status",
      "draft": "Hi [name], wanted to check in...",
      "recipient": "realtor@email.com",
      "subject": "House inspection follow-up"
    }}
  ]
}}

Keep tone professional but warm. Match Nimrat's voice: direct, no fluff."""

    response = claude.messages.create(
        model="claude-opus-4-7",
        max_tokens=2000,
        messages=[{"role": "user", "content": prompt}]
    )
    
    text = response.content[0].text.strip()
    # Strip markdown code fences if present
    if text.startswith("```"):
        text = text.split("```")[1]
        if text.startswith("json"):
            text = text[4:]
        text = text.strip()
    
    return json.loads(text)["priorities"]


# ---------- TELEGRAM ----------
def send_telegram(text, buttons=None):
    """Send message to Telegram, optionally with inline approval buttons."""
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "Markdown"
    }
    if buttons:
        payload["reply_markup"] = json.dumps({"inline_keyboard": buttons})
    
    r = requests.post(url, json=payload)
    return r.json()


def send_morning_briefing(priorities):
    """Format today's priorities as a Telegram message with approval buttons."""
    msg = f"☀️ *Good morning, Nimrat!*\n\nHere are your top 3 priorities for today:\n\n"
    
    for i, p in enumerate(priorities, 1):
        msg += f"*{i}. {p['title']}*\n_{p['details']}_\n\n"
    
    msg += "Tap below to approve, skip, or review each action."
    
    # Build inline buttons
    buttons = []
    for i, p in enumerate(priorities):
        buttons.append([
            {"text": f"✅ Approve #{i+1}", "callback_data": f"approve_{i}"},
            {"text": f"⏭ Skip #{i+1}", "callback_data": f"skip_{i}"},
        ])
    
    return send_telegram(msg, buttons=buttons)


# ---------- ACTION EXECUTORS ----------
def send_email(creds, recipient, subject, body):
    """Send an email via Gmail API after approval."""
    service = build("gmail", "v1", credentials=creds)
    msg = MIMEText(body)
    msg["to"] = recipient
    msg["subject"] = subject
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    return service.users().messages().send(
        userId="me", body={"raw": raw}
    ).execute()


def create_calendar_event(creds, title, start_iso, end_iso, description=""):
    """Create a Google Calendar event."""
    service = build("calendar", "v3", credentials=creds)
    event = {
        "summary": title,
        "description": description,
        "start": {"dateTime": start_iso, "timeZone": "America/Vancouver"},
        "end": {"dateTime": end_iso, "timeZone": "America/Vancouver"},
    }
    return service.events().insert(calendarId="primary", body=event).execute()


def open_booking_page(url):
    """Open a URL in default browser for manual booking."""
    webbrowser.open(url)


# ---------- DRAFT STORAGE ----------
def save_draft_to_drive(creds, priority, status="pending"):
    """Save the draft to your Drive folder for record-keeping."""
    service = build("drive", "v3", credentials=creds)
    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M")
    filename = f"{timestamp}_{priority['action_type']}_{priority['title'][:30]}_{status}.json"
    
    # Create file in memory and upload
    from googleapiclient.http import MediaInMemoryUpload
    content = json.dumps(priority, indent=2).encode("utf-8")
    media = MediaInMemoryUpload(content, mimetype="application/json")
    
    file_metadata = {
        "name": filename,
        "parents": [DRAFTS_FOLDER_ID]
    }
    return service.files().create(
        body=file_metadata,
        media_body=media,
        fields="id"
    ).execute()


# ---------- MARK SHEET ROWS PROCESSED ----------
def mark_processed(service, row_nums, priorities):
    """Update sheet to mark rows as processed."""
    updates = []
    for row_num in row_nums:
        updates.append({
            "range": f"Sheet1!C{row_num}",
            "values": [["yes"]]
        })
    if updates:
        body = {"valueInputOption": "RAW", "data": updates}
        service.spreadsheets().values().batchUpdate(
            spreadsheetId=SHEET_ID, body=body
        ).execute()


# ---------- MAIN ORCHESTRATION ----------
def run_morning_briefing():
    """The main daily flow."""
    print("🤖 Jarvis starting morning briefing...")
    
    creds = get_google_creds()
    
    # 1. Read voice dumps
    dumps, sheet_service = read_unprocessed_dumps(creds)
    if not dumps:
        send_telegram("☀️ Good morning! No voice dumps to process today. Enjoy a quiet morning.")
        return
    
    print(f"📝 Found {len(dumps)} unprocessed voice dumps")
    
    # 2. Organize with Claude
    priorities = organize_priorities(dumps)
    print(f"🎯 Claude identified {len(priorities)} priorities")
    
    # 3. Save drafts to Drive
    for p in priorities:
        save_draft_to_drive(creds, p, status="pending")
    
    # 4. Send Telegram briefing
    send_morning_briefing(priorities)
    
    # 5. Mark dumps as processed
    mark_processed(sheet_service, [d["row_num"] for d in dumps], priorities)
    
    # 6. Save priorities locally for the approval handler to reference
    with open("pending_priorities.json", "w") as f:
        json.dump(priorities, f, indent=2)
    
    print("✅ Morning briefing sent!")


if __name__ == "__main__":
    run_morning_briefing()
