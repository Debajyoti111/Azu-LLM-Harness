"""Google OAuth 2.0 for the harness: installed-app flow with PKCE and a loopback redirect.

Stdlib only. Commands: `python -m harness.google_auth login|status|logout`.

The refresh token lives in .harness/google_token.json (override: GOOGLE_TOKEN_FILE). Access
tokens are cached in memory and on disk until shortly before they expire. Tokens and the
client secret are never printed or logged.
"""

import argparse
import base64
import hashlib
import json
import os
import secrets
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from harness import config

_P = "https://www.googleapis.com/auth/"
SCOPES = [
    _P + "gmail.readonly",
    _P + "gmail.compose",
    _P + "calendar.readonly",
    _P + "calendar.events",
    _P + "drive.readonly",
    _P + "drive.file",
    _P + "documents",  # edit existing Google Docs (drive.file only covers files this app created)
    _P + "spreadsheets",  # edit existing Google Sheets
]

# Module attributes (not constants inside functions) so tests can point them at a fake server.
AUTH_URL = os.environ.get("GOOGLE_OAUTH_AUTH_URL", "https://accounts.google.com/o/oauth2/v2/auth")
TOKEN_URL = os.environ.get("GOOGLE_OAUTH_TOKEN_URL", "https://oauth2.googleapis.com/token")
API_BASE = os.environ.get("GOOGLE_API_BASE", "https://www.googleapis.com").rstrip("/")

RELOGIN_HINT = "Run `python -m harness.google_auth login` to sign in again."
EXPIRY_MARGIN_S = 60
LOGIN_TIMEOUT_S = 300

_lock = threading.Lock()
_cache: dict = {"path": None, "token": None, "exp": 0.0}


class GoogleAuthError(RuntimeError):
    """A problem the user can read and act on. Never contains tokens or secrets."""


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------


def token_path() -> Path:
    override = os.environ.get("GOOGLE_TOKEN_FILE", "").strip()
    return Path(override) if override else config.BASE_DIR / ".harness" / "google_token.json"


def client_secret_path() -> Path:
    override = os.environ.get("GOOGLE_CLIENT_SECRET_FILE", "").strip()
    return Path(override) if override else config.BASE_DIR / "client_secret.json"


def is_configured() -> bool:
    """True when a login has happened (the token file exists)."""
    try:
        return token_path().is_file()
    except OSError:
        return False


def _write_private(path: Path, data: dict) -> None:
    """Write JSON readable by the current user only where the OS supports it (best effort on Windows)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_token_file() -> dict:
    path = token_path()
    if not path.is_file():
        raise GoogleAuthError(f"Not logged in to Google. {RELOGIN_HINT}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise GoogleAuthError(f"The Google token file is unreadable. {RELOGIN_HINT}") from None
    if not isinstance(data, dict) or not data.get("refresh_token"):
        raise GoogleAuthError(f"The Google token file has no refresh token. {RELOGIN_HINT}")
    return data


def _load_client_secret() -> tuple[str, str]:
    path = client_secret_path()
    if not path.is_file():
        raise GoogleAuthError(
            f"client_secret.json not found at {path}. Create a Desktop OAuth client and save it there "
            "(see docs/GOOGLE_SETUP.md)."
        )
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        block = raw.get("installed") or raw.get("web") or {}
        return str(block["client_id"]), str(block["client_secret"])
    except (OSError, json.JSONDecodeError, KeyError, AttributeError):
        raise GoogleAuthError(f"{path.name} is not a valid Google OAuth client file (expected an 'installed' block).") from None


# ---------------------------------------------------------------------------
# Token endpoint
# ---------------------------------------------------------------------------


def _post_form(url: str, form: dict, timeout: int = 20) -> dict:
    req = urllib.request.Request(
        url,
        data=urllib.parse.urlencode(form).encode("ascii"),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8", errors="replace"))
        except (ValueError, OSError):
            body = {}
        error = str(body.get("error", f"http_{exc.code}"))
        if error == "invalid_grant":
            raise GoogleAuthError(f"Google access was revoked or expired (invalid_grant). {RELOGIN_HINT}") from None
        raise GoogleAuthError(f"Google token request failed: {error}") from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise GoogleAuthError(f"Could not reach Google to get a token ({type(exc).__name__}).") from None


def get_access_token(force_refresh: bool = False) -> str:
    """A valid access token, refreshing it when needed. Raises GoogleAuthError with a fix-it message."""
    path = str(token_path())
    now = time.time()
    with _lock:
        if not force_refresh and _cache["path"] == path and _cache["token"] and _cache["exp"] - EXPIRY_MARGIN_S > now:
            return _cache["token"]
        data = _read_token_file()
        if not force_refresh and data.get("access_token") and float(data.get("expires_at", 0)) - EXPIRY_MARGIN_S > now:
            _cache.update(path=path, token=data["access_token"], exp=float(data["expires_at"]))
            return data["access_token"]
        client_id = data.get("client_id")
        client_secret = data.get("client_secret")
        if not (client_id and client_secret):
            client_id, client_secret = _load_client_secret()
        try:
            resp = _post_form(
                TOKEN_URL,
                {
                    "grant_type": "refresh_token",
                    "refresh_token": data["refresh_token"],
                    "client_id": client_id,
                    "client_secret": client_secret,
                },
            )
        except GoogleAuthError:
            _cache.update(path=None, token=None, exp=0.0)
            raise
        token = resp.get("access_token")
        if not token:
            raise GoogleAuthError(f"Google returned no access token. {RELOGIN_HINT}")
        expires_at = time.time() + int(resp.get("expires_in", 3600))
        data.update(access_token=token, expires_at=expires_at)
        if resp.get("refresh_token"):
            data["refresh_token"] = resp["refresh_token"]
        if resp.get("scope"):
            data["scopes"] = str(resp["scope"]).split()
        try:
            _write_private(token_path(), data)
        except OSError:
            pass  # caching on disk is an optimisation; the in-memory copy still works
        _cache.update(path=path, token=token, exp=expires_at)
        return token


def forget_cached_token() -> None:
    with _lock:
        _cache.update(path=None, token=None, exp=0.0)


# ---------------------------------------------------------------------------
# Login / status / logout
# ---------------------------------------------------------------------------


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def make_pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    return verifier, _b64url(hashlib.sha256(verifier.encode("ascii")).digest())


class _CallbackHandler(BaseHTTPRequestHandler):
    result: dict = {}

    def do_GET(self) -> None:  # noqa: N802
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if "code" in query or "error" in query:
            self.server.result = {k: v[0] for k, v in query.items()}  # type: ignore[attr-defined]
            body = b"<html><body><h3>Google login finished. You can close this tab.</h3></body></html>"
            self.send_response(200)
        else:
            body = b"Waiting for Google."
            self.send_response(404)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args) -> None:  # silence request logging
        return


def login(open_browser=webbrowser.open, timeout_s: int = LOGIN_TIMEOUT_S, announce=print) -> dict:
    """Run the browser login and store the refresh token. Returns the stored token record's public part."""
    client_id, client_secret = _load_client_secret()
    verifier, challenge = make_pkce()
    state = secrets.token_urlsafe(24)

    server = HTTPServer(("127.0.0.1", 0), _CallbackHandler)
    server.result = {}  # type: ignore[attr-defined]
    server.timeout = 1
    redirect_uri = f"http://127.0.0.1:{server.server_address[1]}/"
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "access_type": "offline",
        "prompt": "consent",
    }
    url = f"{AUTH_URL}?{urllib.parse.urlencode(params)}"
    announce("Opening your browser to sign in to Google. If it does not open, visit:\n" + url)
    try:
        open_browser(url)
    except Exception:  # noqa: BLE001 - the printed URL is the fallback
        pass
    deadline = time.time() + timeout_s
    try:
        while not server.result and time.time() < deadline:  # type: ignore[attr-defined]
            server.handle_request()
    finally:
        server.server_close()
    result = server.result  # type: ignore[attr-defined]
    if not result:
        raise GoogleAuthError("Login timed out waiting for the browser. Run the login command again.")
    if "error" in result:
        raise GoogleAuthError(f"Google login was not completed: {result['error']}")
    if not secrets.compare_digest(str(result.get("state", "")), state):
        raise GoogleAuthError("Login was rejected: the state value did not match (possible forged redirect).")

    resp = _post_form(
        TOKEN_URL,
        {
            "grant_type": "authorization_code",
            "code": result["code"],
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "client_secret": client_secret,
            "code_verifier": verifier,
        },
    )
    if not resp.get("refresh_token") or not resp.get("access_token"):
        raise GoogleAuthError("Google did not return a refresh token. Remove the app's access at myaccount.google.com/permissions and log in again.")
    granted = str(resp.get("scope", "")).split() or list(SCOPES)
    record = {
        "refresh_token": resp["refresh_token"],
        "access_token": resp["access_token"],
        "expires_at": time.time() + int(resp.get("expires_in", 3600)),
        "scopes": granted,
        "client_id": client_id,
        "client_secret": client_secret,
        "created_at": time.time(),
    }
    _write_private(token_path(), record)
    forget_cached_token()
    missing = [s for s in SCOPES if s not in granted]
    return {"scopes": granted, "missing_scopes": missing}


def status() -> dict:
    """Offline status from the token file only (no network, no secrets)."""
    info: dict = {"logged_in": False, "scopes": [], "token_file": str(token_path())}
    if not is_configured():
        return info
    try:
        data = json.loads(token_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        info["error"] = "token file unreadable"
        return info
    info["logged_in"] = bool(isinstance(data, dict) and data.get("refresh_token"))
    info["scopes"] = [str(s) for s in (data.get("scopes") or [])] if isinstance(data, dict) else []
    return info


def logout() -> bool:
    """Delete the local token file only (does not revoke access at Google)."""
    forget_cached_token()
    try:
        token_path().unlink()
        return True
    except FileNotFoundError:
        return False


def short_scope(scope: str) -> str:
    return scope.removeprefix(_P)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m harness.google_auth", description=__doc__)
    parser.add_argument("action", choices=["login", "status", "logout"])
    args = parser.parse_args(argv)
    try:
        if args.action == "login":
            out = login()
            print("Logged in. Granted: " + ", ".join(short_scope(s) for s in out["scopes"]))
            if out["missing_scopes"]:
                print("Warning: not granted: " + ", ".join(short_scope(s) for s in out["missing_scopes"]))
        elif args.action == "status":
            info = status()
            if info["logged_in"]:
                print("Logged in. Scopes: " + (", ".join(short_scope(s) for s in info["scopes"]) or "unknown"))
            else:
                print("Not logged in. Run `python -m harness.google_auth login`.")
        else:
            print("Removed the local token file." if logout() else "No token file to remove.")
            print("To revoke access at Google, visit myaccount.google.com/permissions.")
    except GoogleAuthError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
