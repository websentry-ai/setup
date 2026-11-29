import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.conftest import tool_module

setup = tool_module("antigravity/hooks", "setup")

FOREIGN = {"lint": {"enabled": True, "PreToolUse": [{"matcher": "run_command", "hooks": [
    {"type": "command", "command": "./scripts/lint.sh", "timeout": 10}]}]}}
MDM_ENTRY = {"enabled": True, "Stop": [{"type": "command", "command": "/opt/unbound/antigravity/unbound.py"}]}


class AntigravitySetupTestCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        patcher = patch("pathlib.Path.home", return_value=self.home)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.hooks_json = self.home / ".gemini" / "config" / "hooks.json"
        self.script = self.home / ".gemini" / "antigravity-hooks" / "unbound.py"

    def write_hooks(self, doc):
        self.hooks_json.parent.mkdir(parents=True, exist_ok=True)
        self.hooks_json.write_text(json.dumps(doc))

    def read_hooks(self):
        return json.loads(self.hooks_json.read_text())


class ConfigureTests(AntigravitySetupTestCase):
    def test_a_fresh_install_registers_every_event_with_the_approval_sized_pretool_timeout(self):
        with patch.object(setup.platform, "system", return_value="Darwin"):
            self.assertTrue(setup.configure_antigravity_hooks())
        entry = self.read_hooks()["unbound"]
        cmd = str(self.script)
        self.assertIs(entry["enabled"], True)
        self.assertEqual(entry["PreToolUse"], [{"matcher": "*", "hooks": [
            {"type": "command", "command": cmd, "timeout": 15000}]}])
        self.assertEqual(entry["PostToolUse"][0]["hooks"][0]["timeout"], 60)
        for event in ("PreInvocation", "Stop", "SessionStart"):
            self.assertEqual(entry[event], [{"type": "command", "command": cmd, "timeout": 60}])

    def test_reinstalling_changes_nothing_and_keeps_the_users_hooks(self):
        self.write_hooks(FOREIGN)
        self.assertTrue(setup.configure_antigravity_hooks())
        first = self.hooks_json.read_bytes()
        self.assertTrue(setup.configure_antigravity_hooks())
        self.assertEqual(self.hooks_json.read_bytes(), first)
        self.assertEqual(self.read_hooks()["lint"], FOREIGN["lint"])

    def test_a_malformed_or_non_object_file_is_left_untouched(self):
        for raw in ("{not json", "[]"):
            with self.subTest(raw=raw):
                self.hooks_json.parent.mkdir(parents=True, exist_ok=True)
                self.hooks_json.write_text(raw)
                self.assertFalse(setup.configure_antigravity_hooks())
                self.assertEqual(self.hooks_json.read_text(), raw)

    def test_windows_runs_the_hook_through_the_py_launcher_with_the_path_quoted(self):
        with patch.object(setup.platform, "system", return_value="Windows"), \
                patch.object(setup.shutil, "which", return_value="C:\\Windows\\py.exe"):
            self.assertEqual(setup.hook_command(), f'py -3 "{self.script}"')
        with patch.object(setup.platform, "system", return_value="Windows"), \
                patch.object(setup.shutil, "which", return_value=None):
            self.assertEqual(setup.hook_command(), f'python "{self.script}"')


class ClearTests(AntigravitySetupTestCase):
    def test_clear_removes_only_our_entry_and_script(self):
        self.write_hooks(FOREIGN)
        self.assertTrue(setup.configure_antigravity_hooks())
        self.script.parent.mkdir(parents=True, exist_ok=True)
        self.script.write_text("# hook\n")
        self.assertTrue(setup.clear_setup())
        self.assertEqual(self.read_hooks(), FOREIGN)
        self.assertFalse(self.script.exists())

    def test_clear_on_a_clean_home_succeeds_and_creates_nothing(self):
        self.assertTrue(setup.clear_setup())
        self.assertFalse((self.home / ".gemini").exists())

    def test_clear_leaves_an_mdm_entry_alone(self):
        self.write_hooks({"unbound": MDM_ENTRY})
        self.assertTrue(setup.clear_setup())
        self.assertEqual(self.read_hooks(), {"unbound": MDM_ENTRY})


class MdmConflictTests(AntigravitySetupTestCase):
    def test_only_an_entry_running_a_hook_outside_this_users_install_is_mdm(self):
        self.assertFalse(setup.check_enterprise_hooks_conflict())
        self.write_hooks(FOREIGN)
        self.assertFalse(setup.check_enterprise_hooks_conflict())
        self.assertTrue(setup.configure_antigravity_hooks())
        self.assertFalse(setup.check_enterprise_hooks_conflict())
        self.write_hooks({"unbound": MDM_ENTRY})
        self.assertTrue(setup.check_enterprise_hooks_conflict())
        self.hooks_json.write_text("{not json")
        self.assertFalse(setup.check_enterprise_hooks_conflict())

    def test_main_exits_3_under_mdm(self):
        self.write_hooks({"unbound": MDM_ENTRY})
        with patch.object(sys, "argv", ["setup.py", "--api-key", "k"]), \
                self.assertRaises(SystemExit) as raised:
            setup.main()
        self.assertEqual(raised.exception.code, 3)


class MainTests(AntigravitySetupTestCase):
    def test_main_installs_and_reports_antigravity(self):
        def fake_download(url, dest, gateway_url=None):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text("# hook\n")
            return True

        with patch.object(sys, "argv", ["setup.py", "--api-key", "k"]), \
                patch.object(setup, "download_file", side_effect=fake_download), \
                patch.object(setup, "install_macos_certificates"), \
                patch.object(setup, "get_device_identifier", return_value=None), \
                patch.object(setup, "notify_setup_complete") as notify:
            self.assertTrue(setup.main())
        self.assertIn("unbound", self.read_hooks())
        config = json.loads((self.home / ".unbound" / "config.json").read_text())
        self.assertEqual(config["api_key"], "k")
        self.assertEqual(notify.call_args.args[1], "antigravity")
        self.assertEqual(notify.call_args.kwargs["install_mode"], "user")
        self.assertEqual(notify.call_args.kwargs["install_state"], "fresh")


if __name__ == "__main__":
    unittest.main()
