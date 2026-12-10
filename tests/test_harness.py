"""Unit and integration tests for the harness. Run: python -m unittest discover -s tests -v"""

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import textwrap
import time
import unittest
from pathlib import Path

from tests.helpers import ROOT, WORKSPACE, temp_db

import config
import db
import engine
import router
import workers
from telegram_api import TG_TEXT_LIMIT, chunk_markdown, md_to_tg_html, render_chunks


class DbTests(unittest.TestCase):
    def test_migrates_old_schema(self):
        path = temp_db()
        conn = sqlite3.connect(path)
        conn.executescript(
            """
            CREATE TABLE sessions (id TEXT PRIMARY KEY, name TEXT NOT NULL, project_dir TEXT NOT NULL,
              is_active INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
            CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
              provider TEXT NOT NULL, model TEXT NOT NULL, prompt TEXT NOT NULL, response TEXT NOT NULL, created_at TEXT NOT NULL);
            INSERT INTO sessions VALUES ('abc123', 'old', 'E:/x', 1, '2026-01-01', '2026-01-01');
            """
        )
        conn.commit()
        conn.close()
        active = db.get_active_session(path)
        self.assertEqual(active["id"], "abc123")
        self.assertEqual(active["is_temp"], 0)
        self.assertIsNone(active["claude_session_id"])

    def test_context_keeps_newest_turns(self):
        path = temp_db()
        s = db.create_session("p", "/tmp", db_path=path)
        db.append_message(s["id"], "local", "m", "OLD " + "x" * 7000, "old answer", db_path=path)
        db.append_message(s["id"], "local", "m", "OLDER2 " + "y" * 7000, "old answer", db_path=path)
        db.append_message(s["id"], "claude", "sonnet", "middle", "mid answer", db_path=path)
        db.append_message(s["id"], "antigravity", "g", "NEWEST question", "newest answer", db_path=path)
        ctx = db.format_prompt_with_context(s["id"], "next", db_path=path)
        self.assertIn("NEWEST question", ctx)
        self.assertNotIn("OLD xxx", ctx)
        since = db.format_prompt_with_context(s["id"], "next", db_path=path, since_provider="claude")
        self.assertIn("NEWEST question", since)
        self.assertNotIn("middle", since)
        self.assertTrue(since.endswith("Current request: next"))

    def test_clear_and_forget_reset_claude_session(self):
        path = temp_db()
        s = db.create_session("p", "/tmp", db_path=path)
        db.append_message(s["id"], "claude", "sonnet", "a", "b", db_path=path)
        db.set_claude_session_id(s["id"], "sess-1", db_path=path)
        self.assertTrue(db.delete_message_by_position(s["id"], 1, db_path=path))
        self.assertIsNone(db.get_session(s["id"], path)["claude_session_id"])

    def test_rename_promote(self):
        path = temp_db()
        s = db.create_session("tmp-aaaaaa", "/tmp", db_path=path, is_temp=True)
        self.assertEqual(db.rename_session(s["id"], "nice-name", auto=True, db_path=path)["auto_named"], 1)
        self.assertEqual(db.promote_session(s["id"], db_path=path)["is_temp"], 0)


class RouterTests(unittest.TestCase):
    def test_prompt_overrides(self):
        r = router.decide("use opus to review the auth design")
        self.assertEqual((r.provider, r.claude_model, r.tier), ("claude", "opus", "heavy"))
        self.assertEqual(router.decide("use hydrogen: write a parser").provider, "antigravity")
        self.assertEqual(router.decide("use local what is a monad").provider, "local")

    def test_custom_agent_override(self):
        r = router.decide("use openclaw to check my calendar", extra_agents=["openclaw"])
        self.assertEqual(r.provider, "openclaw")

    def test_heuristics_skip_llm(self):
        start = time.monotonic()
        r = router.decide("Implement retry logic in the uploader")
        self.assertEqual((r.tier, r.provider), ("standard", "claude"))
        self.assertLess(time.monotonic() - start, 0.5)
        self.assertEqual(router.decide("Do a security audit of this repo").tier, "heavy")

    def test_ollama_down_falls_back(self):
        r = router.decide("explain what a monad is")
        self.assertEqual(r.provider, "local")
        self.assertIn("router unavailable", r.reason)

    def test_file_tasks_never_local(self):
        r = router.decide("read the README file", use_llm=False)
        self.assertEqual(r.provider, "claude")

    def test_forced_has_no_fallback(self):
        self.assertEqual(router.decide("hi", force="claude").fallbacks, [])


class ClaudeParserTests(unittest.TestCase):
    def test_stream_json(self):
        p = workers.ClaudeStreamParser()
        lines = [
            {"type": "system", "subtype": "init", "session_id": "s-1", "model": "sonnet"},
            {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hel"}}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "Hello"},
                                                          {"type": "tool_use", "name": "Bash", "input": {"command": "npm test"}}]}},
            {"type": "result", "subtype": "success", "is_error": False, "result": "Hello", "session_id": "s-1", "total_cost_usd": 0.01},
        ]
        events = [e for line in lines for e in p.feed(json.dumps(line))]
        kinds = [e.kind for e in events]
        self.assertEqual(kinds, ["status", "text", "tool", "final"])  # no duplicate text after deltas
        self.assertEqual(events[2].text, "Bash: npm test")
        self.assertEqual(events[-1].data["session_id"], "s-1")

    def test_error_result(self):
        p = workers.ClaudeStreamParser()
        ev = p.feed(json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "usage limit reached"}))
        self.assertEqual(ev[0].kind, "error")
        self.assertTrue(workers.looks_like_limit(ev[0].text))

    def test_prompt_not_in_argv(self):
        cmd = workers.build_claude_cmd("sonnet", "sess-9", True)
        self.assertIn("--resume", cmd)
        self.assertIn("stream-json", cmd)
        self.assertTrue(Path(cmd[cmd.index("--settings") + 1]).is_file())


class TelegramFormatTests(unittest.TestCase):
    def test_escapes_and_formats(self):
        out = md_to_tg_html("**bold** <script> `a<b` [x](https://e.com)\n```py\nif a < b:\n    pass\n```")
        self.assertIn("<b>bold</b>", out)
        self.assertIn("&lt;script&gt;", out)
        self.assertIn("<code>a&lt;b</code>", out)
        self.assertIn('<a href="https://e.com">x</a>', out)
        self.assertIn("<pre>if a &lt; b:\n    pass</pre>", out)

    def test_chunks_fit_and_keep_fences_balanced(self):
        body = "intro\n```\n" + "\n".join(f"line {i} <tag> & stuff" for i in range(900)) + "\n```\noutro"
        chunks = chunk_markdown(body)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertEqual(chunk.count("```") % 2, 0)
        self.assertIn("outro", chunks[-1])
        rendered = render_chunks(body)
        for _md, html_text in rendered:
            self.assertTrue(0 < len(html_text) <= TG_TEXT_LIMIT)
        self.assertIn("outro", rendered[-1][0])


class HookTests(unittest.TestCase):
    def run_hook(self, tool_name, tool_input):
        env = {**os.environ, "ALLOWED_UNATTENDED_ROOT": str(WORKSPACE)}
        res = subprocess.run(
            [sys.executable, str(ROOT / "critical_notify.py"), "--pretooluse"],
            input=json.dumps({"tool_name": tool_name, "tool_input": tool_input}),
            capture_output=True,
            text=True,
            env=env,
        )
        return res.returncode

    def test_blocks_and_allows(self):
        self.assertEqual(self.run_hook("Bash", {"command": "rm -rf build"}), 2)
        self.assertEqual(self.run_hook("Bash", {"command": "cat .env"}), 2)
        self.assertEqual(self.run_hook("Read", {"file_path": str(WORKSPACE / "app" / ".env")}), 2)
        self.assertEqual(self.run_hook("Write", {"file_path": "/etc/evil.txt", "content": "x"}), 2)
        self.assertEqual(self.run_hook("Bash", {"command": "npm test"}), 0)
        self.assertEqual(self.run_hook("Read", {"file_path": str(WORKSPACE / ".env.example")}), 0)
        self.assertEqual(self.run_hook("Write", {"file_path": str(WORKSPACE / "a.txt"), "content": "x"}), 0)


class ProjectResolutionTests(unittest.TestCase):
    def test_temp_project_and_tag_and_path(self):
        path = temp_db()
        res = engine.resolve_project("make me a todo app", path)
        self.assertTrue(res.created_temp)
        self.assertTrue(Path(res.project["project_dir"]).is_dir())
        self.assertIn("temporary project", res.notice)
        # The temp project is now active, so the next message stays in it.
        again = engine.resolve_project("add dark mode", path)
        self.assertEqual(again.project["id"], res.project["id"])
        self.assertFalse(again.created_temp)
        # #tag targets a project without switching.
        other = db.create_session("blog", str(WORKSPACE), activate=False, db_path=path)
        tagged = engine.resolve_project("#blog write a post", path)
        self.assertEqual((tagged.project["id"], tagged.task), (other["id"], "write a post"))
        self.assertTrue(engine.resolve_project("#nope hi", path).error)
        # A path under the workspace binds to that folder's project.
        (WORKSPACE / "my-app" / "src").mkdir(parents=True, exist_ok=True)
        bound = engine.resolve_project(f"fix {WORKSPACE / 'my-app' / 'src' / 'x.py'}", path)
        self.assertEqual(Path(bound.project["project_dir"]), WORKSPACE / "my-app")
        self.assertIn("Created project", bound.notice)

    def test_naming_fallback(self):
        path = temp_db()
        project = engine.create_temp_project(path)
        renamed = asyncio.run(engine.auto_name_project(project, "Please build a Flask API for invoices", path))
        self.assertEqual(renamed["name"], "build-flask-api-invoices")
        self.assertEqual(renamed["auto_named"], 1)


def write_fake_agent(tmp: Path, name: str, body: str) -> Path:
    script = tmp / f"{name}.py"
    script.write_text(textwrap.dedent(body))
    return script


def process_alive(pid: int) -> bool:
    """Cross-platform liveness check (os.kill(pid, 0) is not supported on Windows)."""
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
        return str(pid) in out.split()
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.db_path = temp_db()
        self.tmp = self.db_path.parent
        self.project = db.create_session("p", str(WORKSPACE), db_path=self.db_path)

    def tearDown(self):
        config.AGENTS_FILE.unlink(missing_ok=True)

    def register(self, **agents):
        config.AGENTS_FILE.write_text(json.dumps(agents))

    def test_streams_saves_and_uses_context(self):
        script = write_fake_agent(self.tmp, "echo", """
            import sys, time
            data = sys.stdin.read()
            for word in ["got", str(len(data))]:
                print(word, flush=True); time.sleep(0.05)
        """)
        self.register(echo={"cmd": [sys.executable, str(script)], "stdin": True})
        events = []
        result = asyncio.run(engine.run_turn(self.project, "use echo hello", emit=events.append, db_path=self.db_path))
        self.assertEqual(result.provider, "echo")
        self.assertIn("got", result.text)
        self.assertTrue(any(e.kind == "text" for e in events))
        self.assertEqual(len(db.get_messages(self.project["id"], db_path=self.db_path)), 1)

    def test_cancel_kills_process(self):
        script = write_fake_agent(self.tmp, "sleeper", """
            import os, sys, time
            print(os.getpid(), flush=True)
            time.sleep(60)
        """)
        self.register(sleeper={"cmd": [sys.executable, str(script)]})
        pids = []

        async def go():
            def on_event(e):
                if e.kind == "text" and e.text.strip().isdigit():
                    pids.append(int(e.text))
            task = asyncio.create_task(engine.run_turn(self.project, "use sleeper", emit=on_event, force="sleeper", db_path=self.db_path))
            for _ in range(100):
                await asyncio.sleep(0.05)
                if pids:
                    break
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        asyncio.run(go())
        self.assertTrue(pids)
        time.sleep(0.5)
        self.assertFalse(process_alive(pids[0]))

    def test_fake_claude_resume_and_fallback(self):
        log = self.tmp / "claude_args.log"
        fake = self.tmp / "fake_claude.py"
        fake.write_text(textwrap.dedent(f"""\
            import json, sys
            args = sys.argv[1:]
            prompt = sys.stdin.read()
            open({str(log)!r}, "a").write(json.dumps({{"args": args, "prompt": prompt}}) + "\\n")
            if "LIMIT" in prompt:
                print(json.dumps({{"type": "result", "subtype": "success", "is_error": True, "result": "Claude usage limit reached"}}))
                sys.exit(1)
            print(json.dumps({{"type": "system", "subtype": "init", "session_id": "sess-42"}}))
            print(json.dumps({{"type": "assistant", "message": {{"content": [{{"type": "tool_use", "name": "Read", "input": {{"file_path": "a.py"}}}}]}}}}))
            print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "result": "done: " + prompt[-20:], "session_id": "sess-42"}}))
        """))
        # Never rely on PATH here: on a real machine it would find the real Claude Code.
        workers.CLAUDE_COMMAND = [sys.executable, str(fake)]
        try:
            first = asyncio.run(engine.run_turn(self.project, "use sonnet fix the bug", db_path=self.db_path, unattended=True))
            self.assertEqual(first.provider, "claude")
            self.assertEqual(db.get_session(self.project["id"], self.db_path)["claude_session_id"], "sess-42")
            asyncio.run(engine.run_turn(self.project, "use sonnet and now add tests", db_path=self.db_path))
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertNotIn("--resume", calls[0]["args"])
            self.assertIn("--resume", calls[1]["args"])
            self.assertNotIn("fix the bug", calls[1]["prompt"])  # Claude already remembers it natively
            self.assertNotIn("use sonnet and now add tests", " ".join(calls[1]["args"]))  # prompt never in argv

            # Usage limit -> falls back to the next provider (a registered fake agent stands in for Gemini).
            script = write_fake_agent(self.tmp, "gem", "import sys; sys.stdin.read(); print('gemini answer')")
            self.register(antigravity_stub={"cmd": [sys.executable, str(script)], "stdin": True})
            original = workers.stream_antigravity

            async def fake_antigravity(prompt, cwd, model, timeout_s=None):
                async for ev in workers.stream_cli_agent("stub", {"cmd": [sys.executable, str(script)], "stdin": True}, prompt, cwd):
                    yield ev

            workers.stream_antigravity = fake_antigravity
            try:
                fb = asyncio.run(engine.run_turn(self.project, "use sonnet LIMIT please", db_path=self.db_path))
            finally:
                workers.stream_antigravity = original
            self.assertEqual(fb.provider, "antigravity")
            self.assertEqual(fb.fallbacks_used, ["antigravity"])
        finally:
            workers.CLAUDE_COMMAND = None


if __name__ == "__main__":
    unittest.main()
