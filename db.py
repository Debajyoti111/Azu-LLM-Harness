"""SQLite session and cross-model conversation context store for the AI Harness."""

import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "harness.db"
MAX_HISTORY_TURNS = 12
MAX_HISTORY_CHARS = 7000


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def get_connection(db_path: Path = DEFAULT_DB_PATH) -> Iterator[sqlite3.Connection]:
    """Open a SQLite connection with WAL mode, commit on success, and close on exit."""
    conn = sqlite3.connect(str(db_path), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Path = DEFAULT_DB_PATH) -> None:
    """Initialize sessions and messages tables if they do not exist."""
    with get_connection(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                id          TEXT PRIMARY KEY,
                name        TEXT NOT NULL,
                project_dir TEXT NOT NULL,
                is_active   INTEGER NOT NULL DEFAULT 0,
                created_at  TEXT NOT NULL,
                updated_at  TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS messages (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id  TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                provider    TEXT NOT NULL,
                model       TEXT NOT NULL,
                prompt      TEXT NOT NULL,
                response    TEXT NOT NULL,
                created_at  TEXT NOT NULL
            );
            """
        )


def create_session(
    name: str,
    project_dir: str,
    activate: bool = True,
    db_path: Path = DEFAULT_DB_PATH,
) -> dict:
    """Create a new chat thread with a unique 6-char hex ID and optional activation."""
    init_db(db_path)
    session_id = uuid.uuid4().hex[:6]
    now = _now_iso()
    clean_name = (name or f"chat-{session_id}").strip()[:60]
    with get_connection(db_path) as conn:
        if activate:
            conn.execute("UPDATE sessions SET is_active = 0;")
        conn.execute(
            "INSERT INTO sessions (id, name, project_dir, is_active, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?);",
            (session_id, clean_name, project_dir, 1 if activate else 0, now, now),
        )
    return {"id": session_id, "name": clean_name, "project_dir": project_dir, "is_active": int(activate)}


def list_sessions(db_path: Path = DEFAULT_DB_PATH) -> list[dict]:
    """Return all sessions ordered by most recently updated."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT id, name, project_dir, is_active, created_at, updated_at FROM sessions ORDER BY updated_at DESC;"
        ).fetchall()
    return [dict(r) for r in rows]


def get_active_session(db_path: Path = DEFAULT_DB_PATH) -> dict | None:
    """Return the currently active session, or None if no session is active."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT id, name, project_dir, is_active, created_at, updated_at FROM sessions WHERE is_active = 1 LIMIT 1;"
        ).fetchone()
    return dict(row) if row else None


def find_session(identifier: str, db_path: Path = DEFAULT_DB_PATH) -> dict | None:
    """Find a session by exact ID first, then case-insensitive name."""
    init_db(db_path)
    key = identifier.strip()
    if not key:
        return None
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT id, name, project_dir, is_active, created_at, updated_at FROM sessions WHERE id = ? LIMIT 1;",
            (key,),
        ).fetchone()
        if not row:
            row = conn.execute(
                "SELECT id, name, project_dir, is_active, created_at, updated_at FROM sessions WHERE LOWER(name) = LOWER(?) ORDER BY updated_at DESC LIMIT 1;",
                (key,),
            ).fetchone()
    return dict(row) if row else None


def select_session(identifier: str, db_path: Path = DEFAULT_DB_PATH) -> dict | None:
    """Activate an existing session by ID or name."""
    target = find_session(identifier, db_path)
    if not target:
        return None
    with get_connection(db_path) as conn:
        conn.execute("UPDATE sessions SET is_active = 0;")
        conn.execute("UPDATE sessions SET is_active = 1, updated_at = ? WHERE id = ?;", (_now_iso(), target["id"]))
    target["is_active"] = 1
    return target


def end_active_session(db_path: Path = DEFAULT_DB_PATH) -> dict | None:
    """Deactivate the currently active session without deleting its history."""
    active = get_active_session(db_path)
    if not active:
        return None
    with get_connection(db_path) as conn:
        conn.execute("UPDATE sessions SET is_active = 0 WHERE id = ?;", (active["id"],))
    return active


def delete_session(identifier: str, db_path: Path = DEFAULT_DB_PATH) -> dict | None:
    """Delete a session and its messages by ID or name."""
    target = find_session(identifier, db_path)
    if not target:
        return None
    with get_connection(db_path) as conn:
        conn.execute("DELETE FROM sessions WHERE id = ?;", (target["id"],))
    return target


def append_message(
    session_id: str,
    provider: str,
    model: str,
    prompt: str,
    response: str,
    db_path: Path = DEFAULT_DB_PATH,
) -> int:
    """Append a turn to a session and bump its updated_at timestamp."""
    init_db(db_path)
    now = _now_iso()
    with get_connection(db_path) as conn:
        cur = conn.execute(
            "INSERT INTO messages (session_id, provider, model, prompt, response, created_at) VALUES (?, ?, ?, ?, ?, ?);",
            (session_id, provider, model, prompt[:2000], response[:4000], now),
        )
        conn.execute("UPDATE sessions SET updated_at = ? WHERE id = ?;", (now, session_id))
        return int(cur.lastrowid)


def get_messages(session_id: str, limit: int = MAX_HISTORY_TURNS, db_path: Path = DEFAULT_DB_PATH) -> list[dict]:
    """Return the most recent messages for a session in chronological order."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT id, session_id, provider, model, prompt, response, created_at FROM messages WHERE session_id = ? ORDER BY id DESC LIMIT ?;",
            (session_id, limit),
        ).fetchall()
    return [dict(r) for r in reversed(rows)]


def clear_session_messages(session_id: str, db_path: Path = DEFAULT_DB_PATH) -> int:
    """Clear all messages inside a session while keeping the session thread."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        cur = conn.execute("DELETE FROM messages WHERE session_id = ?;", (session_id,))
        return int(cur.rowcount)


def delete_message_by_position(session_id: str, one_based_index: int, db_path: Path = DEFAULT_DB_PATH) -> bool:
    """Delete the Nth chronological message (1-based) from a session."""
    msgs = get_messages(session_id, limit=200, db_path=db_path)
    idx = one_based_index - 1
    if idx < 0 or idx >= len(msgs):
        return False
    msg_id = msgs[idx]["id"]
    with get_connection(db_path) as conn:
        conn.execute("DELETE FROM messages WHERE id = ?;", (msg_id,))
    return True


def format_prompt_with_context(session_id: str, task: str, db_path: Path = DEFAULT_DB_PATH) -> str:
    """Prepend compact SQLite thread context to the user's current prompt."""
    msgs = get_messages(session_id, limit=MAX_HISTORY_TURNS, db_path=db_path)
    if not msgs:
        return task
    lines: list[str] = ["<conversation_history>"]
    total = 0
    for m in msgs:
        entry = (
            f"User: {m['prompt']}\n"
            f"Assistant ({m['provider']}/{m['model']}): {m['response']}"
        )
        if total + len(entry) > MAX_HISTORY_CHARS:
            break
        lines.append(entry)
        total += len(entry)
    lines.append("</conversation_history>\n")
    lines.append(f"Current request: {task}")
    return "\n".join(lines)
