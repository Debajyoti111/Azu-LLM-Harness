"""SQLite project/session store and cross-model conversation context for the AI Harness.

A "session" row is a project: it owns a workspace folder, a transcript shared by every
agent, and the Claude Code session id used to resume Claude's own native context.
"""

import re
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "harness.db"  # repo root, as before the move
MAX_HISTORY_TURNS = 12
MAX_HISTORY_CHARS = 12000
MAX_STORED_PROMPT = 8000
MAX_STORED_RESPONSE = 16000

_SCHEMA = """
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

CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, id);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# Columns added after the first release. Each is applied with ALTER TABLE if missing.
_MIGRATIONS: list[tuple[str, str]] = [
    ("is_temp", "INTEGER NOT NULL DEFAULT 0"),
    ("claude_session_id", "TEXT"),
    ("auto_named", "INTEGER NOT NULL DEFAULT 0"),
    ("pinned_model", "TEXT"),  # e.g. "opus", "local", "hydrogen", or a custom agent; NULL = auto
    ("archived", "INTEGER NOT NULL DEFAULT 0"),
]

_SESSION_COLS = (
    "id, name, project_dir, is_active, created_at, updated_at, is_temp, claude_session_id, auto_named, pinned_model, archived"
)

_initialized: set[str] = set()
_init_lock = threading.Lock()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def get_connection(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    """Open a SQLite connection with WAL mode, commit on success, and close on exit."""
    conn = sqlite3.connect(str(db_path or DEFAULT_DB_PATH), timeout=15)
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


def init_db(db_path: Path | None = None) -> None:
    """Create tables and apply column migrations once per process per database file."""
    db_path = db_path or DEFAULT_DB_PATH
    key = str(Path(db_path).resolve())
    if key in _initialized:
        return
    with _init_lock:
        if key in _initialized:
            return
        with get_connection(db_path) as conn:
            conn.executescript(_SCHEMA)
            existing = {row["name"] for row in conn.execute("PRAGMA table_info(sessions);")}
            for column, ddl in _MIGRATIONS:
                if column not in existing:
                    conn.execute(f"ALTER TABLE sessions ADD COLUMN {column} {ddl};")
        _initialized.add(key)


def slugify(text: str, max_len: int = 40) -> str:
    """Turn free text into a short kebab-case project name."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:max_len].strip("-")


def create_session(
    name: str,
    project_dir: str,
    activate: bool = True,
    db_path: Path | None = None,
    is_temp: bool = False,
    session_id: str | None = None,
) -> dict:
    """Create a new project thread with a unique 6-char hex ID and optional activation."""
    init_db(db_path)
    session_id = session_id or uuid.uuid4().hex[:6]
    now = _now_iso()
    clean_name = (name or f"chat-{session_id}").strip()[:60]
    with get_connection(db_path) as conn:
        if activate:
            conn.execute("UPDATE sessions SET is_active = 0;")
        conn.execute(
            "INSERT INTO sessions (id, name, project_dir, is_active, created_at, updated_at, is_temp) "
            "VALUES (?, ?, ?, ?, ?, ?, ?);",
            (session_id, clean_name, project_dir, 1 if activate else 0, now, now, 1 if is_temp else 0),
        )
    return get_session(session_id, db_path) or {}


def get_session(session_id: str, db_path: Path | None = None) -> dict | None:
    """Return one session by exact id."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute(f"SELECT {_SESSION_COLS} FROM sessions WHERE id = ?;", (session_id,)).fetchone()
    return dict(row) if row else None


def list_sessions(db_path: Path | None = None, include_archived: bool = False) -> list[dict]:
    """Return sessions ordered by most recently updated (archived ones only on request)."""
    init_db(db_path)
    where = "" if include_archived else "WHERE archived = 0 "
    with get_connection(db_path) as conn:
        rows = conn.execute(f"SELECT {_SESSION_COLS} FROM sessions {where}ORDER BY updated_at DESC;").fetchall()
    return [dict(r) for r in rows]


def get_active_session(db_path: Path | None = None) -> dict | None:
    """Return the currently active session, or None if no session is active."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute(f"SELECT {_SESSION_COLS} FROM sessions WHERE is_active = 1 LIMIT 1;").fetchone()
    return dict(row) if row else None


def find_session(identifier: str, db_path: Path | None = None) -> dict | None:
    """Find a session by exact ID first, then case-insensitive name."""
    init_db(db_path)
    key = identifier.strip()
    if not key:
        return None
    with get_connection(db_path) as conn:
        row = conn.execute(f"SELECT {_SESSION_COLS} FROM sessions WHERE id = ? LIMIT 1;", (key,)).fetchone()
        if not row:
            row = conn.execute(
                f"SELECT {_SESSION_COLS} FROM sessions WHERE LOWER(name) = LOWER(?) ORDER BY updated_at DESC LIMIT 1;",
                (key,),
            ).fetchone()
    return dict(row) if row else None


def find_session_by_dir(project_dir: str, db_path: Path | None = None) -> dict | None:
    """Find the most recent non-temp session bound to a workspace folder (case-insensitive)."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute(
            f"SELECT {_SESSION_COLS} FROM sessions WHERE LOWER(project_dir) = LOWER(?) AND is_temp = 0 "
            "ORDER BY updated_at DESC LIMIT 1;",
            (project_dir,),
        ).fetchone()
    return dict(row) if row else None


def select_session(identifier: str, db_path: Path | None = None) -> dict | None:
    """Activate an existing session by ID or name."""
    target = find_session(identifier, db_path)
    if not target:
        return None
    with get_connection(db_path) as conn:
        conn.execute("UPDATE sessions SET is_active = 0;")
        conn.execute(
            "UPDATE sessions SET is_active = 1, archived = 0, updated_at = ? WHERE id = ?;", (_now_iso(), target["id"])
        )
    target["is_active"] = 1
    target["archived"] = 0
    return target


def end_active_session(db_path: Path | None = None) -> dict | None:
    """Deactivate the currently active session without deleting its history."""
    active = get_active_session(db_path)
    if not active:
        return None
    with get_connection(db_path) as conn:
        conn.execute("UPDATE sessions SET is_active = 0 WHERE id = ?;", (active["id"],))
    return active


def delete_session(identifier: str, db_path: Path | None = None) -> dict | None:
    """Delete a session and its messages by ID or name."""
    target = find_session(identifier, db_path)
    if not target:
        return None
    with get_connection(db_path) as conn:
        conn.execute("DELETE FROM sessions WHERE id = ?;", (target["id"],))
    return target


def rename_session(session_id: str, new_name: str, auto: bool = False, db_path: Path | None = None) -> dict | None:
    """Rename a session. auto=True marks the name as chosen by the LLM."""
    clean = new_name.strip()[:60]
    if not clean:
        return None
    init_db(db_path)
    with get_connection(db_path) as conn:
        conn.execute(
            "UPDATE sessions SET name = ?, auto_named = ?, updated_at = ? WHERE id = ?;",
            (clean, 1 if auto else 0, _now_iso(), session_id),
        )
    return get_session(session_id, db_path)


def archive_session(session_id: str, db_path: Path | None = None) -> dict | None:
    """Hide a project from /projects but keep its context. /switch brings it back."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        conn.execute("UPDATE sessions SET archived = 1, is_active = 0 WHERE id = ?;", (session_id,))
    return get_session(session_id, db_path)


def set_pinned_model(session_id: str, choice: str | None, db_path: Path | None = None) -> dict | None:
    """Pin an agent/model for every message in a project (None = automatic routing)."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        conn.execute("UPDATE sessions SET pinned_model = ? WHERE id = ?;", (choice, session_id))
    return get_session(session_id, db_path)


def count_messages(session_id: str, db_path: Path | None = None) -> int:
    init_db(db_path)
    with get_connection(db_path) as conn:
        return int(conn.execute("SELECT COUNT(*) FROM messages WHERE session_id = ?;", (session_id,)).fetchone()[0])


def get_setting(key: str, default: str | None = None, db_path: Path | None = None) -> str | None:
    init_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?;", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key: str, value: str | None, db_path: Path | None = None) -> None:
    """Store a global setting; None removes it (back to the default)."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        if value is None:
            conn.execute("DELETE FROM settings WHERE key = ?;", (key,))
        else:
            conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value;", (key, value))


def promote_session(session_id: str, db_path: Path | None = None) -> dict | None:
    """Turn a temporary project into a permanent one."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        conn.execute("UPDATE sessions SET is_temp = 0, updated_at = ? WHERE id = ?;", (_now_iso(), session_id))
    return get_session(session_id, db_path)


def set_claude_session_id(session_id: str, claude_session_id: str | None, db_path: Path | None = None) -> None:
    """Store (or clear) the Claude Code session id used for --resume in this project."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        conn.execute("UPDATE sessions SET claude_session_id = ? WHERE id = ?;", (claude_session_id, session_id))


def stale_temp_sessions(max_age_days: int, db_path: Path | None = None) -> list[dict]:
    """Return temporary projects with no activity for max_age_days."""
    init_db(db_path)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).isoformat(timespec="seconds")
    with get_connection(db_path) as conn:
        rows = conn.execute(
            f"SELECT {_SESSION_COLS} FROM sessions WHERE is_temp = 1 AND is_active = 0 AND updated_at < ?;",
            (cutoff,),
        ).fetchall()
    return [dict(r) for r in rows]


def append_message(
    session_id: str,
    provider: str,
    model: str,
    prompt: str,
    response: str,
    db_path: Path | None = None,
) -> int:
    """Append a turn to a session and bump its updated_at timestamp."""
    init_db(db_path)
    now = _now_iso()
    with get_connection(db_path) as conn:
        cur = conn.execute(
            "INSERT INTO messages (session_id, provider, model, prompt, response, created_at) VALUES (?, ?, ?, ?, ?, ?);",
            (session_id, provider, model, prompt[:MAX_STORED_PROMPT], response[:MAX_STORED_RESPONSE], now),
        )
        conn.execute("UPDATE sessions SET updated_at = ? WHERE id = ?;", (now, session_id))
        return int(cur.lastrowid)


def get_messages(session_id: str, limit: int = MAX_HISTORY_TURNS, db_path: Path | None = None) -> list[dict]:
    """Return the most recent messages for a session in chronological order."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT id, session_id, provider, model, prompt, response, created_at FROM messages "
            "WHERE session_id = ? ORDER BY id DESC LIMIT ?;",
            (session_id, limit),
        ).fetchall()
    return [dict(r) for r in reversed(rows)]


def clear_session_messages(session_id: str, db_path: Path | None = None) -> int:
    """Clear all messages inside a session (and Claude's resume id) while keeping the project."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        cur = conn.execute("DELETE FROM messages WHERE session_id = ?;", (session_id,))
        conn.execute("UPDATE sessions SET claude_session_id = NULL WHERE id = ?;", (session_id,))
        return int(cur.rowcount)


def delete_message_by_position(session_id: str, one_based_index: int, db_path: Path | None = None) -> bool:
    """Delete the Nth chronological message (1-based) from a session."""
    msgs = get_messages(session_id, limit=10_000, db_path=db_path)
    idx = one_based_index - 1
    if idx < 0 or idx >= len(msgs):
        return False
    with get_connection(db_path) as conn:
        conn.execute("DELETE FROM messages WHERE id = ?;", (msgs[idx]["id"],))
        # Claude's native session still remembers the turn, so force a fresh context next time.
        conn.execute("UPDATE sessions SET claude_session_id = NULL WHERE id = ?;", (session_id,))
    return True


def _render_history(msgs: list[dict], budget: int) -> list[str]:
    """Render turns newest-first within a char budget, then return them in chronological order."""
    picked: list[str] = []
    total = 0
    for m in reversed(msgs):
        entry = f"User: {m['prompt']}\nAssistant ({m['provider']}/{m['model']}): {m['response']}"
        if total + len(entry) > budget:
            if not picked:
                picked.append(entry[-budget:])
            break
        picked.append(entry)
        total += len(entry)
    return list(reversed(picked))


def format_prompt_with_context(
    session_id: str,
    task: str,
    db_path: Path | None = None,
    since_provider: str | None = None,
) -> str:
    """Prepend compact thread context to the user's current prompt.

    Keeps the NEWEST turns when trimming (the old version dropped the newest ones).
    since_provider: only include turns after the last turn by that provider, used when the
    provider already remembers earlier turns natively (Claude --resume).
    """
    msgs = get_messages(session_id, limit=MAX_HISTORY_TURNS, db_path=db_path)
    if since_provider:
        last_idx = max((i for i, m in enumerate(msgs) if m["provider"] == since_provider), default=-1)
        msgs = msgs[last_idx + 1 :]
    if not msgs:
        return task
    lines = ["<conversation_history>", *_render_history(msgs, MAX_HISTORY_CHARS), "</conversation_history>\n"]
    lines.append(f"Current request: {task}")
    return "\n".join(lines)
