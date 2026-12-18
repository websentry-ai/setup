"""The browser extension installer: host files, the host itself, and removal of the old Chrome policy entry."""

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
OURS = f"{SETUP.EXTENSION_ID};https://clients2.google.com/service/update2/crx"
MERGE = {"PolicyListMultipleSourceMergeList": ["ExtensionInstallForcelist"]}
OTHER = "aeblfdkhhhdcdjpifhhbdiojplfjncoa;https://clients2.google.com/service/update2/crx"


class TestWithoutOldEntry:
    def test_removes_our_entry_and_keeps_the_admins_entries_and_other_policies(self):
        before = {"ExtensionInstallForcelist": [OTHER, OURS], "PolicyListMultipleSourceMergeList": ["URLBlocklist"],
                  "HomepageLocation": "https://example.com"}
        after = SETUP.without_old_entry(before, drop_merge=True)
        assert after == {**before, "ExtensionInstallForcelist": [OTHER]}
        assert before["ExtensionInstallForcelist"] == [OTHER, OURS], "the input is not changed"

    def test_a_list_left_empty_is_dropped(self):
        assert SETUP.without_old_entry({"ExtensionInstallForcelist": [OURS], **MERGE}, drop_merge=True) == {}

    def test_the_merge_entry_stays_unless_asked(self):
        assert SETUP.without_old_entry({"ExtensionInstallForcelist": [OURS], **MERGE}, drop_merge=False) == MERGE

    def test_a_value_of_the_wrong_type_is_left_alone(self):
        junk = {"ExtensionInstallForcelist": "junk", "PolicyListMultipleSourceMergeList": 7}
        assert SETUP.without_old_entry(junk, drop_merge=True) == junk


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


class TestRemoveOldPolicy:
    """Clear removes only the Linux file an older setup created for itself: setup's file name, plus the marker that
    setup left. An old entry anywhere else is the same string the org would set, so it stays."""

    @pytest.fixture
    def marker(self, tmp_path, monkeypatch):
        path = tmp_path / "host" / "merge-list-added"
        path.parent.mkdir()
        monkeypatch.setattr(SETUP, "_merge_marker", lambda system: path)
        path.write_text("")
        return path

    @pytest.fixture
    def ours(self, tmp_path, monkeypatch):
        path = tmp_path / "managed" / "unbound-browser-extension.json"
        path.parent.mkdir()
        monkeypatch.setattr(SETUP, "LINUX_POLICY", path)
        return path

    def test_linux_file_of_the_older_setup_goes_away(self, ours, marker):
        ours.write_text(json.dumps({"ExtensionInstallForcelist": [OURS], **MERGE}))
        assert SETUP.remove_old_policy("linux") is True
        assert not ours.exists()
        assert SETUP.remove_old_policy("linux") is False

    def test_linux_keeps_anything_else_in_setups_own_file(self, ours, marker):
        ours.write_text(json.dumps({"ExtensionInstallForcelist": [OTHER, OURS], "HomepageLocation": "x", **MERGE}))
        assert SETUP.remove_old_policy("linux") is True
        assert json.loads(ours.read_text()) == {"ExtensionInstallForcelist": [OTHER], "HomepageLocation": "x"}

    def test_without_the_marker_a_file_at_setups_name_is_the_orgs(self, ours, marker):
        """An org may manage a file at the same path on a device the older setup never ran on."""
        marker.unlink()
        policy = {"ExtensionInstallForcelist": [OURS], **MERGE}
        ours.write_text(json.dumps(policy))
        assert SETUP.remove_old_policy("linux") is False
        assert json.loads(ours.read_text()) == policy

    def test_linux_never_edits_another_policy_file(self, ours, marker):
        orgs = {"ExtensionInstallForcelist": [OTHER, OURS], **MERGE}
        (ours.parent / "org.json").write_text(json.dumps(orgs))
        assert SETUP.remove_old_policy("linux") is False
        assert json.loads((ours.parent / "org.json").read_text()) == orgs

    @pytest.mark.parametrize("system", ["darwin", "windows"])
    def test_macos_and_windows_policy_is_never_touched(self, monkeypatch, marker, system):
        """There the old entry shares the managed plist or the HKLM key with the org's own policy."""
        touched = []
        monkeypatch.setattr(SETUP, "_write_file", lambda *a: touched.append(a))
        monkeypatch.setattr(SETUP.subprocess, "run", lambda *a, **k: touched.append(a))
        assert SETUP.remove_old_policy(system) is False
        assert touched == []

    def test_an_unreadable_file_is_left_alone(self, ours, marker):
        ours.write_text("not json")
        with pytest.raises(ValueError):
            SETUP.remove_old_policy("linux")
        assert ours.read_text() == "not json"


class TestClearWarnsAboutAForcedExtension:
    def _clear(self, monkeypatch, capsys, plist):
        monkeypatch.setattr(SETUP, "check_admin_privileges", lambda: True)
        monkeypatch.setattr(SETUP, "_system", lambda: "darwin")
        monkeypatch.setattr(SETUP, "remove_old_policy", lambda system: False)
        monkeypatch.setattr(SETUP, "remove_host", lambda system: True)
        monkeypatch.setattr(SETUP, "MAC_POLICY", plist)
        assert SETUP.clear_setup() is True
        return capsys.readouterr().out

    def test_says_where_chrome_still_forces_it(self, tmp_path, monkeypatch, capsys):
        plist = tmp_path / "com.google.Chrome.plist"
        plist.write_bytes(plistlib.dumps({"ExtensionInstallForcelist": [OTHER, OURS]}))
        out = self._clear(monkeypatch, capsys, plist)
        assert f"still force-installs the Unbound extension from {plist}" in out
        assert plistlib.loads(plist.read_bytes()) == {"ExtensionInstallForcelist": [OTHER, OURS]}, "only reads"

    @pytest.mark.parametrize("content", [None, b"not a plist", plistlib.dumps({"ExtensionInstallForcelist": [OTHER]})])
    def test_quiet_when_nothing_forces_it(self, tmp_path, monkeypatch, capsys, content):
        plist = tmp_path / "com.google.Chrome.plist"
        if content is not None:
            plist.write_bytes(content)
        assert "force-installs" not in self._clear(monkeypatch, capsys, plist)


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


class TestOutput:
    def _quiet(self, monkeypatch, argv, changed):
        monkeypatch.setattr(SETUP, "check_admin_privileges", lambda: True)
        monkeypatch.setattr(SETUP, "_system", lambda: "linux")
        monkeypatch.setattr(SETUP, "install_host", lambda system: changed)
        monkeypatch.setattr(SETUP, "remove_host", lambda system: changed)
        monkeypatch.setattr(SETUP, "remove_old_policy", lambda system: changed)
        monkeypatch.setattr(SETUP, "DEBUG", False)
        monkeypatch.setattr(SETUP.sys, "argv", ["setup.py"] + argv)
        return SETUP.main()

    def test_an_install_prints_one_line(self, monkeypatch, capsys):
        assert self._quiet(monkeypatch, [], changed=True) is True
        assert capsys.readouterr().out == "✅ Unbound extension host installed\n"

    def test_an_install_never_touches_chrome_or_its_policy(self, monkeypatch):
        """The org's MDM or Google Admin owns the policy now, and no run may close the user's browser."""
        touched = []
        monkeypatch.setattr(SETUP.subprocess, "run", lambda cmd, **kw: touched.append(cmd))
        self._quiet(monkeypatch, [], changed=True)
        monkeypatch.setattr(SETUP, "remove_old_policy", lambda system: touched.append("policy"))
        assert SETUP.main() is True
        assert touched == []

    def test_a_clear_prints_one_line_only_when_it_removed_something(self, monkeypatch, capsys):
        assert self._quiet(monkeypatch, ["--clear"], changed=True) is True
        assert capsys.readouterr().out == "✅ Unbound extension host removed\n"
        assert self._quiet(monkeypatch, ["--clear"], changed=False) is True
        assert capsys.readouterr().out == ""
