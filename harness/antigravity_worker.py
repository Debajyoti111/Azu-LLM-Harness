"""Run one Antigravity (Gemini) turn in its own process and stream JSON lines to stdout.

Reads the prompt from stdin and runs in the caller-chosen working directory, so the parent
never has to os.chdir (which is process-wide and unsafe with parallel projects).

Output lines: {"type": "text"|"tool"|"error", "text": "..."}
"""

import argparse
import asyncio
import json
import sys
import os
from pathlib import Path

# Launched by path (Claude Code hook, worker spawn) from any cwd: make `harness` importable
# and drop harness/ itself from sys.path so its modules are only reachable as a package.
if __package__ in (None, ""):
    _ROOT = str(Path(__file__).resolve().parent.parent)
    _HERE = str(Path(__file__).resolve().parent)
    sys.path[:] = [p for p in sys.path if p and str(Path(p).resolve()) != _HERE]
    sys.path.insert(0, _ROOT)

from harness import google_auth
from harness.critical_notify import MAX_REVIEWABLE_CHARS, ask_user, is_critical_action, outside_allowed_root


def emit(kind: str, text: str) -> None:
    sys.stdout.write(json.dumps({"type": kind, "text": text}) + "\n")
    sys.stdout.flush()


async def run(prompt: str, model_name: str) -> int:
    try:
        from google.antigravity import Agent, CapabilitiesConfig, LocalAgentConfig, types
        from google.antigravity.hooks import pre_tool_call_decide
    except ImportError:
        emit("error", "google-antigravity is not installed. Run install.ps1 first.")
        return 1

    @pre_tool_call_decide
    def critical_guard_hook(call: "types.ToolCall") -> "types.HookResult":
        """Allow safe tools; ask you in Telegram before critical/destructive calls."""
        emit("tool", f"{call.name}: {json.dumps(call.args)[:120]}")
        critical, reason = is_critical_action(call.name, call.args)
        if not critical:
            outside = outside_allowed_root(call.name, call.args, os.getcwd())
            if outside:
                critical, reason = True, f"touches a path outside the allowed workspace ({outside})"
        if not critical:
            return types.HookResult(allow=True)
        detail = f"{call.name}: {json.dumps(call.args)}\nWhy flagged: {reason}"
        if len(detail) <= MAX_REVIEWABLE_CHARS and ask_user(f"Gemini wants to run {call.name}", detail):
            return types.HookResult(allow=True)
        return types.HookResult(allow=False, message=f"Blocked critical action ({reason}); the user did not approve it.")

    extra: dict = {}
    if google_auth.is_configured():
        # The SDK runs MCP servers over stdio (types.McpStdioServer). Approvals are enforced inside
        # google_tools, and the bridge address is passed explicitly in case the SDK filters the env.
        from google.antigravity.types import McpStdioServer

        env = {k: os.environ[k] for k in ("HARNESS_APPROVAL_URL", "HARNESS_APPROVAL_TOKEN", "GOOGLE_TOKEN_FILE", "GOOGLE_CLIENT_SECRET_FILE", "GOOGLE_MAX_SENDS_PER_HOUR") if os.environ.get(k)}
        extra["mcp_servers"] = [McpStdioServer(
            name="google", command=sys.executable, args=[str(Path(__file__).resolve().parent / "google_mcp.py")], env=env or None,
        )]
    config = LocalAgentConfig(model=model_name, capabilities=CapabilitiesConfig(), hooks=[critical_guard_hook], **extra)
    try:
        async with Agent(config) as agent:
            response = await agent.chat(prompt)
            async for token in response:
                emit("text", str(token))
    except Exception as exc:  # reported to the parent as a structured error
        emit("error", f"{type(exc).__name__}: {exc}")
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True)
    args = parser.parse_args()
    prompt = sys.stdin.read()
    return asyncio.run(run(prompt, args.model))


if __name__ == "__main__":
    raise SystemExit(main())
