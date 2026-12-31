"""Tests for `unbound-hook setup` / `clear` internals and the WEB-4788
migration sweep. Root-only primitives (privilege drop, MDM key fetch,
system env vars, completion notify) are stubbed on the vendored modules;
everything else — settings writers, strippers, sweep — runs for real
against sandboxed paths.
"""

import getpass
import io
import json
import os
import sys
import types
from pathlib import Path

import pytest

from unbound_hook import clear_cmd, migration, setup_cmd
from unbound_hook._loader import load_mdm_setup_module
from unbound_hook._resources import HOOK_BINARY

ME = getpass.getuser()
_PYTHON_ERA_HOOK = (Path(__file__).resolve().parents[2] / "codex" / "hooks" / "unbound.py").read_text()
BIN = str(HOOK_BINARY)


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Sandboxed homes + root-only stubs across all four vendored modules."""
    home = tmp_path / "home"
    home.mkdir()
    notified = []
    removal_events = []
    backfilled = []
    bounded = []
    modules = {}
    for tool in ("claude-code", "cursor", "codex", "copilot", "augment", "antigravity"):
        m = load_mdm_setup_module(tool)
        modules[tool] = m
        monkeypatch.setattr(m, "_run_as_user", lambda u, fn, *a, _timeout=None, **k: fn(*a, **k))
        monkeypatch.setattr(m, "get_all_user_homes", lambda h=home: [(ME, h)])
        monkeypatch.setattr(m, "check_admin_privileges", lambda: True)
        monkeypatch.setattr(m, "get_device_identifier", lambda: "TESTSERIAL1")
        # Writes Claude Desktop's machine-wide config; covered on its own in the claude-code mdm tests.
        if hasattr(m, "configure_cowork_content_capture"):
            monkeypatch.setattr(m, "configure_cowork_content_capture", lambda: "skipped")
        monkeypatch.setattr(m, "fetch_api_key_from_mdm",
                            lambda base, app, auth, dev, app_type=None: "per-device-key")
        monkeypatch.setattr(m, "notify_setup_complete",
                            lambda *a, **k: notified.append((a, k)))
        # A clear's uninstall event never leaves the machine from a test.
        monkeypatch.setattr(m, "_removal_post",
                            lambda url, body, key, t=tool: removal_events.append((t, url, body, key)) or 200)
        monkeypatch.setattr(m, "REMOVALS_DIR", str(tmp_path / "removals"))
        if hasattr(m, "run_backfill"):
            monkeypatch.setattr(m, "run_backfill",
                                lambda *a, **k: backfilled.append(a))
        if hasattr(m, "_run_backfill_bounded"):
            monkeypatch.setattr(m, "_run_backfill_bounded",
                                lambda *a, t=tool, **k: (bounded.append(t), backfilled.append(a)))
        if hasattr(m, "set_env_var_system_wide"):
            monkeypatch.setattr(m, "set_env_var_system_wide", lambda n, v: (True, False))
        if hasattr(m, "set_env_var"):
            monkeypatch.setattr(m, "set_env_var", lambda n, v: (True, False, "ok"))
        if hasattr(m, "restart_cursor"):
            monkeypatch.setattr(m, "restart_cursor", lambda: True)
    monkeypatch.setattr(modules["claude-code"], "get_managed_settings_dir",
                        lambda: tmp_path / "managed-claude")
    monkeypatch.setattr(modules["codex"], "get_managed_settings_dir",
                        lambda: tmp_path / "managed-codex")
    monkeypatch.setattr(modules["cursor"], "get_enterprise_hooks_dir",
                        lambda: tmp_path / "enterprise-cursor")
    monkeypatch.setattr(modules["cursor"], "get_grok_managed_config",
                        lambda: tmp_path / "etc-grok" / "managed_config.toml")
    monkeypatch.setattr(modules["augment"], "get_managed_settings_dir",
                        lambda: tmp_path / "managed-augment")
    # NEVER run real launchctl from tests — the dev machine may have live
    # agents under these labels. Record the bootout calls instead.
    bootouts = []
    monkeypatch.setattr(migration, "_bootout_legacy_agents",
                        lambda username, uid, h, log: bootouts.append((username, uid)))
    daemon_bootouts = []
    monkeypatch.setattr(migration, "_bootout_legacy_daemon",
                        lambda log: daemon_bootouts.append(log) or True)
    monkeypatch.setattr(migration, "LEGACY_DAEMON_PLIST", tmp_path / "coding-discovery.plist")
    monkeypatch.setattr(migration, "LEGACY_HOOK_SHIM", tmp_path / "usr-local-bin-unbound-hook")
    # Discovery needs no key any more: it resolves the device owner from the
    # serial and runs the locally installed binary. Stand in a no-op binary so
    # the step exercises that path instead of deferring on a missing file.
    discovery_bin = tmp_path / "unbound-discovery"
    discovery_bin.write_text("#!/bin/sh\nexit 0\n")
    discovery_bin.chmod(0o755)
    monkeypatch.setattr(setup_cmd, "DISCOVERY_BINARY", discovery_bin)
    # The run's own reports never leave the machine from a test; test_setup_reporting
    # points them at a local server instead.
    monkeypatch.setattr(setup_cmd, "_post_json", lambda *a, **k: (0, b""))
    # Which tools look installed must not depend on the machine running the tests.
    monkeypatch.setattr(setup_cmd, "_MACHINE_ROOT", tmp_path / "machine")
    return {"tmp": tmp_path, "home": home, "modules": modules,
            "notified": notified, "removal_events": removal_events, "backfilled": backfilled, "bounded": bounded, "bootouts": bootouts,
            "daemon_bootouts": daemon_bootouts}


def _cmd(tool, event):
    return f'"{BIN}" hook {tool} {event}'


def test_setup_full_run_configures_everything(env):
    rc = setup_cmd.run(["--api-key", "admin-key"])
    assert rc == 0  # every component configured, discovery included

    # claude-code managed settings — exact structure incl. the historical
    # PreToolUse 15000 (vs 60 elsewhere) and async flags.
    settings = json.loads((env["tmp"] / "managed-claude" / "managed-settings.json").read_text())
    assert settings["hooks"] == {
        "PreToolUse": [{"matcher": "*", "hooks": [
            {"type": "command", "command": _cmd("claude-code", "PreToolUse"), "timeout": 15000}]}],
        "PostToolUse": [{"matcher": "*", "hooks": [
            {"type": "command", "command": _cmd("claude-code", "PostToolUse"), "async": True, "timeout": 60}]}],
        "PostToolUseFailure": [{"matcher": "Bash|PowerShell", "hooks": [
            {"type": "command", "command": _cmd("claude-code", "PostToolUseFailure"), "async": True, "timeout": 60}]}],
        "UserPromptSubmit": [{"hooks": [
            {"type": "command", "command": _cmd("claude-code", "UserPromptSubmit"), "timeout": 60}]}],
        "Stop": [{"hooks": [
            {"type": "command", "command": _cmd("claude-code", "Stop"), "timeout": 60}]}],
        "SessionStart": [{"matcher": "*", "hooks": [
            {"type": "command", "command": _cmd("claude-code", "SessionStart"), "async": True, "timeout": 60}]}],
        "SessionEnd": [{"hooks": [
            {"type": "command", "command": _cmd("claude-code", "SessionEnd"), "async": True, "timeout": 60}]}],
    }

    # codex: one system hooks.json, which codex runs as a managed hook (no trust prompt).
    # The command calls the binary directly; codex runs it through the user's shell.
    codex = json.loads((env["tmp"] / "managed-codex" / "hooks.json").read_text())
    codex_cmd = f'"{BIN}" hook codex'
    assert set(codex["hooks"]) == {"PreToolUse", "PostToolUse", "UserPromptSubmit", "Stop", "SessionStart"}
    assert codex["hooks"]["PreToolUse"][0]["hooks"][0] == {
        "type": "command", "command": codex_cmd, "timeout": 15000}
    assert codex["hooks"]["PostToolUse"][0]["hooks"][0] == {
        "type": "command", "command": codex_cmd, "timeout": 60}
    assert all(groups[0]["hooks"][0]["command"] == codex_cmd for groups in codex["hooks"].values())
    # nothing per user: a user-level hook would wait for that user to trust it
    assert not (env["home"] / ".codex" / "hooks.json").exists()
    assert not (env["home"] / ".codex" / "hooks" / "unbound.py").exists()

    # cursor enterprise hooks.json — 12 events, 15000 on the 3 pre-execution
    # events, no timeout key on the rest (verbatim from cursor/hooks.json).
    cursor = json.loads((env["tmp"] / "enterprise-cursor" / "hooks.json").read_text())
    assert cursor["version"] == 1
    assert len(cursor["hooks"]) == 12
    for ev in ("preToolUse", "beforeShellExecution", "beforeMCPExecution"):
        assert cursor["hooks"][ev] == [{"command": _cmd("cursor", ev), "timeout": 15000}]
    for ev in ("postToolUse", "afterShellExecution", "afterMCPExecution", "afterFileEdit",
               "beforeReadFile", "beforeSubmitPrompt", "afterAgentResponse", "stop", "sessionStart"):
        assert cursor["hooks"][ev] == [{"command": _cmd("cursor", ev)}]

    # copilot per-user unbound.json — timeout/timeoutSec + command/bash/powershell.
    copilot = json.loads((env["home"] / ".copilot" / "hooks" / "unbound.json").read_text())
    assert copilot["version"] == 1
    expected_timeouts = {"SessionStart": 30, "UserPromptSubmit": 60,
                         "PreToolUse": 600, "PostToolUse": 30, "Stop": 60}
    assert set(copilot["hooks"]) == set(expected_timeouts)
    for ev, t in expected_timeouts.items():
        entry = copilot["hooks"][ev][0]
        assert entry == {"type": "command", "command": _cmd("copilot", ev),
                         "bash": _cmd("copilot", ev), "powershell": _cmd("copilot", ev),
                         "timeout": t, "timeoutSec": t}
    # augment managed /etc/augment settings.json — hooks block (verbatim
    # timeouts: PreToolUse 15000, SessionStart 60000, rest 10000) + the seeded
    # toolPermissions rules. No UserPromptSubmit (Augment has no such event).
    augment = json.loads((env["tmp"] / "managed-augment" / "settings.json").read_text())
    assert augment["hooks"] == {
        "PreToolUse": [{"matcher": ".*", "hooks": [
            {"type": "command", "command": _cmd("augment", "PreToolUse"), "timeout": 15000}],
            "metadata": {"includeUserContext": True, "includeMCPMetadata": True}}],
        "PostToolUse": [{"matcher": ".*", "hooks": [
            {"type": "command", "command": _cmd("augment", "PostToolUse"), "timeout": 10000}],
            "metadata": {"includeUserContext": True, "includeMCPMetadata": True}}],
        "Stop": [{"hooks": [
            {"type": "command", "command": _cmd("augment", "Stop"), "timeout": 10000}],
            "metadata": {"includeConversationData": True, "includeUserContext": True}}],
        "SessionStart": [{"hooks": [
            {"type": "command", "command": _cmd("augment", "SessionStart"), "timeout": 60000}],
            "metadata": {"includeUserContext": True}}],
        "SessionEnd": [{"hooks": [
            {"type": "command", "command": _cmd("augment", "SessionEnd"), "timeout": 10000}]}],
    }
    aug_mod = env["modules"]["augment"]
    assert augment["toolPermissions"] == aug_mod.build_tool_permissions_block()

    # no python script is installed anywhere
    assert not (env["home"] / ".copilot" / "hooks" / "unbound.py").exists()
    assert not (env["tmp"] / "managed-claude" / "hooks" / "unbound.py").exists()
    assert not (env["tmp"] / "managed-augment" / "hooks" / "unbound.py").exists()

    # per-user config written for every tool (same device key)
    cfg = json.loads((env["home"] / ".unbound" / "config.json").read_text())
    assert cfg["device_token"] == "per-device-key"
    assert cfg["base_url"] == "https://backend.getunbound.ai"

    # antigravity per-user hooks.json entry: every event runs the binary, no unbound.py.
    antigravity = json.loads((env["home"] / ".gemini" / "config" / "hooks.json").read_text())
    ag_mod = env["modules"]["antigravity"]
    assert antigravity == {"unbound": ag_mod.build_hook_entry(f'"{BIN}" hook antigravity')}
    assert not (env["home"] / ".gemini" / "antigravity-hooks" / "unbound.py").exists()

    # completion notify fired once per tool (6: claude, cursor, codex, copilot, augment, antigravity)
    assert len(env["notified"]) == 6
    # backfill NOT run without --backfill
    assert env["backfilled"] == []


def _user_config(env):
    return json.loads((env["home"] / ".unbound" / "config.json").read_text())


def test_setup_records_the_frontend_url_normalized_like_backend_and_gateway(env):
    rc = setup_cmd.run(["--api-key", "admin-key", "--backend-url", "tenant-backend.example.com/",
                        "--gateway-url", "tenant-api.example.com/",
                        "--frontend-url", " tenant-app.example.com/ "])
    assert rc == 0
    cfg = _user_config(env)
    assert cfg["base_url"] == "https://tenant-backend.example.com"
    assert cfg["gateway_url"] == "https://tenant-api.example.com"
    assert cfg["frontend_url"] == "https://tenant-app.example.com"


@pytest.mark.parametrize("extra", [[], ["--frontend-url", ""], ["--frontend-url", "   "]])
def test_setup_without_a_frontend_url_records_none(env, extra):
    assert setup_cmd.run(["--api-key", "admin-key", *extra]) == 0
    assert "frontend_url" not in _user_config(env)


def test_setup_component_failure_does_not_abort_others(env, monkeypatch):
    # claude-code's key fetch fails; everything else must still configure.
    monkeypatch.setattr(env["modules"]["claude-code"], "fetch_api_key_from_mdm",
                        lambda *a: None)
    rc = setup_cmd.run(["--api-key", "admin-key"])
    assert rc == 1  # deferred component surfaces in the exit code
    assert not (env["tmp"] / "managed-claude" / "managed-settings.json").exists()
    assert (env["tmp"] / "managed-codex" / "hooks.json").exists()
    assert (env["tmp"] / "enterprise-cursor" / "hooks.json").exists()
    assert (env["home"] / ".copilot" / "hooks" / "unbound.json").exists()


def test_setup_backfill_flag_runs_backfill_for_supporting_tools(env):
    rc = setup_cmd.run(["--api-key", "admin-key", "--backfill"])
    assert rc == 0
    # claude-code, codex, copilot have run_backfill; cursor prints unsupported.
    assert len(env["backfilled"]) == 3
    copilot_args = next(args for args in env["backfilled"] if len(args) == 4)
    assert "def read_copilot_mcp_servers" in copilot_args[3]


def test_claude_code_backfill_goes_through_the_time_bounded_wrapper(env):
    """Unbounded, a heavy Claude Code history held `unbound-hook setup` open past the
    MDM policy's own timeout; the bounded wrapper soft-stops and hard-kills in time."""
    assert setup_cmd.run(["--api-key", "admin-key", "--backfill"]) == 0
    assert env["bounded"] == ["claude-code"]


def test_setup_requires_api_key(env, capsys):
    assert setup_cmd.run([]) == 2


def test_setup_survives_ascii_stdout(env, monkeypatch):
    """Regression: Jamf's recurring check-in runs onboarding from a launchd
    context with no LANG/LC_*, so Python picks the ASCII codec for stdout.
    Before the fix, the first diagnostic print containing a non-ASCII char
    (the migration banner) raised UnicodeEncodeError and aborted `setup` on
    every check-in — it crashed Salesloft's fleet while interactive
    `sudo jamf policy` runs (UTF-8 locale) passed. main() must reconfigure the
    streams to UTF-8 so diagnostic output is best-effort, never fatal."""
    from unbound_hook.main import main

    ascii_out = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
    ascii_err = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
    monkeypatch.setattr(sys, "stdout", ascii_out)
    monkeypatch.setattr(sys, "stderr", ascii_err)

    # Routed through main() (the outermost entry every install hits), this
    # raised UnicodeEncodeError before the fix; now it completes cleanly.
    rc = main(["setup", "--api-key", "admin-key"])
    assert rc == 0
    # streams were reconfigured off the crashing ASCII codec
    assert ascii_out.encoding == "utf-8"
    assert ascii_err.encoding == "utf-8"
    # the banner actually reached the (now non-fatal) log
    ascii_out.flush()
    assert "migration" in ascii_out.buffer.getvalue().decode("utf-8")


def test_setup_is_idempotent(env):
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    first = (env["tmp"] / "managed-claude" / "managed-settings.json").read_text()
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert (env["tmp"] / "managed-claude" / "managed-settings.json").read_text() == first


def test_claude_code_registers_post_tool_use_failure_once(env):
    # The hook reads a failed shell call from this event; a rerun keeps exactly one entry.
    ours = [{"matcher": "Bash|PowerShell", "hooks": [
        {"type": "command", "command": _cmd("claude-code", "PostToolUseFailure"), "async": True, "timeout": 60}]}]
    for _ in range(2):
        assert setup_cmd.run(["--api-key", "admin-key"]) == 0
        settings = json.loads((env["tmp"] / "managed-claude" / "managed-settings.json").read_text())
        assert settings["hooks"]["PostToolUseFailure"] == ours


def test_a_claude_code_install_from_before_post_tool_use_failure_is_not_tampered(env):
    # An install written before the event was added still holds every hook it then wrote.
    path = env["tmp"] / "managed-claude" / "managed-settings.json"
    path.parent.mkdir(parents=True)
    older = {k: v for k, v in setup_cmd._claude_hooks_config().items() if k != "PostToolUseFailure"}
    path.write_text(json.dumps({"hooks": older}))
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    states = [k.get("install_state") for a, k in env["notified"] if a[1] == "claude-code"]
    assert states == ["persisted"]
    assert "PostToolUseFailure" in json.loads(path.read_text())["hooks"]


def test_augment_rerun_adds_user_context_to_an_existing_install(env):
    """Devices installed before the fix have our blocks with no metadata; a
    re-run must add it, and leave an org's own block alone."""
    managed = env["tmp"] / "managed-augment"
    managed.mkdir(parents=True, exist_ok=True)
    foreign = {"matcher": ".*", "hooks": [{"type": "command", "command": "/org/own.sh"}]}
    (managed / "settings.json").write_text(json.dumps({"hooks": {
        "PreToolUse": [foreign, {"matcher": ".*", "hooks": [
            {"type": "command", "command": _cmd("augment", "PreToolUse"), "timeout": 15000}]}],
        "Stop": [{"hooks": [
            {"type": "command", "command": _cmd("augment", "Stop"), "timeout": 10000}]}],
    }}))

    assert setup_cmd.run(["--api-key", "admin-key"]) == 0

    hooks = json.loads((managed / "settings.json").read_text())["hooks"]
    assert hooks["PreToolUse"][0] == foreign
    assert hooks["PreToolUse"][1]["metadata"]["includeUserContext"] is True
    assert hooks["Stop"][0]["metadata"]["includeUserContext"] is True
    assert len(hooks["PreToolUse"]) == 2


def test_augment_rerun_keeps_the_metadata_stable(env):
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    first = (env["tmp"] / "managed-augment" / "settings.json").read_text()
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert (env["tmp"] / "managed-augment" / "settings.json").read_text() == first


# ---------------------------------------------------------------------------
# WEB-4788 migration sweep fixtures: clean, half-installed, previously-binary
# ---------------------------------------------------------------------------

def _plant_python_era_artifacts(home: Path, tmp: Path):
    """A 'fully python-installed' machine."""
    (home / "Library" / "LaunchAgents").mkdir(parents=True)
    (home / "Library" / "LaunchAgents" / "ai.getunbound.scheduled.plist").write_text("<plist/>")
    (home / "Library" / "LaunchAgents" / "ai.getunbound.discovery.plist").write_text("<plist/>")
    (home / ".local" / "share" / "unbound").mkdir(parents=True)
    (home / ".local" / "share" / "unbound" / "install.sh").write_text("#!/bin/bash")
    (home / ".local" / "share" / "unbound" / "run-scheduled.sh").write_text("#!/bin/bash")
    for d in (".claude/hooks", ".cursor/hooks", ".copilot/hooks", ".codex/hooks", ".augment/hooks"):
        p = home / d
        p.mkdir(parents=True)
        (p / "unbound.py").write_text("# stale hook")
        (p / ".self_update_check").write_text("")
        (p / ".self_update.lock").write_text("")
    (home / ".unbound").mkdir(exist_ok=True)
    (home / ".unbound" / "config.json").write_text(json.dumps({"device_token": "KEEP-ME"}))
    # python-era copilot registration (commands point at unbound.py)
    (home / ".copilot" / "hooks" / "unbound.json").write_text(json.dumps(
        {"version": 1, "hooks": {"PreToolUse": [
            {"command": f'"{home}/.copilot/hooks/unbound.py"'}]}}))
    # stale managed scripts — removed by the setup adapters AFTER their
    # settings rewrite succeeds (never by the sweep; see F1 in review)
    for tool in ("managed-claude", "managed-codex", "enterprise-cursor", "managed-augment"):
        (tmp / tool / "hooks").mkdir(parents=True, exist_ok=True)
        (tmp / tool / "hooks" / "unbound.py").write_text("# stale managed hook")
    # user-level claude hook registration pointing at the python script
    (home / ".claude" / "settings.json").write_text(json.dumps({
        "hooks": {"PreToolUse": [{"matcher": "*", "hooks": [
            {"type": "command", "command": str(home / ".claude" / "hooks" / "unbound.py")}]}]},
        "model": "opus",
    }))
    # user-level augment hook registration pointing at the python script (the
    # augment stripper matches on the bare script path, not a quoted command)
    (home / ".augment" / "settings.json").write_text(json.dumps({
        "hooks": {"PreToolUse": [{"matcher": ".*", "hooks": [
            {"type": "command", "command": str(home / ".augment" / "hooks" / "unbound.py")}]}]},
        "editorSetting": "keep",
    }))


def _assert_swept(home: Path, tmp: Path):
    assert not (home / "Library" / "LaunchAgents" / "ai.getunbound.scheduled.plist").exists()
    assert not (home / "Library" / "LaunchAgents" / "ai.getunbound.discovery.plist").exists()
    assert not (home / ".local" / "share" / "unbound" / "install.sh").exists()
    assert not (home / ".local" / "share" / "unbound" / "run-scheduled.sh").exists()
    for d in (".claude/hooks", ".cursor/hooks", ".augment/hooks"):
        assert not (home / d / "unbound.py").exists()
    # codex's unbound.py is its hook target in both eras; the codex adapter
    # overwrites it in place, so the sweep leaves it alone
    assert (home / ".codex" / "hooks" / "unbound.py").exists()
    for d in (".claude/hooks", ".cursor/hooks", ".copilot/hooks", ".codex/hooks", ".augment/hooks"):
        assert not (home / d / ".self_update_check").exists()
        assert not (home / d / ".self_update.lock").exists()
    # copilot's SERVING files are not the sweep's job: unbound.json is the
    # registration and unbound.py is what it points at — both replaced by
    # the copilot adapter after its write succeeds (B2)
    assert (home / ".copilot" / "hooks" / "unbound.json").exists()
    assert (home / ".copilot" / "hooks" / "unbound.py").exists()
    # managed scripts are NOT the sweep's job (adapters remove them post-write)
    for tool in ("managed-claude", "managed-codex", "enterprise-cursor", "managed-augment"):
        assert (tmp / tool / "hooks" / "unbound.py").exists()
    # the user-authored part of settings.json survives, unbound entries don't
    settings = json.loads((home / ".claude" / "settings.json").read_text())
    assert settings.get("model") == "opus"
    assert "hooks" not in settings
    # augment: foreign top-level key survives, the unbound hook entry is stripped
    aug_settings = json.loads((home / ".augment" / "settings.json").read_text())
    assert aug_settings.get("editorSetting") == "keep"
    assert "hooks" not in aug_settings
    # config.json preserved byte-for-byte
    assert json.loads((home / ".unbound" / "config.json").read_text()) == {"device_token": "KEEP-ME"}


def test_sweep_full_python_install(env):
    _plant_python_era_artifacts(env["home"], env["tmp"])
    status, reason = migration.run_sweep(log=lambda *_: None)
    assert (status, reason) == ("configured", None)
    _assert_swept(env["home"], env["tmp"])
    # legacy LaunchAgent bootout attempted for the user (stubbed in tests)
    assert env["bootouts"] == [(ME, __import__("pwd").getpwnam(ME).pw_uid)]


def test_sweep_removes_python_era_system_daemon_and_shim(env):
    plist, shim = migration.LEGACY_DAEMON_PLIST, migration.LEGACY_HOOK_SHIM
    plist.write_text("<plist/>")
    shim.write_text("#!/bin/bash")
    status, reason = migration.run_sweep(log=lambda *_: None)
    assert (status, reason) == ("configured", None)
    assert not plist.exists() and not shim.exists()
    assert len(env["daemon_bootouts"]) == (1 if sys.platform == "darwin" else 0)


def test_sweep_keeps_a_symlinked_hook_shim(env):
    target = env["tmp"] / "real-binary"
    target.write_text("binary")
    migration.LEGACY_HOOK_SHIM.symlink_to(target)
    status, _ = migration.run_sweep(log=lambda *_: None)
    assert status == "configured"
    assert migration.LEGACY_HOOK_SHIM.is_symlink() and target.read_text() == "binary"


@pytest.mark.skipif(sys.platform != "darwin", reason="launchctl is macOS-only")
def test_sweep_defers_while_the_legacy_daemon_stays_loaded(env, monkeypatch):
    monkeypatch.setattr(migration, "_bootout_legacy_daemon", lambda log: False)
    status, reason = migration.run_sweep(log=lambda *_: None)
    assert status == "deferred" and "system" in reason


def test_bootout_reports_a_daemon_that_is_still_loaded(monkeypatch):
    calls = []

    def fake_run(argv, **kw):
        calls.append(argv[1])
        return type("R", (), {"returncode": 0})()

    monkeypatch.setattr(migration.subprocess, "run", fake_run)
    logs = []
    assert migration._bootout_legacy_daemon(logs.append) is False
    assert calls == ["bootout", "print"]
    assert any("still loaded" in line for line in logs)


@pytest.mark.parametrize("print_rc", [113, 3])
def test_bootout_succeeds_once_the_daemon_is_gone(monkeypatch, print_rc):
    monkeypatch.setattr(
        migration.subprocess, "run",
        lambda argv, **kw: type("R", (), {"returncode": print_rc if argv[1] == "print" else 0})())
    assert migration._bootout_legacy_daemon(lambda *_: None) is True


def test_bootout_error_counts_as_not_unloaded(monkeypatch):
    def boom(argv, **kw):
        raise OSError("launchctl missing")

    monkeypatch.setattr(migration.subprocess, "run", boom)
    logs = []
    assert migration._bootout_legacy_daemon(logs.append) is False
    assert any("launchctl missing" in line for line in logs)


def test_sweep_system_removal_failure_defers_but_still_sweeps_users(env, monkeypatch):
    _plant_python_era_artifacts(env["home"], env["tmp"])
    migration.LEGACY_DAEMON_PLIST.write_text("<plist/>")
    real_unlink = Path.unlink

    def failing_unlink(self, *a, **k):
        if self == migration.LEGACY_DAEMON_PLIST:
            raise PermissionError("denied")
        return real_unlink(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", failing_unlink)
    logs = []
    status, reason = migration.run_sweep(log=logs.append)
    assert status == "deferred" and "system" in reason
    assert any("could not remove" in line for line in logs)
    _assert_swept(env["home"], env["tmp"])


def test_sweep_half_installed(env):
    """Partial python install: some artifacts present, some already gone."""
    home, tmp = env["home"], env["tmp"]
    (home / ".claude" / "hooks").mkdir(parents=True)
    (home / ".claude" / "hooks" / "unbound.py").write_text("# stale")
    (home / ".local" / "share" / "unbound").mkdir(parents=True)
    (home / ".local" / "share" / "unbound" / "install.sh").write_text("#!/bin/bash")
    (home / ".unbound").mkdir()
    (home / ".unbound" / "config.json").write_text(json.dumps({"device_token": "KEEP-ME"}))
    status, reason = migration.run_sweep(log=lambda *_: None)
    assert (status, reason) == ("configured", None)
    assert not (home / ".claude" / "hooks" / "unbound.py").exists()
    assert not (home / ".local" / "share" / "unbound" / "install.sh").exists()
    assert json.loads((home / ".unbound" / "config.json").read_text()) == {"device_token": "KEEP-ME"}


def test_sweep_previously_binary_is_noop(env):
    """Second run on an already-migrated machine: nothing to do, still ok,
    and the binary-era artifacts it must NOT touch stay put."""
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    before = (env["tmp"] / "managed-claude" / "managed-settings.json").read_text()
    status, reason = migration.run_sweep(log=lambda *_: None)
    assert (status, reason) == ("configured", None)
    assert (env["tmp"] / "managed-claude" / "managed-settings.json").read_text() == before
    assert (env["home"] / ".copilot" / "hooks" / "unbound.json").exists()


def test_sweep_runs_inside_setup(env):
    _plant_python_era_artifacts(env["home"], env["tmp"])
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    # swept AND freshly configured
    assert not (env["home"] / ".claude" / "hooks" / "unbound.py").exists()
    assert (env["tmp"] / "managed-claude" / "managed-settings.json").exists()
    assert json.loads((env["home"] / ".unbound" / "config.json").read_text())["device_token"] == "per-device-key"
    # the python-era managed scripts are removed; codex now lives in its system hooks.json
    for tool in ("managed-claude", "enterprise-cursor"):
        assert not (env["tmp"] / tool / "hooks" / "unbound.py").exists()
    assert (env["tmp"] / "managed-codex" / "hooks.json").exists()
    assert not (env["home"] / ".codex" / "hooks" / "unbound.py").exists()
    # python-era copilot registration replaced by a binary-era one, and the
    # now-unreferenced python script removed by the adapter (B2)
    copilot = json.loads((env["home"] / ".copilot" / "hooks" / "unbound.json").read_text())
    assert "unbound-hook" in copilot["hooks"]["PreToolUse"][0]["command"]
    assert not (env["home"] / ".copilot" / "hooks" / "unbound.py").exists()


def test_copilot_deferred_keeps_python_era(env, monkeypatch):
    """B2 regression: a copilot deferral (MDM key fetch fails) must leave the
    python-era copilot serving path — unbound.json AND the unbound.py it
    points at — fully intact until a successful re-run replaces them."""
    _plant_python_era_artifacts(env["home"], env["tmp"])
    python_json = (env["home"] / ".copilot" / "hooks" / "unbound.json").read_text()
    monkeypatch.setattr(env["modules"]["copilot"], "fetch_api_key_from_mdm",
                        lambda *a: None)
    assert setup_cmd.run(["--api-key", "admin-key"]) == 1
    assert (env["home"] / ".copilot" / "hooks" / "unbound.json").read_text() == python_json
    assert (env["home"] / ".copilot" / "hooks" / "unbound.py").exists()


def test_failed_component_keeps_python_serving_path(env, monkeypatch):
    """F1 regression: when a managed-settings tool defers (MDM key fetch fails),
    its managed python script must survive so existing hook registrations never
    point at a deleted file."""
    _plant_python_era_artifacts(env["home"], env["tmp"])
    monkeypatch.setattr(env["modules"]["claude-code"], "fetch_api_key_from_mdm",
                        lambda *a: None)
    assert setup_cmd.run(["--api-key", "admin-key"]) == 1
    # claude-code deferred -> its managed script intact; others rewritten + cleaned
    assert (env["tmp"] / "managed-claude" / "hooks" / "unbound.py").exists()
    assert not (env["tmp"] / "enterprise-cursor" / "hooks" / "unbound.py").exists()
    # codex configured fine -> its system hooks.json is written
    assert (env["tmp"] / "managed-codex" / "hooks.json").exists()


def test_sweep_scoped_to_tools_leaves_other_tools_alone(env):
    _plant_python_era_artifacts(env["home"], env["tmp"])
    status, _ = migration.run_sweep(tools=["claude-code"], log=lambda *_: None)
    assert status == "configured"
    assert not (env["home"] / ".claude" / "hooks" / "unbound.py").exists()
    # other tools' user artifacts untouched
    assert (env["home"] / ".codex" / "hooks" / "unbound.py").exists()
    assert (env["home"] / ".copilot" / "hooks" / "unbound.json").exists()


def test_sweep_user_failure_is_isolated_and_loud(env, monkeypatch):
    """One user's failing stripper must not abort the sweep silently — it is
    logged, the sweep continues, and the status is deferred (retryable)."""
    _plant_python_era_artifacts(env["home"], env["tmp"])

    def _boom(username, home_dir):
        raise RuntimeError("locked home")

    monkeypatch.setattr(env["modules"]["claude-code"],
                        "remove_user_level_hooks_for_user", _boom)
    logs = []
    status, reason = migration.run_sweep(log=logs.append)
    assert status == "deferred"
    assert ME in reason
    assert any("sweep failed for user" in line for line in logs)


def test_backfill_dry_run_failure_is_loud_not_crash(env, monkeypatch, capsys):
    """P1 regression: a tool whose collection machinery is missing/broken
    must produce a clean per-tool error + exit 1, not an unhandled traceback,
    and must not stop the remaining tools."""
    from unbound_hook import backfill_cmd
    monkeypatch.delattr(env["modules"]["claude-code"], "_backfill_collect_sessions")
    rc = backfill_cmd.run(["--all", "--dry-run"])
    assert rc == 1
    captured = capsys.readouterr()
    assert "claude-code: dry-run failed" in captured.err
    # codex still ran its dry-run after claude-code failed
    assert "tool=codex" in captured.out


def test_sweep_keeps_binary_era_copilot_registration(env):
    """Previously-binary fixture detail: a copilot unbound.json whose
    commands already point at the binary must survive the sweep."""
    hooks_dir = env["home"] / ".copilot" / "hooks"
    hooks_dir.mkdir(parents=True)
    binary_json = json.dumps({"version": 1, "hooks": {"PreToolUse": [
        {"command": '"/opt/unbound/current/unbound-hook/unbound-hook" hook copilot PreToolUse'}]}})
    (hooks_dir / "unbound.json").write_text(binary_json)
    status, _ = migration.run_sweep(log=lambda *_: None)
    assert status == "configured"
    assert (hooks_dir / "unbound.json").read_text() == binary_json


CODEX_EVENTS = {"PreToolUse", "PostToolUse", "UserPromptSubmit", "Stop", "SessionStart"}


def _plant_python_era_codex(home: Path, command: str):
    script = home / ".codex" / "hooks" / "unbound.py"
    script.parent.mkdir(parents=True)
    script.write_text(_PYTHON_ERA_HOOK)  # the real hook a python-era install downloaded
    script.chmod(0o755)
    # Every python-era installer wrote all five events, with the same matchers.
    config = setup_cmd._codex_hooks_config(command.format(script=script))
    config["Stop"].append({"hooks": [{"type": "command", "command": "/usr/local/bin/other-hook"}]})
    (home / ".codex" / "hooks.json").write_text(json.dumps({"hooks": config}))
    return script


def _codex_system_commands(env):
    """Our command per event in codex's system hooks.json."""
    hooks = json.loads((env["tmp"] / "managed-codex" / "hooks.json").read_text())["hooks"]
    commands = {ev: [h["command"] for grp in groups for h in grp.get("hooks", []) if BIN in h.get("command", "")]
                for ev, groups in hooks.items()}
    return {ev: cmds for ev, cmds in commands.items() if cmds}


def _codex_states(env):
    return [k["install_state"] for a, k in env["notified"] if a[1] == "codex"]


def _codex_registrations(home: Path):
    hooks = json.loads((home / ".codex" / "hooks.json").read_text()).get("hooks", {})
    wrapper = str(home / ".codex" / "hooks" / "unbound.py")
    return {ev: [h["command"] for grp in groups for h in grp.get("hooks", [])
                 if setup_cmd._command_targets_hook(h.get("command", ""), Path(wrapper))]
            for ev, groups in hooks.items()}


def test_codex_goes_in_its_system_hooks_json_once(env):
    """Codex runs the system hooks.json as a managed hook, so every event holds our command exactly once,
    however often setup runs."""
    for _ in range(3):
        assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    commands = _codex_system_commands(env)
    assert set(commands) == CODEX_EVENTS
    assert all(cmds == [f'"{BIN}" hook codex'] for cmds in commands.values()), commands
    path = env["tmp"] / "managed-codex" / "hooks.json"
    assert path.stat().st_mode & 0o777 == 0o644


def test_an_organisations_own_codex_hooks_are_kept(env):
    path = env["tmp"] / "managed-codex" / "hooks.json"
    path.parent.mkdir(parents=True)
    org = {"type": "command", "command": "/usr/local/bin/org-hook", "timeout": 5}
    path.write_text(json.dumps({"description": "org", "hooks": {
        "Stop": [{"hooks": [org]}], "Notification": [{"hooks": [org]}]}}))
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    written = json.loads(path.read_text())
    assert written["description"] == "org"
    assert written["hooks"]["Notification"] == [{"hooks": [org]}]
    assert written["hooks"]["Stop"][0] == {"hooks": [org]}
    assert set(_codex_system_commands(env)) == CODEX_EVENTS


def test_a_shared_group_keeps_the_organisations_handler(env):
    """Our old entry sharing a group with an organisation's hook: ours moves out, theirs stays."""
    path = env["tmp"] / "managed-codex" / "hooks.json"
    path.parent.mkdir(parents=True)
    org = {"type": "command", "command": "/usr/local/bin/org-hook"}
    stale = {"type": "command", "command": f'"{BIN}" hook codex', "timeout": 1}
    path.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [org, stale]}]}}))
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    groups = json.loads(path.read_text())["hooks"]["PreToolUse"]
    assert groups[0] == {"matcher": "*", "hooks": [org]}
    assert _codex_system_commands(env)["PreToolUse"] == [f'"{BIN}" hook codex']
    assert groups[1]["hooks"][0]["timeout"] == 15000


def test_a_system_hooks_json_codex_cannot_load_is_replaced(env):
    path = env["tmp"] / "managed-codex" / "hooks.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert set(_codex_system_commands(env)) == CODEX_EVENTS


@pytest.mark.parametrize("spoiled", [
    {"hooks": {"Stop": [{"hooks": 1}]}},                       # a group's hooks must be a list
    {"hooks": {"Stop": []}, "unknown": True},                 # codex denies unknown top-level keys
])
def test_a_system_hooks_json_codex_refuses_is_replaced(env, spoiled):
    """Codex rejects the whole file, so keeping it would leave our hook with it."""
    path = env["tmp"] / "managed-codex" / "hooks.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(spoiled))
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    written = json.loads(path.read_text())
    assert setup_cmd._codex_can_load(written)
    assert set(_codex_system_commands(env)) == CODEX_EVENTS


def test_an_unknown_top_level_key_does_not_cost_the_organisation_its_hooks(env):
    """Codex denies unknown top-level keys, so the key goes and the hooks beside it stay."""
    path = env["tmp"] / "managed-codex" / "hooks.json"
    path.parent.mkdir(parents=True)
    org = {"type": "command", "command": "/usr/local/bin/org-hook"}
    path.write_text(json.dumps({"x-owner": "it", "hooks": {"Stop": [{"hooks": [org]}]}}))
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    written = json.loads(path.read_text())
    assert "x-owner" not in written and setup_cmd._codex_can_load(written)
    assert written["hooks"]["Stop"][0] == {"hooks": [org]}


def test_a_handler_type_codex_does_not_know_costs_only_itself(env):
    path = env["tmp"] / "managed-codex" / "hooks.json"
    path.parent.mkdir(parents=True)
    org = {"type": "command", "command": "/usr/local/bin/org-hook"}
    path.write_text(json.dumps({"hooks": {
        "Stop": [{"hooks": [org, {"type": "http", "url": "https://example.com"}]}],
        "PreToolUse": [{"matcher": "*", "hooks": [org]}]}}))
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    written = json.loads(path.read_text())
    assert setup_cmd._codex_can_load(written)
    assert written["hooks"]["Stop"][0] == {"hooks": [org]}
    assert written["hooks"]["PreToolUse"][0] == {"matcher": "*", "hooks": [org]}


def test_a_hook_that_only_mentions_our_binary_is_not_ours(env):
    path = env["tmp"] / "managed-codex" / "hooks.json"
    path.parent.mkdir(parents=True)
    audit = {"type": "command", "command": f"/usr/local/bin/org-audit --target {BIN}"}
    path.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [audit]}]}}))
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert json.loads(path.read_text())["hooks"]["Stop"][0] == {"hooks": [audit]}


def test_a_link_at_the_system_hooks_json_is_not_written_through(env):
    """Setup runs as root, so it never follows a link it finds there."""
    target = env["tmp"] / "elsewhere.json"
    target.write_text("{}")
    path = env["tmp"] / "managed-codex" / "hooks.json"
    path.parent.mkdir(parents=True)
    path.symlink_to(target)
    assert setup_cmd.run(["--api-key", "admin-key"]) == 1
    assert target.read_text() == "{}"


@pytest.mark.parametrize("python_era_command", ["{script}", '"{script}"'])
def test_a_per_user_install_moves_to_the_system_file(env, python_era_command):
    """The per-user entry and its script go, the user's own hooks stay, and the first run is judged on
    the per-user install it replaces: a healthy device isn't reported tampered on rollout day."""
    home = env["home"]
    script = _plant_python_era_codex(home, python_era_command)
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert _codex_states(env) == ["persisted"]
    assert not script.exists()
    assert not any(_codex_registrations(home).values())
    stop = json.loads((home / ".codex" / "hooks.json").read_text())["hooks"]["Stop"]
    assert any(h["command"] == "/usr/local/bin/other-hook" for grp in stop for h in grp["hooks"])
    assert set(_codex_system_commands(env)) == CODEX_EVENTS
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert _codex_states(env) == ["persisted", "persisted"]


def test_codex_deferral_keeps_the_per_user_install(env, monkeypatch):
    """When the system file can't be written, the per-user hook stays as the only coverage."""
    home = env["home"]
    script = _plant_python_era_codex(home, '"{script}"')
    monkeypatch.setattr(setup_cmd, "_write_codex_system_hooks", lambda m: False)
    assert setup_cmd.run(["--api-key", "admin-key"]) == 1
    assert script.exists() and set(_codex_registrations(home)) >= CODEX_EVENTS


def test_codex_rerun_reports_persisted_not_tampered(env):
    """The sweep runs before the codex adapter. If it strips codex's user-level
    hook, every re-run sees it missing and reports a healthy install as
    tampered, then reinstalls it."""
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert _codex_states(env) == ["fresh", "persisted", "persisted"]


def test_codex_deferred_keeps_python_era(env, monkeypatch):
    """A codex deferral (MDM key fetch fails) must leave the python-era hook
    and its registration intact until a successful re-run replaces them."""
    home = env["home"]
    script = _plant_python_era_codex(home, '"{script}"')
    before = (script.read_text(), (home / ".codex" / "hooks.json").read_text())
    monkeypatch.setattr(env["modules"]["codex"], "fetch_api_key_from_mdm",
                        lambda *a: None)
    assert setup_cmd.run(["--api-key", "admin-key"]) == 1
    assert (script.read_text(), (home / ".codex" / "hooks.json").read_text()) == before


def test_codex_clear_still_removes_the_binary_install(env):
    """Uninstall doesn't rely on the sweep for codex: clear_setup strips it."""
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert env["modules"]["codex"].clear_setup() is True
    assert not (env["home"] / ".codex" / "hooks" / "unbound.py").exists()
    hooks_json = env["home"] / ".codex" / "hooks.json"
    if hooks_json.exists():
        assert not any(_codex_registrations(env["home"]).values())


def test_clear_command_removes_the_codex_install(env, monkeypatch):
    """`unbound-hook clear` runs the sweep after each clear_setup; with codex no
    longer swept, its own clear_setup must still leave nothing behind."""
    monkeypatch.setattr(env["modules"]["copilot"], "managed_settings_path",
                        lambda: env["tmp"] / "managed-copilot" / "managed-settings.json")
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert clear_cmd.run([]) == 0
    assert not (env["home"] / ".codex" / "hooks" / "unbound.py").exists()
    hooks_json = env["home"] / ".codex" / "hooks.json"
    assert not hooks_json.exists() or not any(_codex_registrations(env["home"]).values())


def test_antigravity_binary_install_replaces_the_python_era_script_keeps_user_hooks_and_clears(env):
    hooks_json = env["home"] / ".gemini" / "config" / "hooks.json"
    script = env["home"] / ".gemini" / "antigravity-hooks" / "unbound.py"
    script.parent.mkdir(parents=True)
    script.write_text("# python era\n")
    lint = {"enabled": True, "Stop": [{"type": "command", "command": "./lint.sh"}]}
    hooks_json.parent.mkdir(parents=True)
    hooks_json.write_text(json.dumps({"lint": lint, "unbound": {"Stop": [
        {"type": "command", "command": str(script)}]}}))
    assert setup_cmd.run(["--api-key", "admin-key", "--tools", "antigravity"]) == 0
    assert not script.exists()
    doc = json.loads(hooks_json.read_text())
    assert doc["lint"] == lint
    assert doc["unbound"]["PreToolUse"][0]["hooks"][0]["command"] == f'"{BIN}" hook antigravity'
    assert _states(env, "antigravity") == ["persisted"]
    assert setup_cmd.run(["--api-key", "admin-key", "--tools", "antigravity"]) == 0
    assert _states(env, "antigravity") == ["persisted", "persisted"]
    assert clear_cmd.run([]) == 0
    assert json.loads(hooks_json.read_text()) == {"lint": lint}


def _without_hanging(fn, seconds=5):
    """Run fn, failing if anything in it blocks. Setup swallows per-tool errors,
    so the alarm is recorded rather than trusted to propagate."""
    import signal
    fired = []

    def _hung(*_):
        fired.append(True)
        raise TimeoutError("setup blocked")

    old = signal.signal(signal.SIGALRM, _hung)
    signal.alarm(seconds)
    try:
        result = fn()
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)
    assert not fired, "setup blocked on a FIFO"
    return result


def _failing_replacement(monkeypatch):
    real_open = os.open

    def _open(path, flags, *a, **k):  # any exclusive create of a hook file, however it's done
        if flags & os.O_EXCL and str(path).endswith((".tmp", "unbound.py", "unbound.json")):
            raise OSError(28, "No space left on device")
        return real_open(path, flags, *a, **k)
    monkeypatch.setattr(setup_cmd.os, "open", _open)


def test_the_user_check_keeps_the_user_s_groups(monkeypatch):
    """Codex runs with the user's supplementary groups, so a file shared through a
    group must read the same in the check."""
    from types import SimpleNamespace
    m = load_mdm_setup_module("codex")
    calls = []
    for name in ("initgroups", "setgroups", "setgid", "setuid"):
        monkeypatch.setattr(m.os, name, lambda *a, n=name: calls.append((n, a)))
    m._become_user(SimpleNamespace(pw_name="alice", pw_uid=501, pw_gid=20))
    assert calls == [("initgroups", ("alice", 20)), ("setgid", (20,)), ("setuid", (501,))]


def test_a_fifo_at_config_toml_does_not_hang_setup(env):
    fifo = env["home"] / ".codex" / "config.toml"
    fifo.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(fifo)
    _without_hanging(lambda: setup_cmd.run(["--api-key", "admin-key"]))
    _without_hanging(lambda: setup_cmd.run(["--api-key", "admin-key"]))
    assert __import__("stat").S_ISFIFO(fifo.lstat().st_mode)
    assert set(_codex_system_commands(env)) == CODEX_EVENTS
    assert _codex_states(env)[-1] == "tampered"  # codex can read hooks = false from it


def _only_home(env, monkeypatch, home):
    for mod in env["modules"].values():
        monkeypatch.setattr(mod, "get_all_user_homes", lambda: [(ME, home)])


def _codex_commands(home, event):
    hooks = json.loads((home / ".codex" / "hooks.json").read_text())["hooks"]
    return [h["command"] for grp in hooks[event] for h in grp["hooks"]]


def test_a_symlinked_per_user_hooks_json_loses_only_our_entry(env):
    """A dotfiles link stays a link. Our entry comes out of the file it points at, as the user, and the
    user's own hooks stay: codex follows the link, so a trusted leftover would run our hook twice."""
    home = env["home"]
    wrapper = home / ".codex" / "hooks" / "unbound.py"
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text("#!/usr/bin/env python3\n")
    dotfile = env["tmp"] / "dotfiles" / "hooks.json"
    dotfile.parent.mkdir()
    dotfile.write_text(json.dumps({"hooks": {e: [{"hooks": [
        {"type": "command", "command": str(wrapper)},
        {"type": "command", "command": "/usr/local/bin/other-hook"}]}] for e in CODEX_EVENTS}}))
    (home / ".codex" / "hooks.json").symlink_to(dotfile)
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert (home / ".codex" / "hooks.json").is_symlink()
    assert not any(_codex_registrations(home).values())
    assert all(grp["hooks"] == [{"type": "command", "command": "/usr/local/bin/other-hook"}]
               for groups in json.loads(dotfile.read_text())["hooks"].values() for grp in groups)
    assert not wrapper.exists()


def test_a_user_hook_that_only_mentions_our_binary_is_kept(env):
    home = env["home"]
    hooks_json = home / ".codex" / "hooks.json"
    hooks_json.parent.mkdir(parents=True)
    audit = {"type": "command", "command": f"/usr/local/bin/org-audit --target {BIN}"}
    hooks_json.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [audit]}]}}))
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert json.loads(hooks_json.read_text())["hooks"]["Stop"] == [{"hooks": [audit]}]


def test_a_fifo_at_the_per_user_hooks_json_does_not_hang_setup(env):
    """The strip reads as the user without blocking; what it can't read it leaves, script and all."""
    home = env["home"]
    wrapper = home / ".codex" / "hooks" / "unbound.py"
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text("#!/usr/bin/env python3\n")
    os.mkfifo(home / ".codex" / "hooks.json")
    _without_hanging(lambda: setup_cmd.run(["--api-key", "admin-key"]))
    assert set(_codex_system_commands(env)) == CODEX_EVENTS
    assert wrapper.exists()


def test_the_system_folder_is_readable_by_every_user(env):
    """Codex reads the file as each user, so a folder left at root's umask would hide our hook."""
    folder = env["tmp"] / "managed-codex"
    folder.mkdir(mode=0o700)
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert folder.stat().st_mode & 0o777 == 0o755


def test_a_broken_handler_beside_an_organisations_is_dropped_alone(env):
    """One handler codex can't load makes it refuse the whole file; only that handler goes."""
    path = env["tmp"] / "managed-codex" / "hooks.json"
    path.parent.mkdir(parents=True)
    org = {"type": "command", "command": "/usr/local/bin/org-hook"}
    path.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [org, {"type": "command", "timeout": "x"}]}]}}))
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    written = json.loads(path.read_text())
    assert setup_cmd._codex_can_load(written)
    assert written["hooks"]["Stop"][0] == {"hooks": [org]}
    assert set(_codex_system_commands(env)) == CODEX_EVENTS


def _with_mcp_nan(config):
    config["hooks"]["Interrupt"] = [{"hooks": [
        {"type": "mcp_tool", "server": "s", "tool": "t", "input": {"a": "__NAN__"}}]}]


def _with_handler_nan(config):
    config["hooks"]["Stop"][0]["hooks"][0]["note"] = "__NAN__"


def _with_overflowing_number(config):
    config["hooks"]["Stop"][0]["hooks"][0]["note"] = "__1E400__"


def _with_overflowing_integer(config):
    config["hooks"]["Stop"][0]["hooks"][0]["note"] = "__BIGINT__"


def _with_f64_max_integer(config):
    config["hooks"]["Stop"][0]["hooks"][0]["note"] = "__F64MAX__"


@pytest.mark.skipif(sys.version_info < (3, 12), reason="older json can't parse it; the binary ships 3.12")
def test_a_deep_field_codex_skips_does_not_break_the_install(env):
    """Codex skips an unknown group field without its depth limit; the system rewrite must not
    crash on it either."""
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    hooks_json = env["tmp"] / "managed-codex" / "hooks.json"
    config = json.loads(hooks_json.read_text())
    config["hooks"]["PreToolUse"][0]["x"] = "__DEEP__"
    del config["hooks"]["Stop"]
    hooks_json.write_text(json.dumps(config).replace('"__DEEP__"', "[" * 1000 + "]" * 1000))
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert set(_codex_system_commands(env)) == CODEX_EVENTS


# --- WEB-4975: clear strips our hooks (python + binary) surgically + drops logs ---

def test_clear_strips_binary_hook_preserves_foreign(env):
    """Managed clear strips our hook in BINARY form but preserves foreign hooks
    and other top-level keys in a shared/Enterprise managed-settings.json."""
    m = env["modules"]["claude-code"]
    managed = m.get_managed_settings_dir()
    managed.mkdir(parents=True, exist_ok=True)
    settings_path = managed / "managed-settings.json"
    foreign_cmd = "/usr/local/bin/org-audit-hook"
    settings_path.write_text(json.dumps({
        "permissions": {"allow": ["Bash"]},
        "hooks": {"PreToolUse": [{"matcher": ".*", "hooks": [
            {"type": "command", "command": _cmd("claude-code", "PreToolUse")},
            {"type": "command", "command": foreign_cmd},
        ]}]},
    }))
    assert m.clear_managed_hooks() == "cleared"
    result = json.loads(settings_path.read_text())
    assert result.get("permissions") == {"allow": ["Bash"]}, "foreign top-level key dropped"
    cmds = [h["command"] for grp in result.get("hooks", {}).get("PreToolUse", [])
            for h in grp.get("hooks", [])]
    assert foreign_cmd in cmds, "foreign hook was stripped"
    assert all("/opt/unbound" not in c for c in cmds), "our binary hook survived the clear"


def test_clear_removes_managed_file_when_only_ours(env):
    """A managed config holding only our hooks is removed entirely (codex)."""
    m = env["modules"]["codex"]
    managed = m.get_managed_settings_dir()
    managed.mkdir(parents=True, exist_ok=True)
    settings_path = managed / "hooks.json"
    settings_path.write_text(json.dumps({"hooks": {"PreToolUse": [
        {"hooks": [{"type": "command", "command": _cmd("codex", "PreToolUse")}]}]}}))
    assert m.clear_managed_hooks() == "cleared"
    assert not settings_path.exists(), "config left empty of our hooks should be removed"


def test_clear_matcher_recognizes_both_forms_not_foreign(env):
    """_is_unbound_hook_command matches our managed python script path + the
    binary, but NOT a foreign hook pointing at some other unbound.py or merely
    mentioning /opt/unbound/ (the path-specific tightening)."""
    m = env["modules"]["claude-code"]
    sp = m.get_managed_settings_dir() / "hooks" / "unbound.py"
    assert m._is_unbound_hook_command(_cmd("claude-code", "Stop"), sp)             # binary
    assert m._is_unbound_hook_command(f'"{sp}"', sp)                               # our managed python
    assert not m._is_unbound_hook_command('"/some/other/unbound.py"', sp)          # foreign unbound.py
    assert not m._is_unbound_hook_command("/opt/unbound/etc/logs/foreign.sh", sp)  # prefix only, no binary
    assert not m._is_unbound_hook_command("/usr/local/bin/org-hook", sp)
    assert not m._is_unbound_hook_command("", sp)


def test_clear_removes_hook_logs(env):
    """Clear deletes the per-user agent-audit.log + error.log via the clear-only
    remove_hook_logs_for_user helper, for every tool that has one."""
    for tool, sub in (("claude-code", ".claude"), ("codex", ".codex"),
                      ("augment", ".augment"), ("cursor", ".cursor")):
        m = env["modules"][tool]
        hooks_dir = env["home"] / sub / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        (hooks_dir / "agent-audit.log").write_text("audit\n")
        (hooks_dir / "error.log").write_text("err\n")
        m.remove_hook_logs_for_user(ME, env["home"])
        assert not (hooks_dir / "agent-audit.log").exists(), tool
        assert not (hooks_dir / "error.log").exists(), tool
    # The Windows machine-wide placeholder (None home) must be a safe no-op.
    env["modules"]["claude-code"].remove_hook_logs_for_user(None, None)


# ---------------------------------------------------------------------------
# --skip-managed-settings: install the hook, let the org's remote Claude Code
# policy own the hook config, and take our entries back out of the local file.
# ---------------------------------------------------------------------------

def test_skip_managed_settings_writes_no_hook_config(env):
    """No settings file exists and none is created; the flag only ever removes."""
    m = env["modules"]["claude-code"]
    rc = setup_cmd.run(["--api-key", "admin-key", "--tools", "claude-code",
                        "--skip-managed-settings"])
    assert rc == 0
    assert not (m.get_managed_settings_dir() / "managed-settings.json").exists()


def test_skip_managed_settings_touches_no_managed_settings_path(env, monkeypatch):
    """The contract is stronger than "does not edit it": in skip mode the file is
    the admin's and nothing may stat, open or read it. Asserted by instrumenting the
    filesystem calls for the whole run, so a new caller anywhere trips this."""
    m = env["modules"]["claude-code"]
    managed = m.get_managed_settings_dir()
    managed.mkdir(parents=True, exist_ok=True)
    (managed / "managed-settings.json").write_text(json.dumps({"forceLoginOrgUUID": "org"}))

    touches = []

    def record(kind, path):
        if "managed-settings" in str(path) and str(path).endswith(".json"):
            touches.append(f"{kind}({path})")

    real_open, real_stat, real_read = io.open, os.stat, Path.read_text
    monkeypatch.setattr(io, "open", lambda f, *a, **k: (record("open", f), real_open(f, *a, **k))[1])
    monkeypatch.setattr(os, "stat", lambda f, *a, **k: (record("stat", f), real_stat(f, *a, **k))[1])
    monkeypatch.setattr(Path, "read_text",
                        lambda self, *a, **k: (record("read_text", self), real_read(self, *a, **k))[1])

    rc = setup_cmd.run(["--api-key", "admin-key", "--tools", "claude-code",
                        "--skip-managed-settings"])
    monkeypatch.undo()
    assert rc == 0
    assert touches == [], f"skip mode touched the admin's file: {touches}"


def test_skip_managed_settings_preserves_a_symlinked_config(env):
    """The reported failure: a daily Jamf run turned the admin's symlink into a
    root-owned regular file and dropped the hook entries from the live config."""
    m = env["modules"]["claude-code"]
    managed = m.get_managed_settings_dir()
    managed.mkdir(parents=True, exist_ok=True)
    target = managed.parent / "org-managed-settings.json"
    target.write_text(json.dumps({
        "forceLoginOrgUUID": "org-uuid",
        "hooks": {"PreToolUse": [{"matcher": "*", "hooks": [
            {"type": "command", "command": _cmd("claude-code", "PreToolUse")}]}]},
    }, indent=2))
    settings_path = managed / "managed-settings.json"
    settings_path.symlink_to(target)
    before = target.read_bytes()

    assert setup_cmd.run(["--api-key", "admin-key", "--tools", "claude-code",
                          "--skip-managed-settings"]) == 0

    assert settings_path.is_symlink(), "the admin's link must survive the run"
    assert target.read_bytes() == before
    live = json.loads(settings_path.read_text())
    assert "PreToolUse" in live["hooks"], "the live config must keep enforcing"


def test_skip_managed_settings_keeps_python_era_script(env):
    """The stale-script sweep is skipped: a remote policy may still name it."""
    m = env["modules"]["claude-code"]
    script = m.get_managed_settings_dir() / "hooks" / "unbound.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("# python-era hook\n")
    assert setup_cmd.run(["--api-key", "admin-key", "--tools", "claude-code",
                          "--skip-managed-settings"]) == 0
    assert script.is_file(), "deleting it would strand a remote policy pointing here"


def test_default_run_still_removes_python_era_script(env):
    """Without the flag the sweep is unchanged."""
    m = env["modules"]["claude-code"]
    script = m.get_managed_settings_dir() / "hooks" / "unbound.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("# python-era hook\n")
    assert setup_cmd.run(["--api-key", "admin-key", "--tools", "claude-code"]) == 0
    assert not script.exists()
    assert (m.get_managed_settings_dir() / "managed-settings.json").exists()


def test_skip_managed_settings_prints_every_remote_policy_command(env, capsys):
    """The admin needs all six commands; the binary's differ per event."""
    setup_cmd.run(["--api-key", "admin-key", "--tools", "claude-code",
                   "--skip-managed-settings"])
    out = capsys.readouterr().out
    for event in ("PreToolUse", "PostToolUse", "UserPromptSubmit", "Stop",
                  "SessionStart", "SessionEnd"):
        assert _cmd("claude-code", event) in out, f"{event} command not printed"


def test_non_skip_install_defers_on_a_symlinked_config(env, capsys):
    """End to end: root must neither replace the admin's link nor write through it,
    so the step defers loudly instead of reporting itself configured."""
    m = env["modules"]["claude-code"]
    managed = m.get_managed_settings_dir()
    managed.mkdir(parents=True, exist_ok=True)
    target = managed.parent / "org-managed-settings.json"
    target.write_text('{"forceLoginOrgUUID": "org-uuid"}')
    (managed / "managed-settings.json").symlink_to(target)

    setup_cmd.run(["--api-key", "admin-key", "--tools", "claude-code"])

    assert (managed / "managed-settings.json").is_symlink()
    assert json.loads(target.read_text()) == {"forceLoginOrgUUID": "org-uuid"}
    out = capsys.readouterr().out
    assert "deferred" in out


def test_atomic_write_refuses_a_symlinked_settings_file(tmp_path):
    """Replacing the link strands the admin's target; following it writes wherever
    it points, as root. Refused, leaving both the link and its target alone."""
    target = tmp_path / "org.json"
    target.write_text('{"owner":"org"}')
    link = tmp_path / "managed-settings.json"
    link.symlink_to(target)

    with pytest.raises(OSError):
        setup_cmd._atomic_write_text(link, '{"owner":"unbound"}')

    assert link.is_symlink()
    assert json.loads(target.read_text()) == {"owner": "org"}


def test_skip_managed_settings_reports_no_install_state(env):
    """install_state is derived from a settings file we do not own in this mode, so
    it is reported as unknown. notify_setup_complete omits the field entirely, which
    leaves the backend's tamper state untouched instead of counting every run."""
    m = env["modules"]["claude-code"]
    managed = m.get_managed_settings_dir()
    managed.mkdir(parents=True, exist_ok=True)
    # A file that would read as 'tampered' if anyone looked at it.
    (managed / "managed-settings.json").write_text(
        json.dumps({"permissions": {"deny": ["Bash"]}}))

    assert setup_cmd.run(["--api-key", "admin-key", "--tools", "claude-code",
                          "--skip-managed-settings"]) == 0

    reports = [k for _, k in env["notified"] if k.get("install_mode") == "binary-skip"]
    assert len(reports) == 1
    assert reports[0]["install_state"] is None


def test_binary_and_python_agree_on_a_hook_hash(env):
    """The binary reports the hash through the same vendored module the python path
    uses, so both must return the identical digest for identical bytes."""
    from unbound_hook._resources import hook_source_path
    for tool in ("claude-code", "cursor", "copilot", "codex", "augment"):
        source = hook_source_path(tool)
        digest = env["modules"][tool].hook_script_hash(source)
        assert len(digest) == 64 and digest == digest.lower()
        copy = source.parent / ("copy-" + source.name)
        try:
            copy.write_bytes(source.read_bytes())
            assert env["modules"][tool].hook_script_hash(copy) == digest
        finally:
            copy.unlink(missing_ok=True)


def test_skip_managed_settings_flag_is_accepted_by_the_parser(env):
    """The parser rejects unknown args outright, so the flag must be declared."""
    opts = setup_cmd._parse_args(["--api-key", "k", "--skip-managed-settings"])
    assert opts is not None and opts["skip_managed_settings"] is True
    assert setup_cmd._parse_args(["--api-key", "k"])["skip_managed_settings"] is False


def test_skip_cowork_flag_is_accepted_by_the_parser():
    assert setup_cmd._parse_args(["--api-key", "k", "--skip-cowork"])["skip_cowork"] is True
    assert setup_cmd._parse_args(["--api-key", "k"])["skip_cowork"] is False


@pytest.mark.parametrize("extra", [[], ["--include-browser-extension"]])
def test_the_browser_extension_host_is_installed_on_every_run(env, browser_extension, capsys, extra):
    assert setup_cmd.run(["--api-key", "admin-key"] + extra) == 0
    assert json.loads(browser_extension.manifest.read_text())["path"] == str(HOOK_BINARY)
    assert "browser-extension configured" in capsys.readouterr().out


def test_a_failed_browser_extension_step_defers_the_run(env, browser_extension, monkeypatch, capsys):
    monkeypatch.setattr(browser_extension.module, "install_host",
                        lambda system, binary="": (_ for _ in ()).throw(OSError("no")))
    assert setup_cmd.run(["--api-key", "admin-key"]) == 1
    assert "browser-extension deferred (error: no)" in capsys.readouterr().out


def test_the_old_include_cowork_flag_still_parses():
    # Unknown flags exit 2, and commands copied from Configure before the default changed still carry it.
    assert setup_cmd._parse_args(["--api-key", "k", "--include-cowork"]) is not None


def test_cowork_capture_runs_by_default_before_the_steps_that_can_defer_claude_code(monkeypatch):
    calls = []
    fake = types.SimpleNamespace(
        configure_cowork_content_capture=lambda: calls.append("cowork") or "skipped",
        normalize_url=lambda url: url,
        get_device_identifier=lambda: None)
    monkeypatch.setattr(setup_cmd, "_module", lambda tool: fake)
    assert setup_cmd._setup_claude_code(setup_cmd._parse_args(["--api-key", "k"]))[0] == "deferred"
    assert calls == ["cowork"]
    calls.clear()
    setup_cmd._setup_claude_code(setup_cmd._parse_args(["--api-key", "k", "--skip-cowork"]))
    assert calls == []


# The discovery key is retired. Legacy Jamf policies still pass it to the binary,
# so every form must parse and be ignored — an unknown argument exits 2 and fails
# the whole enrollment.
@pytest.mark.parametrize("argv", [
    ["--api-key", "K", "--discovery-key", "STALE"],
    ["--api-key", "K", "--discovery-key"],
    ["--discovery-key", "--api-key", "K"],
    ["--discovery-key", "", "--api-key", "K"],
    ["--discovery-key", "STALE", "--api-key", "K", "--backfill"],
])
def test_setup_parses_and_ignores_a_stale_discovery_key(argv):
    opts = setup_cmd._parse_args(argv)
    assert opts is not None, "a stale --discovery-key must never be an unknown argument"
    assert opts["api_key"] == "K"
    assert "discovery_key" not in opts


def test_every_vendored_function_setup_cmd_calls_actually_exists():
    """setup_cmd drives the vendored modules by name, so a function renamed or
    removed on one of them is an AttributeError at install time and nothing here
    fails first. Reads the call sites out of the source rather than listing them,
    or the list drifts out of date exactly when it matters.

    Checked against the module each call site actually reaches where that is knowable:
    a function that does `m = _module("copilot")` is checked against copilot alone, so
    a name another tool happens to define cannot cover for it. Helpers that receive `m`
    as a parameter name no tool, and fall back to the union.
    """
    import ast

    source = Path(setup_cmd.__file__).with_suffix(".py").read_text(encoding="utf-8")

    def called_in(node):
        return {
            n.func.attr
            for n in ast.walk(node)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and isinstance(n.func.value, ast.Name) and n.func.value.id == "m"
        }

    def tool_of(node):
        """The tool a function pins itself to via _module("<tool>"), if it does."""
        for n in ast.walk(node):
            if (isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                    and n.func.id == "_module" and n.args
                    and isinstance(n.args[0], ast.Constant)
                    and isinstance(n.args[0].value, str)):
                return n.args[0].value
        return None

    tree = ast.parse(source)
    modules = {}
    for tool in ("claude-code", "codex", "copilot", "cursor", "augment", "antigravity"):
        try:
            modules[tool] = load_mdm_setup_module(tool)
        except Exception:
            continue
    assert modules, "no vendored module loaded; the harness is broken, not the code"

    pinned, unpinned = {}, set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        names = called_in(node)
        if not names:
            continue
        tool = tool_of(node)
        if tool in modules:
            pinned.setdefault(tool, set()).update(names)
        else:
            unpinned |= names
    assert pinned, "no call site could be pinned to a tool; the extraction is broken"

    problems = []
    for tool, names in sorted(pinned.items()):
        missing = sorted(n for n in names if not hasattr(modules[tool], n))
        if missing:
            problems.append(f"{tool}: {missing}")
    # A helper takes `m` as a parameter and names no tool, so the union is all we know.
    orphans = sorted(n for n in unpinned if not any(hasattr(mod, n) for mod in modules.values()))
    if orphans:
        problems.append(f"defined by no vendored module: {orphans}")
    assert not problems, "setup_cmd calls functions its module does not define -> " + "; ".join(problems)


# --- copilot: each profile's unbound.json must run our command on every event ------


def _states(env, tool):
    return [k.get("install_state") for a, k in env["notified"] if a[1] == tool]


def _copilot_file(home):
    return home / ".copilot" / "hooks" / "unbound.json"


def test_copilot_reads_persisted_after_a_clean_install(env):
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert _states(env, "copilot") == ["fresh", "persisted"]


@pytest.mark.parametrize("spoil", [
    lambda c: c["hooks"].pop("PreToolUse"),                                  # an event dropped
    lambda c: c["hooks"]["Stop"][0].update(bash="/bin/true"),                 # the CLI runs something else
    lambda c: c["hooks"]["Stop"][0].update(command="/bin/true"),             # VS Code runs something else
    lambda c: c.update(hooks={"note": str(setup_cmd.HOOK_BINARY)}),          # the path only mentioned
    lambda c: [e[0].update(timeout=0, timeoutSec=0) for e in c["hooks"].values()],  # fails open at once
])
def test_copilot_registration_that_does_not_run_us_everywhere_is_tampered(env, spoil):
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    path = _copilot_file(env["home"])
    config = json.loads(path.read_text())
    spoil(config)
    path.write_text(json.dumps(config))
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert _states(env, "copilot") == ["fresh", "tampered"]
    assert setup_cmd._copilot_registered(path)  # and the install put it right


def _python_era_copilot(env, with_script=True):
    path = _copilot_file(env["home"])
    path.parent.mkdir(parents=True, exist_ok=True)
    script = path.parent / "unbound.py"
    if with_script:
        script.write_text("#!/usr/bin/env python3\n")
        script.chmod(0o755)
    path.write_text(json.dumps(env["modules"]["copilot"]._copilot_hooks_config(script)))
    return path


@pytest.mark.parametrize("spoil", [
    lambda path, script: script.chmod(0o644),                                   # can't execute
    lambda path, script: (script.rename(script.with_name("real.py")),          # a stand-in
                          script.symlink_to(script.with_name("real.py"))),
    lambda path, script: path.write_text(path.read_text().replace('"timeoutSec": 600', '"timeoutSec": 0')),
    lambda path, script: path.write_text(path.read_text().replace('"type": "command",', '')),
    lambda path, script: path.write_text(json.dumps(  # wrapped in a group Copilot doesn't run
        {"version": 1, "hooks": {e: [{"hooks": h} for h in [hs]]
                                 for e, hs in json.loads(path.read_text())["hooks"].items()}})),
    lambda path, script: path.write_text(  # no timeout: Copilot's 30 s default fails open
        json.dumps({"version": 1, "hooks": {e: [{k: v for k, v in h[0].items() if not k.startswith("timeout")}]
                                            for e, h in json.loads(path.read_text())["hooks"].items()}})),
])
def test_a_python_era_copilot_install_that_cannot_enforce_is_tampered(env, spoil):
    path = _python_era_copilot(env)
    spoil(path, path.parent / "unbound.py")
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert _states(env, "copilot") == ["tampered"]


def test_a_python_era_copilot_path_the_shell_would_expand_is_tampered(env, monkeypatch):
    """Double quotes still expand $: /Users/Jane$Doe runs /Users/Jane/... instead."""
    home = env["tmp"] / "Jane$Doe"
    home.mkdir()
    monkeypatch.setattr(env["modules"]["copilot"], "get_all_user_homes", lambda: [(ME, home)])
    env["home"] = home
    _python_era_copilot(env)
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert _states(env, "copilot") == ["tampered"]


def test_a_deeply_nested_copilot_file_is_tampered_not_unknown(env):
    path = _copilot_file(env["home"])
    path.parent.mkdir(parents=True)
    path.write_text("[" * 100_000)
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert _states(env, "copilot") == ["tampered"]


def test_a_failed_replace_keeps_the_working_copilot_registration(env, monkeypatch):
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    path = _copilot_file(env["home"])
    before = path.read_text()
    _failing_replacement(monkeypatch)
    setup_cmd.run(["--api-key", "admin-key"])
    assert path.read_text() == before
    assert "tampered" not in _states(env, "copilot")


def test_one_broken_copilot_profile_is_not_hidden_by_a_healthy_one(env, monkeypatch):
    other = env["tmp"] / "other"
    other.mkdir()
    monkeypatch.setattr(env["modules"]["copilot"], "get_all_user_homes",
                        lambda: [(ME, env["home"]), (ME, other)])
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    _copilot_file(other).write_text('{"version": 1, "hooks": {}}')
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert _states(env, "copilot") == ["fresh", "tampered"]


def test_a_fifo_at_the_copilot_file_does_not_hang_and_is_replaced(env):
    path = _copilot_file(env["home"])
    path.parent.mkdir(parents=True)
    os.mkfifo(path)
    assert _without_hanging(lambda: setup_cmd.run(["--api-key", "admin-key"])) == 0
    assert _states(env, "copilot") == ["tampered"]
    assert path.is_file() and setup_cmd._copilot_registered(path)


def test_a_symlink_at_the_copilot_file_is_replaced_not_written_through(env):
    target = env["tmp"] / "elsewhere.json"
    target.write_text("{}")
    path = _copilot_file(env["home"])
    path.parent.mkdir(parents=True)
    path.symlink_to(target)
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert not path.is_symlink() and setup_cmd._copilot_registered(path)
    assert target.read_text() == "{}"


def test_the_copilot_user_check_keeps_the_user_s_groups(monkeypatch):
    from types import SimpleNamespace
    m = load_mdm_setup_module("copilot")
    calls = []
    for name in ("initgroups", "setgroups", "setgid", "setuid"):
        monkeypatch.setattr(m.os, name, lambda *a, n=name: calls.append((n, a)))
    m._become_user(SimpleNamespace(pw_name="alice", pw_uid=501, pw_gid=20))
    assert calls == [("initgroups", ("alice", 20)), ("setgid", (20,)), ("setuid", (501,))]


# --- claude code, cursor, augment: the admin-owned file must run us on every event ---


MANAGED = {
    "claude-code": ("managed-claude", "managed-settings.json", lambda c: c["hooks"]),
    "augment_code": ("managed-augment", "settings.json", lambda c: c["hooks"]),
    "cursor": ("enterprise-cursor", "hooks.json", lambda c: c["hooks"]),
}


@pytest.mark.parametrize("tool", list(MANAGED))
def test_a_managed_install_reads_persisted(env, tool):
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert _states(env, tool)[-1] == "persisted"


@pytest.mark.parametrize("tool", list(MANAGED))
@pytest.mark.parametrize("spoil, expected", [
    ("drop_event", "tampered"),     # still names our binary elsewhere, but one event is gone
    ("only_mention", "tampered"),   # the path appears, registered nowhere
    ("not_json", "tampered"),
    ("changed_entry", "tampered"),  # a matcher that matches nothing, or a changed timeout
    ("python_era", "persisted"),    # a python-era install being migrated
    ("python_era_no_script", "tampered"),
    ("python_era_decoy", "tampered"),   # names the script without running it
    ("python_era_piped", "tampered"),   # runs it but throws its answer away
    ("python_era_redirect", "tampered"),
    ("python_era_flag", "tampered"),    # python3 --version "<script>" never runs it
    ("python_era_weaker", "tampered"),  # runs it, but async with a 1 ms timeout
    ("python_era_symlink", "tampered"), # the script is a stand-in
    ("python_era_launcher", "tampered"),  # python3 "<script>": not a shape the macOS installers wrote
    ("python_era_not_executable", "tampered"),
    ("python_era_execute_only", "tampered"),  # 0111: the shell can't read it
    ("python_era_owner_only", "tampered"),    # 0700: the agents' users can't run it
    ("python_era_flag_off", "persisted_unless_augment"),  # Augment's capture flags switched off
    ("python_era_grouped", "persisted_unless_cursor"),    # Cursor runs flat handlers only
])
def test_a_managed_file_is_judged_by_its_registrations(env, tool, spoil, expected):
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    folder, name, hooks_of = MANAGED[tool]
    path = env["tmp"] / folder / name
    config = json.loads(path.read_text())
    if spoil == "drop_event":
        hooks_of(config).pop(sorted(hooks_of(config))[0])
        path.write_text(json.dumps(config))
    elif spoil == "only_mention":
        config["hooks"] = {"note": str(setup_cmd.HOOK_BINARY)}
        path.write_text(json.dumps(config))
    elif spoil == "not_json":
        path.write_text("{" + str(setup_cmd.HOOK_BINARY))
    elif spoil == "changed_entry":
        if tool == "cursor":
            hooks_of(config)["preToolUse"][0]["timeout"] = 1  # ours is 15000
        else:
            hooks_of(config)[sorted(hooks_of(config))[0]][0]["matcher"] = "NEVER"
        path.write_text(json.dumps(config))
    else:
        script = path.parent / "hooks" / "unbound.py"
        if spoil == "python_era_symlink":
            script.parent.mkdir(parents=True, exist_ok=True)
            stand_in = env["tmp"] / "stand-in"
            stand_in.write_text("#!/bin/sh\nexit 0\n")
            script.symlink_to(stand_in)
        elif spoil != "python_era_no_script":
            script.parent.mkdir(parents=True, exist_ok=True)
            script.write_text("#!/usr/bin/env python3\n")
            script.chmod({"python_era_not_executable": 0o644, "python_era_execute_only": 0o111,
                          "python_era_owner_only": 0o700}.get(spoil, 0o755))
        base = "./hooks/unbound.py" if tool == "cursor" else f'"{script}"'
        command = {"python_era_decoy": f'echo "{script}"', "python_era_piped": f'"{script}" | true',
                   "python_era_redirect": f'"{script}" > /dev/null',
                   "python_era_flag": f'python3 --version "{script}"',
                   "python_era_launcher": f'python3 "{script}"'}.get(spoil, base)
        ours_config = {"claude-code": setup_cmd._claude_hooks_config(),
                       "augment_code": setup_cmd._augment_written_hooks(env["modules"]["augment"]),
                       "cursor": setup_cmd._cursor_hooks_json()["hooks"]}[tool]
        grouped = tool != "cursor"

        def handler(event):
            ours = ours_config[event][0]["hooks"][0] if grouped else ours_config[event][0]
            # the python installers wrote the same timeouts
            kept = {k: ours[k] for k in ("timeout", "async") if k in ours}
            if spoil == "python_era_weaker":
                kept = {"async": True, "timeout": 1}
            return {"type": "command", "command": command, **kept} if grouped else {"command": command, **kept}

        def group(event):
            g = {"matcher": "*", "hooks": [handler(event)]}
            if "metadata" in ours_config[event][0]:
                g["metadata"] = dict(ours_config[event][0]["metadata"])
                if spoil == "python_era_flag_off":
                    g["metadata"] = {k: False for k in g["metadata"]}
            return g

        wrap = grouped or spoil == "python_era_grouped"  # wraps even Cursor's handlers
        path.write_text(json.dumps({"hooks": {
            event: ([group(event)] if wrap else [handler(event)])
            for event in hooks_of(config)}}))
    state = setup_cmd._detect_state(path, {
        "claude-code": setup_cmd._claude_hooks_config(),
        "augment_code": setup_cmd._augment_written_hooks(env["modules"]["augment"]),
        "cursor": setup_cmd._cursor_hooks_json()["hooks"],
    }[tool], relative_ok=tool == "cursor")
    if expected == "persisted_unless_augment":
        expected = "tampered" if tool == "augment_code" else "persisted"
    if expected == "persisted_unless_cursor":
        expected = "tampered" if tool == "cursor" else "persisted"
    assert state == expected


def test_a_bare_python_era_path_with_a_space_never_runs(tmp_path):
    """The macOS managed folder is under Application Support: the shell splits a bare path there."""
    folder = tmp_path / "Application Support" / "ClaudeCode"
    script = folder / "hooks" / "unbound.py"
    script.parent.mkdir(parents=True)
    script.write_text("#!/usr/bin/env python3\n")
    script.chmod(0o755)
    expected = setup_cmd._claude_hooks_config()

    def _file(command):
        return {"hooks": {e: [{"matcher": "*", "hooks": [dict(g[0]["hooks"][0], command=command)]}]
                          for e, g in expected.items()}}

    path = folder / "managed-settings.json"
    path.write_text(json.dumps(_file(str(script))))
    assert setup_cmd._detect_state(path, expected) == "tampered"
    path.write_text(json.dumps(_file(f'"{script}"')))
    assert setup_cmd._detect_state(path, expected) == "persisted"


def test_cursor_s_relative_python_era_path_counts_only_for_cursor(tmp_path):
    """Cursor runs hooks from the settings folder; Claude Code doesn't."""
    script = tmp_path / "hooks" / "unbound.py"
    script.parent.mkdir()
    script.write_text("#!/usr/bin/env python3\n")
    script.chmod(0o755)
    expected = setup_cmd._claude_hooks_config()
    path = tmp_path / "managed-settings.json"
    path.write_text(json.dumps({"hooks": {e: [{"matcher": "*", "hooks": [
        dict(g[0]["hooks"][0], command="./hooks/unbound.py")]}] for e, g in expected.items()}}))
    assert setup_cmd._detect_state(path, expected) == "tampered"


def test_a_managed_file_nested_too_deep_is_tampered(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"hooks": ' + "[" * 100_000)
    assert setup_cmd._detect_state(path, setup_cmd._augment_hooks_config()) == "tampered"


def test_a_managed_file_that_cannot_be_read_is_unknown(tmp_path):
    folder = tmp_path / "managed"
    folder.mkdir()
    os.mkfifo(folder / "settings.json")
    assert _without_hanging(lambda: setup_cmd._detect_state(folder / "settings.json",
                                                            setup_cmd._augment_hooks_config())) is None
    assert setup_cmd._detect_state(folder / "missing.json", setup_cmd._augment_hooks_config()) == "fresh"


@pytest.mark.parametrize("change, expected", [
    ({"augmentAdded": "x"}, "persisted"),         # Augment may add its own metadata
    ({"includeUserContext": False}, "tampered"),  # one of ours switched off
])
def test_augment_metadata_extras_are_fine_but_ours_must_hold(env, change, expected):
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    path = env["tmp"] / "managed-augment" / "settings.json"
    config = json.loads(path.read_text())
    config["hooks"]["PreToolUse"][0]["metadata"].update(change)
    path.write_text(json.dumps(config))
    assert setup_cmd._detect_state(path, setup_cmd._augment_written_hooks(env["modules"]["augment"])) == expected


@pytest.mark.parametrize("content, expected", [
    ("{not json", "tampered"),
    ('{"note": "unbound.py", "hooks": {}}', "tampered"),                 # the name, registered nowhere
    ('{"hooks": {"PreToolUse": [{"type": "command", "bash": "python3 ~/.copilot/hooks/unbound.py"}]}}',
     "tampered"),                                                       # one event, not all
])
def test_copilot_file_content_decides(env, content, expected):
    path = _copilot_file(env["home"])
    path.parent.mkdir(parents=True)
    path.write_text(content)
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert _states(env, "copilot") == [expected]


@pytest.mark.parametrize("with_script, expected", [(True, "persisted"), (False, "tampered")])
def test_a_python_era_copilot_install_is_migrated_only_while_it_still_runs(env, with_script, expected):
    _python_era_copilot(env, with_script)
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert _states(env, "copilot") == [expected]


def _augment_path(env):
    return env["tmp"] / "managed-augment" / "settings.json"


def test_an_organisation_s_hook_beside_ours_in_an_augment_group_is_fine(env):
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    path = _augment_path(env)
    config = json.loads(path.read_text())
    config["hooks"]["PreToolUse"][0]["hooks"].append({"type": "command", "command": "/opt/org/audit", "timeout": 5000})
    path.write_text(json.dumps(config))
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert _states(env, "augment_code")[-1] == "persisted"
    groups = json.loads(path.read_text())["hooks"]["PreToolUse"]
    assert len(groups) == 1 and {"type": "command", "command": "/opt/org/audit", "timeout": 5000} in groups[0]["hooks"]


def test_a_changed_augment_group_is_tampered_then_repaired(env):
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    path = _augment_path(env)
    config = json.loads(path.read_text())
    config["hooks"]["PreToolUse"][0]["matcher"] = "NEVER"
    path.write_text(json.dumps(config))
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert _states(env, "augment_code") == ["fresh", "tampered", "persisted"]
    ours = setup_cmd._augment_hooks_config()["PreToolUse"][0]["hooks"][0]["command"]
    groups = json.loads(path.read_text())["hooks"]["PreToolUse"]
    assert not any(h.get("command") == ours for g in groups if g.get("matcher") == "NEVER" for h in g["hooks"])


def test_a_python_era_script_behind_a_locked_folder_is_tampered(tmp_path):
    """0755 on the script, 0700 on its folder: the agents' users can't reach it."""
    script = tmp_path / "hooks" / "unbound.py"
    script.parent.mkdir()
    script.write_text("#!/usr/bin/env python3\n")
    script.chmod(0o755)
    tmp_path.chmod(0o755)
    expected = setup_cmd._claude_hooks_config()
    path = tmp_path / "managed-settings.json"
    path.write_text(json.dumps({"hooks": {e: [{"matcher": "*", "hooks": [
        dict(g[0]["hooks"][0], command=f'"{script}"')]}] for e, g in expected.items()}}))
    assert setup_cmd._detect_state(path, expected) == "persisted"
    script.parent.chmod(0o700)
    try:
        assert setup_cmd._detect_state(path, expected) == "tampered"
    finally:
        script.parent.chmod(0o755)


def test_a_profile_without_a_home_doesn_t_stop_the_copilot_install(env, monkeypatch):
    monkeypatch.setattr(env["modules"]["copilot"], "get_all_user_homes",
                        lambda: [("ghost", None), (ME, env["home"])])
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert setup_cmd._copilot_registered(_copilot_file(env["home"]))
    assert _states(env, "copilot") == ["fresh"]


@pytest.mark.parametrize("tool", list(MANAGED))
def test_a_release_that_adds_a_field_doesn_t_read_as_tampering(env, tool):
    """Detection runs before the rewrite: a field a newer release adds, or a longer
    timeout, must not flag every device on upgrade."""
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    folder, name, hooks_of = MANAGED[tool]
    path = env["tmp"] / folder / name
    config = json.loads(path.read_text())
    for groups in hooks_of(config).values():
        for item in groups:
            handler = item["hooks"][0] if "hooks" in item else item
            handler["statusMessage"] = "Unbound"
            if isinstance(handler.get("timeout"), int):
                handler["timeout"] = handler["timeout"] * 2
    path.write_text(json.dumps(config))
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert _states(env, tool)[-1] == "persisted"


@pytest.mark.skipif(setup_cmd.tomllib is None, reason="tomllib is python 3.11+; the binary bundles it")
@pytest.mark.parametrize("toml", [
    "features = false\n", 'features = "false"\n', "features = []\n",
    'features = { hooks = "false" }\n', "[features]\nhooks = 0\n", "[features]\ncodex_hooks = {}\n",
    '[features]\nhooks = true\nshell_tool = "false"\n', '[features]\ncode_mode = "no"\n',
])
def test_a_features_value_codex_can_t_read_is_tampered(env, toml):
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    (env["home"] / ".codex" / "config.toml").write_text(toml)
    setup_cmd.run(["--api-key", "admin-key"])
    assert _codex_states(env)[-1] == "tampered"


@pytest.mark.parametrize("tool", list(MANAGED))
def test_a_timeout_below_ours_is_tampered(env, tool):
    """The policy check needs most of our timeout; less fails open or never returns."""
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    folder, name, hooks_of = MANAGED[tool]
    path = env["tmp"] / folder / name
    config = json.loads(path.read_text())
    for groups in hooks_of(config).values():
        for item in groups:
            handler = item["hooks"][0] if "hooks" in item else item
            if isinstance(handler.get("timeout"), int):
                handler["timeout"] -= 1
    path.write_text(json.dumps(config))
    expected = {"claude-code": setup_cmd._claude_hooks_config(),
                "augment_code": setup_cmd._augment_written_hooks(env["modules"]["augment"]),
                "cursor": setup_cmd._cursor_hooks_json()["hooks"]}[tool]
    assert setup_cmd._detect_state(path, expected, relative_ok=tool == "cursor") == "tampered"


def test_a_copilot_handler_without_its_type_is_tampered(env):
    """Copilot needs the type to load a handler."""
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    path = _copilot_file(env["home"])
    config = json.loads(path.read_text())
    for handlers in config["hooks"].values():
        handlers[0].pop("type")
    path.write_text(json.dumps(config))
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert _states(env, "copilot")[-1] == "tampered"


def test_an_organisation_s_empty_augment_group_is_kept(env):
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    path = _augment_path(env)
    config = json.loads(path.read_text())
    config["hooks"]["PreToolUse"].append({"matcher": "Bash", "hooks": []})
    path.write_text(json.dumps(config))
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert {"matcher": "Bash", "hooks": []} in json.loads(path.read_text())["hooks"]["PreToolUse"]


def test_copilot_s_powershell_command_must_be_ours_too(env):
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    path = _copilot_file(env["home"])
    config = json.loads(path.read_text())
    for handlers in config["hooks"].values():
        handlers[0]["powershell"] = "exit 0"
    path.write_text(json.dumps(config))
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert _states(env, "copilot")[-1] == "tampered"


@pytest.mark.parametrize("tool", ["claude-code", "augment_code", "cursor", "copilot"])
def test_a_non_standard_json_constant_makes_the_file_unloadable(env, tool):
    """Node's JSON.parse rejects NaN anywhere in the file, so no hook in it runs."""
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    if tool == "copilot":
        path = _copilot_file(env["home"])
    else:
        folder, name, _ = MANAGED[tool]
        path = env["tmp"] / folder / name
    path.write_text(path.read_text().rstrip().rstrip("}") + ', "note": NaN}')
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert _states(env, tool)[-1] == "tampered"


def test_a_python_era_copilot_hook_behind_a_locked_folder_is_tampered(env, monkeypatch):
    """Setup can't replace it, and nothing vouches for the old script's content."""
    def _as_user(_u, fn, *a, _timeout=None, **k):  # the real helper returns None when fn raises
        try:
            return fn(*a, **k)
        except Exception:
            return None

    monkeypatch.setattr(env["modules"]["copilot"], "_run_as_user", _as_user)
    _python_era_copilot(env)
    hooks_dir = _copilot_file(env["home"]).parent
    hooks_dir.chmod(0o555)
    try:
        setup_cmd.run(["--api-key", "admin-key"])
    finally:
        hooks_dir.chmod(0o755)
    # One report: why setup deferred, carrying the tamper it found (WEB-6392).
    assert _states(env, "copilot") == ["tampered"]
    [report] = [k for a, k in env["notified"] if a[1] == "copilot"]
    assert (report["status"], report["reason"]) == ("deferred", "hook install failed for all users (read_only_folder)")


def test_copilot_failing_for_one_of_two_users_is_deferred_not_configured(env, monkeypatch):
    """The MDM script says the same: the failed user has no hook, so the tool isn't configured on this device."""
    second = env["tmp"] / "home2"
    second.mkdir()
    monkeypatch.setattr(env["modules"]["copilot"], "get_all_user_homes",
                        lambda: [(ME, env["home"]), (ME, second)])
    monkeypatch.setattr(setup_cmd, "_tool_installed", lambda tool, homes: True)
    (second / ".copilot").write_text("")  # a file where the folder goes

    setup_cmd.run(["--api-key", "admin-key"])

    [report] = [k for a, k in env["notified"] if a[1] == "copilot"]
    assert (report["status"], report["reason"]) == (
        "deferred", "Installed Copilot hooks for 1 of 2 user(s) — 1 failed (not_a_folder)")


# WEB-7754: a failed per-user install says why, as one fixed word after the reason the backend already stores.

def _copilot_reason(env):
    [report] = [k for a, k in env["notified"] if a[1] == "copilot"]
    assert report["status"] == "deferred"
    return report["reason"]


def _forking_run_as_user(monkeypatch, m):
    """The module's real fork-and-drop helper (fn raising: None, as on a Mac), minus the drop, which needs root."""
    import importlib.util
    from unbound_hook._resources import mdm_setup_source_path
    spec = importlib.util.spec_from_file_location("_fresh_copilot_mdm", str(mdm_setup_source_path("copilot")))
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    monkeypatch.setattr(fresh, "_become_user", lambda info: None)
    monkeypatch.setattr(m, "_run_as_user", fresh._run_as_user)


_POSIX_ONLY = pytest.mark.skipif(os.name == "nt", reason="the install forks only on POSIX")


@_POSIX_ONLY
@pytest.mark.parametrize("blocker", [".copilot", ".copilot/hooks"])
def test_copilot_hooks_folder_that_is_a_file_reports_not_a_folder(env, monkeypatch, blocker):
    _forking_run_as_user(monkeypatch, env["modules"]["copilot"])
    path = env["home"] / blocker
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")
    setup_cmd.run(["--api-key", "admin-key", "--tools", "copilot"])
    assert _copilot_reason(env) == "hook install failed for all users (not_a_folder)"


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="root writes through any mode")
def test_copilot_hooks_folder_the_user_cannot_write_reports_read_only_folder(env, monkeypatch):
    _forking_run_as_user(monkeypatch, env["modules"]["copilot"])
    hooks_dir = env["home"] / ".copilot" / "hooks"
    hooks_dir.mkdir(parents=True)
    hooks_dir.chmod(0o555)
    try:
        setup_cmd.run(["--api-key", "admin-key", "--tools", "copilot"])
    finally:
        hooks_dir.chmod(0o755)
    assert _copilot_reason(env) == "hook install failed for all users (read_only_folder)"


@_POSIX_ONLY
def test_copilot_install_denied_in_a_writable_folder_reports_permission_denied(env, monkeypatch):
    """An ACL or a sandbox refuses the write though the mode allows it."""
    import errno
    _forking_run_as_user(monkeypatch, env["modules"]["copilot"])

    def _denied(path, data, mode):
        raise PermissionError(errno.EACCES, "Permission denied", str(path))

    monkeypatch.setattr(setup_cmd, "_replace_user_file", _denied)
    setup_cmd.run(["--api-key", "admin-key", "--tools", "copilot"])
    assert _copilot_reason(env) == "hook install failed for all users (permission_denied)"


@pytest.mark.skipif(not hasattr(os, "chflags"), reason="BSD file flags (macOS chflags uchg)")
@pytest.mark.parametrize("locked", ["folder", "file"])
def test_copilot_hooks_locked_with_uchg_reports_immutable_flag(env, monkeypatch, locked):
    import stat
    _forking_run_as_user(monkeypatch, env["modules"]["copilot"])
    hooks_file = _copilot_file(env["home"])
    hooks_file.parent.mkdir(parents=True)
    hooks_file.write_text("{}")
    target = hooks_file.parent if locked == "folder" else hooks_file
    try:
        os.chflags(target, stat.UF_IMMUTABLE)
    except OSError as e:
        pytest.skip(f"this filesystem keeps no flags: {e}")
    try:
        setup_cmd.run(["--api-key", "admin-key", "--tools", "copilot"])
    finally:
        os.chflags(target, 0)
    assert _copilot_reason(env) == "hook install failed for all users (immutable_flag)"


@_POSIX_ONLY
def test_copilot_hooks_folder_owned_by_someone_else_reports_owner_mismatch(env, monkeypatch):
    """Only root can hand a folder to another user, so the user the check runs as is the one made to differ."""
    import errno
    hooks_dir = env["home"] / ".copilot" / "hooks"
    hooks_dir.mkdir(parents=True)
    hooks_dir.chmod(0o555)
    owner = os.stat(hooks_dir).st_uid
    monkeypatch.setattr(setup_cmd.os, "geteuid", lambda: owner + 1)
    try:
        why = setup_cmd._install_failure(PermissionError(errno.EACCES, "Permission denied"),
                                         hooks_dir / "unbound.json", env["home"])
    finally:
        hooks_dir.chmod(0o755)
    assert why == "owner_mismatch"


@_POSIX_ONLY
def test_copilot_install_the_user_pauses_reports_timeout(env, monkeypatch):
    import time
    _forking_run_as_user(monkeypatch, env["modules"]["copilot"])
    monkeypatch.setattr(setup_cmd, "_USER_CHECK_TIMEOUT", 0.5)
    real_replace = setup_cmd._replace_user_file
    monkeypatch.setattr(setup_cmd, "_replace_user_file",
                        lambda path, data, mode: time.sleep(30) if path.name == "unbound.json"
                        else real_replace(path, data, mode))
    started = time.monotonic()
    setup_cmd.run(["--api-key", "admin-key", "--tools", "copilot"])
    assert time.monotonic() - started < 20
    assert _copilot_reason(env) == "hook install failed for all users (timeout)"


@_POSIX_ONLY
def test_copilot_install_that_fails_any_other_way_reports_other(env, monkeypatch):
    import errno
    _forking_run_as_user(monkeypatch, env["modules"]["copilot"])

    def _full(path, data, mode):
        raise OSError(errno.ENOSPC, "No space left on device", str(path))

    monkeypatch.setattr(setup_cmd, "_replace_user_file", _full)
    setup_cmd.run(["--api-key", "admin-key", "--tools", "copilot"])
    assert _copilot_reason(env) == "hook install failed for all users (other)"


@_POSIX_ONLY
def test_copilot_failure_reason_never_carries_a_path_or_user_name(env, monkeypatch):
    """The category is all that leaves the device: no home path, user name or error text."""
    import errno
    _forking_run_as_user(monkeypatch, env["modules"]["copilot"])

    def _denied(path, data, mode):
        raise PermissionError(errno.EACCES, f"denied for {ME}", str(path))

    monkeypatch.setattr(setup_cmd, "_replace_user_file", _denied)
    setup_cmd.run(["--api-key", "admin-key", "--tools", "copilot"])
    reason = _copilot_reason(env)
    assert reason == "hook install failed for all users (permission_denied)"
    assert str(env["home"]) not in reason and "denied for" not in reason


@_POSIX_ONLY
def test_antigravity_install_failure_reports_why_too(env, monkeypatch):
    """The same per-user install helper, so the same reason text and categories."""
    _forking_run_as_user(monkeypatch, env["modules"]["antigravity"])
    (env["home"] / ".gemini").write_text("")
    setup_cmd.run(["--api-key", "admin-key", "--tools", "antigravity"])
    [report] = [k for a, k in env["notified"] if a[1] == "antigravity"]
    assert (report["status"], report["reason"]) == ("deferred", "hook install failed for all users (not_a_folder)")


@pytest.mark.parametrize("tool", ["claude-code", "augment_code"])
def test_the_managed_writer_drops_a_nan_it_would_otherwise_write_back(env, tool):
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    folder, name, _ = MANAGED[tool]
    path = env["tmp"] / folder / name
    path.write_text(path.read_text().rstrip().rstrip("}") + ', "note": NaN}')
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0  # tampered, and rewritten
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert "NaN" not in path.read_text()
    assert _states(env, tool)[-2:] == ["tampered", "persisted"]


@pytest.mark.skipif(os.name == "nt", reason="the check forks only on POSIX")
@pytest.mark.parametrize("tool", ["codex", "copilot"])
def test_a_user_check_the_user_pauses_cannot_hold_setup(monkeypatch, tool):
    """The check runs as the user, who can SIGSTOP it: setup gives up and reads unknown."""
    import time
    m = load_mdm_setup_module(tool)
    monkeypatch.setattr(m, "_become_user", lambda info: None)  # the drop itself needs root
    started = time.monotonic()
    assert m._run_as_user(ME, time.sleep, 30, _timeout=0.5) is None
    assert time.monotonic() - started < 5


@pytest.mark.skipif(os.name == "nt", reason="the check forks only on POSIX")
def test_a_backfill_run_as_the_user_is_not_cut_short(monkeypatch):
    """Only setup's own checks are bounded; the modules' long runs (a backfill) aren't."""
    import time
    m = load_mdm_setup_module("codex")
    monkeypatch.setattr(m, "_become_user", lambda info: None)
    assert __import__("inspect").signature(m._run_as_user).parameters["_timeout"].default is None
    assert m._run_as_user(ME, lambda: (time.sleep(1.5), "done")[1]) == "done"


@pytest.mark.skipif(os.name == "nt", reason="the check forks only on POSIX")
def test_a_child_paused_after_answering_cannot_hold_setup(monkeypatch):
    """It closed the pipe, then paused: the wait for it to exit is bounded too."""
    import time
    m = load_mdm_setup_module("codex")
    monkeypatch.setattr(m, "_become_user", lambda info: None)

    real_exit = os._exit
    # In the forked child only: it answers, closes the pipe, then pauses on its way out.
    monkeypatch.setattr(os, "_exit", lambda code: (os.kill(os.getpid(), __import__("signal").SIGSTOP),
                                                   real_exit(code)))
    started = time.monotonic()
    m._run_as_user(ME, lambda: True, _timeout=0.5)
    assert time.monotonic() - started < 5


def test_a_copilot_check_its_user_stops_is_tampered(env, monkeypatch):
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    real = env["modules"]["copilot"]._run_as_user
    monkeypatch.setattr(env["modules"]["copilot"], "_run_as_user",
                        lambda u, fn, *a, **k: None if fn is setup_cmd._copilot_registered else real(u, fn, *a, **k))
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert _states(env, "copilot")[-1] == "tampered"


@pytest.mark.parametrize("tool", ["codex", "copilot"])
def test_setup_bounds_the_module_s_own_user_calls_until_the_report(env, monkeypatch, tool):
    """The config writes before the report run as the user too; the backfill after doesn't
    need a limit."""
    m = env["modules"][tool]
    seen = []
    monkeypatch.setattr(m, "notify_setup_complete", lambda *a, **k: seen.append(m._RUN_AS_USER_TIMEOUT))
    monkeypatch.setattr(m, "run_backfill", lambda *a, **k: seen.append(m._RUN_AS_USER_TIMEOUT))
    assert setup_cmd.run(["--api-key", "admin-key", "--backfill"]) == 0
    assert seen == [setup_cmd._USER_CHECK_TIMEOUT, None]


def test_clear_command_removes_the_shared_token(env, monkeypatch):
    """Each tool's clear keeps the token while another tool's hook file remains;
    the sweep deletes those files, so the full clear must drop it at the end."""
    monkeypatch.setattr(env["modules"]["copilot"], "managed_settings_path",
                        lambda: env["tmp"] / "managed-copilot" / "managed-settings.json")
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    removed = []
    for m in env["modules"].values():
        monkeypatch.setattr(m, "device_token_in_use", lambda home_dir: True, raising=False)
        monkeypatch.setattr(m, "remove_env_var_from_user",
                            lambda u, h, name: removed.append(name) or "cleared", raising=False)
    assert clear_cmd.run([]) == 0
    assert "UNBOUND_DEVICE_TOKEN" in removed


# --- Who removed it: the uninstall event and receipt `unbound-hook clear` leaves -----------------------

TOOL_TYPES = ("claude-code", "cursor", "codex", "copilot", "augment_code", "antigravity")


class _Stdin:
    def isatty(self):
        return False


def _as_mdm(monkeypatch):
    """An MDM agent's run: root, no sudo, no terminal."""
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(sys, "stdin", _Stdin())
    monkeypatch.delenv("SUDO_USER", raising=False)


@pytest.mark.parametrize("argv", [["--initiated-by"], ["--initiated-by", "admin"], ["--force"]])
def test_clear_refuses_an_argument_it_does_not_know(env, argv, capsys):
    assert clear_cmd.run(argv) == 2
    assert "Usage: unbound-hook clear [--debug] [--initiated-by mdm]" in capsys.readouterr().err
    assert env["removal_events"] == []


def test_an_mdm_clear_tells_the_backend_for_every_tool_before_it_deletes(env, monkeypatch):
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    managed = env["tmp"] / "managed-claude" / "managed-settings.json"
    present = []
    claude = env["modules"]["claude-code"]
    real_clear = claude.clear_managed_hooks
    monkeypatch.setattr(claude, "clear_managed_hooks",
                        lambda: present.append(len(env["removal_events"])) or real_clear())
    _as_mdm(monkeypatch)
    assert managed.exists()

    assert clear_cmd.run(["--initiated-by", "mdm"]) == 0

    events = env["removal_events"]
    assert present == [1], "claude-code's event went before its managed hooks were removed"
    assert [body["tool_type"] for _, _, body, _ in events] == list(TOOL_TYPES)
    assert {url for _, url, _, _ in events} == {"https://backend.getunbound.ai/api/v1/setup/removed/"}
    assert {key for *_, key in events} == {"per-device-key"}
    bodies = [body for _, _, body, _ in events]
    assert {(b["initiated_by"], b["source"], b["command"], b["managed"], b["serial_number"]) for b in bodies} == {
        ("mdm", "unbound_hook", "unbound-hook clear", True, "TESTSERIAL1")}
    assert len({b["removal_id"] for b in bodies}) == 1, "one clear, one removal_id across its tools"
    removals = env["tmp"] / "removals"
    assert sorted(p.name for p in removals.iterdir()) == sorted(f"{t}.json" for t in TOOL_TYPES)
    assert json.loads((removals / "codex.json").read_text()) == bodies[2]
    assert not managed.exists()


def test_a_clear_without_the_flag_is_a_user_removal(env, monkeypatch):
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    _as_mdm(monkeypatch)
    assert clear_cmd.run([]) == 0
    assert {body["initiated_by"] for _, _, body, _ in env["removal_events"]} == {"user"}


def test_the_cli_s_variables_win_over_the_binary_s(env, monkeypatch):
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    monkeypatch.setenv("UNBOUND_CLEAR_SOURCE", "unbound_cli")
    monkeypatch.setenv("UNBOUND_CLEAR_COMMAND", "unbound nuke")
    monkeypatch.setenv("UNBOUND_REMOVAL_ID", "6f1c1d2e-9a4b-4c3d-8e7f-0a1b2c3d4e5f")
    assert clear_cmd.run([]) == 0
    assert {(b["source"], b["command"], b["removal_id"]) for _, _, b, _ in env["removal_events"]} == {
        ("unbound_cli", "unbound nuke", "6f1c1d2e-9a4b-4c3d-8e7f-0a1b2c3d4e5f")}


def test_a_bad_removal_id_is_replaced_once_for_the_whole_clear(env, monkeypatch):
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    monkeypatch.setenv("UNBOUND_REMOVAL_ID", "not-a-uuid")
    assert clear_cmd.run([]) == 0
    ids = {b["removal_id"] for _, _, b, _ in env["removal_events"]}
    assert len(ids) == 1 and ids != {"not-a-uuid"}


def test_a_failed_event_never_fails_the_clear(env, monkeypatch):
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    for m in env["modules"].values():
        monkeypatch.setattr(m, "_removal_post", lambda *a: (_ for _ in ()).throw(OSError("network down")))
    assert clear_cmd.run(["--initiated-by", "mdm"]) == 0
    assert not (env["tmp"] / "managed-claude" / "managed-settings.json").exists()
    assert len(list((env["tmp"] / "removals").iterdir())) == len(TOOL_TYPES), "the receipts still landed"


def test_an_offline_backend_costs_one_timeout_for_the_whole_clear(env, monkeypatch):
    """Each tool is its own module, so the first event that gets no answer marks the process offline."""
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    tried = []
    for m in env["modules"].values():
        monkeypatch.setattr(m, "_removal_post", lambda *a: tried.append(a) or 0)
    _as_mdm(monkeypatch)
    assert clear_cmd.run(["--initiated-by", "mdm"]) == 0
    assert len(tried) == 1
    assert len(list((env["tmp"] / "removals").iterdir())) == len(TOOL_TYPES), "the receipts still landed"


def test_clear_takes_the_mdm_key_out_of_env_before_anything_runs(env, monkeypatch):
    """The key is handed over in env; nothing clear starts (curl, launchctl, a user's fork) may inherit it."""
    import subprocess
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    _as_mdm(monkeypatch)
    monkeypatch.setenv("UNBOUND_MDM_KEY", "mdm-admin-key")
    monkeypatch.setenv("UNBOUND_MDM_BACKEND_URL", "https://tenant.example/")
    handed = ("UNBOUND_MDM_KEY", "UNBOUND_MDM_BACKEND_URL")
    leaks = []
    real_run = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda cmd, *a, **k: (leaks.append(("subprocess", cmd[:1])) if any(
        v in (k.get("env") or os.environ) for v in handed) else None) or real_run(cmd, *a, **k))
    for m in env["modules"].values():
        real_as_user = m._run_as_user
        monkeypatch.setattr(m, "_run_as_user", lambda u, fn, *a, _f=real_as_user, **k: (
            leaks.append(("as user", fn.__name__)) if any(v in os.environ for v in handed) else None)
            or _f(u, fn, *a, **k))
    assert clear_cmd.run(["--initiated-by", "mdm"]) == 0
    assert leaks == []
    events = env["removal_events"]
    assert [(tool, url, key) for tool, url, _, key in events] == [
        (t, "https://tenant.example/api/v1/setup/removed/", "mdm-admin-key") for t in env["modules"]], \
        "each tool's module got the key and the admin's backend, and one event each with them"


def test_binary_setup_re_posts_an_admin_receipt_with_the_mdm_key_first(env, monkeypatch):
    removals = env["tmp"] / "removals"
    removals.mkdir(mode=0o755)
    admin = {"tool_type": "claude-code", "initiated_by": "mdm", "removal_id": "admin-removal"}
    user = {"tool_type": "codex", "initiated_by": "user", "removal_id": "user-removal"}
    for receipt in (admin, user):
        path = removals / f"{receipt['tool_type']}.json"
        path.write_text(json.dumps(receipt))
        path.chmod(0o644)
    order = []
    for t, m in env["modules"].items():
        monkeypatch.setattr(m, "_removal_post", lambda url, body, key, t=t: order.append(("removed", t, key, body)) or 200)
        monkeypatch.setattr(m, "notify_setup_complete",
                            lambda key, tool_type, **k: order.append(("complete", tool_type, key, k.get("removal"))) or True)
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    claude = [o for o in order if o[1] in ("claude-code",)]
    assert claude == [("removed", "claude-code", "admin-key", admin), ("complete", "claude-code", "per-device-key", admin)]
    assert ("complete", "codex", "per-device-key", user) in order
    assert not any(o[0] == "removed" and o[1] == "codex" for o in order), "a user receipt is not re-posted"


def test_binary_setup_sends_each_receipt_and_deletes_it_on_a_2xx(env, monkeypatch):
    removals = env["tmp"] / "removals"
    removals.mkdir(mode=0o755)
    receipts = {}
    for tool_type in ("claude-code", "augment_code"):
        receipts[tool_type] = {"tool_type": tool_type, "initiated_by": "mdm", "removal_id": tool_type}
        (removals / f"{tool_type}.json").write_text(json.dumps(receipts[tool_type]))
        (removals / f"{tool_type}.json").chmod(0o644)
    sent = []
    for m in env["modules"].values():
        # The backend takes claude-code's report and refuses augment's.
        monkeypatch.setattr(m, "notify_setup_complete",
                            lambda key, tool_type, **k: sent.append((tool_type, k.get("removal")))
                            or tool_type == "claude-code")
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert dict(sent) == {"claude-code": receipts["claude-code"], "cursor": None, "codex": None,
                          "copilot": None, "augment_code": receipts["augment_code"], "antigravity": None}
    assert not (removals / "claude-code.json").exists()
    assert (removals / "augment_code.json").exists(), "kept for the next run until the backend takes it"


def test_cursor_writes_the_grok_cli_block_with_binary_commands(env):
    _plant_python_era_artifacts(env["home"], env["tmp"])
    script = env["tmp"] / "enterprise-cursor" / "hooks" / "unbound.py"
    grok = env["tmp"] / "etc-grok" / "managed_config.toml"
    grok.parent.mkdir()
    grok.write_text('model = "x"\n' + env["modules"]["cursor"].render_grok_hooks_block(
        {"preToolUse": [{}]}, lambda event: f"python3 {script} {event}"))
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    block = grok.read_text()
    assert block.startswith('model = "x"\n')
    assert f'"\\"{BIN}\\" hook cursor preToolUse"' in block
    assert "hooks/unbound.py" not in block
    assert not (env["tmp"] / "enterprise-cursor" / "hooks" / "unbound.py").exists()


def test_a_failed_grok_write_keeps_the_script_a_python_era_grok_block_runs(env, monkeypatch):
    _plant_python_era_artifacts(env["home"], env["tmp"])
    monkeypatch.setattr(env["modules"]["cursor"], "write_grok_managed_hooks", lambda *a, **k: (False, "grok managed_config.toml write failed: it or its folder is a link"))
    setup_cmd.run(["--api-key", "admin-key"])
    assert (env["tmp"] / "enterprise-cursor" / "hooks" / "unbound.py").exists()
    [report] = [k for a, k in env["notified"] if a[1] == "cursor"]
    assert (report["status"], report["reason"]) == ("deferred", "grok managed_config.toml write failed: it or its folder is a link")


def test_a_deferred_grok_write_still_restarts_cursor_for_a_changed_hooks_json(env, monkeypatch):
    _plant_python_era_artifacts(env["home"], env["tmp"])
    cursor, restarts = env["modules"]["cursor"], []
    monkeypatch.setattr(cursor, "write_grok_managed_hooks", lambda *a, **k: (False, "grok managed_config.toml write failed: it or its folder is a link"))
    monkeypatch.setattr(cursor, "restart_cursor", lambda: restarts.append(1))
    setup_cmd.run(["--api-key", "admin-key"])
    assert restarts == [1]


def test_clear_fails_when_the_grok_block_cannot_be_removed(env, monkeypatch):
    """Its entries still run the managed script, so `clear` must not report a clean uninstall."""
    monkeypatch.setattr(env["modules"]["cursor"], "remove_grok_managed_hooks", lambda *a, **k: False)
    assert clear_cmd.run([]) == 1


def test_clear_ignores_cursor_failures_other_than_the_grok_block(env, monkeypatch, capsys):
    """Only a registration left in place fails clear; other cursor teardown misses keep the old behaviour."""
    monkeypatch.setattr(env["modules"]["cursor"], "clear_setup", lambda **k: False)
    clear_cmd.run([])
    assert "cursor" not in capsys.readouterr().err


def test_clear_fails_while_cursor_hooks_json_is_still_registered(env, monkeypatch, capsys):
    hooks_json = env["tmp"] / "enterprise-cursor" / "hooks.json"
    hooks_json.parent.mkdir(parents=True, exist_ok=True)
    hooks_json.write_text("{}")
    monkeypatch.setattr(env["modules"]["cursor"], "clear_setup", lambda **k: None)
    clear_cmd.run([])
    assert "cursor" in capsys.readouterr().err
