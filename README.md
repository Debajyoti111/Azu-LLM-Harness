# LLM Orchestrator

Route tasks from a small local Ollama model to **Local Ollama**, **Claude Code**, or **Antigravity**.

## Files
- `install.ps1` — Installs Claude Code, OpenClaw, Antigravity Python SDK, and pulls the local router model (`qwen2.5-coder:7b`).
- `orchestrator.py` — Local Ollama router that dispatches tasks to `local`, `claude -p`, or `google.antigravity.Agent`.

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
