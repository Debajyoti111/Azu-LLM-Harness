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

Write-Host "=== 1. Checking & Installing Prerequisites ===" -ForegroundColor Cyan
if (-not (Test-Tool "node")) {
    if (Test-Tool "winget") {
        winget install --id OpenJS.NodeJS.LTS -e --silent --accept-package-agreements --accept-source-agreements
    } else {
        Write-Error "Node.js not found. Install Node.js 24+ from https://nodejs.org/ and re-run."
    }
}
if (-not (Test-Tool "python")) {
    if (Test-Tool "winget") {
        winget install --id Python.Python.3.12 -e --silent --accept-package-agreements --accept-source-agreements
    } else {
        Write-Error "Python not found. Install Python 3.10+ from https://python.org/ and re-run."
    }
}
if (-not (Test-Tool "ollama")) {
    if (Test-Tool "winget") {
        winget install --id Ollama.Ollama -e --silent --accept-package-agreements --accept-source-agreements
    } else {
        Write-Warning "Ollama not found. Install Ollama 0.17+ from https://ollama.com/download."
    }
}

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
Copy-Item -Path (Join-Path (Split-Path -Parent $PSScriptRoot) "integrations\openclaw\skills\llm-orchestrator\SKILL.md") -Destination (Join-Path $SkillDest "SKILL.md") -Force
Write-Host "Installed OpenClaw skill to $SkillDest"

Write-Host "`n=== 6. Configuring Ollama Model & OpenClaw Default ===" -ForegroundColor Cyan
[Environment]::SetEnvironmentVariable("OLLAMA_API_KEY", "ollama-local", "User")
$env:OLLAMA_API_KEY = "ollama-local"
"ollama-local" | openclaw models auth paste-api-key --provider ollama
openclaw config set models.providers.ollama.apiKey "ollama-local"
openclaw config set models.providers.ollama.baseUrl "http://127.0.0.1:11434"
openclaw models set "ollama/$LocalModel"

$ollamaExe = Join-Path $env:LOCALAPPDATA "Programs\Ollama\ollama.exe"
if ((Test-Tool "ollama") -or (Test-Path $ollamaExe)) {
    if (-not $SkipOllamaPull) {
        Write-Host "Pulling local router model: $LocalModel"
        if (Test-Tool "ollama") { ollama pull $LocalModel } else { & $ollamaExe pull $LocalModel }
    }
} else {
    Write-Warning "Ollama not found. Install Ollama 0.17+ from https://ollama.com/download, then run: ollama pull $LocalModel"
}

Write-Host "`n=== Setup Complete ===" -ForegroundColor Green
Write-Host "Next steps:"
Write-Host "  1. Copy .env.example to .env and add your keys (GEMINI_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)"
Write-Host "  2. Authenticate Claude Code: claude"
Write-Host "  3. Start servers anytime: .\scripts\start-orchestrator.ps1"
