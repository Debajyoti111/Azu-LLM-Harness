<#
.SYNOPSIS
    Installs prerequisites for the 3-LLM Orchestrator (OpenClaw, Claude Code, Antigravity SDK, Ollama model).
#>
param(
    [string]$LocalModel = "qwen2.5-coder:7b",
    [switch]$SkipOllamaPull,
    [switch]$UseNativeClaudeInstaller
)

$ErrorActionPreference = "Stop"

function Test-Tool {
    param([string]$Name)
    return $null -ne (Get-Command $Name -ErrorAction SilentlyContinue)
}

Write-Host "=== 1. Checking Prerequisites ===" -ForegroundColor Cyan
if (-not (Test-Tool "node")) {
    Write-Error "Node.js not found. Install Node.js 24+ (or 18+) from https://nodejs.org/ and re-run."
}
if (-not (Test-Tool "python")) {
    Write-Error "Python not found. Install Python 3.10+ from https://python.org/ and re-run."
}
Write-Host ("Node: " + (node --version))
Write-Host ("Python: " + (python --version))

Write-Host "`n=== 2. Installing Claude Code ===" -ForegroundColor Cyan
if (Test-Tool "claude") {
    Write-Host ("Claude Code already installed: " + (claude --version))
} elseif ($UseNativeClaudeInstaller) {
    irm https://claude.ai/install.ps1 | iex
} else {
    npm install -g @anthropic-ai/claude-code
}

Write-Host "`n=== 3. Installing OpenClaw ===" -ForegroundColor Cyan
if (Test-Tool "openclaw") {
    Write-Host "OpenClaw already installed."
} else {
    npm install -g openclaw@latest
}

Write-Host "`n=== 4. Installing Antigravity Python SDK ===" -ForegroundColor Cyan
python -m pip install --upgrade google-antigravity

Write-Host "`n=== 5. Installing OpenClaw Skill ===" -ForegroundColor Cyan
$SkillDest = Join-Path $env:USERPROFILE ".openclaw\workspace\skills\llm-orchestrator"
New-Item -ItemType Directory -Path $SkillDest -Force | Out-Null
Copy-Item -Path (Join-Path $PSScriptRoot "openclaw\skills\llm-orchestrator\SKILL.md") -Destination (Join-Path $SkillDest "SKILL.md") -Force
Write-Host "Installed OpenClaw skill to $SkillDest"

Write-Host "`n=== 6. Checking Ollama & Local Router Model ===" -ForegroundColor Cyan
if (-not (Test-Tool "ollama")) {
    Write-Warning "Ollama not found. Install Ollama 0.17+ from https://ollama.com/download, then run: ollama pull $LocalModel"
} elseif (-not $SkipOllamaPull) {
    Write-Host "Pulling local router model: $LocalModel"
    ollama pull $LocalModel
}

Write-Host "`n=== Setup Complete ===" -ForegroundColor Green
Write-Host "Next steps:"
Write-Host "  1. Authenticate Claude Code: claude"
Write-Host "  2. Configure OpenClaw + Telegram: npx openclaw@latest"
Write-Host "  3. Test router: python orchestrator.py `"Summarize this repo`""
