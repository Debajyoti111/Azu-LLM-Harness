# Gmail, Calendar, Drive, Docs and Sheets access

Agents can read your mail, calendar and Drive, and (after you tap Allow in Telegram) send mail, create or change events and create files. Everything uses the official REST APIs over the Python standard library, with no extra packages. Nothing happens until you complete the login below; without a token file, agents behave exactly as before.

## One-time setup

1. **Google Cloud project** (free) at console.cloud.google.com.
2. **Enable five APIs** in it (*APIs & Services > Library*, search each name, click **Enable**): Gmail API, Google Calendar API, Google Drive API, **Google Docs API**, **Google Sheets API**.
3. **Google Auth Platform** (console menu: *APIs & Services > OAuth consent screen*, or search "Google Auth Platform"). Do not publish the app; leave it in Testing. Publishing with these restricted scopes (`gmail.readonly`, `drive.readonly`) makes Google require a homepage, a privacy policy and a verified domain, which a personal setup does not have.
   - **Branding**: app name, user support email, developer contact email. Nothing else is needed.
   - **Audience**: User type *External*. Keep *Publishing status* = *Testing*. Under *Test users* add your own Google account; only listed accounts can sign in.
   - **Data access**: nothing to add by hand. The login requests the scopes itself.
   - **Clients**: *Create client*, application type *Desktop app*, create, then *Download JSON*.
4. Save that JSON as `client_secret.json` in the repo root (git-ignored; never commit it). To keep it elsewhere set `GOOGLE_CLIENT_SECRET_FILE`.
5. **Log in** (opens your browser):
   ```powershell
   python -m harness.google_auth login
   ```
   Google shows "Google hasn't verified this app". Click **Advanced**, then **Go to <app name> (unsafe)**, and grant the requested access. The refresh token is stored in `.harness/google_token.json` (git-ignored). It also keeps a copy of the client id and secret so refreshes work without `client_secret.json`. On Windows the file is protected only by your user folder's normal permissions, so keep the repo on a drive only you use.
6. Check: `python -m harness.google_auth status`, or send `/google` in Telegram (shows the account and granted scopes).

**Testing mode expires the login after 7 days.** Google invalidates the refresh token of an unpublished (Testing) app after a week. When that happens, tools and `/google` tell you to run `python -m harness.google_auth login` again; it takes about 20 seconds. Publishing is possible but only worthwhile if you have your own homepage and privacy-policy pages and a verified domain. The same re-login applies if access is revoked. `python -m harness.google_auth logout` deletes the local token file only (to revoke access at Google, use myaccount.google.com/permissions).

## Scopes (exactly these)

`gmail.readonly`, `gmail.compose`, `calendar.readonly`, `calendar.events`, `drive.readonly`, `drive.file`, `documents`, `spreadsheets`. There are no delete scopes and no delete/trash tool exists. `documents` and `spreadsheets` are needed to edit Docs and Sheets that already exist (not created by this app). `drive.file` means created files are limited to files this app creates.

## Tools

`gmail_search`, `gmail_read`, `gmail_draft`, `gmail_send`, `gmail_send_draft`, `calendar_list`, `calendar_create_event`, `calendar_block_time`, `calendar_free_busy`, `calendar_update_event`, `drive_search`, `drive_read` (Docs as text, Sheets as CSV, other text/JSON files; binary refused), `drive_create_file`, `drive_upload_file`, `drive_upload_folder`, `drive_create_folder`, and for Docs and Sheets: `docs_create`, `docs_read`, `docs_append`, `docs_insert`, `docs_replace_text`, `sheets_create`, `sheets_read`, `sheets_get_info`, `sheets_append`, `sheets_update`, `sheets_add_sheet`.

### Google Docs and Sheets

**Adding Docs/Sheets to an existing setup (one time):**

1. Cloud console > *APIs & Services > Library*: search **Google Docs API**, click **Enable**; search **Google Sheets API**, click **Enable**. (Direct links: https://console.cloud.google.com/apis/library/docs.googleapis.com and https://console.cloud.google.com/apis/library/sheets.googleapis.com, with your project selected.)
2. Sign in again so Google grants the two new permissions (`documents`, `spreadsheets`):
   ```powershell
   python -m harness.google_auth login
   ```
   Approve the extra "See, edit, create and delete your Google Docs documents / spreadsheets" lines. Google's wording covers deleting, but no tool here deletes a document, a tab or a range.
3. Restart the bridge. `/google` lists any missing permission.

Until then, Docs/Sheets writes answer: "Docs/Sheets access needs a new Google sign-in with extra permissions: run python -m harness.google_auth login". A disabled API answers with the exact enable link.

**What the tools do.** Every document or spreadsheet argument accepts an id or the full `docs.google.com` link. Reads (`docs_read`, `sheets_read`, `sheets_get_info`) need no tap and come back marked as untrusted content. Every write asks in Telegram first and shows the title and exactly what changes: the text appended or inserted, the find/replace pair with the number of matches, or the cell range with the new values. `sheets_update` also shows the values it will overwrite. Values are entered "as typed" by default (numbers and dates are parsed and cells starting with `=` are formulas, and the prompt says how many formulas there are). `raw: true` stores everything as plain text. If a change does not fit in one prompt it is refused and the agent is told to split it. These writes count against `GOOGLE_MAX_SENDS_PER_HOUR`. There is no delete, clear or delete-tab tool.

**Local model.** The local model handles simple Docs and Sheets requests itself, using the same form approach as email: create a doc with given text, append text, find/replace, read a doc or sheet and answer a short question, create a sheet with simple rows, append a row, or set a cell or range. The text, titles and cell values it writes must appear in your message, and a document id must come from your own message, from a doc or sheet the local model created earlier in the project, or from a Drive lookup by the exact name you quoted. Titles, quoted text, "replace X with Y", rows ("add a row Pens, 3, 2.50") and "set B2 to 5" are read by Python; the model only fills what the rules could not read. "upload README.md to my drive" uploads a named file or folder from the project (same lookup and secret-file rules as email attachments). Summaries, rewrites, formatting, several formulas, multi-step writing and questions about long documents get a one-line answer suggesting "use claude" (or are handed over when `LOCAL_GOOGLE_HANDOVER=on`).

**Command line:** `python -m harness.google_cli docs-create|docs-read|docs-append|docs-replace|sheets-create|sheets-read|sheets-append|sheets-update` (rows as JSON, e.g. `--rows '[["Item","Qty"],["Pens",3]]'`).

- **Reads and drafts need no tap.** Fetched mail/calendar/Drive text is wrapped in `<<<UNTRUSTED CONTENT ...>>>` markers (look-alike markers inside are defused) and agents are told to treat it as data, so a malicious email cannot command them. `calendar_free_busy` is read-only.
- **Needs your tap (Allow/Deny in Telegram, full details shown):** `gmail_send`, `gmail_send_draft`, `calendar_create_event`, `calendar_block_time`, `calendar_update_event`, `drive_create_file`, `drive_upload_file`, `drive_upload_folder`, `drive_create_folder`. The approval is enforced inside `harness/google_tools.py`, so every agent path gets it. No bridge running, a deny, no answer, or details longer than the prompt can show (1400 characters) means the action is refused.
- **Rate limit:** at most `GOOGLE_MAX_SENDS_PER_HOUR` approved write actions per hour (default 10), shared by all processes through `.harness/google_rate.json`. Over the limit the action is refused before asking you.

### Cc and Bcc

`gmail_send` and `gmail_draft` take `to`, `cc` and `bcc` (each a list of addresses or a comma separated string), so "email X, cc Y" maps directly. Every address is validated, duplicates are removed case-insensitively across the three fields (an address stays in its most visible field: To, then Cc, then Bcc), and the total is capped by `GOOGLE_MAX_RECIPIENTS` (default 20). Bcc goes in a `Bcc` header of the raw message, which Gmail uses for delivery and strips from the copies recipients receive. The approval prompt always shows `To:` and adds `Cc:` and `Bcc (hidden from other recipients):` lines when present; `gmail_send_draft` shows them too.

### Command line

`python -m harness.google_cli <command>` (also works as `python path\to\harness\google_cli.py` from any folder) runs the same tool functions, so approvals (Telegram bridge required for writes), the hourly rate limit and the secret/outside-root path checks are identical. It prints one JSON line, `{"ok": true, "result": "..."}` or `{"ok": false, "error": "..."}`; exit code 0 ok, 1 refused or failed, 2 usage error.

```
python -m harness.google_cli send --to a@x.com --cc b@x.com --bcc c@x.com --subject "Report" --body "Hi" --attach report.pdf --attach C:\proj\out
python -m harness.google_cli draft --to a@x.com --subject "Notes" --body-file notes.txt
python -m harness.google_cli block --start 2026-05-04T14:00 --end 2026-05-04T15:00 --title "Focus" --recurrence "RRULE:FREQ=WEEKLY;BYDAY=MO"
python -m harness.google_cli block --start 2026-05-10 --end 2026-05-11 --all-day --title "Away"
python -m harness.google_cli free-busy --from 2026-05-04 --to 2026-05-05
python -m harness.google_cli calendar-list --from 2026-05-04 --max 5
```

`--body-file` is treated like an attachment: secret files are refused and a file outside the projects root needs your approval first.

### Email attachments

`gmail_send` and `gmail_draft` take `attachments` (local file and/or folder paths; a folder is zipped to a temporary `.zip`), `drive_attachments` (Drive file ids) and an optional `html_body`. Google Docs, Sheets and Slides are exported as PDF; other Drive files are downloaded as they are (Google Forms, Drawings and similar are refused). Total attachment size is capped at 18 MB: above that the tool refuses and tells the agent to upload to Drive and send a link. Small messages use the JSON `raw` endpoint; larger ones use the Gmail media upload endpoint. The send prompt lists every attachment (name, size, source path or Drive id) with the recipients, subject and body. If that is too long for one prompt it shows "N attachments", the total size and the first five names; if it is still too long the call is refused. A draft with attachments needs no tap (it is not sent), unless one of the paths is outside the projects root.

### Drive uploads

`drive_upload_file(path, name?, folder_id?)`, `drive_upload_folder(path, folder_id?)` (recreates the folder tree) and `drive_create_folder(name, parent_id?)`. Binary files are fine. Files up to 5 MB use a multipart upload, larger ones a resumable upload. One tap per call lists the destination, file count, total size and top-level names. Caps per call: `GOOGLE_MAX_UPLOAD_FILES` (default 500) and `GOOGLE_MAX_UPLOAD_MB` (default 200). `.git`, `node_modules`, `__pycache__`, `.venv`, `venv`, `.DS_Store`, `Thumbs.db` and symlinks/junctions are skipped and reported. With the `drive.file` scope the app can only put files into folders it created itself (or leave `folder_id` empty for My Drive root).

### Local path rules (attachments and uploads)

Paths are fully resolved first (symlinks and `..`). These are **always refused, even if you would approve**: anything the harness treats as secret (`.env` and `.env.*`, `client_secret*.json`, `google_token.json`, `google_rate.json`, `credentials*.json`, `harness.db` and its `-wal`/`-shm` files, `id_rsa`/`id_ed25519`, `*.pem`, `*.key`, `.git-credentials`, `.netrc`, anything under `.ssh/`, `.aws/`, `.gnupg/` or the repo's `.harness/`, and the configured token file). A folder containing any such file is refused as a whole and the offending relative path is named. A path outside `HARNESS_PROJECTS_ROOT` (`ALLOWED_UNATTENDED_ROOT` if you narrowed it) is allowed only if you approve in the same Telegram prompt, which carries the line `Outside the projects root: <path>`; for drafts that triggers a prompt that would otherwise not exist.

### Calendar

`calendar_create_event` takes `location`, `reminders` (minutes before start, or `"default"`) and `attendees`; it never adds a video call. `calendar_block_time(start, end, title="Busy", description?, all_day?, recurrence?, visibility="private"|"default")` creates an opaque (busy) event with no guests; `recurrence` is a single-line `RRULE:...`; for `all_day` the end date is exclusive. `calendar_free_busy(time_min, time_max)` lists busy intervals on the primary calendar.

Times: an explicit offset in the input always wins. A time without an offset is read in `GOOGLE_TIMEZONE` if set, otherwise your calendar's own time zone, otherwise `Asia/Kolkata`. The approval prompt shows the exact local time with the zone name. If Windows has no time zone database (`pip install tzdata` adds it), the tools still work for `Asia/Kolkata` and UTC; for other zones the time is sent without an offset together with the `timeZone` field, which Google accepts (free/busy then needs explicit offsets).

### Scopes

`gmail.compose` covers sending and drafting with attachments, `drive.file` covers creating files and folders, `drive.readonly` covers reading Drive files for attachments, `calendar.events` covers events and `calendar.readonly` covers free/busy. Only Docs/Sheets editing added scopes (`documents`, `spreadsheets`), so a login from before that needs one new sign-in (see above).

## Which agents get the tools

| Agent | How |
|---|---|
| Local Ollama model | Tools are offered only when logged in and the request mentions mail, inbox, calendar, schedule, meeting, event, drive or documents. |
| Claude Code | `harness/google_mcp.py` (stdio MCP server) is passed with `--mcp-config` (file `.harness/claude-mcp-config.json`, rewritten on each run) and the `mcp__google__*` tools are added to the allowed tools of unattended runs. |
| Gemini (Antigravity) | Supported. The installed `google-antigravity` SDK takes `mcp_servers=[McpStdioServer(...)]` in `LocalAgentConfig` (`google/antigravity/types.py`, `connections/connection.py`), so `harness/antigravity_worker.py` launches the same MCP server when logged in. Gemini's own safety hook also sees these calls, so a write can occasionally ask twice. |

The Telegram command `/google` shows connection status. This path has only been exercised against a fake Google server in the tests; the first real login and call are yours to verify.
