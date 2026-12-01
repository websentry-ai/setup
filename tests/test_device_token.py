"""The device token lives in config.json (and, on Windows MDM, the machine env too); setup drops the env var elsewhere and the per-tool key names still work as a fallback."""

import importlib.util
import json
import re
import subprocess

import pytest

from tests.conftest import REPO

LEGACY = {
    "claude-code": "UNBOUND_CLAUDE_API_KEY",
    "codex": "UNBOUND_CODEX_API_KEY",
    "cursor": "UNBOUND_CURSOR_API_KEY",
    "copilot": "UNBOUND_COPILOT_API_KEY",
    "augment": "UNBOUND_AUGMENT_API_KEY",
}
HOOKS = {
    "claude-code": REPO / "claude-code" / "hooks" / "unbound.py",
    "codex": REPO / "codex" / "hooks" / "unbound.py",
    "cursor": REPO / "cursor" / "unbound.py",
    "copilot": REPO / "copilot" / "hooks" / "unbound.py",
    "augment": REPO / "augment" / "hooks" / "unbound.py",
}
SETUPS = {
    "claude-code": REPO / "claude-code" / "hooks" / "setup.py",
    "codex": REPO / "codex" / "hooks" / "setup.py",
    "cursor": REPO / "cursor" / "setup.py",
    "copilot": REPO / "copilot" / "hooks" / "setup.py",
    "augment": REPO / "augment" / "hooks" / "setup.py",
}
MDM_SETUPS = {
    "claude-code": REPO / "claude-code" / "hooks" / "mdm" / "setup.py",
    "codex": REPO / "codex" / "hooks" / "mdm" / "setup.py",
    "cursor": REPO / "cursor" / "mdm" / "setup.py",
    "copilot": REPO / "copilot" / "hooks" / "mdm" / "setup.py",
    "augment": REPO / "augment" / "hooks" / "mdm" / "setup.py",
}
HOOK_HOME = {"claude-code": ".claude", "codex": ".codex", "cursor": ".cursor", "copilot": ".copilot", "augment": ".augment"}


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("UNBOUND_DEVICE_TOKEN", *LEGACY.values()):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def _write_config(home, body):
    (home / ".unbound").mkdir(exist_ok=True)
    (home / ".unbound" / "config.json").write_text(json.dumps(body))


def _hook_on_disk(home, tool):
    path = home / HOOK_HOME[tool] / "hooks" / "unbound.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#")


@pytest.mark.parametrize("tool", sorted(HOOKS))
def test_hook_prefers_the_device_token_over_the_per_tool_key(home, monkeypatch, tool):
    hook = _load(HOOKS[tool], f"token_hook_{tool.replace('-', '_')}")
    monkeypatch.setenv("UNBOUND_DEVICE_TOKEN", "new")
    monkeypatch.setenv(LEGACY[tool], "old")
    assert hook.get_api_key() == "new"


@pytest.mark.parametrize("tool", sorted(HOOKS))
def test_hook_still_reads_the_per_tool_key_from_an_older_install(home, monkeypatch, tool):
    hook = _load(HOOKS[tool], f"token_hook_{tool.replace('-', '_')}")
    monkeypatch.setenv(LEGACY[tool], "old")
    assert hook.get_api_key() == "old"


@pytest.mark.parametrize("tool", sorted(HOOKS))
def test_hook_reads_config_api_key_then_device_token(home, tool):
    hook = _load(HOOKS[tool], f"token_hook_{tool.replace('-', '_')}")
    # An older writer (CLI login, pinned installer) updates only api_key, so it must win.
    _write_config(home, {"device_token": "stale", "api_key": "relogged"})
    assert hook.get_api_key() == "relogged"
    _write_config(home, {"device_token": "cfg-new"})
    assert hook.get_api_key() == "cfg-new"


@pytest.mark.parametrize("tool", sorted(SETUPS))
def test_setup_writes_both_config_fields(home, tool):
    setup = _load(SETUPS[tool], f"token_setup_{tool.replace('-', '_')}")
    _write_config(home, {"api_key": "old", "email": "a@b.co"})
    setup.write_unbound_config("k2")
    config = json.loads((home / ".unbound" / "config.json").read_text())
    assert (config["device_token"], config["api_key"], config["email"]) == ("k2", "k2", "a@b.co")


@pytest.mark.parametrize("tool", sorted(SETUPS))
def test_setup_drops_the_device_token_env_only_once_config_holds_the_key(home, monkeypatch, tool):
    setup = _load(SETUPS[tool], f"token_setup_{tool.replace('-', '_')}")
    removed = []
    monkeypatch.setattr(setup, "remove_env_var", lambda name, *a: removed.append(name) or ("cleared", ""))
    setup.remove_legacy_key_env()
    assert removed == [LEGACY[tool]]
    removed.clear()
    _write_config(home, {"device_token": "k"})
    setup.remove_legacy_key_env()
    assert removed == [LEGACY[tool], "UNBOUND_DEVICE_TOKEN"]


@pytest.mark.parametrize("tool", sorted(MDM_SETUPS))
def test_mdm_drops_the_device_token_env_only_for_users_whose_config_holds_the_key(home, tmp_path, monkeypatch, tool):
    mdm = _load(MDM_SETUPS[tool], f"token_mdm_drop_{tool.replace('-', '_')}")
    with_key, without = tmp_path / "a", tmp_path / "b"
    for h in (with_key, without):
        (h / ".unbound").mkdir(parents=True)
    (with_key / ".unbound" / "config.json").write_text(json.dumps({"api_key": "k"}))
    monkeypatch.setattr(mdm.platform, "system", lambda: "Linux")
    monkeypatch.setattr(mdm, "get_all_user_homes", lambda: [("a", with_key), ("b", without)])
    removed = []
    monkeypatch.setattr(mdm, "remove_env_var_from_user", lambda user, home_dir, name, *a: removed.append((user, name)) or "cleared")
    mdm.remove_legacy_key_env()
    assert ("a", "UNBOUND_DEVICE_TOKEN") in removed and ("b", "UNBOUND_DEVICE_TOKEN") not in removed


def test_only_the_windows_mdm_helper_exports_the_device_token():
    files = [*SETUPS.values(), *MDM_SETUPS.values(), REPO / "binary" / "src" / "unbound_hook" / "setup_cmd.py"]
    sets = {str(f): len(re.findall(r"set_env_var\w*\(\s*[\"']UNBOUND_DEVICE_TOKEN", f.read_text())) for f in files}
    assert sets == {str(f): int(f in MDM_SETUPS.values()) for f in files}


@pytest.mark.parametrize("tool", sorted(MDM_SETUPS))
def test_mdm_exports_the_device_token_only_on_windows(monkeypatch, tool):
    mdm = _load(MDM_SETUPS[tool], f"token_mdm_export_{tool.replace('-', '_')}")
    setter = "set_env_var_windows" if tool == "cursor" else "set_env_var_system_wide"
    calls = []
    monkeypatch.setattr(mdm, setter, lambda name, value: calls.append(name) or (True if tool == "cursor" else (True, True)))
    for system in ("Linux", "Darwin"):
        monkeypatch.setattr(mdm.platform, "system", lambda s=system: s)
        assert mdm.set_device_token_env_on_windows("k") is True
    assert calls == []
    monkeypatch.setattr(mdm.platform, "system", lambda: "Windows")
    assert mdm.set_device_token_env_on_windows("k") is True
    assert calls == ["UNBOUND_DEVICE_TOKEN"]


@pytest.mark.parametrize("tool", sorted(SETUPS))
def test_token_stays_only_while_another_tool_is_hooked(home, monkeypatch, tool):
    setup = _load(SETUPS[tool], f"token_setup_{tool.replace('-', '_')}")
    # System-wide dirs are left out so a real install on this machine can't leak in.
    monkeypatch.setattr(setup, "OTHER_HOOK_DIRS", tuple(d for d in setup.OTHER_HOOK_DIRS if d.startswith("~")))
    _hook_on_disk(home, tool)
    assert setup.device_token_in_use() is False
    _hook_on_disk(home, next(t for t in sorted(HOOK_HOME) if t != tool))
    assert setup.device_token_in_use() is True


@pytest.mark.parametrize("tool", sorted(MDM_SETUPS))
def test_mdm_token_stays_only_while_another_tool_is_hooked(home, monkeypatch, tool):
    mdm = _load(MDM_SETUPS[tool], f"token_mdm_{tool.replace('-', '_')}")
    monkeypatch.setattr(mdm, "OTHER_HOOK_DIRS", tuple(d for d in mdm.OTHER_HOOK_DIRS if d.startswith("~")))
    _hook_on_disk(home, tool)
    assert mdm.device_token_in_use(home) is False
    assert mdm.device_token_in_use(None) is False
    _hook_on_disk(home, next(t for t in sorted(HOOK_HOME) if t != tool))
    assert mdm.device_token_in_use(home) is True


@pytest.mark.parametrize("tool", sorted(MDM_SETUPS))
def test_windows_machine_token_stays_while_any_user_still_needs_it(home, tmp_path, monkeypatch, tool):
    mdm = _load(MDM_SETUPS[tool], f"token_mdm_{tool.replace('-', '_')}")
    remover = "remove_env_var_on_windows" if tool == "cursor" else "remove_env_var_on_windows_machine"
    removed = []
    monkeypatch.setattr(mdm.platform, "system", lambda: "Windows")
    monkeypatch.setattr(mdm, remover, lambda name, *a: removed.append(name) or "cleared")
    monkeypatch.setattr(mdm, "OTHER_HOOK_DIRS", tuple(d for d in mdm.OTHER_HOOK_DIRS if d.startswith("~")))
    alice, bob = tmp_path / "alice", tmp_path / "bob"
    _hook_on_disk(bob, next(t for t in sorted(HOOK_HOME) if t != tool))
    monkeypatch.setattr(mdm, "get_all_user_homes", lambda: [("alice", alice), ("bob", bob)])
    assert mdm._remove_env_var_for_all_users("UNBOUND_DEVICE_TOKEN", keep=mdm.device_token_in_use) is True
    assert removed == []
    monkeypatch.setattr(mdm, "get_all_user_homes", lambda: [("alice", alice)])
    assert mdm._remove_env_var_for_all_users("UNBOUND_DEVICE_TOKEN", keep=mdm.device_token_in_use) is True
    assert removed == ["UNBOUND_DEVICE_TOKEN"]


@pytest.mark.parametrize("tool", sorted(MDM_SETUPS))
def test_windows_default_profile_is_enumerated_for_config(tool, tmp_path, monkeypatch):
    mdm = _load(MDM_SETUPS[tool], f"token_mdm_{tool.replace('-', '_')}")
    for name in ("Alice", "Default", "Public", "Default User"):
        (tmp_path / "Users" / name).mkdir(parents=True)
    monkeypatch.setattr(mdm.platform, "system", lambda: "Windows")
    monkeypatch.setenv("SystemDrive", str(tmp_path))
    monkeypatch.setattr(mdm, "Path", lambda *a: __import__("pathlib").Path(str(a[0]).replace("\\", "/")))
    names = {n for n, _ in mdm.get_all_user_homes()}
    assert names == {"Alice", "Default"}


def test_every_config_writer_also_writes_device_token():
    # Readers move to device_token once api_key writes stop, so every writer must already set it.
    files = subprocess.run(["git", "grep", "-lE", r"config\[['\"]api_key['\"]\] = api_key", "--", "*.py"],
                           cwd=REPO, capture_output=True, text=True, check=True).stdout.split()
    assert files
    missing = [f for f in files if not re.search(r"config\[['\"]device_token['\"]\] = api_key", (REPO / f).read_text())]
    assert missing == []


@pytest.mark.parametrize("tool", sorted(SETUPS))
def test_relative_hook_dirs_never_count_as_in_use(home, tmp_path, monkeypatch, tool):
    # On macOS an unexpanded %ProgramData% entry is relative and would resolve against the cwd.
    setup = _load(SETUPS[tool], f"token_setup_{tool.replace('-', '_')}")
    mdm = _load(MDM_SETUPS[tool], f"token_mdm_{tool.replace('-', '_')}")
    (tmp_path / "%ProgramData%" / "X" / "hooks").mkdir(parents=True)
    (tmp_path / "%ProgramData%" / "X" / "hooks" / "unbound.py").write_text("#")
    monkeypatch.chdir(tmp_path)
    for m in (setup, mdm):
        monkeypatch.setattr(m, "OTHER_HOOK_DIRS", ("%ProgramData%/X",))
    assert setup.device_token_in_use() is False
    assert mdm.device_token_in_use(home) is False


GATEWAYS = {
    "claude-code": (REPO / "claude-code" / "gateway" / "setup.py", REPO / "claude-code" / "gateway" / "mdm" / "setup.py"),
    "codex": (REPO / "codex" / "gateway" / "setup.py", REPO / "codex" / "gateway" / "mdm" / "setup.py"),
}


@pytest.mark.parametrize("tool", sorted(GATEWAYS))
def test_gateway_switch_keeps_token_only_while_another_tool_is_hooked(home, monkeypatch, tool):
    user_path, mdm_path = GATEWAYS[tool]
    gw = _load(user_path, f"token_gw_{tool.replace('-', '_')}")
    gw_mdm = _load(mdm_path, f"token_gw_mdm_{tool.replace('-', '_')}")
    for m in (gw, gw_mdm):
        monkeypatch.setattr(m, "OTHER_HOOK_DIRS", tuple(d for d in m.OTHER_HOOK_DIRS if d.startswith("~")))
    _hook_on_disk(home, tool)
    assert gw.device_token_in_use() is False
    assert gw_mdm.device_token_in_use(home) is False
    _hook_on_disk(home, next(t for t in sorted(HOOK_HOME) if t != tool))
    assert gw.device_token_in_use() is True
    assert gw_mdm.device_token_in_use(home) is True



@pytest.mark.parametrize("tool", sorted(GATEWAYS))
@pytest.mark.parametrize("bob_hooked", [True, False])
def test_gateway_mdm_decides_windows_machine_token_once(home, tmp_path, monkeypatch, tool, bob_hooked):
    gw_mdm = _load(GATEWAYS[tool][1], f"token_gw_mdm_{tool.replace('-', '_')}")
    removed = []
    monkeypatch.setattr(gw_mdm.platform, "system", lambda: "Windows")
    monkeypatch.setattr(gw_mdm, "OTHER_HOOK_DIRS", tuple(d for d in gw_mdm.OTHER_HOOK_DIRS if d.startswith("~")))
    monkeypatch.setattr(gw_mdm, "remove_env_var_from_user", lambda u, h, name, *a: removed.append(name) or "cleared")
    monkeypatch.setattr(gw_mdm, "check_admin_privileges", lambda: True)
    monkeypatch.setattr(gw_mdm, "get_device_identifier", lambda: "SERIAL")
    monkeypatch.setattr(gw_mdm, "detect_install_state", lambda: None)
    monkeypatch.setattr(gw_mdm, "fetch_api_key_from_mdm", lambda *a: "k")
    # Stops main right after the hook-key cleanup.
    monkeypatch.setattr(gw_mdm, "set_env_var_system_wide", lambda *a: (False, False))
    alice, bob = tmp_path / "alice", tmp_path / "bob"
    if bob_hooked:
        _hook_on_disk(bob, next(t for t in sorted(HOOK_HOME) if t != tool))
    monkeypatch.setattr(gw_mdm, "get_all_user_homes", lambda: [("alice", alice), ("bob", bob)])
    monkeypatch.setattr(gw_mdm.sys, "argv", ["setup.py", "--api-key", "admin"])
    assert not gw_mdm.main()
    assert ("UNBOUND_DEVICE_TOKEN" in removed) is (not bob_hooked)


def test_user_setups_fail_when_the_config_write_fails():
    unchecked = [f.name for f in SETUPS.values() if re.search(r"^\s+write_unbound_config\(", f.read_text(), re.M)]
    assert unchecked == []


@pytest.mark.parametrize("tool", sorted(MDM_SETUPS))
def test_mdm_config_writer_reports_a_failed_write(home, tmp_path, monkeypatch, tool):
    mdm = _load(MDM_SETUPS[tool], f"token_mdm_write_{tool.replace('-', '_')}")
    monkeypatch.setattr(mdm.platform, "system", lambda: "Linux")
    monkeypatch.setattr(mdm, "_repair_user_ownership", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(mdm, "_run_as_user", lambda *a, **k: None)
    assert mdm.write_unbound_config_for_user("u", tmp_path, "k") is False
    monkeypatch.setattr(mdm.platform, "system", lambda: "Windows")
    assert mdm.write_unbound_config_for_user("u", tmp_path, "k") is False
    monkeypatch.setattr(mdm.platform, "system", lambda: "Linux")
    monkeypatch.setattr(mdm, "_run_as_user", lambda user, fn: fn())
    assert mdm.write_unbound_config_for_user("u", tmp_path, "k") is True


def _windows_mdm_run(tool, tmp_path, monkeypatch, hklm, set_ok=True):
    """The tool's real MDM main() as SYSTEM on Windows, with HKLM's environment faked by hklm."""
    from tests.conftest import load_module
    from tests.test_mdm_setup_status import MODULES, Run

    real = load_module(MODULES[tool])
    unstubbed = {n: getattr(real, n) for n in ("remove_legacy_key_env", "set_env_var_system_wide") if hasattr(real, n)}
    r = Run(tool, tmp_path, monkeypatch)
    m = r.m
    for name, fn in unstubbed.items():
        monkeypatch.setattr(m, name, fn)
    monkeypatch.setattr(m.platform, "system", lambda: "Windows")

    def reg_set(name, value):
        if not set_ok and name == "UNBOUND_DEVICE_TOKEN":
            return False
        hklm[name] = value
        return True

    def reg_delete(name, *a, **k):
        return "cleared" if hklm.pop(name, None) is not None else "not_found"

    if tool == "cursor":
        monkeypatch.setattr(m, "set_env_var_windows", reg_set)
        monkeypatch.setattr(m, "remove_env_var_on_windows", reg_delete)
    else:
        monkeypatch.setattr(m, "set_env_var_for_user", lambda user, home_dir, name, value: (reg_set(name, value),) * 2)
        monkeypatch.setattr(m, "remove_env_var_on_windows_machine", reg_delete)
    _write_config(r.home, {"api_key": "device-key", "device_token": "device-key"})  # written as SYSTEM, readable by SYSTEM
    return r


@pytest.mark.parametrize("tool", sorted(MDM_SETUPS))
@pytest.mark.parametrize("earlier_run_removed_it", [False, True])
def test_windows_mdm_keeps_the_device_token_env_for_a_user_who_cannot_read_config(tmp_path, monkeypatch, tool, earlier_run_removed_it):
    # MDM runs as SYSTEM, which reads every config.json; the user's hook may not, so the env copy stays (or comes back).
    hklm = {} if earlier_run_removed_it else {"UNBOUND_DEVICE_TOKEN": "device-key"}
    r = _windows_mdm_run(tool, tmp_path, monkeypatch, hklm)

    assert r() is True
    assert hklm.get("UNBOUND_DEVICE_TOKEN") == "device-key"

    # The user's hook: config.json is unreadable for them, so the key comes from the env.
    hook = _load(HOOKS[tool], f"token_hook_win_{tool.replace('-', '_')}")
    monkeypatch.setenv("HOME", str(r.home))
    monkeypatch.setenv("USERPROFILE", str(r.home))
    for name in ("UNBOUND_DEVICE_TOKEN", *LEGACY.values()):
        monkeypatch.delenv(name, raising=False)
    if "UNBOUND_DEVICE_TOKEN" in hklm:
        monkeypatch.setenv("UNBOUND_DEVICE_TOKEN", hklm["UNBOUND_DEVICE_TOKEN"])

    def denied(*a, **k):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(hook, "open", denied, raising=False)
    assert hook.get_api_key() == "device-key"


@pytest.mark.parametrize("tool", sorted(MDM_SETUPS))
def test_windows_mdm_reports_a_failed_device_token_env_write(tmp_path, monkeypatch, tool):
    r = _windows_mdm_run(tool, tmp_path, monkeypatch, {}, set_ok=False)
    assert r() is False
    assert (r.report["status"], r.report["reason"]) == ("deferred", "Failed to set UNBOUND_DEVICE_TOKEN")


@pytest.mark.parametrize("tool", sorted(MDM_SETUPS))
def test_windows_mdm_reports_a_setx_that_exits_nonzero(monkeypatch, tool):
    # setx can exit 1 without raising (access denied, value too long); that is a failed write, not a success.
    mdm = _load(MDM_SETUPS[tool], f"token_mdm_setx_{tool.replace('-', '_')}")
    monkeypatch.setattr(mdm.platform, "system", lambda: "Windows")

    def setx(argv, *a, check=False, **k):
        if check:
            raise subprocess.CalledProcessError(1, argv)
        return subprocess.CompletedProcess(argv, 1, b"", b"ERROR: Access to the registry path is denied.")

    monkeypatch.setattr(mdm.subprocess, "run", setx)
    assert mdm.set_device_token_env_on_windows("k") is False
