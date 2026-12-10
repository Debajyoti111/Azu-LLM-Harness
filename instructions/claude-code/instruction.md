# Claude Code Setup & Usage Instructions

## 1. Authenticate
Open a **fresh PowerShell window** (to refresh `PATH`) and run:

```powershell
claude
```

Follow the browser login prompt to sign in with your Claude account (Pro/Max/Team/Enterprise or Anthropic Console API).

## 2. Verify Installation
```powershell
claude --version
```
Expected: `2.1.337 (Claude Code)` or newer.

## 3. Test Headless Mode (Used by Orchestrator)
Run a single non-interactive prompt in a project folder:

```powershell
cd "E:\Personal_Projects\your-repo"
claude -p "Summarize this repository" --output-format json
```

For unattended runs from Telegram/OpenClaw:

```powershell
claude -p "Run tests and fix failures" --output-format json --permission-mode dontAsk
```

## 4. Force Claude Code via Orchestrator
```powershell
python "E:\Personal_Projects\LLM Orchestrator\orchestrator.py" "Fix the failing build" --project "E:\Personal_Projects\your-repo" --force claude --unattended
```
