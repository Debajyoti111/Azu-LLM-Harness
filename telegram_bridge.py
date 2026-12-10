"""Lightweight Telegram polling bridge that routes messages directly through orchestrator.py."""

import html
import json
import os
import re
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


def format_telegram_html(text: str) -> str:
    """Convert common Markdown into clean, readable Telegram HTML."""
    escaped = html.escape(text)
    escaped = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", escaped)
    escaped = re.sub(r"\*\*([^*\n]+)\*\*", r"<b>\1</b>", escaped)
    escaped = re.sub(r"(?m)^#{1,6}\s+(.+)$", r"<b>\1</b>", escaped)
    escaped = re.sub(r"(?m)^[-*]\s+", "• ", escaped)
    return escaped


def send_telegram(token: str, chat_id: str, text: str) -> None:
    """Send a formatted HTML reply to Telegram, falling back to plain text if needed."""
    clean = (text or "(empty response)").strip()
    for start in range(0, len(clean), TG_CHUNK_LIMIT):
        chunk = clean[start : start + TG_CHUNK_LIMIT]
        try:
            tg_request(
                token,
                "sendMessage",
                {"chat_id": chat_id, "text": format_telegram_html(chunk), "parse_mode": "HTML"},
            )
        except urllib.error.HTTPError:
            tg_request(token, "sendMessage", {"chat_id": chat_id, "text": chunk})


def run_orchestrator(prompt: str, project_dir: str, force: str | None = None) -> tuple[int, str, str]:
    """Invoke orchestrator.py and return (returncode, route_info, output)."""
    cmd = [sys.executable, str(BASE_DIR / "orchestrator.py"), prompt, "--project", project_dir, "--unattended"]
    if force:
        cmd.extend(["--force", force])
    proc = subprocess.run(
        cmd,
        cwd=str(BASE_DIR),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    return proc.returncode, proc.stderr.strip(), proc.stdout.strip()


def format_reply(route_info: str, output: str, returncode: int) -> str:
    """Format router metadata and worker output cleanly for Telegram."""
    header = " | ".join(line.strip("[]") for line in route_info.splitlines() if line.strip())
    if returncode != 0:
        return f"**Error ({returncode}):** {output}\n\n`{header}`".strip()
    if header:
        return f"**{header}**\n\n{output}".strip()
    return output


def main() -> int:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    allowed_chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not allowed_chat_id:
        print("Error: TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set in .env", file=sys.stderr)
        return 1

    print(f"Telegram bridge listening (allowed chat_id={allowed_chat_id}, project={DEFAULT_PROJECT})...")
    offset = 0
    pending_reroute: str | None = None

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
                        "LLM Orchestrator ready. Send any task (or prefix with `use sonnet`, `use haiku`, `use opus`, `use local`, `use hydrogen`).",
                    )
                    continue

                if pending_reroute and text.lower() in {"yes", "y", "ok", "reroute", "claude", "antigravity"}:
                    target = "antigravity" if text.lower() == "antigravity" else "claude"
                    tg_request(token, "sendChatAction", {"chat_id": chat_id, "action": "typing"})
                    code, route_info, output = run_orchestrator(pending_reroute, DEFAULT_PROJECT, force=target)
                    pending_reroute = None
                    send_telegram(token, chat_id, format_reply(route_info, output, code))
                    continue

                if pending_reroute and text.lower() in {"no", "n", "cancel"}:
                    pending_reroute = None
                    send_telegram(token, chat_id, "Cancelled reroute.")
                    continue

                tg_request(token, "sendChatAction", {"chat_id": chat_id, "action": "typing"})
                code, route_info, output = run_orchestrator(text, DEFAULT_PROJECT)

                if "unable to access" in output.lower() or "scope guard" in route_info.lower():
                    pending_reroute = text
                    send_telegram(
                        token,
                        chat_id,
                        f"{output}\n\nReply **yes** to reroute to Claude (or **antigravity** / **no**).",
                    )
                    continue

                send_telegram(token, chat_id, format_reply(route_info, output, code))
        except urllib.error.URLError as exc:
            print(f"[Telegram network error] {exc}", file=sys.stderr)
            time.sleep(5)
        except Exception as exc:
            print(f"[Bridge error] {exc}", file=sys.stderr)
            time.sleep(3)


if __name__ == "__main__":
    raise SystemExit(main())
