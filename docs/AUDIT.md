# Harness audit (December 2026)

Paths below are as of the audit; the modules now live in `harness/` and the scripts in `scripts/`.

Scope: `telegram_bridge.py`, `orchestrator.py`, `db.py`, `local_tools.py`, `critical_notify.py`, the start/stop scripts and the OpenClaw/Claude config, as of commit `07a035d` ("feat(telegram): add thread management commands over SQLite").

Severity: **High** means it breaks the goal (one realtime chat for every agent) or exposes the machine. **Medium** means wrong behaviour in normal use. **Low** is polish.

## Latency and realtime

| # | Sev | Finding | Fix in this branch |
|---|---|---|---|
| L1 | High | The bridge handled one Telegram update at a time and blocked on `run_orchestrator_live` until the agent finished. While Claude worked (minutes), every other message, including `/chats` or a second project, waited. | `telegram_bridge.py` is now asyncio. Commands answer immediately; jobs run in background tasks. |
| L2 | High | No way to stop a job. | `/cancel` (and `/cancel all`) kills the agent's whole process tree. |
| L3 | High | Claude ran with `--output-format json`, so nothing streamed: the only progress was the orchestrator's own `[Router ...]` lines. | `stream-json --verbose --include-partial-messages`: tool calls (`🔧 Bash: npm test`) and the answer text stream into one live message. Ollama and Antigravity stream tokens too. |
| L4 | Medium | Every message spawned a fresh Python process that re-imported everything and called the 7B router (no `keep_alive`, cold loads of several seconds). | In-process engine. Explicit `use …` overrides and clear keywords skip the LLM router entirely; the router has an 8s timeout, `keep_alive: 30m`, and the model is warmed at startup. |
| L5 | Medium | A status edit was sent for every stderr line, with no throttling. Telegram allows about one edit per second per chat, so bursts hit 429 and were silently dropped. | `LiveMessage` edits at most every 1.5s and honours `retry_after`. |
| L6 | Medium | The final answer was an edit of the status message. Edits do not trigger a notification, so you were never pinged when a long job finished. | The live message collapses to a one-line summary and the answer is sent as a new reply, which notifies. |
| L7 | Low | `init_db()` (a full `executescript`) ran on every DB call. | Runs once per process. Added an index on `messages(session_id, id)`. |

## Correctness

| # | Sev | Finding | Fix |
|---|---|---|---|
| C1 | High | `run_orchestrator_live` read all of stderr, then stdout. A child that writes more than the pipe buffer to stdout before closing stderr deadlocks both processes. `proc.wait(timeout=300)` only ran after stderr closed, so the timeout never fired; `subprocess.run` for Claude had no timeout at all. | Both pipes are drained concurrently; a watchdog kills the tree after `JOB_TIMEOUT_S` (default 30 min). |
| C2 | High | If Ollama was down, `route_task` raised and the whole request failed, even for "use sonnet …". | The router degrades to heuristics on any error. |
| C3 | Medium | `format_prompt_with_context` walked history oldest-first and stopped at the char budget, so when trimming it dropped the newest turns and kept the oldest. | Keeps the newest turns. Stored prompt/response caps raised from 2k/4k to 8k/16k chars. |
| C4 | Medium | Claude got the last 12 turns pasted into the prompt every time and lost all of its own tool context between turns. | Each project stores Claude's `session_id` and uses `--resume`; only turns from other agents since Claude's last turn are added. Falls back to pasted context if the resume fails. `/clear` and `/forget` reset it. |
| C5 | Medium | Antigravity ran in-process with `os.chdir`, which is process-wide. Two projects at once would run in each other's folders. | `antigravity_worker.py` runs in its own process with its own working directory. |
| C6 | Medium | HTML formatting chunked at 3,900 chars before escaping, so escaped text could exceed 4,096 and be rejected; chunks could split inside a code block. | Chunker closes and reopens code fences across messages and re-splits any chunk whose HTML is still too long. |
| C7 | Medium | "Reroute?" state (`pending_reroute`, `pending_prompt`, `awaiting_chat_name`) lived in loop locals and was triggered by matching the string "unable to access" in output. | Replaced by automatic provider fallback reported in the live message. |
| C8 | Low | The Telegram offset was in memory, so a restart re-processed the last unconfirmed batch. | Offset persisted in `.harness/telegram_offset`. |

## Security

| # | Sev | Finding | Fix |
|---|---|---|---|
| S1 | High | The "critical action" guard for Claude did not run. `--permission-mode dontAsk --allowedTools …,Bash,…` pre-approves Bash, Write and Edit, and a `PermissionRequest` hook only fires for calls that need approval, so `rm -rf`, `git push --force` etc. ran unchecked. The example hook file was also not in Claude Code's hook format (missing `matcher` and nested `hooks`). | A `PreToolUse` hook (`critical_notify.py --pretooluse`) is installed on every Claude run via `--settings`. PreToolUse runs before every tool call and exit code 2 blocks it ([hooks docs](https://code.claude.com/docs/en/hooks)). The example file is corrected. |
| S2 | High | Agents could read secrets. The default workspace `E:\Personal_Projects` contains this repo's own `.env` (bot token, Gemini key, SMTP password), and nothing stopped `read_file` (local tools) or Claude's `Read`/`cat` from returning it into a chat. | Reads of `.env*` (except `.env.example`), SSH keys, `credentials.json`, `secrets.*`, `.npmrc`, `.pypirc` and `harness.db` are blocked for local tools and Claude. |
| S3 | Medium | The prompt was passed to `claude -p` as a command-line argument. On Windows an npm install launches `claude.cmd`, and arguments to batch files are re-parsed by `cmd.exe`, so a prompt containing `"` and `&` could in principle run extra commands (the "BatBadBut" class). Long contexts could also exceed the 32k command-line limit. | The prompt goes through stdin. Custom agents should use `"stdin": true` too. |
| S4 | Medium | Only the chat id was checked. In a group chat any member could drive the agents. | Optional `TELEGRAM_USER_ID` check as well. |
| S5 | Medium | `send_alert` raised if any channel failed (bad webhook, SMTP down), which crashed the job it was meant to guard. | Each channel is best effort; failures are logged. |
| S6 | Medium | Writes outside `ALLOWED_UNATTENDED_ROOT` were only checked for the local model's tools. | The PreToolUse hook also blocks Claude writes outside the root. |
| S7 | Low | Local tool loop: text from `fetch_url` could instruct the 7B model to call `write_file`. | Tool results are labelled as data in the system prompt; write tools are still only attached when the prompt asks for an edit. (Residual risk: a 7B model can still be steered. Keep the local model read-only if that matters.) |

## Reliability and operations

| # | Sev | Finding | Fix |
|---|---|---|---|
| R1 | High | `start-orchestrator.ps1` started the OpenClaw gateway and the bridge. If both use the same bot token, Telegram returns 409 Conflict to one of them and messages are lost at random. | OpenClaw is now opt-in (`-WithOpenClaw`) and the bridge logs a clear message on 409. Other local agents (Codex, Aider, OpenClaw's CLI) plug in through `agents.json` instead of a second bot. |
| R2 | Medium | Killing a job killed only the direct child; Claude's Bash children (dev servers, test runners) kept running. | Process-tree kill (`taskkill /T /F` on Windows, process groups elsewhere). |
| R3 | Medium | No tests beyond `test_db.py`, and `test_hooks.py` needs the Antigravity SDK. | `tests/`: 22 tests covering migration, context trimming, routing, stream-json parsing, Telegram formatting, the PreToolUse hook, project resolution, cancel, Claude resume and fallback with a fake `claude`, and an end-to-end bridge run against a fake Bot API. |

## Not changed (worth deciding later)

- `dontAsk` plus a broad `--allowedTools` is still the unattended policy. A stricter option is Claude Code's `--permission-mode auto` (a classifier reviews each action) with `--permission-prompts none`; it needs Claude Code v2.1.259+.
- Temporary projects are kept until you delete them. Set `TEMP_PROJECT_TTL_DAYS` to prune idle ones and their `_harness_tmp` folders.
- Antigravity SDK calls are unchanged; I could not run them here, so `antigravity_worker.py` keeps the same API usage as before.
