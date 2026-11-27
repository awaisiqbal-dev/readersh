# University Requirement Reader — v3.1 (27 Nov 2026)

## What the reader does now
- **Checks every link** (works / not working). "Link stopped working" and "Link works again" go into History.
- **Keeps the details up to date by itself**: what changed on the university page (status, opening date,
  deadline, fee, CGPA, English) is saved automatically. Every change is kept in **History** — before → after,
  the page it was read from, reader or person — and can be **undone** (↶ Undo).
  Hand edits are recorded too, and stay until the university's page says something new.
  To approve each change first instead, untick *Save what the reader finds automatically* in **Schedule**.
- **Finds links by itself**: programmes with no link, and programmes whose link is gone (404, or failing twice),
  get their page found with AI and a web search — only on the university's own website (ranking / agency
  sites are skipped) and only if the page really opens.
- **Reads politely so universities don't block it** (`app/modules/countries/polite.py`): real-browser headers,
  one page at a time per university with 4–9 s between pages (`READER_MIN_DELAY` / `READER_MAX_DELAY`), each page
  only once per run, and when a site says "too many requests" or shows a robot check it is rested and read again
  next time — it is **not** reported as a broken link.
- **Monthly backup**: an Excel workbook of all universities, programmes and links (with link status) plus the
  last two months of changes, made automatically once a month and kept in the database (last 24).
  Schedule → Monthly backups: download, or *Make a backup now*.

## Fixes
- The assistant (chat) now answers only from the countries an admin is assigned to.
- Country admins can no longer edit, delete, review or undo data of other countries.
- CORS is closed (the dashboard needs none). Set `CORS_ORIGINS` only if another site must call the API.
- Pasted links (Verify) can only open public web addresses, not the server's own network.

## Upgrading
No manual step: on start the app adds the new database columns and the backups table by itself.
Copy your existing `.env` into this folder (it is not included), then `pip install -r requirements.txt`
if you use a fresh virtual environment.
