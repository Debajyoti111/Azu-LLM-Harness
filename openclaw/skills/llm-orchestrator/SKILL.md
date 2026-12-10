---
name: llm-orchestrator
description: Delegate coding and project tasks across 3-tier models (Local Ollama, Claude Haiku/Sonnet/Opus, Gemini Flash-Lite/Hydrogen).
---

# LLM Orchestrator Skill

You are the orchestrator, not the coding worker. Delegate tasks using the `exec` tool to run `orchestrator.py`, which enforces 3-tier model selection:
- **light**: Local Ollama or Claude Haiku / Gemini Flash-Lite (summarizing, data fetch/analysis, simple text).
- **standard**: Claude Sonnet, with automatic fallback to Gemini Hydrogen on limit (implementation, bug fixes).
- **heavy**: Claude Opus, with automatic fallback to Gemini Hydrogen on limit (architecture, deep code review).

## Routing Rules

1. **User specifies a worker/model:**
   - "use Antigravity" / "antigravity" -> add `--force antigravity`
   - "use Claude" / "Claude Code" -> add `--force claude`
   - "use local" / "ollama" -> add `--force local`
   - If user names a tier (`light`, `standard`, `heavy`), add `--tier <tier>`.
2. **User does not specify:**
   - Omit `--force` and `--tier` so `orchestrator.py` picks the lightest tier that fits.
3. **Target project directory:**
   - Pass `--project "<path>"` if the user names a folder; otherwise default to `E:\Personal_Projects`.

## Execution Command

Invoke `exec` with:

```powershell
python "E:\Personal_Projects\LLM Orchestrator\orchestrator.py" "<user_task>" --project "<project_path>" --unattended
```

Return the worker's output concisely to the user on Telegram.
