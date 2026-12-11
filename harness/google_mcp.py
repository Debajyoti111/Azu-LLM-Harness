"""Minimal stdio MCP server exposing the Google tools (newline-delimited JSON-RPC 2.0).

Launched by Claude Code (and Gemini) as `python harness/google_mcp.py`. Approvals are enforced
inside harness.google_tools, using HARNESS_APPROVAL_URL / HARNESS_APPROVAL_TOKEN from the
environment, so no client can skip them.
"""

import json
import sys
from pathlib import Path

# Launched by path from any cwd: make `harness` importable and drop harness/ itself from sys.path.
if __package__ in (None, ""):
    _ROOT = str(Path(__file__).resolve().parent.parent)
    _HERE = str(Path(__file__).resolve().parent)
    sys.path[:] = [p for p in sys.path if p and str(Path(p).resolve()) != _HERE]
    sys.path.insert(0, _ROOT)

from harness import google_tools  # noqa: E402
from harness.google_auth import GoogleAuthError  # noqa: E402

DEFAULT_PROTOCOL = "2025-06-18"
SERVER_INFO = {"name": "harness-google", "version": "1.0"}


def _error(req_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def handle(message: object) -> dict | None:
    """Return the JSON-RPC response for one message, or None for notifications."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _error(None, -32600, "Invalid Request")
    method = message.get("method")
    req_id = message.get("id")
    is_notification = "id" not in message
    params = message.get("params") or {}
    if not isinstance(method, str):
        return None if is_notification else _error(req_id, -32600, "Invalid Request")

    if method == "initialize":
        version = params.get("protocolVersion") if isinstance(params, dict) else None
        return {"jsonrpc": "2.0", "id": req_id, "result": {
            "protocolVersion": version if isinstance(version, str) and version else DEFAULT_PROTOCOL,
            "capabilities": {"tools": {}},
            "serverInfo": SERVER_INFO,
        }}
    if method == "ping":
        return None if is_notification else {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": google_tools.mcp_tool_defs()}}
    if method == "tools/call":
        if not isinstance(params, dict) or not isinstance(params.get("name"), str):
            return _error(req_id, -32602, "tools/call needs a tool name")
        name = params["name"]
        if name not in google_tools.TOOL_NAMES:
            return _error(req_id, -32602, f"Unknown tool: {name}")
        try:
            text, is_error = google_tools.call_tool(name, params.get("arguments")), False
        except (google_tools.GoogleError, GoogleAuthError) as exc:
            text, is_error = str(exc), True
        except Exception as exc:  # noqa: BLE001 - a tool bug must not kill the server
            text, is_error = f"Tool failed: {type(exc).__name__}", True
        return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": text}], "isError": is_error}}
    if is_notification:  # notifications/initialized, notifications/cancelled, ...
        return None
    return _error(req_id, -32601, f"Method not found: {method}")


def serve(stdin=None, stdout=None) -> int:
    stdin = stdin or sys.stdin.buffer
    stdout = stdout or sys.stdout.buffer
    for raw in iter(stdin.readline, b""):
        line = raw.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            response = _error(None, -32700, "Parse error")
        else:
            response = handle(message)
        if response is not None:
            stdout.write((json.dumps(response, ensure_ascii=False) + "\n").encode("utf-8"))
            stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(serve())
