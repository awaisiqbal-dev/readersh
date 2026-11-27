# ReaderSH — University Requirement Reader

A FastAPI service that collects, maintains and serves **study-abroad requirement data** — countries, universities, programmes, admission requirements and source links — behind a searchable API and an admin dashboard.

## What it does

- **Structured catalogue:** countries → universities → programmes → requirements, each programme linked to its official source pages.
- **Automated reader:** scheduled jobs re-read university pages, snapshot links and flag changes, so requirements stay current instead of going stale in a spreadsheet.
- **AI-assisted extraction:** pulls requirement details out of programme pages automatically, with Excel import/export for bulk editing and review.
- **Admin dashboard:** a single-page frontend (`frontend/index.html`) for managing countries, universities and data quality.
- **Auth & API keys:** admin accounts plus encrypted API-key storage for integrations.

## Tech stack

- **Backend:** FastAPI, SQLAlchemy 2, Pydantic v2
- **Database:** PostgreSQL (async) with SQLite fallback — the database is *generated*, never committed
- **Scheduling:** APScheduler
- **Data I/O:** openpyxl (Excel import/export), httpx (page reading)

## Project layout

```text
app/
  main.py            FastAPI entry point
  core/              config, database, security, DB initialisation
  modules/
    auth/            admin login, JWT, API keys
    countries/       reader, repository, Excel import/export, chatbot, scheduler
database/            schema + seed + rebuild script
frontend/            admin dashboard (single-page HTML)
```

## Run locally

```bash
pip install -r requirements.txt

# build the database (schema + seed)
python database/rebuild.py

# start the API
uvicorn app.main:app --reload
```

Configuration comes from a `.env` file — copy `.env.example` and fill in your own values. Never commit a real `.env` or a generated database file; both are git-ignored by design.

## Deployment

Ships with a `Procfile` and `railway.json` for Railway-style deployment: run the API service, set the environment variables on the host, and build the database with `database/rebuild.py` on first boot.
