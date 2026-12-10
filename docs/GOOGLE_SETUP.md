# Gmail, Calendar and Drive access (not built yet)

What the harness needs from you before this can be implemented:

1. **A Google Cloud project** (free) at console.cloud.google.com.
2. **Enable three APIs** in it: Gmail API, Google Calendar API, Google Drive API.
3. **OAuth consent screen**: type *External*, add your own Google account as a *Test user* (no Google review needed for personal use; in Testing mode refresh tokens expire after 7 days, so publish the app to "In production" to avoid re-login, it stays unverified but works for you).
4. **OAuth client ID** of type *Desktop app*. Download `client_secret.json` into this folder (it is git-ignored, never commit it).
5. **Decide scopes.** Recommended starting point is read-only:
   - `https://www.googleapis.com/auth/gmail.readonly`
   - `https://www.googleapis.com/auth/calendar.readonly`
   - `https://www.googleapis.com/auth/drive.readonly`
   Optional write scopes (each action would ask you in Telegram first): `gmail.send` or `gmail.compose`, `calendar.events`, `drive.file`.
6. **One-time login** on this PC (a browser window opens); the refresh token is stored in `.harness/google_token.json`.

Design once those exist: a small `harness/google_tools.py` using the REST APIs over stdlib `urllib` (no extra dependencies) exposing `gmail_search/gmail_read`, `calendar_list`, `drive_search/drive_read` to the local model, and the same functions behind a local MCP-style helper for Claude Code and Gemini. Any send/create/delete action goes through the Telegram Allow/Deny approval.
