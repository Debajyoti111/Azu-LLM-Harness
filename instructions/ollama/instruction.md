# Ollama & Local Model Instructions

## 1. Force AMD RX 9060 XT GPU Offload (Windows)
If Ollama falls back to CPU on RDNA 4, set Vulkan to target your discrete GPU:

```powershell
setx GGML_VK_VISIBLE_DEVICES 0
```

Close Ollama from the system tray (if running) and relaunch the **Ollama** app so it reads the new environment variable.

## 2. Verify Model & GPU Offload
Check installed models:

```powershell
ollama list
```
Expected: `qwen2.5-coder:7b` (~4.7 GB).

Run a quick test and confirm 100% GPU offload:

```powershell
ollama run qwen2.5-coder:7b "Return JSON: {\"ok\": true}"
ollama ps
```
Check the **Processor** column in `ollama ps` to verify GPU usage (not CPU).

## 3. Test Local Mode via Orchestrator
```powershell
python "E:\Personal_Projects\LLM Orchestrator\orchestrator.py" "Explain async/await in Python" --force local
```
