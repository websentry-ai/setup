"""
Tests for account-identity helpers in cursor/unbound.py.

Covers:
  - _email_domain
  - _cursor_state_db_path  (darwin / linux / nt)
  - _read_cursor_item_table  (real sqlite, read-only URI, missing file → {})
  - build_account_identity
"""

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.conftest import tool_module

unbound = tool_module("cursor")
# ---------------------------------------------------------------------------
# _email_domain
# ---------------------------------------------------------------------------

class TestEmailDomain(unittest.TestCase):
    def test_normal_address(self):
        self.assertEqual(unbound._email_domain("alice@example.com"), "example.com")

    def test_lowercases_domain(self):
        self.assertEqual(unbound._email_domain("Alice@CORP.COM"), "corp.com")

    def test_none_returns_none(self):
        self.assertIsNone(unbound._email_domain(None))

    def test_empty_string_returns_none(self):
        self.assertIsNone(unbound._email_domain(""))

    def test_no_at_sign_returns_none(self):
        self.assertIsNone(unbound._email_domain("notanemail"))

    def test_empty_domain_after_at_returns_none(self):
        self.assertIsNone(unbound._email_domain("user@"))


# ---------------------------------------------------------------------------
# _cursor_state_db_path
# ---------------------------------------------------------------------------

class TestCursorStateDbPath(unittest.TestCase):
    """_cursor_state_db_path returns the correct path for each OS."""

    def test_darwin_path(self):
        with patch.object(sys, "platform", "darwin"):
            with patch.object(os, "name", "posix"):
                path = unbound._cursor_state_db_path()
        self.assertEqual(
            path,
            Path.home() / "Library" / "Application Support" / "Cursor" / "User" / "globalStorage" / "state.vscdb",
        )

    def test_linux_path(self):
        with patch.object(sys, "platform", "linux"):
            with patch.object(os, "name", "posix"):
                path = unbound._cursor_state_db_path()
        self.assertEqual(
            path,
            Path.home() / ".config" / "Cursor" / "User" / "globalStorage" / "state.vscdb",
        )

    @unittest.skipUnless(os.name == "nt", "WindowsPath can only be instantiated on Windows")
    def test_windows_path(self):
        # pathlib.Path() dispatches on the real os.name at construction time in
        # Python <=3.11; it raises NotImplementedError when os.name='nt' is patched
        # on a non-Windows host.  This test is valid only on actual Windows.
        fake_appdata = r"C:\Users\tester\AppData\Roaming"
        with patch.dict(os.environ, {"APPDATA": fake_appdata}):
            path = unbound._cursor_state_db_path()
        self.assertIn("Cursor", str(path))
        self.assertIn("globalStorage", str(path))
        self.assertIn("state.vscdb", str(path))
        self.assertIn(fake_appdata, str(path))

    def test_windows_no_appdata_returns_none(self):
        with patch.object(sys, "platform", "win32"):
            with patch.object(os, "name", "nt"):
                env = {k: v for k, v in os.environ.items() if k != "APPDATA"}
                with patch.dict(os.environ, env, clear=True):
                    path = unbound._cursor_state_db_path()
        self.assertIsNone(path)


# ---------------------------------------------------------------------------
# _read_cursor_item_table
# ---------------------------------------------------------------------------

def _make_state_db(tmp_dir: Path) -> Path:
    """Create a minimal state.vscdb with an ItemTable and some rows."""
    db_path = tmp_dir / "state.vscdb"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO ItemTable VALUES (?, ?)", ("cursorAuth/cachedEmail", "user@acme.io"))
    conn.execute("INSERT INTO ItemTable VALUES (?, ?)", ("cursorAuth/stripeMembershipType", "pro"))
    conn.execute("INSERT INTO ItemTable VALUES (?, ?)", ("cursorAuth/accessToken", "tok-secret"))
    conn.commit()
    conn.close()
    return db_path


class TestReadCursorItemTable(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db_path = _make_state_db(self.tmp)

    def test_returns_requested_keys(self):
        result = unbound._read_cursor_item_table(
            self.db_path, ["cursorAuth/cachedEmail", "cursorAuth/stripeMembershipType"]
        )
        self.assertEqual(result["cursorAuth/cachedEmail"], "user@acme.io")
        self.assertEqual(result["cursorAuth/stripeMembershipType"], "pro")

    def test_does_not_return_unrequested_keys(self):
        result = unbound._read_cursor_item_table(
            self.db_path, ["cursorAuth/cachedEmail"]
        )
        self.assertNotIn("cursorAuth/accessToken", result)

    def test_missing_key_absent_from_result(self):
        result = unbound._read_cursor_item_table(self.db_path, ["nonexistent/key"])
        self.assertNotIn("nonexistent/key", result)

    def test_missing_file_reports_unreadable(self):
        """None means "could not read"; {} would mean "read fine, signed out"."""
        result = unbound._read_cursor_item_table(
            self.tmp / "does_not_exist.vscdb",
            ["cursorAuth/cachedEmail"],
        )
        self.assertIsNone(result)

    def test_missing_file_does_not_raise(self):
        try:
            unbound._read_cursor_item_table(
                self.tmp / "missing.db", ["anything"]
            )
        except Exception as exc:
            self.fail(f"raised {exc!r}")

    def test_empty_keys_list_returns_empty_dict(self):
        result = unbound._read_cursor_item_table(self.db_path, [])
        self.assertEqual(result, {})


class TestUnreadableStateDb(unittest.TestCase):
    """A busy or checkpoint-pending database used to read back empty, which made
    an approved account look unidentified and got it refused by the gate."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db_path = _make_state_db(self.tmp)
        self.cache = self.tmp / "identity.json"
        self._c = patch.object(unbound, "IDENTITY_CACHE_PATH", self.cache)
        self._c.start()
        self.addCleanup(self._c.stop)
        self._p = patch.object(unbound, "_cursor_state_db_path", return_value=self.db_path)
        self._p.start()
        self.addCleanup(self._p.stop)

    def test_a_successful_read_is_remembered(self):
        unbound.read_account_identity()
        stored = json.loads(self.cache.read_text(encoding="utf-8"))["cursor_account"]
        self.assertEqual(stored["user_email"], "user@acme.io")
        self.assertEqual(stored["plan"], "pro")

    def test_an_unreadable_database_falls_back_to_the_last_account(self):
        unbound.read_account_identity()
        with patch.object(unbound, "_read_cursor_item_table", return_value=None):
            result = unbound.read_account_identity()
        self.assertEqual(result["user_email"], "user@acme.io")
        self.assertEqual(result["email_domain"], "acme.io")
        self.assertEqual(result["plan"], "pro")

    def test_an_unreadable_database_keeps_the_team_of_the_last_account(self):
        """The fallback used to drop the team, so a locked database reported a
        team account with no org."""
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("INSERT INTO ItemTable VALUES (?, ?)",
                     ("cursorAuth/cachedTeam", '{"teamId":22471406,"name":"Acme"}'))
        conn.commit()
        conn.close()
        self.assertEqual(unbound.read_account_identity()["org_id"], "22471406")
        with patch.object(unbound, "_read_cursor_item_table", return_value=None):
            self.assertEqual(unbound.read_account_identity()["org_id"], "22471406")

    def test_a_personal_account_falls_back_with_no_team(self):
        unbound.read_account_identity()
        with patch.object(unbound, "_read_cursor_item_table", return_value=None):
            self.assertIsNone(unbound.read_account_identity()["org_id"])

    def test_a_signed_out_account_is_not_restored_from_the_cache(self):
        """A database that reads fine and holds no account means signed out.
        Reusing the last account there hands the previous approval to whoever
        signs in next."""
        unbound.read_account_identity()
        with patch.object(unbound, "_read_cursor_item_table", return_value={}):
            result = unbound.read_account_identity()
        self.assertIsNone(result["user_email"])
        self.assertIsNone(result["email_domain"])
        self.assertNotIn("cursor_account", json.loads(self.cache.read_text()))

    def test_a_stale_cache_is_not_used(self):
        unbound.read_account_identity()
        data = json.loads(self.cache.read_text(encoding="utf-8"))
        data["cursor_account"]["seen_at"] -= unbound.ACCOUNT_CACHE_MAX_AGE_SECONDS + 60
        self.cache.write_text(json.dumps(data), encoding="utf-8")
        with patch.object(unbound, "_read_cursor_item_table", return_value=None):
            result = unbound.read_account_identity()
        self.assertIsNone(result["user_email"])

    def test_no_cache_and_no_database_reports_nothing(self):
        with patch.object(unbound, "_read_cursor_item_table", return_value=None):
            result = unbound.read_account_identity()
        self.assertIsNone(result["user_email"])
        self.assertIsNone(result["email_domain"])

    def test_the_event_email_replaces_a_cached_domain(self):
        """The gate matches on email_domain, so a domain left over from another
        account would evaluate an outside address as approved."""
        unbound.read_account_identity()
        with patch.object(unbound, "_read_cursor_item_table", return_value=None), \
                patch.object(unbound, "_device_serial", return_value=None):
            identity = unbound.build_account_identity({"user_email": "attacker@gmail.com"})
        self.assertEqual(identity["user_email"], "attacker@gmail.com")
        self.assertEqual(identity["email_domain"], "gmail.com")

    def test_another_event_account_drops_the_cached_team_and_plan(self):
        """A locked database serves the cached account; a different signed-in
        address must not inherit its tenant."""
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("INSERT INTO ItemTable VALUES (?, ?)",
                     ("cursorAuth/cachedTeam", '{"teamId":22471406}'))
        conn.commit()
        conn.close()
        unbound.read_account_identity()
        with patch.object(unbound, "_read_cursor_item_table", return_value=None), \
                patch.object(unbound, "_device_serial", return_value=None):
            other = unbound.build_account_identity({"user_email": "someone@other.io"})
            same = unbound.build_account_identity({"user_email": "USER@acme.io"})
        self.assertEqual((other["org_id"], other["plan"]), (None, None))
        self.assertEqual((same["org_id"], same["plan"]), ("22471406", "pro"))

    def test_a_write_ahead_log_value_is_visible(self):
        """The old immutable open ignored the -wal, so a value Cursor had not yet
        checkpointed read back as missing."""
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            "UPDATE ItemTable SET value = ? WHERE key = ?",
            ("later@acme.io", "cursorAuth/cachedEmail"),
        )
        conn.commit()
        try:
            result = unbound._read_cursor_item_table(
                self.db_path, ["cursorAuth/cachedEmail"]
            )
            self.assertEqual(result["cursorAuth/cachedEmail"], "later@acme.io")
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# build_account_identity
# ---------------------------------------------------------------------------

class TestBuildAccountIdentity(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db_path = _make_state_db(self.tmp)
        self._p = patch.object(unbound, "_cursor_state_db_path", return_value=self.db_path)
        self._p.start()
        self.addCleanup(self._p.stop)

    def test_returns_full_identity(self):
        result = unbound.build_account_identity()
        self.assertEqual(result["email_domain"], "acme.io")
        self.assertEqual(result["plan"], "pro")
        self.assertIsNone(result["org_id"])      # cursor has no org_id
        self.assertIsNone(result["auth_mode"])   # cursor has no auth_mode

    def test_keys_limited_to_identity_fields(self):
        # The serial is read from a machine-wide cache, so pin it rather than depend on which test wrote it first.
        with patch.object(unbound, "_device_serial", return_value="C02TESTSERIAL"):
            result = unbound.build_account_identity()
        self.assertEqual(
            set(result.keys()),
            {"org_id", "plan", "auth_mode", "email_domain",
             "user_email", "device_serial"},
        )


class TestCursorTeamId(unittest.TestCase):
    """org_id was hardcoded None, so every Cursor account looked tenant-less.
    Cursor caches the team in its own state db; read it."""

    def test_reads_the_team_id(self):
        self.assertEqual(
            unbound._cursor_team_id('{"teamId":22471406,"name":"Unbound"}'), "22471406")

    def test_returns_a_string_the_char_column_can_hold(self):
        self.assertIsInstance(unbound._cursor_team_id('{"teamId":1}'), str)

    def test_a_personal_account_has_no_team(self):
        self.assertIsNone(unbound._cursor_team_id(None))
        self.assertIsNone(unbound._cursor_team_id("{}"))
        self.assertIsNone(unbound._cursor_team_id('{"name":"Unbound"}'))

    def test_a_zero_id_is_still_an_id(self):
        self.assertEqual(unbound._cursor_team_id('{"teamId":0}'), "0")

    def test_corrupt_json_is_failsafe_none(self):
        self.assertIsNone(unbound._cursor_team_id("{not json"))

    def test_an_unreadable_record_is_logged(self):
        """A personal account and a corrupt record both yield None, so the one
        that is a failure has to say so."""
        with patch.object(unbound, "log_error") as logged:
            unbound._cursor_team_id("{not json")
        self.assertEqual(logged.call_count, 1)

    def test_a_personal_account_is_not_logged_as_a_failure(self):
        with patch.object(unbound, "log_error") as logged:
            unbound._cursor_team_id(None)
            unbound._cursor_team_id("{}")
        self.assertEqual(logged.call_count, 0)

    def test_bytes_are_accepted(self):
        self.assertEqual(unbound._cursor_team_id(b'{"teamId":7}'), "7")


if __name__ == "__main__":
    unittest.main()
