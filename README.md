# WatchQueue — Movie/Show Queue & Release Tracker

A full-stack **Movie/Show Queue & Release Tracker** built with **FastAPI + SQLite** on the backend and **vanilla HTML, CSS, and JavaScript** on the frontend. Supports multi-user accounts, TMDB multi-search with a 5-minute TTL cache, upcoming release countdowns, watch status tracking, 1–5 star ratings, and personal notes.

## Project Structure

```text
.
├── main.py
├── requirements.txt
├── .env.example
├── README.md
└── static/
    ├── index.html
    ├── styles.css
    └── app.js
```

## Setup & Run Instructions

### Windows (PowerShell)

1. **Create and activate a virtual environment:**
   ```powershell
   python -m venv venv
   .\venv\Scripts\Activate.ps1
   ```
2. **Install dependencies:**
   ```powershell
   pip install -r requirements.txt
   ```
3. **Create `.env` from `.env.example` and add your keys:**
   ```powershell
   Copy-Item .env.example .env
   ```
   Open `.env` and fill in:
   - `TMDB_API_KEY` — your TMDB v3 API key (from https://www.themoviedb.org/settings/api)
   - `GEMINI_API_KEY` — your Google Gemini API key (from https://aistudio.google.com/apikey)
   - `GEMINI_MODEL` — defaults to `gemini-3.5-flash-lite`
   - `SECRET_KEY` — a long random string used to sign session JWT cookies (you can generate one with `python -c "import secrets; print(secrets.token_urlsafe(48))"`)
4. **Start the server:**
   ```powershell
   uvicorn main:app --reload
   ```
   *(If Windows Application Control blocks `pip.exe` or `uvicorn.exe`, run via the venv's Python executable instead: `.\venv\Scripts\python.exe -m pip install -r requirements.txt` and `.\venv\Scripts\python.exe -m uvicorn main:app --reload`.)*
   Open [http://127.0.0.1:8000](http://127.0.0.1:8000) in your browser.

---

### Windows (Command Prompt / `cmd.exe`)

1. **Create and activate a virtual environment:**
   ```bat
   python -m venv venv
   venv\Scripts\activate.bat
   ```
2. **Install dependencies:**
   ```bat
   pip install -r requirements.txt
   ```
3. **Create `.env` from `.env.example` and add your keys:**
   ```bat
   copy .env.example .env
   ```
   Edit `.env` to set `TMDB_API_KEY`, `GEMINI_API_KEY`, `GEMINI_MODEL` (optional, defaults to `gemini-3.5-flash-lite`), and `SECRET_KEY`.
4. **Start the server:**
   ```bat
   uvicorn main:app --reload
   ```
   Open [http://127.0.0.1:8000](http://127.0.0.1:8000) in your browser.

---

### macOS / Linux

1. **Create and activate a virtual environment:**
   ```bash
   python3 -m venv venv
   source venv/bin/activate
   ```
2. **Install dependencies:**
   ```bash
   pip install -r requirements.txt
   ```
3. **Create `.env` from `.env.example` and add your keys:**
   ```bash
   cp .env.example .env
   ```
   Open `.env` and fill in:
   - `TMDB_API_KEY` — your TMDB v3 API key
   - `GEMINI_API_KEY` — your Google Gemini API key
   - `GEMINI_MODEL` — optional, defaults to `gemini-3.5-flash-lite`
   - `SECRET_KEY` — a long random string (generate one with `python3 -c "import secrets; print(secrets.token_urlsafe(48))"`)
4. **Start the server:**
   ```bash
   uvicorn main:app --reload
   ```
   Open [http://127.0.0.1:8000](http://127.0.0.1:8000) in your browser.

## Features

- **Multi-user accounts:** Password hashing with `bcrypt` and `httpOnly`, `SameSite=Lax` JWT session cookies.
- **SQLite persistence:** Auto-initializes `./tracker.db` on startup with `PRAGMA foreign_keys = ON` and isolated per-user queues.
- **TMDB search proxy:** Queries TMDB `/search/multi`, filters to movies & TV shows (up to 12 results), caches queries for 5 minutes in memory, and never exposes `TMDB_API_KEY` to the browser.
- **Gemini Watch Assistant:** Uses the official `google-genai` SDK (`gemini-3.5-flash-lite`) via `POST /api/ai/recommend` to analyze your queue, pick what to watch next from saved titles, and suggest new titles with one-click TMDB lookup.
- **Queue management:** Filter by **All**, **Plan to Watch**, **Watching**, and **Done** with live counts, upcoming release countdown badges, 1–5 star ratings, auto-saving personal notes, and item removal.
