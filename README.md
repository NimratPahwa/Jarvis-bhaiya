# Jarvis-Bhaiya Setup

Your personal AI assistant. Voice dump → Claude organizes → Telegram briefing → you approve → actions execute.

## One-time setup (~15 min)

### 1. Install Python dependencies
```bash
cd jarvis-bhaiya
pip install -r requirements.txt
```

### 2. Drop your `credentials.json` into this folder
The OAuth file you downloaded from Google Cloud Console. Rename it to exactly `credentials.json`.

### 3. Create your Google Sheet for voice dumps
- Go to sheets.google.com → blank sheet
- Name it "Jarvis Voice Dumps"
- Row 1 headers: `timestamp | raw_dump | processed | priority | draft`
- Copy the Sheet ID from the URL: `docs.google.com/spreadsheets/d/THIS_PART/edit`

### 4. Create your Google Drive folder for drafts
- Go to drive.google.com → New Folder → "Jarvis Drafts"
- Open the folder, copy the ID from URL: `drive.google.com/drive/folders/THIS_PART`

### 5. Get your Anthropic API key
- console.anthropic.com → API Keys → Create Key
- Copy it (starts with `sk-ant-`)

### 6. Create your `.env` file
```bash
cp .env.example .env
```
Open `.env` and paste in:
- Your fresh Telegram token (regenerate one more time via @BotFather, since the earlier one was exposed)
- Your Anthropic API key
- Your Google Sheet ID
- Your Google Drive folder ID

Chat ID is already filled in (8616728507).

### 7. First run — authorize Google
```bash
python jarvis.py
```
A browser window opens → log in with your Google account → grant the 4 permissions (Gmail, Calendar, Sheets, Drive) → done. Creates `token.json` so you don't have to do this again.

## Daily use

### Voice dumping (throughout the day)
Use Whisper Flow to dump thoughts directly into your "Jarvis Voice Dumps" Google Sheet. Each new row = one dump. Leave columns C, D, E blank — Jarvis fills those.

### Morning briefing (run on schedule)
```bash
python jarvis.py
```
Runs the briefing flow: reads sheet → Claude organizes → Telegram message arrives with top 3 priorities + approve/skip buttons.

### Approval listener (run in background)
```bash
python approval_handler.py
```
Keep this running in a terminal window. When you tap "Approve" in Telegram, it shows you the final draft, asks one last "are you sure?", then executes (sends email / creates calendar / opens browser).

## Scheduling the morning briefing

### macOS — using `launchd`
Create `~/Library/LaunchAgents/com.nimrat.jarvis.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.nimrat.jarvis</string>
    <key>ProgramArguments</key>
    <array>
        <string>/usr/bin/python3</string>
        <string>/full/path/to/jarvis-bhaiya/jarvis.py</string>
    </array>
    <key>StartCalendarInterval</key>
    <dict>
        <key>Hour</key>
        <integer>7</integer>
        <key>Minute</key>
        <integer>0</integer>
    </dict>
    <key>WorkingDirectory</key>
    <string>/full/path/to/jarvis-bhaiya</string>
</dict>
</plist>
```
Load it: `launchctl load ~/Library/LaunchAgents/com.nimrat.jarvis.plist`

To change briefing time, edit the `Hour` value and reload.

## Test it tonight

1. Add a test row to your Google Sheet manually:
   - Column A (timestamp): `2026-04-18 20:00`
   - Column B (raw_dump): `follow up with the realtor about the house inspection, schedule dinner with Sarah Friday 7pm, finish DataGrid survey by Monday`
2. Run `python jarvis.py`
3. Check Telegram for your briefing
4. In another terminal, run `python approval_handler.py`
5. Tap buttons in Telegram and watch it work

## Troubleshooting

- **"Insufficient permissions"** when sending email → delete `token.json` and run `jarvis.py` again to re-auth
- **Telegram not responding** → check your token in `.env` is the most recent one
- **Claude returns malformed JSON** → tweak the prompt in `organize_priorities()` in `jarvis.py`

## What to iterate on after a week of use

- Tweak Claude's prompt to match your priority style
- Add more action types (Slack messages, LinkedIn posts, etc.)
- Add evening "did you do it" check-in
- Add weekly summary
