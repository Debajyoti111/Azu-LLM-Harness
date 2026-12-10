"""Ask the user (via the Telegram bridge) to approve a critical action, from any process.

The bridge runs a tiny HTTP server on 127.0.0.1 and exports its address and a random token
in HARNESS_APPROVAL_URL / HARNESS_APPROVAL_TOKEN. Child processes (the Claude Code hook,
the Antigravity worker) inherit them; the local model's tools run inside the bridge and
use the same path. Without a bridge (plain CLI use) every request is denied, as before.
"""

import json
import os
import urllib.error
import urllib.request

from harness import config  # noqa: F401  (loads .env first so APPROVAL_TIMEOUT_S matches the bridge)

APPROVAL_TIMEOUT_S = int(os.environ.get("APPROVAL_TIMEOUT_S", "600"))


def broker_available() -> bool:
    return bool(os.environ.get("HARNESS_APPROVAL_URL") and os.environ.get("HARNESS_APPROVAL_TOKEN"))


def request_approval(title: str, detail: str, cwd: str = "", timeout_s: int | None = None) -> bool | None:
    """Block until the user allows or denies. Returns None when no bridge is running."""
    url = os.environ.get("HARNESS_APPROVAL_URL", "")
    token = os.environ.get("HARNESS_APPROVAL_TOKEN", "")
    if not (url and token):
        return None
    wait = timeout_s or APPROVAL_TIMEOUT_S
    body = json.dumps({"token": token, "title": title, "detail": detail, "cwd": cwd, "timeout": wait}).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=wait + 15) as resp:
            return bool(json.loads(resp.read().decode("utf-8")).get("allow"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None
