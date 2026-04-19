"""
Telegram approval handler.
Listens for button taps on the morning briefing and executes approved actions
with one final confirmation step before sending emails.
"""

import os
import json
import time
import requests
from dotenv import load_dotenv
from jarvis import (
    get_google_creds, send_email, create_calendar_event,
    open_booking_page, save_draft_to_drive, send_telegram
)

load_dotenv()
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

PENDING_FILE = "pending_priorities.json"
AWAITING_FINAL_CONFIRM = {}  # tracks priorities awaiting final yes/no


def get_updates(offset=None):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates"
    params = {"timeout": 30}
    if offset:
        params["offset"] = offset
    return requests.get(url, params=params).json()


def answer_callback(callback_id, text=""):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/answerCallbackQuery"
    requests.post(url, json={"callback_query_id": callback_id, "text": text})


def execute_action(priority, creds):
    """Run the actual action (email, calendar, browser)."""
    action = priority["action_type"]
    
    if action == "email":
        send_email(creds, priority["recipient"], priority["subject"], priority["draft"])
        return f"✅ Email sent to {priority['recipient']}"
    
    elif action == "calendar":
        # Expect Claude to provide start/end ISO timestamps
        result = create_calendar_event(
            creds,
            priority["title"],
            priority.get("start_iso"),
            priority.get("end_iso"),
            priority.get("details", "")
        )
        return f"✅ Calendar event created: {priority['title']}"
    
    elif action == "browser_booking":
        open_booking_page(priority["url"])
        return f"🌐 Opened browser for: {priority['title']}"
    
    elif action == "reminder":
        return f"⏰ Reminder noted: {priority['title']}"
    
    return f"⚠️ Unknown action type: {action}"


def show_final_confirmation(priority, idx):
    """Send a 'are you sure?' message with one last yes/no."""
    if priority["action_type"] == "email":
        preview = (
            f"📧 *Final check before sending:*\n\n"
            f"*To:* {priority['recipient']}\n"
            f"*Subject:* {priority['subject']}\n\n"
            f"```\n{priority['draft']}\n```\n\n"
            f"Send this email?"
        )
    elif priority["action_type"] == "calendar":
        preview = (
            f"📅 *Final check before creating:*\n\n"
            f"*Event:* {priority['title']}\n"
            f"*When:* {priority.get('start_iso', 'TBD')}\n\n"
            f"Create this event?"
        )
    elif priority["action_type"] == "browser_booking":
        preview = (
            f"🌐 *Open this booking page?*\n\n"
            f"*{priority['title']}*\n"
            f"URL: {priority['url']}"
        )
    else:
        preview = f"Confirm: {priority['title']}?"
    
    buttons = [[
        {"text": "✅ Yes, do it", "callback_data": f"confirm_{idx}"},
        {"text": "❌ Cancel", "callback_data": f"cancel_{idx}"},
    ]]
    send_telegram(preview, buttons=buttons)


def handle_callback(callback, creds, priorities):
    """Process a button tap from Telegram."""
    data = callback["data"]
    callback_id = callback["id"]
    
    # First-stage approval: "approve_0" or "skip_0"
    if data.startswith("approve_"):
        idx = int(data.split("_")[1])
        AWAITING_FINAL_CONFIRM[idx] = priorities[idx]
        answer_callback(callback_id, "Showing final confirmation...")
        show_final_confirmation(priorities[idx], idx)
    
    elif data.startswith("skip_"):
        idx = int(data.split("_")[1])
        save_draft_to_drive(creds, priorities[idx], status="skipped")
        answer_callback(callback_id, "Skipped")
        send_telegram(f"⏭ Skipped: {priorities[idx]['title']}")
    
    # Second-stage final confirmation
    elif data.startswith("confirm_"):
        idx = int(data.split("_")[1])
        priority = AWAITING_FINAL_CONFIRM.get(idx)
        if priority:
            try:
                result = execute_action(priority, creds)
                save_draft_to_drive(creds, priority, status="executed")
                send_telegram(result)
                answer_callback(callback_id, "Done!")
            except Exception as e:
                send_telegram(f"❌ Error: {str(e)}")
                answer_callback(callback_id, "Failed")
            del AWAITING_FINAL_CONFIRM[idx]
    
    elif data.startswith("cancel_"):
        idx = int(data.split("_")[1])
        if idx in AWAITING_FINAL_CONFIRM:
            del AWAITING_FINAL_CONFIRM[idx]
        save_draft_to_drive(creds, priorities[idx], status="cancelled")
        answer_callback(callback_id, "Cancelled")
        send_telegram(f"❌ Cancelled: {priorities[idx]['title']}")


def main():
    """Long-poll Telegram for button taps."""
    print("🎧 Listening for approvals...")
    
    creds = get_google_creds()
    
    # Load today's priorities
    if not os.path.exists(PENDING_FILE):
        print("No pending priorities. Run jarvis.py first.")
        return
    
    with open(PENDING_FILE) as f:
        priorities = json.load(f)
    
    last_update_id = None
    while True:
        try:
            updates = get_updates(offset=last_update_id)
            for update in updates.get("result", []):
                last_update_id = update["update_id"] + 1
                if "callback_query" in update:
                    handle_callback(update["callback_query"], creds, priorities)
        except Exception as e:
            print(f"Error: {e}")
            time.sleep(5)


if __name__ == "__main__":
    main()
