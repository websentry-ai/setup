import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.conftest import load_module

mdm = load_module("antigravity/hooks/mdm/setup.py")

FOREIGN = {"lint": {"enabled": True, "PreToolUse": [{"matcher": "run_command", "hooks": [
    {"type": "command", "command": "./scripts/lint.sh", "timeout": 10}]}]}}
SCRIPT = "print('hook')\n"


def _as_caller(_username, fn, *args, **kwargs):
    """_run_as_user without the fork: runs fn here and returns None on failure, as the real one does."""
    try:
        return fn(*args, **kwargs)
    except Exception:
        return None


class MdmTestCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        patcher = patch.object(mdm, "_run_as_user", side_effect=_as_caller)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.hooks_json = self.home / ".gemini" / "config" / "hooks.json"
        self.script = self.home / ".gemini" / "antigravity-hooks" / "unbound.py"

    def write_hooks(self, doc):
        self.hooks_json.parent.mkdir(parents=True, exist_ok=True)
        self.hooks_json.write_text(json.dumps(doc))

    def read_hooks(self):
        return json.loads(self.hooks_json.read_text())

    def install(self):
        return mdm.install_hooks_for_user("alice", self.home, SCRIPT)


class InstallTests(MdmTestCase):
    def test_install_writes_the_script_and_our_entry_and_keeps_the_users_hooks(self):
        self.write_hooks(FOREIGN)
        with patch.object(mdm.platform, "system", return_value="Darwin"):
            self.assertTrue(self.install())
        self.assertEqual(self.script.read_text(), SCRIPT)
        self.assertEqual(stat.S_IMODE(self.script.stat().st_mode), 0o755)
        doc = self.read_hooks()
        self.assertEqual(doc["lint"], FOREIGN["lint"])
        entry = doc["unbound"]
        self.assertEqual(entry["PreToolUse"][0]["hooks"][0],
                         {"type": "command", "command": str(self.script), "timeout": 15000})
        for event in ("PreInvocation", "Stop", "SessionStart"):
            self.assertEqual(entry[event], [{"type": "command", "command": str(self.script), "timeout": 60}])

    def test_reinstalling_over_a_user_level_install_leaves_one_identical_entry(self):
        self.assertTrue(self.install())
        first = self.hooks_json.read_bytes()
        self.assertTrue(self.install())
        self.assertEqual(self.hooks_json.read_bytes(), first)
        self.assertEqual(list(self.read_hooks()), ["unbound"])

    def test_a_hooks_file_saved_with_a_bom_keeps_the_users_hooks(self):
        self.hooks_json.parent.mkdir(parents=True)
        self.hooks_json.write_bytes(b"\xef\xbb\xbf" + json.dumps(FOREIGN).encode())
        self.assertTrue(self.install())
        self.assertEqual(self.read_hooks()["lint"], FOREIGN["lint"])

    def test_a_symlinked_hooks_file_is_replaced_and_its_target_never_written(self):
        target = self.home / "elsewhere.json"
        target.write_text("{}")
        self.hooks_json.parent.mkdir(parents=True)
        self.hooks_json.symlink_to(target)
        self.assertTrue(self.install())
        self.assertEqual(target.read_text(), "{}")
        self.assertFalse(self.hooks_json.is_symlink())
        self.assertIn("unbound", self.read_hooks())

    def test_a_malformed_or_non_object_hooks_file_fails_that_user_and_is_left_untouched(self):
        for raw in ("{not json", "[]"):
            with self.subTest(raw=raw):
                self.hooks_json.parent.mkdir(parents=True, exist_ok=True)
                self.hooks_json.write_text(raw)
                self.assertFalse(self.install())
                self.assertEqual(self.hooks_json.read_text(), raw)
                self.assertFalse(self.script.exists())


class ClearTests(MdmTestCase):
    def test_clear_removes_our_entry_script_and_state_files_and_keeps_the_users_hooks(self):
        self.write_hooks(FOREIGN)
        self.assertTrue(self.install())
        for name in mdm.HOOK_STATE_FILES:
            (self.script.parent / name).write_text("x")
        self.assertEqual(mdm.clear_hooks_for_user("alice", self.home), "cleared")
        self.assertEqual(self.read_hooks(), FOREIGN)
        self.assertEqual(list(self.script.parent.iterdir()), [])
        self.assertEqual(mdm.clear_hooks_for_user("alice", self.home), "not_found")

    def test_clear_leaves_an_unbound_entry_that_runs_someone_elses_script(self):
        other = {"unbound": {"Stop": [{"type": "command", "command": "/opt/other/hook.py"}]}}
        self.write_hooks(other)
        self.assertEqual(mdm.clear_hooks_for_user("alice", self.home), "not_found")
        self.assertEqual(self.read_hooks(), other)

    def test_clear_on_a_clean_home_creates_nothing(self):
        self.assertEqual(mdm.clear_hooks_for_user("alice", self.home), "not_found")
        self.assertFalse((self.home / ".gemini").exists())


class InstallStateTests(MdmTestCase):
    def state(self):
        with patch.object(mdm, "get_all_user_homes", return_value=[("alice", self.home)]):
            return mdm.detect_install_state()

    def test_fresh_persisted_and_tampered(self):
        self.assertEqual(self.state(), "fresh")
        self.assertTrue(self.install())
        self.assertEqual(self.state(), "persisted")
        self.script.unlink()
        self.assertEqual(self.state(), "tampered")
        self.write_hooks(FOREIGN)
        self.script.write_text(SCRIPT)
        self.assertEqual(self.state(), "tampered")


class HardeningTests(MdmTestCase):
    @unittest.skipUnless(hasattr(os, "mkfifo"), "POSIX FIFOs")
    def test_a_hooks_file_that_is_a_fifo_fails_fast_instead_of_hanging(self):
        self.hooks_json.parent.mkdir(parents=True)
        os.mkfifo(self.hooks_json)
        self.assertFalse(self.install())
        with patch.object(mdm, "get_all_user_homes", return_value=[("alice", self.home)]):
            self.assertEqual(mdm.detect_install_state(), "fresh")

    @unittest.skipUnless(hasattr(os, "O_NOFOLLOW") and hasattr(os, "fchown"), "POSIX ownership")
    def test_ownership_repair_never_follows_a_symlinked_parent(self):
        elsewhere = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, elsewhere, ignore_errors=True)
        (elsewhere / "config.json").write_text("{}")
        user = SimpleNamespace(pw_uid=os.getuid() + 1, pw_gid=os.getgid())
        with patch.object(mdm.pwd, "getpwnam", return_value=user), patch.object(mdm.os, "fchown") as fchown:
            (self.home / ".unbound").symlink_to(elsewhere, target_is_directory=True)
            mdm._repair_user_ownership("alice", [self.home / ".unbound", self.home / ".unbound" / "config.json"])
            fchown.assert_not_called()
            (self.home / ".unbound").unlink()
            (self.home / ".unbound").mkdir()
            (self.home / ".unbound" / "config.json").write_text("{}")
            mdm._repair_user_ownership("alice", [self.home / ".unbound" / "config.json"])
            fchown.assert_called_once()

    def test_an_unbound_entry_running_another_script_is_left_alone(self):
        other = {"unbound": {"Stop": [{"type": "command", "command": "/opt/other/hook.py"}]}}
        self.write_hooks(other)
        self.assertFalse(self.install())
        self.assertEqual(self.read_hooks(), other)
        self.assertFalse(self.script.exists())

    def test_a_home_path_with_a_space_is_quoted_and_still_recognised_as_ours(self):
        script = Path("/Users/Jane Doe/.gemini/antigravity-hooks/unbound.py")
        with patch.object(mdm.platform, "system", return_value="Darwin"):
            command = mdm.hook_command(script)
        self.assertEqual(command, "'/Users/Jane Doe/.gemini/antigravity-hooks/unbound.py'")
        self.assertTrue(mdm._has_our_entry({"unbound": mdm.build_hook_entry(command)}, script))

    def test_a_home_path_with_an_apostrophe_is_still_recognised_as_ours(self):
        script = Path("/Users/O'Neil/.gemini/antigravity-hooks/unbound.py")
        with patch.object(mdm.platform, "system", return_value="Darwin"):
            command = mdm.hook_command(script)
        self.assertNotIn(str(script), command)
        self.assertTrue(mdm._has_our_entry({"unbound": mdm.build_hook_entry(command)}, script))

    def test_a_symlinked_config_json_is_replaced_and_its_target_never_written(self):
        target = self.home / "elsewhere.json"
        target.write_text("{}")
        (self.home / ".unbound").mkdir()
        (self.home / ".unbound" / "config.json").symlink_to(target)
        self.assertTrue(mdm.write_unbound_config_for_user("nosuchuser", self.home, "k"))
        self.assertEqual(target.read_text(), "{}")
        config = self.home / ".unbound" / "config.json"
        self.assertFalse(config.is_symlink())
        self.assertEqual(json.loads(config.read_text())["api_key"], "k")

    def test_the_linux_serial_probe_runs_dmidecode(self):
        with patch.object(mdm.platform, "system", return_value="Linux"), \
                patch.object(mdm.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout="SERIAL1\n")) as run:
            self.assertEqual(mdm.get_device_identifier(), "SERIAL1")
        self.assertNotIn("stderr", run.call_args.kwargs)

    def test_a_placeholder_linux_serial_falls_back_like_the_hook(self):
        def fake_run(cmd, **_kwargs):
            return SimpleNamespace(returncode=0, stdout="host1\n" if cmd == ["hostname"] else "Default string\n")

        with patch.object(mdm.platform, "system", return_value="Linux"), \
                patch.object(mdm.subprocess, "run", side_effect=fake_run), \
                patch.object(mdm, "open", side_effect=OSError, create=True):
            self.assertEqual(mdm.get_device_identifier(), "host1")


class KeyFetchTests(unittest.TestCase):
    def test_the_mdm_key_request_names_antigravity(self):
        with patch.object(mdm.time, "sleep"), \
                patch.object(mdm, "curl_with_auth", return_value=SimpleNamespace(stdout='{"api_key": "k"}\n200')) as curl:
            self.assertEqual(mdm.fetch_api_key_from_mdm("https://b", None, "admin", "SERIAL"), "k")
        self.assertIn("app_type=antigravity", curl.call_args.args[1][-1])


class MainTests(MdmTestCase):
    def run_main(self, config_ok=True):
        with patch.object(sys, "argv", ["setup.py", "--api-key", "admin"]), \
                patch.object(mdm, "check_admin_privileges", return_value=True), \
                patch.object(mdm, "get_device_identifier", return_value="SERIAL"), \
                patch.object(mdm, "fetch_api_key_from_mdm", return_value="k"), \
                patch.object(mdm, "_fetch_hook_script", return_value=SCRIPT), \
                patch.object(mdm, "get_all_user_homes", return_value=[("alice", self.home)]), \
                patch.object(mdm, "write_unbound_config_for_user", return_value=config_ok), \
                patch.object(mdm, "notify_setup_complete") as notify:
            return mdm.main(), notify

    def test_main_installs_for_every_user_and_reports_an_mdm_install(self):
        ok, notify = self.run_main()
        self.assertTrue(ok)
        self.assertIn("unbound", self.read_hooks())
        self.assertEqual(notify.call_args.args[1], "antigravity")
        self.assertEqual(notify.call_args.kwargs["install_mode"], "mdm")
        self.assertEqual(notify.call_args.kwargs["install_state"], "fresh")
        self.assertEqual(notify.call_args.kwargs["hook_hash"], hashlib.sha256(SCRIPT.encode()).hexdigest())

    def test_main_fails_and_does_not_report_when_a_user_fails(self):
        self.write_hooks([])
        ok, notify = self.run_main()
        self.assertFalse(ok)
        notify.assert_not_called()

    def test_main_says_why_it_failed_when_only_the_config_write_fails(self):
        with patch("builtins.print") as printed:
            ok, notify = self.run_main(config_ok=False)
        self.assertFalse(ok)
        notify.assert_not_called()
        self.assertIn(("Could not write ~/.unbound/config.json for every user",),
                      [c.args for c in printed.call_args_list])


if __name__ == "__main__":
    unittest.main()
