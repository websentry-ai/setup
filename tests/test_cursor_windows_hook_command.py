"""The Cursor user-level installer must register a hook command Windows can run."""

import json

from tests.conftest import tool_module


HOOKS_JSON = json.dumps({"hooks": {"preToolUse": [{"command": "./hooks/unbound.py"}]}})


def _setup(tmp_path, monkeypatch, system, hooks_text=HOOKS_JSON):
    """(setup_hooks result, cursor setup module) with downloads and the platform faked."""
    cursor_setup = tool_module("cursor", "setup")

    def fake_download(url, dest, gateway_url=None):
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.name == "hooks.json":
            dest.write_text(hooks_text)
        else:
            dest.write_text("# hook")
        return True

    monkeypatch.setattr(cursor_setup.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cursor_setup, "download_file", fake_download)
    monkeypatch.setattr(cursor_setup.platform, "system", lambda: system)
    monkeypatch.setattr(cursor_setup.shutil, "which", lambda name: "C:\\Windows\\py.exe" if name == "py" else None)
    return cursor_setup.setup_hooks()


def _run_cursor_setup(tmp_path, monkeypatch, system):
    assert _setup(tmp_path, monkeypatch, system)
    return json.loads((tmp_path / ".cursor" / "hooks.json").read_text())["hooks"]["preToolUse"][0]["command"]


def test_cursor_user_setup_runs_hook_through_py_on_windows(tmp_path, monkeypatch):
    script = tmp_path / ".cursor" / "hooks" / "unbound.py"
    assert _run_cursor_setup(tmp_path, monkeypatch, "Windows") == f'py -3 "{script}"'


def test_cursor_user_setup_keeps_hook_command_on_mac(tmp_path, monkeypatch):
    assert _run_cursor_setup(tmp_path, monkeypatch, "Darwin") == "./hooks/unbound.py"


def test_cursor_user_setup_fails_on_windows_when_hooks_json_is_unreadable(tmp_path, monkeypatch):
    assert _setup(tmp_path, monkeypatch, "Windows", hooks_text="{not json") is False
