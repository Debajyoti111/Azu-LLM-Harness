"""Interactive Telegram bridge with live status updates and HTML formatting."""

import html
import json
import os
import re
import subprocess
import sys
import threading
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


def send_telegram(token: str, chat_id: str, text: str) -> int | None:
    """Send a formatted HTML message to Telegram and return the first message_id."""
    clean = (text or "(empty response)").strip()
    first_id: int | None = None
    for start in range(0, len(clean), TG_CHUNK_LIMIT):
        chunk = clean[start : start + TG_CHUNK_LIMIT]
        try:
            res = tg_request(
                token,
                "sendMessage",
                {"chat_id": chat_id, "text": format_telegram_html(chunk), "parse_mode": "HTML"},
            )
        except urllib.error.HTTPError:
            res = tg_request(token, "sendMessage", {"chat_id": chat_id, "text": chunk})
        if first_id is None:
            first_id = (res.get("result") or {}).get("message_id")
    return first_id


def edit_telegram(token: str, chat_id: str, message_id: int | None, text: str) -> None:
    """Edit an existing Telegram status message, or send a new message if edit fails."""
    if message_id is None:
        send_telegram(token, chat_id, text)
        return
    clean = (text or "(empty response)").strip()[:TG_CHUNK_LIMIT]
    try:
        tg_request(
            token,
            "editMessageText",
            {"chat_id": chat_id, "message_id": message_id, "text": format_telegram_html(clean), "parse_mode": "HTML"},
        )
    except urllib.error.HTTPError:
        try:
            tg_request(token, "editMessageText", {"chat_id": chat_id, "message_id": message_id, "text": clean})
        except urllib.error.HTTPError:
            pass


def run_orchestrator_live(
    token: str,
    chat_id: str,
    status_id: int | None,
    prompt: str,
    project_dir: str,
    force: str | None = None,
) -> tuple[int, str, str]:
    """Run orchestrator.py with live stderr status updates pushed to Telegram."""
    cmd = [sys.executable, "-u", str(BASE_DIR / "orchestrator.py"), prompt, "--project", project_dir, "--unattended"]
    if force:
        cmd.extend(["--force", force])

    proc = subprocess.Popen(
        cmd,
        cwd=str(BASE_DIR),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    stop_typing = threading.Event()

    def _typing_pulse() -> None:
        while not stop_typing.wait(4.0):
            try:
                tg_request(token, "sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=5)
            except Exception:
                pass

    pulse_thread = threading.Thread(target=_typing_pulse, daemon=True)
    pulse_thread.start()

    status_lines: list[str] = []
    assert proc.stderr is not None and proc.stdout is not None
    try:
        for line in proc.stderr:
            clean_line = line.strip()
            if not clean_line:
                continue
            print(clean_line, flush=True)
            status_lines.append(clean_line.strip("[]"))
            if clean_line.startswith("["):
                live_text = "**Working...**\n" + "\n".join(f"- {s}" for s in status_lines[-4:])
                edit_telegram(token, chat_id, status_id, live_text)

        stdout_text = proc.stdout.read().strip()
        proc.wait(timeout=300)
        return proc.returncode, "\n".join(status_lines), stdout_text
    except subprocess.TimeoutExpired:
        proc.kill()
        return 124, "\n".join(status_lines), "Timed out after 300s."
    finally:
        stop_typing.set()


def deliver_result(token: str, chat_id: str, status_id: int | None, route_info: str, output: str, code: int) -> None:
    """Update the live Telegram message with the final formatted output or error."""
    header = " | ".join(line for line in route_info.splitlines() if line.startswith(("Router", "Claude", "Antigravity", "Fallback", "Local tool")))
    if code != 0:
        err_msg = output or route_info or f"Exit code {code}"
        edit_telegram(token, chat_id, status_id, f"**Failed ({code}):**\n`{err_msg}`")
        return

    full = f"**{header}**\n\n{output}".strip() if header else output
    if len(full) <= TG_CHUNK_LIMIT:
        edit_telegram(token, chat_id, status_id, full)
    else:
        edit_telegram(token, chat_id, status_id, full[:TG_CHUNK_LIMIT])
        send_telegram(token, chat_id, full[TG_CHUNK_LIMIT:])


def main() -> int:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    allowed_chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not allowed_chat_id:
        print("Error: TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set in .env", file=sys.stderr)
        return 1

    print(f"Telegram bridge listening (allowed chat_id={allowed_chat_id}, project={DEFAULT_PROJECT})...", flush=True)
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

                print(f"[Telegram <- {chat_id}] {text}", flush=True)

                if text in {"/start", "/help"}:
                    send_telegram(
                        token,
                        chat_id,
                        "Unified AI Harness ready. Send any task (auto-routed across Claude & Antigravity with shared context).\nCommands: `/models`, `/history`, `/forget <n>`, `/new` or `/clear`.",
                    )
                    continue

                if text.lower() in {"/new", "/clear", "/history"} or re.match(r"^/(?:forget|delete)\s+\d+$", text, re.I):
                    if text.lower() in {"/new", "/clear"}:
                        pending_reroute = None
                    _, _, out = run_orchestrator_live(token, chat_id, None, text, DEFAULT_PROJECT)
                    send_telegram(token, chat_id, out or "Done.")
                    continue

                if pending_reroute and text.lower() in {"yes", "y", "ok", "reroute", "claude", "antigravity"}:
                    target = "antigravity" if text.lower() == "antigravity" else "claude"
                    status_id = send_telegram(token, chat_id, f"**Rerouting to {target}...**")
                    code, route_info, output = run_orchestrator_live(token, chat_id, status_id, pending_reroute, DEFAULT_PROJECT, force=target)
                    pending_reroute = None
                    deliver_result(token, chat_id, status_id, route_info, output, code)
                    continue

                if pending_reroute and text.lower() in {"no", "n", "cancel"}:
                    pending_reroute = None
                    send_telegram(token, chat_id, "Cancelled reroute.")
                    continue

                status_id = send_telegram(token, chat_id, "**Routing request...**")
                code, route_info, output = run_orchestrator_live(token, chat_id, status_id, text, DEFAULT_PROJECT)

                if "unable to access" in output.lower() or "scope guard" in route_info.lower():
                    pending_reroute = text
                    edit_telegram(
                        token,
                        chat_id,
                        status_id,
                        f"{output}\n\nReply **yes** to reroute to Claude (or **antigravity** / **no**).",
                    )
                    continue

                deliver_result(token, chat_id, status_id, route_info, output, code)
        except urllib.error.URLError as exc:
            print(f"[Telegram network error] {exc}", file=sys.stderr, flush=True)
            time.sleep(5)
        except Exception as exc:
            print(f"[Bridge error] {exc}", file=sys.stderr, flush=True)
            time.sleep(3)


if __name__ == "__main__":
    raise SystemExit(main())
