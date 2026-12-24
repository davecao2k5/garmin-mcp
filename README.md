# Garmin MCP server

A small local server that lets Claude read your Garmin training, sleep and recovery data
from a SQLite file (`garmin.db`). It never writes to your Garmin account; only `sync_now`
(and the loader and sync scripts) change the local database.

Tools: `weekly_summary`, `list_activities`, `sleep_and_recovery`, `compare_weeks`,
`activity_detail`, `zone_summary`, `sync_now`.

- `activity_detail` shows one session (by id, or `latest=true` with an optional sport): moving
  and stopped time, heart rate zones, laps (each length in a pool), 1 km splits, first and
  second half, cardiac drift for steady runs and rides, and fastest and slowest lap.
- `zone_summary` shows time in each heart rate zone per week.

This is a personal project, not made or endorsed by Garmin. It uses Garmin's Personal API, so
each person needs their own key and only ever sees their own data.

## Quick start

You need Python 3 (built and tested on 3.14, Windows 11), a Garmin Connect account and the
Claude desktop app.

1. Install it (see Setup).
2. Put your own Garmin key in `.env` (see Sync from Garmin).
3. Run `sync.py --start` with the first date you want. This creates `garmin.db`.
4. Add the server to Claude (see Connect to the Claude desktop app).

Loading a Garmin export is optional.

## Setup

In PowerShell:

```powershell
git clone https://github.com/davecao2k5/garmin-mcp.git
cd garmin-mcp
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

On macOS or Linux (not tested), use `.venv/bin/python` instead of `.venv\Scripts\python.exe`.

## Load a Garmin export (optional)

If you have asked Garmin for a copy of all your data, you can load the zip instead of
downloading your history:

```powershell
.venv\Scripts\python.exe garmin_db.py "C:\path\to\garmin-export.zip"
```

This writes `garmin.db` in this folder. Load a newer export the same way to add more data.
Every answer includes `data_through`, the latest date loaded, so later days read as
"not synced" rather than "no training".

## Laps and splits

Laps, pool lengths and km splits come from each activity's original FIT file. For history you
already have, take them from an export zip instead of downloading (run `sync.py` first if you
like; activities must be in the database):

```powershell
.venv\Scripts\python.exe fit_detail.py "C:\path\to\garmin-export.zip"
```

It prints how many activities were stored, already done and unmatched. Running it again changes
nothing. Everything else is downloaded by the sync, newest first: `sync.py` fetches up to 100
files per run (`--detail-limit N`, 0 for none) and `sync_now` up to 10. It can be stopped and
run again. FIT files are kept in `fit/` next to the database, and are never downloaded twice.
To retry activities marked unavailable:

```powershell
.venv\Scripts\python.exe -c "import sqlite3; c = sqlite3.connect('garmin.db'); c.execute(\"DELETE FROM detail_status WHERE status = 'unavailable'\"); c.commit()"
```

## Sync from Garmin

1. Create a key at https://connect.garmin.com/app/settings/personalApiToken. Choose 30, 90
   or 180 days, or 1 year. It is shown only once.
2. Copy the example file, then open `.env` and paste the key after the `=`:

   ```powershell
   Copy-Item .env.example .env
   notepad .env
   ```

   Paste the key yourself. Never put it in a chat, including with Claude.
3. Check it works. This pulls the last 7 days into a temporary database (`garmin.db` is not
   touched) and prints how many rows and empty fields each table has, but no values:

   ```powershell
   .venv\Scripts\python.exe check.py
   ```

4. Sync into `garmin.db`:

   ```powershell
   .venv\Scripts\python.exe sync.py
   .venv\Scripts\python.exe sync.py --start 2026-01-01 --end 2026-03-31
   ```

Without `--start`, each table is pulled from 3 days before its latest day (or 30 days back
if it is empty). Synced activities replace the exported copy; for other data, a value Garmin
does not send never erases a stored one. A failed sync changes nothing; if only the lap
download fails, the synced data is kept and the rest is fetched next time.

Once connected to Claude you can also just ask it to sync (`sync_now`, at most 366 days per
call). Run `sync.py` yourself for a longer catch-up.

**Renewing the key:** Garmin emails you about a week before it expires. Create a new key at
the same page and replace the value in `.env`.

**Token cache:** the key is exchanged for a short-lived token, which Garmin's package saves
in `%USERPROFILE%\.config\garmin\connect-personal-api-bearer-token.json`. It is safe to
delete; keep it private.

## Run the tests

```powershell
.venv\Scripts\python.exe -m pytest
```

## Connect to the Claude desktop app

1. In the app, open Settings > Developer > Edit Config. This shows you
   `claude_desktop_config.json`.
2. Add the `garmin` entry. If the file already has `mcpServers`, add `garmin` inside it.
   Replace `C:\\path\\to` with where you cloned this, keeping the double backslashes.

```json
{
  "mcpServers": {
    "garmin": {
      "command": "C:\\path\\to\\garmin-mcp\\.venv\\Scripts\\python.exe",
      "args": ["C:\\path\\to\\garmin-mcp\\server.py"],
      "env": { "GARMIN_DB": "C:\\path\\to\\garmin-mcp\\garmin.db" }
    }
  }
}
```

3. Save, then fully quit the app (also from the system tray) and open it again.
4. Ask something like "Give me my weekly summary for the week of 2026-08-03".

## Privacy

`garmin.db` is personal health data. It stays on this computer and is listed in
`.gitignore` (as is `.env`), but whatever a tool returns is sent to Claude as part of your conversation.
Do not share the database, the export zip or the `fit/` folder. FIT files hold the GPS track of
every outdoor session, which shows where you live and train. No tool returns coordinates.

## License

MIT, see `LICENSE`.
