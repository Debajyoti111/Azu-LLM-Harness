"""Shared test setup: isolate config paths and point Ollama at a closed port."""

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="harness-test-"))
WORKSPACE = _TMP / "workspace"
WORKSPACE.mkdir()
os.environ["HARNESS_PROJECTS_ROOT"] = str(WORKSPACE)  # never the real E:\ drive
os.environ["ALLOWED_UNATTENDED_ROOT"] = str(WORKSPACE)
os.environ["SCRATCH_ROOT"] = str(WORKSPACE / "_harness_tmp")
os.environ["OLLAMA_URL"] = "http://127.0.0.1:9/api/chat"  # discard port: always refused
os.environ["ROUTER_TIMEOUT_S"] = "1"
os.environ["AGENTS_FILE"] = str(_TMP / "agents.json")
os.environ["GOOGLE_TOKEN_FILE"] = str(_TMP / "google" / "google_token.json")  # never the real login
os.environ["GOOGLE_CLIENT_SECRET_FILE"] = str(_TMP / "google" / "client_secret.json")
for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "ALERT_WEBHOOK_URL", "ALERT_EMAIL_TO", "SMTP_HOST"):
    os.environ[key] = ""

from harness import config  # noqa: E402  (must import after env is set)

config.PROJECTS_ROOT = WORKSPACE.resolve()
config.ALLOWED_ROOT = WORKSPACE.resolve()
config.DEFAULT_PROJECT_DIR = WORKSPACE.resolve()
config.SCRATCH_ROOT = (WORKSPACE / "_harness_tmp").resolve()
config.AGENTS_FILE = _TMP / "agents.json"
config.OLLAMA_URL = os.environ["OLLAMA_URL"]
config.ROUTER_TIMEOUT_S = 1


def temp_db() -> Path:
    return Path(tempfile.mkdtemp(prefix="harness-db-")) / "t.db"
