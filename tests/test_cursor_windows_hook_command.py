"""The Cursor user-level installer must register a hook command Windows can run."""

import json

from tests.conftest import tool_module


def _run_cursor_setup(tmp_path, monkeypatch, system):
    cursor_setup = tool_module("cursor", "setup")

    def fake_download(url, dest, gateway_url=None):
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.name == "hooks.json":
            dest.write_text(json.dumps({"hooks": {"preToolUse": [{"command": "./hooks/unbound.py"}]}}))
        else:
            dest.write_text("# hook")
        return True

    monkeypatch.setattr(cursor_setup.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cursor_setup, "download_file", fake_download)
    monkeypatch.setattr(cursor_setup.platform, "system", lambda: system)
    monkeypatch.setattr(cursor_setup.shutil, "which", lambda name: "C:\\Windows\\py.exe" if name == "py" else None)
    assert cursor_setup.setup_hooks()
    return json.loads((tmp_path / ".cursor" / "hooks.json").read_text())["hooks"]["preToolUse"][0]["command"]


def test_cursor_user_setup_runs_hook_through_py_on_windows(tmp_path, monkeypatch):
    script = tmp_path / ".cursor" / "hooks" / "unbound.py"
    assert _run_cursor_setup(tmp_path, monkeypatch, "Windows") == f'py -3 "{script}"'


def test_cursor_user_setup_keeps_hook_command_on_mac(tmp_path, monkeypatch):
    assert _run_cursor_setup(tmp_path, monkeypatch, "Darwin") == "./hooks/unbound.py"
