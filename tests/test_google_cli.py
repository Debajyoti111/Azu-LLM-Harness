"""python -m harness.google_cli against a fake Google API and a fake approval broker. Fully offline."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import shutil
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from tests.helpers import ROOT, WORKSPACE  # noqa: F401  (must be first: isolates env)

from tests.test_google import GoogleTestBase


class CliTests(GoogleTestBase):
    def setUp(self):
        super().setUp()
        self.write_token(access_token="at-pre", expires_at=time.time() + 3000)
        self.ws = Path(tempfile.mkdtemp(prefix="gcli-", dir=WORKSPACE))
        self.out_dir = Path(tempfile.mkdtemp(prefix="gcli-out-"))
        self.addCleanup(shutil.rmtree, self.ws, True)
        self.addCleanup(shutil.rmtree, self.out_dir, True)
        self.asked: list[dict] = []

    def broker(self, allow):
        seen = self.asked

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                seen.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                data = json.dumps({"allow": allow}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        server = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}/approve"

    def cli(self, *args, allow=None, by_path=False, cwd=None):
        env = dict(os.environ)
        env.update({"GOOGLE_TOKEN_FILE": str(self.token_file), "GOOGLE_API_BASE": self.fake.url,
                    "GOOGLE_OAUTH_TOKEN_URL": self.fake.url + "/token", "HARNESS_APPROVAL_URL": "", "HARNESS_APPROVAL_TOKEN": "",
                    "GOOGLE_TIMEZONE": "Asia/Kolkata", "ALLOWED_UNATTENDED_ROOT": str(WORKSPACE),
                    "TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": "", "ALERT_WEBHOOK_URL": "", "ALERT_EMAIL_TO": "", "SMTP_HOST": ""})
        if allow is not None:
            env["HARNESS_APPROVAL_URL"], env["HARNESS_APPROVAL_TOKEN"] = self.broker(allow), "tok"
        cmd = [sys.executable, str(ROOT / "harness" / "google_cli.py")] if by_path else [sys.executable, "-m", "harness.google_cli"]
        proc = subprocess.run(cmd + list(args), capture_output=True, text=True, env=env, timeout=60,
                              cwd=str(cwd or (self.ws if by_path else ROOT)))
        self.assertNotIn("Traceback", proc.stderr)
        return proc.returncode, json.loads(proc.stdout.strip().splitlines()[-1])

    SEND = ("send", "--to", "a@example.com", "--cc", "c@example.com", "--bcc", "e@example.com", "--subject", "Hi", "--body", "Body text")

    def test_send_allowed(self):
        code, out = self.cli(*self.SEND, allow=True)
        self.assertEqual(code, 0, out)
        self.assertTrue(out["ok"])
        self.assertIn("Email sent", out["result"])
        self.assertEqual(len(self.fake.sent("POST", "/messages/send")), 1)
        detail = self.asked[0]["detail"]
        for needle in ("To: a@example.com", "Cc: c@example.com", "e@example.com", "Body text"):
            self.assertIn(needle, detail)
        self.assertEqual(self.asked[0]["token"], "tok")

    def test_send_by_path_from_any_cwd_with_body_file_and_attachment(self):
        body = self.ws / "body.txt"
        body.write_text("From a file", encoding="utf-8")
        att = self.ws / "note.txt"
        att.write_text("attached", encoding="utf-8")
        code, out = self.cli("send", "--to", "a@example.com", "--subject", "S", "--body-file", str(body), "--attach", str(att),
                             allow=True, by_path=True)
        self.assertEqual(code, 0, out)
        self.assertIn("From a file", self.asked[0]["detail"])
        self.assertIn("note.txt", self.asked[0]["detail"])
        self.assertIn("with 1 attachment", out["result"])

    def test_send_denied(self):
        code, out = self.cli(*self.SEND, allow=False)
        self.assertEqual(code, 1)
        self.assertFalse(out["ok"])
        self.assertIn("denied", out["error"])
        self.assertEqual(self.fake.sent("POST", "/messages/send"), [])

    def test_send_without_bridge_refused(self):
        code, out = self.cli(*self.SEND)
        self.assertEqual(code, 1)
        self.assertIn("no approval channel", out["error"])
        self.assertEqual(self.fake.sent("POST", "/messages/send"), [])

    def test_draft_needs_no_approval(self):
        code, out = self.cli("draft", "--to", "a@example.com", "--bcc", "e@example.com", "--subject", "S", "--body", "B")
        self.assertEqual(code, 0, out)
        self.assertIn("Draft created", out["result"])

    def test_block_allowed(self):
        code, out = self.cli("block", "--start", "2026-05-01T10:00:00", "--end", "2026-05-01T11:00:00", "--title", "Focus",
                             "--recurrence", "RRULE:FREQ=WEEKLY;BYDAY=MO", allow=True)
        self.assertEqual(code, 0, out)
        self.assertIn("Time blocked", out["result"])
        self.assertIn("Focus", self.asked[0]["detail"])
        body = json.loads(self.fake.sent("POST", "/events")[0]["raw"])
        self.assertEqual(body["recurrence"], ["RRULE:FREQ=WEEKLY;BYDAY=MO"])

    def test_block_all_day(self):
        code, out = self.cli("block", "--start", "2026-05-01", "--end", "2026-05-02", "--all-day", allow=True)
        self.assertEqual(code, 0, out)
        body = json.loads(self.fake.sent("POST", "/events")[0]["raw"])
        self.assertEqual(body["start"], {"date": "2026-05-01"})

    def test_free_busy_and_calendar_list_are_read_only(self):
        code, out = self.cli("free-busy", "--from", "2026-05-01", "--to", "2026-05-02")
        self.assertEqual(code, 0, out)
        self.assertIn("Busy intervals", out["result"])
        code, out = self.cli("calendar-list", "--from", "2026-05-01", "--max", "3")
        self.assertEqual(code, 0, out)
        self.assertIn("Standup", out["result"])
        self.assertEqual(self.asked, [])

    def test_secret_attachment_refused_even_if_approver_allows(self):
        secret = self.ws / ".env"
        secret.write_text("KEY=1", encoding="utf-8")
        code, out = self.cli("send", "--to", "a@example.com", "--subject", "S", "--body", "B", "--attach", str(secret), allow=True)
        self.assertEqual(code, 1)
        self.assertIn("protected", out["error"])
        self.assertEqual(self.asked, [])
        self.assertEqual(self.fake.sent("POST", "/messages/send"), [])

    def test_secret_body_file_refused(self):
        secret = self.ws / "client_secret.json"
        secret.write_text("{}", encoding="utf-8")
        code, out = self.cli("send", "--to", "a@example.com", "--subject", "S", "--body-file", str(secret), allow=True)
        self.assertEqual(code, 1)
        self.assertIn("protected", out["error"])
        self.assertEqual(self.asked, [])

    def test_outside_root_attachment_denied_when_approver_denies(self):
        f = self.out_dir / "x.txt"
        f.write_text("x", encoding="utf-8")
        code, out = self.cli("send", "--to", "a@example.com", "--subject", "S", "--body", "B", "--attach", str(f), allow=False)
        self.assertEqual(code, 1)
        self.assertIn("denied", out["error"])
        self.assertIn("Outside the projects root", self.asked[0]["detail"])
        self.assertEqual(self.fake.sent("POST", "/messages/send"), [])

    def test_outside_root_body_file_needs_approval(self):
        f = self.out_dir / "b.txt"
        f.write_text("outside body", encoding="utf-8")
        args = ("send", "--to", "a@example.com", "--subject", "S", "--body-file", str(f))
        code, out = self.cli(*args, allow=False)
        self.assertEqual(code, 1)
        self.assertEqual(self.fake.sent("POST", "/messages/send"), [])
        code, out = self.cli(*args)  # no bridge
        self.assertEqual(code, 1)
        self.assertIn("no approval channel", out["error"])

    def test_usage_errors_exit_2(self):
        for args in (("send", "--to", "a@example.com"), ("nope",), ("send", "--to", "a@example.com", "--subject", "s", "--body", "b", "--body-file", "x"), ()):
            code, out = self.cli(*args)
            self.assertEqual(code, 2, args)
            self.assertFalse(out["ok"])

    def test_invalid_address_is_a_tool_error(self):
        code, out = self.cli("draft", "--to", "bogus", "--subject", "S", "--body", "B")
        self.assertEqual(code, 1)
        self.assertIn("Invalid email", out["error"])

    def test_output_never_contains_tokens(self):
        code, out = self.cli(*self.SEND, allow=True)
        text = json.dumps(out)
        for secret in ("at-pre", "rt", "csec"):
            self.assertNotIn(f'"{secret}"', text)
        self.assertNotIn("Bearer", text)
