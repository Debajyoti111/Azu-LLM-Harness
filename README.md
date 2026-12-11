# LLM Orchestrator

> **Status: prototype.** This is an experiment: can one Telegram bot be the single front door for several local AI agents on your own machine? Expect rough edges. It targets Windows and PowerShell.

One Telegram chat drives **Claude Code**, **Antigravity (Gemini)**, a **local Ollama model**, and any CLI agent you add in `agents.json`. A small router picks the agent for each message, or you pin one yourself (`use claude`, `use opus`, `/model local`).

## What it does

- **Projects.** Each project has its own folder and saved context. `/create <name>` makes one, `/projects` and `/switch` move between them.
- **Live progress.** Jobs stream progress into a Telegram message that updates as they run. `/cancel` stops a job. Messages sent during a job are queued, with buttons to interrupt and combine, keep queued, or drop.
- **Temporary projects.** A request with no project gets a temporary project, named by the local model.
- **Approvals in Telegram.** Risky actions (destructive commands, secrets and `.env`, anything outside the allowed root) pause the agent and show Allow / Deny buttons. No answer means Deny.
- **Fallbacks.** If a pinned or chosen model fails or hits a usage limit, you get a warning and the next safest option runs.
- **Google (optional).** Gmail, Calendar, Drive, Docs and Sheets, after a one-time login. Sending mail, uploading, and creating or changing events or files always ask you in Telegram first. There is no delete tool. The local model handles the simple actions itself.
- **Local web search.** Simple web questions are answered by the local model from a short search (DuckDuckGo by default) with sources. Deep research and anything with code or files goes to Claude.

## Setup (Windows)

This is the short path. The full ordered guide, with every variable and troubleshooting, is [docs/SETUP.md](docs/SETUP.md).

### 1. Prerequisites

- Windows 10 or 11 with PowerShell
- Python 3.10 or newer (3.12 is what it was built and tested with)
- Node.js (Claude Code is installed through npm)
- [Ollama](https://ollama.com/download) for the local router and offline model
- git
- A Claude account, for Claude Code
- Optional: a Gemini API key, for Antigravity (Gemini)
- A Telegram account

If you have `winget`, `scripts\install.ps1` installs missing Node.js, Python 3.12 and Ollama for you (see step 2).

### 2. Clone and install

```powershell
git clone <repo-url> "LLM Orchestrator"
cd "LLM Orchestrator"
.\scripts\install.ps1
```

`install.ps1` installs Claude Code (`npm install -g @anthropic-ai/claude-code`), OpenClaw, and the `google-antigravity` Python package, and pulls the default local model `qwen2.5-coder:7b`. Open a new PowerShell window afterwards so PATH changes take effect.

Notes:

- There is no requirements file. The harness itself uses only the Python standard library. The only pip package is `google-antigravity`, which the script installs into your Python.
- The install script does not create a virtual environment, and `scripts\start-orchestrator.ps1` runs `python` from `%LOCALAPPDATA%\Programs\Python\Python312` if it exists, otherwise `python` from PATH. If you want a venv, make sure it is the Python the start script ends up using, and that `google-antigravity` is installed in it.
- OpenClaw is optional. You do not need it for the Telegram bridge.
- To use Claude Code, sign in once: run `claude` and follow the prompts.

### 3. Create the Telegram bot

1. In Telegram, open **@BotFather**, send `/newbot`, and copy the token it gives you.
2. Send any message to your new bot.
3. Get your ids. Open `https://api.telegram.org/bot<your-bot-token>/getUpdates` in a browser and read `message.chat.id` (chat id) and `message.from.id` (user id). Or message @userinfobot for your user id. In a private chat the chat id equals your user id.

Only one process may poll a bot token. Do not point another tool (such as OpenClaw) at the same bot.

### 4. Configure `.env`

```powershell
Copy-Item .env.example .env
notepad .env
```

Set at least:

| Variable | Meaning |
|---|---|
| `TELEGRAM_BOT_TOKEN` | Token from BotFather. Required. |
| `TELEGRAM_CHAT_ID` | The only chat the bot answers. Required. |
| `TELEGRAM_USER_ID` | Also require messages from this user. Recommended, especially in groups. |
| `GEMINI_API_KEY` | Needed for Gemini (Antigravity). Without a real key, Gemini turns fail and the router falls back. |
| `HARNESS_PROJECTS_ROOT` | Your projects folder. Uncomment it in `.env` and set your own path. |

`HARNESS_PROJECTS_ROOT` is where `/create <name>` makes `<root>\<name>`, where temporary projects go (`<root>\_harness_tmp`), and where agents may work without asking. The default is `E:\Personal_Projects`, which is the author's folder, so change it. Set `ALLOWED_UNATTENDED_ROOT` only if you want a narrower or different unattended root.

Other settings (timeouts, parallel jobs, alerts, Google limits, web search providers) are listed in `.env.example` and explained in [docs/SETUP.md](docs/SETUP.md).

### 5. Optional: extra agents

```powershell
Copy-Item agents.example.json agents.json
```

Each entry has `description`, `cmd` (a list), `stdin` (prefer `true`), and optional `timeout` and `enabled`. The examples (`codex`, `aider`) ship with `"enabled": false`. Check each tool's `--help` for your installed version, then set `enabled` to `true`. In a message, say `use <name>` to pick one.

### 6. Start

```powershell
.\scripts\start-orchestrator.ps1
```

This starts Ollama if it is not running, then runs the Telegram bridge in the foreground with live logs. Press Ctrl+C to stop. To stop everything, including Ollama:

```powershell
.\scripts\stop-orchestrator.ps1
```

Add `-WithOpenClaw` to the start script only if OpenClaw uses a different bot.

### 7. First messages

In your Telegram chat with the bot:

- `/help` lists all commands.
- `/projects` shows your projects, `/current` shows the active one, `/models` and `/agents` show the setup.
- Then try a request, for example `fix the failing tests in <your projects root>\my-app`, `use opus review the auth design`, or `build me a CLI that renames photos by date`.

You can also run it without Telegram:

```powershell
python orchestrator.py "Explain what this project does" --project "<your projects root>\my-app"
```

### 8. Optional: Google

Create a Google Cloud project, enable the Gmail, Calendar, Drive, Docs and Sheets APIs, create a Desktop OAuth client, and save its JSON as `client_secret.json` in the repo root. Then:

```powershell
python -m harness.google_auth login
python -m harness.google_auth status
```

Full steps are in [docs/GOOGLE_SETUP.md](docs/GOOGLE_SETUP.md). In Google's Testing mode the login expires after 7 days; run `login` again. Send `/google` in Telegram to check the status.

### 9. Run the tests

```powershell
python -m unittest discover -s tests -t .
```

## Design and docs

- [docs/DESIGN.md](docs/DESIGN.md): how it works.
- [docs/AUDIT.md](docs/AUDIT.md): the review that led to this design.
- [docs/SETUP.md](docs/SETUP.md): the full ordered setup, variables and troubleshooting.
- [docs/GOOGLE_SETUP.md](docs/GOOGLE_SETUP.md): Google Cloud and OAuth setup.
- [docs/local_rules.md](docs/local_rules.md): the rules given to the local model.

## Code layout

- `orchestrator.py`: thin command-line entry point that forwards to `harness/orchestrator.py`.
- `harness/`: the Python package. Telegram bridge (`telegram_bridge.py`, `telegram_api.py`), routing and workers (`router.py`, `engine.py`, `workers.py`, `antigravity_worker.py`), storage and settings (`db.py`, `config.py`), approvals and alerts (`approvals.py`, `critical_notify.py`), and the Google and local-model tooling (`google_*.py`, `local_*.py`, `web_search.py`).
- `integrations/`: OpenClaw config template and skill, a Claude Code hook example, and per-agent setup notes.
- `scripts/`: `install.ps1`, `start-orchestrator.ps1`, `stop-orchestrator.ps1`.
- `tests/`: the `unittest` suite.

Runtime state stays in the repo root: `.env`, `agents.json`, `harness.db` and `.harness/`.

## Security

Secrets live in `.env`, `client_secret*.json` and `google_token.json` (the Google token is stored under `.harness/` by default). They are all gitignored, along with `agents.json`, `*.db` and `.harness/`. Never commit them. If one leaks, revoke it (BotFather `/revoke`, Google Cloud console, the Gemini key page) rather than only deleting the commit. The bridge only acts on messages from `TELEGRAM_CHAT_ID`, and from `TELEGRAM_USER_ID` when set.
