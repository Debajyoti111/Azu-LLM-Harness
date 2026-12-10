"""Interactive Telegram AI Harness over SQLite session threads."""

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

from db import (
    create_session,
    delete_session,
    end_active_session,
    get_active_session,
    init_db,
    list_sessions,
    select_session,
)
from orchestrator import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

DEFAULT_PROJECT = os.environ.get("DEFAULT_PROJECT_DIR", str(BASE_DIR.parent))
TG_CHUNK_LIMIT = 3900

HELP_TEXT = """**Unified AI Harness Commands:**
- `/create [name]` — Create a new chat thread (unique ID + name).
- `/chats` — List all chat threads (`[id] name`) and show the active one.
- `/use <id_or_name>` — Switch to an existing chat thread.
- `/end` — End/deselect the current chat thread.
- `/history` — Show turns in the active chat thread.
- `/forget <n>` — Delete turn `n` from the active thread.
- `/new` or `/clear` — Clear all turns in the active thread.
- `/delete <id_or_name>` — Delete a chat thread permanently.
- `/models` — List available Local, Claude, and Antigravity models.
- `/help` — Show this command list.

**Model Overrides:** Prefix any prompt with `use local`, `use haiku`, `use sonnet`, `use opus`, `use hydrogen`, or `use flash-lite`."""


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


def format_chats_list() -> str:
    """Format all SQLite chat threads showing unique ID and name."""
    sessions = list_sessions()
    if not sessions:
        return "No chat threads yet. Send `/create <name>` to start one."
    lines = ["**Chat Threads:**"]
    for s in sessions:
        marker = " **(active)**" if s["is_active"] else ""
        lines.append(f"- `{s['id']}` — **{s['name']}**{marker}")
    lines.append("\nUse `/use <id_or_name>` to switch, `/create <name>` for new, or `/end` to close active.")
    return "\n".join(lines)


def run_orchestrator_live(
    token: str,
    chat_id: str,
    status_id: int | None,
    prompt: str,
    project_dir: str,
    session_id: str | None = None,
    force: str | None = None,
) -> tuple[int, str, str]:
    """Run orchestrator.py with live stderr status updates pushed to Telegram."""
    cmd = [sys.executable, "-u", str(BASE_DIR / "orchestrator.py"), prompt, "--project", project_dir, "--unattended"]
    if session_id:
        cmd.extend(["--session", session_id])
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
    header = " | ".join(
        line for line in route_info.splitlines() if line.startswith(("Chat ", "Router", "Claude", "Antigravity", "Fallback"))
    )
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

    init_db()
    print(f"Telegram AI Harness listening (allowed chat_id={allowed_chat_id}, project={DEFAULT_PROJECT})...", flush=True)
    offset = 0
    awaiting_chat_name = False
    pending_prompt: str | None = None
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
                low = text.lower()

                if low in {"/start", "/help"}:
                    awaiting_chat_name = False
                    send_telegram(token, chat_id, HELP_TEXT)
                    continue

                if low == "/chats" or low in {"/sessions", "/list"}:
                    send_telegram(token, chat_id, format_chats_list())
                    continue

                if low == "/end" or low == "/close":
                    ended = end_active_session()
                    awaiting_chat_name = False
                    if ended:
                        send_telegram(token, chat_id, f"Ended active chat `{ended['id']}` (**{ended['name']}**).\n\n{format_chats_list()}")
                    else:
                        send_telegram(token, chat_id, "No active chat to end.")
                    continue

                create_match = re.match(r"^/create(?:\s+(.+))?$", text, re.I)
                if create_match:
                    name = (create_match.group(1) or "").strip()
                    if not name:
                        awaiting_chat_name = True
                        send_telegram(token, chat_id, "Enter a name for the new chat thread:")
                    else:
                        awaiting_chat_name = False
                        s = create_session(name, DEFAULT_PROJECT, activate=True)
                        send_telegram(token, chat_id, f"Created & selected chat `{s['id']}` (**{s['name']}**).")
                    continue

                use_match = re.match(r"^/(?:use|select)\s+(.+)$", text, re.I)
                if use_match:
                    target = use_match.group(1).strip()
                    s = select_session(target)
                    awaiting_chat_name = False
                    if s:
                        send_telegram(token, chat_id, f"Switched to chat `{s['id']}` (**{s['name']}**).")
                        if pending_prompt:
                            prompt_to_run = pending_prompt
                            pending_prompt = None
                            status_id = send_telegram(token, chat_id, f"**Running in `{s['id']}` ({s['name']})...**")
                            code, route_info, output = run_orchestrator_live(
                                token, chat_id, status_id, prompt_to_run, s["project_dir"], session_id=s["id"]
                            )
                            deliver_result(token, chat_id, status_id, route_info, output, code)
                    else:
                        send_telegram(token, chat_id, f"Chat `{target}` not found.\n\n{format_chats_list()}")
                    continue

                del_match = re.match(r"^/delete\s+(.+)$", text, re.I)
                if del_match:
                    target = del_match.group(1).strip()
                    removed = delete_session(target)
                    if removed:
                        send_telegram(token, chat_id, f"Deleted chat `{removed['id']}` (**{removed['name']}**).")
                    else:
                        send_telegram(token, chat_id, f"Chat `{target}` not found.")
                    continue

                if awaiting_chat_name and not text.startswith("/"):
                    awaiting_chat_name = False
                    s = create_session(text, DEFAULT_PROJECT, activate=True)
                    if pending_prompt:
                        prompt_to_run = pending_prompt
                        pending_prompt = None
                        status_id = send_telegram(token, chat_id, f"Created `{s['id']}` (**{s['name']}**). Running your request...")
                        code, route_info, output = run_orchestrator_live(
                            token, chat_id, status_id, prompt_to_run, s["project_dir"], session_id=s["id"]
                        )
                        deliver_result(token, chat_id, status_id, route_info, output, code)
                    else:
                        send_telegram(token, chat_id, f"Created & selected chat `{s['id']}` (**{s['name']}**).")
                    continue

                active = get_active_session()
                if low in {"/new", "/clear", "/history"} or re.match(r"^/forget\s+\d+$", text, re.I):
                    if not active:
                        send_telegram(token, chat_id, f"No active chat selected.\n\n{format_chats_list()}")
                        continue
                    if low in {"/new", "/clear"}:
                        pending_reroute = None
                    _, _, out = run_orchestrator_live(token, chat_id, None, text, active["project_dir"], session_id=active["id"])
                    send_telegram(token, chat_id, out or "Done.")
                    continue

                if not active:
                    pending_prompt = text
                    awaiting_chat_name = True
                    send_telegram(
                        token,
                        chat_id,
                        f"No active chat selected. Reply with a **new chat name** to create one, or `/use <id>` to resume:\n\n{format_chats_list()}",
                    )
                    continue

                if pending_reroute and low in {"yes", "y", "ok", "reroute", "claude", "antigravity"}:
                    target = "antigravity" if low == "antigravity" else "claude"
                    status_id = send_telegram(token, chat_id, f"**Rerouting to {target}...**")
                    code, route_info, output = run_orchestrator_live(
                        token, chat_id, status_id, pending_reroute, active["project_dir"], session_id=active["id"], force=target
                    )
                    pending_reroute = None
                    deliver_result(token, chat_id, status_id, route_info, output, code)
                    continue

                if pending_reroute and low in {"no", "n", "cancel"}:
                    pending_reroute = None
                    send_telegram(token, chat_id, "Cancelled reroute.")
                    continue

                status_id = send_telegram(token, chat_id, f"**[`{active['id']}` {active['name']}] Routing...**")
                code, route_info, output = run_orchestrator_live(
                    token, chat_id, status_id, text, active["project_dir"], session_id=active["id"]
                )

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
