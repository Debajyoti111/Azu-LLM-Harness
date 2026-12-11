<#
.SYNOPSIS
    Starts Ollama and runs the Telegram harness bridge in the foreground with live logs.
.PARAMETER WithOpenClaw
    Also start the OpenClaw gateway. Only do this if OpenClaw uses a DIFFERENT Telegram bot token:
    two processes polling the same bot get 409 Conflict errors and silently lose messages.
#>
param([switch]$WithOpenClaw)
$ErrorActionPreference = "Continue"

Write-Host "=== 1. Starting Ollama (GPU Offload) ===" -ForegroundColor Cyan
$env:GGML_VK_VISIBLE_DEVICES = "0"
try {
    Invoke-RestMethod "http://localhost:11434/api/tags" -TimeoutSec 2 | Out-Null
    Write-Host "Ollama:             http://localhost:11434 (already running)" -ForegroundColor Green
} catch {
    $ollamaExe = Join-Path $env:LOCALAPPDATA "Programs\Ollama\ollama.exe"
    if (Test-Path $ollamaExe) {
        Start-Process -FilePath $ollamaExe -ArgumentList "serve" -WindowStyle Normal
        Start-Sleep -Seconds 3
        Write-Host "Ollama:             http://localhost:11434 (started)" -ForegroundColor Green
    } else {
        Write-Warning "Ollama executable not found at $ollamaExe"
    }
}

if ($WithOpenClaw) {
Write-Host "`n=== 2. Starting OpenClaw Dashboard ===" -ForegroundColor Cyan
$gwUp = Test-NetConnection -ComputerName 127.0.0.1 -Port 18789 -InformationLevel Quiet -WarningAction SilentlyContinue
if (-not $gwUp) {
    $openclawEntry = Join-Path $env:APPDATA "npm\node_modules\openclaw\dist\index.js"
    if (Test-Path $openclawEntry) {
        Start-Process -FilePath "node" -ArgumentList "`"$openclawEntry`"", "gateway", "run", "--port", "18789" -WindowStyle Normal
    } else {
        Start-Process -FilePath "cmd.exe" -ArgumentList "/c", "openclaw gateway run --port 18789" -WindowStyle Normal
    }
    for ($i = 0; $i -lt 15; $i++) {
        Start-Sleep -Seconds 1
        if (Test-NetConnection -ComputerName 127.0.0.1 -Port 18789 -InformationLevel Quiet -WarningAction SilentlyContinue) {
            $gwUp = $true
            break
        }
    }
}
if ($gwUp) {
    Write-Host "OpenClaw Dashboard: http://127.0.0.1:18789/" -ForegroundColor Green
} else {
    Write-Warning "OpenClaw Gateway did not bind to 127.0.0.1:18789 within 15s."
}
} else {
    Write-Host "`n=== 2. OpenClaw skipped (pass -WithOpenClaw to start it) ===" -ForegroundColor DarkGray
}

Write-Host "`n=== 3. Running Telegram Orchestrator Bridge (Foreground Logs) ===" -ForegroundColor Cyan
$repoRoot = Split-Path -Parent $PSScriptRoot
$pythonExe = Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe"
if (-not (Test-Path $pythonExe)) {
    $pythonExe = "python"
}

$existing = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like "*telegram_bridge*" }
foreach ($proc in @($existing)) {
    if ($proc) {
        Write-Host "Stopping background bridge (pid $($proc.ProcessId)) to attach foreground logs..." -ForegroundColor Yellow
        Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
    }
}

Write-Host "Press Ctrl+C to stop the Telegram bridge.`n" -ForegroundColor DarkGray
Push-Location $repoRoot
try {
    & $pythonExe -u -m harness.telegram_bridge
} finally {
    Pop-Location
}
