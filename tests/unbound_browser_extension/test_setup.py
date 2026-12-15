"""The browser extension installer: Chrome policy edits, host files, and the host itself."""

import json
import os
import plistlib
import struct
import subprocess
import sys
import types
from unittest.mock import patch

import pytest

from tests.conftest import load_module

SETUP = load_module("unbound-browser-extension/setup.py")
OURS = SETUP.FORCELIST_ENTRY
OTHER = "aeblfdkhhhdcdjpifhhbdiojplfjncoa;https://clients2.google.com/service/update2/crx"


class TestApplyPolicy:
    def test_adds_the_entry_and_merges_with_cloud_policy(self):
        assert SETUP.apply_policy({}, True) == {
            "ExtensionInstallForcelist": [OURS],
            "PolicyListMultipleSourceMergeList": ["ExtensionInstallForcelist"],
        }

    def test_keeps_the_admins_entries_and_other_policies(self):
        before = {"ExtensionInstallForcelist": [OTHER], "PolicyListMultipleSourceMergeList": ["URLBlocklist"],
                  "HomepageLocation": "https://intranet"}
        after = SETUP.apply_policy(before, True)
        assert after["ExtensionInstallForcelist"] == [OTHER, OURS]
        assert after["PolicyListMultipleSourceMergeList"] == ["URLBlocklist", "ExtensionInstallForcelist"]
        assert after["HomepageLocation"] == "https://intranet"
        assert before["ExtensionInstallForcelist"] == [OTHER], "the input must not be changed"

    def test_adding_twice_changes_nothing(self):
        once = SETUP.apply_policy({}, True)
        assert SETUP.apply_policy(once, True) == once
        # An entry written without the update URL is still ours.
        bare = {"ExtensionInstallForcelist": [SETUP.EXTENSION_ID],
                "PolicyListMultipleSourceMergeList": ["ExtensionInstallForcelist"]}
        assert SETUP.apply_policy(bare, True) == bare

    def test_removing_leaves_only_what_was_there_before(self):
        before = {"ExtensionInstallForcelist": [OTHER], "HomepageLocation": "https://intranet"}
        assert SETUP.apply_policy(SETUP.apply_policy(before, True), False, drop_merge=True) == before
        assert SETUP.apply_policy(SETUP.apply_policy({}, True), False, drop_merge=True) == {}

    def test_removing_keeps_a_merge_entry_this_setup_did_not_add(self):
        admins = {"ExtensionInstallForcelist": [OURS], "PolicyListMultipleSourceMergeList": ["ExtensionInstallForcelist"]}
        assert SETUP.apply_policy(admins, False) == {"PolicyListMultipleSourceMergeList": ["ExtensionInstallForcelist"]}

    def test_a_value_of_the_wrong_type_is_replaced_not_crashed_on(self):
        assert SETUP.apply_policy({"ExtensionInstallForcelist": "junk"}, True)["ExtensionInstallForcelist"] == [OURS]


class TestHostFiles:
    def test_mac_host_runs_directly_on_the_setup_python(self):
        files = {str(p): (data, mode) for p, data, mode in SETUP.host_files("darwin", "/opt/homebrew/bin/python3")}
        script, mode = files["/Library/Application Support/Unbound/BrowserExtension/unbound_host.py"]
        assert script.startswith(b"#!/opt/homebrew/bin/python3\n") and mode == 0o755
        manifest = json.loads(files["/Library/Google/Chrome/NativeMessagingHosts/com.unbound.host.json"][0])
        assert manifest == {
            "name": "com.unbound.host",
            "description": "Unbound native messaging host",
            "path": "/Library/Application Support/Unbound/BrowserExtension/unbound_host.py",
            "type": "stdio",
            "allowed_origins": ["chrome-extension://dhmncefokekbnfblnlcdappkednipdlc/"],
        }

    def test_linux_uses_chromes_system_folder(self):
        paths = [str(p) for p, _, _ in SETUP.host_files("linux", "/usr/bin/python3")]
        assert paths == ["/opt/unbound/browser-extension/unbound_host.py",
                         "/etc/opt/chrome/native-messaging-hosts/com.unbound.host.json"]

    def test_windows_launcher_never_echoes_into_chromes_stream(self, monkeypatch):
        monkeypatch.setenv("ProgramW6432", r"C:\Program Files")
        files = {p.name: data for p, data, _ in SETUP.host_files("windows", r"C:\Python312\python.exe")}
        bat = files["unbound_host.bat"].decode()
        script = str(SETUP.host_dir("windows") / "unbound_host.py")
        assert bat == (f'@if exist "C:\\Python312\\python.exe" ("C:\\Python312\\python.exe" "{script}" %*) '
                       f'else (py -3 "{script}" %*)\r\n')
        assert json.loads(files["com.unbound.host.json"])["path"].endswith("unbound_host.bat")
        assert not files["unbound_host.py"].startswith(b"#!")

    def test_a_python_path_a_shebang_cannot_hold_falls_back(self, monkeypatch):
        monkeypatch.setattr(SETUP, "_admin_owned", lambda path, system: True)
        monkeypatch.setattr(SETUP.sys, "executable", "/Applications/My Python/bin/python3")
        assert SETUP.host_python("darwin") == "/usr/bin/python3"
        monkeypatch.setattr(SETUP.sys, "executable", "/usr/local/bin/python3")
        assert SETUP.host_python("darwin") == "/usr/local/bin/python3"

    def test_windows_pins_only_a_program_files_python(self, monkeypatch):
        monkeypatch.setenv("ProgramW6432", r"C:\Program Files")
        monkeypatch.setenv("ProgramFiles", r"C:\Program Files")
        monkeypatch.delenv("ProgramFiles(x86)", raising=False)
        for exe, want in ((r"C:\Program Files\Python312\python.exe", r"C:\Program Files\Python312\python.exe"),
                          (r"C:\Python312\python.exe", ""),
                          (r"C:\Program Files Evil\python.exe", ""),
                          (r"C:\Users\me\AppData\Local\Programs\Python\python.exe", "")):
            monkeypatch.setattr(SETUP.sys, "executable", exe)
            assert SETUP.host_python("windows") == want

    def test_windows_without_a_trusted_python_runs_each_users_py(self, monkeypatch):
        monkeypatch.setenv("ProgramW6432", r"C:\Program Files")
        files = {p.name: data for p, data, _ in SETUP.host_files("windows", "")}
        script = str(SETUP.host_dir("windows") / "unbound_host.py")
        assert files["unbound_host.bat"].decode() == f'@py -3 "{script}" %*\r\n'

    def test_a_python_its_user_can_edit_falls_back(self, monkeypatch):
        monkeypatch.setattr(SETUP, "_admin_owned", lambda path, system: False)
        monkeypatch.setattr(SETUP.sys, "executable", "/opt/homebrew/bin/python3")
        assert SETUP.host_python("darwin") == "/usr/bin/python3"

    def test_apples_python_uses_the_usr_bin_shim(self, monkeypatch):
        monkeypatch.setattr(SETUP, "_admin_owned", lambda path, system: True)
        monkeypatch.setattr(SETUP.sys, "executable", "/Library/Developer/CommandLineTools/usr/bin/python3")
        assert SETUP.host_python("darwin") == "/usr/bin/python3"

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX owners")
    def test_admin_owned_means_root_owns_the_file_and_every_folder_above(self, tmp_path):
        assert SETUP._admin_owned("/bin/sh", "linux")
        mine = tmp_path / "python3"
        mine.write_text("")
        assert not SETUP._admin_owned(str(mine), "linux")
        assert not SETUP._admin_owned(str(tmp_path / "missing"), "linux")


def _ask_host(tmp_path, config):
    home = tmp_path / "home"
    (home / ".unbound").mkdir(parents=True)
    if config is not None:
        (home / ".unbound" / "config.json").write_text(config)
    host = tmp_path / "unbound_host.py"
    host.write_text(SETUP.HOST_SOURCE)
    message = json.dumps({"type": "get_key"}).encode()
    out = subprocess.run([sys.executable, str(host), "chrome-extension://x/"],
                         input=struct.pack("=I", len(message)) + message,
                         capture_output=True, timeout=30, env={"HOME": str(home), "USERPROFILE": str(home)}).stdout
    (length,) = struct.unpack("=I", out[:4])
    return json.loads(out[4:4 + length])


class TestHost:
    def test_returns_the_device_token_and_the_default_gateway(self, tmp_path):
        reply = _ask_host(tmp_path, json.dumps({"device_token": "tok", "api_key": "old"}))
        assert reply == {"ok": True, "api_key": "tok", "gateway_url": "https://api.getunbound.ai"}

    def test_reads_older_configs_and_their_gateway(self, tmp_path):
        reply = _ask_host(tmp_path, json.dumps({"api_key": "key", "gateway_url": "https://gw.acme"}))
        assert reply == {"ok": True, "api_key": "key", "gateway_url": "https://gw.acme"}

    @pytest.mark.parametrize("config, error", [
        (None, "config unreadable: FileNotFoundError"),
        ("not json", "config unreadable: JSONDecodeError"),
        ("[]", "config unreadable: not an object"),
        ("{}", "no api_key in config"),
    ])
    def test_says_why_when_there_is_no_key(self, tmp_path, config, error):
        assert _ask_host(tmp_path, config) == {"ok": False, "error": error}


class TestPolicyFiles:
    @pytest.fixture(autouse=True)
    def _marker(self, tmp_path, monkeypatch):
        monkeypatch.setattr(SETUP, "_merge_marker", lambda system: tmp_path / "merge-list-added")

    def test_mac_keeps_the_rest_of_an_existing_plist(self, tmp_path, monkeypatch):
        path = tmp_path / "com.google.Chrome.plist"
        path.write_bytes(plistlib.dumps({"ExtensionInstallForcelist": [OTHER], "BookmarkBarEnabled": True}))
        monkeypatch.setattr(SETUP, "MAC_POLICY", path)
        with patch.object(SETUP.subprocess, "run") as run:
            assert SETUP.set_policy("darwin", True) is True
            assert SETUP.set_policy("darwin", True) is False
        assert run.call_args[0][0] == ["killall", "cfprefsd"]
        written = plistlib.loads(path.read_bytes())
        assert written["ExtensionInstallForcelist"] == [OTHER, OURS] and written["BookmarkBarEnabled"] is True
        with patch.object(SETUP.subprocess, "run"):
            assert SETUP.set_policy("darwin", False) is True
        assert plistlib.loads(path.read_bytes())["ExtensionInstallForcelist"] == [OTHER]

    def test_linux_file_is_ours_and_goes_away_on_clear(self, tmp_path, monkeypatch):
        path = tmp_path / "managed" / "unbound-browser-extension.json"
        monkeypatch.setattr(SETUP, "LINUX_POLICY", path)
        assert SETUP.set_policy("linux", True) is True
        assert json.loads(path.read_text())["ExtensionInstallForcelist"] == [OURS]
        assert SETUP.set_policy("linux", False) is True
        assert not path.exists()
        assert SETUP.set_policy("linux", False) is False

    def test_clear_keeps_a_merge_entry_the_admin_set(self, tmp_path, monkeypatch):
        path = tmp_path / "com.google.Chrome.plist"
        path.write_bytes(plistlib.dumps({"PolicyListMultipleSourceMergeList": ["ExtensionInstallForcelist"]}))
        monkeypatch.setattr(SETUP, "MAC_POLICY", path)
        with patch.object(SETUP.subprocess, "run"):
            SETUP.set_policy("darwin", True)
            assert not (tmp_path / "merge-list-added").exists()
            SETUP.set_policy("darwin", False)
        assert plistlib.loads(path.read_bytes()) == {"PolicyListMultipleSourceMergeList": ["ExtensionInstallForcelist"]}

    def test_linux_adds_to_the_file_chrome_reads_the_list_from(self, tmp_path, monkeypatch):
        managed = tmp_path / "managed"
        managed.mkdir()
        ours = managed / "unbound-browser-extension.json"
        monkeypatch.setattr(SETUP, "LINUX_POLICY", ours)
        (managed / "a.json").write_text(json.dumps({"ExtensionInstallForcelist": ["aaaa"]}))
        (managed / "z.json").write_text(json.dumps({"ExtensionInstallForcelist": [OTHER], "HomepageLocation": "x"}))
        (managed / "broken.json").write_text("not json")
        assert SETUP.set_policy("linux", True) is True
        assert json.loads((managed / "z.json").read_text()) == {"ExtensionInstallForcelist": [OTHER, OURS],
                                                                "HomepageLocation": "x"}
        assert json.loads((managed / "a.json").read_text()) == {"ExtensionInstallForcelist": ["aaaa"]}
        assert json.loads(ours.read_text()) == {"PolicyListMultipleSourceMergeList": ["ExtensionInstallForcelist"]}
        assert SETUP.set_policy("linux", True) is False
        assert SETUP.set_policy("linux", False) is True
        assert json.loads((managed / "z.json").read_text()) == {"ExtensionInstallForcelist": [OTHER],
                                                                "HomepageLocation": "x"}
        assert not ours.exists() and (managed / "broken.json").read_text() == "not json"

    def test_linux_clear_drops_the_merge_entry_only_from_the_file_setup_put_it_in(self, tmp_path, monkeypatch):
        managed = tmp_path / "managed"
        managed.mkdir()
        monkeypatch.setattr(SETUP, "LINUX_POLICY", managed / "unbound-browser-extension.json")
        admins = {"PolicyListMultipleSourceMergeList": ["ExtensionInstallForcelist"]}
        (managed / "a.json").write_text(json.dumps(admins))
        (managed / "b.json").write_text(json.dumps({"PolicyListMultipleSourceMergeList": ["URLBlocklist"],
                                                    "ExtensionInstallForcelist": [OTHER]}))
        assert SETUP.set_policy("linux", True) is True
        assert (tmp_path / "merge-list-added").read_text() == str(managed / "b.json")
        assert SETUP.set_policy("linux", False) is True
        assert json.loads((managed / "b.json").read_text()) == {"PolicyListMultipleSourceMergeList": ["URLBlocklist"],
                                                                "ExtensionInstallForcelist": [OTHER]}
        assert json.loads((managed / "a.json").read_text()) == admins

    def test_an_unreadable_policy_file_is_left_alone(self, tmp_path, monkeypatch):
        path = tmp_path / "com.google.Chrome.plist"
        path.write_bytes(b"not a plist")
        monkeypatch.setattr(SETUP, "MAC_POLICY", path)
        with pytest.raises(Exception):
            SETUP.set_policy("darwin", True)
        assert path.read_bytes() == b"not a plist"


class TestBinaryHost:
    def test_with_a_binary_only_the_manifest_is_written_and_it_names_the_binary(self):
        files = SETUP.host_files("darwin", "/usr/bin/python3", binary="/opt/unbound/current/unbound-hook/unbound-hook")
        assert [path for path, _data, _mode in files] == [SETUP.manifest_path("darwin")]
        assert json.loads(files[0][1])["path"] == "/opt/unbound/current/unbound-hook/unbound-hook"

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX owners")
    def test_refuses_a_binary_users_can_write(self, tmp_path, monkeypatch):
        monkeypatch.setattr(SETUP, "host_dir", lambda system: tmp_path / "host")
        monkeypatch.setattr(SETUP, "manifest_path", lambda system: tmp_path / "nmh" / "com.unbound.host.json")
        binary = tmp_path / "unbound-hook"
        binary.write_text("")
        with pytest.raises(OSError, match="not owned by root"):
            SETUP.install_host("linux", binary=str(binary))
        assert not (tmp_path / "nmh").exists()


    @pytest.mark.parametrize("weak", [
        "/opt/unbound/1.0/unbound-hook",   # the folder that holds the real binary
        "/opt/unbound/1.0",
        "/opt/unbound/current",            # the symlink the manifest path goes through
        "/opt/unbound",
    ])
    def test_a_root_owned_binary_under_a_folder_users_can_write_is_refused(self, tmp_path, monkeypatch, weak):
        link = "/opt/unbound/current/unbound-hook/unbound-hook"
        real = "/opt/unbound/1.0/unbound-hook/unbound-hook"
        owned = types.SimpleNamespace(st_uid=0, st_gid=0, st_mode=0o755)
        loose = types.SimpleNamespace(st_uid=0, st_gid=0, st_mode=0o777)
        fake_os = types.SimpleNamespace(
            stat=lambda p: loose if str(p) == weak else owned,
            path=types.SimpleNamespace(realpath=lambda p: real if str(p) == link else str(p)))
        monkeypatch.setattr(SETUP, "manifest_path", lambda system: tmp_path / "nmh" / "com.unbound.host.json")
        monkeypatch.setattr(SETUP, "os", fake_os)
        with pytest.raises(OSError, match="not owned by root"):
            SETUP.install_host("darwin", binary=link)
        assert not (tmp_path / "nmh").exists()
        fake_os.stat = lambda p: owned
        assert SETUP._admin_owned(link, "darwin")


class TestHostInstall:
    @pytest.mark.skipif(sys.platform != "win32", reason="Windows ACLs")
    def test_windows_host_folder_users_could_write_is_locked(self, tmp_path):
        folder = tmp_path / "Unbound" / "BrowserExtension"
        folder.mkdir(parents=True)
        subprocess.run(["icacls", str(folder), "/grant", "*S-1-5-32-545:(OI)(CI)F", "*S-1-1-0:(OI)(CI)M"], check=True,
                       capture_output=True)
        SETUP._lock_windows_host_dir(folder)
        acl = subprocess.run(["icacls", str(folder)], check=True, capture_output=True, text=True).stdout
        users = [line for line in acl.splitlines() if "Users" in line or "Everyone" in line]
        assert users and all("(RX)" in line and "(F)" not in line and "(M)" not in line for line in users), acl

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows junctions")
    def test_windows_host_folder_that_is_a_junction_is_refused(self, tmp_path):
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (tmp_path / "Unbound").mkdir()
        subprocess.run(["cmd", "/c", "mklink", "/J", str(tmp_path / "Unbound" / "BrowserExtension"), str(elsewhere)],
                       check=True, capture_output=True)
        with pytest.raises(OSError):
            SETUP._lock_windows_host_dir(tmp_path / "Unbound" / "BrowserExtension")

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX owners")
    def test_refuses_a_host_folder_users_can_write(self, tmp_path, monkeypatch):
        monkeypatch.setattr(SETUP, "host_dir", lambda system: tmp_path / "host")
        monkeypatch.setattr(SETUP, "manifest_path", lambda system: tmp_path / "nmh" / "com.unbound.host.json")
        with pytest.raises(OSError):
            SETUP.install_host("linux")
        assert not (tmp_path / "host" / "unbound_host.py").exists()

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
    def test_a_link_planted_at_the_temp_name_is_never_written_through(self, tmp_path):
        victim = tmp_path / "victim"
        victim.write_text("keep")
        target = tmp_path / "unbound_host.py"
        (tmp_path / f"unbound_host.py.{os.getpid()}.tmp").symlink_to(victim)
        assert SETUP._write_file(target, b"host", 0o755) is True
        assert victim.read_text() == "keep" and target.read_bytes() == b"host"


class TestWriteConfig:
    def test_merges_the_token_and_drops_leftover_bytes(self, tmp_path):
        (tmp_path / ".unbound").mkdir()
        old = {"discovery_key": "d", "note": "x" * 500}
        (tmp_path / ".unbound" / "config.json").write_text(json.dumps({**old, "api_key": "stale"}))
        assert SETUP._write_config(tmp_path, "tok", "https://gw.acme") is True
        config = json.loads((tmp_path / ".unbound" / "config.json").read_text())
        assert config == {**old, "device_token": "tok", "gateway_url": "https://gw.acme"}

    @pytest.mark.parametrize("text", ['{"discovery_key": "d"', "[1, 2]", "null"])
    def test_leaves_a_file_that_is_not_a_json_object_alone(self, tmp_path, text):
        (tmp_path / ".unbound").mkdir()
        (tmp_path / ".unbound" / "config.json").write_text(text)
        assert SETUP._write_config(tmp_path, "tok", None) is False
        assert (tmp_path / ".unbound" / "config.json").read_text() == text

    @pytest.mark.parametrize("text", ["", "  \n"])
    def test_fills_an_empty_file(self, tmp_path, text):
        (tmp_path / ".unbound").mkdir()
        (tmp_path / ".unbound" / "config.json").write_text(text)
        assert SETUP._write_config(tmp_path, "tok", None) is True
        assert json.loads((tmp_path / ".unbound" / "config.json").read_text()) == {"device_token": "tok"}

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows folder pin")
    def test_windows_pinned_folder_cannot_be_swapped(self, tmp_path):
        folder = tmp_path / ".unbound"
        folder.mkdir()
        pin = SETUP._pin_windows_dir(str(folder))
        try:
            with pytest.raises(OSError):
                folder.rename(tmp_path / "moved")
        finally:
            SETUP._kernel32().CloseHandle(pin)
        folder.rename(tmp_path / "moved")

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows junctions")
    def test_windows_pin_refuses_a_junction(self, tmp_path):
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        subprocess.run(["cmd", "/c", "mklink", "/J", str(tmp_path / ".unbound"), str(elsewhere)], check=True,
                       capture_output=True)
        with pytest.raises(OSError):
            SETUP._pin_windows_dir(str(tmp_path / ".unbound"))

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX ownership")
    def test_ownership_repair_never_walks_through_a_linked_unbound(self, tmp_path, monkeypatch):
        chowned = []
        monkeypatch.setattr(SETUP.pwd, "getpwnam", lambda name: type("U", (), {"pw_uid": 12345, "pw_gid": 12345}))
        monkeypatch.setattr(SETUP.os, "fchown", lambda fd, uid, gid: chowned.append(SETUP.os.fstat(fd).st_ino))
        target = tmp_path / "service"
        target.mkdir()
        (target / "config.json").write_text("{}")
        home = tmp_path / "home"
        home.mkdir()
        (home / ".unbound").symlink_to(target)
        SETUP._repair_user_ownership("someone", home)
        assert chowned == []
        (home / ".unbound").unlink()
        (home / ".unbound").mkdir()
        (home / ".unbound" / "config.json").write_text("{}")
        SETUP._repair_user_ownership("someone", home)
        assert chowned == [(home / ".unbound").stat().st_ino, (home / ".unbound" / "config.json").stat().st_ino]

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows junctions")
    def test_windows_refuses_a_junction_in_the_users_home(self, tmp_path):
        home, elsewhere = tmp_path / "home", tmp_path / "elsewhere"
        home.mkdir()
        elsewhere.mkdir()
        subprocess.run(["cmd", "/c", "mklink", "/J", str(home / ".unbound"), str(elsewhere)], check=True,
                       capture_output=True)
        assert SETUP._write_config(home, "tok", None) is False
        assert not (elsewhere / "config.json").exists()

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows admin write")
    def test_windows_refuses_a_hard_linked_config(self, tmp_path):
        (tmp_path / ".unbound").mkdir()
        protected = tmp_path / "protected.txt"
        protected.write_text("keep")
        os.link(protected, tmp_path / ".unbound" / "config.json")
        assert SETUP._write_config(tmp_path, "tok", None) is False
        assert protected.read_text() == "keep"


class TestRestartChrome:
    def _restart(self, monkeypatch, running, quit_works=True, euid=501):
        calls = []
        state = {"running": running}

        def run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[0] == "pgrep":
                return subprocess.CompletedProcess(cmd, 0 if state["running"] else 1)
            if "osascript" in cmd and quit_works:
                state["running"] = False
            return subprocess.CompletedProcess(cmd, 0)

        monkeypatch.setattr(SETUP, "_system", lambda: "darwin")
        monkeypatch.setattr(SETUP.os, "geteuid", lambda: euid)
        monkeypatch.setattr(SETUP, "_console_user", lambda: "alice")
        monkeypatch.setattr(SETUP.pwd, "getpwnam", lambda u: types.SimpleNamespace(pw_uid=501))
        monkeypatch.setattr(SETUP.time, "sleep", lambda s: None)
        monkeypatch.setattr(SETUP.subprocess, "run", run)
        return SETUP.restart_chrome(), calls

    def test_quits_and_reopens_with_the_users_tabs(self, monkeypatch):
        ok, calls = self._restart(monkeypatch, running=True)
        assert ok
        assert ["osascript", "-e", 'quit app "Google Chrome"'] in calls
        assert calls[-1] == ["open", "-a", "Google Chrome", "--args", "--restore-last-session"]

    def test_root_quits_chrome_as_the_user_and_never_reopens_it(self, monkeypatch, capsys):
        ok, calls = self._restart(monkeypatch, running=True, euid=0)
        assert ok
        assert ["launchctl", "asuser", "501", "sudo", "-u", "alice", "osascript", "-e", 'quit app "Google Chrome"'] in calls
        assert not any("open" in part for c in calls for part in c if part != "osascript")
        assert "Open it again" in capsys.readouterr().out

    def test_chrome_not_running_is_left_closed(self, monkeypatch):
        ok, calls = self._restart(monkeypatch, running=False)
        assert ok and all(c[0] == "pgrep" for c in calls)

    def test_a_chrome_that_will_not_quit_is_never_reopened_or_killed(self, monkeypatch, capsys):
        ok, calls = self._restart(monkeypatch, running=True, quit_works=False)
        assert not ok
        assert not any(c[0] in ("open", "killall", "pkill") for c in calls)
        assert "next time it restarts" in capsys.readouterr().out

    def test_other_systems_just_say_so(self, monkeypatch, capsys):
        monkeypatch.setattr(SETUP, "_system", lambda: "windows")
        with patch.object(SETUP.subprocess, "run") as run:
            assert SETUP.restart_chrome() is False
        run.assert_not_called()
        assert "next time it restarts" in capsys.readouterr().out


class TestOutput:
    def _quiet(self, monkeypatch, argv, changed, restarts=None):
        monkeypatch.setattr(SETUP, "check_admin_privileges", lambda: True)
        monkeypatch.setattr(SETUP, "_system", lambda: "linux")
        monkeypatch.setattr(SETUP, "install_host", lambda system: changed)
        monkeypatch.setattr(SETUP, "remove_host", lambda system: changed)
        monkeypatch.setattr(SETUP, "set_policy", lambda system, add: changed)
        monkeypatch.setattr(SETUP, "restart_chrome", lambda: (restarts if restarts is not None else []).append(changed))
        monkeypatch.setattr(SETUP, "DEBUG", False)
        monkeypatch.setattr(SETUP.sys, "argv", ["setup.py"] + argv)
        return SETUP.main()

    def test_an_install_prints_one_line(self, monkeypatch, capsys):
        assert self._quiet(monkeypatch, [], changed=True) is True
        assert capsys.readouterr().out == "✅ Unbound extension installed\n"

    def test_chrome_is_quit_only_when_the_policy_changed(self, monkeypatch):
        restarts = []
        self._quiet(monkeypatch, [], changed=True, restarts=restarts)
        self._quiet(monkeypatch, [], changed=False, restarts=restarts)
        assert restarts == [True], "a run that finds the extension already set up must leave Chrome open"

    def test_a_clear_prints_one_line_only_when_it_removed_something(self, monkeypatch, capsys):
        assert self._quiet(monkeypatch, ["--clear"], changed=True) is True
        assert capsys.readouterr().out == "✅ Unbound extension removed\n"
        assert self._quiet(monkeypatch, ["--clear"], changed=False) is True
        assert capsys.readouterr().out == ""
