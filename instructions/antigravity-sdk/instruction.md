# Antigravity Python SDK Instructions

## 1. Set API Key & Verify SDK
`LocalAgentConfig` requires a Gemini API key:

```powershell
setx GEMINI_API_KEY "your-gemini-api-key"
```

Open a **fresh PowerShell window** and check:

```powershell
python --version
python -c "import google.antigravity; print('OK')"
```
Expected: Python `3.12.10` and `OK`.

*(If `python` still opens the Windows Store alias, disable **App execution aliases** for `python.exe` in Windows Settings, or call `C:\Users\debaj\AppData\Local\Programs\Python\Python312\python.exe` directly.)*

## 2. Test Antigravity Worker via Orchestrator
```powershell
python "E:\Personal_Projects\LLM Orchestrator\orchestrator.py" "Inspect this project and list improvements" --project "E:\Personal_Projects\your-repo" --force antigravity
```

## 3. Auto-Route Across All 3 LLMs
Omit `--force` to let `qwen2.5-coder:7b` pick between `local`, `claude`, and `antigravity`:

```powershell
python "E:\Personal_Projects\LLM Orchestrator\orchestrator.py" "Add unit tests for the auth module" --project "E:\Personal_Projects\your-repo"
```
