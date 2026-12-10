<#
.SYNOPSIS
    Starts Ollama (with AMD GPU Vulkan offload) and the Telegram Orchestrator bridge.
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
        Write-Host "Started Ollama server on http://localhost:11434"
    } else {
        Write-Warning "Ollama executable not found at $ollamaExe"
    }
}

Write-Host "`n=== 2. Starting Telegram Orchestrator Bridge ===" -ForegroundColor Cyan
$bridgeScript = Join-Path $PSScriptRoot "telegram_bridge.py"
$pythonExe = Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe"
if (-not (Test-Path $pythonExe)) {
    $pythonExe = "python"
}

$existing = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like "*telegram_bridge.py*" }
if ($existing) {
    Write-Host "Telegram bridge is already running (pid $($existing.ProcessId))"
} else {
    Start-Process -FilePath $pythonExe -ArgumentList "`"$bridgeScript`"" -WorkingDirectory $PSScriptRoot -WindowStyle Hidden
    Start-Sleep -Seconds 2
    Write-Host "Started Telegram Orchestrator Bridge (routing directly to orchestrator.py)"
}
