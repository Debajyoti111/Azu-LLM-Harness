# Unified AI Harness — Design

## 1. Goal

One Telegram chat that drives every local agent (Claude Code, Antigravity/Gemini, local Ollama, and any CLI agent you register), with live progress, per-project context, and no setup needed for a quick task: if you don't pick a project, the harness makes a temporary one, names it, and tells you.

## 2. Architecture

```text
Telegram  ──long poll──►  harness/telegram_bridge.py  (asyncio, never blocks)
                              │  commands answered instantly
                              │  engine.resolve_project(): #tag → path → active → new temp project
                              ▼
                     per-project job queue  ── one job at a time per project,
                              │                 up to MAX_PARALLEL_JOBS projects at once
                              ▼
                     engine.run_turn()
                       ├─ router.decide(): `use X` override → keyword heuristics → Ollama (8s timeout) → heuristics
                       ├─ context: Claude --resume <session_id>, other agents get recent turns from SQLite
                       ├─ workers.*  (async generators of Events, each agent in its own process)
                       │     claude      claude -p --output-format stream-json (prompt on stdin, PreToolUse guard)
                       │     antigravity harness/antigravity_worker.py (own process + cwd)
                       │     local       Ollama streaming, or the scoped file/URL tool loop
                       │     <custom>    any CLI from agents.json
                       ├─ fallback chain: claude ⇄ antigravity, local → claude → antigravity
                       └─ saves the turn + Claude session id in SQLite
                              │
                              ▼  Events (status | tool | text | final)
                     LiveMessage: one message edited ≤ every 1.5s (route, tool calls, streamed text)
                     Final answer: a new reply (so Telegram notifies you)
```

`harness/orchestrator.py` (also reachable as the root `orchestrator.py` shim) is a thin CLI over the same engine (used by the OpenClaw skill and for testing).

## 3. Projects

A project (`sessions` table) owns a folder, a transcript shared by all agents, and Claude's native session id.

| Column | Meaning |
|---|---|
| `id` | 6-hex id |
| `name` | display name; LLM-chosen for temp projects |
| `project_dir` | working folder for every agent in this project |
| `is_active` | the project that plain messages go to |
| `is_temp` | created automatically; `/keep` makes it permanent |
| `claude_session_id` | used with `claude --resume` so Claude keeps its own tool context |
| `auto_named` | 1 when the name came from the LLM |

Which project a message goes to:

1. `#name do something` targets that project once without switching.
2. A path under `ALLOWED_UNATTENDED_ROOT` (e.g. `E:\Personal_Projects\my-app\src\x.py`) switches to that folder's project, creating it if needed.
3. Otherwise the active project.
4. Otherwise a temporary project in `SCRATCH_ROOT\tmp-<id>`, announced in the chat. The local model names it from the request (keyword fallback if Ollama is down), and the new name is announced too.

Existing databases are migrated in place (new columns are added on startup).

## 4. Telegram commands

| Command | Behaviour |
|---|---|
| *(any text)* | Runs in the resolved project. Say `use opus` / `use sonnet` / `use haiku` / `use local` / `use hydrogen` / `use flash-lite` / `use <agent>` to pick the agent. |
| `/projects` (`/chats`) | List projects with active / temp / running tags |
| `/use <name\|id>` | Switch active project |
| `/create <name> [folder]` | New permanent project (folder defaults to `<root>\<name>` if it exists) |
| `/rename <name>`, `/keep`, `/end`, `/delete <name\|id>` | Manage the active project |
| `/status` | Running and queued jobs |
| `/cancel`, `/cancel all`, `/cancel <project>` | Stop the running job (and optionally the queue) |
| `/history`, `/forget <n>`, `/clear` (`/new`) | Project context |
| `/models`, `/agents`, `/help` | Info |

## 5. Safety

- Unattended Claude runs use `--permission-mode dontAsk --allowedTools …` **plus** a `PreToolUse` hook (`harness/critical_notify.py --pretooluse`) that blocks and alerts on destructive commands, secret-file reads, and writes outside `ALLOWED_UNATTENDED_ROOT`.
- Local tools are confined to the root and cannot read secret files.
- Projects outside the root run without pre-approved tools and send an alert.
- Optional `TELEGRAM_USER_ID` restricts control to one Telegram account even in a group.
- Only one process may poll a bot token. Don't run OpenClaw's Telegram channel on the same bot.
