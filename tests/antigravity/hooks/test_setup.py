import json
import os
import shutil
import stat
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from types import SimpleNamespace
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

    def test_a_hooks_file_saved_with_a_bom_keeps_the_users_hooks(self):
        self.hooks_json.parent.mkdir(parents=True)
        self.hooks_json.write_bytes(b"\xef\xbb\xbf" + json.dumps(FOREIGN).encode())
        self.assertTrue(setup.configure_antigravity_hooks())
        self.assertEqual(self.read_hooks()["lint"], FOREIGN["lint"])

    def test_a_malformed_or_non_object_file_is_left_untouched(self):
        for raw in ("{not json", "[]"):
            with self.subTest(raw=raw):
                self.hooks_json.parent.mkdir(parents=True, exist_ok=True)
                self.hooks_json.write_text(raw)
                self.assertFalse(setup.configure_antigravity_hooks())
                self.assertEqual(self.hooks_json.read_text(), raw)

    def test_a_home_path_with_a_space_is_shell_quoted_and_still_ours(self):
        with patch("pathlib.Path.home", return_value=Path("/Users/Jane Doe")), \
                patch.object(setup.platform, "system", return_value="Darwin"):
            command = setup.hook_command()
            self.assertEqual(command, "'/Users/Jane Doe/.gemini/antigravity-hooks/unbound.py'")
            self.assertTrue(setup._is_our_user_entry(setup.build_hook_entry(command)))

    def test_a_home_path_with_an_apostrophe_is_still_ours(self):
        with patch("pathlib.Path.home", return_value=Path("/Users/O'Neil")), \
                patch.object(setup.platform, "system", return_value="Darwin"):
            command = setup.hook_command()
            self.assertNotIn(str(setup.hook_script_path()), command)
            self.assertTrue(setup._is_our_user_entry(setup.build_hook_entry(command)))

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


class CallbackStateTests(unittest.TestCase):
    def test_only_the_redirect_carrying_this_runs_state_is_accepted(self):
        codes = []

        def hit(url):
            try:
                with urllib.request.urlopen(url, timeout=30) as resp:
                    codes.append(resp.getcode())
            except urllib.error.HTTPError as e:
                codes.append(e.code)

        def fake_browser_open(target):
            callback_url = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(target).query))["callback_url"]
            base = callback_url.split("?")[0]
            time.sleep(0.05)
            hit(f"{base}?api_key=planted")
            hit(f"{base}?state=wrong&api_key=planted")
            hit(callback_url.replace("/callback", "/other") + "&api_key=planted")
            hit(f"{callback_url}&api_key=real")

        with patch("webbrowser.open", side_effect=fake_browser_open):
            result = setup.run_callback_server("https://example.com")
        self.assertEqual(codes, [400, 400, 400, 200])
        self.assertEqual(result["query"]["api_key"], "real")


class LinuxSerialTests(unittest.TestCase):
    def serial_for(self, dmidecode_out):
        def fake_run(cmd, **kwargs):
            self.assertNotIn("stderr", kwargs)
            return SimpleNamespace(returncode=0, stdout="host1\n" if cmd == ["hostname"] else dmidecode_out)

        with patch.object(setup.platform, "system", return_value="Linux"), \
                patch.object(setup.subprocess, "run", side_effect=fake_run), \
                patch.object(setup, "open", side_effect=OSError, create=True):
            return setup.get_device_identifier()

    def test_dmidecode_runs_and_a_placeholder_serial_falls_back_like_the_hook(self):
        self.assertEqual(self.serial_for("SERIAL1\n"), "SERIAL1")
        self.assertEqual(self.serial_for("Default string\n"), "host1")


class ConfigPermissionTests(AntigravitySetupTestCase):
    @unittest.skipUnless(hasattr(os, "fchmod"), "POSIX file modes")
    def test_an_existing_world_readable_config_is_tightened(self):
        config = self.home / ".unbound" / "config.json"
        config.parent.mkdir()
        config.write_text("{}")
        os.chmod(config, 0o644)
        self.assertTrue(setup.write_unbound_config("k"))
        self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)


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
