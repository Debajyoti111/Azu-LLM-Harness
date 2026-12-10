"""Unit tests for the SQLite session and cross-model context store."""

import tempfile
import unittest
from pathlib import Path

import tests.helpers  # noqa: F401  (isolated test config)

from harness.db import (
    append_message,
    clear_session_messages,
    create_session,
    delete_message_by_position,
    delete_session,
    end_active_session,
    format_prompt_with_context,
    get_active_session,
    get_messages,
    init_db,
    list_sessions,
    select_session,
)


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test_harness.db"
        init_db(db_path)

        s1 = create_session("Azu Manager", r"E:\Personal_Projects\Azu_Manager", db_path=db_path)
        s2 = create_session("Nifty Research", r"E:\Personal_Projects", db_path=db_path)
        assert len(s1["id"]) == 6 and len(s2["id"]) == 6 and s1["id"] != s2["id"]
        assert get_active_session(db_path)["id"] == s2["id"]

        append_message(s1["id"], "claude", "haiku", "Remember codename ALPHA", "OK", db_path=db_path)
        append_message(s1["id"], "antigravity", "gemini-4-hydrogen", "What codename?", "ALPHA", db_path=db_path)
        ctx = format_prompt_with_context(s1["id"], "Next step?", db_path=db_path)
        assert "ALPHA" in ctx and "claude/haiku" in ctx and "antigravity/gemini-4-hydrogen" in ctx

        assert select_session(s1["id"], db_path)["id"] == s1["id"]
        assert select_session("Nifty Research", db_path)["id"] == s2["id"]
        assert end_active_session(db_path)["id"] == s2["id"]
        assert get_active_session(db_path) is None

        assert delete_message_by_position(s1["id"], 1, db_path=db_path) is True
        assert len(get_messages(s1["id"], db_path=db_path)) == 1
        assert clear_session_messages(s1["id"], db_path=db_path) == 1
        assert len(list_sessions(db_path)) == 2
        assert delete_session(s1["id"], db_path=db_path) is not None
        assert len(list_sessions(db_path)) == 1
        print("[PASS] All SQLite session & context tests passed.")
    return 0


class DbSessionScriptTest(unittest.TestCase):
    def test_session_and_context_flow(self):
        self.assertEqual(main(), 0)


if __name__ == "__main__":
    raise SystemExit(main())
