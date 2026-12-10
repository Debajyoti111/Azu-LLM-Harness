# LLM Orchestrator

One Telegram chat for all your local agents: **Claude Code**, **Antigravity (Gemini)**, **local Ollama**, and any CLI agent you add in `agents.json`. Each project keeps its own context and folder, jobs stream live progress, and a request with no project gets a temporary project that the local model names for you.

See [DESIGN.md](DESIGN.md) for how it works and [AUDIT.md](AUDIT.md) for the review that led to this design.

## Quick start (Telegram)

1. Copy `.env.example` to `.env` and set `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` (and ideally `TELEGRAM_USER_ID`).
2. `.\start-orchestrator.ps1` (starts Ollama and the bridge; add `-WithOpenClaw` only if OpenClaw uses a different bot).
3. Message the bot: `fix the failing tests in E:\Personal_Projects\my-app`, `use opus review the auth design`, or just `build me a CLI that renames photos by date`. Send `/help` for commands.

## Tests

```powershell
python -m unittest discover -s tests -t .
```

## Files
- `telegram_bridge.py` — async Telegram front end (commands, per-project job queues, live progress, `/cancel`).
- `engine.py` — project resolution, temp projects and naming, running a turn with fallback.
- `router.py` — `use X` overrides, keyword heuristics, Ollama classifier.
- `workers.py` — streaming workers for Claude Code, Antigravity, Ollama and custom CLI agents.
- `telegram_api.py` — Bot API client, Markdown→HTML, throttled live message.
- `db.py` — SQLite projects and transcripts. `config.py` — settings from `.env`.
- `critical_notify.py` — alerts plus the blocking Claude Code `PreToolUse` hook.
- `orchestrator.py` — command-line entry point (also used by the OpenClaw skill).
- `install.ps1` — Installs Claude Code, OpenClaw, Antigravity Python SDK, and pulls the local router model (`qwen2.5-coder:7b`).

## Setup Steps

1. **Install prerequisites** (if missing):
   - Node.js 24+ (or 18+)
   - Python 3.10+
   - Ollama 0.17+

2. **Run the setup wrapper** in PowerShell from this folder:
   ```powershell
   .\install.ps1
   ```
   *(Optional: pass `-UseNativeClaudeInstaller` to use `irm https://claude.ai/install.ps1 | iex` instead of npm.)*

3. **Authenticate Claude Code & Antigravity:**
   ```powershell
   claude
   ```
   Follow the prompts to sign in to Claude Code. Ensure Antigravity (`agy`) is authenticated on your machine.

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
   - Copy `openclaw\openclaw.template.json` to `%USERPROFILE%\.openclaw\openclaw.json` (or run `npx openclaw@latest` / `openclaw configure --section channels`) and paste your `botToken`.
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
