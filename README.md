# LLM Orchestrator

One Telegram chat for all your local agents: **Claude Code**, **Antigravity (Gemini)**, **local Ollama**, and any CLI agent you add in `agents.json`. Each project keeps its own context and folder, jobs stream live progress, and a request with no project gets a temporary project that the local model names for you.

See [docs/DESIGN.md](docs/DESIGN.md) for how it works and [docs/AUDIT.md](docs/AUDIT.md) for the review that led to this design.

## Quick start (Telegram)

**New machine? Follow [docs/SETUP.md](docs/SETUP.md)** for the complete, ordered setup (install, bot, `.env`, auth, run, Google, troubleshooting). Short version:

1. Copy `.env.example` to `.env` and set `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` (and ideally `TELEGRAM_USER_ID`).
   Projects live under `HARNESS_PROJECTS_ROOT` (default `E:\Personal_Projects`): `/create <name>` makes `<root>\<name>` and temp projects go to `<root>\_harness_tmp`. Agents may work there without approval; set `ALLOWED_UNATTENDED_ROOT` only if you want a narrower (or different) unattended root.
2. `.\scripts\start-orchestrator.ps1` (starts Ollama and the bridge; add `-WithOpenClaw` only if OpenClaw uses a different bot).
3. Message the bot: `fix the failing tests in E:\Personal_Projects\my-app`, `use opus review the auth design`, or just `build me a CLI that renames photos by date`. Send `/help` for commands.

## Gmail, Calendar and Drive (optional)

After a one-time Google login (`python -m harness.google_auth login`, see [docs/GOOGLE_SETUP.md](docs/GOOGLE_SETUP.md)) the local model, Claude Code and Gemini can search and read mail, calendar, Drive, Docs and Sheets, and create or edit Docs and Sheets. They can also attach files and folders to mail, upload files and folders to Drive, block calendar time and check free/busy. Sending mail, uploading and creating or changing events or files always asks you in Telegram first (secret files can never be attached or uploaded); there is no delete tool. `/google` shows the status.

The local model does the basic Google actions itself, without handing them to Claude: sending or drafting an email (to/cc/bcc, "myself", subject, text, named files or folders as attachments, "send the same email again"), blocking calendar time, free/busy checks, simple Docs/Sheets writes, uploading a named file to Drive and plain reads. Python reads the request (addresses, subject, text, file names, times); the model only writes a missing subject or a short text. If something is missing it asks one short question and your next message completes it, and the usual Telegram approval still shows exactly what will happen. Requests that need judgment (pick "any" file, summaries, multi-step plans, event updates/invites) get a one-line answer suggesting "use claude"; set `LOCAL_GOOGLE_HANDOVER=on` to have them handed over automatically instead. Details in [docs/SETUP.md](docs/SETUP.md#8-optional-google-gmail-calendar-drive).

Simple web questions are also answered locally: a short search (DuckDuckGo by default; SearXNG, Brave or Tavily optional), the top pages are read, and the answer comes with sources. Deep research and anything with code or files goes to Claude.

## Tests

```powershell
python -m unittest discover -s tests -t .
```

## Layout

```
harness/        the Python package (run the bridge with `python -m harness.telegram_bridge`)
scripts/        install.ps1, start-orchestrator.ps1, stop-orchestrator.ps1
docs/           DESIGN.md, AUDIT.md, GOOGLE_SETUP.md, local_rules.md
integrations/   openclaw/ (config template + skill), claude/ (hook example), instructions/ (per-agent setup notes)
tests/          unittest suite
orchestrator.py thin CLI shim for harness.orchestrator (the OpenClaw skill calls it by path)
```

Runtime state stays at the repo root: `.env`, `agents.json`, `harness.db` and `.harness/`.

## Files
- `harness/telegram_bridge.py` — async Telegram front end (per-project job queues, live progress, `/cancel`). One `COMMANDS` table drives the dispatcher, `/help` and the Telegram menu, which is re-registered with `setMyCommands` on every start. `/projects` has tap-to-switch buttons, `/switch` matches part of a name, and `/current` shows the active project.
- `harness/engine.py` — project resolution, temp projects and naming, running a turn with fallback.
- `harness/router.py` — `use X` overrides, keyword heuristics, Ollama classifier.
- `harness/workers.py` — streaming workers for Claude Code, Antigravity, Ollama and custom CLI agents.
- `harness/telegram_api.py` — Bot API client, Markdown→HTML, throttled live message.
- `harness/db.py` — SQLite projects and transcripts. `harness/config.py` — settings from `.env`.
- `harness/approvals.py` — Allow/Deny approval requests routed through the bridge.
- `harness/critical_notify.py` — alerts plus the blocking Claude Code `PreToolUse` hook.
- `harness/antigravity_worker.py` — one Antigravity (Gemini) turn in its own process.
- `harness/google_docs.py` — Google Docs and Sheets tools (merged into the Google tool list); `harness/local_docs.py` — the local model's Docs/Sheets forms.
- `harness/google_auth.py` — Google OAuth (PKCE, loopback), token storage; `python -m harness.google_auth login|status|logout`.
- `harness/google_tools.py` — Gmail/Calendar/Drive tools with built-in approvals, rate limit and untrusted-content markers.
- `harness/google_mcp.py` — stdio MCP server exposing those tools to Claude Code and Gemini.
- `harness/local_tools.py` — the local model's tools (files, shell, web) and tool loop.
- `harness/local_forms.py` — the local model's form-filling path for simple email, calendar-block and free/busy requests (the routing gate is `router.local_capable`).
- `harness/orchestrator.py` — command-line entry point; `orchestrator.py` at the root forwards to it.
- `scripts/install.ps1` — Installs Claude Code, OpenClaw, Antigravity Python SDK, and pulls the local router model (`qwen2.5-coder:7b`).

## Setup Steps (older walkthrough, includes OpenClaw)

The current ordered guide is [docs/SETUP.md](docs/SETUP.md); this section is kept for the optional OpenClaw route.

1. **Install prerequisites** (if missing):
   - Node.js 24+ (or 18+)
   - Python 3.10+
   - Ollama 0.17+

2. **Run the setup wrapper** in PowerShell from this folder:
   ```powershell
   .\scripts\install.ps1
   ```
   *(Optional: pass `-UseNativeClaudeInstaller` to use `irm https://claude.ai/install.ps1 | iex` instead of npm.)*

3. **Authenticate Claude Code & Antigravity:**
   ```powershell
   claude
   ```
   Follow the prompts to sign in to Claude Code. For Gemini (Antigravity), set `GEMINI_API_KEY` in `.env`.

4. **Test the local Python router directly:**
   ```powershell
   python orchestrator.py "Explain what this project does" --project "E:\Personal_Projects\your-repo"
   ```
   Force a specific worker if needed:
   ```powershell
   python orchestrator.py "Fix failing tests" --project "E:\Personal_Projects\your-repo" --force claude
   python orchestrator.py "Refactor module" --project "E:\Personal_Projects\your-repo" --force antigravity
   ```

5. **Connect Telegram via OpenClaw (for mobile orchestration):**
   - Create a bot with `@BotFather` on Telegram and copy your bot token.
   - Copy `integrations\openclaw\openclaw.template.json` to `%USERPROFILE%\.openclaw\openclaw.json` (or run `npx openclaw@latest` / `openclaw configure --section channels`) and paste your `botToken`.
   - Start the gateway and verify the skill:
     ```powershell
     openclaw skills list
     openclaw gateway install
     openclaw gateway start
     ```
   - Send "Hello" to your Telegram bot, then approve the pairing code:
     ```powershell
     openclaw pairing approve telegram <PAIRING_CODE>
     ```
   - Message your bot from Telegram, e.g.:
     - `"Use Antigravity to add unit tests in E:\Personal_Projects\my-app"`
     - `"Use Claude Code to fix the failing build in E:\Personal_Projects\my-app"`
     - `"Refactor this function"` (local router picks the worker)

## Permissions, queueing, models, deleting (Telegram)

- **Approvals.** Destructive commands (any `rm -rf` spelling, `git push -f`/`+branch`, `git clean -f`, `rd /s`), secrets/`.env`, and reading or writing anything outside `ALLOWED_UNATTENDED_ROOT` (Read, Grep, Glob, Bash paths, Gemini tools) pause the agent and sends Allow / Deny buttons. No answer in `APPROVAL_TIMEOUT_S` (default 600) means Deny, as does a command too long to show in full, a crashing hook, or the job ending (cancel/interrupt) while you are being asked. Known limit: a shell command can build a path at run time, so Bash path checks are best effort. This covers Claude Code (PreToolUse hook), Gemini (Antigravity hook) and the local model's tools. Without a running bridge (plain CLI) such actions are denied and you get an alert, as before.
- **Messages during a job** are queued and you get buttons: *Interrupt & combine* (stops the job, keeps its partial output as context, runs your new message with the earlier request attached), *Keep queued*, or *Drop it*.
- **Models.** Default is auto routing. `/model <opus|sonnet|haiku|hydrogen|flash-lite|local|claude|antigravity|agent>` pins the active project, `/model auto` unpins. `/setmodel` lists and changes the default model ids used by auto routing. A pinned model is always used; if it hits a usage limit or fails you get a warning and the next safest option runs.
- **Fallbacks.** A usage limit on Claude skips the other Claude models (same account) and goes to Gemini. Tool-using agents that already edited files are only replaced on a limit, and the next agent is told to check the current state first.
- **Deleting.** `/delete [name|id]` (refused while the project has running or queued jobs) asks *Delete / Archive / Cancel*; choosing Delete asks again before wiping the project's saved context in SQLite (or archives it instead, keeping context). Files on disk are never touched.
- **Web.** Claude Code has `WebSearch`/`WebFetch`; the local model has `web_search` and `fetch_url` (public hosts only, redirects re-checked). Gmail, Calendar and Drive tools are optional: see [docs/GOOGLE_SETUP.md](docs/GOOGLE_SETUP.md).
