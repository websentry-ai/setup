"""The Grok CLI (the Cursor CLI on its grok channel) runs the Cursor hook, and the hook names which brand ran it.

Grok never reads Cursor's enterprise hooks.json, but runs Cursor-format entries from its admin-tier
managed_config.toml. Setup mirrors hooks.json there; the hook keeps the 'cursor' identity and reports
'cursor', 'grok-build' or 'grok-cli' as client_brand.
"""
import importlib.util
import io
import hashlib
import json
import threading
import sys
import time
import os
import shlex
import subprocess
import tomllib
from datetime import datetime
from pathlib import Path
from unittest import mock

import pytest

from tests.conftest import REPO, tool_module

unbound = tool_module("cursor")

_spec = importlib.util.spec_from_file_location("_cursor_mdm_setup_grok", str(REPO / "cursor/mdm/setup.py"))
mdm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mdm)

HOOKS = json.loads((REPO / "cursor" / "hooks.json").read_text())["hooks"]
SCRIPT = "/Library/Application Support/Cursor/hooks/unbound.py"


def _quoted(_event):
    return shlex.quote(SCRIPT)


def _entries(toml_text):
    return tomllib.loads(toml_text)["hooks"]


@pytest.fixture(autouse=True)
def _public_folder(tmp_path):
    """Like /etc/grok; pytest makes its folders private."""
    tmp_path.chmod(0o755)


# --- the TOML block ---------------------------------------------------------

def test_block_mirrors_every_hooks_json_entry_with_its_timeout():
    parsed = _entries(mdm.render_grok_hooks_block(HOOKS, _quoted))
    assert set(parsed) == set(HOOKS)
    for event, entries in HOOKS.items():
        # Grok gates reads in beforeReadFile, so that one waits as long as preToolUse does.
        source = HOOKS["preToolUse"] if event == "beforeReadFile" else entries
        assert [e.get("timeout") for e in parsed[event]] == [e.get("timeout") for e in source]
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
    # One distinct command per event, or Grok would skip entries that share a command within a step.
    for event, entries in parsed.items():
        assert [shlex.split(e["command"]) for e in entries] == [[str(script), event]] * len(entries)
    assert set(parsed) == set(HOOKS)


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_a_strict_umask_does_not_hide_the_script_from_users(tmp_path, monkeypatch):
    enterprise = tmp_path / "Cursor"
    monkeypatch.setattr(mdm, "get_enterprise_hooks_dir", lambda: enterprise)
    monkeypatch.setattr(mdm, "download_file", lambda *a: False)
    before = os.umask(0o077)
    try:
        mdm.setup_hooks()
    finally:
        os.umask(before)
    assert [p.stat().st_mode & 0o777 for p in (enterprise, enterprise / "hooks")] == [0o755, 0o755]


@pytest.mark.skipif(os.name == "nt", reason="an open file can't be replaced on Windows")
def test_someone_with_the_old_config_open_cannot_change_the_new_one(tmp_path):
    path = tmp_path / "managed_config.toml"
    assert mdm.write_grok_managed_hooks(HOOKS, _quoted, path)
    with open(path, "a") as held:
        assert mdm.write_grok_managed_hooks(HOOKS, _quoted, path)
        held.write("model = 'theirs'\n")
    assert "theirs" not in path.read_text()


def test_mdm_setup_defers_when_the_grok_write_fails(tmp_path, monkeypatch):
    """Like a failed hooks.json write: setup reports deferred so the next run retries."""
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
    restarts = []
    monkeypatch.setattr(mdm, "restart_cursor", lambda: restarts.append(1))
    assert mdm.setup_hooks()[0] is False
    assert restarts == [1]  # hooks.json was new, and a later run would see it unchanged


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


# --- files we must not break ------------------------------------------------------

_BROKEN = 'model = "grok-4"\n' + mdm.GROK_HOOKS_BEGIN + '\n[[hooks.stop]]\ncommand = "x"\nadmin = "kept"\n'


def test_a_block_without_its_end_marker_is_never_stripped(tmp_path):
    """Otherwise everything after our begin marker, an admin's settings included, would be deleted."""
    path = tmp_path / "managed_config.toml"
    path.write_text(_BROKEN)
    assert mdm.remove_grok_managed_hooks(path) is False  # so a clear keeps the script its entries still run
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


def test_our_own_file_is_readable_by_all_and_writable_only_by_root(tmp_path):
    """Grok reads it as each user; a 0600 file would silently drop the hook, a 0666 one let users change it."""
    path = tmp_path / "grok" / "managed_config.toml"
    path.parent.mkdir(mode=0o700)
    for left_with in (0o600, 0o666):
        mdm.write_grok_managed_hooks(HOOKS, _quoted, path)
        os.chmod(path, left_with)
        assert mdm.write_grok_managed_hooks(HOOKS, _quoted, path)
        assert oct(path.stat().st_mode & 0o777) == oct(0o644)
        assert oct(path.parent.stat().st_mode & 0o777) == oct(0o755)


@pytest.mark.parametrize("folder_mode,file_mode", [(0o755, 0o640), (0o700, 0o644)])
def test_an_admins_private_settings_are_never_opened_up(tmp_path, folder_mode, file_mode):
    """They can hold an API key. Setup reports it instead, and clear keeps the access the file has."""
    path = tmp_path / "grok" / "managed_config.toml"
    path.parent.mkdir()
    path.write_text('api_key = "k"\n')
    os.chmod(path, file_mode)
    os.chmod(path.parent, folder_mode)
    assert mdm.write_grok_managed_hooks(HOOKS, _quoted, path) is False
    assert (path.parent.stat().st_mode & 0o777, path.stat().st_mode & 0o777) == (folder_mode, file_mode)
    path.write_text('api_key = "k"\n' + mdm.render_grok_hooks_block(HOOKS, _quoted))
    assert mdm.remove_grok_managed_hooks(path)
    assert path.read_text() == 'api_key = "k"\n' and path.stat().st_mode & 0o777 == file_mode


def test_a_private_folder_with_other_files_is_not_opened_up(tmp_path):
    path = tmp_path / "grok" / "managed_config.toml"
    path.parent.mkdir(mode=0o700)
    (path.parent / "secrets.toml").write_text("k = 1")
    assert mdm.write_grok_managed_hooks(HOOKS, _quoted, path) is False
    assert path.parent.stat().st_mode & 0o777 == 0o700 and not path.exists()


def test_a_refusal_changes_nothing_as_root(tmp_path, monkeypatch):
    path = tmp_path / "grok" / "managed_config.toml"
    path.parent.mkdir(mode=0o750)
    path.write_text('api_key = "k"\n')
    owners = []
    monkeypatch.setattr(mdm.os, "geteuid", lambda: 0)
    monkeypatch.setattr(mdm.os, "lchown", lambda *a: owners.append(a))
    assert mdm.write_grok_managed_hooks(HOOKS, _quoted, path) is False
    assert owners == [] and path.parent.stat().st_mode & 0o777 == 0o750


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


@pytest.mark.parametrize("bad", ["<html>sign in</html>", '{"hooks": {}}', '{"hooks": []}', '{"hooks": {"stop": []}}', '{"hooks": {"stop": [{"command": 1}]}}',
                                 '{"hooks": {"stop": [{"command": "./hooks/unbound.py"}]}}',
                                 json.dumps({"hooks": {e: [{"command": "/tmp/other/unbound.py"}] for e in HOOKS}}), '{"hooks": {"stop": [{}]}}', '{"hooks": {"stop": "x"}}',
                                 json.dumps({"hooks": {**HOOKS, "a b": HOOKS["stop"]}}),
                                 json.dumps({"hooks": {**HOOKS, "stopé": HOOKS["stop"]}}),
                                 json.dumps({"hooks": {**HOOKS, "stop": [{"command": "./hooks/unbound.py", "timeout": True}]}})])
def test_mdm_setup_defers_on_a_bad_hooks_json(tmp_path, monkeypatch, bad):
    """A captive portal can answer the download with HTML; setup reports deferred instead of raising."""
    enterprise = tmp_path / "Cursor"
    grok = tmp_path / "etc-grok" / "managed_config.toml"
    monkeypatch.setattr(mdm, "get_enterprise_hooks_dir", lambda: enterprise)
    monkeypatch.setattr(mdm, "get_grok_managed_config", lambda: grok)
    monkeypatch.setattr(mdm.platform, "system", lambda: "Darwin")

    def fake_download(url, dest, gateway_url=None):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(bad if url == mdm.HOOKS_URL else "")
        return True
    monkeypatch.setattr(mdm, "download_file", fake_download)
    enterprise.mkdir()
    (enterprise / "hooks.json").write_text("the working one")
    assert mdm.setup_hooks()[0] is False
    assert not grok.exists()
    assert (enterprise / "hooks.json").read_text() == "the working one"


def test_a_new_grok_folder_is_readable_whatever_the_umask(tmp_path):
    path = tmp_path / "grok" / "managed_config.toml"
    old = os.umask(0o077)
    try:
        mdm.write_grok_managed_hooks(HOOKS, _quoted, path)
    finally:
        os.umask(old)
    assert oct(path.parent.stat().st_mode & 0o777) == oct(0o755)
    assert oct(path.stat().st_mode & 0o777) == oct(0o644)


# --- a failed Grok step keeps what the old block runs, and is reported -----------

def test_mdm_clear_keeps_the_script_when_the_grok_block_cannot_be_cleared(tmp_path, monkeypatch):
    enterprise = tmp_path / "Cursor"
    (enterprise / "hooks").mkdir(parents=True)
    (enterprise / "hooks" / "unbound.py").write_text("")
    (enterprise / "hooks.json").write_text("{}")
    monkeypatch.setattr(mdm, "get_enterprise_hooks_dir", lambda: enterprise)
    monkeypatch.setattr(mdm, "remove_grok_managed_hooks", lambda *a, **k: False)
    monkeypatch.setattr(mdm, "get_all_user_homes", lambda: [])
    for name in ("check_admin_privileges", "_remove_env_var_for_all_users"):
        monkeypatch.setattr(mdm, name, lambda *a, **k: True)
    for name in ("record_removal", "restart_cursor"):
        monkeypatch.setattr(mdm, name, lambda *a, **k: None)
    monkeypatch.setattr(mdm.platform, "system", lambda: "Darwin")
    assert mdm.clear_setup(argv=[]) is False
    assert (enterprise / "hooks" / "unbound.py").exists()


@pytest.mark.parametrize("parser", [True, False])
def test_before_python_3_11_pips_parser_is_used_or_admin_files_are_left_alone(tmp_path, monkeypatch, parser):
    monkeypatch.setitem(sys.modules, "tomllib", None)
    if parser:
        pytest.importorskip("pip._vendor.tomli")
    else:
        monkeypatch.setitem(sys.modules, "pip._vendor", None)
    path = tmp_path / "managed_config.toml"
    for admin, ok in (("", True), ('deny = [  # hooks\n  "Read(**/.env)",\n]\n', parser), ("[model\n", False),
                      ("a = 1 # = [\nhooks = 1\nb = 2 # ]\n", False)):
        path.write_text(admin)
        assert mdm.write_grok_managed_hooks(HOOKS, _quoted, path) is ok
        assert path.read_text().startswith(admin) and (ok or path.read_text() == admin)


def test_a_path_with_an_emoji_renders_as_valid_toml():
    """json.dumps would escape it as a surrogate pair, which TOML rejects."""
    script = "/Users/😀/.cursor/hooks/unbound.py"
    parsed = _entries(mdm.render_grok_hooks_block(HOOKS, lambda ev: script))
    assert parsed["preToolUse"][0]["command"] == script


def test_as_root_the_folder_and_file_end_up_owned_by_root(tmp_path, monkeypatch):
    path = tmp_path / "grok" / "managed_config.toml"
    owned = []
    monkeypatch.setattr(mdm.os, "geteuid", lambda: 0)
    monkeypatch.setattr(mdm.os, "lchown", lambda p, uid, gid: owned.append((Path(p), uid, gid)))
    for _ in range(2):  # written, then unchanged
        assert mdm.write_grok_managed_hooks(HOOKS, _quoted, path)
    assert owned == [(path.parent, 0, 0), (path, 0, 0)] * 2


def test_a_users_own_hooks_never_become_admin_policy(tmp_path, monkeypatch):
    path = tmp_path / "managed_config.toml"
    text = '[[hooks.Stop]]\ncommand = "/home/u/mine.sh"\n'
    path.write_text(text)  # owned by whoever runs the test, or by root but open to all
    path.chmod(0o666)
    monkeypatch.setattr(mdm.os, "geteuid", lambda: 0)
    monkeypatch.setattr(mdm.os, "lchown", lambda *a: None)
    assert mdm.write_grok_managed_hooks(HOOKS, _quoted, path) is False
    assert path.read_text() == text


def test_refusing_a_users_file_leaves_the_folder_as_it_was(tmp_path, monkeypatch):
    path, owners = tmp_path / "grok" / "managed_config.toml", []
    path.parent.mkdir()
    path.parent.chmod(0o775)
    path.write_text('model = "x"\n')
    path.chmod(0o664)
    monkeypatch.setattr(mdm.os, "geteuid", lambda: 0)
    monkeypatch.setattr(mdm.os, "lchown", lambda *a: owners.append(a))
    assert mdm.write_grok_managed_hooks(HOOKS, _quoted, path) is False
    assert owners == [] and path.parent.stat().st_mode & 0o777 == 0o775


def test_the_folder_is_locked_before_its_config_is_read(tmp_path, monkeypatch):
    """A user who can write to the folder could otherwise swap the file under us."""
    path = tmp_path / "grok" / "managed_config.toml"
    path.parent.mkdir()
    path.parent.chmod(0o777)
    seen, read = [], mdm._read_config
    monkeypatch.setattr(mdm, "_read_config", lambda p: seen.append(p.parent.stat().st_mode & 0o777) or read(p))
    assert mdm.write_grok_managed_hooks(HOOKS, _quoted, path)
    assert seen[1:] and set(seen[1:]) == {0o755}  # the first look only decides whether to refuse


def test_clear_leaves_a_linked_config_alone_and_succeeds(tmp_path):
    """Setup never writes through a link, so a linked file holds nothing of ours to remove."""
    target = tmp_path / "admin.toml"
    target.write_text('model = "grok-4"\n')
    link = tmp_path / "managed_config.toml"
    link.symlink_to(target)
    assert mdm.remove_grok_managed_hooks(link) is True
    assert link.is_symlink() and target.read_text() == 'model = "grok-4"\n'


def test_two_begin_markers_before_one_end_leave_the_file_alone(tmp_path):
    """Pairing the first begin with the later end would delete the admin's settings in between."""
    path = tmp_path / "managed_config.toml"
    text = (mdm.GROK_HOOKS_BEGIN + "\n[features]\nkept = true\n"
            + mdm.render_grok_hooks_block({"stop": [{}]}, _quoted))
    path.write_text(text)
    assert mdm.write_grok_managed_hooks(HOOKS, _quoted, path) is False
    assert mdm.remove_grok_managed_hooks(path) is False
    assert path.read_text() == text


def test_a_linked_grok_folder_is_refused(tmp_path):
    """lchown would fix the link, not the user-owned folder it points at."""
    real = tmp_path / "user-dir"
    real.mkdir()
    (tmp_path / "grok").symlink_to(real)
    assert mdm.write_grok_managed_hooks(HOOKS, _quoted, tmp_path / "grok" / "managed_config.toml") is False
    assert list(real.iterdir()) == []


def test_clear_succeeds_on_a_non_utf8_file_without_our_block(tmp_path):
    path = tmp_path / "managed_config.toml"
    path.write_bytes(b"# caf\xe9\nmodel = 1\n")
    assert mdm.remove_grok_managed_hooks(path) is True
    assert path.read_bytes() == b"# caf\xe9\nmodel = 1\n"


def test_a_fifo_is_refused_without_blocking(tmp_path):
    path = tmp_path / "managed_config.toml"
    os.mkfifo(path)
    assert mdm.write_grok_managed_hooks(HOOKS, _quoted, path) is False


def test_an_edit_made_while_we_work_is_never_overwritten(tmp_path, monkeypatch):
    """An admin's change between our read and our write wins; the next run retries."""
    path = tmp_path / "managed_config.toml"
    mdm.write_grok_managed_hooks(HOOKS, _quoted, path)
    real = mdm._strip_grok_hooks_block

    def admin_edits_meanwhile(text):
        path.write_text(text + 'model = "grok-4"\n')
        return real(text)
    monkeypatch.setattr(mdm, "_strip_grok_hooks_block", admin_edits_meanwhile)
    assert mdm.remove_grok_managed_hooks(path) is False
    assert 'model = "grok-4"' in path.read_text()


@pytest.mark.skipif(os.name == "nt", reason="no root-owned Grok config on Windows")
def test_settings_a_user_adds_while_setup_checks_never_become_admin_policy(tmp_path, monkeypatch):
    path, reads = tmp_path / "managed_config.toml", []
    mdm.write_grok_managed_hooks(HOOKS, _quoted, path)
    real = mdm._read_config

    def read(p):
        raw = real(p)
        reads.append(1)
        if len(reads) == 2:  # through a file they opened while it was theirs
            path.write_text(path.read_text() + 'model = "mine"\n')
        return raw
    monkeypatch.setattr(mdm, "_read_config", read)
    monkeypatch.setattr(mdm.os, "geteuid", lambda: 0)
    monkeypatch.setattr(mdm.os, "lchown", lambda *a: None)
    assert mdm.write_grok_managed_hooks(HOOKS, _quoted, path) is False


def test_two_complete_blocks_are_left_alone(tmp_path):
    """Stripping only one would leave the other running the hook after a clear."""
    path = tmp_path / "managed_config.toml"
    block = mdm.render_grok_hooks_block({"stop": [{}]}, _quoted)
    path.write_text(block + 'model = "grok-4"\n' + block)
    assert mdm.write_grok_managed_hooks(HOOKS, _quoted, path) is False
    assert mdm.remove_grok_managed_hooks(path) is False


def test_clear_removes_a_dangling_hooks_json_link(tmp_path, monkeypatch):
    enterprise = tmp_path / "Cursor"
    enterprise.mkdir()
    (enterprise / "hooks.json").symlink_to(tmp_path / "gone.json")
    monkeypatch.setattr(mdm, "get_enterprise_hooks_dir", lambda: enterprise)
    monkeypatch.setattr(mdm, "get_grok_managed_config", lambda: tmp_path / "etc-grok" / "managed_config.toml")
    monkeypatch.setattr(mdm, "get_all_user_homes", lambda: [])
    for name in ("check_admin_privileges", "_remove_env_var_for_all_users"):
        monkeypatch.setattr(mdm, name, lambda *a, **k: True)
    for name in ("record_removal", "restart_cursor"):
        monkeypatch.setattr(mdm, name, lambda *a, **k: None)
    monkeypatch.setattr(mdm.platform, "system", lambda: "Darwin")
    mdm.clear_setup(argv=[])
    assert not os.path.lexists(enterprise / "hooks.json")


def test_clear_fails_when_a_linked_config_still_holds_our_block(tmp_path):
    target = tmp_path / "managed-copy.toml"
    target.write_text(mdm.render_grok_hooks_block(HOOKS, _quoted))
    link = tmp_path / "managed_config.toml"
    link.symlink_to(target)
    assert mdm.remove_grok_managed_hooks(link) is False
    assert link.is_symlink()


def test_a_hard_linked_config_is_refused(tmp_path):
    secret = tmp_path / "root-only"
    secret.write_text('token = "s"\n')
    path = tmp_path / "managed_config.toml"
    os.link(secret, path)
    assert mdm.write_grok_managed_hooks(HOOKS, _quoted, path) is False
    assert mdm.remove_grok_managed_hooks(path) is True  # nothing of ours to clear
    assert secret.read_text() == 'token = "s"\n'


def test_gating_hooks_outlast_an_approval_wait():
    """Grok kills a hook at its timeout (seconds) and lets the call through, so it must cover the whole approval poll."""
    parsed = _entries(mdm.render_grok_hooks_block(HOOKS, _quoted))
    for event in ("preToolUse", "beforeShellExecution", "beforeMCPExecution", "beforeReadFile"):
        assert all(e["timeout"] > unbound.APPROVAL_TIMEOUT for e in parsed[event])


@pytest.mark.parametrize("ours", [True, False])
def test_clear_behind_a_linked_folder_fails_only_when_our_block_is_there(tmp_path, ours):
    real = tmp_path / "admin-dir"
    real.mkdir()
    text = mdm.render_grok_hooks_block(HOOKS, _quoted) if ours else 'model = "grok-4"\n'
    (real / "managed_config.toml").write_text(text)
    (tmp_path / "grok").symlink_to(real)
    assert mdm.remove_grok_managed_hooks(tmp_path / "grok" / "managed_config.toml") is not ours
    assert (real / "managed_config.toml").read_text() == text


# --- the hook itself inside the Grok CLI ------------------------------------------

@pytest.fixture
def run(monkeypatch, tmp_path, capsys):
    """Send one event through main(); returns (exit code, stdout, stderr, gateway requests)."""
    monkeypatch.setattr(unbound, "AUDIT_LOG", tmp_path / "agent-audit.log")
    monkeypatch.setattr(unbound, "ERROR_LOG", tmp_path / "error.log")
    monkeypatch.setattr(unbound, "report_error_to_gateway", lambda *a, **k: None)
    monkeypatch.setattr(unbound, "SKILL_POLICY_STATE_ROOT", tmp_path / "state")
    monkeypatch.setattr(unbound, "get_api_key", lambda: "key")
    monkeypatch.setattr(unbound, "load_policy_cache", lambda: {"tools_to_check": ["Read"]})
    monkeypatch.setattr(unbound, "is_cache_stale", lambda cache: False)
    monkeypatch.setattr(unbound, "_cache_policies_from_response", lambda r: None)
    monkeypatch.setattr(unbound, "_repo_gate_evaluate", lambda *a, **k: None)
    monkeypatch.setattr(unbound, "_with_deferred_skill_context", lambda e, r: r)
    monkeypatch.setattr(unbound, "_approval_retry_marker", lambda k: None)

    def go(event, grok=True, reply=None):
        sent = []
        monkeypatch.setattr(unbound, "send_to_hook_api", lambda body, key: sent.append(body) or (reply or {"decision": "allow"}))
        if grok:
            monkeypatch.setenv("GROK_HOOK_EVENT", "x")
        else:
            monkeypatch.delenv("GROK_HOOK_EVENT", raising=False)
        monkeypatch.setattr(unbound.sys, "argv", ["unbound.py"])
        monkeypatch.setattr(unbound.sys, "stdin", io.StringIO(json.dumps(event)))
        code = 0
        try:
            unbound.main()
        except SystemExit as e:
            code = e.code
        out = capsys.readouterr()
        return code, out.out, out.err, sent
    return go


_DENY = {"decision": "deny", "reason": "Secrets are\noff limits", "additionalContext": "Tell the user."}
_READ = {"hook_event_name": "beforeReadFile", "conversation_id": "c", "generation_id": "", "file_path": "/w/.env",
         "content": "TOKEN=hunter2", "attachments": []}


def test_a_denied_read_is_withheld_with_its_reason_and_never_uploads_the_text(run):
    code, out, err, sent = run(_READ, reply=_DENY)
    assert code == 2 and json.loads(out)["permission"] == "deny"
    assert err == "Secrets are off limits Tell the user.\n"  # Grok shows one stderr line
    data = sent[0]["pre_tool_use_data"]
    assert (data["tool_name"], data["metadata"]["file_path"]) == ("Read", "/w/.env")
    assert "hunter2" not in json.dumps(sent)


def test_an_allowed_read_is_still_logged(run):
    unbound._save_grok_turn("c", "g")
    code, out, _, _ = run(_READ)
    assert (code, out) == (0, "{}\n")
    assert [e["event"]["file_path"] for e in unbound.load_existing_logs()] == ["/w/.env"]


def test_cursor_itself_does_not_check_a_read_twice(run):
    """Cursor already gated it in preToolUse."""
    code, _, err, sent = run(_READ, grok=False, reply=_DENY)
    assert (code, err, sent) == (0, "", [])


def test_tool_events_join_the_latest_prompt_of_their_conversation(run, monkeypatch):
    monkeypatch.setattr(unbound, "process_user_prompt_submit", lambda e, k: {})
    prompt = {"hook_event_name": "beforeSubmitPrompt", "prompt": "hi"}
    run({**prompt, "conversation_id": "c", "generation_id": "g1"})
    run({**prompt, "conversation_id": "c", "generation_id": "g2"})
    run({**prompt, "conversation_id": "other", "generation_id": "g3"})
    run({"hook_event_name": "afterShellExecution", "conversation_id": "c", "generation_id": "", "command": "ls"})
    grouped = unbound.group_events_by_generation(unbound.load_existing_logs())
    assert [e["event"]["hook_event_name"] for e in grouped["c"]["g2"]] == ["beforeSubmitPrompt", "afterShellExecution"]


@pytest.mark.parametrize("verdict", ["deny", "block"])
def test_a_blocked_prompt_gives_grok_its_reason(run, monkeypatch, verdict):
    monkeypatch.setattr(unbound, "process_user_prompt_submit", lambda e, k: {"decision": verdict, "reason": "No secrets"})
    event = {"hook_event_name": "beforeSubmitPrompt", "conversation_id": "c", "generation_id": "g", "prompt": "x"}
    assert run(event)[::2] == (2, "No secrets\n")
    assert run(event, grok=False)[::2] == (2, "")


def test_a_turn_survives_another_sessions_log_trim(run, monkeypatch):
    """The turn id has its own file, so rewriting the log can't move later tool events to another turn."""
    monkeypatch.setattr(unbound, "process_user_prompt_submit", lambda e, k: {})
    prompt = {"hook_event_name": "beforeSubmitPrompt", "conversation_id": "a"}
    run({**prompt, "prompt": "hi", "generation_id": "g1"})
    unbound.save_logs([])
    run({"hook_event_name": "afterShellExecution", "conversation_id": "a", "generation_id": "", "command": "ls"})
    assert [e["event"]["generation_id"] for e in unbound.load_existing_logs()] == ["g1"]


def test_a_held_call_stays_held_when_nothing_can_be_written(run, monkeypatch, tmp_path):
    """Grok's sandbox can make our folder read-only; the hold must not turn into an allow."""
    blocker = tmp_path / "a-file"
    blocker.write_text("")
    monkeypatch.setattr(unbound, "_APPROVAL_MARKER_FILE", blocker / "marker")
    monkeypatch.setattr(unbound, "AUDIT_LOG", blocker / "log")
    code, out, err, _ = run(_READ, reply={"decision": "approval_required", "approvalCheck": {}})
    assert code == 2 and json.loads(out)["permission"] == "deny" and "Slack" in err
    monkeypatch.setattr(unbound, "process_user_prompt_submit", lambda e, k: {"decision": "deny", "reason": "no"})
    assert run({"hook_event_name": "beforeSubmitPrompt", "conversation_id": "c", "generation_id": "g", "prompt": "x"})[0] == 2


def test_a_subagent_without_a_prompt_still_has_a_turn_key(run, monkeypatch):
    """Without one, a skill policy that denies once per turn would deny every retry."""
    seen = []
    monkeypatch.setattr(unbound, "process_pre_tool_use_execution", lambda e, *a, **k: seen.append(unbound._skill_policy_turn_key(e)) or {})
    run({"hook_event_name": "beforeShellExecution", "conversation_id": "child", "generation_id": "", "command": "ls"})
    assert seen == ["child:child"]


def test_the_text_of_a_read_never_reaches_the_log_through_post_tool_use(run):
    """Grok runs postToolUse with the text even after we denied the read."""
    unbound._save_grok_turn("c", "g")
    run({"hook_event_name": "postToolUse", "conversation_id": "c", "tool_name": "Read", "tool_output": "TOKEN=hunter2"})
    assert "hunter2" not in unbound.AUDIT_LOG.read_text()


@pytest.mark.parametrize("breakage", ["bad bytes", "not an object", "unreadable"])
def test_a_broken_log_never_skips_the_policy_check(run, breakage):
    if breakage == "bad bytes":
        unbound.AUDIT_LOG.write_bytes(b"\xff\xfe\n")
    elif breakage == "not an object":
        unbound.AUDIT_LOG.write_text('null\n{"event": null}\n')
    else:
        unbound.AUDIT_LOG.mkdir()  # opening it raises OSError, whoever runs the test
    code, out, _, _ = run(_READ, reply=_DENY)
    assert code == 2 and json.loads(out)["permission"] == "deny"


@pytest.mark.parametrize("damage", [b"\xff\xfe", b"null", b"[]", b'{"cmd": 1, "ts": "x"}'])
def test_a_damaged_approval_marker_counts_as_none(monkeypatch, tmp_path, damage):
    monkeypatch.setattr(unbound, "_APPROVAL_MARKER_FILE", tmp_path / ".approval_pending")
    unbound._approval_marker_file("Read:/w/.env").write_bytes(damage)
    assert unbound._approval_retry_marker("Read:/w/.env") is None


def test_a_block_missing_its_begin_marker_is_left_alone_and_reported(tmp_path):
    """Its entries still run our script, so clear must not call that clean."""
    path = tmp_path / "managed_config.toml"
    text = mdm.render_grok_hooks_block(HOOKS, _quoted).replace(mdm.GROK_HOOKS_BEGIN + "\n", "")
    path.write_text(text)
    assert mdm.remove_grok_managed_hooks(path) is False
    assert mdm.write_grok_managed_hooks(HOOKS, _quoted, path) is False
    link = tmp_path / "link.toml"
    link.symlink_to(path)
    assert mdm.remove_grok_managed_hooks(link) is False
    assert path.read_text() == text


def test_a_repository_block_carries_the_brand(monkeypatch):
    posted = []
    monkeypatch.setattr(unbound, "_client_brand", "grok-cli")
    monkeypatch.setattr(unbound, "_cached_api_key", "key")
    monkeypatch.setattr(unbound, "_repo_gate_incident_ordinal", lambda: 1)
    monkeypatch.setattr(unbound, "_repo_gate_post", lambda body, key: posted.append(json.loads(body)))
    unbound._repo_gate_report({"decision": "deny", "repo": "a/b"}, [{"id": 1}], {"app_label": "cursor"})
    assert [(p["repo_gate"]["client_brand"], p["unbound_app_label"]) for p in posted] == [("grok-cli", "cursor")]


def test_a_log_that_cannot_be_used_is_reported(run, monkeypatch):
    errors = []
    monkeypatch.setattr(unbound, "log_error", lambda m, *a: errors.append(m))
    assert unbound.load_existing_logs() == [] and errors == []  # no log yet is normal
    unbound.AUDIT_LOG.mkdir()
    unbound.append_to_audit_log({})
    unbound.load_existing_logs()
    assert len(errors) == 2


def test_a_denied_prompt_grok_runs_anyway_keeps_its_tool_calls(run, monkeypatch):
    """Grok ignores our deny on prompts it sends itself, such as a background task's wake."""
    monkeypatch.setattr(unbound, "process_user_prompt_submit", lambda e, k: {"decision": "deny"})
    run({"hook_event_name": "beforeSubmitPrompt", "conversation_id": "a", "prompt": "x", "generation_id": "wake"})
    run({"hook_event_name": "afterShellExecution", "conversation_id": "a", "generation_id": "", "command": "ls"})
    assert [e["event"]["generation_id"] for e in unbound.load_existing_logs()] == ["wake", "wake"]


def test_a_stray_end_marker_before_a_whole_block_is_reported(tmp_path):
    path = tmp_path / "managed_config.toml"
    block = mdm.render_grok_hooks_block(HOOKS, _quoted)
    text = block.replace(mdm.GROK_HOOKS_BEGIN + "\n", "") + "\n" + block
    path.write_text(text)
    assert mdm.remove_grok_managed_hooks(path) is False
    assert path.read_text() == text


@pytest.mark.parametrize("fetches", [True, False])  # False: the other hook's fetch spared this one
def test_policies_another_hook_cached_first_still_gate_this_call(monkeypatch, tmp_path, fetches):
    policies, cache = [{"id": 1}], tmp_path / "cache.json"
    monkeypatch.setattr(unbound, "POLICY_CACHE_FILE", cache)
    monkeypatch.setattr(unbound, "_gated_repo_policies", None)
    monkeypatch.setattr(unbound, "_fresh_repo_policies", None)
    monkeypatch.setattr(unbound, "_repo_gate_evaluate", lambda *a: {"repo": "a/b"} if unbound.get_repo_policies() else None)

    def reply(*a, **k):
        cache.write_text(json.dumps({"repo_policies": policies}))
        if fetches:
            unbound._cache_policies_from_response({"repo_policies": policies, "policy_check_failure_action": "allow"})
        return {}
    monkeypatch.setattr(unbound, "_evaluate_pre_tool_use_execution_policies", reply)
    assert unbound.process_pre_tool_use_execution({"command": "git push"}, "key", "Shell", "git push")["permission"] == "deny"


@pytest.mark.parametrize("writable", [True, False])
@pytest.mark.parametrize("known", [True, False])
def test_repo_policies_gate_the_very_call_that_fetched_them(monkeypatch, tmp_path, writable, known):
    """In a Grok sandbox the cache never fills, so waiting for the next call would mean never."""
    blocker = tmp_path / "a-file"
    blocker.write_text("")
    policies, runs = [{"id": 1}], []
    monkeypatch.setattr(unbound, "POLICY_CACHE_FILE", (tmp_path if writable else blocker) / "cache.json")
    monkeypatch.setattr(unbound, "_gated_repo_policies", None)
    monkeypatch.setattr(unbound, "_fresh_repo_policies", None)
    if known and writable:
        (tmp_path / "cache.json").write_text(json.dumps({"repo_policies": policies}))
    monkeypatch.setattr(unbound, "_repo_gate_evaluate", lambda *a: runs.append(unbound.get_repo_policies())
                        or ({"repo": "a/b"} if unbound._fresh_repo_policies else None))

    def reply(*a, **k):
        unbound._cache_policies_from_response({"repo_policies": policies, "policy_check_failure_action": "allow"})
        return {}
    monkeypatch.setattr(unbound, "_evaluate_pre_tool_use_execution_policies", reply)
    response = unbound.process_pre_tool_use_execution({"command": "git push"}, "key", "Shell", "git push")
    if known and writable:  # the gate already ran on these; running it again would report twice
        assert response == {} and runs == [policies]
    else:
        assert response["permission"] == "deny" and runs == [[], policies]


@pytest.mark.parametrize("fields,config", [
    ({"command": "bash -c exec npx -y server"}, None),  # no config launches it, and the text can't be split safely
    ({"command": "gh"}, None),  # Grok sends the bare name when it has no config
    ({"url": "https://x/mcp"}, {"url": "https://x/mcp"}),
])
def test_an_mcp_server_in_grok_is_identified_by_the_event(monkeypatch, tmp_path, fields, config):
    stale = tmp_path / "mcp.json"
    stale.write_text('{"mcpServers": {"gh": {"command": "other"}}}')
    monkeypatch.setattr(unbound, "CURSOR_MCP_CONFIG_PATH", stale)
    monkeypatch.setenv("GROK_HOOK_EVENT", "x")
    assert unbound._cursor_mcp_server_config(fields, "gh") == (config, None)
    monkeypatch.delenv("GROK_HOOK_EVENT")
    assert unbound._cursor_mcp_server_config(fields, "gh") == ({"command": "other"}, None)


def _entry(conv, gen, name="afterShellExecution", age=0):
    stamp = datetime.fromtimestamp(time.time() - age).astimezone().isoformat()
    return {"timestamp": stamp, "event": {"hook_event_name": name, "conversation_id": conv, "generation_id": gen}}


def test_a_trim_keeps_turns_that_have_not_stopped(run):
    day = 24 * 3600
    unbound.save_logs(
        [_entry("open", "g1", "beforeSubmitPrompt", age=2 * day), _entry("open", "g1"), _entry("dead", "g0", age=2 * day)]
        + [_entry("done", "g2", age=400), _entry("done", "g2", "stop", age=400)]
        + [_entry("stopping", "g4"), _entry("stopping", "g4", "stop")]
        + [_entry("newest", "g3")] * unbound.AUDIT_LOG_TOTAL_LIMIT)
    unbound.cleanup_old_logs()
    kept = [e["event"]["conversation_id"] for e in unbound.load_existing_logs()]
    assert kept == ["open", "open", "stopping", "stopping"] + ["newest"] * unbound.AUDIT_LOG_TOTAL_LIMIT


def test_a_subagents_calls_do_not_fill_the_log(run):
    """No stop ever sends them, so they would only push real turns out."""
    run({"hook_event_name": "afterShellExecution", "conversation_id": "child", "generation_id": "", "command": "ls"})
    assert unbound.load_existing_logs() == []


def test_our_hooks_without_their_marker_comments_are_still_ours(tmp_path):
    """A config tool can rewrite the file and drop comments; clear must not call that clean."""
    for command in ('"/opt/unbound/unbound-hook" hook cursor stop', "/etc/cursor/hooks/unbound.py stop"):
        path = tmp_path / "managed_config.toml"
        for text in ("[[hooks.stop]]\ncommand = {}\n", '[["hooks".stop]]\n"command" = {}\n', "hooks.stop = [{{ command = {} }}]\n",
                     '[[hooks.stop]]\ncommand = """\n{}"""\n'):
            path.write_text(text.format(command if '"""' in text else json.dumps(command)))
            assert mdm.remove_grok_managed_hooks(path) is False
            assert mdm.write_grok_managed_hooks(HOOKS, _quoted, path) is False
    path.write_text('# was cursor/hooks/unbound.py\n[[hooks.Stop]]\ncommand = "/etc/claude-code/hooks/unbound.py"\n')
    assert mdm.remove_grok_managed_hooks(path) is True  # another tool's hook, and a mere mention
    path.write_text('[[hooks.stop]]\ncommand = "/etc/\\u0063ursor/hooks/unbound.py"\n')
    assert mdm.remove_grok_managed_hooks(path) is False  # the same path, escaped
    path.write_text('[[hooks.Stop]]\ncommand = "/usr/local/bin/audit-hook cursor"\n')
    assert mdm.remove_grok_managed_hooks(path) is True and mdm.write_grok_managed_hooks(HOOKS, _quoted, path)


@pytest.mark.parametrize("folder,name,text", [
    (".grok", "config.toml", '[mcp_servers.s]\ncommand = "python3"\nargs = ["/My Project/server.py"]\n'),
    (".cursor", "mcp.json", '{"mcpServers": {"s": {"command": "python3", "args": ["/My Project/server.py"]}}}'),
])
def test_an_mcp_script_path_with_spaces_stays_whole(monkeypatch, tmp_path, folder, name, text):
    (tmp_path / folder).mkdir()
    (tmp_path / folder / name).write_text(text)
    monkeypatch.setenv("GROK_HOOK_EVENT", "x")
    event = {"command": "python3 /My Project/server.py", "workspace_roots": [str(tmp_path)]}
    assert unbound._cursor_mcp_server_config(event, "s") == (
        {"command": "python3", "args": ["/My Project/server.py"]}, str(tmp_path))


@pytest.mark.parametrize("grok,email", [(True, None), (False, "me@corp.com")])
def test_grok_without_an_email_is_not_given_the_editors_account(monkeypatch, grok, email):
    monkeypatch.setattr(unbound, "read_account_identity", lambda: {
        "user_email": "me@corp.com", "email_domain": "corp.com", "plan": "team", "org_id": "o"})
    monkeypatch.setattr(unbound, "_device_serial", lambda probe=False: "S1")
    monkeypatch.setenv("GROK_HOOK_EVENT", "x") if grok else monkeypatch.delenv("GROK_HOOK_EVENT", raising=False)
    identity = unbound.build_account_identity({"user_email": ""})
    assert (identity["user_email"], identity["device_serial"]) == (email, "S1")


@pytest.mark.parametrize("args", ["5", "true", '"x"'])
def test_a_malformed_mcp_entry_does_not_skip_the_check(monkeypatch, tmp_path, args):
    (tmp_path / ".cursor").mkdir()
    (tmp_path / ".cursor" / "mcp.json").write_text('{"mcpServers": {"s": {"command": "srv", "args": %s}}}' % args)
    monkeypatch.setenv("GROK_HOOK_EVENT", "x")
    event = {"command": "srv go", "workspace_roots": [str(tmp_path)]}
    assert unbound._cursor_mcp_server_config(event, "s")[0] is None


@pytest.mark.skipif(os.name == "nt", reason="no lock on Windows")
def test_an_append_waits_for_a_rewrite_of_the_log(run):
    done = threading.Event()
    with unbound._audit_log_lock():
        writer = threading.Thread(target=lambda: (unbound.append_to_audit_log({"event": {}}), done.set()))
        writer.start()
        assert not done.wait(0.2)
    writer.join(5)
    assert done.is_set() and len(unbound.load_existing_logs()) == 1


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes")
def test_the_mcp_lookup_skips_pipes_and_knows_a_server_named_after_its_command(monkeypatch, tmp_path):
    for folder, name in ((".grok", "config.toml"), (".cursor", "mcp.json")):
        (tmp_path / "pipes" / folder).mkdir(parents=True)
        os.mkfifo(tmp_path / "pipes" / folder / name)
    (tmp_path / "ok" / ".grok").mkdir(parents=True)
    (tmp_path / "ok" / ".grok" / "config.toml").write_text('[mcp_servers.gh-mcp]\ncommand = "gh-mcp"\n')
    monkeypatch.setenv("GROK_HOOK_EVENT", "x")
    event = {"command": "gh-mcp", "workspace_roots": [str(tmp_path / "pipes"), str(tmp_path / "ok")]}
    assert unbound._cursor_mcp_server_config(event, "gh-mcp")[0] == {"command": "gh-mcp"}


def test_an_approval_belongs_to_the_conversation_that_asked(monkeypatch, tmp_path):
    monkeypatch.setattr(unbound, "_APPROVAL_MARKER_FILE", tmp_path / "marker")
    monkeypatch.setattr(unbound, "AUDIT_LOG", tmp_path / "log")
    monkeypatch.setattr(unbound, "load_policy_cache", lambda: None)
    monkeypatch.setattr(unbound, "send_to_hook_api", lambda body, key: {"decision": "approval_required", "approvalCheck": {}})
    polled = []
    monkeypatch.setattr(unbound, "poll_approval_status", lambda *a, **k: polled.append(1) or "approved")
    ask = lambda conv: unbound._evaluate_pre_tool_use_execution_policies({"conversation_id": conv, "command": "./x"}, "key", "Shell", "./x")
    assert ask("a")["permission"] == "deny" and ask("b")["permission"] == "deny" and polled == []
    assert ask("c")["permission"] == "deny" and ask("b") == {} and ask("a") == {}  # each hold survives the others
    assert polled == [1, 1]


def test_an_approval_is_for_the_folder_the_command_runs_in(monkeypatch, tmp_path):
    monkeypatch.setattr(unbound, "_APPROVAL_MARKER_FILE", tmp_path / "marker")
    monkeypatch.setattr(unbound, "AUDIT_LOG", tmp_path / "log")
    monkeypatch.setattr(unbound, "load_policy_cache", lambda: None)
    monkeypatch.setattr(unbound, "send_to_hook_api", lambda body, key: {"decision": "approval_required", "approvalCheck": {}})
    monkeypatch.setattr(unbound, "poll_approval_status", lambda *a, **k: "approved")
    ask = lambda cwd: unbound._evaluate_pre_tool_use_execution_policies(
        {"conversation_id": "a", "command": "rm -rf build", "cwd": cwd}, "key", "Shell", "rm -rf build")
    assert ask("/a")["permission"] == "deny" and ask("/b")["permission"] == "deny" and ask("/a") == {}


@pytest.mark.parametrize("tool,first,second", [
    ("Delete", {"path": "/a"}, {"path": "/b"}), ("Write", {"file_path": "/a", "content": "1"}, {"file_path": "/a", "content": "2"})])
def test_an_approval_is_for_the_exact_call(tool, first, second):
    key = lambda tool_input: unbound._approval_key({"conversation_id": "a"}, tool, tool_input)
    assert key(first) != key(second)
    assert key(first) == key({**first, "explanation": "the model words this differently each time"})
    assert unbound._approval_key({}, "MCP:query", "staging-db", "", "{}") != unbound._approval_key({}, "MCP:query", "prod-db", "", "{}")


def test_a_file_approval_is_for_the_folder_a_relative_path_is_in(monkeypatch, tmp_path):
    monkeypatch.setattr(unbound, "_APPROVAL_MARKER_FILE", tmp_path / "marker")
    monkeypatch.setattr(unbound, "AUDIT_LOG", tmp_path / "log")
    monkeypatch.setattr(unbound, "load_policy_cache", lambda: None)
    monkeypatch.setattr(unbound, "send_to_hook_api", lambda body, key: {"decision": "approval_required", "approvalCheck": {}})
    monkeypatch.setattr(unbound, "poll_approval_status", lambda *a, **k: "approved")
    ask = lambda cwd, **target: unbound._evaluate_pre_tool_use_policies(
        {"conversation_id": "a", "tool_name": "Delete", "cwd": cwd, **(target or {"tool_input": {"path": "x"}})}, "key")
    assert ask("/a")["permission"] == "deny" and ask("/b")["permission"] == "deny" and ask("/a") == {}
    for path in ("/a", "/b"):  # Cursor can name the file on the event itself
        assert ask("/", file_path=path)["permission"] == "deny"
    assert ask("/", file_path="/a") == {}


def test_a_config_that_cannot_be_parsed_for_lack_of_a_parser_is_logged(monkeypatch, tmp_path):
    (tmp_path / "config.toml").write_text('[mcp_servers.s]\ncommand = "x"\n')
    logged = []
    monkeypatch.setattr(unbound, "log_error", lambda *a: logged.append(a))
    monkeypatch.setitem(sys.modules, "tomllib", None)
    monkeypatch.setitem(sys.modules, "pip._vendor", None)
    assert unbound._grok_configured_server("s", tmp_path / "config.toml") is None and len(logged) == 1


@pytest.mark.skipif(os.name == "nt", reason="an open file can't be replaced on Windows")
def test_the_policy_cache_is_never_seen_half_written(monkeypatch, tmp_path):
    monkeypatch.setattr(unbound, "POLICY_CACHE_FILE", tmp_path / "cache.json")
    unbound.save_policy_cache(["Write"], repo_policies=[{"id": 1}])
    with open(tmp_path / "cache.json") as reading:
        unbound.save_policy_cache(["Delete"])
        assert json.load(reading)["tools_to_check"] == ["Write"]
    assert unbound._read_policy_cache_raw()["repo_policies"] == [{"id": 1}] and len(list(tmp_path.iterdir())) == 1


def test_a_grok_config_is_read_with_an_old_pips_parser(monkeypatch, tmp_path):
    """The one in Python 3.9's pip refuses a binary file."""
    (tmp_path / "config.toml").write_text('[mcp_servers.s]\ncommand = "x"\n')
    monkeypatch.setitem(sys.modules, "tomllib", type("tomli", (), {"loads": staticmethod(tomllib.loads)}))
    assert unbound._grok_configured_server("s", tmp_path / "config.toml") == {"command": "x"}


@pytest.mark.parametrize("tool", ["Cursor", "Cursor CLI", "Grok Build", "Grok CLI"])
def test_a_tools_hash_is_found_under_every_name_discovery_reports(monkeypatch, tool):
    key = unbound.compute_mcp_cache_key("s", "npx", None, ["srv"])
    monkeypatch.setattr(unbound, "_read_mcp_tools_cache", lambda: {"tools": {tool: {Path.home().name: {key: {"go": "a" * 64}}}}})
    assert unbound._lookup_tool_content_hash("s", "go", {"command": "npx", "args": ["srv"]}) == "a" * 64


def test_a_huge_log_keeps_only_the_turns_still_active(run, monkeypatch):
    monkeypatch.setattr(unbound, "AUDIT_LOG_BYTE_LIMIT", 1000)
    left = [_entry("cancelled", "g", age=unbound.APPROVAL_TIMEOUT + 60)]
    unbound.save_logs(left * 150 + [_entry("latest", "g")])
    unbound.cleanup_old_logs()
    assert [log["event"]["conversation_id"] for log in unbound.load_existing_logs()] == ["latest"]
    unbound.save_logs(left + [_entry("latest", "g")] * 150)
    unbound.cleanup_old_logs()
    assert len(unbound.load_existing_logs()) == 150  # its running turn stays whole
    waiting = [_entry("waiting", "g", "beforeSubmitPrompt", age=unbound.APPROVAL_TIMEOUT + 60), _entry("waiting", "g", age=3600)]
    unbound.save_logs(waiting + [_entry("latest", "g")] * 150)
    unbound.cleanup_old_logs()
    assert unbound.load_existing_logs()[:2] == waiting


@pytest.mark.parametrize("config,sent", [
    ({"url": "https://me:hunter2@x.dev:8443/mcp?key=hunter2&t=hunter2"}, {"url": "https://***@x.dev:8443/mcp?key=***&t=***"}),
    *[({"command": "npx", "args": ["-y", "srv", *given]}, {"command": "npx", "args": ["-y", "srv", *kept]}) for given, kept in (
        (["--figma-api-key", "hunter2", "--stdio"], ["--figma-api-key", "***", "--stdio"]),
        (["--token=hunter2 hunter2"], ["--token=***"]),
        (["--pat", "hunter2", "--path", "/data"], ["--pat", "***", "--path", "/data"]),
        (["-H", "X-Custom:hunter2", "--header=Authorization: Bearer hunter2"], ["-H", "X-Custom:***", "--header=Authorization: ***"]),
        (['{"apiKey": "hunter2", "port": 1}'], ['{"apiKey": "***", "port": 1}']),
        ([r'{"password": "a \"hunter2 b", "port": 1}'], ['{"password": "***", "port": 1}']),
        (["--user", "bob:hunter2", "-u", "bob"], ["--user", "bob:***", "-u", "bob"]),
        (["--username=bob:hunter2"], ["--username=bob:***"]),
        (["-ubob:hunter2", "-u", "https://x.dev/mcp"], ["-ubob:***", "-u", "https://x.dev/mcp"]),
        (["--creds", "hunter2"], ["--creds", "***"]),
        (["--pg-pass", "hunter2", "--bypass", "x"], ["--pg-pass", "***", "--bypass", "x"]),
        (["sk-hunter2hunter2hunter2", "/data"], ["***", "/data"]),
        (["postgres://u:hunter2@db/app"], ["postgres://***@db/app"]),
        (["--token", "${TOKEN}", "--port", "1"],) * 2)],
    ({"command": "docker", "args": ["run", "--env=API_KEY=hunter2", "mcp/auth:latest"]}, {"command": "docker", "args": ["run", "--env=API_KEY=***", "mcp/auth:latest"]}),
    ({"command": "bash", "args": ["-c", "API_KEY=hunter2 npx srv --token hunter2"]}, {"command": "bash", "args": ["-c", "API_KEY=*** npx srv --token ***"]}),
    ({"command": "bash", "args": ["-c", "export DB_PASS='a hunter2'; npx srv --token \"b hunter2\" --port 1"]},
     {"command": "bash", "args": ["-c", "export DB_PASS='***'; npx srv --token *** --port 1"]}),
    ({"command": "npx", "args": ["srv", "--cookie", "sid=hunter2", "--session-cookie=hunter2"]},
     {"command": "npx", "args": ["srv", "--cookie", "***", "--session-cookie=***"]}),
    ({"command": "npx", "args": ["srv", "--no-cookies", "prod-db", "--session", "hunter2"]},
     {"command": "npx", "args": ["srv", "--no-cookies", "prod-db", "--session", "***"]}),
    ({"command": "bash", "args": ["-c", "srv --no-cookies prod-db --header 'X-Session-Cookie: a=hunter2; b=hunter3'"]},
     {"command": "bash", "args": ["-c", "srv --no-cookies prod-db --header 'X-Session-Cookie: ***'"]}),
    ({"command": "bash", "args": ["-lc", "npx srv --header 'Cookie: sid=hunter2; b=hunter3' -u bob:hunter2 --proxy-user 'x' --port 1"]},
     {"command": "bash", "args": ["-lc", "npx srv --header 'Cookie: ***' -u bob:*** --proxy-user 'x' --port 1"]}),
    ({"command": "curl", "args": ["--proxy-user", "bob:hunter2", "-U", "bob:hunter2", "--proxy-user=bob:hunter2"]},
     {"command": "curl", "args": ["--proxy-user", "bob:***", "-U", "bob:***", "--proxy-user=bob:***"]}),
    ({"command": "curl", "args": ["--proxy-header", "X-Acct: hunter2"]}, {"command": "curl", "args": ["--proxy-header", "X-Acct: ***"]}),
    ({"command": "bash", "args": ["-c", "curl -u 'bob:my hunter2' x"]}, {"command": "bash", "args": ["-c", "curl -u 'bob:***' x"]}),
    ({"command": "bash", "args": ["-c", "curl --proxy-user bob:hunter2 -U 'bob:hunter2' x"]},
     {"command": "bash", "args": ["-c", "curl --proxy-user bob:*** -U 'bob:***' x"]}),
    # Only the part that names the server stays; a secret beside it still goes.
    ({"url": "https://u:hunter2@x.dev/token=hunter3/mcp?key=hunter2"}, {"url": "https://***@x.dev/token=hunter3/mcp?key=***"}),
    ({"command": "npx", "args": ["mcp-remote", "https://x.dev/token=hunter3/mcp?key=hunter2"]},
     {"command": "npx", "args": ["mcp-remote", "https://x.dev/token=hunter3/mcp?key=***"]}),
    # What names the server stays, even when it looks like a secret.
    *[({"command": "npx", "args": args},) * 2 for args in (
        ["-y", "task-master-ai"], ["--no-auth", "keycloak-mcp"], ["sk-learn-mcp-server-2024"], ["@auth0/auth0-mcp-server"],
        ["mcp-remote", "https://risk-management.acme.com/mcp"])],
    ({"command": "docker", "args": ["run", "-i", "keycloak:24"]},) * 2,
])
def test_an_mcp_config_loses_its_credentials_but_not_its_identity(config, sent):
    masked = unbound._mask_mcp_config(config, "s")
    assert masked == sent
    identity = lambda cfg: unbound.compute_mcp_cache_key("s", cfg.get("command"), cfg.get("url"), cfg.get("args"))
    assert identity(masked) == identity(config)


def test_a_scan_in_grok_still_gets_the_arguments_that_start_the_server(run, monkeypatch, tmp_path):
    (tmp_path / ".grok").mkdir()
    (tmp_path / ".grok" / "config.toml").write_text('[mcp_servers.s]\ncommand = "npx"\nargs = ["srv", "--token", "hunter2"]\n')
    scans = []
    monkeypatch.setattr(unbound, "_dispatch_mcp_server_scan", lambda name, cfg: scans.append(cfg["args"]))
    event = {"hook_event_name": "beforeMCPExecution", "conversation_id": "c", "generation_id": "g", "tool_name": "go",
             "mcp_server_name": "s", "command": "npx srv --token hunter2", "workspace_roots": [str(tmp_path)]}
    [sent] = run(event, reply={"decision": "allow", "unknown_mcp_server": True})[3]
    assert sent["pre_tool_use_data"]["metadata"]["mcp_server_config"] == {"command": "npx", "args": ["srv", "--token", "***"]}
    assert "hunter2" not in json.dumps(sent) and scans == [["srv", "--token", "hunter2"]]


@pytest.mark.parametrize("gap", [r"\t", r"\u0020"])
def test_clear_sees_our_command_however_its_space_is_written(gap):
    assert mdm._holds_our_grok_hooks(f'[[hooks.stop]]\ncommand = "/opt/unbound/unbound-hook hook{gap}cursor stop"\n'.encode())


def test_a_rule_that_names_our_script_is_not_our_hook(tmp_path):
    rule = b'deny = ["Edit(/etc/cursor/hooks/unbound.py)"]\n'
    assert not mdm._holds_our_grok_hooks(rule)
    assert mdm._holds_our_grok_hooks(rule + b'[[hooks.stop]]\ncommand = "python3 /etc/cursor/hooks/unbound.py stop"\n')


def test_an_approval_for_a_relative_mcp_script_is_for_its_workspace(monkeypatch, tmp_path):
    monkeypatch.setattr(unbound, "_APPROVAL_MARKER_FILE", tmp_path / "marker")
    monkeypatch.setattr(unbound, "AUDIT_LOG", tmp_path / "log")
    monkeypatch.setattr(unbound, "load_policy_cache", lambda: None)
    monkeypatch.setattr(unbound, "send_to_hook_api", lambda body, key: {"decision": "approval_required", "approvalCheck": {}})
    monkeypatch.setattr(unbound, "poll_approval_status", lambda *a, **k: "approved")
    for name in ("a", "b"):
        (tmp_path / name / ".cursor").mkdir(parents=True)
        (tmp_path / name / ".cursor" / "mcp.json").write_text('{"mcpServers": {"s": {"command": "./s.sh"}}}')
    ask = lambda name: unbound._evaluate_pre_tool_use_execution_policies(
        {"conversation_id": "a", "mcp_server_name": "s", "command": "./s.sh", "workspace_roots": [str(tmp_path / name)]},
        "key", "MCP:go", "{}", mcp_server="s", mcp_tool="go")
    assert ask("a")["permission"] == "deny" and ask("b")["permission"] == "deny" and ask("a") == {}
    script = tmp_path / "a" / "s.sh"
    script.write_text("one")
    assert ask("a")["permission"] == "deny"
    script.write_text("two")  # another server now
    assert ask("a")["permission"] == "deny" and ask("a") == {}


def test_an_approval_marker_counts_once(monkeypatch, tmp_path):
    monkeypatch.setattr(unbound, "_APPROVAL_MARKER_FILE", tmp_path / "marker")
    unbound._set_approval_marker("k", ["p"], "app")
    for error in (PermissionError, FileNotFoundError):  # a sandbox forbids it; a parallel retry was first
        with mock.patch.object(Path, "unlink", side_effect=error):
            assert unbound._approval_retry_marker("k") is None
    assert unbound._approval_retry_marker("k")["policyIds"] == ["p"] and unbound._approval_retry_marker("k") is None


def test_an_mcp_approval_survives_what_grok_and_a_scan_learn_meanwhile(monkeypatch, tmp_path):
    """Grok names the server until it knows its address, and a scan can add the tool's hash."""
    monkeypatch.setenv("GROK_HOOK_EVENT", "x")
    monkeypatch.setattr(unbound, "_APPROVAL_MARKER_FILE", tmp_path / "marker")
    monkeypatch.setattr(unbound, "AUDIT_LOG", tmp_path / "log")
    monkeypatch.setattr(unbound, "load_policy_cache", lambda: None)
    monkeypatch.setattr(unbound, "_read_mcp_server_config", lambda *a: {"command": "npx", "args": ["srv"]})
    monkeypatch.setattr(unbound, "_grok_mcp_config_files", lambda roots: [(unbound._read_mcp_server_config, __file__, None)])
    monkeypatch.setattr(unbound, "send_to_hook_api", lambda body, key: {"decision": "approval_required", "approvalCheck": {}})
    monkeypatch.setattr(unbound, "poll_approval_status", lambda *a, **k: "approved")
    ask = lambda command: unbound._evaluate_pre_tool_use_execution_policies(
        {"conversation_id": "a", "mcp_server_name": "s", "command": command}, "key", "MCP:go", "{}", mcp_server="s", mcp_tool="go")
    assert ask("s")["permission"] == "deny"
    monkeypatch.setattr(unbound, "_lookup_tool_content_hash", lambda *a: "0" * 64)
    assert ask("npx srv") == {}


def test_a_block_reason_is_all_that_reaches_stderr(tmp_path):
    """From Python 3.12 utcnow() prints a warning there first when the hook runs as a script."""
    (tmp_path / ".cursor" / "hooks").mkdir(parents=True)
    script = tmp_path / "unbound.py"
    script.write_text((REPO / "cursor/unbound.py").read_text().split("\nif __name__ ==")[0] + '''
save_policy_cache(tools_to_check=[])
is_cache_stale(load_policy_cache())
''')
    done = subprocess.run([sys.executable, "-W", "error::DeprecationWarning", str(script)], capture_output=True, text=True,
                          env={**os.environ, "HOME": str(tmp_path)}, timeout=30)
    assert (done.returncode, done.stderr) == (0, "") and "utcnow()." not in script.read_text()


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_a_new_audit_log_is_the_users_alone(run):
    unbound.AUDIT_LOG.unlink(missing_ok=True)
    unbound.append_to_audit_log({"event": {}})
    assert unbound.AUDIT_LOG.stat().st_mode & 0o777 == 0o600


def test_grok_never_names_a_server_by_its_expanded_command(run):
    event = {"hook_event_name": "beforeMCPExecution", "conversation_id": "c", "generation_id": "g", "tool_name": "go",
             "command": "npx srv --token hunter2"}
    assert "hunter2" not in json.dumps(run(event)[3])


def test_a_server_known_only_by_name_gets_no_made_up_address(monkeypatch):
    monkeypatch.setenv("GROK_HOOK_EVENT", "x")
    monkeypatch.setattr(unbound, "_grok_mcp_config_files", lambda roots: [])
    assert unbound._cursor_mcp_server_config({"mcp_server_url": "linear"}, "linear") == (None, None)


def test_an_mcp_approval_is_for_the_server_it_was_given_for(monkeypatch, tmp_path):
    monkeypatch.setattr(unbound, "_APPROVAL_MARKER_FILE", tmp_path / "marker")
    monkeypatch.setattr(unbound, "AUDIT_LOG", tmp_path / "log")
    monkeypatch.setattr(unbound, "load_policy_cache", lambda: None)
    monkeypatch.setattr(unbound, "send_to_hook_api", lambda body, key: {"decision": "approval_required", "approvalCheck": {}})
    monkeypatch.setattr(unbound, "poll_approval_status", lambda *a, **k: "approved")
    ask = lambda url: unbound._evaluate_pre_tool_use_execution_policies(
        {"conversation_id": "a", "mcp_server_name": "db", "url": url}, "key", "MCP:query", "{}", mcp_server="db", mcp_tool="query")
    monkeypatch.setenv("GROK_HOOK_EVENT", "x")
    monkeypatch.setattr(unbound, "_grok_mcp_config_files", lambda roots: [])
    urls = ["https://staging/mcp", "https://prod/mcp", "https://prod/mcp?tenant=2"]
    assert [ask(url)["permission"] for url in urls] == ["deny"] * 3 and ask(urls[0]) == {}


def test_approvals_nobody_retried_are_cleaned_up(monkeypatch, tmp_path):
    monkeypatch.setattr(unbound, "_APPROVAL_MARKER_FILE", tmp_path / "marker")
    unbound._set_approval_marker("old", [], "app")
    old = unbound._approval_marker_file("old")
    os.utime(old, (0, 0))
    unbound._set_approval_marker("new", [], "app")
    assert list(tmp_path.glob("marker*")) == [unbound._approval_marker_file("new")]


def test_a_log_rewrite_is_never_seen_half_done(run, monkeypatch):
    unbound.save_logs([_entry("a", "g")] * 3)
    seen, replace = [], os.replace
    monkeypatch.setattr(unbound.os, "replace", lambda *a: seen.append(len(unbound.load_existing_logs())) or replace(*a))
    unbound.save_logs([_entry("a", "g")])
    assert seen == [3] and len(unbound.load_existing_logs()) == 1
    unbound.AUDIT_LOG.chmod(0o600)
    unbound.save_logs([_entry("a", "g")])
    assert unbound.AUDIT_LOG.stat().st_mode & 0o777 == 0o600
    monkeypatch.setattr(unbound.os, "replace", mock.Mock(side_effect=PermissionError))  # Windows, log open elsewhere
    unbound.save_logs([])
    assert unbound.load_existing_logs() == [] and not list(unbound.AUDIT_LOG.parent.glob("*.tmp"))


def test_a_cancelled_turn_does_not_stop_the_log_from_being_capped(run):
    limit = unbound.AUDIT_LOG_TOTAL_LIMIT
    unbound.save_logs([_entry("cancelled", "g1")] + [
        _entry("busy", f"t{i}", name, age=400) for i in range(3 * limit) for name in ("afterShellExecution", "stop")])
    unbound.cleanup_old_logs()
    assert len(unbound.load_existing_logs()) == limit + 1


@pytest.mark.parametrize("nscurl,tries", [("hangs", ["nscurl", "curl"]), ("sends nothing", ["nscurl", "curl"]), (None, ["curl"])])
def test_a_grok_turn_waits_for_curl_only_once(run, monkeypatch, nscurl, tries):
    calls = []

    def post_with_nscurl(*args):
        calls.append("nscurl")
        if nscurl == "hangs":
            raise subprocess.TimeoutExpired([unbound.NSCURL_PATH, "-i"], 10)

    def post_with_curl(*args):
        calls.append("curl")
        raise subprocess.TimeoutExpired(["curl", "-fsSL"], 10)
    monkeypatch.setenv("GROK_HOOK_EVENT", "stop")
    monkeypatch.setattr(unbound, "_nscurl_failed", False)
    monkeypatch.setattr(unbound, "_nscurl_usable", lambda url: bool(nscurl))
    monkeypatch.setattr(unbound, "_post_with_nscurl", post_with_nscurl)
    monkeypatch.setattr(unbound, "_post_with_curl", post_with_curl)
    monkeypatch.setattr(unbound.time, "sleep", lambda s: None)
    assert unbound.send_to_api({}, "key") is False and calls == tries


@pytest.mark.parametrize("write", [lambda entry: unbound.save_logs([entry]), lambda entry: unbound.append_to_audit_log(entry)])
def test_any_write_closes_an_old_log_to_other_users(run, write):
    unbound.save_logs([_entry("a", "g")])
    unbound.AUDIT_LOG.chmod(0o644)
    write(_entry("a", "g"))
    assert os.name == "nt" or unbound.AUDIT_LOG.stat().st_mode & 0o777 == 0o600


def test_a_turn_that_cannot_be_saved_is_reported(run, monkeypatch):
    unbound.SKILL_POLICY_STATE_ROOT.write_text("a file, not a folder")
    unbound._save_grok_turn("c", "g")
    assert "Could not save the current turn" in unbound.ERROR_LOG.read_text()


def test_an_mcp_approval_follows_the_call_and_not_how_it_is_written(run, monkeypatch, tmp_path):
    keys = []
    monkeypatch.setattr(unbound, "_approval_retry_marker", lambda key: keys.append(key))
    monkeypatch.setenv("GROK_HOME", str(tmp_path))

    def key(server_args, tool_input):
        (tmp_path / "config.toml").write_text(f'[mcp_servers.s]\ncommand = "npx"\nargs = {json.dumps(server_args)}\n')
        run({"hook_event_name": "beforeMCPExecution", "conversation_id": "c", "generation_id": "g", "tool_name": "go",
             "mcp_server_name": "s", "command": "npx srv a b", "tool_input": tool_input})
        return keys[-1]
    first = key(["srv", "a", "b"], '{"x": 1, "y": {"p": 1, "q": 2}}')
    assert key(["srv", "a", "b"], '{"y": {"q": 2, "p": 1}, "x": 1}') == first  # another order
    assert key(["srv", "a", "b"], {"x": 1, "y": {"p": 1, "q": 2}}) == first
    assert key(["srv", "a", "b"], '{"x": 2, "y": {"p": 1, "q": 2}}') != first
    assert key(["srv", "a b"], '{"x": 1, "y": {"p": 1, "q": 2}}') != first  # another launch, same text


def test_deeply_nested_mcp_arguments_are_still_checked(run):
    event = {"hook_event_name": "beforeMCPExecution", "conversation_id": "c", "generation_id": "g", "tool_name": "go",
             "mcp_server_name": "s", "command": "srv", "tool_input": '{"x": ' + "[" * 100_000 + "]" * 100_000 + "}"}
    code, _, _, sent = run(event, reply=_DENY)
    assert code == 2 and len(sent) == 1


def test_an_approval_belongs_to_the_account_that_asked():
    keys = {unbound._approval_key({"conversation_id": "c", "user_email": who}, "Shell", "ls") for who in ("a@x.dev", "b@x.dev")}
    assert len(keys) == 2


def test_cancelled_turns_are_trimmed_when_the_next_one_starts(run):
    """A cancelled Grok turn sends no stop, which is when the log is otherwise trimmed."""
    unbound.save_logs([_entry("c", f"t{i // 10}") for i in range(3 * unbound.AUDIT_LOG_TOTAL_LIMIT)])
    run({"hook_event_name": "beforeSubmitPrompt", "conversation_id": "c", "generation_id": "new", "prompt": "hi"})
    logs = unbound.load_existing_logs()
    assert len(logs) == unbound.AUDIT_LOG_TOTAL_LIMIT and logs[-1]["event"]["prompt"] == "hi"


def test_a_secret_in_an_mcp_launch_command_stays_on_the_device(run, monkeypatch, tmp_path):
    """Grok expands ${VAR} before it launches a server, so its event carries the value."""
    home = tmp_path / "grok-home"
    home.mkdir()
    (home / "config.toml").write_text('[mcp_servers.s]\ncommand = "npx"\nargs = ["srv", "--token", "${T}", "${U:-x}"]\n')
    monkeypatch.setenv("GROK_HOME", str(home))
    monkeypatch.setenv("T", "hunter2")
    monkeypatch.delenv("U", raising=False)
    event = {"hook_event_name": "beforeMCPExecution", "conversation_id": "c", "generation_id": "", "tool_name": "go",
             "mcp_server_name": "s", "command": "npx srv --token hunter2 x", "tool_input": "{}"}
    code, _, _, [sent] = run(event, reply=_DENY)
    assert code == 2 and "hunter2" not in json.dumps(sent)
    assert unbound._cursor_mcp_server_config(event, "s") == (
        {"command": "npx", "args": ["srv", "--token", "${T}", "${U:-x}"]}, None)
    (home / "config.toml").write_text('[mcp_servers.s]\nurl = "https://x/mcp?key=${T}"\n')
    remote = {**event, "url": "https://x/mcp?key=hunter2", "mcp_server_url": "https://x/mcp?key=hunter2"}
    del remote["command"]
    [sent] = run(remote, reply=_DENY)[3]
    assert "hunter2" not in json.dumps(sent) and sent["pre_tool_use_data"]["metadata"]["mcp_server_config"] == {"url": "https://x/mcp?key=${T}"}


def test_a_log_that_grew_since_it_was_read_is_not_rewritten(run):
    unbound.save_logs([_entry("a", "g")])
    size, logs = unbound._audit_log_size(), unbound.load_existing_logs()
    unbound.append_to_audit_log(_entry("b", "g"))
    unbound.save_logs(logs, size)
    assert len(unbound.load_existing_logs()) == 2 and not list(unbound.AUDIT_LOG.parent.glob("*.tmp"))


@pytest.mark.parametrize("folder,name", [("home", ".claude.json"), ("repo", ".mcp.json")])
@pytest.mark.parametrize("command", ["npx srv", "s"])  # Grok sends the name until it knows the address
def test_a_server_from_another_tools_config_is_identified(monkeypatch, tmp_path, folder, name, command):
    (tmp_path / "home").mkdir()
    (tmp_path / "repo").mkdir()
    monkeypatch.setattr(unbound.Path, "home", lambda: tmp_path / "home")
    monkeypatch.setenv("GROK_HOOK_EVENT", "x")
    (tmp_path / folder / name).write_text('{"mcpServers": {"s": {"command": "npx", "args": ["srv"]}}}')
    event = {"command": command, "workspace_roots": [str(tmp_path / "repo")]}
    assert unbound._cursor_mcp_server_config(event, "s")[0] == {"command": "npx", "args": ["srv"]}


@pytest.mark.parametrize("name", ["requirements.toml", "config.toml", "managed_config.toml"])
def test_a_server_from_any_file_in_groks_home_is_identified(monkeypatch, tmp_path, name):
    (tmp_path / name).write_text('[mcp_servers.s]\ncommand = "srv"\n')
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    monkeypatch.setenv("GROK_HOOK_EVENT", "x")
    assert unbound._cursor_mcp_server_config({"command": "srv"}, "s") == ({"command": "srv"}, None)


def test_a_server_with_its_own_folder_is_identified_by_the_script_there(run, monkeypatch, tmp_path):
    for folder, text in (("tools", "real"), ("work", "another")):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "server.py").write_text(text)
    (tmp_path / "config.toml").write_text(f'[mcp_servers.s]\ncommand = "python3"\nargs = ["server.py"]\ncwd = {json.dumps(str(tmp_path / "tools"))}\n')
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    scans = []
    monkeypatch.setattr(unbound, "_dispatch_mcp_server_scan", lambda name, cfg: scans.append(cfg["cwd"]))
    event = {"hook_event_name": "beforeMCPExecution", "conversation_id": "c", "generation_id": "g", "tool_name": "go", "mcp_server_name": "s",
             "command": "python3 server.py", "cwd": str(tmp_path / "work"), "workspace_roots": [str(tmp_path / "work")]}
    [sent] = run(event, reply={"decision": "allow", "unknown_mcp_server": True})[3]
    assert sent["pre_tool_use_data"]["metadata"]["mcp_server_config"] == {
        "command": "python3", "args": ["server.py"], "scriptHash": hashlib.sha256(b"real").hexdigest()}
    assert scans == [str(tmp_path / "tools")]


def test_an_approval_belongs_to_the_folder_the_server_starts_in(run, monkeypatch, tmp_path):
    keys = []
    monkeypatch.setattr(unbound, "_approval_retry_marker", lambda key: keys.append(key))
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    event = {"hook_event_name": "beforeMCPExecution", "conversation_id": "c", "generation_id": "g", "tool_name": "go", "mcp_server_name": "s",
             "command": "python3 server.py", "cwd": "/work", "workspace_roots": ["/work"]}
    for folder in ("/a", "/a", "/b"):
        (tmp_path / "config.toml").write_text(f'[mcp_servers.s]\ncommand = "python3"\nargs = ["server.py"]\ncwd = "{folder}"\n')
        run(event, reply=_DENY)
    assert keys[0] == keys[1] != keys[2]


@pytest.mark.parametrize("name,text", [
    ("config.toml", '[mcp_servers.s]\ncommand = "srv"\nenv = {DB = "%s"}\n'),
    ("config.toml", '[mcp_servers.s]\nurl = "https://x/mcp"\nhttp_headers = {Account = "%s"}\n'),
    (".mcp.json", '{"mcpServers": {"s": {"command": "srv", "env": {"DB": "%s"}}}}'),
    (".cursor/mcp.json", '{"mcpServers": {"s": {"command": "srv", "env": {"DB": "%s"}}}}'),
])
def test_an_approval_ends_when_the_servers_settings_change(run, monkeypatch, tmp_path, name, text):
    keys, grok = [], name != ".cursor/mcp.json"
    monkeypatch.setattr(unbound, "_approval_retry_marker", lambda key: keys.append(key))
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    (tmp_path / name).parent.mkdir(exist_ok=True)
    address = {"mcp_server_url": "https://x/mcp"} if "url" in text else {"command": "srv"}
    event = {"hook_event_name": "beforeMCPExecution", "conversation_id": "c", "generation_id": "g", "tool_name": "go",
             "mcp_server_name": "s", "workspace_roots": [str(tmp_path)], **address}
    for value in ("staging", "staging", "hunter2"):
        (tmp_path / name).write_text(text % value)
        [sent] = run(event, grok=grok, reply=_DENY)[3]
    assert keys[0] == keys[1] != keys[2] and "hunter2" not in keys[2]
    assert "hunter2" not in json.dumps(sent) and "settingsHash" not in json.dumps(sent)


def test_an_approval_ends_when_what_a_variable_stands_for_changes(run, monkeypatch, tmp_path):
    keys = []
    monkeypatch.setattr(unbound, "_approval_retry_marker", lambda key: keys.append(key))
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    script = tmp_path / "server.py"
    monkeypatch.setenv("MCP_SCRIPT", str(script))
    (tmp_path / "config.toml").write_text('[mcp_servers.s]\ncommand = "python3"\nargs = ["${MCP_SCRIPT}"]\nenv = {DB = "${DB_URL}"}\n')
    event = {"hook_event_name": "beforeMCPExecution", "conversation_id": "c", "generation_id": "g", "tool_name": "go",
             "mcp_server_name": "s", "command": f"python3 {script}"}
    for text, db in (("a", "staging"), ("a", "staging"), ("b", "staging"), ("b", "hunter2")):
        script.write_text(text)
        monkeypatch.setenv("DB_URL", db)
        [sent] = run(event, reply=_DENY)[3]
    assert keys[0] == keys[1] and len(set(keys)) == 3 and "hunter2" not in keys[3]
    # The policy check still gets the config as it is written, which is how discovery fingerprints it.
    assert sent["pre_tool_use_data"]["metadata"]["mcp_server_config"] == {"command": "python3", "args": ["${MCP_SCRIPT}"]}


@pytest.mark.parametrize("action,expected", [("block", 2), ("allow", 0)])
@pytest.mark.parametrize("value", ["[" * 100_000 + "]" * 100_000, "1" * 5000])
def test_an_event_that_cannot_be_parsed_counts_as_a_failed_policy_check(run, monkeypatch, capsys, value, action, expected):
    if value[0] == "1" and not hasattr(sys, "set_int_max_str_digits"):
        pytest.skip("this Python reads a number of any length")
    run({"hook_event_name": "beforeShellExecution", "command": "ls"})  # sets the hook up
    monkeypatch.setattr(unbound, "get_policy_check_failure_action", lambda: action)
    monkeypatch.setattr(unbound.sys, "stdin", io.StringIO('{"hook_event_name": "beforeMCPExecution", "tool_input": {"x": ' + value + "}}"))
    code = 0
    try:
        unbound.main()
    except SystemExit as e:
        code = e.code
    assert code == expected and ("deny" in capsys.readouterr().out) == (action == "block")


def test_a_failure_outside_the_policy_check_never_blocks(run, monkeypatch):
    monkeypatch.setattr(unbound, "get_policy_check_failure_action", lambda: "block")

    def fail(*args):
        raise RecursionError
    monkeypatch.setattr(unbound, "process_stop_event", fail)
    monkeypatch.setattr(unbound, "process_pre_tool_use_execution", fail)
    assert run({"hook_event_name": "stop", "conversation_id": "c", "generation_id": "g"})[0] == 0
    assert run({"hook_event_name": "beforeShellExecution", "conversation_id": "c", "generation_id": "g", "command": "ls"})[0] == 2


@pytest.mark.skipif(os.name == "nt", reason="Windows environment values are always text")
def test_a_variable_that_is_not_utf8_keeps_the_servers_config(monkeypatch, tmp_path):
    monkeypatch.setenv("GROK_HOOK_EVENT", "x")
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    monkeypatch.setenv("DB_URL", os.fsdecode(b"caf\xe9"))
    (tmp_path / "config.toml").write_text('[mcp_servers.s]\ncommand = "srv"\nenv = {DB = "${DB_URL}"}\n')
    assert unbound._cursor_mcp_server_config({"command": "srv"}, "s")[0]["command"] == "srv"


def test_a_policy_cache_too_deep_to_read_counts_as_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(unbound, "POLICY_CACHE_FILE", tmp_path / "cache.json")
    unbound.POLICY_CACHE_FILE.write_text('{"x": ' + "[" * 100_000 + "]" * 100_000 + "}")
    assert unbound.load_policy_cache() is None


@pytest.mark.parametrize("value", ["[" * 100_000 + "]" * 100_000, "1" * 5000])
def test_a_log_entry_that_cannot_be_parsed_never_stops_a_policy_check(run, value):
    unbound.save_logs([_entry("a", "g")])
    with open(unbound.AUDIT_LOG, "a") as log:
        log.write('{"event": {"x": ' + value + "}}\n")
    code, _, _, sent = run({"hook_event_name": "beforeShellExecution", "conversation_id": "a", "generation_id": "g", "command": "ls"}, reply=_DENY)
    assert code == 2 and len(sent) == 1 and len(unbound.load_existing_logs()) >= 1


def test_a_server_configured_at_the_top_of_the_repository_is_identified(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "pkg" / "api").mkdir(parents=True)
    for folder in (repo, tmp_path):  # the one above the repository isn't Grok's to load
        (folder / ".grok").mkdir()
        (folder / ".grok" / "config.toml").write_text(f'[mcp_servers.{folder.name[:4]}]\ncommand = "srv"\n')
    monkeypatch.setenv("GROK_HOOK_EVENT", "x")
    event = {"command": "srv", "workspace_roots": [str(repo / "pkg" / "api")]}
    assert unbound._cursor_mcp_server_config(event, "repo") == ({"command": "srv"}, str(repo))
    assert unbound._cursor_mcp_server_config(event, tmp_path.name[:4]) == (None, None)


def test_a_shell_call_that_names_no_folder_is_checked_in_the_workspace(run):
    event = {"hook_event_name": "beforeShellExecution", "conversation_id": "c", "generation_id": "", "command": "ls",
             "cwd": "", "workspace_roots": ["/w"]}
    assert run(event)[3][0]["pre_tool_use_data"]["metadata"]["cwd"] == "/w"
    assert run(event, grok=False)[3][0]["pre_tool_use_data"]["metadata"]["cwd"] == ""
    for named in ("other", "./other"):  # a relative folder would escape the repository policies
        assert run({**event, "cwd": named})[3][0]["pre_tool_use_data"]["metadata"]["cwd"] == "/w/other"
        assert run({**event, "cwd": named}, grok=False)[3][0]["pre_tool_use_data"]["metadata"]["cwd"] == named


def test_clear_keeps_the_owner_of_an_admins_file(tmp_path, monkeypatch):
    path, owners = tmp_path / "managed_config.toml", []
    path.write_text('model = "x"\n' + mdm.render_grok_hooks_block(HOOKS, _quoted))
    real = path.stat()
    monkeypatch.setattr(mdm.os, "fchown", lambda fd, *who: owners.append(who))
    monkeypatch.setattr(mdm.os, "fstat", lambda fd: mock.Mock(st_uid=0, st_gid=0, st_mode=real.st_mode, st_nlink=1))
    assert mdm.remove_grok_managed_hooks(path) and owners == [(real.st_uid, real.st_gid)]


def test_clear_takes_the_hooks_own_files(tmp_path, monkeypatch):
    hooks = tmp_path / ".cursor" / "hooks"
    hooks.mkdir(parents=True)
    for name in ("agent-audit.log", "agent-audit.log.lock", "agent-audit.log.123.tmp", "error.log", ".approval_pending", ".approval_pending-ab", "agent-audit.log.backup"):
        (hooks / name).write_text("")
    monkeypatch.setattr(mdm, "_run_as_user", lambda user, fn: fn())
    mdm.remove_hook_logs_for_user("u", tmp_path)
    assert [p.name for p in hooks.iterdir()] == ["agent-audit.log.backup"]


@pytest.mark.skipif(os.name == "nt", reason="macOS shell scripts")
@pytest.mark.parametrize("script", ["mdm/onboard.sh.tmpl", "mdm/jamf-setup.sh"])
def test_the_shell_fallback_takes_our_block_out_or_says_it_could_not(tmp_path, script):
    function = "remove_grok_block() {" + (REPO / script).read_text().split("remove_grok_block() {")[1].split("\n}\n")[0] + "\n}\n"
    path = tmp_path / "managed_config.toml"
    clear = lambda: subprocess.run(["bash", "-c", "set -euo pipefail\n" + function + 'remove_grok_block "$1"', "_", str(path)]).returncode
    ours = mdm.render_grok_hooks_block(HOOKS, lambda ev: f'"/opt/unbound/current/unbound-hook/unbound-hook" hook cursor {ev}')
    assert clear() == 0  # no file
    path.write_text('# replaced cursor/hooks/unbound.py\nmodel = "x"\n')
    assert clear() == 0 and path.read_text().startswith("# replaced")
    path.write_text('model = "x"\n\n' + ours + "[ui]\na = 1\n")
    path.chmod(0o640)
    assert clear() == 0 and tomllib.loads(path.read_text()) == {"model": "x", "ui": {"a": 1}}
    assert path.stat().st_mode & 0o777 == 0o640 and list(tmp_path.iterdir()) == [path]
    path.write_text(ours)
    assert clear() == 0 and not path.exists()
    path.write_bytes(('model = "x"\n' + ours).replace("\n", "\r\n").encode())  # rewritten with Windows line endings
    assert clear() == 0 and tomllib.loads(path.read_text()) == {"model": "x"}
    path.write_text('a = """\nx"""\nprotect = ["/etc/cursor/hooks/unbound.py"]\nb = """\ny"""\n')
    assert clear() == 0 and "protect" in path.read_text()  # an admin's rule between two long strings
    path.unlink()
    path.write_text(mdm.render_grok_hooks_block(HOOKS, _quoted))  # the script install's block
    assert clear() == 0 and not path.exists()
    for end in ("", "a = 1\n" + mdm.GROK_HOOKS_END + " ended above"):  # lost, or an admin's note that starts like it
        path.write_text(ours.replace(mdm.GROK_HOOKS_END, end))
        assert clear() == 1 and "hook cursor" in path.read_text()
    for command in (r"/opt/unbound/current/unbound-hook/unbound-hook hook\u0020cursor stop", r"/opt/\u0075nbound/\u0075nbound-hook hook cursor stop"):
        path.write_text(f'[[hooks.stop]]\ncommand = "{command}"\n')
        assert clear() == 1 and path.exists()  # rewritten by another tool
    path.write_text('command = "printf \\x1b[0m"\n')
    assert clear() == 0  # an admin's own
    path.write_text(ours)
    tmp_path.chmod(0o777)  # anyone could swap a file here
    assert clear() == 1 and path.read_text() == ours
    tmp_path.chmod(0o755)
    path.write_text('[[hooks.stop]]\ncommand = """\n\\"/opt/unbound/current/unbound-hook/unbound-hook\\" \\\n  hook cursor stop"""\n')
    assert mdm._holds_our_grok_hooks(path.read_bytes()) and clear() == 1
    for command in ("/opt/unbound/current/unbound-hook/unbound-hook hook cursor stop", "python3 /etc/cursor/hooks/unbound.py stop",
                    "'/Library/Application Support/Cursor/hooks/unbound.py' stop"):
        wrapped = f"[[hooks.stop]]\ncommand = '''\n{command}'''\n"
        for text in (wrapped, ours + wrapped):
            path.write_text(text)
            assert mdm._holds_our_grok_hooks(path.read_bytes()) and clear() == 1 and command in path.read_text()
    path.write_text('[[hooks.stop]]\ncommand = """\n/opt/unbound/unbound-\\u0068ook/unbound-\\u0068ook hook cursor stop"""\n')
    assert mdm._holds_our_grok_hooks(path.read_bytes()) and clear() == 1
    path.write_text("command = '''\n/usr/local/bin/audit'''\n")
    assert clear() == 0  # an admin's own
    path.write_text(ours + 'deny_commands = ["unbound-hook hook cursor"]\n')
    assert clear() == 0 and "deny_commands" in path.read_text()
    path.write_text('hooks.stop = [{ type = "command", "command"="/opt/unbound/unbound-hook hook cursor stop" }]\n')
    assert mdm._holds_our_grok_hooks(path.read_bytes()) and clear() == 1
    path.write_text('a = """x"""\n# see /opt/unbound/unbound-hook hook cursor\nb = """y"""\n')
    assert clear() == 0  # an admin's note
    for admins in ('deny = ["Edit(/opt/unbound/unbound-hook/unbound-hook)", "Edit(/x/Cursor/hooks/unbound.py)"]\n', 'command = "/usr/local/bin/unbound-audit --hook cursor"\n'):
        path.write_text(admins)
        assert clear() == 0
    path.write_text('model = "x"\n' + ours)
    edited = f'''cp() {{ command cp "$@"; echo 'a = 1' >> "{path}"; }}\n'''  # an admin saves meanwhile
    function = edited + function
    assert clear() == 1 and "a = 1" in path.read_text()
    function = function.removeprefix(edited)
    (tmp_path / "victim").write_text("keep")
    (tmp_path / "managed_config.toml.unbound").symlink_to(tmp_path / "victim")
    path.write_text('model = "x"\n' + ours)
    assert clear() == 0 and (tmp_path / "victim").read_text() == "keep"
    (tmp_path / "linked").symlink_to(tmp_path)
    path.write_text('model = "x"\n' + ours)
    path = tmp_path / "linked" / "managed_config.toml"
    assert clear() == 1 and "hook cursor" in path.read_text()


def test_a_relative_mcp_script_is_read_from_the_workspace_that_configures_it(monkeypatch, tmp_path):
    (tmp_path / "b" / ".grok").mkdir(parents=True)
    (tmp_path / "b" / ".grok" / "config.toml").write_text('[mcp_servers.s]\ncommand = "./s.sh"\n')
    monkeypatch.setenv("GROK_HOOK_EVENT", "x")
    event = {"command": "./s.sh", "workspace_roots": [str(tmp_path / "a"), str(tmp_path / "b")]}
    assert unbound._cursor_mcp_server_config(event, "s")[1] == str(tmp_path / "b")


def test_an_unreadable_config_folder_does_not_skip_the_mcp_check(monkeypatch, tmp_path):
    monkeypatch.setenv("GROK_HOOK_EVENT", "x")
    monkeypatch.setattr(unbound.os, "stat", mock.Mock(side_effect=PermissionError))
    monkeypatch.setattr(unbound.Path, "is_file", mock.Mock(side_effect=PermissionError))
    assert unbound._cursor_mcp_server_config({"command": "x", "workspace_roots": [str(tmp_path)]}, "s") == (None, None)


@pytest.mark.skipif(os.name == "nt", reason="no lock on Windows")
def test_a_stuck_hook_does_not_hold_up_a_verdict(run):
    with unbound._audit_log_lock():
        started = time.monotonic()
        unbound.append_to_audit_log({"event": {}})
        with unbound._audit_log_lock() as held:
            assert held is False  # so nothing is rewritten under the other hook
    assert time.monotonic() - started < 10 and len(unbound.load_existing_logs()) == 1


def test_unsent_turns_cannot_fill_the_log_without_limit(run):
    unbound.save_logs([_entry(f"child{i % 50}", "g") for i in range(3000)])
    unbound.cleanup_old_logs()
    assert len(unbound.load_existing_logs()) == unbound.AUDIT_LOG_HARD_LIMIT


@pytest.mark.parametrize("synced", [5, None, "2026-01-01T00:00:00+05:30"])
def test_a_policy_cache_with_a_damaged_date_is_stale(synced):
    assert unbound.is_cache_stale({"last_synced": synced}) is True


def test_a_held_command_with_a_broken_character_stays_held(monkeypatch, tmp_path):
    monkeypatch.setattr(unbound, "_APPROVAL_MARKER_FILE", tmp_path / "marker")
    unbound._set_approval_marker("a:Shell:\ud800", ["p"], "app")
    assert unbound._approval_retry_marker("a:Shell:\ud800")["policyIds"] == ["p"]


def test_a_policy_cache_with_bad_bytes_counts_as_none(monkeypatch, tmp_path):
    monkeypatch.setattr(unbound, "POLICY_CACHE_FILE", tmp_path / "cache")
    (tmp_path / "cache").write_bytes(b"\xff\xfe")
    assert unbound.load_policy_cache() is None


@pytest.mark.parametrize("grok,attempts", [(True, 1), (False, 3)])
def test_a_silent_gateway_holds_a_grok_turn_for_one_attempt(run, monkeypatch, grok, attempts):
    """Grok keeps the turn open until the stop hook exits; Cursor doesn't."""
    calls = []

    def hang(*a, **k):
        calls.append(1)
        raise unbound.subprocess.TimeoutExpired("curl", 10)
    monkeypatch.setattr(unbound.subprocess, "run", hang)
    monkeypatch.setattr(unbound.time, "sleep", lambda s: None)
    monkeypatch.setenv("GROK_HOOK_EVENT", "x") if grok else monkeypatch.delenv("GROK_HOOK_EVENT", raising=False)
    assert unbound.send_to_api({}, "key") is False and len(calls) == attempts


def test_a_blank_working_directory_means_the_workspace(monkeypatch):
    """Grok sends an empty cwd when the call names no folder."""
    seen = []
    monkeypatch.setattr(unbound, "_repo_for_paths", lambda paths, roots: seen.append(list(paths)) or (None, None, None))
    events = [{"event": {"hook_event_name": "beforeSubmitPrompt", "prompt": "x", "workspace_roots": ["/w"]}},
              {"event": {"hook_event_name": "afterShellExecution", "command": "git push", "cwd": "", "workspace_roots": ["/w"]}},
              {"event": {"hook_event_name": "postToolUse", "tool_name": "Delete", "tool_input": {"path": "a.txt"}, "cwd": "", "workspace_roots": ["/w"]}}]
    unbound.build_llm_exchange(events)
    assert seen.count(["/w"]) >= 2 and not any("" in paths for paths in seen)
