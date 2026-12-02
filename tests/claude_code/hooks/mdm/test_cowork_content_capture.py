"""MDM onboarding turns on Cowork content capture in Claude Desktop's managed config unless --skip-cowork is passed.

Each OS writer runs for real against a sandbox path: the plist or JSON file is read, merged and
replaced on disk, and only reg.exe and killall are faked. Every failure must come back as
"skipped" so the rest of setup goes on.
"""
import json
import os
import plistlib
import sys
from types import SimpleNamespace

import pytest

from tests.conftest import load_module

mdm = load_module("claude-code/hooks/mdm/setup.py")

WANTED = '["userPrompts","assistantResponses","toolDetails"]'
USER_HIVE = "HKEY_USERS\\S-1-5-21-1-1001"


@pytest.fixture
def homes(tmp_path, monkeypatch):
    home = tmp_path / "home" / "alice"
    home.mkdir(parents=True)
    managed = tmp_path / "managed"
    managed.mkdir(mode=0o755)
    managed.chmod(0o755)
    monkeypatch.setattr(mdm, "get_all_user_homes", lambda: [("alice", str(home))])
    monkeypatch.setattr(mdm, "get_managed_settings_dir", lambda: managed)
    return home


def _mark_ours():
    """What a run that wrote the value leaves behind."""
    mdm._cowork_marker().write_bytes(b"")


@pytest.fixture
def mac(tmp_path, monkeypatch, homes):
    prefs = tmp_path / "Managed Preferences"
    prefs.mkdir()
    prefs.chmod(0o755)
    target = prefs / "com.anthropic.claudefordesktop.plist"
    calls = []
    monkeypatch.setattr(mdm, "MAC_CLAUDE_DESKTOP_PLIST", target)
    monkeypatch.setattr(mdm.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(mdm.subprocess, "run",
                        lambda cmd, **k: calls.append(cmd) or SimpleNamespace(returncode=0, stdout="", stderr=""))
    return SimpleNamespace(target=target, prefs=prefs, home=homes, calls=calls)


def _plist(path):
    return plistlib.loads(path.read_bytes())


def _local_3p(home, system):
    rel = {"Darwin": "Library/Application Support/Claude-3p/configLibrary",
           "Linux": ".config/Claude-3p/configLibrary"}[system]
    (home / rel).mkdir(parents=True)


# --- macOS ---------------------------------------------------------------------------------------

def test_mac_creates_the_plist_when_absent(mac):
    assert mdm.configure_cowork_content_capture() == "configured"
    assert _plist(mac.target) == {"otlpContentCapture": WANTED}
    assert oct(mac.target.stat().st_mode & 0o777) == "0o644"
    assert ["killall", "cfprefsd"] in mac.calls


def test_mac_creates_the_folder_when_absent(mac):
    mac.prefs.rmdir()
    assert mdm.configure_cowork_content_capture() == "configured"
    assert _plist(mac.target)["otlpContentCapture"] == WANTED


def test_mac_keeps_the_admin_keys_already_there(mac):
    mac.target.write_bytes(plistlib.dumps({"disableAutoUpdates": True}))
    assert mdm.configure_cowork_content_capture() == "configured"
    assert _plist(mac.target) == {"disableAutoUpdates": True, "otlpContentCapture": WANTED}


def test_mac_keeps_a_binary_plist_binary(mac):
    mac.target.write_bytes(plistlib.dumps({"disableAutoUpdates": True}, fmt=plistlib.FMT_BINARY))
    assert mdm.configure_cowork_content_capture() == "configured"
    assert mac.target.read_bytes().startswith(b"bplist")


def test_mac_an_empty_string_counts_as_unset(mac):
    mac.target.write_bytes(plistlib.dumps({"otlpContentCapture": ""}))
    assert mdm.configure_cowork_content_capture() == "configured"
    assert _plist(mac.target)["otlpContentCapture"] == WANTED


@pytest.mark.parametrize("value", [
    WANTED,
    '["toolDetails", "userPrompts", "assistantResponses"]',
    ["userPrompts", "assistantResponses", "toolDetails"],
], ids=["same-string", "reordered-string", "native-array"])
def test_mac_leaves_the_same_value_untouched(mac, value):
    mac.target.write_bytes(plistlib.dumps({"otlpContentCapture": value}))
    before = mac.target.read_bytes()
    assert mdm.configure_cowork_content_capture() == "unchanged"
    assert mac.target.read_bytes() == before
    assert mac.calls == []


@pytest.mark.parametrize("value", ['["userPrompts","toolDetails"]', "[]", "not json"],
                         ids=["other-categories", "explicitly-off", "garbage"])
def test_mac_never_overrides_an_admin_value(mac, value):
    mac.target.write_bytes(plistlib.dumps({"otlpContentCapture": value}))
    before = mac.target.read_bytes()
    assert mdm.configure_cowork_content_capture() == "skipped"
    assert mac.target.read_bytes() == before


def test_mac_a_corrupt_plist_is_left_alone(mac):
    mac.target.write_bytes(b"not a plist")
    assert mdm.configure_cowork_content_capture() == "skipped"
    assert mac.target.read_bytes() == b"not a plist"


def test_mac_a_symlinked_plist_is_refused(mac, tmp_path):
    elsewhere = tmp_path / "elsewhere.plist"
    elsewhere.write_bytes(plistlib.dumps({"disableAutoUpdates": True}))
    mac.target.symlink_to(elsewhere)
    before = elsewhere.read_bytes()
    assert mdm.configure_cowork_content_capture() == "skipped"
    assert mac.target.is_symlink() and elsewhere.read_bytes() == before


def test_mac_a_folder_others_can_write_is_refused(mac):
    mac.prefs.chmod(0o777)
    assert mdm.configure_cowork_content_capture() == "skipped"
    assert not mac.target.exists()


def test_mac_a_permission_error_skips_and_leaves_no_staged_file(mac, monkeypatch):
    mac.target.write_bytes(plistlib.dumps({"disableAutoUpdates": True}))
    before = mac.target.read_bytes()

    def denied(*a, **k):
        raise PermissionError("Operation not permitted")
    monkeypatch.setattr(mdm.os, "replace", denied)
    assert mdm.configure_cowork_content_capture() == "skipped"
    assert mac.target.read_bytes() == before
    assert [p.name for p in mac.prefs.iterdir()] == [mac.target.name]


def test_mac_an_unreadable_plist_skips(mac):
    if os.geteuid() == 0:
        pytest.skip("root reads any file")
    mac.target.write_bytes(plistlib.dumps({}))
    mac.target.chmod(0o000)
    try:
        assert mdm.configure_cowork_content_capture() == "skipped"
    finally:
        mac.target.chmod(0o644)


def test_mac_a_write_that_does_not_stick_is_reported(mac, monkeypatch):
    monkeypatch.setattr(mdm, "_replace_root_owned_file", lambda target, data: None)
    assert mdm.configure_cowork_content_capture() == "skipped"


def test_mac_a_per_user_profile_alone_is_left_to_the_admin(mac):
    user_dir = mac.prefs / "alice"
    user_dir.mkdir()
    (user_dir / mac.target.name).write_bytes(plistlib.dumps({"disableAutoUpdates": True}))
    assert mdm.configure_cowork_content_capture() == "skipped"
    assert not mac.target.exists()


def test_mac_local_third_party_settings_warn_but_still_write(mac, capsys):
    _local_3p(mac.home, "Darwin")
    mac.target.write_bytes(plistlib.dumps({"disableAutoUpdates": True}))
    assert mdm.configure_cowork_content_capture() == "configured"
    assert _plist(mac.target)["otlpContentCapture"] == WANTED
    assert "ignores its local third-party settings" in capsys.readouterr().out


def test_mac_no_warning_when_already_in_managed_mode(mac, capsys):
    _local_3p(mac.home, "Darwin")
    mac.target.write_bytes(plistlib.dumps({"inferenceProvider": "bedrock"}))
    assert mdm.configure_cowork_content_capture() == "configured"
    assert _plist(mac.target) == {"inferenceProvider": "bedrock", "otlpContentCapture": WANTED}
    assert "third-party" not in capsys.readouterr().out


# --- Linux ---------------------------------------------------------------------------------------

@pytest.fixture
def linux(tmp_path, monkeypatch, homes):
    etc = tmp_path / "etc"
    etc.mkdir()
    etc.chmod(0o755)
    target = etc / "claude-desktop" / "managed-settings.json"
    monkeypatch.setattr(mdm, "LINUX_CLAUDE_DESKTOP_SETTINGS", target)
    monkeypatch.setattr(mdm.platform, "system", lambda: "Linux")
    return SimpleNamespace(target=target, home=homes)


def test_linux_creates_the_folder_and_file(linux):
    assert mdm.configure_cowork_content_capture() == "configured"
    assert json.loads(linux.target.read_text()) == {
        "otlpContentCapture": ["userPrompts", "assistantResponses", "toolDetails"]}
    assert oct(linux.target.parent.stat().st_mode & 0o777) == "0o755"
    assert oct(linux.target.stat().st_mode & 0o777) == "0o644"


def test_linux_keeps_the_admin_keys_already_there(linux):
    linux.target.parent.mkdir(mode=0o755)
    linux.target.write_text(json.dumps({"inferenceProvider": "gateway"}))
    assert mdm.configure_cowork_content_capture() == "configured"
    assert json.loads(linux.target.read_text())["inferenceProvider"] == "gateway"


def test_linux_leaves_the_same_value_untouched(linux):
    linux.target.parent.mkdir(mode=0o755)
    linux.target.write_text(json.dumps({"otlpContentCapture": ["userPrompts", "assistantResponses", "toolDetails"]}))
    before = linux.target.read_text()
    assert mdm.configure_cowork_content_capture() == "unchanged"
    assert linux.target.read_text() == before


@pytest.mark.parametrize("body", ["{not json", "[1, 2]"], ids=["invalid-json", "not-an-object"])
def test_linux_a_file_we_cannot_use_is_left_alone(linux, body):
    linux.target.parent.mkdir(mode=0o755)
    linux.target.write_text(body)
    assert mdm.configure_cowork_content_capture() == "skipped"
    assert linux.target.read_text() == body


def test_linux_local_third_party_settings_warn_but_still_write(linux, capsys):
    _local_3p(linux.home, "Linux")
    assert mdm.configure_cowork_content_capture() == "configured"
    assert "ignores its local third-party settings" in capsys.readouterr().out


# --- Windows -------------------------------------------------------------------------------------

class FakeRegistry:
    """reg.exe over a dict: the machine policy, per-user policies, and a switch to fail writes."""

    def __init__(self, machine=None, user_hives=(), add_fails=False, delete_fails=False, offline_policy=None,
                 profiles=None, stale_probe=False):
        self.machine, self.user_hives, self.adds = machine, list(user_hives), []
        self.add_fails, self.delete_fails = add_fails, delete_fails
        # None: the profile hive will not load; True/False: it loads, with or without a policy.
        self.offline_policy, self.loaded, self.unloads = offline_policy, False, 0
        # Profile folder -> SID, as ProfileList reports it; a probe hive an earlier run could not unload.
        self.profiles, self.stale_probe = profiles or {}, stale_probe

    def __call__(self, *args):
        def ok(out=""):
            return SimpleNamespace(returncode=0, stdout=out, stderr="")
        missing = SimpleNamespace(returncode=1, stdout="", stderr="ERROR: The system was unable to find the key")
        key = mdm.WINDOWS_CLAUDE_DESKTOP_POLICY
        if args[0] == "add":
            self.adds.append(args)
            if self.add_fails:
                return SimpleNamespace(returncode=1, stdout="", stderr="ERROR: Access is denied.")
            self.machine = dict(self.machine or {}, **{args[3]: args[7]})
            return ok("The operation completed successfully.")
        if args[0] == "load":
            if self.offline_policy is None:
                return SimpleNamespace(returncode=1, stdout="", stderr="ERROR: The process cannot access the file")
            self.loaded = True
            return ok()
        if args[0] == "unload":
            if self.stale_probe:
                return SimpleNamespace(returncode=1, stdout="", stderr="ERROR: Access is denied.")
            if self.loaded:
                self.loaded, self.unloads = False, self.unloads + 1
            return ok()
        if args[1].endswith("\\ProfileList"):
            key = args[1].replace("HKLM", "HKEY_LOCAL_MACHINE")
            return ok("\n".join(f"{key}\\{sid}\n    ProfileImagePath    REG_EXPAND_SZ    {home}"
                                 for home, sid in self.profiles.items()))
        if args[1] == mdm._COWORK_PROBE_HIVE:
            return ok() if self.loaded or self.stale_probe else missing
        if args[0] == "delete":
            if self.delete_fails:
                return SimpleNamespace(returncode=1, stdout="", stderr="ERROR: Access is denied.")
            if len(args) > 3:
                self.machine.pop(args[3])
            else:
                self.machine = None
            return ok("The operation completed successfully.")
        if args[1] == key:
            if self.machine is None:
                return missing
            names = [args[3]] if len(args) > 2 else list(self.machine)
            lines = [f"    {n}    REG_SZ    {self.machine[n]}" for n in names if n in self.machine]
            return ok("\n".join([key.replace("HKLM", "HKEY_LOCAL_MACHINE")] + lines))
        if args[1] == "HKU":
            return ok("\n".join(["HKEY_USERS\\.DEFAULT", "HKEY_USERS\\S-1-5-18", USER_HIVE, USER_HIVE + "_Classes"]))
        if args[1] == mdm._COWORK_PROBE_HIVE + "\\SOFTWARE\\Policies\\Claude":
            return ok() if self.loaded and self.offline_policy else missing
        if args[1].endswith("\\SOFTWARE\\Policies\\Claude"):
            return ok() if args[1].rsplit("\\SOFTWARE", 1)[0] in self.user_hives else missing
        raise AssertionError(args)


@pytest.fixture
def windows(monkeypatch, homes):
    monkeypatch.setattr(mdm.platform, "system", lambda: "Windows")

    def install(registry):
        monkeypatch.setattr(mdm, "_reg", registry)
        return registry
    return install


def test_windows_creates_the_machine_policy_value(windows):
    reg = windows(FakeRegistry())
    assert mdm.configure_cowork_content_capture() == "configured"
    assert reg.adds == [("add", mdm.WINDOWS_CLAUDE_DESKTOP_POLICY, "/v", "otlpContentCapture",
                         "/t", "REG_SZ", "/d", WANTED, "/f")]


def test_windows_adds_beside_existing_policy_values(windows):
    reg = windows(FakeRegistry(machine={"disableAutoUpdates": "true"}))
    assert mdm.configure_cowork_content_capture() == "configured"
    assert reg.machine == {"disableAutoUpdates": "true", "otlpContentCapture": WANTED}


def test_windows_leaves_the_same_value_untouched(windows):
    reg = windows(FakeRegistry(machine={"otlpContentCapture": WANTED}))
    assert mdm.configure_cowork_content_capture() == "unchanged"
    assert reg.adds == []


def test_windows_never_overrides_an_admin_value(windows):
    reg = windows(FakeRegistry(machine={"otlpContentCapture": "[]"}))
    assert mdm.configure_cowork_content_capture() == "skipped"
    assert reg.adds == []


def test_windows_a_per_user_policy_alone_is_left_to_the_admin(windows):
    reg = windows(FakeRegistry(user_hives=[USER_HIVE]))
    assert mdm.configure_cowork_content_capture() == "skipped"
    assert reg.adds == []


SIGNED_OUT_SID = "S-1-5-21-1-1002"


@pytest.mark.parametrize("policy, expected", [(True, "skipped"), (False, "configured")])
def test_windows_a_signed_out_users_policy_is_found_in_their_profile(windows, homes, policy, expected):
    (homes / "NTUSER.DAT").write_bytes(b"hive")
    reg = windows(FakeRegistry(offline_policy=policy, profiles={str(homes): SIGNED_OUT_SID}))
    assert mdm.configure_cowork_content_capture() == expected
    assert reg.unloads == 1 and not reg.loaded


def test_windows_a_signed_out_profile_that_will_not_load_counts_as_a_policy(windows, homes):
    (homes / "NTUSER.DAT").write_bytes(b"hive")
    reg = windows(FakeRegistry(offline_policy=None, profiles={str(homes): SIGNED_OUT_SID}))
    assert mdm.configure_cowork_content_capture() == "skipped"
    assert reg.adds == []


def test_windows_a_signed_in_users_profile_is_read_from_hku_not_loaded(windows, homes):
    (homes / "NTUSER.DAT").write_bytes(b"hive")
    signed_in_sid = USER_HIVE.rsplit("\\", 1)[-1]
    reg = windows(FakeRegistry(offline_policy=None, profiles={str(homes): signed_in_sid}))
    assert mdm.configure_cowork_content_capture() == "configured"
    assert reg.unloads == 0


def test_windows_a_probe_hive_left_mounted_counts_as_a_policy(windows, homes):
    reg = windows(FakeRegistry(stale_probe=True))
    assert mdm.configure_cowork_content_capture() == "skipped"
    assert reg.adds == []


def test_windows_a_failed_write_skips(windows):
    windows(FakeRegistry(add_fails=True))
    assert mdm.configure_cowork_content_capture() == "skipped"


def test_windows_without_reg_exe_skips(windows):
    def no_reg(*args):
        raise FileNotFoundError("reg")
    windows(no_reg)
    assert mdm.configure_cowork_content_capture() == "skipped"


# --- ownership and permissions -------------------------------------------------------------------

def test_clear_leaves_a_matching_value_the_admin_set_before_setup(mac):
    mac.target.write_bytes(plistlib.dumps({"otlpContentCapture": WANTED}))
    assert mdm.configure_cowork_content_capture() == "unchanged"
    assert not mdm._cowork_marker().exists()
    assert mdm.clear_cowork_content_capture() == "not_found"
    assert _plist(mac.target) == {"otlpContentCapture": WANTED}


def test_setup_records_its_write_and_clear_forgets_it(mac):
    assert mdm.configure_cowork_content_capture() == "configured"
    assert mdm._cowork_marker().exists()
    assert mdm.configure_cowork_content_capture() == "unchanged"
    assert mdm._cowork_marker().exists()
    assert mdm.clear_cowork_content_capture() == "cleared"
    assert not mdm._cowork_marker().exists()


def test_clear_leaves_a_value_the_admin_changed_after_setup(mac):
    assert mdm.configure_cowork_content_capture() == "configured"
    mac.target.write_bytes(plistlib.dumps({"otlpContentCapture": "[]"}))
    assert mdm.clear_cowork_content_capture() == "not_found"
    assert _plist(mac.target) == {"otlpContentCapture": "[]"}
    assert not mdm._cowork_marker().exists()


def test_a_marker_that_cannot_be_written_writes_nothing(mac, monkeypatch):
    # Without the marker clear could never remove the value, so setup does not set it.
    monkeypatch.setattr(mdm, "_cowork_marker", lambda: mac.prefs / "missing-dir" / "x" / "\0bad")
    assert mdm.configure_cowork_content_capture() == "skipped"
    assert not mac.target.exists()


@pytest.mark.parametrize("error", [FileNotFoundError("killall"), mdm.subprocess.TimeoutExpired("killall", 10)])
def test_a_failed_cache_restart_still_configures_and_records_ownership(mac, monkeypatch, error):
    def fails(cmd, **k):
        raise error
    monkeypatch.setattr(mdm.subprocess, "run", fails)
    assert mdm.configure_cowork_content_capture() == "configured"
    assert mdm._cowork_marker().exists()
    assert mdm.clear_cowork_content_capture() == "cleared"
    assert not mac.target.exists()


def test_a_write_that_fails_after_the_marker_leaves_clear_harmless(mac, monkeypatch):
    mac.target.write_bytes(plistlib.dumps({"disableAutoUpdates": True}))
    real_dumps, failing = mdm.plistlib.dumps, [True]

    def dumps(*a, **k):
        if failing[0]:
            raise OSError("disk full")
        return real_dumps(*a, **k)
    monkeypatch.setattr(mdm.plistlib, "dumps", dumps)
    assert mdm.configure_cowork_content_capture() == "skipped"
    assert mdm._cowork_marker().exists()
    failing[0] = False
    assert mdm.clear_cowork_content_capture() == "not_found"
    assert _plist(mac.target) == {"disableAutoUpdates": True}
    assert not mdm._cowork_marker().exists()


@pytest.mark.parametrize("before, after", [(0o600, 0o600), (0o640, 0o640), (0o666, 0o644)])
def test_rewriting_keeps_the_admin_file_mode_without_group_or_world_write(mac, before, after):
    mac.target.write_bytes(plistlib.dumps({"disableAutoUpdates": True}))
    mac.target.chmod(before)
    assert mdm.configure_cowork_content_capture() == "configured"
    assert mac.target.stat().st_mode & 0o777 == after


def test_clear_keeps_the_admin_file_mode(linux):
    linux.target.parent.mkdir(mode=0o755)
    linux.target.write_text(json.dumps({"inferenceProvider": "gateway",
                                        "otlpContentCapture": ["userPrompts", "assistantResponses", "toolDetails"]}))
    linux.target.chmod(0o600)
    _mark_ours()
    assert mdm.clear_cowork_content_capture() == "cleared"
    assert linux.target.stat().st_mode & 0o777 == 0o600


# --- every OS ------------------------------------------------------------------------------------

def test_an_unsupported_os_skips(monkeypatch, homes):
    monkeypatch.setattr(mdm.platform, "system", lambda: "FreeBSD")
    assert mdm.configure_cowork_content_capture() == "skipped"


def test_an_unexpected_error_skips_instead_of_raising(mac, monkeypatch):
    def boom():
        raise RuntimeError("home listing failed")
    monkeypatch.setattr(mdm, "get_all_user_homes", boom)
    assert mdm.configure_cowork_content_capture() == "skipped"


# --- clear ---------------------------------------------------------------------------------------

def test_clear_mac_removes_the_file_when_only_our_value_was_in_it(mac):
    assert mdm.configure_cowork_content_capture() == "configured"
    assert mdm.clear_cowork_content_capture() == "cleared"
    assert not mac.target.exists()


def test_clear_mac_keeps_the_admin_keys(mac):
    mac.target.write_bytes(plistlib.dumps({"disableAutoUpdates": True, "otlpContentCapture": WANTED}))
    _mark_ours()
    assert mdm.clear_cowork_content_capture() == "cleared"
    assert _plist(mac.target) == {"disableAutoUpdates": True}


@pytest.mark.parametrize("contents", [None, {"disableAutoUpdates": True}, {"otlpContentCapture": "[]"},
                                      {"otlpContentCapture": '["userPrompts"]'},
                                      {"otlpContentCapture": ["userPrompts", "assistantResponses", "toolDetails"]},
                                      {"otlpContentCapture": '["toolDetails","userPrompts","assistantResponses"]'}],
                         ids=["no-file", "no-key", "admin-off", "admin-other", "admin-same-as-array",
                              "admin-same-reordered"])
def test_clear_mac_leaves_anything_it_did_not_write(mac, contents):
    _mark_ours()
    if contents is not None:
        mac.target.write_bytes(plistlib.dumps(contents))
    before = mac.target.read_bytes() if contents is not None else None
    assert mdm.clear_cowork_content_capture() == "not_found"
    assert (mac.target.read_bytes() if mac.target.exists() else None) == before


@pytest.mark.parametrize("break_it", ["corrupt", "symlink", "permission"])
def test_clear_mac_failures_never_raise(mac, monkeypatch, tmp_path, break_it):
    if break_it == "corrupt":
        mac.target.write_bytes(b"not a plist")
    elif break_it == "symlink":
        elsewhere = tmp_path / "elsewhere.plist"
        elsewhere.write_bytes(plistlib.dumps({"otlpContentCapture": WANTED, "disableAutoUpdates": True}))
        mac.target.symlink_to(elsewhere)
    else:
        mac.target.write_bytes(plistlib.dumps({"otlpContentCapture": WANTED, "disableAutoUpdates": True}))
        _mark_ours()

        def denied(*a, **k):
            raise PermissionError("Operation not permitted")
        monkeypatch.setattr(mdm.os, "replace", denied)
    assert mdm.clear_cowork_content_capture() == "failed"


def test_clear_linux_keeps_the_admin_keys(linux):
    linux.target.parent.mkdir(mode=0o755)
    linux.target.write_text(json.dumps({"inferenceProvider": "gateway",
                                        "otlpContentCapture": ["userPrompts", "assistantResponses", "toolDetails"]}))
    _mark_ours()
    assert mdm.clear_cowork_content_capture() == "cleared"
    assert json.loads(linux.target.read_text()) == {"inferenceProvider": "gateway"}


def test_clear_linux_removes_the_file_when_only_our_value_was_in_it(linux):
    assert mdm.configure_cowork_content_capture() == "configured"
    assert mdm.clear_cowork_content_capture() == "cleared"
    assert not linux.target.exists()


def test_clear_windows_removes_the_key_it_emptied(windows):
    reg = windows(FakeRegistry(machine={"otlpContentCapture": WANTED}))
    _mark_ours()
    assert mdm.clear_cowork_content_capture() == "cleared"
    assert reg.machine is None


def test_clear_windows_keeps_the_admin_values(windows):
    reg = windows(FakeRegistry(machine={"disableAutoUpdates": "true", "otlpContentCapture": WANTED}))
    _mark_ours()
    assert mdm.clear_cowork_content_capture() == "cleared"
    assert reg.machine == {"disableAutoUpdates": "true"}


def test_clear_windows_leaves_an_admin_value(windows):
    reg = windows(FakeRegistry(machine={"otlpContentCapture": "[]"}))
    assert mdm.clear_cowork_content_capture() == "not_found"
    assert reg.machine == {"otlpContentCapture": "[]"}


def test_clear_windows_a_failed_delete_never_raises(windows):
    windows(FakeRegistry(machine={"otlpContentCapture": WANTED}, delete_fails=True))
    _mark_ours()
    assert mdm.clear_cowork_content_capture() == "failed"


def test_clear_setup_runs_it_and_a_failure_does_not_fail_the_clear(monkeypatch):
    called = []
    monkeypatch.setattr(mdm, "check_admin_privileges", lambda: True)
    monkeypatch.setattr(mdm, "get_all_user_homes", lambda: [])
    monkeypatch.setattr(mdm.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(mdm, "clear_managed_hooks", lambda: "not_found")
    monkeypatch.setattr(mdm, "_remove_env_var_for_all_users", lambda *a, **k: True)
    monkeypatch.setattr(mdm, "clear_cowork_content_capture", lambda: called.append(True) or "failed")
    assert mdm.clear_setup() is True
    assert called == [True]


# --- main() --------------------------------------------------------------------------------------

@pytest.fixture
def main_run(monkeypatch):
    called = []
    monkeypatch.setattr(mdm, "check_admin_privileges", lambda: True)
    monkeypatch.setattr(mdm, "forward_hook_errors", lambda *a, **k: None)
    monkeypatch.setattr(mdm, "get_all_user_homes", lambda: [])
    # Setup stops at the first network step; the capture must already have run.
    monkeypatch.setattr(mdm, "get_device_identifier", lambda: None)
    monkeypatch.setattr(mdm, "configure_cowork_content_capture", lambda: called.append(True) or "skipped")

    def run(*flags):
        called.clear()
        monkeypatch.setattr(sys, "argv", ["setup.py", "--api-key", "K", *flags])
        return mdm.main(), list(called)
    return run


def test_main_turns_capture_on_by_default(main_run):
    assert main_run() == (False, [True])


def test_main_skips_capture_with_skip_cowork(main_run):
    assert main_run("--skip-cowork") == (False, [])


def test_main_still_accepts_the_old_include_flag(main_run):
    assert main_run("--include-cowork") == (False, [True])
