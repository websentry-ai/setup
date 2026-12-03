"""OpenClaw setup runs npm from PATH, never a copy sitting in the current folder."""

import os

from tests.conftest import tool_module


def test_npm_on_path_is_used(tmp_path, monkeypatch):
    setup = tool_module("openclaw", "setup")
    npm = str(tmp_path / "node" / "npm.cmd")
    monkeypatch.setattr(setup.shutil, "which", lambda name: npm)
    assert setup._find_npm() == npm


def test_npm_in_the_current_folder_is_ignored(tmp_path, monkeypatch):
    setup = tool_module("openclaw", "setup")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(setup.shutil, "which", lambda name: os.path.join(".", "npm.CMD"))
    assert setup._find_npm() == "npm"


def test_missing_npm_falls_back_to_the_bare_name(monkeypatch):
    setup = tool_module("openclaw", "setup")
    monkeypatch.setattr(setup.shutil, "which", lambda name: None)
    assert setup._find_npm() == "npm"
