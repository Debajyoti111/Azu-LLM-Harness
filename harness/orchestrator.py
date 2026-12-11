"""Command-line entry point for the harness (also used by the OpenClaw skill).

Routes one task to Local Ollama, Claude Code, Antigravity, or an agent from agents.json,
streams progress to stderr and prints the answer to stdout.
"""

import argparse
import asyncio
import re
import sys
from pathlib import Path

from harness import config, db, engine
from harness.config import load_dotenv  # noqa: F401 - kept for backwards compatibility
from harness.workers import Event

META_MODELS_PATTERN = re.compile(
    r"(?:^/models$|\b(?:which|what|other)\s+models\b|\bavailable\s+models\b)",
    re.I,
)


def format_session_summary(session_id: str, session_name: str) -> str:
    msgs = db.get_messages(session_id, limit=50)
    if not msgs:
        return f"Chat `[{session_id}] {session_name}` has no messages yet."
    lines = [f"**Chat `[{session_id}] {session_name}` History:**"]
    lines += [f"{i}. [{m['provider']}/{m['model']}] {m['prompt'][:80]}" for i, m in enumerate(msgs, start=1)]
    return "\n".join(lines)


def print_event(event: Event) -> None:
    if event.kind == "text":
        return  # the full answer is printed at the end
    label = {"tool": "Tool", "status": "Status"}.get(event.kind, event.kind)
    print(f"[{label}] {event.text}", file=sys.stderr, flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Route a task across Local Ollama, Claude Code, Antigravity and local agents.")
    parser.add_argument("task", help="Task prompt to route and execute.")
    parser.add_argument("--project", help="Target project directory (default: the session's folder, or the current directory).")
    parser.add_argument("--force", help="Skip the router and force a provider (local, claude, antigravity, or an agents.json name).")
    parser.add_argument("--tier", choices=["light", "standard", "heavy"], help="Override task complexity tier.")
    parser.add_argument("--claude-model", help="Explicit Claude model alias/name.")
    parser.add_argument("--gemini-model", help="Explicit Gemini model name.")
    parser.add_argument("--session", help="Session/project ID or name (defaults to the active one).")
    parser.add_argument("--unattended", action="store_true", help="Let Claude use tools without prompting (critical actions stay blocked).")
    parser.add_argument("--new", action="store_true", help="Clear the session's messages before running.")
    args = parser.parse_args()

    session = db.find_session(args.session) if args.session else db.get_active_session()
    if not session:
        folder = str(Path(args.project or ".").resolve())
        session = db.find_session_by_dir(folder) or db.create_session(Path(folder).name or "default", folder, activate=True)
    if args.project:
        folder = Path(args.project).resolve()
        if not folder.is_dir():
            print(f"Error: project directory not found: {folder}", file=sys.stderr)
            return 1
        session = {**session, "project_dir": str(folder)}

    task = args.task.strip()
    if args.new or task.lower() in {"/new", "/clear"}:
        db.clear_session_messages(session["id"])
        print(f"Cleared messages in `[{session['id']}] {session['name']}`.")
        return 0
    if task.lower() == "/history":
        print(format_session_summary(session["id"], session["name"]))
        return 0
    forget = re.match(r"^/forget\s+(\d+)$", task, re.I)
    if forget:
        n = int(forget.group(1))
        print(f"Deleted turn {n}." if db.delete_message_by_position(session["id"], n) else f"Turn {n} not found.")
        return 0
    if META_MODELS_PATTERN.search(task) and not args.force:
        from harness.telegram_bridge import describe_models

        print(describe_models())
        return 0

    try:
        result = asyncio.run(
            engine.run_turn(
                session,
                task,
                emit=print_event,
                force=args.force,
                tier=args.tier,
                claude_model=args.claude_model,
                gemini_model=args.gemini_model,
                unattended=args.unattended,
            )
        )
    except Exception as exc:  # noqa: BLE001
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"[Done] {result.provider}/{result.model} in {result.elapsed_s:.0f}s", file=sys.stderr, flush=True)
    print(result.text)
    return 0


if __name__ == "__main__":
    _ = config  # ensure .env is loaded before anything else
    raise SystemExit(main())
