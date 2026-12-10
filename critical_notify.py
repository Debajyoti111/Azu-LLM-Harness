"""Critical-only notification helper plus Claude Code hooks (blocking PreToolUse, legacy PermissionRequest)."""

import argparse
import json
import os
import re
import smtplib
import sys
import urllib.error
import urllib.request
from email.message import EmailMessage
from pathlib import Path

CRITICAL_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\brm\s+-[a-z]*r[a-z]*f\b|\brm\s+-rf\b", re.I), "recursive force delete (rm -rf)"),
    (re.compile(r"\bremove-item\b.*-recurse|\bdel\s+/[sq]\b", re.I), "recursive Windows delete"),
    (re.compile(r"\bgit\s+push\b.*--force|\bgit\s+reset\s+--hard\b", re.I), "destructive git operation"),
    (re.compile(r"\bdrop\s+(?:table|database)\b|\btruncate\s+table\b", re.I), "destructive SQL operation"),
    (re.compile(r"\b(?:shutdown|restart-computer|format\s+[a-z]:)\b", re.I), "system-level destructive command"),
]

SENSITIVE_PATH_PATTERN = re.compile(
    r"(?:^|[\\/\s\"'])(?:\.env(?!\.example)(?:\.[\w-]+)?|id_rsa|id_ed25519|credentials\.json|secrets?\.\w+|\.npmrc|\.pypirc|harness\.db)"
    r"(?=$|[\"'\s,}\\/;|&>)])",
    re.I,
)
READ_TOOLS = {"read", "read_file", "notebookread"}
WRITE_TOOLS = {"write_file", "edit_file", "write", "edit", "multiedit", "notebookedit"}


def is_critical_action(tool_name: str, tool_args: object) -> tuple[bool, str]:
    """Return (True, reason) only when a tool call is destructive or touches secrets."""
    args_text = json.dumps(tool_args) if isinstance(tool_args, dict) else str(tool_args)
    for pattern, reason in CRITICAL_PATTERNS:
        if pattern.search(args_text):
            return True, reason

    name = tool_name.lower()
    if name in WRITE_TOOLS and SENSITIVE_PATH_PATTERN.search(args_text):
        return True, "modifies sensitive secret/env file"
    if (name in READ_TOOLS or name == "bash") and SENSITIVE_PATH_PATTERN.search(args_text):
        return True, "reads a secret/env file"

    return False, ""


def _post_json(url: str, payload: dict) -> None:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        resp.read()


def send_alert(title: str, message: str) -> list[str]:
    """Send a critical alert via every configured channel. Never raises: a broken alert
    channel must not crash the job that is being guarded."""
    delivered: list[str] = []
    for channel, sender in (("webhook", _send_webhook), ("telegram", _send_telegram), ("email", _send_email)):
        try:
            if sender(title, message):
                delivered.append(channel)
        except Exception as exc:  # noqa: BLE001 - alerting is best effort
            print(f"[critical_notify] {channel} alert failed: {type(exc).__name__}", file=sys.stderr)
    return delivered


def _send_webhook(title: str, message: str) -> bool:
    webhook_url = os.environ.get("ALERT_WEBHOOK_URL", "").strip()
    if not webhook_url:
        return False
    _post_json(webhook_url, {"title": title, "message": message})
    return True


def _send_telegram(title: str, message: str) -> bool:
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not (bot_token and chat_id):
        return False
    tg_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    _post_json(tg_url, {"chat_id": chat_id, "text": f"\u26a0\ufe0f [CRITICAL] {title}\n{message}"})
    return True


def _send_email(title: str, message: str) -> bool:
    email_to = os.environ.get("ALERT_EMAIL_TO", "").strip()
    smtp_host = os.environ.get("SMTP_HOST", "").strip()
    if not (email_to and smtp_host):
        return False
    msg = EmailMessage()
    msg["Subject"] = f"[CRITICAL] {title}"
    msg["From"] = os.environ.get("SMTP_FROM", email_to)
    msg["To"] = email_to
    msg.set_content(message)
    port = int(os.environ.get("SMTP_PORT", "587"))
    with smtplib.SMTP(smtp_host, port, timeout=10) as server:
        server.starttls()
        user = os.environ.get("SMTP_USER", "")
        password = os.environ.get("SMTP_PASS", "")
        if user and password:
            server.login(user, password)
        server.send_message(msg)
    return True


def handle_claude_permission_hook(raw_stdin: str) -> int:
    """Process a Claude Code PermissionRequest JSON payload from stdin."""
    try:
        payload = json.loads(raw_stdin) if raw_stdin.strip() else {}
    except json.JSONDecodeError:
        payload = {"raw": raw_stdin}

    tool_name = str(payload.get("tool_name", "unknown"))
    tool_input = payload.get("tool_input", payload)
    critical, reason = is_critical_action(tool_name, tool_input)
    if not critical:
        return 0

    delivered = send_alert(
        f"Claude Code approval needed ({tool_name})",
        f"Reason: {reason}\nInput: {json.dumps(tool_input)[:400]}",
    )
    print(f"[critical_notify] Alert sent via: {delivered or ['none']}", file=sys.stderr)
    return 0


def _outside_allowed_root(tool_name: str, tool_input: dict) -> str | None:
    """Return the offending path when a write targets a folder outside ALLOWED_UNATTENDED_ROOT."""
    if tool_name.lower() not in WRITE_TOOLS:
        return None
    raw = tool_input.get("file_path") or tool_input.get("notebook_path") or tool_input.get("path")
    if not raw:
        return None
    root = Path(os.environ.get("ALLOWED_UNATTENDED_ROOT", r"E:\Personal_Projects")).resolve()
    target = Path(str(raw)).resolve()
    try:
        target.relative_to(root)
        return None
    except ValueError:
        return str(target)


def handle_pretooluse_hook(raw_stdin: str) -> int:
    """Claude Code PreToolUse hook: exit 2 blocks the call and shows stderr to Claude.

    PreToolUse runs before EVERY tool call, including ones auto-approved by --allowedTools,
    unlike PermissionRequest, which never fires for tools that are already allowed.
    """
    try:
        payload = json.loads(raw_stdin) if raw_stdin.strip() else {}
    except json.JSONDecodeError:
        print("Blocked: unreadable hook input", file=sys.stderr)
        return 2
    tool_name = str(payload.get("tool_name", "unknown"))
    tool_input = payload.get("tool_input") or {}

    critical, reason = is_critical_action(tool_name, tool_input)
    outside = None if critical else _outside_allowed_root(tool_name, tool_input if isinstance(tool_input, dict) else {})
    if outside:
        critical, reason = True, f"writes outside the allowed workspace ({outside})"
    if not critical:
        return 0

    send_alert(
        f"Blocked {tool_name} in an unattended run",
        f"Reason: {reason}\nInput: {json.dumps(tool_input)[:400]}",
    )
    print(
        f"Blocked by harness policy: {reason}. Do not retry this action; explain what you need to the user instead.",
        file=sys.stderr,
    )
    return 2


def main() -> int:
    parser = argparse.ArgumentParser(description="Send alerts only for critical agent actions.")
    parser.add_argument("--claude-hook", action="store_true", help="Read Claude Code PermissionRequest JSON from stdin.")
    parser.add_argument("--pretooluse", action="store_true", help="Act as a blocking Claude Code PreToolUse hook.")
    args = parser.parse_args()

    if args.pretooluse:
        return handle_pretooluse_hook(sys.stdin.read())

    if args.claude_hook:
        return handle_claude_permission_hook(sys.stdin.read())

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
