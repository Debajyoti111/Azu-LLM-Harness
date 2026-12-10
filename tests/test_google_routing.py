"""Regression tests for the Telegram report: 'Local model can't do this (local model declined: I can't do this
because the local model has no mail access.)'. The local path must give an accurate reason without asking the
model, and with no Google login every agent path answers with the one sign-in line."""

import asyncio
import sys
import textwrap
import unittest
from unittest import mock

from tests.helpers import WORKSPACE, temp_db

from harness import db, engine, local_forms, router, workers


class _Base(unittest.TestCase):
    def setUp(self):
        self.db_path = temp_db()
        self.project = db.create_session("mail", str(WORKSPACE), db_path=self.db_path)
        self.log = self.db_path.parent / "claude_ran.txt"
        fake = self.db_path.parent / "fake_claude.py"
        fake.write_text(textwrap.dedent(f"""\
            import json, sys
            sys.stdin.read()
            open({str(self.log)!r}, "a").write("ran\\n")
            print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "result": "claude handled it"}}))
        """))
        workers.CLAUDE_COMMAND = [sys.executable, str(fake)]
        self.addCleanup(lambda: setattr(workers, "CLAUDE_COMMAND", None))

    def run_turn(self, task, events):
        return asyncio.run(engine.run_turn(self.project, task, emit=events.append, db_path=self.db_path))


class EarlierEmailTests(_Base):
    def test_send_the_same_email_is_recognised_and_needs_claude(self):
        for task in ("Using the local model, can you send the same email?", "send that email again", "resend the last email"):
            self.assertEqual(local_forms.classify(task)[1], "needs Claude (it refers to an earlier email)", task)

    def test_pinned_local_hands_over_with_an_accurate_reason_without_asking_the_model(self):
        db.set_pinned_model(self.project["id"], "local", self.db_path)  # as in the reported project
        events: list = []
        with mock.patch("harness.google_auth.is_configured", return_value=True), \
                mock.patch.object(workers, "_ollama_stream_blocking", side_effect=AssertionError("model must not run")):
            result = self.run_turn("Using the local model, can you send the same email?", events)
        self.assertEqual(result.provider, "claude")
        warnings = [e.text for e in events if e.kind == "warning"]
        self.assertTrue(warnings and "refers to an earlier email" in warnings[0], warnings)
        self.assertNotIn("no mail access", " ".join(warnings))


class SignedOutTests(_Base):
    def test_google_requests_get_the_one_line_sign_in_reply_on_every_route(self):
        for task in ("email bob@x.com subject: hi body: yo", "use sonnet check my inbox", "use flash-lite what's on my calendar tomorrow"):
            events: list = []
            with mock.patch("harness.google_auth.is_configured", return_value=False):
                result = self.run_turn(task, events)
            self.assertEqual(result.text, "Google isn't signed in: run python -m harness.google_auth login", task)
        self.assertFalse(self.log.exists())  # no agent was started

    def test_non_google_requests_are_not_affected(self):
        self.assertFalse(router.google_action("fix my event handler"))
        self.assertFalse(router.google_action("how do I add attachments to an email"))


if __name__ == "__main__":
    unittest.main()
