"""FastAPI backend for the Movie/Show Queue & Release Tracker."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import secrets
import sqlite3
import time
from typing import Any, Literal

import bcrypt
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from google import genai
from google.genai import errors as genai_errors
from google.genai import types as genai_types
import httpx
import jwt
from pydantic import BaseModel, Field, field_validator

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "tracker.db"
STATIC_DIR = BASE_DIR / "static"

load_dotenv(BASE_DIR / ".env")

logger = logging.getLogger("movie_tracker")
logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)

ACCESS_TOKEN_COOKIE = "access_token"
JWT_ALGORITHM = "HS256"
TOKEN_TTL_SECONDS = 60 * 60 * 24 * 7  # 7 days
SEARCH_CACHE_TTL_SECONDS = 300  # 5 minutes
MAX_CACHE_ENTRIES = 250
TMDB_SEARCH_URL = "https://api.themoviedb.org/3/search/multi"

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"

_EPHEMERAL_SECRET_KEY = secrets.token_urlsafe(32)
# Cache key: normalized query string -> (expiry_monotonic, normalized_items_without_user_state)
_search_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}


def _get_secret_key() -> str:
    """Return the signing secret from env, falling back to an ephemeral key if unset."""
    secret = os.getenv("SECRET_KEY", "").strip()
    if not secret or secret == "replace_with_a_long_random_string":
        return _EPHEMERAL_SECRET_KEY
    return secret


def _get_tmdb_api_key() -> str:
    """Return the TMDB API key from env or raise a clear JSON error."""
    api_key = os.getenv("TMDB_API_KEY", "").strip()
    if not api_key or api_key == "your_tmdb_api_key_here":
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="TMDB_API_KEY is missing or not configured. Set a valid key in .env.",
        )
    return api_key


def _get_gemini_api_key() -> str:
    """Return the Gemini API key from env or raise a clear JSON error."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key or api_key == "your_gemini_api_key_here":
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="GEMINI_API_KEY is missing or not configured. Set a valid key in .env.",
        )
    return api_key


def _get_gemini_model() -> str:
    """Return the configured Gemini model name, defaulting to gemini-2.5-flash."""
    return os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL


def _connect_db() -> sqlite3.Connection:
    """Open a per-request SQLite connection with foreign keys enabled and Row factory."""
    # check_same_thread=False allows FastAPI's threadpool dependencies and async routes
    # to share the single-request connection sequentially without thread affinity errors.
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def get_db():
    """Yield a per-request SQLite connection and close it afterwards."""
    conn = _connect_db()
    try:
        yield conn
    finally:
        conn.close()


def init_db() -> None:
    """Create database tables if they do not exist."""
    conn = _connect_db()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS queue_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                tmdb_id INTEGER NOT NULL,
                media_type TEXT NOT NULL CHECK(media_type IN ('movie', 'tv')),
                title TEXT NOT NULL,
                poster_path TEXT,
                release_date TEXT,
                overview TEXT,
                status TEXT NOT NULL DEFAULT 'plan_to_watch'
                    CHECK(status IN ('plan_to_watch', 'watching', 'done')),
                rating INTEGER CHECK(rating IS NULL OR (rating >= 1 AND rating <= 5)),
                note TEXT DEFAULT '',
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, tmdb_id, media_type)
            );
            """
        )
        conn.commit()
    finally:
        conn.close()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Initialize SQLite schema and warn about default secrets on startup."""
    init_db()
    configured_secret = os.getenv("SECRET_KEY", "").strip()
    if not configured_secret or configured_secret == "replace_with_a_long_random_string":
        logger.warning(
            "SECRET_KEY is not set in .env; using an ephemeral process secret. "
            "Sessions will reset on server restart."
        )
    yield


app = FastAPI(title="Movie/Show Queue & Release Tracker", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


# ---------------------------------------------------------------------------
# Auth helpers & schemas
# ---------------------------------------------------------------------------


def hash_password(password: str) -> str:
    """Hash a plaintext password using bcrypt."""
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    """Verify a plaintext password against a stored bcrypt hash."""
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
    except ValueError:
        return False


def create_access_token(user_id: int, username: str) -> str:
    """Create a signed JWT containing user identity and expiration."""
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(user_id),
        "username": username,
        "iat": now,
        "exp": now + timedelta(seconds=TOKEN_TTL_SECONDS),
    }
    return jwt.encode(payload, _get_secret_key(), algorithm=JWT_ALGORITHM)


def set_session_cookie(response: Response, token: str) -> None:
    """Attach the httpOnly session cookie to the response."""
    response.set_cookie(
        key=ACCESS_TOKEN_COOKIE,
        value=token,
        httponly=True,
        samesite="lax",
        max_age=TOKEN_TTL_SECONDS,
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    """Remove the session cookie from the client."""
    response.delete_cookie(
        key=ACCESS_TOKEN_COOKIE,
        httponly=True,
        samesite="lax",
        path="/",
    )


def get_current_user(
    request: Request,
    db: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    """Read and validate the session JWT cookie, returning the authenticated user."""
    token = request.cookies.get(ACCESS_TOKEN_COOKIE)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
        )

    try:
        payload = jwt.decode(token, _get_secret_key(), algorithms=[JWT_ALGORITHM])
        user_id = int(payload["sub"])
    except (jwt.ExpiredSignatureError, jwt.InvalidTokenError, KeyError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired session.",
        )

    row = db.execute(
        "SELECT id, username FROM users WHERE id = ?",
        (user_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User account not found.",
        )
    return {"id": row["id"], "username": row["username"]}


class AuthPayload(BaseModel):
    """Credentials payload for registration and login."""

    username: str = Field(..., min_length=3, max_length=30)
    password: str = Field(..., min_length=6, max_length=72)

    @field_validator("username")
    @classmethod
    def normalize_username(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 3 or len(cleaned) > 30:
            raise ValueError("Username must be between 3 and 30 characters.")
        if any(ch.isspace() for ch in cleaned):
            raise ValueError("Username cannot contain whitespace.")
        return cleaned

    @field_validator("password")
    @classmethod
    def validate_password_bytes(cls, value: str) -> str:
        if len(value.encode("utf-8")) > 72:
            raise ValueError("Password must not exceed 72 bytes.")
        return value


class QueueCreatePayload(BaseModel):
    """Payload for adding a movie or TV show to the user's queue."""

    tmdb_id: int = Field(..., ge=1)
    media_type: Literal["movie", "tv"]
    title: str = Field(..., min_length=1, max_length=500)
    poster_path: str | None = Field(default=None, max_length=500)
    release_date: str | None = Field(default="", max_length=32)
    overview: str | None = Field(default="", max_length=5000)
    status: Literal["plan_to_watch", "watching", "done"] = "plan_to_watch"


class QueueUpdatePayload(BaseModel):
    """Payload for partially updating a saved queue item."""

    status: Literal["plan_to_watch", "watching", "done"] | None = None
    rating: int | None = Field(default=None, ge=1, le=5)
    note: str | None = Field(default=None, max_length=2000)


# ---------------------------------------------------------------------------
# Frontend entry route
# ---------------------------------------------------------------------------


@app.get("/", include_in_schema=False)
def serve_index() -> FileResponse:
    """Serve the single-page application shell."""
    return FileResponse(STATIC_DIR / "index.html")


# ---------------------------------------------------------------------------
# Auth routes
# ---------------------------------------------------------------------------


@app.post("/api/auth/register", status_code=status.HTTP_201_CREATED)
def register(
    payload: AuthPayload,
    response: Response,
    db: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    """Create a new user account and issue a session cookie."""
    password_hash = hash_password(payload.password)
    try:
        cursor = db.execute(
            "INSERT INTO users (username, password_hash) VALUES (?, ?)",
            (payload.username, password_hash),
        )
        db.commit()
    except sqlite3.IntegrityError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Username is already taken.",
        )

    user_id = cursor.lastrowid
    token = create_access_token(user_id, payload.username)
    set_session_cookie(response, token)
    return {"id": user_id, "username": payload.username}


@app.post("/api/auth/login")
def login(
    payload: AuthPayload,
    response: Response,
    db: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    """Authenticate an existing user and set the session cookie."""
    row = db.execute(
        "SELECT id, username, password_hash FROM users WHERE username = ?",
        (payload.username,),
    ).fetchone()
    if row is None or not verify_password(payload.password, row["password_hash"]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password.",
        )

    token = create_access_token(row["id"], row["username"])
    set_session_cookie(response, token)
    return {"id": row["id"], "username": row["username"]}


@app.post("/api/auth/logout")
def logout(response: Response) -> dict[str, bool]:
    """Clear the session cookie to log the user out."""
    clear_session_cookie(response)
    return {"ok": True}


@app.get("/api/auth/me")
def get_me(current_user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    """Return the currently authenticated user."""
    return current_user


# ---------------------------------------------------------------------------
# TMDB search route (protected)
# ---------------------------------------------------------------------------


def _prune_expired_cache(now: float) -> None:
    """Evict expired entries and bound cache growth."""
    expired_keys = [key for key, (expiry, _) in _search_cache.items() if expiry <= now]
    for key in expired_keys:
        _search_cache.pop(key, None)

    if len(_search_cache) >= MAX_CACHE_ENTRIES:
        oldest_key = min(_search_cache.items(), key=lambda entry: entry[1][0])[0]
        _search_cache.pop(oldest_key, None)


def _normalize_tmdb_results(raw_results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Filter TMDB multi-search items to movies/TV and normalize fields."""
    normalized: list[dict[str, Any]] = []
    for item in raw_results:
        media_type = item.get("media_type")
        if media_type not in ("movie", "tv"):
            continue
        tmdb_id = item.get("id")
        if not isinstance(tmdb_id, int):
            continue

        title = (item.get("title") or item.get("name") or "Untitled").strip()
        release_date = (item.get("release_date") or item.get("first_air_date") or "").strip()
        poster_path = item.get("poster_path")
        overview = (item.get("overview") or "").strip()

        normalized.append(
            {
                "tmdb_id": tmdb_id,
                "media_type": media_type,
                "title": title,
                "poster_path": poster_path if isinstance(poster_path, str) else None,
                "release_date": release_date,
                "overview": overview,
            }
        )
        if len(normalized) >= 12:
            break
    return normalized


async def _fetch_tmdb_multi(api_key: str, query: str) -> httpx.Response:
    """Fetch TMDB multi-search with short retries and IPv4 fallback for transient resets."""
    params = {
        "api_key": api_key,
        "query": query,
        "include_adult": "false",
    }
    headers = {"User-Agent": "WatchQueue/1.0"}
    last_exc: Exception | None = None

    # Attempt 1: default transport; Attempts 2-3: IPv4-only transport in case IPv6 stalls/resets.
    local_addresses: tuple[str | None, ...] = (None, "0.0.0.0", "0.0.0.0")
    for attempt, local_addr in enumerate(local_addresses):
        transport = httpx.AsyncHTTPTransport(
            local_address=local_addr,
            retries=1,
        )
        try:
            async with httpx.AsyncClient(
                timeout=10.0,
                transport=transport,
                headers=headers,
            ) as client:
                return await client.get(TMDB_SEARCH_URL, params=params)
        except httpx.RequestError as exc:
            last_exc = exc
            logger.warning(
                "TMDB attempt %d failed (%s): %r",
                attempt + 1,
                local_addr or "auto",
                exc,
            )
            if attempt < len(local_addresses) - 1:
                await asyncio.sleep(0.35)

    assert last_exc is not None
    raise last_exc


@app.get("/api/search")
async def search_tmdb(
    q: str = Query(..., min_length=1, max_length=200),
    current_user: dict[str, Any] = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    """Search TMDB movies and TV shows with a 5-minute in-memory TTL cache."""
    normalized_query = " ".join(q.strip().lower().split())
    if not normalized_query:
        return {"results": []}

    now = time.monotonic()
    cached = _search_cache.get(normalized_query)

    if cached and cached[0] > now:
        base_items = cached[1]
    else:
        api_key = _get_tmdb_api_key()
        try:
            tmdb_response = await _fetch_tmdb_multi(api_key, normalized_query)
        except httpx.TimeoutException as exc:
            logger.error("TMDB request timed out: %r", exc)
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail="TMDB search request timed out. Please try again.",
            )
        except httpx.RequestError as exc:
            logger.error("TMDB request failed: %r", exc)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Unable to reach TMDB right now. Please try again later.",
            )

        if tmdb_response.status_code == 401:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="TMDB rejected the API key. Check TMDB_API_KEY in your .env file.",
            )
        if tmdb_response.status_code >= 400:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"TMDB returned an error (HTTP {tmdb_response.status_code}).",
            )

        data = tmdb_response.json()
        base_items = _normalize_tmdb_results(data.get("results", []))
        _prune_expired_cache(now)
        _search_cache[normalized_query] = (now + SEARCH_CACHE_TTL_SECONDS, base_items)

    # Check queue membership fresh per user so cached results stay user-isolated.
    rows = db.execute(
        "SELECT tmdb_id, media_type FROM queue_items WHERE user_id = ?",
        (current_user["id"],),
    ).fetchall()
    saved_pairs = {(row["tmdb_id"], row["media_type"]) for row in rows}

    results = [
        {
            **item,
            "already_in_queue": (item["tmdb_id"], item["media_type"]) in saved_pairs,
        }
        for item in base_items
    ]
    return {"results": results}


# ---------------------------------------------------------------------------
# Queue routes (protected, strictly scoped to current_user)
# ---------------------------------------------------------------------------


def _serialize_queue_item(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a SQLite queue_items row into a JSON-serializable dict."""
    return {
        "id": row["id"],
        "user_id": row["user_id"],
        "tmdb_id": row["tmdb_id"],
        "media_type": row["media_type"],
        "title": row["title"],
        "poster_path": row["poster_path"],
        "release_date": row["release_date"] or "",
        "overview": row["overview"] or "",
        "status": row["status"],
        "rating": row["rating"],
        "note": row["note"] or "",
        "created_at": row["created_at"],
    }


@app.get("/api/queue")
def get_queue(
    status_filter: Literal["plan_to_watch", "watching", "done"] | None = Query(
        default=None, alias="status"
    ),
    current_user: dict[str, Any] = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    """Return the logged-in user's queue items and per-status counts."""
    count_rows = db.execute(
        """
        SELECT status, COUNT(*) AS cnt
        FROM queue_items
        WHERE user_id = ?
        GROUP BY status
        """,
        (current_user["id"],),
    ).fetchall()

    counts = {
        "all": 0,
        "plan_to_watch": 0,
        "watching": 0,
        "done": 0,
    }
    for row in count_rows:
        counts[row["status"]] = row["cnt"]
        counts["all"] += row["cnt"]

    if status_filter:
        rows = db.execute(
            """
            SELECT * FROM queue_items
            WHERE user_id = ? AND status = ?
            ORDER BY created_at DESC, id DESC
            """,
            (current_user["id"], status_filter),
        ).fetchall()
    else:
        rows = db.execute(
            """
            SELECT * FROM queue_items
            WHERE user_id = ?
            ORDER BY created_at DESC, id DESC
            """,
            (current_user["id"],),
        ).fetchall()

    return {
        "items": [_serialize_queue_item(row) for row in rows],
        "counts": counts,
    }


@app.post("/api/queue", status_code=status.HTTP_201_CREATED)
def add_to_queue(
    payload: QueueCreatePayload,
    current_user: dict[str, Any] = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    """Add a movie or TV show to the current user's queue."""
    cursor = db.execute(
        """
        INSERT OR IGNORE INTO queue_items (
            user_id, tmdb_id, media_type, title, poster_path, release_date, overview, status
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            current_user["id"],
            payload.tmdb_id,
            payload.media_type,
            payload.title.strip(),
            payload.poster_path,
            (payload.release_date or "").strip(),
            (payload.overview or "").strip(),
            payload.status,
        ),
    )
    db.commit()

    if cursor.rowcount == 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This title is already in your queue.",
        )

    row = db.execute(
        "SELECT * FROM queue_items WHERE id = ? AND user_id = ?",
        (cursor.lastrowid, current_user["id"]),
    ).fetchone()
    return _serialize_queue_item(row)


@app.patch("/api/queue/{item_id}")
def update_queue_item(
    item_id: int,
    payload: QueueUpdatePayload,
    current_user: dict[str, Any] = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    """Update status, rating, and/or note for a queue item owned by the current user."""
    updates: list[str] = []
    params: list[Any] = []

    if "status" in payload.model_fields_set:
        if payload.status is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Status cannot be null.",
            )
        updates.append("status = ?")
        params.append(payload.status)

    if "rating" in payload.model_fields_set:
        updates.append("rating = ?")
        params.append(payload.rating)

    if "note" in payload.model_fields_set:
        updates.append("note = ?")
        params.append("" if payload.note is None else payload.note)

    if not updates:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No valid fields provided for update.",
        )

    params.extend([item_id, current_user["id"]])
    cursor = db.execute(
        f"UPDATE queue_items SET {', '.join(updates)} WHERE id = ? AND user_id = ?",
        params,
    )
    db.commit()

    if cursor.rowcount == 0:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Queue item not found.",
        )

    row = db.execute(
        "SELECT * FROM queue_items WHERE id = ? AND user_id = ?",
        (item_id, current_user["id"]),
    ).fetchone()
    return _serialize_queue_item(row)


@app.delete("/api/queue/{item_id}")
def delete_queue_item(
    item_id: int,
    current_user: dict[str, Any] = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    """Delete a queue item owned by the current user."""
    cursor = db.execute(
        "DELETE FROM queue_items WHERE id = ? AND user_id = ?",
        (item_id, current_user["id"]),
    )
    db.commit()

    if cursor.rowcount == 0:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Queue item not found.",
        )

    return {"deleted": True, "id": item_id}


# ---------------------------------------------------------------------------
# Gemini AI Watch Assistant route (protected)
# ---------------------------------------------------------------------------


class GeminiRecommendRequest(BaseModel):
    """Optional mood or prompt for Gemini recommendations."""

    mood: str = Field(default="", max_length=300)


class GeminiQueuePick(BaseModel):
    """A recommended title already in the user's queue."""

    title: str = Field(description="Exact title from the user's queue.")
    media_type: Literal["movie", "tv"] = Field(description="Media type: movie or tv.")
    reason: str = Field(description="Short 1-sentence reason why this fits right now.")


class GeminiNewSuggestion(BaseModel):
    """A new movie or TV show recommendation not currently in the user's queue."""

    title: str = Field(description="Exact movie or TV show title.")
    media_type: Literal["movie", "tv"] = Field(description="Media type: movie or tv.")
    year: str = Field(description="4-digit release year, or empty string if unknown.")
    reason: str = Field(description="Short 1-sentence reason tailored to the user.")


class GeminiRecommendationResult(BaseModel):
    """Structured output returned by Gemini."""

    summary: str = Field(
        description="Concise 1-2 sentence insight about the user's queue and taste."
    )
    from_queue: list[GeminiQueuePick] = Field(
        description="Up to 3 released picks from the user's plan_to_watch or watching queue."
    )
    new_suggestions: list[GeminiNewSuggestion] = Field(
        description="Up to 4 new movies or shows not already in the user's queue."
    )


@app.post("/api/ai/recommend")
async def recommend_with_gemini(
    payload: GeminiRecommendRequest,
    current_user: dict[str, Any] = Depends(get_current_user),
    db: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    """Use Google Gemini to generate queue insights and personalized watch picks."""
    api_key = _get_gemini_api_key()
    model_name = _get_gemini_model()

    rows = db.execute(
        """
        SELECT title, media_type, release_date, status, rating, note
        FROM queue_items
        WHERE user_id = ?
        ORDER BY created_at DESC, id DESC
        LIMIT 60
        """,
        (current_user["id"],),
    ).fetchall()

    queue_snapshot = [
        {
            "title": row["title"],
            "media_type": row["media_type"],
            "release_date": row["release_date"] or "unknown",
            "status": row["status"],
            "rating": row["rating"],
            "note": (row["note"] or "")[:180],
        }
        for row in rows
    ]

    mood_text = payload.mood.strip() or "Suggest something great to watch next based on my queue."
    today_iso = datetime.now(timezone.utc).date().isoformat()

    prompt = (
        f"Today's date: {today_iso}.\n"
        f"User request / mood: {mood_text}\n\n"
        f"User's current queue (JSON):\n{json.dumps(queue_snapshot, ensure_ascii=False)}\n\n"
        "Instructions:\n"
        "1. Write a concise 1-2 sentence `summary` observing their taste, ratings, or upcoming vs ready-to-watch queue.\n"
        "2. In `from_queue`, pick up to 3 titles strictly from the user's queue above "
        "(preferring status 'plan_to_watch' or 'watching' that have already released on or before today). "
        "If the queue has no eligible items, return an empty list for `from_queue`.\n"
        "3. In `new_suggestions`, recommend up to 4 real movies or TV shows NOT present in their queue above "
        "that match their ratings, notes, and requested mood."
    )

    client = genai.Client(api_key=api_key)
    try:
        response = await client.aio.models.generate_content(
            model=model_name,
            contents=prompt,
            config=genai_types.GenerateContentConfig(
                system_instruction=(
                    "You are a concise, knowledgeable film and TV curator. "
                    "Never invent titles in `from_queue` that are not in the provided queue."
                ),
                response_mime_type="application/json",
                response_schema=GeminiRecommendationResult,
                temperature=0.5,
            ),
        )
    except genai_errors.APIError as exc:
        logger.warning("Gemini API error (%s): %s", getattr(exc, "code", "?"), exc)
        err_code = getattr(exc, "code", None)
        if err_code in (400, 401, 403):
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Gemini API key or model configuration was rejected. Check GEMINI_API_KEY and GEMINI_MODEL in .env.",
            )
        if err_code == 404:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Gemini model '{model_name}' is unavailable or not found. Check GEMINI_MODEL in .env.",
            )
        if err_code == 429:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Gemini API rate limit reached. Please wait a moment and try again.",
            )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Gemini API returned an error. Please try again later.",
        )
    except Exception as exc:
        logger.error("Unexpected Gemini error: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Unable to reach Gemini right now. Please try again later.",
        )

    if not response.text:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Gemini returned an empty response.",
        )

    try:
        parsed = GeminiRecommendationResult.model_validate_json(response.text)
    except Exception as exc:
        logger.warning("Failed to parse Gemini JSON output: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Gemini returned an unexpected format. Please try again.",
        )

    existing_keys = {(row["title"].strip().lower(), row["media_type"]) for row in rows}
    filtered_suggestions = [
        item
        for item in parsed.new_suggestions[:4]
        if (item.title.strip().lower(), item.media_type) not in existing_keys
    ]

    return {
        "model": model_name,
        "summary": parsed.summary,
        "from_queue": [item.model_dump() for item in parsed.from_queue[:3]],
        "new_suggestions": [item.model_dump() for item in filtered_suggestions],
    }
