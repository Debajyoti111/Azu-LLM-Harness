"""Lightweight Telegram polling bridge that routes messages directly through orchestrator.py."""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from orchestrator import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

DEFAULT_PROJECT = os.environ.get("DEFAULT_PROJECT_DIR", str(BASE_DIR.parent))
TG_CHUNK_LIMIT = 3900


def tg_request(token: str, method: str, payload: dict | None = None, timeout: int = 35) -> dict:
    """Call a Telegram Bot API method and return parsed JSON."""
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def send_telegram(token: str, chat_id: str, text: str) -> None:
    """Send a reply to Telegram, splitting if longer than Telegram's 4096-char limit."""
    clean = (text or "(empty response)").strip()
    for start in range(0, len(clean), TG_CHUNK_LIMIT):
        tg_request(token, "sendMessage", {"chat_id": chat_id, "text": clean[start : start + TG_CHUNK_LIMIT]})


def run_orchestrator(prompt: str, project_dir: str) -> str:
    """Invoke orchestrator.py and return routing metadata + worker output."""
    proc = subprocess.run(
        [sys.executable, str(BASE_DIR / "orchestrator.py"), prompt, "--project", project_dir, "--unattended"],
        cwd=str(BASE_DIR),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    route_info = proc.stderr.strip()
    output = proc.stdout.strip()
    if proc.returncode != 0:
        return f"{route_info}\n[Error {proc.returncode}] {output}".strip()
    return f"{route_info}\n\n{output}".strip() if route_info else output


def main() -> int:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    allowed_chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not allowed_chat_id:
        print("Error: TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set in .env", file=sys.stderr)
        return 1

    print(f"Telegram bridge listening (allowed chat_id={allowed_chat_id}, project={DEFAULT_PROJECT})...")
    offset = 0

    while True:
        try:
            res = tg_request(token, "getUpdates", {"offset": offset, "timeout": 25}, timeout=35)
            for update in res.get("result", []):
                offset = update["update_id"] + 1
                msg = update.get("message") or {}
                chat_id = str((msg.get("chat") or {}).get("id", ""))
                text = (msg.get("text") or "").strip()
                if not text or chat_id != allowed_chat_id:
                    continue

                if text in {"/start", "/help"}:
                    send_telegram(
                        token,
                        chat_id,
                        "LLM Orchestrator ready. Send any task (or prefix with 'use sonnet', 'use haiku', 'use opus', 'use local', 'use hydrogen').",
                    )
                    continue

                tg_request(token, "sendChatAction", {"chat_id": chat_id, "action": "typing"})
                reply = run_orchestrator(text, DEFAULT_PROJECT)
                send_telegram(token, chat_id, reply)
        except urllib.error.URLError as exc:
            print(f"[Telegram network error] {exc}", file=sys.stderr)
            time.sleep(5)
        except Exception as exc:
            print(f"[Bridge error] {exc}", file=sys.stderr)
            time.sleep(3)


if __name__ == "__main__":
    raise SystemExit(main())
