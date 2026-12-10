# Gmail, Calendar and Drive access

Agents can read your mail, calendar and Drive, and (after you tap Allow in Telegram) send mail, create or change events and create files. Everything uses the official REST APIs over the Python standard library, with no extra packages. Nothing happens until you complete the login below; without a token file, agents behave exactly as before.

## One-time setup

1. **Google Cloud project** (free) at console.cloud.google.com.
2. **Enable three APIs** in it: Gmail API, Google Calendar API, Google Drive API.
3. **OAuth consent screen**: user type *External*, add your own Google account as a *Test user*, then **Publish app** (move it to "In production"). A published app stays unverified but works for you, and refresh tokens no longer expire after 7 days as they do in Testing mode.
4. **OAuth client ID** of type *Desktop app*. Download the JSON and save it as `client_secret.json` in the repo root (git-ignored; never commit it). To keep it elsewhere set `GOOGLE_CLIENT_SECRET_FILE`.
5. **Log in** (opens your browser):
   ```powershell
   python -m harness.google_auth login
   ```
   Google shows "Google hasn't verified this app". Click **Advanced**, then **Go to <app name> (unsafe)**, and grant the requested access. The refresh token is stored in `.harness/google_token.json` (git-ignored). It also keeps a copy of the client id and secret so refreshes work without `client_secret.json`. On Windows the file is protected only by your user folder's normal permissions, so keep the repo on a drive only you use.
6. Check: `python -m harness.google_auth status`, or send `/google` in Telegram (shows the account and granted scopes).

If the token expires or access is revoked, tools answer with "run `python -m harness.google_auth login`"; run it again. `python -m harness.google_auth logout` deletes the local token file only (to revoke access at Google, use myaccount.google.com/permissions).

## Scopes (exactly these)

`gmail.readonly`, `gmail.compose`, `calendar.readonly`, `calendar.events`, `drive.readonly`, `drive.file`. There are no delete scopes and no delete/trash tool exists. `drive.file` means created files are limited to files this app creates.

## Tools

`gmail_search`, `gmail_read`, `gmail_draft`, `gmail_send`, `gmail_send_draft`, `calendar_list`, `calendar_create_event`, `calendar_update_event`, `drive_search`, `drive_read` (Docs as text, Sheets as CSV, other text/JSON files; binary refused), `drive_create_file`.

- **Reads and drafts need no tap.** Fetched mail/calendar/Drive text is wrapped in `<<<UNTRUSTED CONTENT ...>>>` markers (look-alike markers inside are defused) and agents are told to treat it as data, so a malicious email cannot command them.
- **Needs your tap (Allow/Deny in Telegram, full details shown):** `gmail_send`, `gmail_send_draft`, `calendar_create_event`, `calendar_update_event`, `drive_create_file`. The approval is enforced inside `harness/google_tools.py`, so every agent path gets it. No bridge running, a deny, no answer, or details longer than the prompt can show (1400 characters) means the action is refused.
- **Rate limit:** at most `GOOGLE_MAX_SENDS_PER_HOUR` approved write actions per hour (default 10), shared by all processes through `.harness/google_rate.json`. Over the limit the action is refused before asking you.

## Which agents get the tools

| Agent | How |
|---|---|
| Local Ollama model | Tools are offered only when logged in and the request mentions mail, inbox, calendar, schedule, meeting, event, drive or documents. |
| Claude Code | `harness/google_mcp.py` (stdio MCP server) is passed with `--mcp-config` (file `.harness/claude-mcp-config.json`, rewritten on each run) and the `mcp__google__*` tools are added to the allowed tools of unattended runs. |
| Gemini (Antigravity) | Supported. The installed `google-antigravity` SDK takes `mcp_servers=[McpStdioServer(...)]` in `LocalAgentConfig` (`google/antigravity/types.py`, `connections/connection.py`), so `harness/antigravity_worker.py` launches the same MCP server when logged in. Gemini's own safety hook also sees these calls, so a write can occasionally ask twice. |

The Telegram command `/google` shows connection status. This path has only been exercised against a fake Google server in the tests; the first real login and call are yours to verify.
