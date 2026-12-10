"""Critical-only notification helper and Claude Code PermissionRequest hook."""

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

SENSITIVE_PATH_PATTERN = re.compile(r"(?:^|[\\/])(?:\.env|id_rsa|credentials\.json|secrets?\.)", re.I)


def is_critical_action(tool_name: str, tool_args: object) -> tuple[bool, str]:
    """Return (True, reason) only when a tool call is destructive or touches secrets."""
    args_text = json.dumps(tool_args) if isinstance(tool_args, dict) else str(tool_args)
    for pattern, reason in CRITICAL_PATTERNS:
        if pattern.search(args_text):
            return True, reason

    if tool_name.lower() in {"write_file", "edit_file", "write", "edit"} and SENSITIVE_PATH_PATTERN.search(args_text):
        return True, "modifies sensitive secret/env file"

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
    """Send a critical alert via configured webhook, Telegram bot, or SMTP email."""
    delivered: list[str] = []

    webhook_url = os.environ.get("ALERT_WEBHOOK_URL", "").strip()
    if webhook_url:
        _post_json(webhook_url, {"title": title, "message": message})
        delivered.append("webhook")

    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if bot_token and chat_id:
        tg_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        _post_json(tg_url, {"chat_id": chat_id, "text": f"[CRITICAL] {title}\n{message}"})
        delivered.append("telegram")

    email_to = os.environ.get("ALERT_EMAIL_TO", "").strip()
    smtp_host = os.environ.get("SMTP_HOST", "").strip()
    if email_to and smtp_host:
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
        delivered.append("email")

    return delivered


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


def main() -> int:
    parser = argparse.ArgumentParser(description="Send alerts only for critical agent actions.")
    parser.add_argument("--claude-hook", action="store_true", help="Read Claude Code PermissionRequest JSON from stdin.")
    args = parser.parse_args()

    if args.claude_hook:
        return handle_claude_permission_hook(sys.stdin.read())

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
