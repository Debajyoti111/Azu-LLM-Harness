"""Run one Antigravity (Gemini) turn in its own process and stream JSON lines to stdout.

Reads the prompt from stdin and runs in the caller-chosen working directory, so the parent
never has to os.chdir (which is process-wide and unsafe with parallel projects).

Output lines: {"type": "text"|"tool"|"error", "text": "..."}
"""

import argparse
import asyncio
import json
import sys

from critical_notify import is_critical_action, send_alert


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
        """Allow safe tools; alert and block critical/destructive calls."""
        emit("tool", f"{call.name}: {json.dumps(call.args)[:120]}")
        critical, reason = is_critical_action(call.name, call.args)
        if not critical:
            return types.HookResult(allow=True)
        send_alert(f"Antigravity blocked critical tool ({call.name})", f"Reason: {reason}\nArgs: {json.dumps(call.args)[:400]}")
        return types.HookResult(allow=False, message=f"Blocked critical action ({reason}); alert sent.")

    config = LocalAgentConfig(model=model_name, capabilities=CapabilitiesConfig(), hooks=[critical_guard_hook])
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
