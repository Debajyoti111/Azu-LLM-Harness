<#
.SYNOPSIS
    Starts Ollama (with AMD GPU Vulkan offload) and the OpenClaw Telegram gateway.
#>
$ErrorActionPreference = "Continue"

Write-Host "=== 1. Starting Ollama (GPU Offload) ===" -ForegroundColor Cyan
$env:GGML_VK_VISIBLE_DEVICES = "0"
$env:OLLAMA_API_KEY = "ollama-local"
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
$gwUp = Test-NetConnection -ComputerName 127.0.0.1 -Port 18789 -InformationLevel Quiet -WarningAction SilentlyContinue
if ($gwUp) {
    Write-Host "OpenClaw Gateway is already running on http://127.0.0.1:18789"
} else {
    $openclawEntry = Join-Path $env:APPDATA "npm\node_modules\openclaw\dist\index.js"
    if (Test-Path $openclawEntry) {
        Start-Process -FilePath "node" -ArgumentList "`"$openclawEntry`"", "gateway", "run", "--port", "18789" -WindowStyle Hidden
    } else {
        Start-Process -FilePath "cmd.exe" -ArgumentList "/c", "openclaw gateway run --port 18789" -WindowStyle Hidden
    }

    $gwReady = $false
    for ($i = 0; $i -lt 15; $i++) {
        Start-Sleep -Seconds 1
        if (Test-NetConnection -ComputerName 127.0.0.1 -Port 18789 -InformationLevel Quiet -WarningAction SilentlyContinue) {
            $gwReady = $true
            break
        }
    }
    if ($gwReady) {
        Write-Host "Started OpenClaw Gateway on http://127.0.0.1:18789"
    } else {
        Write-Warning "OpenClaw Gateway did not bind to 127.0.0.1:18789 within 15s. Check ~\.openclaw\tmp\openclaw logs."
    }
}
