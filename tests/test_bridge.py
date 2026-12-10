"""End-to-end test of the Telegram bridge against a fake Bot API server and fake agents."""

import asyncio
import json
import sys
import textwrap
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from tests.helpers import temp_db

import config
import db
import telegram_bridge
from telegram_api import TelegramClient


class FakeTelegram:
    def __init__(self):
        self.updates: list[dict] = []
        self.sent: list[dict] = []
        self.edits: list[dict] = []
        self.next_id = 100
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
                method = self.path.rsplit("/", 1)[-1]
                result: object = True
                with fake.lock:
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


if __name__ == "__main__":
    unittest.main()
