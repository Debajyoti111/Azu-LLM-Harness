"""Central configuration for the AI harness, loaded once from .env and the environment."""

import os
from pathlib import Path

# Repo root (parent of the harness/ package): .env, agents.json, harness.db and .harness/ live there.
BASE_DIR = Path(__file__).resolve().parent.parent


def load_dotenv(env_path: Path) -> None:
    """Load key=value pairs from a .env file into os.environ without overwriting existing vars."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_dotenv(BASE_DIR / ".env")


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default).strip() or default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


# --- Local model (router, namer, offline Q&A) ---
OLLAMA_URL = _env("OLLAMA_URL", "http://localhost:11434/api/chat")
LOCAL_MODEL = _env("LOCAL_ROUTER_MODEL", "qwen2.5-coder:7b")
ROUTER_TIMEOUT_S = _env_int("ROUTER_TIMEOUT_S", 8)
# Cap on tokens the local model generates for an answer (Ollama num_predict). Keeps replies short.
LOCAL_MAX_TOKENS = _env_int("LOCAL_MAX_TOKENS", 400)

# --- Gemini / Antigravity ---
GEMINI_LIGHT_MODEL = _env("GEMINI_LIGHT_MODEL", "gemini-3.5-flash-lite")
GEMINI_HYDROGEN_MODEL = _env("GEMINI_HYDROGEN_MODEL", "gemini-4-hydrogen")

# --- Workspace scope ---
# Where new projects (/create <name>) and temp projects get their folders.
PROJECTS_ROOT = Path(_env("HARNESS_PROJECTS_ROOT", r"E:\Personal_Projects")).resolve()
# Agents may work unattended only under this root. Defaults to PROJECTS_ROOT; set
# ALLOWED_UNATTENDED_ROOT only to narrow (or otherwise override) it.
ALLOWED_ROOT = Path(_env("ALLOWED_UNATTENDED_ROOT", str(PROJECTS_ROOT))).resolve()
# The Claude Code hook and the Antigravity worker read the root from the environment (they
# do not import this module), so publish the effective value for every child process.
if not os.environ.get("ALLOWED_UNATTENDED_ROOT", "").strip():
    os.environ["ALLOWED_UNATTENDED_ROOT"] = str(ALLOWED_ROOT)
DEFAULT_PROJECT_DIR = Path(_env("DEFAULT_PROJECT_DIR", str(PROJECTS_ROOT))).resolve()
# Temporary projects get their own scratch folder so agents never write into a random place.
SCRATCH_ROOT = Path(_env("SCRATCH_ROOT", str(PROJECTS_ROOT / "_harness_tmp"))).resolve()

# --- Job limits ---
JOB_TIMEOUT_S = _env_int("JOB_TIMEOUT_S", 1800)
MAX_PARALLEL_JOBS = _env_int("MAX_PARALLEL_JOBS", 3)

# --- Telegram ---
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
# Optional: restrict to one Telegram user id as well as the chat (matters in group chats).
TELEGRAM_USER_ID = os.environ.get("TELEGRAM_USER_ID", "").strip()
LIVE_EDIT_INTERVAL_S = float(os.environ.get("LIVE_EDIT_INTERVAL_S", "1.5"))

# --- Extra local agents (optional JSON registry) ---
AGENTS_FILE = Path(_env("AGENTS_FILE", str(BASE_DIR / "agents.json")))

# Claude tools allowed in unattended mode. Critical actions are still vetoed by the PreToolUse hook.
CLAUDE_ALLOWED_TOOLS = _env("CLAUDE_ALLOWED_TOOLS", "Read,Glob,Grep,Bash,Edit,Write,WebSearch,WebFetch")
