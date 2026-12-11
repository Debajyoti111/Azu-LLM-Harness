"""Routing and wiring of the local web-search flow (harness.web_search) into the local model path."""

import asyncio
import json
import sys
import textwrap
import unittest
from unittest import mock

from tests.helpers import WORKSPACE, temp_db

from harness import db, engine, router, web_search, workers


class WebRoutingTests(unittest.TestCase):
    def test_simple_web_lookups_stay_local(self):
        for task in (
            "what is the latest python version",
            "search for the weather in Pune today",
            "price of bitcoin right now",
            "who is the current CEO of Nvidia",
        ):
            self.assertTrue(router.local_web_lookup(task), task)
            r = router.decide(task, use_llm=False)
            self.assertEqual((r.provider, r.tier), ("local", "light"), task)
            self.assertEqual([p for p, _ in r.fallbacks], ["claude", "antigravity"], task)

    def test_deep_code_file_google_and_write_tasks_go_to_claude(self):
        for task in (
            "compare the latest React and Vue releases in depth",
            "research the current state of fusion power and write a report",
            "search the repo files for the latest TODO",
            "what is the latest version of numpy and update requirements.txt",
            "check the latest mail from Bob",
            "search for the latest docs and then implement the change",
            "fetch https://example.com/latest and summarise",
        ):
            self.assertFalse(router.local_web_lookup(task), task)
            self.assertNotEqual(router.decide(task, use_llm=False).provider, "local", task)


class WebEngineTests(unittest.TestCase):
    def setUp(self):
        self.db_path = temp_db()
        self.project = db.create_session("web", str(WORKSPACE), db_path=self.db_path)
        fake = self.db_path.parent / "fake_claude.py"
        fake.write_text(textwrap.dedent("""\
            import json, sys
            sys.stdin.read()
            print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "claude handled it"}))
        """))
        workers.CLAUDE_COMMAND = [sys.executable, str(fake)]
        self.addCleanup(lambda: setattr(workers, "CLAUDE_COMMAND", None))

    def run_turn(self, task, events):
        return asyncio.run(engine.run_turn(self.project, task, emit=events.append, db_path=self.db_path))

    def test_answer_from_search_is_stored_as_local(self):
        events: list = []
        answer = "Python 3.14 is the latest release.\nSources: https://www.python.org/downloads/"
        with mock.patch.object(web_search, "answer_web_question", return_value=answer) as ask:
            result = self.run_turn("what is the latest python version", events)
        ask.assert_called_once()
        self.assertEqual((result.provider, result.text), ("local", answer))
        self.assertIn("local tool: web_search", [e.text for e in events if e.kind == "tool"])
        self.assertEqual([m["provider"] for m in db.get_messages(self.project["id"], db_path=self.db_path)], ["local"])

    def test_handover_goes_to_claude_and_failure_is_not_stored(self):
        events: list = []
        with mock.patch.object(web_search, "answer_web_question", side_effect=web_search.SearchHandOver("no results")):
            result = self.run_turn("what is the latest python version", events)
        self.assertEqual((result.provider, result.text), ("claude", "claude handled it"))
        warnings = [e.text for e in events if e.kind == "warning"]
        self.assertTrue(warnings and "Local model couldn't do this" in warnings[0], warnings)
        self.assertEqual([m["provider"] for m in db.get_messages(self.project["id"], db_path=self.db_path)], ["claude"])


if __name__ == "__main__":
    unittest.main()
