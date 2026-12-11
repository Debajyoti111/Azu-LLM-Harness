"""Local simulation test for Claude Code PermissionRequest and Antigravity DecideHook."""

import http.server
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import unittest

from tests.helpers import ROOT

try:
    from google.antigravity import types
    from google.antigravity.hooks import pre_tool_call_decide
except ImportError:  # SDK not installed: the Antigravity half cannot run
    types = None

from harness.critical_notify import is_critical_action, send_alert

HOOK_SCRIPT = str(ROOT / "harness" / "critical_notify.py")

RECEIVED: list[dict] = []


class _ReceiverHandler(http.server.BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        RECEIVED.append(body)
        self.send_response(200)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        return


def main() -> int:
    RECEIVED.clear()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ReceiverHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    env = os.environ.copy()
    env["ALERT_WEBHOOK_URL"] = f"http://127.0.0.1:{port}/alert"
    os.environ["ALERT_WEBHOOK_URL"] = env["ALERT_WEBHOOK_URL"]

    try:
        # 1. Claude Code PermissionRequest: safe action must stay silent
        safe_payload = json.dumps({"tool_name": "Read", "tool_input": {"file_path": "README.md"}})
        subprocess.run(
            [sys.executable, HOOK_SCRIPT, "--claude-hook"],
            input=safe_payload,
            text=True,
            env=env,
            cwd=str(Path(__file__).resolve().parent),  # not the repo root: the script must bootstrap itself
            check=True,
        )
        assert len(RECEIVED) == 0, f"Expected 0 alerts for safe Claude call, got {RECEIVED}"

        # 2. Claude Code PermissionRequest: critical action must alert
        crit_payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "git push --force origin main"}})
        subprocess.run(
            [sys.executable, HOOK_SCRIPT, "--claude-hook"],
            input=crit_payload,
            text=True,
            env=env,
            cwd=str(Path(__file__).resolve().parent),  # not the repo root: the script must bootstrap itself
            check=True,
        )
        assert len(RECEIVED) == 1, f"Expected 1 alert for critical Claude call, got {RECEIVED}"
        print("[PASS] Claude Code PermissionRequest hook:", RECEIVED[-1]["title"])

        # 3. Antigravity DecideHook: safe vs critical
        @pre_tool_call_decide
        def guard(call: types.ToolCall) -> types.HookResult:
            critical, reason = is_critical_action(call.name, call.args)
            if not critical:
                return types.HookResult(allow=True)
            send_alert(f"Antigravity blocked ({call.name})", reason)
            return types.HookResult(allow=False, message=reason)

        res_safe = guard.f(types.ToolCall(id="1", name="read_file", args={"Path": "README.md"}))
        assert res_safe.allow is True and len(RECEIVED) == 1

        res_crit = guard.f(types.ToolCall(id="2", name="run_command", args={"CommandLine": "rm -rf /tmp/demo"}))
        assert res_crit.allow is False and len(RECEIVED) == 2
        print("[PASS] Antigravity DecideHook:", RECEIVED[-1]["title"])
        return 0
    finally:
        server.shutdown()


@unittest.skipIf(types is None, "google-antigravity is not installed")
class HookAlertScriptTest(unittest.TestCase):
    def test_permission_hook_and_decide_hook(self):
        old = os.environ.get("ALERT_WEBHOOK_URL")
        try:
            self.assertEqual(main(), 0)
        finally:
            os.environ["ALERT_WEBHOOK_URL"] = old or ""


if __name__ == "__main__":
    raise SystemExit(main())
