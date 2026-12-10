"""Projects root: config defaults/overrides, /create folders and temp project placement."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import ROOT, WORKSPACE, temp_db

from harness import config, db, engine, telegram_bridge
from harness.telegram_api import TelegramClient

_ROOT_VARS = ("HARNESS_PROJECTS_ROOT", "ALLOWED_UNATTENDED_ROOT", "SCRATCH_ROOT", "DEFAULT_PROJECT_DIR")
_PROBE = (
    "import json, os\n"
    "from harness import config\n"
    "print(json.dumps({k: str(getattr(config, k)) for k in "
    "('PROJECTS_ROOT', 'ALLOWED_ROOT', 'SCRATCH_ROOT', 'DEFAULT_PROJECT_DIR')}"
    " | {'env': os.environ['ALLOWED_UNATTENDED_ROOT']}))\n"
)


def load_config(**env_overrides):
    """Import harness.config in a fresh process. Blank values beat whatever the real .env says."""
    env = {**os.environ, **{k: "" for k in _ROOT_VARS}, **env_overrides}
    out = subprocess.run([sys.executable, "-c", _PROBE], cwd=str(ROOT), env=env, capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


class ConfigRootTests(unittest.TestCase):
    def test_default_root_when_env_unset(self):
        cfg = load_config()
        expected = str(Path(r"E:\Personal_Projects").resolve())
        self.assertEqual(cfg["PROJECTS_ROOT"], expected)
        self.assertEqual(cfg["ALLOWED_ROOT"], expected)
        self.assertEqual(cfg["DEFAULT_PROJECT_DIR"], expected)
        self.assertEqual(cfg["SCRATCH_ROOT"], str(Path(expected) / "_harness_tmp"))
        self.assertEqual(cfg["env"], expected)  # exported for the hook and worker processes

    def test_projects_root_override_moves_everything(self):
        other = Path(tempfile.mkdtemp(prefix="harness-root-")).resolve()
        cfg = load_config(HARNESS_PROJECTS_ROOT=str(other))
        self.assertEqual(cfg["PROJECTS_ROOT"], str(other))
        self.assertEqual(cfg["ALLOWED_ROOT"], str(other))
        self.assertEqual(cfg["DEFAULT_PROJECT_DIR"], str(other))
        self.assertEqual(cfg["SCRATCH_ROOT"], str(other / "_harness_tmp"))
        self.assertEqual(cfg["env"], str(other))

    def test_allowed_root_is_still_an_override(self):
        other = Path(tempfile.mkdtemp(prefix="harness-root-")).resolve()
        narrow = other / "only-here"
        cfg = load_config(HARNESS_PROJECTS_ROOT=str(other), ALLOWED_UNATTENDED_ROOT=str(narrow))
        self.assertEqual(cfg["PROJECTS_ROOT"], str(other))
        self.assertEqual(cfg["ALLOWED_ROOT"], str(narrow.resolve()))
        self.assertEqual(cfg["env"], str(narrow))


class CreateProjectTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="harness-projects-", dir=WORKSPACE)).resolve()
        self.db_path = temp_db()
        db.init_db(self.db_path)
        patches = [
            mock.patch.object(config, "PROJECTS_ROOT", self.root),
            mock.patch.object(db, "DEFAULT_DB_PATH", self.db_path),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.harness = telegram_bridge.Harness(TelegramClient("TOKEN", api_base="http://127.0.0.1:9"), "42", user_id="7")
        self.said: list[str] = []

        async def say(text, *args, **kwargs):
            self.said.append(text)

        self.harness.say = say

    def create(self, arg):
        asyncio.run(self.harness.cmd_create(arg))

    def test_create_makes_folder_under_root(self):
        self.create("foo")
        self.assertTrue((self.root / "foo").is_dir())
        active = db.get_active_session(self.db_path)
        self.assertEqual(Path(active["project_dir"]).resolve(), self.root / "foo")

    def test_create_reuses_existing_folder(self):
        (self.root / "bar").mkdir()
        (self.root / "bar" / "keep.txt").write_text("x")
        self.create("bar")
        self.assertTrue((self.root / "bar" / "keep.txt").is_file())
        self.assertEqual(Path(db.get_active_session(self.db_path)["project_dir"]).resolve(), self.root / "bar")

    def test_create_rejects_escaping_names(self):
        for bad in ("../x", "..", "a/b", "a\\b", "C:evil"):
            self.said.clear()
            self.create(bad)
            self.assertTrue(self.said and "can't be used" in self.said[-1], (bad, self.said))
        self.assertIsNone(db.get_active_session(self.db_path))
        self.assertFalse((self.root.parent / "x").exists())

    def test_explicit_folder_form_still_works(self):
        target = self.root / "elsewhere"
        target.mkdir()
        self.create(f"named {target}")
        active = db.get_active_session(self.db_path)
        self.assertEqual(active["name"], "named")
        self.assertEqual(Path(active["project_dir"]).resolve(), target)


class TempProjectTests(unittest.TestCase):
    def test_temp_project_folder_is_inside_projects_root(self):
        path = temp_db()
        db.init_db(path)
        session = engine.create_temp_project(db_path=path)
        folder = Path(session["project_dir"]).resolve()
        self.assertTrue(folder.is_dir())
        folder.relative_to(config.SCRATCH_ROOT)  # raises if not inside
        folder.relative_to(config.PROJECTS_ROOT)


if __name__ == "__main__":
    unittest.main()
