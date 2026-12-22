"""The Grok CLI (the Cursor CLI on its grok channel) runs the Cursor hook, and the hook names which brand ran it.

Grok never reads Cursor's enterprise hooks.json, but runs Cursor-format entries from its admin-tier
managed_config.toml. Setup mirrors hooks.json there; the hook keeps the 'cursor' identity and reports
'cursor', 'grok-build' or 'grok-cli' as client_brand.
"""
import importlib.util
import json
import os
import shlex
import tomllib
from pathlib import Path
from unittest import mock

import pytest

from tests.conftest import REPO, tool_module

unbound = tool_module("cursor")
user_setup = tool_module("cursor", "setup")

_spec = importlib.util.spec_from_file_location("_cursor_mdm_setup_grok", str(REPO / "cursor/mdm/setup.py"))
mdm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mdm)

HOOKS = json.loads((REPO / "cursor" / "hooks.json").read_text())["hooks"]
SCRIPT = "/Library/Application Support/Cursor/hooks/unbound.py"


def _quoted(_event):
    return shlex.quote(SCRIPT)


def _entries(toml_text):
    return tomllib.loads(toml_text)["hooks"]


# --- the TOML block ---------------------------------------------------------

def test_block_mirrors_every_hooks_json_entry_with_its_timeout():
    parsed = _entries(mdm.render_grok_hooks_block(HOOKS, _quoted))
    assert set(parsed) == set(HOOKS)
    for event, entries in HOOKS.items():
        assert [e.get("timeout") for e in parsed[event]] == [e.get("timeout") for e in entries]
        # Cursor's own entry shape: command straight under the event, no inner `hooks` list.
        assert all(set(e) <= {"command", "timeout"} for e in parsed[event])


def test_commands_are_absolute_and_shell_quoted():
    """An admin-tier entry runs from /etc/grok, so ./hooks/unbound.py would miss; the path has a space."""
    parsed = _entries(mdm.render_grok_hooks_block(HOOKS, _quoted))
    commands = {e["command"] for entries in parsed.values() for e in entries}
    assert commands == {shlex.quote(SCRIPT)}
    assert shlex.split(commands.pop()) == [SCRIPT]


def test_binary_commands_render_as_valid_toml():
    cmd = '"/usr/local/bin/unbound-hook" hook cursor preToolUse'
    parsed = _entries(mdm.render_grok_hooks_block({"preToolUse": [{"timeout": 15000}]}, lambda ev: cmd))
    assert parsed == {"preToolUse": [{"command": cmd, "timeout": 15000}]}


# --- write / remove ---------------------------------------------------------

def test_write_creates_the_file(tmp_path):
    path = tmp_path / "grok" / "managed_config.toml"
    assert mdm.write_grok_managed_hooks(HOOKS, _quoted, path)
    assert set(_entries(path.read_text())) == set(HOOKS)


def test_write_keeps_an_admins_own_settings(tmp_path):
    path = tmp_path / "managed_config.toml"
    path.write_text('model = "grok-4"\n\n[[hooks.PreToolUse]]\nhooks = [{ type = "command", command = "/opt/guard.sh" }]\n')
    mdm.write_grok_managed_hooks(HOOKS, _quoted, path)
    parsed = tomllib.loads(path.read_text())
    assert parsed["model"] == "grok-4"
    assert parsed["hooks"]["PreToolUse"][0]["hooks"][0]["command"] == "/opt/guard.sh"
    assert parsed["hooks"]["preToolUse"][0]["command"] == shlex.quote(SCRIPT)


def test_rewrite_replaces_our_block_instead_of_stacking_it(tmp_path):
    path = tmp_path / "managed_config.toml"
    mdm.write_grok_managed_hooks(HOOKS, lambda ev: "old", path)
    mdm.write_grok_managed_hooks(HOOKS, _quoted, path)
    first = path.read_text()
    mdm.write_grok_managed_hooks(HOOKS, _quoted, path)
    assert path.read_text() == first
    assert first.count(mdm.GROK_HOOKS_BEGIN) == 1
    assert [e["command"] for e in _entries(first)["preToolUse"]] == [shlex.quote(SCRIPT)]


def test_remove_keeps_other_settings(tmp_path):
    path = tmp_path / "managed_config.toml"
    path.write_text('model = "grok-4"\n')
    mdm.write_grok_managed_hooks(HOOKS, _quoted, path)
    assert mdm.remove_grok_managed_hooks(path)
    assert tomllib.loads(path.read_text()) == {"model": "grok-4"}


def test_remove_deletes_a_file_that_held_only_our_block(tmp_path):
    path = tmp_path / "managed_config.toml"
    mdm.write_grok_managed_hooks(HOOKS, _quoted, path)
    assert mdm.remove_grok_managed_hooks(path)
    assert not path.exists()


def test_remove_leaves_a_file_without_our_block_untouched(tmp_path):
    path = tmp_path / "managed_config.toml"
    path.write_text('model = "grok-4"\n')
    assert mdm.remove_grok_managed_hooks(path)
    assert path.read_text() == 'model = "grok-4"\n'


def test_a_failed_write_reports_false_without_raising(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    assert mdm.write_grok_managed_hooks(HOOKS, _quoted, blocker / "managed_config.toml") is False


def test_windows_has_no_root_owned_layer():
    with mock.patch.object(mdm.platform, "system", return_value="Windows"):
        assert mdm.get_grok_managed_config() is None
    for system in ("Darwin", "Linux"):
        with mock.patch.object(mdm.platform, "system", return_value=system):
            assert mdm.get_grok_managed_config() == Path("/etc/grok/managed_config.toml")


# --- MDM setup_hooks writes it, next to hooks.json ----------------------------

def test_mdm_setup_hooks_writes_grok_entries_for_the_enterprise_script(tmp_path, monkeypatch):
    enterprise = tmp_path / "Cursor"
    grok = tmp_path / "etc-grok" / "managed_config.toml"
    monkeypatch.setattr(mdm, "get_enterprise_hooks_dir", lambda: enterprise)
    monkeypatch.setattr(mdm, "get_grok_managed_config", lambda: grok)
    monkeypatch.setattr(mdm.platform, "system", lambda: "Darwin")

    def fake_download(url, dest, gateway_url=None):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text((REPO / "cursor" / ("hooks.json" if url == mdm.HOOKS_URL else "unbound.py")).read_text())
        return True
    monkeypatch.setattr(mdm, "download_file", fake_download)

    ok, _ = mdm.setup_hooks()
    assert ok
    parsed = _entries(grok.read_text())
    script = enterprise / "hooks" / "unbound.py"
    assert {e["command"] for entries in parsed.values() for e in entries} == {shlex.quote(str(script))}
    assert set(parsed) == set(HOOKS)


def test_mdm_setup_still_succeeds_when_the_grok_write_fails(tmp_path, monkeypatch):
    """Cursor itself stays covered, so a Grok failure must not fail Cursor's setup."""
    enterprise = tmp_path / "Cursor"
    blocker = tmp_path / "blocker"
    blocker.write_text("")
    monkeypatch.setattr(mdm, "get_enterprise_hooks_dir", lambda: enterprise)
    monkeypatch.setattr(mdm, "get_grok_managed_config", lambda: blocker / "managed_config.toml")
    monkeypatch.setattr(mdm.platform, "system", lambda: "Darwin")

    def fake_download(url, dest, gateway_url=None):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text((REPO / "cursor" / ("hooks.json" if url == mdm.HOOKS_URL else "unbound.py")).read_text())
        return True
    monkeypatch.setattr(mdm, "download_file", fake_download)
    assert mdm.setup_hooks()[0] is True


# --- user-level setup ---------------------------------------------------------

def test_user_setup_writes_under_grok_home(tmp_path, monkeypatch):
    monkeypatch.setattr(user_setup.platform, "system", lambda: "Darwin")
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "gh"))
    hooks_json = tmp_path / "hooks.json"
    hooks_json.write_text((REPO / "cursor" / "hooks.json").read_text())
    script = tmp_path / "home dir" / ".cursor" / "hooks" / "unbound.py"
    assert user_setup.write_grok_managed_hooks(hooks_json, script)
    path = tmp_path / "gh" / "managed_config.toml"
    parsed = _entries(path.read_text())
    assert set(parsed) == set(HOOKS)
    assert shlex.split(parsed["preToolUse"][0]["command"]) == [str(script)]
    assert parsed["preToolUse"][0]["timeout"] == HOOKS["preToolUse"][0]["timeout"]
    assert user_setup.remove_grok_managed_hooks() == "cleared"
    assert not path.exists()
    assert user_setup.remove_grok_managed_hooks() == "not_found"


def test_user_setup_defaults_to_dot_grok(monkeypatch, tmp_path):
    monkeypatch.setattr(user_setup.platform, "system", lambda: "Linux")
    monkeypatch.delenv("GROK_HOME", raising=False)
    monkeypatch.setattr(user_setup.Path, "home", classmethod(lambda cls: tmp_path))
    assert user_setup.get_grok_managed_config() == tmp_path / ".grok" / "managed_config.toml"


def test_user_and_mdm_blocks_use_the_same_markers():
    """Either setup can clean up the other's block."""
    assert (user_setup.GROK_HOOKS_BEGIN, user_setup.GROK_HOOKS_END) == (mdm.GROK_HOOKS_BEGIN, mdm.GROK_HOOKS_END)


# --- the hook names the brand by version ---------------------------------------

@pytest.mark.parametrize("version,brand", [
    ("3.31.9", "cursor"),
    ("3.32.0", "grok-build"),
    ("3.32.24", "grok-build"),
    ("4.0.1", "grok-build"),
    ("2.6.22", "cursor"),
    ("1.0.0", "cursor"),
    ("headless", "cursor"),
    ("2026.12.01-2cce722", "cursor"),
    ("", "cursor"),
    (None, "cursor"),
])
def test_brand_follows_the_editor_version(monkeypatch, version, brand):
    monkeypatch.delenv("GROK_HOOK_EVENT", raising=False)
    assert unbound.client_brand({"cursor_version": version}) == brand


def test_brand_is_grok_cli_inside_grok_whatever_the_version(monkeypatch):
    monkeypatch.setenv("GROK_HOOK_EVENT", "pre_tool_use")
    assert unbound.client_brand({"cursor_version": "1.0.0"}) == "grok-cli"
    assert unbound.client_brand({"cursor_version": "3.32.0"}) == "grok-cli"


class _Done:
    returncode = 0
    stdout = b"{}"
    stderr = b""


def _sent(monkeypatch, call):
    seen = []
    monkeypatch.setattr(unbound.subprocess, "run", lambda *a, **k: seen.append(json.loads(k["input"])) or _Done())
    call()
    return seen[0]


def test_pretool_payload_carries_the_brand_and_keeps_the_cursor_label(monkeypatch):
    monkeypatch.setattr(unbound, "_client_brand", "grok-build")
    body = {"unbound_app_label": "cursor", "pre_tool_use_data": {"tool_name": "Shell", "command": "ls", "metadata": {}}}
    sent = _sent(monkeypatch, lambda: unbound.send_to_hook_api(body, "key"))
    assert sent["unbound_app_label"] == "cursor"
    assert sent["pre_tool_use_data"]["metadata"]["client_brand"] == "grok-build"


def test_turn_payload_carries_the_brand(monkeypatch):
    monkeypatch.setattr(unbound, "_client_brand", "grok-cli")
    sent = _sent(monkeypatch, lambda: unbound.send_to_api({"conversation_id": "c", "unbound_app_label": "cursor"}, "key"))
    assert (sent["unbound_app_label"], sent["client_brand"]) == ("cursor", "grok-cli")


# --- review fixes ---------------------------------------------------------------

_BROKEN = 'model = "grok-4"\n' + mdm.GROK_HOOKS_BEGIN + '\n[[hooks.stop]]\ncommand = "x"\nadmin = "kept"\n'


def test_a_block_without_its_end_marker_is_never_stripped(tmp_path):
    """Otherwise everything after our begin marker, an admin's settings included, would be deleted."""
    path = tmp_path / "managed_config.toml"
    path.write_text(_BROKEN)
    assert mdm.remove_grok_managed_hooks(path)
    assert path.read_text() == _BROKEN
    assert mdm.write_grok_managed_hooks(HOOKS, _quoted, path) is False
    assert path.read_text() == _BROKEN


def test_a_file_our_block_would_break_is_left_alone(tmp_path):
    path = tmp_path / "managed_config.toml"
    admin = '[hooks]\npreToolUse = [{ command = "/opt/guard.sh" }]\n'
    path.write_text(admin)
    assert mdm.write_grok_managed_hooks(HOOKS, _quoted, path) is False
    assert path.read_text() == admin
    assert list(tmp_path.iterdir()) == [path]  # no temp file left behind


def test_user_setup_also_refuses_a_broken_block_or_bad_toml(tmp_path, monkeypatch):
    monkeypatch.setattr(user_setup.platform, "system", lambda: "Darwin")
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    hooks_json = tmp_path / "hooks.json"
    hooks_json.write_text((REPO / "cursor" / "hooks.json").read_text())
    path = tmp_path / "managed_config.toml"
    for text in (_BROKEN, '[hooks]\npreToolUse = [{ command = "/opt/guard.sh" }]\n'):
        path.write_text(text)
        assert user_setup.write_grok_managed_hooks(hooks_json, tmp_path / "unbound.py") is False
        assert path.read_text() == text
    path.write_text(_BROKEN)
    assert user_setup.remove_grok_managed_hooks() == "not_found"
    assert path.read_text() == _BROKEN


def test_mdm_removes_the_user_level_grok_block_with_the_user_level_hook(tmp_path, monkeypatch):
    """The user block points at ~/.cursor/hooks/unbound.py, which MDM deletes; /etc/grok takes over."""
    home = tmp_path / "home"
    (home / ".cursor" / "hooks").mkdir(parents=True)
    (home / ".cursor" / "hooks.json").write_text("{}")
    (home / ".cursor" / "hooks" / "unbound.py").write_text("")
    user_file = home / ".grok" / "managed_config.toml"
    user_file.parent.mkdir()
    user_file.write_text('model = "grok-4"\n')
    mdm.write_grok_managed_hooks(HOOKS, lambda ev: str(home / ".cursor" / "hooks" / "unbound.py"), user_file)
    ran_as = []
    monkeypatch.setattr(mdm, "_run_as_user", lambda user, fn, *a, _timeout=None: ran_as.append(user) or fn(*a))
    monkeypatch.setattr(mdm.platform, "system", lambda: "Darwin")
    mdm.remove_user_level_hooks("alice", home)
    assert ran_as == ["alice"]
    assert tomllib.loads(user_file.read_text()) == {"model": "grok-4"}
    assert not (home / ".cursor" / "hooks.json").exists()


def test_a_fifo_in_the_users_grok_folder_is_not_read(tmp_path):
    """Root MDM setup reads this file as the user; a FIFO would block that read forever."""
    fifo = tmp_path / ".grok" / "managed_config.toml"
    fifo.parent.mkdir()
    os.mkfifo(fifo)
    assert mdm._remove_user_grok_hooks(tmp_path) is True


def test_the_user_grok_cleanup_is_time_bounded(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(mdm, "_run_as_user", lambda user, fn, *a, **k: seen.update(k))
    monkeypatch.setattr(mdm.platform, "system", lambda: "Darwin")
    mdm.remove_user_level_hooks("alice", tmp_path)
    assert seen.get("_timeout")


def test_the_system_file_is_always_readable_by_all_and_writable_only_by_root(tmp_path):
    """Grok reads it as each user; a 0600 file would silently drop the hook, a 0666 one let users change it."""
    path = tmp_path / "grok" / "managed_config.toml"
    path.parent.mkdir(mode=0o700)
    for left_with in (0o600, 0o666):
        path.write_text('model = "grok-4"\n')
        os.chmod(path, left_with)
        mdm.write_grok_managed_hooks(HOOKS, _quoted, path)
        assert oct(path.stat().st_mode & 0o777) == oct(0o644)
        assert oct(path.parent.stat().st_mode & 0o777) == oct(0o755)
        os.chmod(path, left_with)
        mdm.remove_grok_managed_hooks(path)
        assert oct(path.stat().st_mode & 0o777) == oct(0o644)


def test_a_users_own_file_keeps_its_mode_when_mdm_strips_the_user_block(tmp_path):
    path = tmp_path / ".grok" / "managed_config.toml"
    path.parent.mkdir()
    path.write_text('model = "grok-4"\n')
    mdm.write_grok_managed_hooks(HOOKS, _quoted, path)
    os.chmod(path, 0o600)
    assert mdm._remove_user_grok_hooks(tmp_path)
    assert oct(path.stat().st_mode & 0o777) == oct(0o600)
    assert tomllib.loads(path.read_text()) == {"model": "grok-4"}


def test_a_linked_config_is_neither_read_nor_replaced(tmp_path):
    secret = tmp_path / "root-only.toml"
    secret.write_text('token = "s"\n')
    link = tmp_path / "managed_config.toml"
    link.symlink_to(secret)
    assert mdm.write_grok_managed_hooks(HOOKS, _quoted, link) is False
    assert link.is_symlink() and secret.read_text() == 'token = "s"\n'


def test_a_new_file_is_world_readable(tmp_path):
    path = tmp_path / "managed_config.toml"
    mdm.write_grok_managed_hooks(HOOKS, _quoted, path)
    assert oct(path.stat().st_mode & 0o777) == oct(0o644)


def test_mdm_setup_survives_a_hooks_json_that_is_not_json(tmp_path, monkeypatch):
    """A captive portal can answer the download with HTML; setup must still finish and report."""
    enterprise = tmp_path / "Cursor"
    grok = tmp_path / "etc-grok" / "managed_config.toml"
    monkeypatch.setattr(mdm, "get_enterprise_hooks_dir", lambda: enterprise)
    monkeypatch.setattr(mdm, "get_grok_managed_config", lambda: grok)
    monkeypatch.setattr(mdm.platform, "system", lambda: "Darwin")

    def fake_download(url, dest, gateway_url=None):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("<html>sign in</html>" if url == mdm.HOOKS_URL else "")
        return True
    monkeypatch.setattr(mdm, "download_file", fake_download)
    assert mdm.setup_hooks()[0] is True
    assert not grok.exists()


def test_user_setup_swaps_the_file_atomically_and_keeps_its_mode(tmp_path, monkeypatch):
    monkeypatch.setattr(user_setup.platform, "system", lambda: "Darwin")
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    hooks_json = tmp_path / "hooks.json"
    hooks_json.write_text((REPO / "cursor" / "hooks.json").read_text())
    path = tmp_path / "managed_config.toml"
    path.write_text('model = "grok-4"\n')
    os.chmod(path, 0o600)
    real_replace, swapped = user_setup.os.replace, []
    monkeypatch.setattr(user_setup.os, "replace", lambda a, b: swapped.append(b) or real_replace(a, b))
    assert user_setup.write_grok_managed_hooks(hooks_json, tmp_path / "unbound.py")
    assert swapped == [path]
    assert oct(path.stat().st_mode & 0o777) == oct(0o600)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["hooks.json", "managed_config.toml"]


def test_a_new_grok_folder_is_readable_whatever_the_umask(tmp_path):
    path = tmp_path / "grok" / "managed_config.toml"
    old = os.umask(0o077)
    try:
        mdm.write_grok_managed_hooks(HOOKS, _quoted, path)
    finally:
        os.umask(old)
    assert oct(path.parent.stat().st_mode & 0o777) == oct(0o755)
    assert oct(path.stat().st_mode & 0o777) == oct(0o644)
