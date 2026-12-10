"""The bridge's single command table (dispatcher, /help, Telegram menu) and project switching."""

import asyncio
import inspect
import re
import unittest
from unittest import mock

from tests.helpers import temp_db
from tests.test_bridge import FakeTelegram, make_harness, wait_for

from harness import config, db, telegram_bridge
from harness.telegram_bridge import COMMANDS, COMMAND_LOOKUP, Harness


class TableTests(unittest.TestCase):
    def test_names_valid_unique_and_handlers_exist(self):
        seen = set()
        for c in COMMANDS:
            for name in (c.name, *c.aliases):
                self.assertRegex(name, r"^[a-z0-9_]{1,32}$")
                self.assertNotIn(name, seen, f"{name} is listed twice")
                seen.add(name)
            self.assertTrue(0 < len(c.description) <= 256)
            self.assertTrue(inspect.iscoroutinefunction(getattr(Harness, c.handler, None)), c.handler)
        self.assertLessEqual(len(COMMANDS), 100)

    def test_required_commands_present(self):
        for name in ("projects", "switch", "use", "current", "where", "create", "rename", "keep", "end", "delete", "status", "cancel",
                     "history", "forget", "clear", "model", "setmodel", "models", "agents", "google", "help", "start"):
            self.assertIn(name, COMMAND_LOOKUP, name)

    def test_dispatcher_handles_exactly_the_table(self):
        """Every table entry (and alias) is dispatched, and nothing outside the table is."""
        harness = Harness(mock.MagicMock(), "42", "7")
        called = []

        async def fake_handler(self, arg, active, msg_id, _name=None):
            called.append(arg)

        async def run(text):
            return await harness.handle_command(text, None)

        with mock.patch.object(db, "get_active_session", return_value=None):
            for c in COMMANDS:
                for name in (c.name, *c.aliases):
                    with mock.patch.object(Harness, c.handler, fake_handler):
                        self.assertTrue(asyncio.run(run(f"/{name}@MyBot x")), name)
            for unknown in ("/use_it", "/foo", "/sw"):
                self.assertFalse(asyncio.run(run(unknown)), unknown)
        self.assertEqual(len(called), len(COMMAND_LOOKUP))
        source = inspect.getsource(Harness.handle_command)
        self.assertNotRegex(source, r'cmd (?:==|in) ["{]', "commands must be dispatched only through COMMANDS")

    def test_help_lists_every_command(self):
        for c in COMMANDS:
            self.assertIn(f"`/{c.name}`", telegram_bridge.HELP_TEXT)

    def test_menu_payload_is_primary_names_only(self):
        menu = telegram_bridge.menu_commands()
        self.assertEqual([m["command"] for m in menu], [c.name for c in COMMANDS])
        self.assertNotIn("use", [m["command"] for m in menu])


def run_bridge(step, setup=lambda path: None):
    db_path = temp_db()
    db.init_db(db_path)
    fake = FakeTelegram()
    harness = make_harness(fake, db_path)
    ctx = setup(db_path)

    async def scenario():
        runner = asyncio.create_task(harness.run())
        await step(fake, db_path, ctx, harness)
        runner.cancel()

    asyncio.run(scenario())
    fake.server.shutdown()
    return fake, db_path, ctx


class MenuSyncTests(unittest.TestCase):
    def test_startup_registers_the_table_and_menu_button(self):
        async def step(fake, path, ctx, harness):
            await wait_for(lambda: any(m == "setChatMenuButton" for m, _ in fake.calls))

        fake, _, _ = run_bridge(step)
        calls = fake.calls
        names = [m for m, _ in calls]
        set_cmds = next(b for m, b in calls if m == "setMyCommands")
        self.assertEqual(set_cmds["commands"], telegram_bridge.menu_commands())
        self.assertEqual(set_cmds["scope"], {"type": "default"})
        deletes = [b["scope"] for m, b in calls if m == "deleteMyCommands"]
        self.assertIn({"type": "all_private_chats"}, deletes)
        self.assertIn({"type": "chat", "chat_id": "42"}, deletes)
        self.assertLess(names.index("deleteMyCommands"), names.index("setMyCommands"))
        menu = next(b for m, b in calls if m == "setChatMenuButton")
        self.assertEqual(menu, {"chat_id": "42", "menu_button": {"type": "commands"}})

    def test_failed_sync_does_not_stop_startup(self):
        harness = Harness(mock.MagicMock(), "42", "7")
        harness.client.call = mock.AsyncMock(side_effect=RuntimeError("network down"))
        self.assertEqual(asyncio.run(harness.sync_commands()), 0)


class SwitchTests(unittest.TestCase):
    @staticmethod
    def projects(path):
        root = str(config.ALLOWED_ROOT)
        b = db.create_session("web-api", root, activate=False, db_path=path)
        c = db.create_session("notes", root, activate=False, db_path=path, is_temp=True)
        d = db.create_session("old-thing", root, activate=False, db_path=path)
        a = db.create_session("web-dashboard", root, activate=True, db_path=path)
        db.archive_session(d["id"], path)
        db.set_pinned_model(b["id"], "opus", path)
        return {"a": a, "b": b, "c": c, "d": d}

    def test_projects_buttons_two_per_row_active_marked_archived_hidden(self):
        async def step(fake, path, ctx, harness):
            fake.push("/projects")
            await wait_for(lambda: any(m.get("reply_markup") for m in fake.sent))
            fake.push("/projects all")
            await wait_for(lambda: sum(1 for m in fake.sent if m.get("reply_markup")) >= 2)

        fake, path, ctx = run_bridge(step, self.projects)
        boards = [m["reply_markup"]["inline_keyboard"] for m in fake.sent if m.get("reply_markup")]
        first = [b for row in boards[0] for b in row]
        self.assertTrue(all(len(row) <= 2 for row in boards[0]))
        self.assertEqual(len(first), 3)
        self.assertNotIn(f"sw:{ctx['d']['id']}", [b["callback_data"] for b in first])
        active = next(b for b in first if b["callback_data"] == f"sw:{ctx['a']['id']}")
        self.assertTrue(active["text"].startswith("✅"))
        self.assertTrue(all(len(b["callback_data"].encode()) < 64 for b in first))
        self.assertTrue(any("🕓" in b["text"] and "notes" in b["text"] for b in first))
        second = [b for row in boards[1] for b in row]
        self.assertIn(f"sw:{ctx['d']['id']}", [b["callback_data"] for b in second])
        self.assertTrue(any("📦" in b["text"] for b in second))

    def test_tap_switches_and_edits_message(self):
        async def step(fake, path, ctx, harness):
            fake.push_callback(f"sw:{ctx['b']['id']}")
            await wait_for(lambda: fake.edits)

        fake, path, ctx = run_bridge(step, self.projects)
        self.assertEqual(db.get_active_session(path)["id"], ctx["b"]["id"])
        text = fake.edits[-1]["text"]
        for needle in ("Switched to", "web-api", "opus", "no jobs running", str(config.ALLOWED_ROOT)):
            self.assertIn(needle, text)

    def test_unauthorized_tap_and_missing_project(self):
        async def step(fake, path, ctx, harness):
            fake.push_callback(f"sw:{ctx['b']['id']}", user_id=999)
            fake.push_callback("sw:gone00")
            await wait_for(lambda: fake.edits)

        fake, path, ctx = run_bridge(step, self.projects)
        self.assertEqual(db.get_active_session(path)["id"], ctx["a"]["id"])  # the stranger's tap did nothing
        self.assertEqual(len(fake.edits), 1)
        self.assertIn("no longer exists", fake.edits[0]["text"])

    def test_fuzzy_switch(self):
        sessions = [{"id": "aa1111", "name": "web-dashboard"}, {"id": "bb2222", "name": "web-api"}, {"id": "cc3333", "name": "Notes"}]
        m = Harness.match_projects
        self.assertEqual([s["id"] for s in m("bb2222", sessions)], ["bb2222"])
        self.assertEqual([s["id"] for s in m("NOTES", sessions)], ["cc3333"])
        self.assertEqual([s["id"] for s in m("web-d", sessions)], ["aa1111"])
        self.assertEqual([s["id"] for s in m("aa", sessions)], ["aa1111"])
        self.assertEqual([s["id"] for s in m("dash", sessions)], ["aa1111"])
        self.assertEqual(len(m("web", sessions)), 2)
        self.assertEqual(m("zzz", sessions), [])

    def test_switch_command_unique_ambiguous_none_and_alias(self):
        async def step(fake, path, ctx, harness):
            fake.push("/switch api")
            await wait_for(lambda: db.get_active_session(path)["id"] == ctx["b"]["id"])
            fake.push("/switch web")
            await wait_for(lambda: sum(1 for m in fake.sent if m.get("reply_markup")) >= 1)
            fake.push("/switch zzz")
            await wait_for(lambda: sum(1 for m in fake.sent if m.get("reply_markup")) >= 2)
            fake.push(f"/use {ctx['a']['id']}")
            await wait_for(lambda: db.get_active_session(path)["id"] == ctx["a"]["id"])
            fake.push("/where")
            await wait_for(lambda: any(t.startswith("<b>Active") or "Active:" in t for t in fake.texts()))

        fake, path, ctx = run_bridge(step, self.projects)
        boards = [m for m in fake.sent if m.get("reply_markup")]
        ambiguous = [b["callback_data"] for row in boards[0]["reply_markup"]["inline_keyboard"] for b in row]
        self.assertEqual(sorted(ambiguous), sorted([f"sw:{ctx['a']['id']}", f"sw:{ctx['b']['id']}"]))
        self.assertIn("Several projects match", boards[0]["text"])
        self.assertIn("No project matches", boards[1]["text"])
        self.assertTrue(any("Switched to" in t and "web-api" in t for t in fake.texts()))
        self.assertTrue(any("Active:" in t and "web-dashboard" in t for t in fake.texts()))

    def test_switch_shows_running_jobs(self):
        harness = Harness(mock.MagicMock(), "42", "7")
        harness.current["p1"] = mock.MagicMock()
        harness.queues["p1"] = [object(), object()]
        self.assertEqual(harness.job_summary("p1"), "1 job running, 2 queued")
        self.assertEqual(harness.job_summary("p2"), "no jobs running")


if __name__ == "__main__":
    unittest.main()
