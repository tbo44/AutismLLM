from fastapi import FastAPI, HTTPException, Header, Query as QueryParam, Cookie, Form, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, StrictBool
from typing import Literal
from enum import Enum
import pytz
from datetime import datetime, timezone, timedelta
import logging
import logging.handlers
import json
import hmac
import math
import os
import re
import asyncio
import secrets
import tempfile
import time
from pathlib import Path
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from threading import Event

from app import notifications
from app.github_backup_status import render_status as render_github_backup_status
from app.github_backup_status import render_notification_status as render_backup_notification_status
from app.github_backup_status import render_notification_history as render_backup_notification_history
from app.github_backup_alerts import monitor_backup_alerts
from app import github_backup_history_health
from app.github_backup_status import STATUS_PATH as BACKUP_STATUS_PATH
from app.test_alert_attempts import AttemptCapacityError, TestAlertAttemptStore
from app.postgres_test_alert_attempts import (
    PostgresTestAlertAttemptStore, create_test_alert_attempt_store,
)
from rag import answerer
from rag import timeout_metrics
from rag.llm_client import chat_cancelled, check_chat_cancelled

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

# Ensure log directory exists
Path("logs").mkdir(exist_ok=True)

# ── Re-index history logger (logs/reindex.log) ──────────────────────────────
# Dedicated logger so every re-index (scheduled or manual) is appended to a
# persistent file with its result (success/failure + chunk count).
_reindex_logger = logging.getLogger("maya.reindex_history")
_reindex_logger.setLevel(logging.INFO)
_reindex_logger.propagate = False
if not _reindex_logger.handlers:
    _reindex_fh = logging.handlers.RotatingFileHandler(
        "logs/reindex.log", maxBytes=512 * 1024, backupCount=3
    )
    _reindex_fh.setFormatter(
        logging.Formatter("%(asctime)s  %(levelname)-7s  %(message)s")
    )
    _reindex_logger.addHandler(_reindex_fh)

# ── Questions / feedback loggers (logs/questions.log, logs/feedback.log) ────
# Same size-based rotation as reindex.log so these JSON-lines files stay
# bounded. Message-only format preserves the existing one-JSON-object-per-line
# layout that the admin dashboard readers parse.
def _make_jsonl_logger(name: str, path: str) -> logging.Logger:
    lg = logging.getLogger(name)
    lg.setLevel(logging.INFO)
    lg.propagate = False
    if not lg.handlers:
        fh = logging.handlers.RotatingFileHandler(
            path, maxBytes=512 * 1024, backupCount=3, encoding="utf-8"
        )
        fh.setFormatter(logging.Formatter("%(message)s"))
        lg.addHandler(fh)
    return lg

_questions_logger = _make_jsonl_logger("maya.questions_log", "logs/questions.log")
_feedback_logger = _make_jsonl_logger("maya.feedback_log", "logs/feedback.log")

# ── Scheduled re-index configuration ────────────────────────────────────────
# A lightweight async scheduler keeps Maya's knowledge base fresh without anyone
# having to remember to hit /admin/crawl. All settings are env-configurable.
def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")

# Enabled by default; set SCHEDULED_REINDEX_ENABLED=false to turn off.
_SCHEDULED_REINDEX_ENABLED: bool = _env_bool("SCHEDULED_REINDEX_ENABLED", True)
# Hour of day (UK time) to run the nightly re-index. Default 2 = 2am.
try:
    _REINDEX_SCHEDULE_HOUR: int = int(os.environ.get("REINDEX_SCHEDULE_HOUR", "2"))
except ValueError:
    _REINDEX_SCHEDULE_HOUR = 2
_REINDEX_SCHEDULE_HOUR = max(0, min(23, _REINDEX_SCHEDULE_HOUR))
# "crawl" = full live crawl + reindex (keeps Hounslow info fresh); "seed" = seed-only.
_SCHEDULED_REINDEX_MODE: str = os.environ.get("SCHEDULED_REINDEX_MODE", "crawl").strip().lower()
_UK_TZ = pytz.timezone("Europe/London")

# ── Admin token ────────────────────────────────────────────────────────────
# Use ADMIN_TOKEN if configured; otherwise keep a random fallback in memory.
# Staff should set ADMIN_TOKEN in the Replit Secrets panel so the password
# stays the same across restarts and deployments (see replit.md).
_ADMIN_TOKEN: str = os.environ.get("ADMIN_TOKEN", "").strip() or secrets.token_urlsafe(32)
_ADMIN_TOKEN_IS_PERSISTENT: bool = bool(os.environ.get("ADMIN_TOKEN", "").strip())
if not _ADMIN_TOKEN_IS_PERSISTENT:
    logger.warning(
        "ADMIN_TOKEN is not set. The temporary admin password is not printed. "
        "To enable staff sign-in, set ADMIN_TOKEN in your shell or in Replit "
        "(Tools → Secrets), then restart and sign in at /admin/login."
    )

# Browser credentials are signed independently of the configured password.
_ADMIN_COOKIE_NAME = "maya_admin"
_ADMIN_SESSION_SECONDS = 12 * 60 * 60
_ADMIN_SESSION_SECRET = os.environ.get("SESSION_SECRET", "").strip().encode() or secrets.token_bytes(32)
_ADMIN_SESSION_PATTERN = re.compile(r"v1\.([0-9]{1,12})\.[A-Za-z0-9_-]{43}\.([0-9a-f]{64})")

app = FastAPI(title="Maya – Autism Hounslow Assistant", version="2.0.0")

_rag_system = None
_index_compatibility_error = None
_startup_complete = False
_startup_failed = False
# Keep provider-backed chats serial as before, without blocking the request
# loop or taking shared worker threads while queued. Loads and reloads use
# the same worker so they cannot replace RAG components during an answer.
_rag_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="maya-rag")
_CHAT_TIMEOUT_SECONDS = 35.0  # Includes time spent waiting for the RAG worker.

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.mount("/static", StaticFiles(directory="static"), name="static")


# ──────────────────────────────────────────────────────────────────────
# Startup / background RAG initialisation
# ──────────────────────────────────────────────────────────────────────

async def _run_rag_work(func, *args):
    # Don't shield this await: cancellation can drop work that's still queued.
    # A running call keeps the sole worker through provider transport deadline
    # cancellation and connection cleanup. An already-received HTTP 429 sets
    # the cooldown before the next chat can start; never free admission early.
    return await asyncio.get_running_loop().run_in_executor(_rag_executor, func, *args)


class _ChatDisconnected(Exception):
    """The visitor left before their answer was ready."""


async def _run_chat_work(request: Request, *args):
    async def wait_for_disconnect():
        # FastAPI has already read and validated the complete request body.
        # A normal HTTP route is not automatically cancelled on this event.
        while True:
            message = await request.receive()
            if message["type"] == "http.disconnect":
                return

    cancelled = Event()
    work = asyncio.create_task(_run_rag_work(_answer_chat, *args, cancelled))
    disconnected = asyncio.create_task(wait_for_disconnect())
    try:
        done, _ = await asyncio.wait(
            (work, disconnected), return_when=asyncio.FIRST_COMPLETED,
        )
        if disconnected in done:
            disconnected.result()
            raise _ChatDisconnected
        return work.result()
    finally:
        # Signal a running pipeline without interrupting its in-flight response:
        # a late 429 must still establish the pause before admission is freed.
        cancelled.set()
        # Cancelling work propagates to the executor future, dropping queued
        # jobs. Already-running synchronous work still owns the sole worker.
        # Also stop listening on success, timeout, or caller cancellation.
        work.cancel()
        disconnected.cancel()
        await asyncio.gather(work, disconnected, return_exceptions=True)


async def initialize_rag_background():
    global _rag_system, _startup_complete, _startup_failed
    _startup_complete = False
    _startup_failed = False
    await asyncio.sleep(0.1)
    logger.info("🚀 Maya background initialisation starting...")
    start_time = datetime.now()
    try:
        _rag_system = await _run_rag_work(_initialize_rag_sync, False)
        elapsed = (datetime.now() - start_time).total_seconds()
        _startup_complete = True
        logger.info(f"✅ Maya ready! Background initialisation completed in {elapsed:.1f}s")
    except Exception as e:
        logger.error(f"❌ Background initialisation failed: {str(e)}", exc_info=True)
        _startup_complete = False
        _startup_failed = True


def _initialize_rag_sync(force_reload=True):
    logger.info("📦 Loading RAG system...")
    rag_system = _load_rag_system(force_reload=force_reload)
    logger.info("🔥 Warming up RAG components...")
    try:
        rag_system.vector_store.embedder.encode(["warmup"])
        logger.info("✅ SentenceTransformer warmed")
    except Exception as e:
        logger.warning(f"Embedder warmup failed (non-critical): {e}")
    try:
        rag_system.vector_store.search("warmup test", n_results=1)
        logger.info("✅ ChromaDB warmed")
    except Exception as e:
        logger.warning(f"ChromaDB warmup failed (non-critical): {e}")
    return rag_system


@app.on_event("startup")
async def startup_event():
    import asyncio
    logger.info("🚀 Maya server starting – spawning background RAG initialisation task...")
    asyncio.create_task(initialize_rag_background())
    if _SCHEDULED_REINDEX_ENABLED:
        asyncio.create_task(_scheduled_reindex_loop())
    else:
        logger.info("⏰ Scheduled re-index disabled (SCHEDULED_REINDEX_ENABLED=false).")
    _load_login_lockouts()
    asyncio.create_task(_login_attempts_pruner_loop())
    if _env_bool("GITHUB_BACKUP_MONITOR_ENABLED", True):
        app.state.github_backup_monitor = asyncio.create_task(monitor_backup_alerts())
    logger.info("✅ Server startup event complete – background task spawned")


@app.on_event("shutdown")
async def stop_backup_monitor():
    task = getattr(app.state, "github_backup_monitor", None)
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def _load_rag_system(*, force_reload=False):
    global _rag_system, _index_compatibility_error
    if not force_reload and _rag_system is not None and _rag_system.initialized:
        return _rag_system
    start_time = datetime.now()
    from rag.rag_system import get_rag_system
    from rag.vector_store import IndexCompatibilityError
    rag_system = get_rag_system() if _rag_system is None or force_reload else _rag_system
    try:
        rag_system.initialize()
    except IndexCompatibilityError as exc:
        _index_compatibility_error = str(exc)
        raise
    _index_compatibility_error = None
    _rag_system = rag_system
    elapsed = (datetime.now() - start_time).total_seconds()
    logger.info(f"✅ RAG system loaded in {elapsed:.1f}s")
    return _rag_system


# ──────────────────────────────────────────────────────────────────────
# Data models
# ──────────────────────────────────────────────────────────────────────

class ComprehensionLevel(str, Enum):
    clear    = "clear"
    standard = "standard"
    complex  = "complex"


class Query(BaseModel):
    question: str
    comprehension_level: ComprehensionLevel = ComprehensionLevel.standard


class Source(BaseModel):
    title: str
    url: str
    publisher: str


class Answer(BaseModel):
    answer: str
    timestamp: str
    sources: list[Source] = []
    disclaimer: str = (
        "Maya provides general guidance only — not medical, legal, or financial advice. "
        "For medical concerns contact your GP or NHS 111. Emergencies: call 999. "
        "For SEND/legal advice: IPSEA or Citizens Advice."
    )


class FeedbackPayload(BaseModel):
    question: str = ""
    response_id: str = ""
    issue_type: str = ""
    comment: str = ""


# ──────────────────────────────────────────────────────────────────────
# Logging helpers
# ──────────────────────────────────────────────────────────────────────

def _log_question(question: str, source_ids: list):
    """Append question text + retrieved source IDs to logs/questions.log.
    No user identity (IP, name, session) is ever stored."""
    try:
        entry = {
            "ts": datetime.utcnow().isoformat(),
            "question": question,
            "source_ids": source_ids[:6]
        }
        _questions_logger.info(json.dumps(entry))
    except Exception as e:
        logger.warning(f"Question log write failed: {e}")


def _log_feedback(payload: FeedbackPayload):
    """Append feedback submission to logs/feedback.log (no PII)."""
    try:
        entry = {
            "ts": datetime.utcnow().isoformat(),
            "issue_type": payload.issue_type,
            "response_id": payload.response_id,
            "q_len": len(payload.question),
            "has_comment": bool(payload.comment.strip())
        }
        _feedback_logger.info(json.dumps(entry))
    except Exception as e:
        logger.warning(f"Feedback log write failed: {e}")


# ──────────────────────────────────────────────────────────────────────
# Routes
# ──────────────────────────────────────────────────────────────────────

@app.get("/")
async def root():
    return FileResponse(
        "static/index.html",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0"
        }
    )


@app.get("/health")
async def health():
    """Ultra-lightweight health check — responds immediately."""
    return {"status": "ok"}


@app.get("/status")
async def status():
    return {
        "status": "ok",
        "service": "maya-autism-hounslow",
        "rag_ready": _startup_complete,
        # Readiness takes precedence after a successful re-index reload.
        # Exception details stay in server logs, never in this public response.
        "rag_status": "ready" if _startup_complete else "failed" if _startup_failed else "loading",
    }


@app.get("/warmup")
async def warmup():
    return await _run_rag_work(_check_rag_warmup)


def _check_rag_warmup():
    result = {"ok": True, "startup_complete": _startup_complete, "components": {}}
    if _rag_system is None or not _rag_system.initialized:
        try:
            _load_rag_system()
            result["components"]["rag_loaded"] = True
        except Exception as e:
            result["ok"] = False
            result["error"] = str(e)
            return result
    try:
        _rag_system.vector_store.embedder.encode(["hello"])
        result["components"]["embedder"] = "ok"
    except Exception as e:
        result["components"]["embedder"] = f"error: {e}"
        result["ok"] = False
    try:
        _rag_system.vector_store.search("hello", n_results=1)
        result["components"]["chromadb"] = "ok"
    except Exception as e:
        result["components"]["chromadb"] = f"error: {e}"
        result["ok"] = False
    return result


@app.post("/chat", response_model=Answer)
async def chat(query: Query, request: Request):
    """Answer questions using the RAG pipeline with safety guardrails."""
    london_tz = pytz.timezone("Europe/London")
    timestamp = datetime.now(london_tz).strftime("%Y-%m-%d %H:%M:%S %Z")
    logger.info(f"📖 Comprehension: {query.comprehension_level.value}  Q-len: {len(query.question)}")

    # The RAG worker may be occupied by initialization or another answer.
    # Return urgent guidance locally. Staff only need a fixed operational event:
    # never pass crisis wording to the question logger or a background task.
    crisis_response = answerer.get_crisis_response(query.question)
    if crisis_response:
        logger.info("event=crisis_response_served")
        return Answer(answer=crisis_response, timestamp=f"Last checked: {timestamp}", sources=[])

    timeout_state = timeout_metrics.ChatTimeoutState()
    try:
        deadline = time.monotonic() + _CHAT_TIMEOUT_SECONDS
        result = await asyncio.wait_for(
            _run_chat_work(request, query, deadline, timeout_state), timeout=_CHAT_TIMEOUT_SECONDS,
        )
        answer_text = result.get("answer", "")
        sources_list = result.get("sources", [])

        sources = [Source(**src) for src in sources_list]
        return Answer(answer=answer_text, timestamp=f"Last checked: {timestamp}", sources=sources)

    except _ChatDisconnected:
        return JSONResponse(status_code=499, content={"detail": "Client disconnected"})
    except (TimeoutError, answerer.ChatTimeout):
        timeout_state.record()
        logger.info("event=chat_timeout")
        text = answerer.apply_guardrails(query.question) or answerer.CHAT_TIMEOUT_REPLY
        return Answer(answer=text, timestamp=f"Last checked: {timestamp}", sources=[])
    except Exception as e:
        logger.error(f"Error processing question: {str(e)}", exc_info=True)
        text = answerer.apply_guardrails(query.question) or (
            "Sorry, I encountered an error. Please try your question again."
        )
        return Answer(answer=text, timestamp=f"Last checked: {timestamp}", sources=[])


def _answer_chat(query: Query, deadline: float, timeout_state=None, cancelled=None):
    metrics_token = timeout_metrics.current_chat.set(timeout_state)
    token = answerer.chat_deadline.set(deadline)
    cancellation_token = chat_cancelled.set(cancelled)
    try:
        answerer.check_chat_deadline()
        check_chat_cancelled()
        if timeout_state is not None:
            timeout_state.phase("knowledge_base")
        rag_system = _load_rag_system()
        answerer.check_chat_deadline()
        check_chat_cancelled()
        result = rag_system.answer_question(
            query.question, comprehension_level=query.comprehension_level.value,
        )
        answerer.check_chat_deadline()
        check_chat_cancelled()
        _log_question(query.question, [source.get("url", "") for source in result.get("sources", [])])
        return result
    finally:
        chat_cancelled.reset(cancellation_token)
        answerer.chat_deadline.reset(token)
        timeout_metrics.current_chat.reset(metrics_token)


# ──────────────────────────────────────────────────────────────────────
# Acronym glossary API
# GET  /api/acronyms        — public; returns the current glossary as JSON
# POST /api/acronyms        — admin; add or overwrite an entry
# PUT  /api/acronyms/{key}  — admin; update an existing entry
# DELETE /api/acronyms/{key}— admin; remove an entry
# ──────────────────────────────────────────────────────────────────────
_ACRONYMS_PATH = Path("data/acronyms.json")
_acronyms_lock = asyncio.Lock()


def _load_acronyms() -> dict:
    """Load a glossary; never treat damaged or unreadable content as empty."""
    try:
        data = json.loads(_ACRONYMS_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or any(
            not isinstance(key, str) or not key.strip() or not isinstance(value, str)
            for key, value in data.items()
        ):
            raise ValueError("Glossary must be an object of acronym definitions")
        return data
    except FileNotFoundError:
        # Preserve first-use creation when no glossary has been installed yet.
        return {}
    except (OSError, UnicodeError, ValueError):
        logger.error("Glossary could not be read or decoded; refusing to treat it as empty.")
        raise HTTPException(
            status_code=503,
            detail="The glossary file is unreadable or damaged. No changes were saved. "
                   "Ask an administrator to check its permissions or restore a valid copy.",
        ) from None


def _save_acronyms(data: dict) -> None:
    """Write completely to a sibling file, then atomically replace the glossary."""
    temporary_path = None
    try:
        encoded = json.dumps(data, ensure_ascii=False, indent=2)
        _ACRONYMS_PATH.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=_ACRONYMS_PATH.parent,
            prefix=f".{_ACRONYMS_PATH.name}.", suffix=".tmp", delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(encoded)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, _ACRONYMS_PATH)
    except (OSError, TypeError, ValueError):
        logger.error("Could not save glossary atomically; original glossary left unchanged.")
        raise HTTPException(
            status_code=503,
            detail="The glossary could not be saved. The original file has not been changed. "
                   "Ask an administrator to check disk space and file permissions.",
        ) from None
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                logger.warning("Could not remove temporary glossary file.")


class AcronymEntry(BaseModel):
    key: str
    definition: str


@app.get("/api/acronyms")
async def get_acronyms():
    """Return the full acronym glossary as a JSON object. No authentication required."""
    return _load_acronyms()


@app.post("/api/acronyms", status_code=201)
async def add_acronym(
    entry: AcronymEntry,
    x_admin_token: str | None = Header(default=None),
    session_cookie: str | None = Cookie(default=None, alias=_ADMIN_COOKIE_NAME),
):
    """Add or overwrite a glossary entry. Requires admin authentication."""
    _check_admin_token(x_admin_token, session_cookie)
    key = entry.key.strip().upper()
    definition = entry.definition.strip()
    if not key or not definition:
        raise HTTPException(status_code=422, detail="Both 'key' and 'definition' are required.")
    async with _acronyms_lock:
        data = _load_acronyms()
        data[key] = definition
        _save_acronyms(data)
    logger.info(f"Acronym added/updated: {key!r}")
    return {"key": key, "definition": definition}


@app.put("/api/acronyms/{key}")
async def update_acronym(
    key: str,
    entry: AcronymEntry,
    x_admin_token: str | None = Header(default=None),
    session_cookie: str | None = Cookie(default=None, alias=_ADMIN_COOKIE_NAME),
):
    """Update an existing glossary entry. Requires admin authentication."""
    _check_admin_token(x_admin_token, session_cookie)
    key = key.strip().upper()
    definition = entry.definition.strip()
    if not definition:
        raise HTTPException(status_code=422, detail="'definition' is required.")
    async with _acronyms_lock:
        data = _load_acronyms()
        if key not in data:
            raise HTTPException(status_code=404, detail=f"Acronym {key!r} not found.")
        data[key] = definition
        _save_acronyms(data)
    logger.info(f"Acronym updated: {key!r}")
    return {"key": key, "definition": definition}


@app.delete("/api/acronyms/{key}", status_code=200)
async def delete_acronym(
    key: str,
    x_admin_token: str | None = Header(default=None),
    session_cookie: str | None = Cookie(default=None, alias=_ADMIN_COOKIE_NAME),
):
    """Delete a glossary entry. Requires admin authentication."""
    _check_admin_token(x_admin_token, session_cookie)
    key = key.strip().upper()
    async with _acronyms_lock:
        data = _load_acronyms()
        if key not in data:
            raise HTTPException(status_code=404, detail=f"Acronym {key!r} not found.")
        del data[key]
        _save_acronyms(data)
    logger.info(f"Acronym deleted: {key!r}")
    return {"deleted": key}


@app.post("/feedback")
async def feedback(payload: FeedbackPayload):
    """
    Accept a feedback or issue report from the UI.
    Logs the submission to logs/feedback.log — no personal information stored.
    """
    _log_feedback(payload)
    logger.info(f"Feedback received: type={payload.issue_type!r}")
    return {"status": "received", "message": "Thank you for your feedback."}


# ──────────────────────────────────────────────────────────────────────
# Admin dashboard  GET /admin
# Protected by the staff session cookie or the X-Admin-Token header.
# ──────────────────────────────────────────────────────────────────────

# ── Login rate limiting ────────────────────────────────────────────────
# After LOGIN_MAX_ATTEMPTS failed attempts within LOGIN_LOCKOUT_SECONDS,
# the client IP is locked out until the window expires.
# Set LOGIN_MAX_ATTEMPTS=0 to disable (not recommended).
try:
    _LOGIN_MAX_ATTEMPTS: int = int(os.environ.get("LOGIN_MAX_ATTEMPTS", "5"))
except ValueError:
    _LOGIN_MAX_ATTEMPTS = 5

try:
    _LOGIN_LOCKOUT_SECONDS: int = int(os.environ.get("LOGIN_LOCKOUT_SECONDS", "900"))
except ValueError:
    _LOGIN_LOCKOUT_SECONDS = 900  # 15 minutes

# Runtime store uses monotonic timestamps. Active lockouts are also persisted with
# wall-clock expiry timestamps so they can be reconstructed after a restart.
import time as _time
_login_attempts: dict[str, dict] = {}
_LOGIN_LOCKOUTS_PATH = Path(
    os.environ.get("LOGIN_LOCKOUTS_PATH", "logs/login_lockouts.json")
)


def _save_login_lockouts() -> None:
    """Atomically persist active lockouts using restart-safe wall-clock expiries."""
    monotonic_now = _time.monotonic()
    wall_now = _time.time()
    active = {
        ip: wall_now + (entry.get("locked_until", 0) - monotonic_now)
        for ip, entry in _login_attempts.items()
        if entry.get("locked_until", 0) > monotonic_now
    }
    try:
        _LOGIN_LOCKOUTS_PATH.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = _LOGIN_LOCKOUTS_PATH.with_suffix(
            _LOGIN_LOCKOUTS_PATH.suffix + ".tmp"
        )
        temporary_path.write_text(json.dumps(active), encoding="utf-8")
        temporary_path.replace(_LOGIN_LOCKOUTS_PATH)
    except OSError:
        logger.exception("Could not persist admin login lockouts.")


def _load_login_lockouts() -> int:
    """Load unexpired lockouts from disk, ignoring malformed or expired entries."""
    try:
        saved = json.loads(_LOGIN_LOCKOUTS_PATH.read_text(encoding="utf-8"))
        if not isinstance(saved, dict):
            raise ValueError("lockout file must contain an object")
    except FileNotFoundError:
        return 0
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        logger.warning("Could not load admin login lockouts; ignoring invalid file.")
        return 0

    wall_now = _time.time()
    monotonic_now = _time.monotonic()
    loaded = 0
    for ip, wall_expiry in saved.items():
        if not isinstance(ip, str) or not isinstance(wall_expiry, (int, float)):
            continue
        remaining = wall_expiry - wall_now
        if remaining <= 0:
            continue
        _login_attempts[ip] = {
            "count": _LOGIN_MAX_ATTEMPTS,
            "window_start": monotonic_now,
            "locked_until": monotonic_now + remaining,
        }
        loaded += 1
    _save_login_lockouts()
    return loaded


def _prune_login_attempts() -> int:
    """Remove _login_attempts entries whose lockout and tracking window have both expired.

    An entry is safe to delete when:
      - its locked_until timestamp has passed (or was never set), AND
      - its window_start is older than LOGIN_LOCKOUT_SECONDS
    Returns the number of entries pruned.
    """
    now = _time.monotonic()
    stale = [
        ip for ip, entry in _login_attempts.items()
        if entry.get("locked_until", 0) <= now
        and now - entry.get("window_start", 0) > _LOGIN_LOCKOUT_SECONDS
    ]
    for ip in stale:
        _login_attempts.pop(ip, None)
    if stale:
        _save_login_lockouts()
        logger.debug(f"Login-attempt pruner removed {len(stale)} stale entries.")
    return len(stale)


async def _login_attempts_pruner_loop() -> None:
    """Background task: prune expired lockout entries every 5 minutes."""
    _PRUNE_INTERVAL_SECONDS = 300  # 5 minutes
    while True:
        await asyncio.sleep(_PRUNE_INTERVAL_SECONDS)
        try:
            pruned = _prune_login_attempts()
            if pruned:
                logger.info(f"Login-attempt pruner: removed {pruned} expired entries.")
        except Exception:
            logger.exception("Login-attempt pruner encountered an unexpected error.")

# Comma-separated list of trusted proxy IPs (e.g. a load-balancer or Replit's proxy).
# When the immediate peer matches one of these, the rightmost non-trusted IP in
# X-Forwarded-For is used instead of the raw socket address.  Leave unset (default)
# to use the raw socket address only, which is safe and cannot be spoofed.
_TRUSTED_PROXY_IPS: set[str] = {
    ip.strip()
    for ip in os.environ.get("TRUSTED_PROXY_IPS", "").split(",")
    if ip.strip()
}


def _token_is_valid(token: str | None) -> bool:
    """Constant-time check of a candidate token against ADMIN_TOKEN."""
    if not token:
        return False
    return secrets.compare_digest(token.strip().encode(), _ADMIN_TOKEN.encode())


def _sign_admin_session(payload: str) -> str:
    # Bind the signature to the current admin password so changing it also
    # invalidates existing sessions, without putting the password in the cookie.
    message = b"maya/admin-session\0" + payload.encode("ascii") + b"\0" + _ADMIN_TOKEN.encode()
    return hmac.digest(_ADMIN_SESSION_SECRET, message, "sha256").hex()


def _new_admin_session() -> str:
    expires_at = int(time.time()) + _ADMIN_SESSION_SECONDS
    payload = f"v1.{expires_at}.{secrets.token_urlsafe(32)}"
    return f"{payload}.{_sign_admin_session(payload)}"


def _admin_session_is_valid(cookie: str | None) -> bool:
    if not cookie:
        return False
    match = _ADMIN_SESSION_PATTERN.fullmatch(cookie)
    if not match:
        return False
    expiry, signature = match.groups()
    if time.time() >= int(expiry):
        return False
    payload = cookie.rsplit(".", 1)[0]
    return secrets.compare_digest(signature, _sign_admin_session(payload))


def _admin_is_authenticated(token_header: str | None, session_cookie: str | None) -> bool:
    return _token_is_valid(token_header) or _admin_session_is_valid(session_cookie)


def _check_admin_token(
    token_header: str | None,
    session_cookie: str | None = None,
):
    """Require the script password header or a valid browser session."""
    if _admin_is_authenticated(token_header, session_cookie):
        return
    if not any((token_header, session_cookie)):
        raise HTTPException(status_code=401, detail="Admin token required (sign in at /admin/login).")
    raise HTTPException(status_code=403, detail="Invalid admin token.")


def _read_feedback_log(limit: int = 50) -> list[dict]:
    """Return newest feedback across the active log and three retained backups."""
    if limit <= 0:
        return []
    path = Path("logs/feedback.log")
    entries = []
    # Rotation order is append order: active is newest, .3 is oldest.
    # Do not depend on timestamps, which may be missing in older submissions.
    for log_path in [path, *(Path(f"{path}.{i}") for i in range(1, 4))]:
        try:
            lines = log_path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            continue
        except (OSError, UnicodeError):
            logger.warning("Could not read feedback log file %s; skipping.", log_path)
            continue
        for line in reversed(lines):
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            entries.append(entry)
            if len(entries) >= limit:
                return entries
    return entries


def _read_questions_stats() -> dict:
    """
    Parse logs/questions.log and its rotated backups and return:
      - top_sources: list of (url, count) — top 10 most-retrieved source URLs
      - questions_7d: count of questions logged in the last 7 days
      - total_questions: total question entries retained across the logs
    """
    path = Path("logs/questions.log")
    paths = [path, *(Path(f"{path}.{i}") for i in range(1, 4))]
    existing_paths = [candidate for candidate in paths if candidate.exists()]
    if not existing_paths:
        return {"top_sources": [], "questions_7d": 0, "total_questions": 0}

    cutoff = datetime.now(timezone.utc) - timedelta(days=7)
    url_counter: Counter = Counter()
    questions_7d = 0
    total = 0

    for log_path in existing_paths:
        try:
            lines = log_path.read_text(encoding="utf-8").splitlines()
        except Exception:
            continue
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            total += 1
            ts_str = entry.get("ts", "")
            try:
                ts = datetime.fromisoformat(ts_str)
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                if ts >= cutoff:
                    questions_7d += 1
            except (ValueError, TypeError):
                pass
            for url in entry.get("source_ids", []):
                if url:
                    url_counter[url] += 1

    top_sources = url_counter.most_common(10)
    return {
        "top_sources": top_sources,
        "questions_7d": questions_7d,
        "total_questions": total,
    }


def _read_reindex_history(limit: int = 15) -> list[dict]:
    """
    Parse logs/reindex.log and return the most recent `limit` runs, newest first.

    Each line is written by `_record_reindex_result` via `_reindex_logger` in the
    format: "<asctime>  <LEVEL>  [<source>] SUCCESS|FAILURE — <detail>".
    Returns a list of dicts: {"ts", "level", "source", "outcome", "detail"}.
    """
    path = Path("logs/reindex.log")
    if not path.exists():
        return []

    line_re = re.compile(
        r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:,\d+)?)\s+"
        r"(?P<level>\w+)\s+(?P<msg>.*)$"
    )
    msg_re = re.compile(r"^\[(?P<source>[^\]]*)\]\s+(?P<outcome>\S+)\s+(?:—|-)?\s*(?P<detail>.*)$")

    entries: list[dict] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
        for line in lines:
            line = line.strip()
            if not line:
                continue
            m = line_re.match(line)
            if not m:
                continue
            ts = m.group("ts")
            level = m.group("level")
            msg = m.group("msg").strip()
            source = "—"
            outcome = "—"
            detail = msg
            mm = msg_re.match(msg)
            if mm:
                source = mm.group("source") or "—"
                outcome = mm.group("outcome") or "—"
                detail = (mm.group("detail") or "").strip()
            entries.append(
                {"ts": ts, "level": level, "source": source, "outcome": outcome, "detail": detail}
            )
    except Exception:
        pass

    return list(reversed(entries))[:limit]


def _read_kb_health() -> dict:
    """
    Collect knowledge-base health for the admin dashboard:
      - total_chunks: current chunk count from the live vector store (or None)
      - running / last_run / last_result / alert / schedule: from _crawl_status
      - history: recent re-index runs parsed from logs/reindex.log
    """
    total_chunks = None
    compatibility_error = _index_compatibility_error
    try:
        if _rag_system is not None and getattr(_rag_system, "vector_store", None):
            cs = _rag_system.vector_store.get_collection_stats()
            if isinstance(cs, dict):
                total_chunks = cs.get("total_chunks")
                compatibility_error = cs.get("error")
    except Exception:
        total_chunks = None

    next_run = (
        _next_scheduled_run().isoformat() if _SCHEDULED_REINDEX_ENABLED else None
    )
    try:
        from rag.crawler import CrawlCache
        cache_summary = CrawlCache().expiry_summary(within_days=7)
    except Exception:
        cache_summary = {
            "total_entries": 0,
            "expiring_entries": 0,
            "within_days": 7,
        }

    return {
        "total_chunks": total_chunks,
        "compatibility_error": compatibility_error,
        "running": _crawl_status["running"],
        "last_run": _crawl_status["last_run"],
        "last_result": _crawl_status["last_result"],
        "alert": _crawl_status["alert"],
        "schedule": {
            "enabled": _SCHEDULED_REINDEX_ENABLED,
            "hour_uk": _REINDEX_SCHEDULE_HOUR,
            "mode": _SCHEDULED_REINDEX_MODE,
            "next_run": next_run,
        },
        "email_alerts": notifications.get_status(),
        "history": _read_reindex_history(),
        "cache": cache_summary,
    }


def _fmt_uk_time(iso_str: str | None) -> str:
    """Format a UTC ISO timestamp (e.g. '2026-06-08T16:11:00Z') in UK local time."""
    if not iso_str:
        return "Never"
    try:
        s = iso_str.replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(_UK_TZ).strftime("%d %b %Y %H:%M %Z")
    except (ValueError, TypeError):
        return str(iso_str)


def _provider_pause_seconds() -> float | None:
    """Read the current client's snapshot without loading RAG or entering its queue."""
    llm_client = getattr(_rag_system, "llm_client", None)
    return llm_client.rate_limit_remaining_seconds() if llm_client is not None else None


def _provider_pause_display(seconds: float | None) -> dict[str, str]:
    if seconds is None:
        snapshot = {
            "badge": "badge-none",
            "label": "Status unavailable",
            "detail": "The provider client is not ready in this process.",
        }
    elif seconds > 0:
        remaining = math.ceil(seconds)
        unit = "second" if remaining == 1 else "seconds"
        snapshot = {
            "badge": "badge-run",
            "label": "Provider calls paused",
            "detail": f"About {remaining:,} {unit} remaining.",
        }
    else:
        snapshot = {
            "badge": "badge-ok",
            "label": "No active pause",
            "detail": "No local rate-limit pause is active.",
        }
    return {
        **snapshot,
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
    }


def _render_admin_html(
    feedback: list[dict], stats: dict, kb: dict, *, provider_pause: dict[str, str] | None = None,
) -> str:
    """Build and return the admin dashboard as a self-contained HTML string."""
    github_backup_html = render_github_backup_status()
    backup_notification_html = render_backup_notification_status()
    backup_notification_history_html = render_backup_notification_history()
    test_attempt_script = (
        Path(__file__).resolve().parent.parent / "static" / "admin-test-attempts.js"
    ).read_text(encoding="utf-8")

    if provider_pause is None:
        provider_pause = _provider_pause_display(None)
    timeouts = timeout_metrics.snapshot()["counts"]

    def _esc(s: str) -> str:
        return (
            str(s)
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
        )

    feedback_rows = ""
    for entry in feedback:
        ts = _esc(entry.get("ts", "—"))
        issue = _esc(entry.get("issue_type", "—") or "—")
        has_comment = "Yes" if entry.get("has_comment") else "No"
        q_len = _esc(str(entry.get("q_len", "—")))
        feedback_rows += (
            f"<tr><td>{ts}</td><td>{issue}</td>"
            f"<td>{q_len}</td><td>{has_comment}</td></tr>\n"
        )
    if not feedback_rows:
        feedback_rows = '<tr><td colspan="4" class="empty">No feedback entries yet.</td></tr>'

    source_rows = ""
    for url, count in stats["top_sources"]:
        url_esc = _esc(url)
        source_rows += (
            f'<tr><td><a href="{url_esc}" target="_blank" rel="noopener">{url_esc}</a></td>'
            f"<td>{count}</td></tr>\n"
        )
    if not source_rows:
        source_rows = '<tr><td colspan="2" class="empty">No source data yet.</td></tr>'

    # ── Knowledge Base health ──────────────────────────────────────────────
    last_result = kb.get("last_result") or {}
    last_run_uk = _fmt_uk_time(kb.get("last_run"))

    total_chunks = kb.get("total_chunks")
    chunks_display = "—" if total_chunks is None else str(total_chunks)
    kb_running_js = "true" if kb.get("running") else "false"

    if kb.get("running"):
        kb_status_html = '<span class="badge badge-run">Re-indexing now…</span>'
        last_outcome = "In progress"
        last_detail = ""
    elif last_result.get("success"):
        kb_status_html = '<span class="badge badge-ok">Success</span>'
        last_outcome = "Success"
        parts = []
        if last_result.get("total_chunks") is not None:
            parts.append(f"{last_result['total_chunks']} chunks")
        if last_result.get("seed_chunks") is not None:
            parts.append(f"seed {last_result['seed_chunks']}")
        if last_result.get("crawled_chunks") is not None:
            parts.append(f"crawled {last_result['crawled_chunks']}")
        last_detail = _esc(", ".join(parts))
    elif last_result.get("success") is False:
        last_outcome = (
            "Reload failed" if last_result.get("index_success") and last_result.get("reload_success") is False
            else "Refresh incomplete" if last_result.get("index_success") else "Failed"
        )
        kb_status_html = f'<span class="badge badge-err">{last_outcome}</span>'
        err = (
            last_result.get("error")
            or last_result.get("stderr_tail")
            or (f"exit code {last_result['exit_code']}" if last_result.get("exit_code") is not None else "Unknown error")
        )
        last_detail = _esc(str(err))
    else:
        kb_status_html = '<span class="badge badge-none">No runs yet</span>'
        last_outcome = "—"
        last_detail = ""

    elapsed = last_result.get("elapsed_seconds")
    duration_display = f"{elapsed}s" if elapsed is not None else "—"
    cache = kb.get("cache") or {}
    cache_total = cache.get("total_entries", 0)
    cache_expiring = cache.get("expiring_entries", 0)
    cache_window = cache.get("within_days", 7)
    cache_rows = "".join(
        f'<tr><td class="cache-url">{_esc(page["url"])}</td>'
        f'<td>{_esc(_fmt_uk_time(page["expires_at"]))}</td></tr>'
        for page in cache.get("expiring_pages", [])
    ) or '<tr><td colspan="2" class="empty">No cached pages due to expire in this window.</td></tr>'

    schedule = kb.get("schedule") or {}
    if schedule.get("enabled"):
        sched_text = (
            f"Daily at {schedule.get('hour_uk', '?'):02d}:00 UK "
            f"(mode: {_esc(str(schedule.get('mode', '?')))}) · "
            f"next: {_fmt_uk_time(schedule.get('next_run'))}"
        )
    else:
        sched_text = "Disabled"

    alert = kb.get("alert") or {}
    kb_alert_html = ""
    if alert.get("message"):
        kb_alert_html = (
            f'<div class="alert">⚠️ {_esc(alert["message"])} '
            f'<span class="alert-at">({_fmt_uk_time(alert.get("at"))})</span></div>'
        )
    kb_compat_alert_html = ""
    if kb.get("compatibility_error"):
        kb_compat_alert_html = (
            f'<div class="alert" role="alert">{_esc(kb["compatibility_error"])}</div>'
        )

    # ── Email alert status ─────────────────────────────────────────────────
    retry_storage = kb.get("test_email_storage") or {}
    retry_storage_ready = retry_storage.get("ready") is True
    retry_storage_html = (
        f'<span class="badge {"badge-ok" if retry_storage_ready else "badge-err"}">'
        f'{"Ready" if retry_storage_ready else "Unavailable"}</span> '
        f'{_esc(retry_storage.get("message", "Retry storage has not been checked. Reload this page before sending."))}'
    )
    email_alerts = kb.get("email_alerts") or {}
    email_alerts_json = json.dumps(email_alerts).replace("<", "\\u003c")
    if email_alerts.get("configured"):
        recipient = _esc(email_alerts.get("recipient_display") or "unknown")
        email_status_html = f'<span class="badge badge-ok">On</span> &nbsp;<span style="font-size:0.85rem;font-weight:400;color:#444">{recipient}</span>'
        if email_alerts.get("throttled"):
            throttle_until = _esc(_fmt_uk_time(email_alerts.get("next_allowed_at")))
            email_status_html += (
                f' &nbsp;<span style="font-size:0.8rem;font-weight:400;color:#9a5b00">'
                f'throttled until {throttle_until}</span>'
            )
        last_alert_str = _fmt_uk_time(email_alerts.get("last_sent_at"))
    else:
        email_status_html = (
            '<span class="badge badge-none">Off</span>'
            ' &nbsp;<span style="font-size:0.8rem;color:#777">'
            'Set <code>REINDEX_ALERT_EMAIL_TO</code> in Secrets to enable</span>'
        )
        last_alert_str = "—"

    history_rows = ""
    for h in kb.get("history", []):
        outcome = h.get("outcome", "—")
        oc_cls = "ok" if outcome.upper() == "SUCCESS" else ("err" if outcome.upper() == "FAILURE" else "")
        history_rows += (
            f"<tr><td>{_esc(h.get('ts', '—'))}</td>"
            f"<td>{_esc(h.get('source', '—'))}</td>"
            f'<td class="{oc_cls}">{_esc(outcome)}</td>'
            f"<td>{_esc(h.get('detail', ''))}</td></tr>\n"
        )
    if not history_rows:
        history_rows = '<tr><td colspan="4" class="empty">No re-index history yet.</td></tr>'

    generated_at = datetime.now(pytz.timezone("Europe/London")).strftime("%d %b %Y %H:%M %Z")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Maya Admin Dashboard</title>
<style>
  *, *::before, *::after {{ box-sizing: border-box; }}
  body {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: #f5f7fa; color: #1a1a2e; margin: 0; padding: 1.5rem;
  }}
  h1 {{ font-size: 1.5rem; margin: 0 0 0.25rem; }}
  .meta {{ color: #666; font-size: 0.85rem; margin-bottom: 2rem; }}
  .cards {{ display: flex; gap: 1rem; flex-wrap: wrap; margin-bottom: 2rem; }}
  .card {{
    background: #fff; border-radius: 8px; padding: 1.25rem 1.75rem;
    box-shadow: 0 1px 4px rgba(0,0,0,.08); min-width: 160px;
  }}
  .card .num {{ font-size: 2.5rem; font-weight: 700; color: #5b3fa6; line-height: 1; }}
  .card .label {{ font-size: 0.8rem; color: #666; margin-top: 0.3rem; }}
  h2 {{ font-size: 1.1rem; margin: 0 0 0.75rem; border-bottom: 2px solid #ede9f9; padding-bottom: 0.4rem; }}
  section {{ background: #fff; border-radius: 8px; padding: 1.25rem 1.5rem;
             box-shadow: 0 1px 4px rgba(0,0,0,.08); margin-bottom: 1.5rem; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.85rem; }}
  th {{ text-align: left; padding: 0.4rem 0.6rem; background: #f0ecfc;
        font-weight: 600; color: #4a3580; }}
  td {{ padding: 0.4rem 0.6rem; border-bottom: 1px solid #f0f0f0; vertical-align: top; }}
  tr:last-child td {{ border-bottom: none; }}
  td.empty {{ color: #999; font-style: italic; }}
  td.ok {{ color: #1b7a3d; font-weight: 600; }}
  td.err {{ color: #b00020; font-weight: 600; }}
  a {{ color: #5b3fa6; word-break: break-all; }}
  .footer {{ font-size: 0.75rem; color: #aaa; text-align: center; margin-top: 2rem; }}
  .kb-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
              gap: 0.75rem 1.5rem; margin-bottom: 1rem; }}
  .kb-item .kb-label {{ font-size: 0.75rem; color: #666; text-transform: uppercase;
                        letter-spacing: 0.03em; }}
  .kb-item .kb-val {{ font-size: 1.05rem; font-weight: 600; margin-top: 0.15rem; }}
  .badge {{ display: inline-block; padding: 0.15rem 0.6rem; border-radius: 999px;
            font-size: 0.8rem; font-weight: 600; }}
  .badge-ok {{ background: #e3f5ea; color: #1b7a3d; }}
  .badge-err {{ background: #fde3e6; color: #b00020; }}
  .badge-run {{ background: #e7eefc; color: #2a52b5; }}
  .badge-none {{ background: #eee; color: #777; }}
  .alert {{ background: #fff6e6; border: 1px solid #f3d28a; color: #8a5a00;
            border-radius: 6px; padding: 0.6rem 0.8rem; font-size: 0.85rem;
            margin-bottom: 1rem; }}
  .alert .alert-at {{ color: #b08a3a; font-size: 0.8rem; }}
  .kb-actions {{ margin: 0.5rem 0 1rem; }}
  button.reindex-btn {{ background: #5b3fa6; color: #fff; border: none; cursor: pointer;
                        border-radius: 6px; padding: 0.55rem 1.1rem; font-size: 0.9rem;
                        font-weight: 600; }}
  button.reindex-btn:hover {{ background: #4a3185; }}
  button.reindex-btn:disabled, button.reindex-btn[aria-disabled="true"] {{ background: #b9a9dd; cursor: not-allowed; }}
  button.expiring-btn {{ background: #356f8f; color: #fff; border: none; cursor: pointer;
                         border-radius: 6px; padding: 0.55rem 1.1rem; font-size: 0.9rem;
                         font-weight: 600; margin-left:0.45rem; }}
  button.expiring-btn:hover {{ background: #2a5973; }}
  button.expiring-btn:disabled {{ background: #a9c2d0; cursor: not-allowed; }}
  .cache-details {{ margin: 1rem 0; }}
  .cache-details summary {{ cursor: pointer; font-weight: 600; }}
  .cache-page-list {{ max-height: 18rem; overflow: auto; margin-top: 0.5rem; }}
  .cache-page-list table {{ table-layout: fixed; width: 100%; }}
  .cache-url {{ overflow-wrap: anywhere; }}
  button.test-alert-btn {{ background: #356f8f; color: #fff; border: none; cursor: pointer;
                           border-radius: 6px; padding: 0.55rem 1.1rem; font-size: 0.9rem;
                           font-weight: 600; }}
  button.test-alert-btn:hover {{ background: #2a5973; }}
  button.test-alert-btn:disabled {{ background: #a9c2d0; cursor: not-allowed; }}
  .reindex-msg {{ font-size: 0.85rem; margin-left: 0.75rem; color: #444; }}
  .test-alert-msg {{ font-size: 0.85rem; margin-left: 0.75rem; color: #444; }}
  #githubBackup code {{ overflow-wrap: anywhere; }}
</style>
</head>
<body>
<h1>Maya Admin Dashboard</h1>
<p class="meta">Generated: {generated_at} &nbsp;·&nbsp; Data is anonymised — no personal information is stored. &nbsp;·&nbsp; <a href="/admin/logout" onclick="clearAdminSession()">Sign out</a></p>

<div class="cards">
  <div class="card">
    <div class="num">{stats['questions_7d']}</div>
    <div class="label">Questions (last 7 days)</div>
  </div>
  <div class="card">
    <div class="num">{stats['total_questions']}</div>
    <div class="label">Total questions logged</div>
  </div>
  <div class="card">
    <div class="num">{len(feedback)}</div>
    <div class="label">Feedback entries shown</div>
  </div>
</div>

<section id="providerPause" aria-labelledby="providerPauseHeading">
  <h2 id="providerPauseHeading">Provider pause</h2>
  <p aria-live="polite" aria-atomic="true"><span id="providerPauseBadge" class="badge {provider_pause['badge']}">{provider_pause['label']}</span>
    <span id="providerPauseDetail">{provider_pause['detail']}</span></p>
  <p>Local to the serving process only.</p>
  <p>Snapshot last read successfully:
    <time id="providerPauseCheckedAt" datetime="{_esc(provider_pause['checked_at'])}">{_esc(provider_pause['checked_at'].replace('T', ' ').replace('Z', ' UTC'))}</time>.
    Remaining time is an estimate from that read, not a live countdown or global provider status.</p>
  <button id="providerPauseRefresh" type="button" class="reindex-btn" onclick="refreshProviderPause()">Refresh pause status</button>
  <span id="providerPauseMessage" class="reindex-msg" role="status"></span>
</section>

<section aria-labelledby="chatTimeoutHeading">
  <h2 id="chatTimeoutHeading">Recent chat timeouts</h2>
  <p>Last 15 minutes (one-second resolution). Local to the serving process only;
    counts reset on restart and are not combined across servers.
    Each expired chat is counted once, where it was waiting when it timed out.</p>
  <ul id="chatTimeoutCounts" aria-live="polite" aria-atomic="true">
    <li>Provider calls: <span id="timeout-provider">{timeouts['provider']}</span></li>
    <li>Waiting for the chat worker: <span id="timeout-queue">{timeouts['queue']}</span></li>
    <li>Local knowledge-base work: <span id="timeout-knowledge_base">{timeouts['knowledge_base']}</span></li>
  </ul>
  <button id="chatTimeoutRefresh" type="button" class="reindex-btn" onclick="refreshChatTimeouts()">Refresh timeout counts</button>
  <span id="chatTimeoutMessage" class="reindex-msg" role="status"></span>
</section>

{github_backup_html}
{backup_notification_html}
{backup_notification_history_html}
<section>
  <h2>Knowledge Base</h2>
  <div id="kbAlert">{kb_alert_html}</div>
  {kb_compat_alert_html}
  <div class="kb-grid">
    <div class="kb-item">
      <div class="kb-label">Total chunks stored</div>
      <div class="kb-val" id="kbChunks">{chunks_display}</div>
    </div>
    <div class="kb-item">
      <div class="kb-label">Last re-index</div>
      <div class="kb-val" id="kbLastRun">{last_run_uk}</div>
    </div>
    <div class="kb-item">
      <div class="kb-label">Duration</div>
      <div class="kb-val" id="kbDuration">{duration_display}</div>
    </div>
    <div class="kb-item">
      <div class="kb-label">Last result</div>
      <div class="kb-val" id="kbStatusBadge">{kb_status_html}</div>
    </div>
    <div class="kb-item">
      <div class="kb-label">Cached pages</div>
      <div class="kb-val" id="cacheTotal">{cache_total}</div>
    </div>
    <div class="kb-item">
      <div class="kb-label">Expire within <span id="cacheWindow">{cache_window}</span> days</div>
      <div class="kb-val" id="cacheExpiring">{cache_expiring}</div>
    </div>
    <div class="kb-item">
      <div class="kb-label">Schedule</div>
      <div class="kb-val" style="font-size:0.9rem;font-weight:500;">{sched_text}</div>
    </div>
    <div class="kb-item">
      <div class="kb-label">Email alerts</div>
      <div class="kb-val" style="font-size:0.9rem;">
        <span id="emailAlertStatus">{email_status_html}</span>
        <div id="testEmailStorageStatus" role="status" style="margin-top:0.55rem;">
          <strong>Test-email retry protection</strong><br>
          {retry_storage_html}
        </div>
        <div style="margin-top:0.55rem;">
          <button id="testAlertBtn" class="test-alert-btn" onclick="triggerTestAlert()">Send test email</button>
          <button id="newTestAlertBtn" class="test-alert-btn" onclick="triggerTestAlert(true)">Start a new attempt</button>
          <span id="testAlertMsg" class="test-alert-msg"></span>
        </div>
      </div>
    </div>
    <div class="kb-item">
      <div class="kb-label">Last alert sent</div>
      <div class="kb-val" id="emailLastSent" style="font-size:0.9rem;font-weight:500;">{last_alert_str}</div>
    </div>
  </div>
  <p id="kbDetails" style="font-size:0.85rem;color:#555;margin:0 0 1rem;">{f'Details: {last_detail}' if last_detail else ''}</p>
  <details class="cache-details">
    <summary>Review unresolved test emails</summary>
    <p>Pending or uncertain attempts may already have delivered email, or may still be
       sending. Check the recipient's inbox before resolving one. Archiving frees
       capacity but permanently protects the original key. It does not cancel or send email.</p>
    <button class="test-alert-btn" onclick="loadTestAlertAttempts()">Refresh attempts</button>
    <p id="testAttemptReviewMsg" role="status"></p>
    <div class="cache-page-list">
      <table aria-label="Unresolved test email attempts">
        <thead><tr><th>Attempt key</th><th>Status</th><th>Inbox review</th><th>Action</th></tr></thead>
        <tbody id="testAttemptRows"></tbody>
      </table>
    </div>
  </details>
  <details class="cache-details">
    <summary>Review archived test-email outcomes</summary>
    <p>Read-only history, ordered by attempt key. Outcomes record the original manual
       inbox review, not delivery confirmation. Original keys stay permanently protected.
       Viewing history never sends email.</p>
    <form onsubmit="loadTestAlertHistory(0); return false;">
      <label for="testAttemptHistoryKey">Exact attempt key</label>
      <input id="testAttemptHistoryKey" type="text" maxlength="128" autocomplete="off">
      <label for="testAttemptHistoryOutcome">Original inbox outcome</label>
      <select id="testAttemptHistoryOutcome">
        <option value="">All outcomes</option>
        <option value="delivered">Email found</option>
        <option value="not_found">Email not found</option>
        <option value="unknown">Still uncertain</option>
      </select>
      <button id="testAttemptHistoryRefresh" type="submit" class="test-alert-btn">Apply / refresh history</button>
      <button id="testAttemptHistoryClear" type="button" class="test-alert-btn" onclick="clearTestAlertHistoryFilters()">Clear filters</button>
    </form>
    <p id="testAttemptHistoryMsg" role="status"></p>
    <div class="cache-page-list">
      <table aria-label="Archived test-email outcomes">
        <thead><tr><th scope="col">Attempt key</th><th scope="col">Original inbox outcome</th><th scope="col">Resolved at (UTC)</th></tr></thead>
        <tbody id="testAttemptHistoryRows"></tbody>
      </table>
    </div>
    <button id="testAttemptHistoryPrevious" class="test-alert-btn" disabled onclick="loadTestAlertHistory(_testAttemptHistoryOffset - 25)">Previous</button>
    <button id="testAttemptHistoryNext" class="test-alert-btn" disabled onclick="loadTestAlertHistory(_testAttemptHistoryOffset + 25)">Next</button>
  </details>
  <details class="cache-details" id="cacheExpiryDetails">
    <summary>Review expiring pages (<span id="cacheDetailCount">{cache_expiring}</span>)</summary>
    <p>Includes pages already expired. Expected expiry is based on the cache age limit.
       The re-crawl checks this list again when started.</p>
    <div class="cache-page-list">
      <table aria-label="Pages due to expire">
        <thead><tr><th scope="col">Page URL</th><th scope="col">Expected expiry (UK time)</th></tr></thead>
        <tbody id="cacheExpiryTbody">{cache_rows}</tbody>
      </table>
    </div>
  </details>
  <div class="kb-actions">
    <button id="reindexBtn" class="reindex-btn" onclick="triggerReindex()">Re-index now</button>
    <button id="expiringBtn" class="expiring-btn" onclick="triggerExpiringCrawl()"
            {'disabled' if cache_expiring == 0 else ''}>Re-crawl expiring pages</button>
    <span id="reindexMsg" class="reindex-msg"></span>
  </div>
  <h2 style="font-size:1rem;margin-top:1.25rem;">Re-index history</h2>
  <table>
    <thead><tr><th>Timestamp (UTC)</th><th>Source</th><th>Outcome</th><th>Details</th></tr></thead>
    <tbody id="historyTbody">{history_rows}</tbody>
  </table>
</section>

<section>
  <h2>Top 10 Most-Retrieved Sources</h2>
  <table>
    <thead><tr><th>Source URL</th><th>Retrievals</th></tr></thead>
    <tbody>{source_rows}</tbody>
  </table>
</section>

<section>
  <h2>Last 50 Feedback Submissions</h2>
  <table>
    <thead><tr><th>Timestamp (UTC)</th><th>Issue Type</th><th>Q Length</th><th>Has Comment</th></tr></thead>
    <tbody>{feedback_rows}</tbody>
  </table>
</section>

<section>
  <h2>Manage Acronym Glossary</h2>
  <p style="font-size:0.85rem;color:#555;margin:0 0 1rem;">
    These acronym definitions appear as tooltips in chat answers.
    Changes apply to new sessions immediately; existing open tabs refresh within
    5 minutes while connected. Inactive tabs catch up when you return.
    No restart needed.
  </p>

  <!-- Add / edit form -->
  <form id="acronymForm" style="display:flex;gap:0.5rem;flex-wrap:wrap;margin-bottom:1rem;align-items:flex-end;">
    <div style="display:flex;flex-direction:column;gap:0.2rem;">
      <label for="acronymKey" style="font-size:0.8rem;font-weight:600;color:#444;">Acronym</label>
      <input id="acronymKey" type="text" placeholder="e.g. EHCP"
             style="padding:0.5rem 0.75rem;border:1px solid #ccc;border-radius:6px;font-size:0.9rem;width:120px;text-transform:uppercase;">
    </div>
    <div style="display:flex;flex-direction:column;gap:0.2rem;flex:1;min-width:200px;">
      <label for="acronymDef" style="font-size:0.8rem;font-weight:600;color:#444;">Definition</label>
      <input id="acronymDef" type="text" placeholder="e.g. Education, Health and Care Plan"
             style="padding:0.5rem 0.75rem;border:1px solid #ccc;border-radius:6px;font-size:0.9rem;width:100%;">
    </div>
    <button type="submit" id="acronymSaveBtn"
            style="background:#5b3fa6;color:#fff;border:none;border-radius:6px;padding:0.55rem 1.1rem;font-size:0.9rem;font-weight:600;cursor:pointer;white-space:nowrap;">
      Save entry
    </button>
    <button type="button" id="acronymCancelBtn"
            style="background:#e5e7eb;color:#374151;border:none;border-radius:6px;padding:0.55rem 0.9rem;font-size:0.9rem;font-weight:600;cursor:pointer;display:none;">
      Cancel
    </button>
  </form>
  <div id="acronymMsg" style="font-size:0.85rem;margin-bottom:0.75rem;"></div>

  <!-- Acronym table -->
  <table id="acronymTable">
    <thead><tr><th>Acronym</th><th>Definition</th><th style="width:120px;">Actions</th></tr></thead>
    <tbody id="acronymTbody">
      <tr><td colspan="3" class="empty">Loading…</td></tr>
    </tbody>
  </table>
</section>

<p class="footer">Maya Admin &mdash; Autism Hounslow &mdash; For internal use only</p>
<script>
async function refreshChatTimeouts() {{
  var button = document.getElementById('chatTimeoutRefresh');
  if (button.getAttribute('aria-disabled') === 'true') return;
  var message = document.getElementById('chatTimeoutMessage');
  button.setAttribute('aria-disabled', 'true');
  message.textContent = 'Refreshing timeout counts…';
  try {{
    var response = await fetch('/admin/chat-timeouts', {{
      credentials: 'same-origin', cache: 'no-store', signal: AbortSignal.timeout(10000)
    }});
    if (response.status === 401 || response.status === 403) {{
      message.textContent = 'Sign in to Maya Admin, then try again. Showing the previous counts.';
      return;
    }}
    if (!response.ok) throw new Error('Timeout counts unavailable');
    var data = await response.json();
    var causes = ['provider', 'queue', 'knowledge_base'];
    if (!data || !data.counts || !causes.every(function(cause) {{
      return Number.isSafeInteger(data.counts[cause]) && data.counts[cause] >= 0;
    }})) throw new Error('Invalid timeout counts');
    causes.forEach(function(cause) {{
      document.getElementById('timeout-' + cause).textContent = data.counts[cause];
    }});
    message.textContent = 'Refreshed.';
  }} catch (e) {{
    message.textContent = 'Could not refresh timeout counts. Showing the previous counts; try again.';
  }} finally {{
    button.removeAttribute('aria-disabled');
  }}
}}

async function refreshProviderPause() {{
  var button = document.getElementById('providerPauseRefresh');
  if (button.getAttribute('aria-disabled') === 'true') return;
  var message = document.getElementById('providerPauseMessage');
  button.setAttribute('aria-disabled', 'true');
  message.textContent = 'Refreshing pause status…';
  try {{
    var response = await fetch('/admin/provider-pause', {{
      credentials: 'same-origin',
      cache: 'no-store',
      signal: AbortSignal.timeout(10000)
    }});
    if (response.status === 401 || response.status === 403) {{
      message.textContent = 'Sign in to Maya Admin, then try again. Showing the previous status.';
      return;
    }}
    if (!response.ok) throw new Error('Pause status request failed');
    var pause = await response.json();
    if (!pause || !['badge-none', 'badge-run', 'badge-ok'].includes(pause.badge) ||
        typeof pause.label !== 'string' || typeof pause.detail !== 'string' ||
        typeof pause.checked_at !== 'string' ||
        !/^\\d{{4}}-\\d{{2}}-\\d{{2}}T\\d{{2}}:\\d{{2}}:\\d{{2}}Z$/.test(pause.checked_at) ||
        !Number.isFinite(Date.parse(pause.checked_at))) {{
      throw new Error('Invalid pause status');
    }}
    var badge = document.getElementById('providerPauseBadge');
    badge.className = 'badge ' + pause.badge;
    badge.textContent = pause.label;
    document.getElementById('providerPauseDetail').textContent = pause.detail;
    var checkedAt = document.getElementById('providerPauseCheckedAt');
    checkedAt.setAttribute('datetime', pause.checked_at);
    checkedAt.textContent = pause.checked_at.replace('T', ' ').replace('Z', ' UTC');
    message.textContent = 'Refreshed.';
  }} catch (e) {{
    message.textContent = 'Could not refresh pause status. Showing the previous status; try again.';
  }} finally {{
    button.removeAttribute('aria-disabled');
  }}
}}

/* ── Knowledge Base live-polling ─────────────────────────────────────────── */
var _crawlToken = '';
var _pollTimer  = null;
var _pollInterval = 4000; // ms between status checks
var _emailThrottleTimer = null;
var _idleStatusTimer = null;
var _idleStatusPending = false;

// Read-only background refresh uses the staff session, never a token prompt.
// Do not apply crawl controls/history here: a manual start may be in flight.
async function _refreshIdleEmailAlerts() {{
  if (_pollTimer !== null || _idleStatusPending) {{ return; }}
  _idleStatusPending = true;
  try {{
    var response = await fetch('/admin/crawl/status', {{
      credentials: 'same-origin', cache: 'no-store',
      signal: AbortSignal.timeout(10000)
    }});
    if (response.status === 401 || response.status === 403) {{
      clearInterval(_idleStatusTimer);
      _idleStatusTimer = null;
      return;
    }}
    if (!response.ok) {{ return; }}
    var data = await response.json();
    // An active poll may have started while this request was waiting.
    if (_pollTimer === null && data.email_alerts) {{
      _renderEmailAlerts(data.email_alerts);
    }}
  }} catch (e) {{ /* Keep previous status; retry on the next quiet refresh. */ }}
  finally {{ _idleStatusPending = false; }}
}}

document.addEventListener('DOMContentLoaded', function() {{
  _idleStatusTimer = setInterval(_refreshIdleEmailAlerts, 60000);
}});

/* Stable sessionStorage key — cleared automatically when the tab closes. */
var _TOKEN_KEY = 'maya_admin_crawl_token';

var _backupAckBtn = document.getElementById('githubBackupHistoryAck');
if (_backupAckBtn) {{
  _backupAckBtn.onclick = async function() {{
    if (!window.confirm('Confirm you investigated this historical recording warning. ' +
        'Acknowledgement does not recover missing rows, confirm delivery, or resend email.')) return;
    var token = window.prompt('Enter the dashboard admin token (ADMIN_TOKEN) to acknowledge this warning:');
    if (!token) return;
    var result = document.getElementById('githubBackupHistoryAckResult');
    _backupAckBtn.disabled = true;
    result.textContent = 'Saving acknowledgement...';
    try {{
      var response = await fetch('/admin/backup/history/acknowledge', {{
        method: 'POST',
        headers: {{'Content-Type': 'application/json', 'X-Admin-Token': token}},
        body: JSON.stringify({{warning_id: _backupAckBtn.dataset.warningId, investigated: true}})
      }});
      if (!response.ok) {{
        result.textContent = response.status === 409
          ? 'Warning changed or backup is busy. Reload and review before acknowledging again.'
          : 'Acknowledgement not confirmed. Check your admin token and diagnostic storage, then reload.';
        _backupAckBtn.disabled = false;
        return;
      }}
      result.textContent = 'Historical warning acknowledged. Missing history was not recovered. Reload to view the audit.';
      _backupAckBtn.textContent = 'Warning acknowledged';
    }} catch (e) {{
      result.textContent = 'Acknowledgement could not be confirmed. Reload to check the audit before retrying.';
      _backupAckBtn.disabled = false;
    }}
  }};
}}

function _getSavedToken() {{
  try {{ return sessionStorage.getItem(_TOKEN_KEY) || ''; }}
  catch (e) {{ return ''; }}
}}

function _saveToken(t) {{
  try {{ sessionStorage.setItem(_TOKEN_KEY, t); }} catch (e) {{ /* quota / private mode */ }}
}}

// Helpers to read / format UK time in the browser (mirrors server _fmt_uk_time).
function _fmtUkTime(isoStr) {{
  if (!isoStr) {{ return 'Never'; }}
  try {{
    var d = new Date(isoStr);
    return d.toLocaleString('en-GB', {{
      timeZone: 'Europe/London',
      day: '2-digit', month: 'short', year: 'numeric',
      hour: '2-digit', minute: '2-digit'
    }}) + ' BST/GMT';
  }} catch (e) {{ return isoStr; }}
}}

function _badgeHtml(running, lastResult) {{
  if (running) {{
    return '<span class="badge badge-run">Re-indexing now\u2026</span>';
  }}
  if (!lastResult) {{
    return '<span class="badge badge-none">No runs yet</span>';
  }}
  if (lastResult.success) {{
    return '<span class="badge badge-ok">Success</span>';
  }}
  return '<span class="badge badge-err">' +
    (lastResult.index_success && lastResult.reload_success === false ? 'Reload failed' :
      lastResult.index_success ? 'Refresh incomplete' : 'Failed') + '</span>';
}}

function _detailText(running, lastResult) {{
  if (running || !lastResult) {{ return ''; }}
  if (lastResult.success) {{
    var parts = [];
    if (lastResult.total_chunks  != null) {{ parts.push(lastResult.total_chunks + ' chunks'); }}
    if (lastResult.seed_chunks   != null) {{ parts.push('seed ' + lastResult.seed_chunks); }}
    if (lastResult.crawled_chunks!= null) {{ parts.push('crawled ' + lastResult.crawled_chunks); }}
    return parts.length ? 'Details: ' + parts.join(', ') : '';
  }}
  var err = lastResult.error || lastResult.stderr_tail ||
            (lastResult.exit_code != null ? 'exit code ' + lastResult.exit_code : 'Unknown error');
  return 'Details: ' + err;
}}

function _esc(s) {{
  if (!s) {{ return ''; }}
  return String(s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}}

function _renderHistoryRows(history) {{
  var tbody = document.getElementById('historyTbody');
  if (!tbody) {{ return; }}
  if (!history || !history.length) {{
    tbody.innerHTML = '<tr><td colspan="4" class="empty">No re-index history yet.</td></tr>';
    return;
  }}
  var html = '';
  for (var i = 0; i < history.length; i++) {{
    var h   = history[i];
    var oc  = (h.outcome || '').toUpperCase();
    var cls = oc === 'SUCCESS' ? 'ok' : (oc === 'FAILURE' ? 'err' : '');
    html += '<tr>'
          + '<td>' + _esc(h.ts || '\u2014') + '</td>'
          + '<td>' + _esc(h.source || '\u2014') + '</td>'
          + '<td' + (cls ? ' class="' + cls + '"' : '') + '>' + _esc(h.outcome || '\u2014') + '</td>'
          + '<td>' + _esc(h.detail || '') + '</td>'
          + '</tr>\\n';
  }}
  tbody.innerHTML = html;
}}

function _renderEmailAlerts(alerts) {{
  if (_emailThrottleTimer !== null) {{
    clearTimeout(_emailThrottleTimer);
    _emailThrottleTimer = null;
  }}
  var html;
  if (alerts.configured) {{
    html = '<span class="badge badge-ok">On</span> &nbsp;'
         + '<span style="font-size:0.85rem;font-weight:400;color:#444">'
         + _esc(alerts.recipient_display || 'unknown') + '</span>';
    var until = Date.parse(alerts.next_allowed_at);
    if (alerts.throttled && (!Number.isFinite(until) || until > Date.now())) {{
      html += ' &nbsp;<span style="font-size:0.8rem;font-weight:400;color:#9a5b00">'
            + 'throttled until ' + _esc(_fmtUkTime(alerts.next_allowed_at)) + '</span>';
      if (Number.isFinite(until)) {{
        // Independent of crawl polling, which stops when a run finishes.
        // Cap long delays to the browser's signed 32-bit timer limit.
        _emailThrottleTimer = setTimeout(function () {{
          _emailThrottleTimer = null;
          _renderEmailAlerts(alerts);
        }}, Math.min(until - Date.now(), 2147483647));
      }}
    }}
  }} else {{
    html = '<span class="badge badge-none">Off</span> &nbsp;'
         + '<span style="font-size:0.8rem;color:#777">'
         + 'Set <code>REINDEX_ALERT_EMAIL_TO</code> in Secrets to enable</span>';
  }}
  document.getElementById('emailAlertStatus').innerHTML = html;
  document.getElementById('emailLastSent').textContent =
    alerts.configured && alerts.last_sent_at ? _fmtUkTime(alerts.last_sent_at) : '\u2014';
}}

_renderEmailAlerts({email_alerts_json});

function _applyStatus(data) {{
  var running    = data.running;
  var lastResult = data.last_result || null;

  document.getElementById('kbStatusBadge').innerHTML =
    _badgeHtml(running, lastResult);

  document.getElementById('kbLastRun').textContent =
    _fmtUkTime(data.last_run) || 'Never';

  var elapsed = lastResult && lastResult.elapsed_seconds != null
                ? lastResult.elapsed_seconds + 's' : '\u2014';
  document.getElementById('kbDuration').textContent = elapsed;

  var chunks = lastResult && lastResult.total_chunks != null
               ? String(lastResult.total_chunks) : '\u2014';
  document.getElementById('kbChunks').textContent = chunks;

  var det = document.getElementById('kbDetails');
  det.textContent = _detailText(running, lastResult);

  var alertEl = document.getElementById('kbAlert');
  if (alertEl && Object.prototype.hasOwnProperty.call(data, 'alert')) {{
    if (data.alert && data.alert.message) {{
      alertEl.innerHTML =
        '<div class="alert">\u26a0\ufe0f ' + _esc(data.alert.message)
        + ' <span class="alert-at">(' + _esc(_fmtUkTime(data.alert.at)) + ')</span></div>';
    }} else {{
      alertEl.innerHTML = '';
    }}
  }}

  if (data.cache) {{
    document.getElementById('cacheTotal').textContent = String(data.cache.total_entries || 0);
    document.getElementById('cacheExpiring').textContent = String(data.cache.expiring_entries || 0);
    document.getElementById('cacheDetailCount').textContent = String(data.cache.expiring_entries || 0);
    document.getElementById('cacheWindow').textContent = String(data.cache.within_days);
    document.getElementById('cacheExpiryTbody').innerHTML =
      (data.cache.expiring_pages || []).map(function (page) {{
        return '<tr><td class="cache-url">' + _esc(page.url) + '</td><td>' +
          _esc(_fmtUkTime(page.expires_at)) + '</td></tr>';
      }}).join('') ||
      '<tr><td colspan="2" class="empty">No cached pages due to expire in this window.</td></tr>';
    document.getElementById('expiringBtn').disabled =
      running || !data.cache.expiring_entries;
  }}

  if (data.history) {{
    _renderHistoryRows(data.history);
  }}
  if (data.email_alerts) {{
    _renderEmailAlerts(data.email_alerts);
  }}

  var msg = document.getElementById('reindexMsg');
  var btn = document.getElementById('reindexBtn');
  var expiringBtn = document.getElementById('expiringBtn');

  if (!running) {{
    btn.disabled = false;
    expiringBtn.disabled = !data.cache || !data.cache.expiring_entries;
    if (lastResult) {{
      if (lastResult.success) {{
        msg.style.color = '#1b7a3d';
        msg.textContent = 'Re-index finished successfully.';
      }} else {{
        msg.style.color = '#b00020';
        var errMsg = lastResult.error || lastResult.stderr_tail ||
                     (lastResult.exit_code != null
                       ? 'Script exited with code ' + lastResult.exit_code
                       : 'Re-index failed — check server logs.');
        msg.textContent = (lastResult.index_success && lastResult.reload_success === false ?
          'Assistant reload failed: ' : lastResult.index_success ?
          'Page refresh incomplete: ' : 'Re-index failed: ') + errMsg;
      }}
    }}
    _stopPolling();
  }}
}}

function _promptReplaceToken(reason) {{
  /* Called when the saved token is rejected.  Clear it and ask for a fresh one. */
  try {{ sessionStorage.removeItem(_TOKEN_KEY); }} catch (e) {{ }}
  _crawlToken = '';
  var fresh = window.prompt(reason + '\\nEnter the current ADMIN_CRAWL_TOKEN to continue:');
  if (fresh && fresh.trim()) {{
    _crawlToken = fresh.trim();
    _saveToken(_crawlToken);
    return true;
  }}
  return false;
}}

function _pollOnce() {{
  fetch('/admin/crawl/status', {{
    headers: {{ 'Authorization': 'Bearer ' + _crawlToken }}
  }})
  .then(function (r) {{
    if (r.status === 401 || r.status === 403) {{
      _stopPolling();
      if (_promptReplaceToken('The crawl token was rejected (it may have been rotated).')) {{
        _startPolling(_crawlToken);
      }}
      return null;
    }}
    if (!r.ok) {{ _stopPolling(); return null; }}
    return r.json();
  }})
  .then(function (data) {{
    if (data) {{ _applyStatus(data); }}
  }})
  .catch(function () {{ /* network hiccup — keep trying */ }});
}}

function _startPolling(token) {{
  _crawlToken = token;
  _saveToken(token);              // persist for this session
  if (_pollTimer) {{ return; }}   // already polling
  document.getElementById('reindexBtn').disabled = true;
  document.getElementById('expiringBtn').disabled = true;
  _pollOnce();                    // immediate first check
  _pollTimer = setInterval(_pollOnce, _pollInterval);
}}

function _stopPolling() {{
  if (_pollTimer) {{
    clearInterval(_pollTimer);
    _pollTimer = null;
  }}
}}

/* ── Re-index button ─────────────────────────────────────────────────────── */
function triggerReindex() {{
  var btn = document.getElementById('reindexBtn');
  var msg = document.getElementById('reindexMsg');
  var saved = _getSavedToken();
  var token = saved || window.prompt('Enter the crawl admin token (ADMIN_CRAWL_TOKEN) to start a full re-index:');
  token = (token || '').trim();
  if (!token) {{ return; }}
  btn.disabled = true;
  msg.style.color = '#444';
  msg.textContent = 'Starting re-index\u2026';
  fetch('/admin/crawl', {{
    method: 'POST',
    headers: {{ 'Authorization': 'Bearer ' + token }}
  }})
  .then(function (r) {{ return r.json().then(function (d) {{ return {{ ok: r.ok, status: r.status, body: d }}; }}); }})
  .then(function (res) {{
    if (res.ok) {{
      msg.style.color = '#2a52b5';
      msg.textContent = (res.body && res.body.message) || 'Re-index started — updating live\u2026';
      _startPolling(token);
    }} else if (res.status === 401 || res.status === 403) {{
      /* Saved token rejected (may have been rotated) — clear it and re-prompt. */
      try {{ sessionStorage.removeItem(_TOKEN_KEY); }} catch (e) {{ }}
      _crawlToken = '';
      btn.disabled = false;
      msg.style.color = '#b00020';
      msg.textContent = 'Token rejected — please click Re-index again and enter the current token.';
    }} else {{
      btn.disabled = false;
      msg.style.color = '#b00020';
      msg.textContent = (res.body && res.body.detail) || 'Failed to start re-index.';
    }}
  }})
  .catch(function (e) {{
    btn.disabled = false;
    msg.style.color = '#b00020';
    msg.textContent = 'Error: ' + e;
  }});
}}

function triggerExpiringCrawl() {{
  var btn = document.getElementById('expiringBtn');
  var msg = document.getElementById('reindexMsg');
  var saved = _getSavedToken();
  var token = saved || window.prompt(
    'Enter the crawl admin token (ADMIN_CRAWL_TOKEN) to re-crawl expiring pages:'
  );
  token = (token || '').trim();
  if (!token) {{ return; }}
  btn.disabled = true;
  msg.style.color = '#444';
  msg.textContent = 'Starting targeted crawl\u2026';
  fetch('/admin/crawl/expiring', {{
    method: 'POST',
    headers: {{ 'Authorization': 'Bearer ' + token }}
  }})
  .then(function (r) {{
    return r.json().then(function (d) {{
      return {{ ok: r.ok, status: r.status, body: d }};
    }});
  }})
  .then(function (res) {{
    if (res.ok && res.body.status === 'started') {{
      msg.style.color = '#2a52b5';
      msg.textContent = res.body.message;
      _startPolling(token);
    }} else if (res.ok && res.body.status === 'nothing_to_do') {{
      msg.style.color = '#1b7a3d';
      msg.textContent = res.body.message;
    }} else if (res.status === 401 || res.status === 403) {{
      try {{ sessionStorage.removeItem(_TOKEN_KEY); }} catch (e) {{ }}
      _crawlToken = '';
      btn.disabled = false;
      msg.style.color = '#b00020';
      msg.textContent = 'Token rejected \u2014 enter the current token and try again.';
    }} else {{
      btn.disabled = false;
      msg.style.color = '#b00020';
      msg.textContent = (res.body && (res.body.detail || res.body.message)) ||
                        'Failed to start targeted crawl.';
    }}
  }})
  .catch(function (e) {{
    btn.disabled = false;
    msg.style.color = '#b00020';
    msg.textContent = 'Error: ' + e;
  }});
}}

/* ── Test alert email button ──────────────────────────────────────────────── */
var _TEST_ALERT_KEY = 'maya_admin_pending_test_alert';
var _testAlertKey = '';
try {{ _testAlertKey = sessionStorage.getItem(_TEST_ALERT_KEY) || ''; }} catch (e) {{ }}
if (_testAlertKey) {{
  document.getElementById('testAlertMsg').textContent =
    'A test-email attempt is still unconfirmed. Click Send test email to retry the same attempt, or check the inbox before starting a new attempt.';
}}
function clearTestAlertKey() {{
  _testAlertKey = '';
  try {{ sessionStorage.removeItem(_TEST_ALERT_KEY); }} catch (e) {{ }}
}}
function clearAdminSession() {{
  clearTestAlertKey();
  clearInterval(_idleStatusTimer);
  _idleStatusTimer = null;
  _stopPolling();
  _crawlToken = '';
  try {{ sessionStorage.removeItem(_TOKEN_KEY); }} catch (e) {{ }}
}}
function triggerTestAlert(newAttempt) {{
  var btn = document.getElementById('testAlertBtn');
  var msg = document.getElementById('testAlertMsg');
  if (btn.disabled) {{ return; }}
  var saved = _getSavedToken();
  var token = saved || window.prompt('Enter the crawl admin token (ADMIN_CRAWL_TOKEN) to send a test email:');
  token = (token || '').trim();
  if (!token) {{ return; }}
  if (newAttempt || !_testAlertKey) {{
    if (!window.confirm("Start a new test-email attempt? A previous attempt may already have delivered email or may still be sending. This can cause duplicate delivery. Check the recipient's inbox first. Continue only if you deliberately want another email.")) {{ return; }}
    clearTestAlertKey();
  }}
  if (!_testAlertKey) {{
    var bytes = new Uint8Array(16);
    window.crypto.getRandomValues(bytes);
    _testAlertKey = Array.from(bytes, function (b) {{ return b.toString(16).padStart(2, '0'); }}).join('');
  }}
  /* Save before sending: a reload or lost response must reuse this attempt. */
  try {{ sessionStorage.setItem(_TEST_ALERT_KEY, _testAlertKey); }}
  catch (e) {{
    msg.style.color = '#b00020';
    msg.textContent = 'No email was sent. Browser session storage is unavailable, so the retry key cannot be preserved across reloads.';
    return;
  }}
  btn.disabled = true;
  msg.style.color = '#444';
  msg.textContent = 'Sending test email\u2026';
  document.getElementById('newTestAlertBtn').disabled = true;
  fetch('/admin/alerts/test', {{
    method: 'POST',
    headers: {{ 'Authorization': 'Bearer ' + token, 'Idempotency-Key': _testAlertKey }}
  }})
  .then(function (r) {{ return r.json().then(function (d) {{ return {{ ok: r.ok, status: r.status, body: d }}; }}); }})
  .then(function (res) {{
    btn.disabled = false;
    if (res.ok && res.body && typeof res.body.sent === 'boolean') {{ clearTestAlertKey(); }}
    document.getElementById('newTestAlertBtn').disabled = false;
    if (res.ok && res.body && res.body.sent) {{
      msg.style.color = '#1b7a3d';
      msg.textContent = 'Email sent to ' + (res.body.recipient || 'the configured recipient') + '.';
    }} else if (res.status === 401 || res.status === 403) {{
      /* Saved token rejected (may have been rotated) — clear it and re-prompt next time. */
      try {{ sessionStorage.removeItem(_TOKEN_KEY); }} catch (e) {{ }}
      _crawlToken = '';
      msg.style.color = '#b00020';
      msg.textContent = 'Token rejected \u2014 please click Send test email again and enter the current token.';
    }} else {{
      msg.style.color = '#b00020';
      msg.textContent = (res.body && (res.body.error || res.body.detail)) || 'Test email was not sent.';
    }}
  }})
  .catch(function (e) {{
    btn.disabled = false;
    msg.style.color = '#b00020';
    msg.textContent = 'Could not confirm whether the test email was sent. Check your connection, then click Send test email again.';
    document.getElementById('newTestAlertBtn').disabled = false;
  }});
}}

/* ── Auto-start polling if a run is already in progress on page load ─────── */
(function () {{
  var runningOnLoad = {kb_running_js};
  if (runningOnLoad) {{
    var saved = _getSavedToken();
    var token = saved;
    if (!token) {{
      token = window.prompt(
        'A re-index is already in progress.\\n' +
        'Enter the crawl admin token (ADMIN_CRAWL_TOKEN) to watch live progress, ' +
        'or press Cancel to continue without live updates:'
      );
    }}
    if (token && token.trim()) {{
      document.getElementById('reindexMsg').textContent = 'Watching live progress\u2026';
      document.getElementById('reindexMsg').style.color = '#2a52b5';
      _startPolling(token.trim());
    }}
  }}
}})();

/* ── Acronym Glossary Management ─────────────────────────────────────────── */
var _editingKey = null;  // null = adding new; string = editing existing key

function _showAcronymMsg(text, color) {{
  var el = document.getElementById('acronymMsg');
  el.textContent = text;
  el.style.color = color || '#444';
}}

function _renderAcronymTable(glossary) {{
  var tbody = document.getElementById('acronymTbody');
  if (!tbody) {{ return; }}
  var keys = Object.keys(glossary).sort();
  if (keys.length === 0) {{
    tbody.innerHTML = '<tr><td colspan="3" class="empty">No acronyms defined yet.</td></tr>';
    return;
  }}
  var html = '';
  for (var i = 0; i < keys.length; i++) {{
    var k = keys[i];
    var d = glossary[k];
    html += '<tr>'
          + '<td><strong>' + _esc(k) + '</strong></td>'
          + '<td>' + _esc(d) + '</td>'
          + '<td style="white-space:nowrap;">'
          +   '<button onclick="editAcronym(' + JSON.stringify(k) + ',' + JSON.stringify(d) + ')" '
          +     'style="background:#e7eefc;color:#2a52b5;border:none;border-radius:4px;padding:0.25rem 0.6rem;font-size:0.8rem;cursor:pointer;margin-right:4px;">Edit</button>'
          +   '<button onclick="deleteAcronym(' + JSON.stringify(k) + ')" '
          +     'style="background:#fde3e6;color:#b00020;border:none;border-radius:4px;padding:0.25rem 0.6rem;font-size:0.8rem;cursor:pointer;">Delete</button>'
          + '</td>'
          + '</tr>\\n';
  }}
  tbody.innerHTML = html;
}}

function loadAcronymTable() {{
  fetch('/api/acronyms')
    .then(function(r) {{
      return r.json().then(function(data) {{
        if (!r.ok) {{ throw new Error(data.detail || 'Failed to load glossary.'); }}
        return data;
      }});
    }})
    .then(function(g) {{ _renderAcronymTable(g); }})
    .catch(function(error) {{ _showAcronymMsg(error.message || 'Failed to load glossary.', '#b00020'); }});
}}

function editAcronym(key, definition) {{
  _editingKey = key;
  document.getElementById('acronymKey').value = key;
  document.getElementById('acronymKey').readOnly = true;
  document.getElementById('acronymDef').value = definition;
  document.getElementById('acronymSaveBtn').textContent = 'Update entry';
  document.getElementById('acronymCancelBtn').style.display = '';
  document.getElementById('acronymMsg').textContent = '';
  document.getElementById('acronymDef').focus();
}}

function cancelAcronymEdit() {{
  _editingKey = null;
  document.getElementById('acronymKey').value = '';
  document.getElementById('acronymKey').readOnly = false;
  document.getElementById('acronymDef').value = '';
  document.getElementById('acronymSaveBtn').textContent = 'Save entry';
  document.getElementById('acronymCancelBtn').style.display = 'none';
  document.getElementById('acronymMsg').textContent = '';
}}

function deleteAcronym(key) {{
  if (!confirm('Delete acronym "' + key + '"?')) {{ return; }}
  fetch('/api/acronyms/' + encodeURIComponent(key), {{
    method: 'DELETE',
    credentials: 'include'
  }})
  .then(function(r) {{
    if (r.ok) {{
      _showAcronymMsg('Deleted "' + key + '".', '#1b7a3d');
      loadAcronymTable();
    }} else {{
      return r.json().then(function(d) {{
        _showAcronymMsg('Error: ' + (d.detail || 'Could not delete.'), '#b00020');
      }});
    }}
  }})
  .catch(function(e) {{ _showAcronymMsg('Error: ' + e, '#b00020'); }});
}}

document.addEventListener('DOMContentLoaded', function() {{
  loadAcronymTable();

  document.getElementById('acronymCancelBtn').addEventListener('click', cancelAcronymEdit);

  document.getElementById('acronymForm').addEventListener('submit', function(e) {{
    e.preventDefault();
    var key = document.getElementById('acronymKey').value.trim().toUpperCase();
    var def = document.getElementById('acronymDef').value.trim();
    if (!key || !def) {{
      _showAcronymMsg('Both acronym and definition are required.', '#b00020');
      return;
    }}

    var method, url;
    if (_editingKey) {{
      method = 'PUT';
      url    = '/api/acronyms/' + encodeURIComponent(_editingKey);
    }} else {{
      method = 'POST';
      url    = '/api/acronyms';
    }}

    fetch(url, {{
      method: method,
      credentials: 'include',
      headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify({{ key: key, definition: def }})
    }})
    .then(function(r) {{
      if (r.ok) {{
        _showAcronymMsg((_editingKey ? 'Updated' : 'Added') + ' "' + key + '".', '#1b7a3d');
        cancelAcronymEdit();
        loadAcronymTable();
      }} else {{
        return r.json().then(function(d) {{
          _showAcronymMsg('Error: ' + (d.detail || 'Save failed.'), '#b00020');
        }});
      }}
    }})
    .catch(function(err) {{ _showAcronymMsg('Error: ' + err, '#b00020'); }});
  }});
}});
{test_attempt_script}
</script>
</body>
</html>"""


def _render_login_html(error: str | None = None) -> str:
    """Simple admin sign-in form. Posts the token to /admin/login."""
    error_html = (
        f'<p class="error" role="alert">{error}</p>' if error else ""
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Maya Admin – Sign in</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; background: #f4f7fa;
         color: #1c2430; display: flex; min-height: 100vh; align-items: center;
         justify-content: center; margin: 0; }}
  .card {{ background: #fff; padding: 2rem; border-radius: 12px; max-width: 360px;
          width: 100%; box-shadow: 0 6px 24px rgba(0,0,0,.08); }}
  h1 {{ font-size: 1.25rem; margin: 0 0 .25rem; }}
  p.sub {{ margin: 0 0 1.25rem; color: #5a6675; font-size: .9rem; }}
  label {{ display: block; font-weight: 600; margin-bottom: .4rem; font-size: .9rem; }}
  input[type=password] {{ width: 100%; padding: .7rem; font-size: 1rem;
         border: 1px solid #c8d2dd; border-radius: 8px; box-sizing: border-box; }}
  button {{ margin-top: 1rem; width: 100%; padding: .75rem; font-size: 1rem;
           font-weight: 600; color: #fff; background: #2b6cb0; border: none;
           border-radius: 8px; cursor: pointer; min-height: 44px; }}
  button:hover {{ background: #245a94; }}
  .error {{ color: #b42318; background: #fef3f2; border: 1px solid #fda29b;
           padding: .6rem .75rem; border-radius: 8px; font-size: .9rem; }}
</style>
</head>
<body>
  <form class="card" method="post" action="/admin/login">
    <h1>Maya Admin</h1>
    <p class="sub">Enter the admin password to continue.</p>
    {error_html}
    <input type="text" name="username" value="admin" autocomplete="username" hidden aria-hidden="true">
    <label for="token">Admin password</label>
    <input id="token" name="token" type="password" autocomplete="current-password" autofocus required>
    <button type="submit">Sign in</button>
  </form>
</body>
</html>"""


@app.get("/admin/login", response_class=HTMLResponse)
async def admin_login_form(
    session_cookie: str | None = Cookie(default=None, alias=_ADMIN_COOKIE_NAME),
):
    """Show the admin sign-in form (or go straight to the dashboard if already signed in)."""
    if _admin_session_is_valid(session_cookie):
        return RedirectResponse(url="/admin", status_code=303)
    response = HTMLResponse(content=_render_login_html(), headers={"Cache-Control": "no-store"})
    if session_cookie is not None:
        _delete_admin_cookie(response)
    return response


def _get_client_ip(request: Request) -> str:
    """Return the client IP used for rate-limiting.

    By default the raw socket address (request.client.host) is used — this
    cannot be spoofed by the client.  If TRUSTED_PROXY_IPS is configured and
    the immediate peer is in that set, we read the rightmost non-trusted IP
    from X-Forwarded-For instead, which is what a properly configured reverse
    proxy appends.  We deliberately never trust a client-supplied header from
    an untrusted peer.
    """
    peer = request.client.host if request.client else "unknown"
    if _TRUSTED_PROXY_IPS and peer in _TRUSTED_PROXY_IPS:
        xff = request.headers.get("X-Forwarded-For", "")
        hops = [h.strip() for h in xff.split(",") if h.strip()]
        # Walk right-to-left and return the first hop that isn't a trusted proxy
        for hop in reversed(hops):
            if hop not in _TRUSTED_PROXY_IPS:
                return hop
    return peer


def _is_locked_out(ip: str) -> tuple[bool, int]:
    """Return (locked, seconds_remaining). Cleans up expired windows."""
    now = _time.monotonic()
    entry = _login_attempts.get(ip)
    if not entry:
        return False, 0
    locked_until = entry.get("locked_until", 0)
    if locked_until and now < locked_until:
        return True, max(1, int(locked_until - now))
    # Window expired — purge stale entry so memory doesn't grow forever
    window_start = entry.get("window_start", 0)
    if now - window_start > _LOGIN_LOCKOUT_SECONDS:
        _login_attempts.pop(ip, None)
        _save_login_lockouts()
    return False, 0


def _record_failed_attempt(ip: str) -> bool:
    """Increment the failure counter for *ip*; apply lockout if threshold reached.
    Returns True if the IP is now locked out."""
    if _LOGIN_MAX_ATTEMPTS <= 0:
        return False  # rate limiting disabled
    now = _time.monotonic()
    entry = _login_attempts.setdefault(ip, {"count": 0, "window_start": now, "locked_until": 0})
    # Reset count if the previous window has expired
    if now - entry["window_start"] > _LOGIN_LOCKOUT_SECONDS:
        entry["count"] = 0
        entry["window_start"] = now
        entry["locked_until"] = 0
    entry["count"] += 1
    if entry["count"] >= _LOGIN_MAX_ATTEMPTS:
        entry["locked_until"] = now + _LOGIN_LOCKOUT_SECONDS
        _save_login_lockouts()
        logger.warning(
            f"🔒 Admin login locked out for IP {ip} after {entry['count']} failed attempts."
        )
        return True
    return False


def _clear_failed_attempts(ip: str) -> None:
    """Reset the failure counter for *ip* after a successful login."""
    if _login_attempts.pop(ip, None) is not None:
        _save_login_lockouts()


@app.post("/admin/login")
async def admin_login_submit(request: Request, token: str = Form(default="")):
    """Validate the submitted password and issue a separate session credential."""
    ip = _get_client_ip(request)

    # Check lockout before doing anything else
    locked, remaining = _is_locked_out(ip)
    if locked:
        mins = (remaining + 59) // 60
        return HTMLResponse(
            content=_render_login_html(
                error=f"Too many failed attempts. Please try again in {mins} minute{'s' if mins != 1 else ''}."
            ),
            status_code=429,
        )

    if not _token_is_valid(token):
        now_locked = _record_failed_attempt(ip)
        if now_locked:
            mins = (_LOGIN_LOCKOUT_SECONDS + 59) // 60
            error_msg = f"Too many failed attempts. Please try again in {mins} minute{'s' if mins != 1 else ''}."
        else:
            entry = _login_attempts.get(ip, {})
            attempts_so_far = entry.get("count", 0)
            remaining_attempts = max(0, _LOGIN_MAX_ATTEMPTS - attempts_so_far)
            if _LOGIN_MAX_ATTEMPTS > 0 and remaining_attempts <= 2:
                error_msg = f"Incorrect password. {remaining_attempts} attempt{'s' if remaining_attempts != 1 else ''} remaining."
            else:
                error_msg = "Incorrect password. Please try again."
        return HTMLResponse(
            content=_render_login_html(error=error_msg),
            status_code=401,
        )

    # Successful login — clear any failure record
    _clear_failed_attempts(ip)
    response = RedirectResponse(url="/admin", status_code=303, headers={"Cache-Control": "no-store"})
    response.set_cookie(
        key=_ADMIN_COOKIE_NAME,
        value=_new_admin_session(),
        max_age=_ADMIN_SESSION_SECONDS,
        httponly=True,
        samesite="lax",
        secure=True,
    )
    return response


def _delete_admin_cookie(response: HTMLResponse | RedirectResponse) -> None:
    response.delete_cookie(key=_ADMIN_COOKIE_NAME, secure=True, httponly=True, samesite="lax")


@app.get("/admin/logout")
async def admin_logout():
    """Clear the admin session cookie and return to the sign-in form."""
    response = RedirectResponse(url="/admin/login", status_code=303, headers={"Cache-Control": "no-store"})
    _delete_admin_cookie(response)
    return response


@app.get("/admin", response_class=HTMLResponse)
async def admin_dashboard(
    request: Request,
    x_admin_token: str | None = Header(default=None),
    session_cookie: str | None = Cookie(default=None, alias=_ADMIN_COOKIE_NAME),
    accept: str | None = Header(default=None),
):
    """
    Admin dashboard — shows feedback reports and question trends.

    Staff sign in at /admin/login. Scripts send ADMIN_TOKEN in X-Admin-Token.
    """
    browser = "text/html" in (accept or "")
    if "token" in request.query_params:
        # Old bookmarks get a clean destination, without forwarding the original
        # URL in a Referer. The query value is never used to sign anyone in.
        headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
        if _admin_is_authenticated(x_admin_token, session_cookie):
            return RedirectResponse(url="/admin", status_code=303, headers=headers)
        if browser:
            return RedirectResponse(url="/admin/login", status_code=303, headers=headers)
        raise HTTPException(
            status_code=401,
            detail="Admin passwords are not accepted in URLs. Sign in at /admin/login or send the X-Admin-Token header.",
            headers=headers,
        )
    try:
        _check_admin_token(x_admin_token, session_cookie)
    except HTTPException:
        if browser and not x_admin_token:
            return RedirectResponse(url="/admin/login", status_code=303)
        raise
    feedback = _read_feedback_log(limit=50)
    stats = _read_questions_stats()
    kb = _read_kb_health()
    kb["test_email_storage"] = await asyncio.to_thread(_test_email_storage_status)
    provider_pause = _provider_pause_display(_provider_pause_seconds())
    # Receipt reads may use a separately hosted store; never block the event
    # loop (and unrelated chat/pause requests) while waiting for that store.
    html = await asyncio.to_thread(
        _render_admin_html, feedback, stats, kb, provider_pause=provider_pause,
    )
    return HTMLResponse(content=html, headers={"Cache-Control": "no-store"})


@app.get("/admin/provider-pause", response_class=JSONResponse)
async def admin_provider_pause(
    x_admin_token: str | None = Header(default=None),
    session_cookie: str | None = Cookie(default=None, alias=_ADMIN_COOKIE_NAME),
):
    """Return only the serving process's pause snapshot for an in-place refresh."""
    _check_admin_token(x_admin_token, session_cookie)
    return JSONResponse(
        _provider_pause_display(_provider_pause_seconds()),
        headers={"Cache-Control": "no-store"},
    )


@app.get("/admin/chat-timeouts", response_class=JSONResponse)
async def admin_chat_timeouts(
    x_admin_token: str | None = Header(default=None),
    session_cookie: str | None = Cookie(default=None, alias=_ADMIN_COOKIE_NAME),
):
    """Privacy-safe, in-memory snapshot independent of the chat executor."""
    _check_admin_token(x_admin_token, session_cookie)
    return JSONResponse(timeout_metrics.snapshot(), headers={"Cache-Control": "no-store"})


# ──────────────────────────────────────────────────────────────────────
# Admin: /admin/crawl — web crawl trusted UK sources + re-index
#        /admin/reindex — re-index from seed JSONL files only (faster)
# Both protected by ADMIN_CRAWL_TOKEN env var (Bearer token).
# ──────────────────────────────────────────────────────────────────────

_crawl_task: asyncio.Task | None = None
_crawl_status: dict = {
    "running": False,
    "last_run": None,
    "last_result": None,
    # Set when a re-index fails so the failure surfaces prominently in
    # /admin/crawl/status until the next successful run clears it.
    "alert": None,
}


def _record_reindex_result(source: str, result: dict) -> None:
    """
    Append a re-index outcome to logs/reindex.log and, on failure, raise a
    prominent alert that surfaces via /admin/crawl/status.

    `source` is a short label such as "scheduled", "manual-crawl", or
    "manual-reindex".
    """
    when = datetime.utcnow().isoformat() + "Z"
    if result.get("success"):
        total = result.get("total_chunks", "?")
        seed = result.get("seed_chunks", "?")
        crawled = result.get("crawled_chunks", "?")
        elapsed = result.get("elapsed_seconds", "?")
        _reindex_logger.info(
            f"[{source}] SUCCESS — {total} chunks "
            f"(seed={seed}, crawled={crawled}) in {elapsed}s"
        )
        # A successful run clears any standing failure alert and resets the
        # email-alert throttle so the *next* failure notifies immediately.
        _crawl_status["alert"] = None
        notifications.reset_throttle()
    else:
        detail = (
            result.get("error")
            or result.get("stderr_tail")
            or (f"exit code {result['exit_code']}" if result.get("exit_code") is not None else "unknown error")
        )
        _reindex_logger.warning(f"[{source}] FAILURE — {detail}")
        logger.warning(
            f"🚨 Re-index FAILED ({source}): {detail} — "
            "knowledge base may be stale. See /admin/crawl/status and logs/reindex.log."
        )
        _crawl_status["alert"] = {
            "level": "warning",
            "source": source,
            "message": (
                f"Assistant reload failed ({source}): {detail}"
                if result.get("index_success") and result.get("reload_success") is False
                else f"Page refresh incomplete ({source}): {detail}"
                if result.get("index_success") else f"Re-index failed ({source}): {detail}"
            ),
            "at": when,
        }
        # Actively notify staff by email (fire-and-forget, throttled, no-op if
        # REINDEX_ALERT_EMAIL_TO is not configured — see app/notifications.py).
        notifications.notify_reindex_failure_async(source, str(detail), when)


def _verify_admin_token(authorization: str | None):
    """Raise 401/403 if the Authorization header doesn't match ADMIN_CRAWL_TOKEN."""
    expected = os.environ.get("ADMIN_CRAWL_TOKEN", "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail="Admin endpoint not configured (ADMIN_CRAWL_TOKEN not set).")
    if not authorization:
        raise HTTPException(status_code=401, detail="Authorization header required.")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or token.strip() != expected:
        raise HTTPException(status_code=403, detail="Invalid admin token.")


async def _run_crawl_and_reindex_background(
    source: str = "manual-crawl",
    only_urls: set[str] | None = None,
):
    """
    Full pipeline: crawl trusted UK autism sources → add to ChromaDB alongside
    seed JSONL data → hot-reload RAG system.

    `source` labels who triggered the run (e.g. "manual-crawl" or "scheduled")
    and is recorded in logs/reindex.log.
    """
    global _rag_system, _startup_complete, _crawl_status
    _crawl_status["running"] = True
    _crawl_status["last_result"] = None
    start = datetime.utcnow()
    logger.info("🌐 Admin crawl+reindex starting — fetching live UK sources...")

    docs_crawled = 0
    chunks_from_crawl = 0
    reindex_success = False
    reload_success = False
    refresh_report = {"failed_urls": []}

    try:
        # Step 1: crawl live web sources
        from rag.crawler import (
            crawl_and_chunk_all,
            save_crawled_chunks,
            dedupe_crawled_chunks,
        )
        from rag.vector_store import UKAutismVectorStore
        from rag.structured_importer import StructuredKnowledgeImporter

        try:
            crawled_chunks = await crawl_and_chunk_all(
                only_urls=only_urls, refresh_report=refresh_report,
            )
            docs_crawled = len(crawled_chunks)
            logger.info(f"✅ Crawled {docs_crawled} chunks from live sources")
            # Persist the raw crawl output to data/raw/ alongside ChromaDB.
            if crawled_chunks:
                await asyncio.to_thread(save_crawled_chunks, crawled_chunks)
        except Exception as crawl_err:
            logger.warning(f"⚠️ Web crawl failed: {crawl_err} — rebuilding with retained cached content")
            from rag.crawler import CrawlCache
            # A failed crawl must not silently erase cached pages when rebuilding.
            cached = CrawlCache()
            crawled_chunks = [
                chunk for entry in cached._data.values() for chunk in entry.get("chunks", [])
            ]
            refresh_report["failed_urls"] = sorted(
                only_urls if only_urls is not None else cached._data.keys()
            )
            refresh_report["error"] = str(crawl_err)

        # Step 2: load seed JSONL data, then add crawled chunks (skipping any URL
        # already present in the curated seed data so it is never stored twice).
        def _rebuild_index():
            vs = UKAutismVectorStore()
            vs.initialize()
            vs.reset_collection()

            importer = StructuredKnowledgeImporter()
            seed_chunks = importer.import_file("data/maya_hounslow_knowledge_seed.jsonl")
            seed_urls = {
                c["metadata"].get("url")
                for c in seed_chunks
                if c.get("metadata", {}).get("url")
            }
            unique_crawled = dedupe_crawled_chunks(crawled_chunks, seed_urls)
            all_chunks = seed_chunks + unique_crawled
            vs.add_documents(all_chunks)
            stats = vs.get_collection_stats()
            return stats.get("total_chunks", len(all_chunks)), len(seed_chunks), len(unique_crawled)

        total_chunks, seed_count, chunks_from_crawl = await asyncio.to_thread(_rebuild_index)
        reindex_success = True
        elapsed = (datetime.utcnow() - start).total_seconds()
        logger.info(f"✅ Crawl+reindex complete in {elapsed:.1f}s — {total_chunks} chunks total — reloading RAG...")

        # Step 3: hot-reload the running RAG system
        _rag_system = await _run_rag_work(_initialize_rag_sync)
        _startup_complete = True
        reload_success = True

        failed_urls = refresh_report["failed_urls"]
        refresh_failed = bool(failed_urls or refresh_report.get("error"))
        _crawl_status["last_result"] = {
            "success": not refresh_failed,
            "index_success": True,
            "reload_success": True,
            "failed_refresh_urls": failed_urls,
            "failed_refresh_count": len(failed_urls),
            "elapsed_seconds": round(elapsed, 1),
            "total_chunks": total_chunks,
            "seed_chunks": seed_count,
            "crawled_chunks": chunks_from_crawl,
        }
        if refresh_failed:
            _crawl_status["last_result"]["error"] = (
                f"Index rebuilt, but refresh failed for {len(failed_urls)} page(s): "
                + (", ".join(failed_urls) or refresh_report.get("error", "Crawl failed"))
                + ". Existing cached content was retained where available."
            )
        _record_reindex_result(source, _crawl_status["last_result"])
        logger.info("✅ RAG system reloaded after crawl+reindex.")

    except Exception as e:
        elapsed = (datetime.utcnow() - start).total_seconds()
        logger.error(f"❌ Crawl+reindex background task error: {e}", exc_info=True)
        _crawl_status["last_result"] = {
            "success": False,
            "index_success": reindex_success,
            "reload_success": reload_success,
            "failed_refresh_urls": refresh_report["failed_urls"],
            "failed_refresh_count": len(refresh_report["failed_urls"]),
            "elapsed_seconds": round(elapsed, 1),
            "error": (
                f"Index rebuilt successfully, but reloading the running assistant failed: {e}. "
                "The running assistant was not refreshed."
                if reindex_success and not reload_success else str(e)
            ),
        }
        if reindex_success:
            _crawl_status["last_result"].update({
                "total_chunks": total_chunks,
                "seed_chunks": seed_count,
                "crawled_chunks": chunks_from_crawl,
            })
        _record_reindex_result(source, _crawl_status["last_result"])
    finally:
        _crawl_status["running"] = False
        _crawl_status["last_run"] = datetime.utcnow().isoformat() + "Z"


async def _run_reindex_only_background(source: str = "manual-reindex"):
    """Seed-only re-index (no live crawling) — faster, used by /admin/reindex."""
    global _rag_system, _startup_complete, _crawl_status
    import subprocess
    _crawl_status["running"] = True
    _crawl_status["last_result"] = None
    start = datetime.utcnow()
    logger.info("🔄 Admin seed-only re-index starting...")
    try:
        proc = await asyncio.to_thread(
            subprocess.run,
            ["python", "scripts/reindex.py"],
            capture_output=True,
            text=True,
            timeout=600,
        )
        elapsed = (datetime.utcnow() - start).total_seconds()
        if proc.returncode == 0:
            logger.info(f"✅ Re-index complete in {elapsed:.1f}s — reloading RAG system...")
            _rag_system = await _run_rag_work(_initialize_rag_sync)
            _startup_complete = True
            _crawl_status["last_result"] = {
                "success": True,
                "elapsed_seconds": round(elapsed, 1),
                "stdout_tail": proc.stdout.strip()[-2000:],
            }
            _record_reindex_result(source, _crawl_status["last_result"])
            logger.info("✅ RAG system reloaded after seed re-index.")
        else:
            logger.error(f"❌ Re-index script failed (exit {proc.returncode}): {proc.stderr[:500]}")
            _crawl_status["last_result"] = {
                "success": False,
                "exit_code": proc.returncode,
                "stderr_tail": proc.stderr.strip()[-2000:],
            }
            _record_reindex_result(source, _crawl_status["last_result"])
    except Exception as e:
        logger.error(f"❌ Re-index background task error: {e}", exc_info=True)
        _crawl_status["last_result"] = {"success": False, "error": str(e)}
        _record_reindex_result(source, _crawl_status["last_result"])
    finally:
        _crawl_status["running"] = False
        _crawl_status["last_run"] = datetime.utcnow().isoformat() + "Z"


# ──────────────────────────────────────────────────────────────────────
# Scheduled (nightly) re-index — keeps the knowledge base fresh with no
# manual intervention. Configured via SCHEDULED_REINDEX_* env vars.
# ──────────────────────────────────────────────────────────────────────

def _next_scheduled_run(now: datetime | None = None) -> datetime:
    """Return the next datetime (UK tz) at which the nightly re-index should run."""
    now = now or datetime.now(_UK_TZ)
    nxt = now.replace(hour=_REINDEX_SCHEDULE_HOUR, minute=0, second=0, microsecond=0)
    if nxt <= now:
        nxt = nxt + timedelta(days=1)
    return nxt


async def _scheduled_reindex_loop():
    """
    Background loop that triggers a re-index every day at _REINDEX_SCHEDULE_HOUR
    (UK time). Uses the full crawl pipeline by default so live Hounslow/UK info
    stays fresh; set SCHEDULED_REINDEX_MODE=seed for a faster seed-only rebuild.
    """
    logger.info(
        f"⏰ Scheduled re-index enabled — daily at {_REINDEX_SCHEDULE_HOUR:02d}:00 UK time "
        f"(mode={_SCHEDULED_REINDEX_MODE})."
    )
    while True:
        try:
            now = datetime.now(_UK_TZ)
            nxt = _next_scheduled_run(now)
            delay = (nxt - now).total_seconds()
            logger.info(
                f"⏰ Next scheduled re-index at {nxt.isoformat()} "
                f"(in {delay / 3600:.1f}h)."
            )
            await asyncio.sleep(delay)

            if _crawl_status["running"]:
                logger.info("⏰ Scheduled re-index skipped — a run is already in progress.")
            else:
                logger.info("⏰ Starting scheduled re-index...")
                if _SCHEDULED_REINDEX_MODE == "seed":
                    await _run_reindex_only_background(source="scheduled")
                else:
                    await _run_crawl_and_reindex_background(source="scheduled")

            # Guard against re-triggering within the same scheduled minute.
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            logger.info("⏰ Scheduled re-index loop cancelled.")
            raise
        except Exception as e:
            logger.error(f"❌ Scheduled re-index loop error: {e}", exc_info=True)
            # Back off briefly before recomputing the next run.
            await asyncio.sleep(300)


@app.post("/admin/backup/history/acknowledge")
async def admin_acknowledge_backup_history(
    request: Request, x_admin_token: str | None = Header(default=None),
):
    # Explicit header authentication only: cookies/query tokens cannot authorize
    # this write, so cross-site form submissions cannot acknowledge warnings.
    _check_admin_token(x_admin_token)
    try:
        payload = await request.json()
        if not isinstance(payload, dict) or payload.get("investigated") is not True:
            raise ValueError("Explicit investigation confirmation required")
        warning_id = github_backup_history_health._warning_id(payload.get("warning_id"))
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Warning identifier and explicit investigation confirmation required.")
    try:
        record = await asyncio.to_thread(
            github_backup_history_health.acknowledge_warning, BACKUP_STATUS_PATH, warning_id,
        )
    except (github_backup_history_health.WarningChanged, BlockingIOError):
        raise HTTPException(status_code=409, detail="Warning changed or backup is busy. Reload and review before acknowledging.")
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        raise HTTPException(status_code=503, detail="Acknowledgement unavailable. Ask a maintainer to check diagnostic storage privately.")
    return {"acknowledged": True, "at": record["at"], "missing_history_recovered": False}


@app.get("/admin/backup/history/acknowledgements/export")
async def admin_export_backup_acknowledgements(
    x_admin_token: str | None = Header(default=None),
    session_cookie: str | None = Cookie(default=None, alias=_ADMIN_COOKIE_NAME),
):
    # No credentials in download URLs; normal dashboard sign-in or header only.
    _check_admin_token(x_admin_token, session_cookie)
    from app.github_backup_ack_archive import export_snapshot, download_chunks
    try:
        snapshot = await asyncio.to_thread(export_snapshot, BACKUP_STATUS_PATH)
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        raise HTTPException(status_code=503, detail="Acknowledgement export unavailable. Ask a maintainer to check diagnostic storage privately.")
    return StreamingResponse(
        download_chunks(snapshot), media_type="application/x-ndjson",
        headers={
            "Content-Disposition": 'attachment; filename="backup-warning-acknowledgements.jsonl"',
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
        },
    )


@app.post("/admin/crawl")
async def admin_crawl(authorization: str | None = Header(default=None)):
    """
    Trigger a full background re-crawl + re-index of Maya's knowledge base.

    Pipeline:
      1. Crawl trusted UK autism sources (NHS, NAS, Gov.UK, Hounslow Council, etc.)
         defined in rag/sources.py
      2. Load seed JSONL data (data/maya_hounslow_knowledge_seed.jsonl)
      3. Reset ChromaDB and add all chunks (crawled + seed)
      4. Hot-reload the running RAG system

    If live crawling fails (network issues, site changes), the pipeline falls back
    to seed-only data so the knowledge base is never left empty.

    Requires Bearer token matching ADMIN_CRAWL_TOKEN environment variable.

    Example:
        curl -X POST https://<host>/admin/crawl \\
             -H "Authorization: Bearer <your-token>"
    """
    _verify_admin_token(authorization)

    global _crawl_task
    if _crawl_status["running"]:
        return {
            "status": "already_running",
            "message": "A crawl+reindex is already in progress. Check /admin/crawl/status for updates.",
        }

    # Reserve the running state before returning so the dashboard's immediate
    # first poll cannot observe a false idle state and stop polling.
    _crawl_status["running"] = True
    _crawl_status["last_result"] = None
    try:
        _crawl_task = asyncio.create_task(_run_crawl_and_reindex_background())
    except Exception:
        _crawl_status["running"] = False
        raise
    logger.info("🚀 Admin crawl+reindex task spawned.")
    return {
        "status": "started",
        "message": "Full crawl+reindex started in the background. Check /admin/crawl/status for progress.",
    }


@app.post("/admin/crawl/expiring")
async def admin_crawl_expiring(authorization: str | None = Header(default=None)):
    """Re-crawl only cache entries due to expire within the dashboard window."""
    _verify_admin_token(authorization)
    global _crawl_task
    if _crawl_status["running"]:
        return {
            "status": "already_running",
            "message": "A crawl+reindex is already in progress.",
        }

    from rag.crawler import CrawlCache
    summary = CrawlCache().expiry_summary(within_days=7)
    urls = set(summary["expiring_urls"])
    if not urls:
        return {
            "status": "nothing_to_do",
            "message": "No cached pages expire within the next 7 days.",
        }
    _crawl_task = asyncio.create_task(
        _run_crawl_and_reindex_background(
            source="manual-expiring-crawl",
            only_urls=urls,
        )
    )
    return {
        "status": "started",
        "count": len(urls),
        "message": f"Re-crawling {len(urls)} expiring cached page(s).",
    }


@app.get("/admin/crawl/status")
async def admin_crawl_status(
    authorization: str | None = Header(default=None),
    x_admin_token: str | None = Header(default=None),
    session_cookie: str | None = Cookie(default=None, alias=_ADMIN_COOKIE_NAME),
):
    """Read status using crawl credentials or the dashboard's staff session."""
    if authorization:
        _verify_admin_token(authorization)
    else:
        _check_admin_token(x_admin_token, session_cookie)
    next_run = (
        _next_scheduled_run().isoformat() if _SCHEDULED_REINDEX_ENABLED else None
    )
    from rag.crawler import CrawlCache
    return {
        "running": _crawl_status["running"],
        "last_run": _crawl_status["last_run"],
        "last_result": _crawl_status["last_result"],
        "alert": _crawl_status["alert"],
        "schedule": {
            "enabled": _SCHEDULED_REINDEX_ENABLED,
            "hour_uk": _REINDEX_SCHEDULE_HOUR,
            "mode": _SCHEDULED_REINDEX_MODE,
            "next_run": next_run,
        },
        "email_alerts": notifications.get_status(),
        "history": _read_reindex_history(),
        "cache": CrawlCache().expiry_summary(within_days=7),
    }


# Local tasks keep delivery alive after disconnect; only the configured durable
# store owns attempts. PostgreSQL coordinates instances with independent disks.
_test_alert_store = create_test_alert_attempt_store()
_test_alert_tasks: set[asyncio.Task] = set()
_TEST_ALERT_RETRY_WAIT = 1.0
_TEST_ALERT_UNCERTAIN = (
    "Could not confirm whether this test email was sent. Delivery may still be "
    "in progress or may have been interrupted. This attempt will not be resent. "
    "Check the recipient's inbox before deliberately starting a new attempt."
)

def _test_email_storage_status() -> dict:
    """Safe, non-sending snapshot; never inspect or fall back to another backend."""
    store = _test_alert_store
    shared = isinstance(store, PostgresTestAlertAttemptStore)
    backend = "postgres" if shared else "sqlite"
    try:
        store.check_ready()
    except Exception:
        return {
            "backend": backend, "ready": False,
            "message": (
                f'{"Shared PostgreSQL" if shared else "Local SQLite"} storage is unavailable. '
                "Do not start a new test-email attempt. Ask the maintainer to check "
                "storage access, required schema and permissions, then reload this page. "
                "Keep existing attempt keys; do not switch storage or delete protection records."
            ),
        }
    return {
        "backend": backend, "ready": True,
        "message": (
            f'{"Shared PostgreSQL" if shared else "Local SQLite"} storage was reachable '
            "when checked. This does not confirm email delivery or available attempt capacity. "
            + ("Local protection requires every sender to share the same persistent filesystem. " if not shared else "")
            + "Reload this page to check again."
        ),
    }


@app.get("/admin/alerts/test/storage", response_class=JSONResponse)
async def admin_test_email_storage(
    x_admin_token: str | None = Header(default=None),
    session_cookie: str | None = Cookie(default=None, alias=_ADMIN_COOKIE_NAME),
):
    """Dashboard-authenticated readiness, separate from email/throttle status."""
    _check_admin_token(x_admin_token, session_cookie)
    snapshot = await asyncio.to_thread(_test_email_storage_status)
    return JSONResponse(
        snapshot, status_code=200 if snapshot["ready"] else 503,
        headers={"Cache-Control": "no-store"},
    )


def _deliver_test_alert(store: TestAlertAttemptStore | PostgresTestAlertAttemptStore, key: str):
    try:
        result = notifications.send_test_alert()
        store.finish(key, result)
        return result
    except Exception:
        logger.exception("Could not confirm test email delivery.")
        try:
            store.mark_uncertain(key)
        except Exception:
            logger.exception("Could not record uncertain test email attempt.")
        # The original pending claim still blocks resending if this write failed.
        raise HTTPException(status_code=409, detail=_TEST_ALERT_UNCERTAIN)


def _test_alert_task_done(task: asyncio.Task):
    _test_alert_tasks.discard(task)
    if not task.cancelled():
        task.exception()  # Retrieve failures even when the requester disconnected.


class TestAlertResolution(BaseModel):
    inbox_checked: StrictBool
    resolution: Literal["delivered", "not_found", "unknown"]


@app.get("/admin/alerts/test/attempts")
async def admin_test_alert_attempts(authorization: str | None = Header(default=None)):
    _verify_admin_token(authorization)
    try:
        return await asyncio.to_thread(_test_alert_store.review)
    except Exception:
        logger.exception("Could not review test email attempts.")
        raise HTTPException(status_code=503, detail="Test email attempt storage unavailable.")


@app.get("/admin/alerts/test/attempts/history")
async def admin_test_alert_history(
    authorization: str | None = Header(default=None),
    limit: int = QueryParam(default=25, ge=1, le=100),
    offset: int = QueryParam(default=0, ge=0),
    attempt_key: str | None = QueryParam(default=None, min_length=1, max_length=128),
    resolution: Literal["delivered", "not_found", "unknown"] | None = QueryParam(default=None),
):
    _verify_admin_token(authorization)
    try:
        return await asyncio.to_thread(
            _test_alert_store.history, limit, offset, attempt_key, resolution,
        )
    except Exception:
        logger.exception("Could not review archived test email attempts.")
        raise HTTPException(status_code=503, detail="Test email attempt storage unavailable.")


@app.post("/admin/alerts/test/attempts/{key}/resolve")
async def admin_resolve_test_alert(
    key: str, payload: TestAlertResolution,
    authorization: str | None = Header(default=None),
):
    _verify_admin_token(authorization)
    if not payload.inbox_checked:
        raise HTTPException(status_code=400, detail="Check the recipient's inbox before archiving.")
    try:
        result = await asyncio.to_thread(_test_alert_store.resolve, key, payload.resolution)
    except KeyError:
        raise HTTPException(status_code=404, detail="Test email attempt not found.")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except Exception:
        logger.exception("Could not archive test email attempt.")
        raise HTTPException(status_code=503, detail="Test email attempt storage unavailable. Resolution not confirmed.")
    return {"key": key, "state": "archived", **result}


@app.post("/admin/alerts/test")
async def admin_test_alert(
    authorization: str | None = Header(default=None),
    idempotency_key: str | None = Header(default=None),
):
    """
    Send a test alert email to verify that failure notifications are correctly
    configured, without waiting for an actual re-index failure.

    The test email is sent through exactly the same code path as a real failure
    alert (SMTP or Replit mail), but it does NOT touch the throttle timestamp,
    so no real failure alert will be suppressed as a result.

    Requires Bearer token matching ADMIN_CRAWL_TOKEN environment variable.
    Optional Idempotency-Key reuses a completed result for 24 hours, including
    restarts and workers sharing the configured durable backend. Interrupted/uncertain
    attempts are never automatically resent (409). Requests without a key retain
    the original behaviour.

    Example:
        curl -X POST https://<host>/admin/alerts/test \\
             -H "Authorization: Bearer <your-token>"

    Response:
        200 — email sent (or not configured — see "configured"/"sent" fields).
        {
          "sent": true,
          "configured": true,
          "recipient": "staff@example.com",
          "error": null
        }
    """
    _verify_admin_token(authorization)
    if idempotency_key is None:
        return await asyncio.to_thread(notifications.send_test_alert)
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", idempotency_key):
        raise HTTPException(status_code=400, detail="Invalid Idempotency-Key.")

    store = _test_alert_store
    try:
        claimed = await asyncio.to_thread(store.claim, idempotency_key)
    except AttemptCapacityError:
        raise HTTPException(status_code=503, detail="Test email retry capacity reached. Review unresolved attempts and archive only after checking the inbox.")
    except Exception:
        logger.exception("Test email attempt storage unavailable.")
        raise HTTPException(status_code=503, detail="Test email retry storage unavailable. No email was sent.")
    if claimed:
        task = asyncio.create_task(asyncio.to_thread(_deliver_test_alert, store, idempotency_key))
        _test_alert_tasks.add(task)
        task.add_done_callback(_test_alert_task_done)
        return await asyncio.shield(task)

    deadline = time.monotonic() + _TEST_ALERT_RETRY_WAIT
    while True:
        try:
            state, result = await asyncio.to_thread(store.read, idempotency_key)
        except Exception:
            logger.exception("Could not read test email attempt.")
            raise HTTPException(status_code=503, detail="Could not confirm test email delivery. Retry storage unavailable.")
        if state == "completed":
            return result
        if state == "archived":
            raise HTTPException(status_code=409, detail="This attempt was manually archived. Its original key remains protected and will not be resent. A new attempt may cause duplicate delivery; check the inbox first.")
        if state == "uncertain" or time.monotonic() >= deadline:
            raise HTTPException(status_code=409, detail=_TEST_ALERT_UNCERTAIN)
        await asyncio.sleep(0.02)


@app.post("/admin/reindex")
async def admin_reindex(authorization: str | None = Header(default=None)):
    """
    Trigger a fast seed-only re-index (no web crawling).

    Rebuilds ChromaDB from data/maya_hounslow_knowledge_seed.jsonl only.
    Use /admin/crawl for a full crawl+reindex.

    Requires Bearer token matching ADMIN_CRAWL_TOKEN environment variable.

    Example:
        curl -X POST https://<host>/admin/reindex \\
             -H "Authorization: Bearer <your-token>"
    """
    _verify_admin_token(authorization)

    global _crawl_task
    if _crawl_status["running"]:
        return {
            "status": "already_running",
            "message": "A re-index is already in progress. Check /admin/crawl/status for updates.",
        }

    # Reserve the running state before returning so an immediate status poll
    # remains active until the background task records its terminal result.
    _crawl_status["running"] = True
    _crawl_status["last_result"] = None
    try:
        _crawl_task = asyncio.create_task(_run_reindex_only_background())
    except Exception:
        _crawl_status["running"] = False
        raise
    logger.info("🚀 Admin seed-only re-index task spawned.")
    return {
        "status": "started",
        "message": "Seed-only re-index started in the background. Check /admin/crawl/status for progress.",
    }
