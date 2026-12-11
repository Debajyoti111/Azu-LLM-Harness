"""Local model guardrails: fake tool-call output, delegation to Claude, concise capped answers, history."""

import asyncio
import json
import sys
import textwrap
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from tests.helpers import WORKSPACE, temp_db

from harness import config, db, engine, router, workers
from harness.local_tools import check_local_answer, looks_like_refusal, looks_like_tool_call, LocalModelError


class FakeOllama:
    """Tiny HTTP server standing in for Ollama. `reply(payload)` returns the assistant message dict."""

    def __init__(self, reply):
        self.reply = reply
        self.requests: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append(payload)
                msg = outer.reply(payload)
                if payload.get("stream"):
                    body = (json.dumps({"message": {"content": msg.get("content", "")}, "done": False}) + "\n"
                            + json.dumps({"message": {"content": ""}, "done": True}) + "\n").encode()
                else:
                    body = json.dumps({"message": msg}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):  # silence
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        self.old_url = config.OLLAMA_URL
        config.OLLAMA_URL = f"http://127.0.0.1:{self.server.server_port}/api/chat"
        return self

    def __exit__(self, *exc):
        config.OLLAMA_URL = self.old_url
        self.server.shutdown()
        self.server.server_close()


class DetectionTests(unittest.TestCase):
    def test_tool_call_shapes(self):
        blob = '{"name": "text_to_speech", "arguments": {"text": "hi"}}'
        for text in (
            blob,
            f"```json\n{blob}\n```",
            f"<tool_call>{blob}</tool_call>",
            '[{"name": "a", "parameters": {}}, {"name": "b", "arguments": {"x": 1}}]',
        ):
            self.assertTrue(looks_like_tool_call(text), text)
        for text in ("Use the name field.", '{"name": "bob", "age": 3}', 'Config: {"name": "x"} is valid', ""):
            self.assertFalse(looks_like_tool_call(text), text)

    def test_refusals(self):
        self.assertTrue(looks_like_refusal("I can't do this because I have no mail access."))
        self.assertTrue(looks_like_refusal("Sorry, I cannot help with that."))
        self.assertFalse(looks_like_refusal("A monad is a design pattern."))
        with self.assertRaises(LocalModelError):
            check_local_answer("```json\n{\"name\": \"x\", \"arguments\": {}}\n```")


class RouterDelegationTests(unittest.TestCase):
    def test_google_and_multistep_tasks_go_to_claude(self):
        for task in (
            "email bob the report with attachment",
            "upload this folder to drive",
            "block 2-4pm tomorrow on my calendar",
            "schedule a meeting with Ana",
            "how do I add attachments to an email",
            "read the config and then update the readme",
        ):
            r = router.decide(task, use_llm=False)
            self.assertEqual((r.provider, r.tier), ("claude", "light"), task)

    def test_local_fallback_chain_reaches_claude_then_gemini(self):
        r = router.decide("use local what is a monad", use_llm=False)
        self.assertEqual(r.provider, "local")
        self.assertEqual([p for p, _ in r.fallbacks], ["claude", "antigravity"])


class LocalEngineTests(unittest.TestCase):
    def setUp(self):
        self.db_path = temp_db()
        self.tmp = self.db_path.parent
        self.project = db.create_session("email-bot", str(WORKSPACE), db_path=self.db_path)
        log = self.tmp / "claude_prompts.log"
        fake = self.tmp / "fake_claude.py"
        fake.write_text(textwrap.dedent(f"""\
            import json, sys
            open({str(log)!r}, "a").write(json.dumps(sys.stdin.read()) + "\\n")
            print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "result": "claude handled it"}}))
        """))
        workers.CLAUDE_COMMAND = [sys.executable, str(fake)]
        self.addCleanup(lambda: setattr(workers, "CLAUDE_COMMAND", None))

    def run_turn(self, task, events=None):
        return asyncio.run(engine.run_turn(self.project, task, emit=events.append if events is not None else None, db_path=self.db_path))

    def assert_falls_back_to_claude(self, task, reply):
        events: list = []
        with FakeOllama(reply):
            result = self.run_turn(task, events)
        self.assertEqual(result.provider, "claude")
        self.assertEqual(result.text, "claude handled it")
        warnings = [e.text for e in events if e.kind == "warning"]
        self.assertTrue(warnings and "Local model couldn't do this" in warnings[0] and "claude/haiku" in warnings[0], warnings)
        self.assertFalse(any("text_to_speech" in e.text for e in events if e.kind == "text"))
        stored = db.get_messages(self.project["id"], db_path=self.db_path)
        self.assertEqual([m["provider"] for m in stored], ["claude"])  # the failed local turn is not history
        self.assertNotIn("text_to_speech", stored[0]["response"])

    def test_fenced_json_blob_final_text_falls_back(self):
        blob = '```json\n{"name": "text_to_speech", "arguments": {"text": "hello"}}\n```'
        self.assert_falls_back_to_claude("use local how do I add attachments", lambda p: {"content": blob})

    def test_unknown_tool_call_falls_back(self):
        def reply(payload):
            return {"content": "", "tool_calls": [{"function": {"name": "text_to_speech", "arguments": {"text": "x"}}}]}

        self.assert_falls_back_to_claude("use local read the file notes.txt", reply)

    def test_json_in_content_for_unoffered_tool_falls_back(self):
        blob = '{"name": "text_to_speech", "arguments": {"text": "x"}}'
        self.assert_falls_back_to_claude("use local list the files here", lambda p: {"content": blob})

    def test_refusal_falls_back(self):
        self.assert_falls_back_to_claude("use local explain foo", lambda p: {"content": "I can't do this because I lack access."})

    def test_plain_chat_payload_is_concise_capped_and_has_history(self):
        db.append_message(self.project["id"], "claude", "haiku", "add attachments to the email", "Added attachment support.", self.db_path)
        with FakeOllama(lambda p: {"content": "Understood: attachments stay out."}) as fake:
            result = self.run_turn("use local can you not add attachments")
        self.assertEqual(result.provider, "local")
        payload = fake.requests[-1]
        self.assertEqual(payload["options"]["num_predict"], config.LOCAL_MAX_TOKENS)
        system = payload["messages"][0]["content"]
        self.assertIn("2-3 short sentences", system)
        self.assertIn("no apologies", system)
        user = payload["messages"][-1]["content"]
        self.assertIn("add attachments to the email", user)
        self.assertIn("Added attachment support.", user)
        self.assertIn("can you not add attachments", user)

    def test_tool_loop_payload_is_concise_capped_and_has_history(self):
        db.append_message(self.project["id"], "claude", "haiku", "what is in the project folder", "Two files.", self.db_path)
        with FakeOllama(lambda p: {"content": "Two files."}) as fake:
            result = self.run_turn("use local list the files here")
        self.assertEqual(result.provider, "local")
        payload = fake.requests[-1]
        self.assertTrue(payload.get("tools"))
        self.assertGreaterEqual(payload["options"]["num_predict"], config.LOCAL_MAX_TOKENS)
        self.assertIn("2-3 short sentences", payload["messages"][0]["content"])
        user = payload["messages"][1]["content"]
        self.assertIn("what is in the project folder", user)
        self.assertIn("Two files.", user)

    def test_old_history_words_do_not_select_tools(self):
        db.append_message(self.project["id"], "claude", "haiku", "read the file a.txt in the folder", "ok", self.db_path)
        with FakeOllama(lambda p: {"content": "fine"}) as fake:
            self.run_turn("use local say hello")
        self.assertNotIn("tools", fake.requests[-1])


if __name__ == "__main__":
    unittest.main()
