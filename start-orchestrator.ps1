<#
.SYNOPSIS
    Starts Ollama (with AMD GPU Vulkan offload) and the OpenClaw Telegram gateway.
#>
$ErrorActionPreference = "Continue"

Write-Host "=== 1. Starting Ollama (GPU Offload) ===" -ForegroundColor Cyan
$env:GGML_VK_VISIBLE_DEVICES = "0"
try {
    Invoke-RestMethod "http://localhost:11434/api/tags" -TimeoutSec 2 | Out-Null
    Write-Host "Ollama is already running on http://localhost:11434"
} catch {
    $ollamaExe = Join-Path $env:LOCALAPPDATA "Programs\Ollama\ollama.exe"
    if (Test-Path $ollamaExe) {
        Start-Process -FilePath $ollamaExe -ArgumentList "serve" -WindowStyle Hidden
        Start-Sleep -Seconds 3
        Write-Host "Started Ollama server."
    } else {
        Write-Warning "Ollama executable not found at $ollamaExe"
    }
}

Write-Host "`n=== 2. Starting OpenClaw Telegram Gateway ===" -ForegroundColor Cyan
openclaw gateway start
openclaw gateway status
