"""End-to-end test of the Telegram bridge against a fake Bot API server and fake agents."""

import asyncio
import json
import os
import sys
import textwrap
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from tests.helpers import temp_db

from harness import config, db, telegram_bridge
from harness.telegram_api import TelegramClient


class FakeTelegram:
    def __init__(self):
        self.updates: list[dict] = []
        self.sent: list[dict] = []
        self.edits: list[dict] = []
        self.calls: list[tuple[str, dict]] = []  # every Bot API call except getUpdates
        self.next_id = 100
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
                method = self.path.rsplit("/", 1)[-1]
                result: object = True
                with fake.lock:
                    if method != "getUpdates":
                        fake.calls.append((method, body))
                    if method == "getUpdates":
                        offset = body.get("offset", 0)
                        result = [u for u in fake.updates if u["update_id"] >= offset]
                    elif method == "sendMessage":
                        fake.next_id += 1
                        fake.sent.append(body)
                        result = {"message_id": fake.next_id}
                    elif method == "editMessageText":
                        fake.edits.append(body)
                data = json.dumps({"ok": True, "result": result}).encode()
                if method == "getUpdates" and not result:
                    import time

                    time.sleep(0.2)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def push(self, text: str, user_id: int = 7):
        with self.lock:
            uid = len(self.updates) + 1
            self.updates.append(
                {"update_id": uid, "message": {"message_id": uid, "chat": {"id": 42}, "from": {"id": user_id}, "text": text}}
            )

    def push_callback(self, data: str, user_id: int = 7):
        with self.lock:
            uid = len(self.updates) + 1
            self.updates.append(
                {"update_id": uid, "callback_query": {"id": f"cb{uid}", "from": {"id": user_id}, "data": data,
                                                      "message": {"message_id": 1, "chat": {"id": 42}}}}
            )

    def buttons(self) -> list[str]:
        """Every callback_data offered so far, oldest first."""
        with self.lock:
            return [b["callback_data"] for m in self.sent for row in (m.get("reply_markup") or {}).get("inline_keyboard", []) for b in row]

    def texts(self) -> list[str]:
        with self.lock:
            return [m["text"] for m in self.sent]


class BridgeTests(unittest.TestCase):
    def test_temp_project_streaming_queue_and_cancel(self):
        db_path = temp_db()
        db.DEFAULT_DB_PATH = db_path

        script = db_path.parent / "slow.py"
        script.write_text(textwrap.dedent("""
            import sys, time
            prompt = sys.stdin.read()
            for i in range(3):
                print(f"step {i}", flush=True); time.sleep(0.4)
            if "forever" in prompt:
                time.sleep(60)
            print("ANSWER", flush=True)
        """))
        config.AGENTS_FILE.write_text(json.dumps({"slow": {"cmd": [sys.executable, str(script)], "stdin": True}}))
        config.LIVE_EDIT_INTERVAL_S = 0.3

        fake = FakeTelegram()
        harness = telegram_bridge.Harness(TelegramClient("TOKEN", api_base=fake.url), "42", user_id="7")
        telegram_bridge.OFFSET_FILE = db_path.parent / "offset"

        async def scenario():
            runner = asyncio.create_task(harness.run())
            fake.push("use slow build a weather dashboard")
            fake.push("hello from a stranger", user_id=999)  # ignored: wrong user
            await asyncio.sleep(1.0)
            fake.push("/status")  # answered while the job runs
            fake.push("use slow and run forever")  # queued behind the first job
            await asyncio.sleep(2.5)
            fake.push("/cancel")
            await asyncio.sleep(1.0)
            runner.cancel()

        asyncio.run(scenario())
        fake.server.shutdown()
        config.AGENTS_FILE.unlink(missing_ok=True)

        texts = fake.texts()
        joined = "\n".join(texts)
        self.assertTrue(any("temporary project" in t for t in texts), texts)
        self.assertTrue(any("Named the temporary project" in t and "weather-dashboard" in t for t in texts), texts)
        self.assertTrue(any("ANSWER" in t for t in texts), texts)
        self.assertTrue(any("Jobs" in t for t in texts), texts)  # /status answered mid-job
        self.assertTrue(any("Queued in" in t for t in texts), texts)
        self.assertIn("Stopped.", joined)
        self.assertNotIn("stranger", joined)
        self.assertTrue(any("step" in e["text"] for e in fake.edits), "live message should stream output")
        project = db.get_active_session(db_path)
        self.assertEqual(project["is_temp"], 1)
        self.assertEqual(len(db.get_messages(project["id"], db_path=db_path)), 1)


def make_harness(fake, db_path):
    os.environ.pop("HARNESS_APPROVAL_URL", None)  # a previous test's bridge must not look like this one
    db.DEFAULT_DB_PATH = db_path
    config.LIVE_EDIT_INTERVAL_S = 0.3
    telegram_bridge.OFFSET_FILE = db_path.parent / "offset"
    return telegram_bridge.Harness(TelegramClient("TOKEN", api_base=fake.url), "42", user_id="7")


async def wait_for(predicate, timeout=8.0):
    end = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < end:
        if predicate():
            return True
        await asyncio.sleep(0.1)
    return False


def find_button(fake, prefix, suffix=""):
    return next((b for b in fake.buttons() if b.startswith(prefix) and b.endswith(suffix)), None)


class ApprovalTests(unittest.TestCase):
    def run_approval(self, answer, wait=20):
        db_path = temp_db()
        fake = FakeTelegram()
        harness = make_harness(fake, db_path)
        result = {}

        async def scenario():
            runner = asyncio.create_task(harness.run())
            await wait_for(lambda: os.environ.get("HARNESS_APPROVAL_URL"))
            from harness import approvals

            # The hook runs in another process; a thread stands in for it here.
            call = asyncio.create_task(asyncio.to_thread(approvals.request_approval, "Write outside", "Write E:\\x.txt", "", wait))
            await wait_for(lambda: find_button(fake, "ap:"))
            if answer:
                fake.push_callback(find_button(fake, "ap:").rsplit(":", 1)[0] + f":{answer}")
            result["decision"] = await call
            runner.cancel()

        asyncio.run(scenario())
        fake.server.shutdown()
        return result["decision"]

    def test_allow(self):
        self.assertIs(self.run_approval("y"), True)

    def test_deny(self):
        self.assertIs(self.run_approval("n"), False)

    def test_timeout_denies(self):
        self.assertIs(self.run_approval(None, wait=1), False)

    def test_no_bridge_returns_none(self):
        from harness import approvals

        saved = {k: os.environ.pop(k, None) for k in ("HARNESS_APPROVAL_URL", "HARNESS_APPROVAL_TOKEN")}
        try:
            self.assertIsNone(approvals.request_approval("t", "d"))
        finally:
            for k, v in saved.items():
                if v:
                    os.environ[k] = v

    def test_wrong_token_denied_without_prompt(self):
        db_path = temp_db()
        fake = FakeTelegram()
        harness = make_harness(fake, db_path)
        out = {}

        async def scenario():
            runner = asyncio.create_task(harness.run())
            await wait_for(lambda: os.environ.get("HARNESS_APPROVAL_URL"))
            from harness import approvals

            os.environ["HARNESS_APPROVAL_TOKEN"] = "wrong"
            try:
                out["d"] = await asyncio.to_thread(approvals.request_approval, "t", "d", "", 5)
            finally:
                os.environ["HARNESS_APPROVAL_TOKEN"] = harness.approval_token
            runner.cancel()

        asyncio.run(scenario())
        fake.server.shutdown()
        self.assertIs(out["d"], False)
        self.assertEqual(fake.buttons(), [])


class QueueInterruptTests(unittest.TestCase):
    def test_interrupt_combines_context(self):
        db_path = temp_db()
        script = db_path.parent / "slow2.py"
        script.write_text(textwrap.dedent("""
            import sys, time
            prompt = sys.stdin.read()
            print("working on it", flush=True)
            if "interrupted" not in prompt:
                time.sleep(60)
            print("DONE:combined", flush=True)
        """))
        config.AGENTS_FILE.write_text(json.dumps({"slow": {"cmd": [sys.executable, str(script)], "stdin": True}}))
        fake = FakeTelegram()
        harness = make_harness(fake, db_path)

        async def scenario():
            runner = asyncio.create_task(harness.run())
            fake.push("use slow FIRST long task")
            await wait_for(lambda: any("working on it" in e["text"] for e in fake.edits))
            fake.push("use slow SECOND change of plan")
            await wait_for(lambda: find_button(fake, "q:", ":i"))
            fake.push_callback(find_button(fake, "q:", ":i"))
            await wait_for(lambda: any("DONE:combined" in t for t in fake.texts()), 15)
            runner.cancel()

        asyncio.run(scenario())
        fake.server.shutdown()
        config.AGENTS_FILE.unlink(missing_ok=True)
        texts = fake.texts()
        self.assertTrue(any("DONE:combined" in t for t in texts), texts)
        self.assertTrue(any("Interrupted" in t for t in texts), texts)
        project = db.get_active_session(db_path)
        turns = db.get_messages(project["id"], db_path=db_path)
        self.assertEqual(len(turns), 2)
        self.assertIn("interrupted by the user", turns[0]["response"])

    def test_drop_removes_queued_job(self):
        db_path = temp_db()
        script = db_path.parent / "slow3.py"
        script.write_text("import sys, time\nsys.stdin.read()\nprint('hi', flush=True)\ntime.sleep(3)\nprint('END')\n")
        config.AGENTS_FILE.write_text(json.dumps({"slow": {"cmd": [sys.executable, str(script)], "stdin": True}}))
        fake = FakeTelegram()
        harness = make_harness(fake, db_path)

        async def scenario():
            runner = asyncio.create_task(harness.run())
            fake.push("use slow one")
            await wait_for(lambda: any("hi" in e["text"] for e in fake.edits))
            fake.push("use slow two")
            await wait_for(lambda: find_button(fake, "q:", ":d"))
            fake.push_callback(find_button(fake, "q:", ":d"))
            await asyncio.sleep(5)
            runner.cancel()

        asyncio.run(scenario())
        fake.server.shutdown()
        config.AGENTS_FILE.unlink(missing_ok=True)
        project = db.get_active_session(db_path)
        self.assertEqual(len(db.get_messages(project["id"], db_path=db_path)), 1)


class CommandTests(unittest.TestCase):
    def converse(self, step, setup):
        db_path = temp_db()
        db.init_db(db_path)
        db.DEFAULT_DB_PATH = db_path
        fake = FakeTelegram()
        harness = make_harness(fake, db_path)
        ctx = setup(db_path)

        async def scenario():
            runner = asyncio.create_task(harness.run())
            await step(fake, db_path, ctx)
            runner.cancel()

        asyncio.run(scenario())
        fake.server.shutdown()
        return fake, db_path, ctx

    @staticmethod
    def project(name, with_message=False, pinned=None):
        def setup(path):
            s = db.create_session(name, str(config.ALLOWED_ROOT), activate=True, db_path=path)
            if with_message:
                db.append_message(s["id"], "claude", "sonnet", "hello", "world", path)
            if pinned:
                db.set_pinned_model(s["id"], pinned, path)
            return s

        return setup

    def test_model_pin_and_setmodel(self):
        async def step(fake, path, ctx):
            fake.push("/model opus")
            fake.push("/setmodel standard claude-sonnet-x")
            fake.push("/model nonsense")
            await wait_for(lambda: len(fake.texts()) >= 3)

        fake, path, ctx = self.converse(step, self.project("proj"))
        self.assertEqual(db.get_session(ctx["id"], path)["pinned_model"], "opus")
        self.assertEqual(db.get_setting("model.standard", db_path=path), "claude-sonnet-x")
        self.assertTrue(any("Unknown model" in t for t in fake.texts()), fake.texts())

    def test_model_auto_clears_pin(self):
        async def step(fake, path, ctx):
            fake.push("/model auto")
            await wait_for(lambda: db.get_session(ctx["id"], path)["pinned_model"] is None)

        fake, path, ctx = self.converse(step, self.project("proj", pinned="opus"))
        self.assertIsNone(db.get_session(ctx["id"], path)["pinned_model"])

    def test_delete_asks_twice_then_wipes(self):
        checked = {}

        async def step(fake, path, ctx):
            fake.push("/delete doomed")
            await wait_for(lambda: find_button(fake, "del:"))
            fake.push_callback(f"del:{ctx['id']}:d")
            await wait_for(lambda: find_button(fake, "delw:"))
            checked["still_there"] = db.get_session(ctx["id"], path) is not None
            fake.push_callback(f"delw:{ctx['id']}:y")
            await wait_for(lambda: db.get_session(ctx["id"], path) is None)

        fake, path, ctx = self.converse(step, self.project("doomed", with_message=True))
        self.assertTrue(checked["still_there"], "must not delete before the second confirmation")
        self.assertIsNone(db.get_session(ctx["id"], path))
        self.assertEqual(db.count_messages(ctx["id"], path), 0)

    def test_delete_second_prompt_no_archives_and_keeps_context(self):
        async def step(fake, path, ctx):
            fake.push("/delete keepme")
            await wait_for(lambda: find_button(fake, "del:"))
            fake.push_callback(f"del:{ctx['id']}:d")
            await wait_for(lambda: find_button(fake, "delw:"))
            fake.push_callback(f"delw:{ctx['id']}:n")
            await wait_for(lambda: (db.get_session(ctx["id"], path) or {}).get("archived") == 1)

        fake, path, ctx = self.converse(step, self.project("keepme", with_message=True))
        self.assertEqual(db.get_session(ctx["id"], path)["archived"], 1)
        self.assertEqual(db.count_messages(ctx["id"], path), 1)

    def test_delete_cancel(self):
        async def step(fake, path, ctx):
            fake.push("/delete safe")
            await wait_for(lambda: find_button(fake, "del:"))
            fake.push_callback(f"del:{ctx['id']}:c")
            await asyncio.sleep(0.8)

        fake, path, ctx = self.converse(step, self.project("safe", with_message=True))
        self.assertIsNotNone(db.get_session(ctx["id"], path))
        self.assertEqual(db.count_messages(ctx["id"], path), 1)


class JobLifecycleTests(unittest.TestCase):
    def slow_agent(self, db_path, seconds=30):
        script = db_path.parent / "lifecycle.py"
        script.write_text(f"import sys, time\nsys.stdin.read()\nprint('hi', flush=True)\ntime.sleep({seconds})\nprint('END')\n")
        config.AGENTS_FILE.write_text(json.dumps({"slow": {"cmd": [sys.executable, str(script)], "stdin": True}}))
        self.addCleanup(lambda: config.AGENTS_FILE.unlink(missing_ok=True))

    def test_delete_refused_while_jobs_are_queued(self):
        db_path = temp_db()
        self.slow_agent(db_path)
        fake = FakeTelegram()
        harness = make_harness(fake, db_path)

        async def scenario():
            runner = asyncio.create_task(harness.run())
            fake.push("use slow one")
            await wait_for(lambda: any("hi" in e["text"] for e in fake.edits))
            fake.push("use slow two")
            await wait_for(lambda: find_button(fake, "q:", ":k"))
            fake.push_callback(find_button(fake, "q:", ":k"))
            fake.push("/delete")
            await wait_for(lambda: any("running or queued" in t for t in fake.texts()))
            fake.push("/cancel all")
            await asyncio.sleep(1.5)
            runner.cancel()

        asyncio.run(scenario())
        fake.server.shutdown()
        self.assertIsNone(find_button(fake, "del:"))
        self.assertTrue(any("running or queued" in t for t in fake.texts()), fake.texts())

    def test_cancel_denies_pending_approval_and_stale_requests(self):
        db_path = temp_db()
        self.slow_agent(db_path)
        fake = FakeTelegram()
        harness = make_harness(fake, db_path)
        out = {}

        async def scenario():
            runner = asyncio.create_task(harness.run())
            await wait_for(lambda: os.environ.get("HARNESS_APPROVAL_URL"))
            from harness import approvals

            fake.push("use slow one")
            await wait_for(lambda: any("hi" in e["text"] for e in fake.edits))
            project = db.get_active_session(db_path)
            call = asyncio.create_task(asyncio.to_thread(approvals.request_approval, "Write outside", "x", project["project_dir"], 30))
            await wait_for(lambda: find_button(fake, "ap:"))
            fake.push("/cancel")
            out["pending"] = await asyncio.wait_for(call, 10)  # denied by the job ending, not by a tap or a timeout
            await asyncio.sleep(0.5)
            out["stale"] = await asyncio.to_thread(approvals.request_approval, "Late", "x", project["project_dir"], 5)
            runner.cancel()

        asyncio.run(scenario())
        fake.server.shutdown()
        self.assertIs(out["pending"], False)
        self.assertIs(out["stale"], False)
        self.assertEqual(len([b for b in fake.buttons() if b.startswith("ap:")]), 2)  # the late one was never even shown

    def test_double_interrupt_tap_is_harmless(self):
        db_path = temp_db()
        script = db_path.parent / "once.py"
        script.write_text(textwrap.dedent("""
            import sys, time
            prompt = sys.stdin.read()
            print("working", flush=True)
            if "interrupted" not in prompt:
                time.sleep(60)
            print("COMBINED:" + str(prompt.count("was interrupted by this message")), flush=True)
        """))
        config.AGENTS_FILE.write_text(json.dumps({"slow": {"cmd": [sys.executable, str(script)], "stdin": True}}))
        self.addCleanup(lambda: config.AGENTS_FILE.unlink(missing_ok=True))
        fake = FakeTelegram()
        harness = make_harness(fake, db_path)

        async def scenario():
            runner = asyncio.create_task(harness.run())
            fake.push("use slow first")
            await wait_for(lambda: any("working" in e["text"] for e in fake.edits))
            fake.push("use slow second")
            await wait_for(lambda: find_button(fake, "q:", ":i"))
            button = find_button(fake, "q:", ":i")
            fake.push_callback(button)
            fake.push_callback(button)
            await wait_for(lambda: any("COMBINED" in t for t in fake.texts()), 15)
            runner.cancel()

        asyncio.run(scenario())
        fake.server.shutdown()
        self.assertTrue(any("COMBINED:1" in t for t in fake.texts()), fake.texts())

    def test_setmodel_rejects_typos(self):
        db_path = temp_db()
        db.init_db(db_path)
        fake = FakeTelegram()
        harness = make_harness(fake, db_path)

        async def scenario():
            runner = asyncio.create_task(harness.run())
            fake.push("/setmodel heavy opsu")
            fake.push("/setmodel heavy claude-opus-5-5")
            await wait_for(lambda: len(fake.texts()) >= 2)
            runner.cancel()

        asyncio.run(scenario())
        fake.server.shutdown()
        self.assertTrue(any("Not changed" in t for t in fake.texts()))
        self.assertEqual(db.get_setting("model.heavy", db_path=db_path), "claude-opus-5-5")


if __name__ == "__main__":
    unittest.main()
