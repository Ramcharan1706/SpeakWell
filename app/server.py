from __future__ import annotations

import asyncio
import csv
import hmac
import io
import logging
import re
import time
import json
import os
import queue
import threading
import uuid
from collections import deque
from contextlib import contextmanager, asynccontextmanager
from typing import Literal
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, StreamingResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import iterate_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .services import PracticeService, GnaniClient, GeminiConversationClient
from . import security, storage

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "app" / "static"
DB_PATH = Path(os.getenv("DATABASE_PATH", BASE_DIR / "data.sqlite3"))
EVENT_CLIENTS: dict[queue.Queue, str] = {}
EVENT_LOCK = threading.Lock()
EVENT_HISTORY = deque(maxlen=100)
LOGGER = logging.getLogger("uvicorn.error")
MAX_TRANSCRIPT = 2000

@contextmanager
def db(*, migration=False):
    with storage.connect(DB_PATH, migration=migration) as con:
        yield con


def init_db():
    storage.migration_url()  # production must never silently use SQLite
    if not storage.database_url():
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with db(migration=True) as con:
        if not storage.database_url():
            con.execute("PRAGMA journal_mode=WAL")
        else:
            # Serialize schema initialization across concurrent deployments.
            con.execute("SELECT pg_advisory_xact_lock(725143082)").fetchone()
        con.execute("""CREATE TABLE IF NOT EXISTS users (
            id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
            password_hash TEXT NOT NULL, consent INTEGER NOT NULL DEFAULT 0,
            daily_goal INTEGER NOT NULL DEFAULT 1, language TEXT NOT NULL DEFAULT 'en-IN',
            created_at TEXT NOT NULL
        )""")
        # Optional conversation-style preferences; empty means "prefer not to say".
        if storage.database_url():
            for column in ("age_group", "gender"):
                con.execute(f"ALTER TABLE users ADD COLUMN IF NOT EXISTS {column} TEXT NOT NULL DEFAULT ''")
        else:
            user_columns = {row["name"] for row in con.execute("PRAGMA table_info(users)").fetchall()}
            for column in ("age_group", "gender"):
                if column not in user_columns:
                    con.execute(f"ALTER TABLE users ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        con.execute("""CREATE TABLE IF NOT EXISTS auth_sessions (
            id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            expires_at BIGINT NOT NULL
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS sessions (
            id TEXT PRIMARY KEY, exercise_id TEXT NOT NULL, target TEXT NOT NULL,
            transcript TEXT NOT NULL, feedback TEXT NOT NULL, created_at TEXT NOT NULL,
            user_id TEXT REFERENCES users(id) ON DELETE CASCADE
        )""")
        # Preserve v2 local history without assigning it to any new account.
        if storage.database_url():
            con.execute("ALTER TABLE sessions ADD COLUMN IF NOT EXISTS user_id TEXT REFERENCES users(id) ON DELETE CASCADE")
        else:
            columns = {row["name"] for row in con.execute("PRAGMA table_info(sessions)").fetchall()}
            if "user_id" not in columns:
                con.execute("ALTER TABLE sessions ADD COLUMN user_id TEXT REFERENCES users(id) ON DELETE CASCADE")
        con.execute("CREATE INDEX IF NOT EXISTS idx_sessions_owner ON sessions(user_id, created_at DESC)")
        con.execute("""CREATE TABLE IF NOT EXISTS usage_limits (
            bucket TEXT NOT NULL, window_start BIGINT NOT NULL, hits INTEGER NOT NULL,
            PRIMARY KEY (bucket, window_start)
        )""")
        con.execute("CREATE INDEX IF NOT EXISTS idx_usage_window ON usage_limits(window_start)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_auth_sessions_expiry ON auth_sessions(expires_at)")
        con.execute("""CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL
        )""")
        con.execute("INSERT INTO schema_migrations(version, applied_at) VALUES (?,?) ON CONFLICT(version) DO NOTHING",
                    (1, datetime.now(timezone.utc).isoformat()))


def publish(event):
    payload = json.dumps(event, separators=(",", ":"))
    with EVENT_LOCK:
        EVENT_HISTORY.append(payload)
        clients = [q for q, owner in EVENT_CLIENTS.items() if owner == event["user_id"]]
    for client in clients:
        try:
            client.put_nowait(payload)
        except queue.Full:
            pass


def rate_allowed(bucket, limit, seconds):
    now = int(time.time())
    window = now - now % seconds
    with db() as con:
        con.execute("DELETE FROM usage_limits WHERE window_start < ?", (now - 172800,))
        row = con.execute("""INSERT INTO usage_limits(bucket, window_start, hits) VALUES (?, ?, 1)
            ON CONFLICT(bucket, window_start) DO UPDATE SET hits=usage_limits.hits+1
            RETURNING hits""", (bucket, window)).fetchone()
    return row["hits"] <= limit


def get_identity(token):
    claims = security.decode_token(token)
    if not claims:
        return None
    with db() as con:
        user = con.execute("""SELECT u.id, u.email, u.name, u.consent, u.daily_goal, u.language, u.age_group, u.gender
            FROM users u JOIN auth_sessions a ON a.user_id=u.id
            WHERE u.id=? AND a.id=? AND a.expires_at>?""",
            (claims["sub"], claims["jti"], int(time.time()))).fetchone()
    return (dict(user), claims) if user else None


def public_user(user):
    return {**user, "consent": bool(user["consent"])}


def auth_response(user, response):
    session_id = str(uuid.uuid4())
    token, claims = security.issue_token(user["id"], session_id)
    with db() as con:
        con.execute("DELETE FROM auth_sessions WHERE expires_at<=?", (int(time.time()),))
        con.execute("INSERT INTO auth_sessions(id,user_id,expires_at) VALUES (?,?,?)",
                    (session_id, user["id"], claims["exp"]))
    response.set_cookie(security.COOKIE_NAME, token, max_age=security.SESSION_SECONDS,
                        httponly=True, secure=security.secure_cookie(), samesite="strict", path="/")
    return {"user": public_user(user), "csrf": claims["csrf"]}


def same_origin(connection):
    origin = connection.headers.get("origin")
    # Browsers send Origin on mutations and WebSocket handshakes. Non-browser
    # clients without Origin still need valid auth and (for HTTP writes) CSRF.
    try:
        return (not origin or (urlparse(origin).scheme in {"http", "https"} and
                               urlparse(origin).netloc == connection.headers.get("host", ""))) and connection.headers.get("sec-fetch-site") != "cross-site"
    except ValueError:
        return False


def error_response(status, message):
    return security_headers(JSONResponse({"detail": message}, status_code=status,
        headers={"Retry-After": "60"} if status == 429 else {}))


PROVIDER_PATHS = {"/api/gemini/reply", "/api/gemini/reply/stream", "/api/gemini/review", "/api/gnani/speak"}
PUBLIC_API = {"/api/health", "/api/exercises", "/api/conversations", "/api/auth/register", "/api/auth/login", "/api/auth/config"}


def security_headers(response):
    response.headers.update({
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "X-Frame-Options": "DENY",
        "Permissions-Policy": "microphone=(self)",
        "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self' ws: wss:; media-src 'self' blob:; base-uri 'none'; frame-ancestors 'none'",
        "Cache-Control": "no-store",
    })
    if security.secure_cookie():
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    return response

def provider_status_code(exc):
    seen = set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        response = getattr(current, "response", None)
        status_code = getattr(response, "status_code", None)
        if isinstance(status_code, int):
            return status_code
        current = current.__cause__ or current.__context__
    return None

def prisma_connection_error(exc):
    status_code = provider_status_code(exc)
    if status_code == 401:
        return ("Gnani rejected the API key (HTTP 401). Set GNANI_API_KEY to an active "
                "Gnani API Key ID with Prisma access, then restart SpeakWell.")
    if status_code == 403:
        return ("Gnani denied this request (HTTP 403). Check that the API key has Prisma "
                "streaming access for the selected language.")
    return "Prisma streaming connection failed. Check API access and reconnect."

@asynccontextmanager
async def lifespan(_app):
    security.secret_key()
    storage.migration_url()
    if len(registration_code()) > 256:
        raise RuntimeError("REGISTRATION_CODE must be at most 256 characters.")
    if storage.production() and not registration_code() and not public_signup():
        raise RuntimeError("Set REGISTRATION_CODE for an invite-only demo, or ALLOW_PUBLIC_SIGNUP=true explicitly.")
    try:
        for attempt in range(3):
            try:
                await asyncio.to_thread(init_db)
                await asyncio.to_thread(storage.start_pool)
                break
            except storage.DatabaseUnavailable:
                if attempt == 2:
                    raise
                LOGGER.warning("Database not ready; retrying startup (%s/3)", attempt + 1)
                await asyncio.sleep(2 * (attempt + 1))
        LOGGER.info("SpeakWell database initialized (%s)", "PostgreSQL" if storage.database_url() else "SQLite")
        yield
    finally:
        await asyncio.to_thread(storage.close_pool)


app = FastAPI(title="SpeakWell", version="3.1.0", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
service = PracticeService()
gnani = GnaniClient()
gemini = GeminiConversationClient()

def registration_code():
    return os.getenv("REGISTRATION_CODE", "").strip()


def public_signup():
    return os.getenv("ALLOW_PUBLIC_SIGNUP", "false").lower() in {"true", "1", "yes"}


# Render supplies the externally visible hostname. Custom domains can be added.
hosts = [h.strip() for h in os.getenv("ALLOWED_HOSTS", "").split(",") if h.strip()]
if os.getenv("RENDER_EXTERNAL_HOSTNAME"):
    hosts.append(os.environ["RENDER_EXTERNAL_HOSTNAME"])
if hosts:
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)


@app.exception_handler(storage.DatabaseUnavailable)
async def database_error(request: Request, exc: storage.DatabaseUnavailable):
    LOGGER.warning("Database operation unavailable")
    return error_response(503, "Database temporarily unavailable. Try again shortly.")


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    try:
        return await authorize_request(request, call_next)
    except storage.DatabaseUnavailable:
        LOGGER.warning("Database operation unavailable")
        return error_response(503, "Database temporarily unavailable. Try again shortly.")


async def authorize_request(request: Request, call_next):
    path = request.url.path
    method = request.method
    if path.startswith("/api/"):
        if method not in {"GET", "HEAD", "OPTIONS"} and not same_origin(request):
            return error_response(403, "Cross-origin request denied")
        try:
            if int(request.headers.get("content-length", "0")) > 65536:
                return error_response(413, "Request body is too large")
        except ValueError:
            return error_response(400, "Invalid content length")
        if path in {"/api/auth/register", "/api/auth/login"} and method == "POST":
            ip = request.client.host if request.client else "unknown"
            if not await asyncio.to_thread(rate_allowed, "auth:" + ip, 12, 300):
                return error_response(429, "Too many sign-in attempts. Try again later.")
        elif path not in PUBLIC_API:
            identity = await asyncio.to_thread(get_identity, request.cookies.get(security.COOKIE_NAME))
            if not identity:
                return error_response(401, "Sign in to continue.")
            user, claims = identity
            request.state.user, request.state.claims = user, claims
            if method not in {"GET", "HEAD", "OPTIONS"}:
                if not hmac.compare_digest(request.headers.get("x-csrf-token", "").encode(), claims["csrf"].encode()):
                    return error_response(403, "Invalid request token. Reload and try again.")
                if not await asyncio.to_thread(rate_allowed, "write:" + user["id"], 60, 60):
                    return error_response(429, "Too many requests. Try again shortly.")
            if path in PROVIDER_PATHS:
                if not user["consent"]:
                    return error_response(403, "Enable voice and AI provider consent in your profile first.")
                if (not await asyncio.to_thread(rate_allowed, "provider:" + user["id"], 20, 60)
                    or not await asyncio.to_thread(rate_allowed, "provider-day:" + user["id"], 120, 86400)
                    or not await asyncio.to_thread(rate_allowed, "provider-global", 1000, 86400)):
                    return error_response(429, "AI usage limit reached. Try again later.")
    started = time.monotonic()
    response = await call_next(request)
    if path in PROVIDER_PATHS:
        LOGGER.info("provider_request endpoint=%s status=%s elapsed_ms=%d", path, response.status_code, int((time.monotonic()-started)*1000))
    return security_headers(response)


class BodyLimitMiddleware:
    def __init__(self, app, limit=65536):
        self.app, self.limit = app, limit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/api/") or scope["method"] not in {"POST", "PUT", "PATCH", "DELETE"}:
            return await self.app(scope, receive, send)
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body.extend(message.get("body", b""))
            if len(body) > self.limit:
                return await error_response(413, "Request body is too large")(scope, receive, send)
            if not message.get("more_body", False):
                break
        payload = bytes(body)
        delivered = False
        async def replay():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": payload, "more_body": False}
            return await receive()
        return await self.app(scope, replay, send)


app.add_middleware(BodyLimitMiddleware)


@app.get("/api/auth/config")
def auth_config():
    return {"invite_required": bool(registration_code())}


class RegisterRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    name: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=8, max_length=128)
    consent: bool = False
    age_confirmed: bool = False
    invite_code: str = Field(default="", max_length=256)


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=128)


class ProfileRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    daily_goal: int = Field(ge=1, le=20)
    language: str = Field(max_length=16)
    consent: bool
    # None keeps the saved value, so older clients do not erase it.
    age_group: Literal["", "18-24", "25-40", "41+"] | None = None
    gender: Literal["", "female", "male"] | None = None


class DeleteAccountRequest(BaseModel):
    password: str = Field(min_length=1, max_length=128)


@app.post("/api/auth/register", status_code=201)
def register(body: RegisterRequest, response: Response):
    required = registration_code()
    if required and not hmac.compare_digest(body.invite_code.encode(), required.encode()):
        raise HTTPException(403, "A valid invitation code is required.")
    if storage.production() and not required and not public_signup():
        raise HTTPException(403, "Public registration is disabled.")
    if (gemini.configured or gnani.configured) and not body.age_confirmed:
        raise HTTPException(400, "AI and voice services require age confirmation.")
    email, name = body.email.strip().lower(), body.name.strip()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email) or not name:
        raise HTTPException(400, "Enter a valid email address and name.")
    user = {"id": str(uuid.uuid4()), "email": email, "name": name, "consent": int(body.consent),
            "daily_goal": 1, "language": "en-IN", "age_group": "", "gender": ""}
    password = security.hash_password(body.password)
    with db() as con:
        row = con.execute("""INSERT INTO users(id,email,name,password_hash,consent,daily_goal,language,created_at)
            VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(email) DO NOTHING RETURNING id""",
            (user["id"], email, name, password, user["consent"], 1, "en-IN", datetime.now(timezone.utc).isoformat())).fetchone()
    if not row:
        raise HTTPException(409, "An account could not be created with that email.")
    return auth_response(user, response)


@app.post("/api/auth/login")
def login(body: LoginRequest, response: Response):
    with db() as con:
        row = con.execute("SELECT * FROM users WHERE email=?", (body.email.strip().lower(),)).fetchone()
    # A dummy hash keeps unknown-account checks computationally similar.
    dummy = "pbkdf2_sha256$600000$" + "00"*16 + "$" + "00"*32
    if not security.verify_password(body.password, row["password_hash"] if row else dummy) or not row:
        raise HTTPException(401, "Email or password is incorrect.")
    user = {key: row[key] for key in ("id","email","name","consent","daily_goal","language","age_group","gender")}
    return auth_response(user, response)


@app.get("/api/me")
def me(request: Request):
    return {"user": public_user(request.state.user), "csrf": request.state.claims["csrf"]}


@app.put("/api/me")
def update_profile(body: ProfileRequest, request: Request):
    if not body.name.strip() or body.language not in GeminiConversationClient.LANGUAGE_NAMES:
        raise HTTPException(400, "Invalid name or language.")
    age_group = request.state.user["age_group"] if body.age_group is None else body.age_group
    gender = request.state.user["gender"] if body.gender is None else body.gender
    with db() as con:
        con.execute("UPDATE users SET name=?,daily_goal=?,language=?,consent=?,age_group=?,gender=? WHERE id=?",
            (body.name.strip(), body.daily_goal, body.language, int(body.consent), age_group, gender,
             request.state.user["id"]))
    user = {**request.state.user, "name": body.name.strip(), "daily_goal": body.daily_goal,
        "language": body.language, "consent": int(body.consent),
        "age_group": age_group, "gender": gender}
    return {"user": public_user(user)}


@app.post("/api/auth/logout")
def logout(request: Request, response: Response):
    with db() as con:
        con.execute("DELETE FROM auth_sessions WHERE id=?", (request.state.claims["jti"],))
    response.delete_cookie(security.COOKIE_NAME, path="/", secure=security.secure_cookie(), httponly=True, samesite="strict")
    return {"ok": True}


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=12, max_length=128)


@app.post("/api/me/password")
def change_password(body: PasswordChangeRequest, request: Request):
    owner = request.state.user["id"]
    if not rate_allowed("password:" + owner, 5, 300):
        raise HTTPException(429, "Too many attempts. Try again later.")
    with db() as con:
        row = con.execute("SELECT password_hash FROM users WHERE id=?", (owner,)).fetchone()
        if not row or not security.verify_password(body.current_password, row["password_hash"]):
            raise HTTPException(403, "Incorrect password.")
        con.execute("UPDATE users SET password_hash=? WHERE id=?", (security.hash_password(body.new_password), owner))
        # Sign out every other device; keep this one signed in.
        con.execute("DELETE FROM auth_sessions WHERE user_id=? AND id<>?", (owner, request.state.claims["jti"]))
    return {"ok": True}


@app.post("/api/me/delete")
def delete_account(body: DeleteAccountRequest, request: Request, response: Response):
    owner = request.state.user["id"]
    with db() as con:
        row = con.execute("SELECT password_hash FROM users WHERE id=?", (owner,)).fetchone()
        if not row or not security.verify_password(body.password, row["password_hash"]):
            raise HTTPException(403, "Incorrect password.")
        con.execute("DELETE FROM users WHERE id=?", (owner,))
    response.delete_cookie(security.COOKIE_NAME, path="/", secure=security.secure_cookie(), httponly=True, samesite="strict")
    return {"ok": True}


@app.get("/")
async def home():
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})

@app.get("/api/health")
async def health():
    def check():
        with db() as con:
            con.execute("SELECT 1").fetchone()
    try:
        await asyncio.wait_for(asyncio.to_thread(check), timeout=4)
    except Exception:
        return JSONResponse({"ok": False, "app": "SpeakWell", "database": "unavailable"}, status_code=503)
    return {"ok": True, "app": "SpeakWell", "database": "ready"}

@app.get("/api/exercises")
async def exercises():
    return {"exercises": service.exercises()}

@app.get("/api/conversations")
async def conversations():
    return {"conversations": service.conversations()}

@app.get("/api/gnani/status")
async def gnani_status():
    return gnani.status()

@app.get("/api/gemini/status")
async def gemini_status():
    return gemini.status()

def session_rows(owner, limit=None):
    sql = "SELECT id, exercise_id, target, transcript, feedback, created_at FROM sessions WHERE user_id=? ORDER BY created_at DESC"
    params = (owner,)
    if limit:
        sql += " LIMIT ?"
        params += (limit,)
    with db() as con:
        rows = con.execute(sql, params).fetchall()
    return [{**dict(row), "feedback": json.loads(row["feedback"])} for row in rows]


@app.get("/api/sessions")
def sessions(request: Request):
    return {"sessions": session_rows(request.state.user["id"], 50)}


@app.delete("/api/sessions/{session_id}")
def delete_session(session_id: str, request: Request):
    owner = request.state.user["id"]
    with db() as con:
        row = con.execute("DELETE FROM sessions WHERE id=? AND user_id=? RETURNING id", (session_id, owner)).fetchone()
    if not row:
        raise HTTPException(404, "Session not found.")
    publish({"id": str(uuid.uuid4()), "user_id": owner, "type": "session.deleted"})
    return {"ok": True}


@app.get("/api/usage")
def usage(request: Request):
    owner = request.state.user["id"]
    now = int(time.time())
    with db() as con:
        row = con.execute("SELECT hits FROM usage_limits WHERE bucket=? AND window_start=?",
            ("provider-day:" + owner, now - now % 86400)).fetchone()
    used = min(120, row["hits"]) if row else 0
    return {"provider_requests_today": used, "daily_limit": 120, "remaining": 120-used, "timezone": "UTC"}


@app.get("/api/progress")
def progress(request: Request):
    rows = session_rows(request.state.user["id"])
    today = datetime.now(timezone.utc).date()
    counts = {}
    scores = []
    for row in rows:
        day = row["created_at"][:10]
        counts[day] = counts.get(day, 0) + 1
        score = row["feedback"].get("prompt_word_overlap_percent")
        if isinstance(score, (int, float)):
            scores.append(score)
    days = [(today - timedelta(days=6-i)).isoformat() for i in range(7)]
    streak, cursor = 0, today if counts.get(today.isoformat()) else today - timedelta(days=1)
    while counts.get(cursor.isoformat()):
        streak += 1
        cursor -= timedelta(days=1)
    recent = sum(counts.get(day, 0) for day in days)
    goal = request.state.user["daily_goal"]
    recommendation = ("Try a guided speaking exercise to begin." if not rows else
        "Try the interview conversation and review your wording." if recent >= 3 else
        "Aim for a short daily practice session to build consistency.")
    return {"total": len(rows), "today": counts.get(today.isoformat(), 0), "daily_goal": goal,
            "streak": streak, "average_overlap": round(sum(scores)/len(scores)) if scores else None,
            "recent_days": [{"date": day, "count": counts.get(day, 0)} for day in days],
            "recommendation": recommendation, "latest": rows[0]["created_at"] if rows else None,
            "timezone": "UTC"}


def csv_safe(value):
    text = str(value)
    return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r", "\n")) else text


@app.get("/api/sessions/export")
def export_sessions(request: Request):
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Date (UTC)", "Activity", "Transcript", "Prompt word overlap (%)", "Completed turns"])
    for row in session_rows(request.state.user["id"]):
        f = row["feedback"]
        writer.writerow([csv_safe(x) for x in (row["created_at"], row["target"], row["transcript"],
            f.get("prompt_word_overlap_percent", ""), f.get("completed_turns", ""))])
    return Response(output.getvalue(), media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="speakwell-practice.csv"'})


class FeedbackRequest(BaseModel):
    exercise_id: str = Field(min_length=1, max_length=80)
    transcript: str = Field(min_length=1, max_length=MAX_TRANSCRIPT)

class ConversationTurnRequest(BaseModel):
    turn_index: int = Field(ge=0, le=4)
    transcript: str = Field(min_length=1, max_length=MAX_TRANSCRIPT)

class ConversationRequest(BaseModel):
    conversation_id: str = Field(min_length=1, max_length=80)
    turns: list[ConversationTurnRequest] = Field(min_length=1, max_length=5)

class GeminiMessageRequest(BaseModel):
    role: str = Field(pattern="^(user|model)$")
    text: str = Field(min_length=1, max_length=2000)

class GeminiReplyRequest(BaseModel):
    action: str = Field(pattern="^(start|reply)$")
    scenario: str = Field(min_length=1, max_length=80)
    language: str = Field(default="en-IN", max_length=16)
    history: list[GeminiMessageRequest] = Field(default_factory=list, max_length=14)
    custom_context: str | None = Field(default=None, max_length=240)

class GeminiSaveRequest(BaseModel):
    scenario: str = Field(min_length=1, max_length=80)
    history: list[GeminiMessageRequest] = Field(min_length=2, max_length=40)
    custom_context: str | None = Field(default=None, max_length=240)

class SpeakRequest(BaseModel):
    text: str = Field(min_length=1, max_length=1000)
    language: str = Field(default="en-IN", max_length=16)

def save_practice_result(result, owner):
    session_id = str(uuid.uuid4())
    created_at = datetime.now(timezone.utc).isoformat()
    with db() as con:
        con.execute("INSERT INTO sessions(id, exercise_id, target, transcript, feedback, created_at, user_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (session_id, result["exercise_id"], result["target"], result["transcript"],
             json.dumps(result["feedback"]), created_at, owner))
    result.update({"session_id": session_id, "created_at": created_at})
    publish({"id": session_id, "user_id": owner, "type": "session.created"})
    return result

@app.post("/api/practice/feedback", status_code=201)
def practice_feedback(body: FeedbackRequest, request: Request):
    try:
        result = service.feedback(body.model_dump())
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return save_practice_result(result, request.state.user["id"])

@app.post("/api/conversations/complete", status_code=201)
def complete_conversation(body: ConversationRequest, request: Request):
    try:
        result = service.conversation_feedback(body.model_dump())
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return save_practice_result(result, request.state.user["id"])

def learner_style(request):
    """Saved preferences from the signed-in account, omitting unset ones."""
    return {key: request.state.user[key] for key in ("age_group", "gender") if request.state.user.get(key)}


@app.post("/api/gemini/reply")
async def gemini_reply(body: GeminiReplyRequest, request: Request):
    try:
        history = [message.model_dump() for message in body.history]
        reply, model = await asyncio.to_thread(
            gemini.reply_with_model, body.scenario, body.language, history, body.action == "start",
            **({"custom_context": body.custom_context} if body.scenario == "custom" else {}),
            **learner_style(request),
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except RuntimeError as exc:
        raise HTTPException(502, str(exc))
    return {"reply": reply, "model": model}

@app.post("/api/gemini/reply/stream")
async def gemini_reply_stream(body: GeminiReplyRequest, request: Request):
    try:
        history = [message.model_dump() for message in body.history]
        chunks, model = await asyncio.to_thread(
            gemini.stream_reply_with_model,
            body.scenario,
            body.language,
            history,
            body.action == "start",
            **({"custom_context": body.custom_context} if body.scenario == "custom" else {}),
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except RuntimeError as exc:
        raise HTTPException(502, str(exc))

    async def stream():
        try:
            async for text in iterate_in_threadpool(chunks):
                yield f"data: {json.dumps({'type': 'chunk', 'text': text})}\n\n"
            yield f"data: {json.dumps({'type': 'done', 'model': model})}\n\n"
        except RuntimeError as exc:
            yield f"data: {json.dumps({'type': 'error', 'message': str(exc)})}\n\n"

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )

@app.post("/api/gemini/save", status_code=201)
def save_gemini_conversation(body: GeminiSaveRequest, request: Request):
    history = [message.model_dump() for message in body.history]
    if history[-1]["role"] != "model" or len(history) % 2:
        raise HTTPException(400, "Finish the conversation before saving it")
    if sum(message["role"] == "user" for message in history) < 2:
        raise HTTPException(400, "Have at least one conversation turn before saving")
    if any(message["role"] == history[index - 1]["role"]
           for index, message in enumerate(history) if index):
        raise HTTPException(400, "Conversation messages must alternate between user and assistant")
    transcript = "\n".join(
        f"{'You' if message['role'] == 'user' else 'Gemini'}: {message['text']}"
        for message in history
    )
    if len(transcript) > 16000:
        raise HTTPException(400, "Conversation is too long to save")
    scenario_title = "Open conversation" if body.scenario == gemini.OPEN_SCENARIO else next(
        (item["title"] for item in service.conversations() if item["id"] == body.scenario), None
    )
    if body.scenario == "job-interview":
        scenario_title = "Job interview"
    elif body.scenario == "custom" and body.custom_context and 3 <= len(body.custom_context.strip()) <= 240:
        scenario_title = body.custom_context.strip()
    if not scenario_title:
        raise HTTPException(400, "Choose a valid conversation scenario")
    result = {
        "exercise_id": "gemini-conversation",
        "target": f"AI conversation · {scenario_title}",
        "transcript": transcript,
        "feedback": {
            "activity_type": "ai_conversation",
            "completed_turns": sum(message["role"] == "user" for message in history) - 1,
            "message": "Conversation saved for your reflection.",
            "disclaimer": "AI replies are generated for practice. They do not measure pronunciation or provide clinical advice.",
        },
    }
    return save_practice_result(result, request.state.user["id"])

class ReviewRequest(BaseModel):
    text: str = Field(min_length=3, max_length=2000)
    language: str = Field(default="en-IN", max_length=16)


@app.post("/api/gemini/review")
async def review_text(body: ReviewRequest):
    try:
        result = await asyncio.to_thread(gemini.review_text, body.text, body.language)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except RuntimeError as exc:
        raise HTTPException(502, str(exc))
    return {"review": result, "disclaimer": "AI-generated text suggestions may be imperfect. Not a pronunciation or clinical assessment."}


@app.post("/api/gnani/speak")
async def speak(body: SpeakRequest):
    try:
        audio, content_type = await asyncio.to_thread(gnani.synthesize, body.text, body.language)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(502 if isinstance(exc, RuntimeError) else 400, str(exc))
    from fastapi.responses import Response
    return Response(audio, media_type=content_type if content_type.startswith("audio/") else "audio/wav",
                    headers={"Cache-Control": "no-store"})

@app.get("/api/events")
async def events(request: Request):
    owner = request.state.user["id"]
    token = request.cookies.get(security.COOKIE_NAME)
    async def stream():
        q = queue.Queue(maxsize=50)
        with EVENT_LOCK:
            EVENT_CLIENTS[q] = owner
            history = [item for item in EVENT_HISTORY if json.loads(item).get("user_id") == owner]
        try:
            for item in history[-20:]:
                event = json.loads(item)
                event.pop("user_id", None)
                yield f"event: session\ndata: {json.dumps(event)}\n\n"
            last_check = time.monotonic()
            while True:
                now = time.monotonic()
                if now - last_check >= 10:
                    try:
                        if not await asyncio.to_thread(get_identity, token):
                            return
                    except storage.DatabaseUnavailable:
                        return
                    last_check = now
                    # Periodic refresh lets other workers' saved sessions appear too.
                    yield 'event: sync\ndata: {}\n\n'
                try:
                    item = q.get_nowait()
                    event = json.loads(item)
                    event.pop("user_id", None)
                    yield f"event: session\ndata: {json.dumps(event)}\n\n"
                except queue.Empty:
                    await asyncio.sleep(1)
        finally:
            with EVENT_LOCK:
                EVENT_CLIENTS.pop(q, None)
    return StreamingResponse(stream(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})


@app.websocket("/ws/prisma")
async def prisma_stream(websocket: WebSocket):
    if not same_origin(websocket):
        await websocket.close(code=1008, reason="Origin not allowed")
        return
    token = websocket.cookies.get(security.COOKIE_NAME)
    try:
        identity = await asyncio.to_thread(get_identity, token)
    except storage.DatabaseUnavailable:
        await websocket.close(code=1013, reason="Database unavailable; retry shortly")
        return
    if not identity or not identity[0]["consent"]:
        await websocket.close(code=1008, reason="Sign in and enable provider consent")
        return
    owner = identity[0]["id"]
    try:
        if (not await asyncio.to_thread(rate_allowed, "speech:" + owner, 8, 60)
            or not await asyncio.to_thread(rate_allowed, "provider-day:" + owner, 120, 86400)
            or not await asyncio.to_thread(rate_allowed, "provider-global", 1000, 86400)):
            await websocket.close(code=1008, reason="Speech usage limit reached")
            return
    except storage.DatabaseUnavailable:
        await websocket.close(code=1013, reason="Database unavailable; retry shortly")
        return
    if not gnani.configured:
        await websocket.accept()
        await websocket.send_json({"type": "error", "message": "Gnani API key is not configured. Add it to .env and restart."})
        await websocket.close(code=1011)
        return
    await websocket.accept()
    stream = None
    receive_task = None
    try:
        from gnani.stt import GnaniSTTStreamClient, StreamTranscriptEvent, StreamProcessingEvent, StreamErrorEvent
        language = websocket.query_params.get("language", "en-IN")
        allowed = GnaniSTTStreamClient.supported_languages()
        if language not in allowed:
            await websocket.send_json({"type": "error", "message": "Unsupported language selection."})
            await websocket.close(code=1008)
            return
        stream = GnaniSTTStreamClient(api_key=gnani.api_key, language_code=language,
            sample_rate=16000)
        await asyncio.wait_for(stream.connect(), timeout=15)
        await websocket.send_json({"type": "ready", "provider": "Gnani Prisma v3.0", "sample_rate": 16000, "frame_bytes": 1024})

        async def forward_events():
            async for event in stream:
                if isinstance(event, StreamTranscriptEvent):
                    await websocket.send_json({"type": "transcript", "text": event.text,
                        "latency_ms": getattr(event, "latency", None),
                        "language": getattr(event, "detected_language_code", None),
                        "segment_index": getattr(event, "segment_index", None)})
                elif isinstance(event, StreamProcessingEvent):
                    await websocket.send_json({"type": "processing"})
                elif isinstance(event, StreamErrorEvent):
                    await websocket.send_json({"type": "error", "message": "Gnani reported a streaming error."})
        receive_task = asyncio.create_task(forward_events())
        total_bytes = 0
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            try:
                message = await asyncio.wait_for(websocket.receive(), timeout=min(15, max(0.1, deadline-time.monotonic())))
            except asyncio.TimeoutError:
                break
            if message["type"] == "websocket.disconnect":
                break
            if message.get("bytes") is not None:
                frame = message["bytes"]
                if len(frame) != 1024:
                    await websocket.send_json({"type": "error", "message": "Audio frame must be exactly 1,024 bytes (16 kHz mono PCM16)."})
                    continue
                total_bytes += len(frame)
                if total_bytes > 16_000 * 2 * 60:
                    await websocket.send_json({"type": "error", "message": "Session reached the 60-second audio limit."})
                    break
                await asyncio.wait_for(stream.send_audio(frame), timeout=10)
            elif message.get("text"):
                command = json.loads(message["text"])
                if command.get("type") == "stop":
                    break
        if stream:
            await asyncio.wait_for(stream.close(), timeout=5)
        if receive_task:
            try:
                await asyncio.wait_for(receive_task, timeout=2)
            except Exception:
                receive_task.cancel()
        await websocket.send_json({"type": "complete"})
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        try:
            await websocket.send_json({"type": "error", "message": prisma_connection_error(exc)})
            await websocket.close(code=1011)
        except Exception:
            pass
    finally:
        if receive_task and not receive_task.done():
            receive_task.cancel()
        if stream:
            try:
                await asyncio.wait_for(stream.close(), timeout=5)
            except Exception:
                pass

def main():
    import uvicorn
    uvicorn.run(app, host=os.getenv("HOST", "127.0.0.1"),
                port=int(os.getenv("PORT", "8000")), reload=False, ws_max_size=65536, timeout_graceful_shutdown=20, ws_ping_interval=20, ws_ping_timeout=20)

if __name__ == "__main__":
    main()
