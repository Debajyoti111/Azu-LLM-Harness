<#
.SYNOPSIS
    Stops the Telegram Orchestrator Bridge, OpenClaw Gateway (if running), and Ollama.
#>
$ErrorActionPreference = "Continue"

Write-Host "=== 1. Stopping Telegram Orchestrator Bridge ===" -ForegroundColor Cyan
$bridges = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like "*telegram_bridge.py*" }
if ($bridges) {
    foreach ($b in $bridges) {
        Stop-Process -Id $b.ProcessId -Force -ErrorAction SilentlyContinue
        Write-Host "Stopped telegram_bridge.py (pid $($b.ProcessId))"
    }
} else {
    Write-Host "Telegram bridge is not running."
}

Write-Host "`n=== 2. Stopping OpenClaw Gateway (if running) ===" -ForegroundColor Cyan
$gateways = Get-CimInstance Win32_Process -Filter "Name='node.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like "*openclaw*gateway*" }
if ($gateways) {
    foreach ($g in $gateways) {
        Stop-Process -Id $g.ProcessId -Force -ErrorAction SilentlyContinue
        Write-Host "Stopped OpenClaw gateway (pid $($g.ProcessId))"
    }
} else {
    Write-Host "OpenClaw gateway is not running."
}

Write-Host "`n=== 3. Stopping Ollama ===" -ForegroundColor Cyan
$ollamaProcs = Get-Process -Name "ollama", "ollama app" -ErrorAction SilentlyContinue
if ($ollamaProcs) {
    $ollamaProcs | Stop-Process -Force -ErrorAction SilentlyContinue
    Write-Host "Stopped Ollama."
} else {
    Write-Host "Ollama is not running."
}
