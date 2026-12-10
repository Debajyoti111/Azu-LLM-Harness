# Unified AI Harness — Design Document

## 1. Overview
A single-interface **Telegram AI Harness** running on Windows that lets the user interact with **Local Ollama** (`qwen2.5-coder:7b`), **Claude Code CLI** (`haiku`, `sonnet`, `opus`), and **Antigravity SDK** (`gemini-3.5-flash-lite`, `gemini-4-hydrogen`) under one persistent conversation context stored in a local **SQLite** database (`harness.db`).

The local model acts as the **task classifier/router** and offline Q&A worker; all file, directory, code, shell, and web tasks route to Claude Code or Antigravity with automatic cross-provider fallback and shared thread context.

---

## 2. Architecture

```text
Telegram (@azumikubot, locked to TELEGRAM_CHAT_ID)
        │
        ▼
telegram_bridge.py  (foreground live status + HTML formatter + command handler)
        │
        ├── /create, /chats, /use, /end, /history, /forget, /delete, /help, /models
        │         │
        │         ▼
        │      db.py  (SQLite: harness.db — sessions + messages + active thread)
        │
        └── Task prompt ──► orchestrator.py --session <id>
                                  │
                                  ├── 1. Load thread context from SQLite
                                  ├── 2. Ollama (qwen2.5-coder:7b) classifies tier & provider
                                  ├── 3. Execute worker (Claude / Antigravity / Local)
                                  │      └── Auto-fallback on error/limit
                                  └── 4. Save turn to SQLite + return formatted output
```

---

## 3. SQLite Schema (`harness.db`)

```sql
CREATE TABLE IF NOT EXISTS sessions (
    id          TEXT PRIMARY KEY,          -- Short unique ID (e.g. "c7a2f1")
    name        TEXT NOT NULL,             -- Human-friendly thread name
    project_dir TEXT NOT NULL,             -- Target workspace path
    is_active   INTEGER NOT NULL DEFAULT 0,-- 1 for currently selected thread
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    provider    TEXT NOT NULL,             -- local | claude | antigravity
    model       TEXT NOT NULL,             -- e.g. haiku, sonnet, gemini-4-hydrogen
    prompt      TEXT NOT NULL,
    response    TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
```

- **Unique IDs:** Every chat thread gets a 6-char hex ID (`uuid4().hex[:6]`) plus a user-chosen name (not required to be unique, though `/use` matches by exact ID first, then case-insensitive name).
- **Concurrency:** SQLite runs in `WAL` mode with `foreign_keys = ON`.

---

## 4. Telegram Command UX

| Command | Behavior |
| :--- | :--- |
| `/help` or `/start` | Lists all available commands and prompt overrides. |
| `/create [name]` | Creates a new chat thread with a unique ID. If `name` is omitted, prompts for the name on the next message, then activates it. |
| `/chats` | Lists all chat threads showing `[id] name` and marks the active thread. |
| `/use <id_or_name>` | Switches the active thread to the matching ID or name. |
| `/end` | Deselects the active thread (next message asks you to `/use` or `/create`, or auto-creates). |
| `/history` | Lists numbered turns in the active thread. |
| `/forget <n>` | Deletes turn `n` from the active thread's context. |
| `/new` or `/clear` | Clears all messages inside the active thread (keeps the thread). |
| `/delete <id_or_name>` | Deletes a thread and all its messages. |
| `/models` | Lists available local, Claude, and Antigravity models + prompt overrides. |

If the user sends a normal prompt while **no thread is active**, the harness prompts them with `/chats` + `"Reply with a chat name to create one, or /use <id> to resume."`

---

## 5. Routing, Fallback & Security

- **3-Tier Policy:**
  - `light`: Pure offline Q&A (`local`); file/dir/web tasks (`claude` Haiku / `antigravity` Flash-Lite).
  - `standard`: Implementation, coding, tests (`claude` Sonnet -> fallback `gemini-4-hydrogen`).
  - `heavy`: Architecture reviews, security audits (`claude` Opus -> fallback `gemini-4-hydrogen`).
- **Prompt Overrides:** `"use local"`, `"use haiku"`, `"use sonnet"`, `"use opus"`, `"use hydrogen"`, `"use flash-lite"`, `"use claude"`, `"use antigravity"`.
- **Workspace Scope Guard:** Unlimited unattended access inside `E:\Personal_Projects`; operations outside trigger a critical alert via `critical_notify.py` and require confirmation.
- **Secrets:** Stored in `.env` (git-ignored alongside `harness.db`).
