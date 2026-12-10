# OpenClaw & Telegram Setup Instructions

## 1. Create Your Telegram Bot
1. Open Telegram and message `@BotFather`.
2. Send `/newbot`, choose a name and username, and copy the **Bot Token**.

## 2. Configure OpenClaw
Copy the template config to `%USERPROFILE%\.openclaw\openclaw.json`:

```powershell
New-Item -ItemType Directory -Path "$env:USERPROFILE\.openclaw" -Force | Out-Null
Copy-Item "E:\Personal_Projects\LLM Orchestrator\integrations\openclaw\openclaw.template.json" "$env:USERPROFILE\.openclaw\openclaw.json"
```

Edit `%USERPROFILE%\.openclaw\openclaw.json` and replace `REPLACE_WITH_BOTFATHER_TOKEN` with your `@BotFather` token.

*(Alternative interactive setup: run `openclaw configure --section channels`.)*

## 3. Verify Skill & Start Gateway
```powershell
openclaw skills list
openclaw gateway install
openclaw gateway start
```
Confirm `llm-orchestrator` appears in `openclaw skills list`.

## 4. Pair Your Telegram Account (Security)
1. Send `"Hello"` to your new bot in Telegram.
2. The bot replies with a pairing code.
3. Approve it in PowerShell:

```powershell
openclaw pairing approve telegram <PAIRING_CODE>
```

## 5. Orchestrate from Telegram
Send messages like:
- `"Use Antigravity to add unit tests in E:\Personal_Projects\my-app"`
- `"Use Claude Code to fix the failing build in E:\Personal_Projects\my-app"`
- `"Summarize E:\Personal_Projects\my-app"` (auto-routed by `qwen2.5-coder:7b`)
