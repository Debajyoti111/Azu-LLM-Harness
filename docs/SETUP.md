# Setup guide (fresh machine)

Follow the steps in order. All commands are PowerShell, run from the repo root unless stated.

## 1. What you get, and requirements

You get one Telegram chat that drives Claude Code, Antigravity (Gemini), a local Ollama model and any extra CLI agents you register. Each project keeps its own folder and context, jobs stream live progress, and risky actions pause for an Allow/Deny tap. Optionally the agents can read Gmail, Calendar and Drive.

Requirements:

- Windows 10 or 11 with PowerShell
- Python 3.10+ (3.12 is what this was built and tested with)
- Node.js (needed for Claude Code and OpenClaw, both installed through npm)
- Ollama (local router and offline model)
- git

Accounts and keys:

- A Claude account for Claude Code login
- A Gemini API key for Antigravity (`GEMINI_API_KEY`)
- A Telegram bot (token from @BotFather)

`scripts\install.ps1` installs Node.js, Python 3.12 and Ollama with `winget` if they are missing. If you do not have winget, install them yourself first (Node.js from nodejs.org, Python from python.org, Ollama from ollama.com/download).

## 2. Clone and install

```powershell
git clone <repo-url> "LLM Orchestrator"
cd "LLM Orchestrator"
.\scripts\install.ps1
```

Parameters (all optional):

- `-LocalModel <name>` model to pull and set as the OpenClaw default (default `qwen2.5-coder:7b`)
- `-SkipOllamaPull` do not pull the model
- `-UseNativeClaudeInstaller` install Claude Code with `irm https://claude.ai/install.ps1 | iex` instead of npm

What it does:

1. Installs Node.js, Python 3.12 and Ollama via winget if missing.
2. Installs Claude Code (`npm install -g @anthropic-ai/claude-code`) unless `claude` is already on PATH.
3. Installs OpenClaw (`npm install -g openclaw@latest`) unless already present.
4. Runs `python -m pip install --upgrade google-antigravity`.
5. Copies the OpenClaw skill to `%USERPROFILE%\.openclaw\workspace\skills\llm-orchestrator\SKILL.md`.
6. Sets the user-level environment variable `OLLAMA_API_KEY=ollama-local`, writes OpenClaw config (Ollama provider, base URL, default model `ollama/<LocalModel>`), and pulls the model.

Global changes to know about: two npm global packages (Claude Code, OpenClaw), the pip package `google-antigravity` in your Python, files under `%USERPROFILE%\.openclaw`, OpenClaw's own config, and the user environment variable `OLLAMA_API_KEY`. The script does not create a virtual environment and does not install anything else with pip (the harness itself uses only the standard library).

Open a new PowerShell window afterwards so new PATH entries and `OLLAMA_API_KEY` are visible.

## 3. Create the Telegram bot

1. In Telegram, open @BotFather, send `/newbot`, follow the prompts, and copy the token (looks like `123456:ABC...`). This is `<your-bot-token>`.
2. Send any message to your new bot.
3. Find your ids. Either open this URL in a browser (replace the token):

   ```
   https://api.telegram.org/bot<your-bot-token>/getUpdates
   ```

   and read `message.chat.id` (the chat id) and `message.from.id` (your user id), or message @userinfobot to get your user id. In a private chat the chat id equals your user id. For a group, the chat id is negative.

Only one process may poll a bot token. If two do, Telegram returns 409 Conflict and messages are lost. Do not point OpenClaw's Telegram channel at the same bot (use a second bot for OpenClaw, or do not run it).

## 4. Configure `.env`

```powershell
Copy-Item .env.example .env
notepad .env
```

`.env` is read by `harness\config.py` at startup; variables already set in the real environment win over `.env`. Lines starting with `#` are ignored.

| Variable | Default | Required | Meaning |
|---|---|---|---|
| `TELEGRAM_BOT_TOKEN` | none | yes | Bot token from @BotFather. |
| `TELEGRAM_CHAT_ID` | none | yes | The only chat the bot answers. |
| `TELEGRAM_USER_ID` | empty | recommended | If set, messages must also come from this user id (matters in group chats). |
| `GEMINI_API_KEY` | placeholder | yes for Gemini | Read by the Antigravity SDK. Without a real key Gemini turns fail and the router falls back. |
| `LOCAL_ROUTER_MODEL` | `qwen2.5-coder:7b` | no | Ollama model used for routing, project naming and offline answers. |
| `OLLAMA_URL` | `http://localhost:11434/api/chat` | no | Ollama chat endpoint. |
| `ROUTER_TIMEOUT_S` | `8` | no | Seconds the router waits for Ollama before falling back to keyword rules. |
| `LOCAL_MAX_TOKENS` | `400` | no | Cap on the local model's answer length. It replies in 2-3 sentences, or says it can't and the task is handed to Claude, then Gemini, automatically. |
| `LOCAL_GOOGLE_HANDOVER` | `off` | no | `on` lets the local model hand Google requests it can't do to Claude, then Gemini. Off: it answers in one line and suggests "use claude". |
| `HARNESS_PROJECTS_ROOT` | `E:\Personal_Projects` | set it | Your projects folder. `/create <name>` makes `<root>\<name>`, temp projects go under `<root>\_harness_tmp`, and agents may work under it without asking. The line is commented out in `.env.example`: uncomment it and change it to your own folder (the default is the author's path). |
| `ALLOWED_UNATTENDED_ROOT` | `HARNESS_PROJECTS_ROOT` | no | Optional narrower (or different) root where agents may work without approval. Leave empty unless you want that. Reads, writes and shell paths outside it ask you first. |
| `SCRATCH_ROOT` | `<projects root>\_harness_tmp` | no | Folder for temporary projects. |
| `TEMP_PROJECT_TTL_DAYS` | `0` | no | Delete temporary projects idle this many days (checked at bridge start). `0` = never. |
| `JOB_TIMEOUT_S` | `1800` | no | Per-job time limit. |
| `MAX_PARALLEL_JOBS` | `3` | no | Jobs running at once (across projects). |
| `LIVE_EDIT_INTERVAL_S` | `1.5` | no | How often the live progress message is edited. |
| `APPROVAL_TIMEOUT_S` | `600` | no | Seconds to wait for your Allow/Deny tap before the action is denied. |
| `ALERT_WEBHOOK_URL` | empty | no | Critical-only alerts: POST JSON here. |
| `ALERT_EMAIL_TO`, `SMTP_HOST`, `SMTP_PORT` (default `587`), `SMTP_USER`, `SMTP_PASS` | empty | no | Critical-only alerts by email. The hook code also reads `SMTP_FROM` (defaults to `ALERT_EMAIL_TO`); it is not in `.env.example`. Alerts also go to Telegram using the bot settings above. |
| `GOOGLE_CLIENT_SECRET_FILE` | `client_secret.json` (repo root) | no | Path to the Google OAuth client JSON. See step 8. |
| `GOOGLE_MAX_SENDS_PER_HOUR` | `10` | no | Cap on approved Google write actions per hour. |
| `GOOGLE_TIMEZONE` | calendar's zone, else `Asia/Kolkata` | no | Zone for calendar times given without an offset. |
| `GOOGLE_MAX_UPLOAD_FILES` | `500` | no | Max files per email-attachment folder or Drive upload call. |
| `GOOGLE_MAX_UPLOAD_MB` | `200` | no | Max total size per Drive upload call (email attachments are capped at 18 MB). |

Other variables the code reads but `.env.example` does not list: `GEMINI_LIGHT_MODEL` (default `gemini-3.5-flash-lite`), `GEMINI_HYDROGEN_MODEL` (default `gemini-4-hydrogen`), `DEFAULT_PROJECT_DIR` (default: the projects root), `AGENTS_FILE` (default `agents.json` in the repo root), `CLAUDE_ALLOWED_TOOLS` (default `Read,Glob,Grep,Bash,Edit,Write,WebSearch,WebFetch`), `GOOGLE_TOKEN_FILE` (default `.harness\google_token.json`). Leave them alone unless you know you need them.

## 5. Optional: extra agents (`agents.json`)

```powershell
Copy-Item agents.example.json agents.json
```

Edit it: each entry has `description`, `cmd` (a list), `stdin` (prefer `true`, so the prompt is piped in rather than put on the command line), optional `timeout` (seconds) and `enabled`. The examples (`codex`, `aider`) ship with `"enabled": false`; check each tool's `--help` for your installed version, then set `enabled` to `true`. In a message, say `use <name>` to pick one. `agents.json` is git-ignored.

## 6. Authenticate the agents and pull the model

```powershell
claude
```

Sign in when prompted, then exit. Gemini: put `GEMINI_API_KEY` in `.env` (step 4); the bridge passes it to the Antigravity worker through its environment. Check the SDK imports:

```powershell
python -c "import google.antigravity; print('OK')"
```

Pull the local model (skip if `install.ps1` already did):

```powershell
ollama pull qwen2.5-coder:7b
```

If you changed `LOCAL_ROUTER_MODEL`, pull that model instead.

## 7. Run

```powershell
.\scripts\start-orchestrator.ps1
```

This starts Ollama if it is not already answering on port 11434, then runs the Telegram bridge in the foreground with live logs. Ctrl+C stops the bridge. It first stops any other running bridge process so the log is attached to this one. You should see a line like `Harness listening (chat ..., workspace ..., max 3 parallel jobs)`.

`-WithOpenClaw` also starts the OpenClaw gateway on port 18789. Only use it if OpenClaw uses a different Telegram bot than the harness (see step 3).

To stop everything (bridge, OpenClaw gateway if running, and Ollama):

```powershell
.\scripts\stop-orchestrator.ps1
```

First-run checks, in your Telegram chat with the bot:

- `/help` lists all commands. The bot's menu button (☰ / `/` next to the message box) shows the same list: the bridge registers it with Telegram on every start, replacing any list set earlier in BotFather or by OpenClaw, so do not edit the command list in BotFather.
- `/projects` shows one button per project (✅ active, ⏳ running, 🕓 temporary); tap one to switch. `/projects all` includes archived ones. `/switch <name>` accepts an id, a name, or a unique part of a name, and offers buttons when several match. `/current` (or `/where`) shows the active project, its folder, pinned model and jobs. `/use` still works as an alias of `/switch`.
- `/google` shows whether Google is connected (it will say not logged in until step 8).
- `/models` shows the model setup and `/agents` lists the registered agents.

Then send a request, for example `fix the failing tests in <your projects root>\my-app` or `build me a CLI that renames photos by date`.

Command-line use (no Telegram), useful for testing:

```powershell
python orchestrator.py "Explain what this project does" --project "<your projects root>\my-app"
```

Options: `--force <local|claude|antigravity|agent name>`, `--tier <light|standard|heavy>`, `--claude-model`, `--gemini-model`, `--session <id or name>`, `--unattended`, `--new`.

### How it behaves

- Approvals: risky actions (destructive commands, secrets/`.env`, anything outside the unattended root) pause and send Allow / Deny buttons. No answer within `APPROVAL_TIMEOUT_S` means Deny.
- Messages sent while a job runs are queued, with buttons: interrupt and combine, keep queued, or drop it.
- `/model <opus|sonnet|haiku|hydrogen|flash-lite|local|claude|antigravity|agent>` pins the active project to a model; `/model auto` unpins. A pinned model is always used; if it fails or hits a limit you get a warning and the next safest option runs.
- `/setmodel` lists the default model ids used by auto routing; `/setmodel <light|standard|heavy|gemini-light|gemini|local> <model id>` changes one, and `reset` restores it.
- `/delete [name|id]` asks Delete / Archive / Cancel, and Delete asks again before wiping the project's saved context. Files on disk are never touched.

Access control: the bridge only acts on messages from `TELEGRAM_CHAT_ID`, and also only from `TELEGRAM_USER_ID` when that is set (checked in `harness/telegram_bridge.py`). Set the user id, especially in a group.

## 8. Optional: Google (Gmail, Calendar, Drive, Docs, Sheets)

Summary (full steps and screens in [GOOGLE_SETUP.md](GOOGLE_SETUP.md)):

1. Create a Google Cloud project and enable five APIs (*APIs & Services > Library*): Gmail API, Google Calendar API, Google Drive API, Google Docs API, Google Sheets API.
2. Configure the consent screen: External, publishing status Testing, add your own account as a test user.
3. Create an OAuth client of type Desktop app and save the JSON as `client_secret.json` in the repo root.
4. Log in (opens your browser; click through "Google hasn't verified this app"):

   ```powershell
   python -m harness.google_auth login
   python -m harness.google_auth status
   ```

In Testing mode Google expires the login after 7 days; run the login command again when tools or `/google` tell you to.

**Already signed in before Docs/Sheets were added?** Enable the Google Docs API and Google Sheets API (step 1), run `python -m harness.google_auth login` once more to grant the two new permissions, and restart the bridge. Details in [GOOGLE_SETUP.md](GOOGLE_SETUP.md#google-docs-and-sheets).

**Docs and Sheets.** Agents can create docs and sheets, append, insert and find/replace text, append rows and set cells. Each write needs your Allow tap, and the prompt shows exactly what changes, including old cell values. Reads need no tap. The local model does the simple ones itself; it can only write text and values you typed. There is no delete tool.

**What the local model (Ollama) does itself once Google is connected.** Email sends and drafts, calendar time blocks, free/busy checks, simple Docs/Sheets writes, uploading a named file or folder to Drive, and plain mail/calendar/Drive reads. Python reads the request first (`harness/email_parse.py`): addresses and whether they are To/Cc/Bcc, "me"/"myself"/"my email" (your signed-in Gmail address), "subject: ..." or a quoted subject, the text ("body: ...", "saying ...", "that ...", "telling her ..."), and file names to attach. The model is only asked to write a missing subject or a short text from your words ("about lunch tomorrow"), with a retry; if its JSON is still unusable, a plain subject made from your words is used, so a weak model never makes the request fail. Times like "tomorrow 3pm for 1 hour" or "2-4pm Friday" are resolved in `GOOGLE_TIMEZONE` (default Asia/Kolkata). Every write still asks you in Telegram first.

If something is missing (recipient, text, a clear time) it asks one short question and keeps the unfinished email; your next message completes it ("bob@x.com", "to bob@x.com", "also cc carol@y.com", "also attach notes.txt", "subject: Lunch", "send it"). "Send the same email again" re-reads the last email request you typed in the project. Attachments: name the file or folder (`README.md`, `docs folder`, a full path, or a Drive link). It is looked up in the project folder, then the projects root; several matches get a question listing them, no match gets "I couldn't find X", secret files (`.env`, keys, tokens) are refused, and a path outside the allowed root asks for approval. Folders are zipped.

The local model does not hand Google requests to Claude by itself. A request that needs judgment ("pick any readme", summaries, multi-step plans, event updates, invites) gets a one-line answer that says what it needs and suggests starting the message with "use claude". Set `LOCAL_GOOGLE_HANDOVER=on` in `.env` to hand those to Claude/Gemini automatically again (also for projects pinned to local). Non-Google requests still hand over as before; a local model failure never shows exception names. Without a Google login every Google request gets the sign-in line. Only addresses you typed (in this message or earlier messages of the project) or your own signed-in address can be used; an address that only appears in an agent's reply, such as inside an email it read, is never used. The free-form local tool loop only has read-only Google tools: every Google write goes through these forms.

**Email from the shell.** `python -m harness.google_cli send|draft|block|free-busy|calendar-list|docs-create|docs-read|docs-append|docs-replace|sheets-create|sheets-read|sheets-append|sheets-update` runs the same tools (JSON output; writes still need the Telegram tap, so the bridge must be running). `GOOGLE_MAX_RECIPIENTS` (default 20) caps To + Cc + Bcc per email.

**Web search (local model).** Simple web questions ("latest Python version", "weather in Pune today", "who is the CEO of X") are answered by the local model: it writes a short search query (emails, tokens and local paths are removed; your history is never sent), Python searches and reads the top 2-3 public pages, and the model answers in 2-4 sentences with the source URLs, using only those pages. Default provider is DuckDuckGo's HTML results (no key). Optional: `WEB_SEARCH_PROVIDER` = `duckduckgo`, `searxng` (`SEARXNG_URL`), `brave` (`BRAVE_API_KEY`) or `tavily` (`TAVILY_API_KEY`); configured providers are tried in turn when one fails, at most 3 searches per message. No results, a failed search, deep research, comparisons, or anything involving code, files or Google goes to Claude.

## 9. Verify the install

```powershell
python -m unittest discover -s tests -t .
```

## 10. Updating

```powershell
git pull
.\scripts\stop-orchestrator.ps1
.\scripts\start-orchestrator.ps1
```

A running bridge keeps the old code loaded (and the old hook script path), so always restart it after pulling or moving the repo. `stop-orchestrator.ps1` also stops Ollama; the start script brings it back.

## 11. Troubleshooting

- **409 Conflict in the bridge log**: another process is polling the same bot token (often the OpenClaw gateway, or a second bridge). Stop it, or give OpenClaw its own bot.
- **`Error: TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set in .env`**: `.env` is missing, in the wrong folder (it must be in the repo root), or those two values are empty.
- **Agents are blocked or "denied" on every action**: either no bridge is running (approvals need it; plain CLI runs deny risky actions and send an alert), or the path is outside `HARNESS_PROJECTS_ROOT` / `ALLOWED_UNATTENDED_ROOT`. Fix the root in `.env` and restart the bridge.
- **Everything is blocked after moving or updating the repo**: the running bridge still points at the old hook script path. Stop and start it (step 10).
- **Ollama not running**: the router falls back to keyword rules and local-model answers fail. Start Ollama, or just run `.\scripts\start-orchestrator.ps1`, which starts it.
- **Google "Not logged in" or `invalid_grant`**: access expired or was revoked. Re-run `python -m harness.google_auth login`.
- **"Google hasn't verified this app"**: expected for your own unpublished client. Click Advanced, then Go to the app (unsafe).
- **Google stops working after about a week**: Testing-mode logins expire after 7 days. Log in again.
- **`python` opens the Microsoft Store**: turn off the `python.exe` App execution alias in Windows Settings, or install Python from python.org.

## 12. What stays local (never commit)

All of these are git-ignored (checked against `.gitignore`):

| Path | Contains |
|---|---|
| `.env` (and `.env.*` except `.env.example`) | Bot token, API keys, SMTP password |
| `client_secret*.json` | Google OAuth client secret |
| `.harness/` | Telegram offset, generated Claude hook and MCP settings, Google token and rate file |
| `*.db`, `*.db-wal`, `*.db-shm` (`harness.db`) | Projects and conversation history |
| `agents.json` | Your agent registry (may hold machine paths) |
| `google_token.json`, `session_history.json`, `integrations/openclaw/openclaw.json` | Legacy or local OpenClaw/Google state |

If you ever commit a secret by mistake, revoke it (BotFather `/revoke`, Google Cloud console, Gemini key page) rather than just deleting the commit.
