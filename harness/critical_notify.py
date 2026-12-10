"""Critical-only notification helper plus Claude Code hooks (blocking PreToolUse, legacy PermissionRequest)."""

import argparse
import json
import os
import re
import posixpath
import smtplib
import sys
import urllib.error
import urllib.request
from email.message import EmailMessage
from pathlib import Path

# Launched by path (Claude Code hook, worker spawn) from any cwd: make `harness` importable
# and drop harness/ itself from sys.path so its modules are only reachable as a package.
if __package__ in (None, ""):
    _ROOT = str(Path(__file__).resolve().parent.parent)
    _HERE = str(Path(__file__).resolve().parent)
    sys.path[:] = [p for p in sys.path if p and str(Path(p).resolve()) != _HERE]
    sys.path.insert(0, _ROOT)

CRITICAL_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # rm with recursive + force in any order/form: -rf, -fr, -r -f, -Rf, --recursive --force
    (re.compile(r"\brm\b(?=[^\n;|&]*\s(?:-[a-z]*[rR][a-z]*|--recursive)\b)(?=[^\n;|&]*\s(?:-[a-z]*f[a-z]*|--force)\b)", re.I),
     "recursive force delete (rm)"),
    (re.compile(r"\bremove-item\b(?=[^\n;|&]*-recurse)|\bdel\s+(?:[^\n;|&]*\s)?/[sq]\b|\b(?:rd|rmdir)\s+(?:[^\n;|&]*\s)?/s\b", re.I),
     "recursive Windows delete"),
    (re.compile(r"\bremove-item\b[^\n;|&]*-force", re.I), "forced Windows delete"),
    (re.compile(r"\bgit\s+push\b[^\n;|&]*(?:\s-[a-z]*f[a-z]*\b|--force|\s\+\S)", re.I), "force push"),
    (re.compile(r"\bgit\s+reset\s+--hard\b|\bgit\s+clean\s+(?:[^\n;|&]*\s)?-[a-z]*f", re.I), "destructive git operation"),
    (re.compile(r"\bdrop\s+(?:table|database)\b|\btruncate\s+table\b", re.I), "destructive SQL operation"),
    (re.compile(r"\b(?:shutdown|restart-computer|format\s+[a-z]:)\b", re.I), "system-level destructive command"),
]

SENSITIVE_PATH_PATTERN = re.compile(
    r"(?:^|[\\/\s\"'])(?:\.env(?!\.example)(?:\.[\w-]+)?|id_rsa|id_ed25519|credentials[\w.-]*\.json|secrets?\.\w+|\.npmrc|\.pypirc|harness\.db(?:-wal|-shm)?"
    r"|client_secret[\w.-]*\.json|google_(?:token|rate)\.json|\.git-credentials|\.netrc|\.ssh)"
    r"(?=$|[\"'\s,}\\/;|&>)])",
    re.I,
)
READ_TOOLS = {"read", "read_file", "notebookread", "grep", "glob", "ls", "list_dir", "search_files", "find"}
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


PATH_KEYS = {"file_path", "path", "notebook_path", "filepath", "file", "directory", "dir", "cwd", "target", "pattern", "glob"}
BASH_PATH_PATTERN = re.compile(r"(?<![\w.:/])(?:[A-Za-z]:[\\/][^\s\"'<>|;&)]*|~[\\/][^\s\"'<>|;&)]*|/[^\s\"'<>|;&)]*)")
HARMLESS_ABSOLUTE = ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/stdin", "/")  # "/" alone is a regex/flag artefact


def _norm(path: str) -> str:
    return posixpath.normpath(path.replace("\\", "/")).lower().rstrip("/")


def _under_root(path: str, root: str) -> bool:
    p, r = _norm(path), _norm(root)
    return p == r or p.startswith(r + "/")


def _walk_strings(value: object, key: str = ""):
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _walk_strings(v, str(k).lower())
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _walk_strings(v, key)
    elif isinstance(value, str):
        yield key, value


def outside_allowed_root(tool_name: str, tool_input: object, cwd: str = "") -> str | None:
    """Return the first path a tool call would touch outside ALLOWED_UNATTENDED_ROOT, else None.

    Checks every path-like argument for any tool (reads included) and scans Bash commands for
    absolute/home paths (best effort: a shell can always build a path at run time).
    """
    root = (os.environ.get("ALLOWED_UNATTENDED_ROOT", "").strip()
            or os.environ.get("HARNESS_PROJECTS_ROOT", "").strip()
            or r"E:\Personal_Projects")
    try:
        root = str(Path(root).resolve()) if Path(root).is_absolute() and os.name != "nt" else root
    except OSError:
        pass
    base = cwd or root
    candidates: list[str] = []
    for key, text in _walk_strings(tool_input):
        if tool_name.lower() == "bash" and key in {"command", "script", "cmd"}:
            candidates += [m.group(0).rstrip(".,;:") for m in BASH_PATH_PATTERN.finditer(text)]
        elif key in PATH_KEYS or re.match(r"^(?:[A-Za-z]:[\\/]|/|~[\\/])", text):
            candidates.append(text)
    for raw in candidates:
        raw = raw.strip()
        if not raw or raw in HARMLESS_ABSOLUTE or raw.startswith("/dev/"):
            continue
        if key_is_glob_only(raw):
            continue
        if raw.startswith("~"):
            return raw
        absolute = bool(re.match(r"^(?:[A-Za-z]:[\\/]|/|\\\\)", raw))
        full = raw if absolute else f"{base}/{raw}"
        if os.path.isabs(full) and Path(full).exists():
            try:
                full = str(Path(full).resolve())
            except OSError:
                pass
        if not _under_root(full, root):
            return raw
    return None


def key_is_glob_only(raw: str) -> bool:
    """A bare pattern such as '*.py' or 'TODO' carries no location."""
    return not re.search(r"[\\/]", raw) and not re.match(r"^[A-Za-z]:", raw) and not raw.startswith("~")


MAX_REVIEWABLE_CHARS = 1400  # what fits in an approval prompt without hiding part of a command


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

    cwd = str(payload.get("cwd", ""))
    critical, reason = is_critical_action(tool_name, tool_input)
    if not critical:
        outside = outside_allowed_root(tool_name, tool_input, cwd)
        if outside:
            critical, reason = True, f"touches a path outside the allowed workspace ({outside})"
    if not critical:
        return 0

    detail = describe_input(tool_name, tool_input)
    if len(detail) > MAX_REVIEWABLE_CHARS:
        print(
            f"Blocked by harness policy: {reason}. The call is {len(detail)} characters, too long to show you for approval. "
            "Split it into smaller steps and try again.",
            file=sys.stderr,
        )
        return 2
    decision = ask_user(f"Claude wants to run {tool_name}", f"{detail}\nWhy flagged: {reason}", cwd)
    if decision:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "permissionDecisionReason": "Approved by the user in Telegram",
        }}))
        return 0
    verdict = "The user denied it" if decision is False else "No approval was given"
    print(
        f"Blocked by harness policy: {reason}. {verdict}. Do not retry this action; explain what you need instead.",
        file=sys.stderr,
    )
    return 2


def describe_input(tool_name: str, tool_input: object) -> str:
    """Short human-readable form of a tool call for the approval prompt."""
    if isinstance(tool_input, dict):
        for key in ("command", "file_path", "path", "notebook_path", "url"):
            if tool_input.get(key):
                return f"{tool_name}: {tool_input[key]}"
    return f"{tool_name}: {json.dumps(tool_input)}"


def ask_user(title: str, detail: str, cwd: str = "") -> bool | None:
    """Ask for approval through the Telegram bridge. Falls back to an alert plus deny (None)."""
    from harness.approvals import request_approval

    if len(detail) > MAX_REVIEWABLE_CHARS:  # never show a prompt that hides part of the action
        send_alert(f"Blocked: {title}", f"{detail[:400]}…\n(Too long to review in Telegram, so it was denied.)")
        return False
    decision = request_approval(title, detail, cwd)
    if decision is None:
        send_alert(f"Blocked: {title}", f"{detail}\n(No Telegram bridge was running to ask you, so it was denied.)")
    return decision


def main() -> int:
    parser = argparse.ArgumentParser(description="Send alerts only for critical agent actions.")
    parser.add_argument("--claude-hook", action="store_true", help="Read Claude Code PermissionRequest JSON from stdin.")
    parser.add_argument("--pretooluse", action="store_true", help="Act as a blocking Claude Code PreToolUse hook.")
    args = parser.parse_args()

    if args.pretooluse:
        try:
            return handle_pretooluse_hook(sys.stdin.read())
        except BaseException as exc:  # noqa: BLE001 - a crashing guard must block, not let the tool run
            print(f"Blocked: the harness safety hook failed ({type(exc).__name__}: {exc}).", file=sys.stderr)
            return 2

    if args.claude_hook:
        return handle_claude_permission_hook(sys.stdin.read())

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
