"""OpenClaw setup runs npm from an absolute PATH folder, never from the current folder."""

import os
import stat

import pytest

from tests.conftest import tool_module


def _plant_npm(folder):
    folder.mkdir(parents=True, exist_ok=True)
    npm = folder / "npm"
    npm.write_text("#!/bin/sh\n")
    npm.chmod(npm.stat().st_mode | stat.S_IEXEC)
    return str(npm)


def test_npm_on_path_is_used(tmp_path, monkeypatch):
    setup = tool_module("openclaw", "setup")
    npm = _plant_npm(tmp_path / "node")
    monkeypatch.setenv("PATH", str(tmp_path / "node"))
    assert setup._npm() == npm


def test_npm_in_the_current_folder_is_never_used(tmp_path, monkeypatch):
    setup = tool_module("openclaw", "setup")
    _plant_npm(tmp_path / "repo")
    real = _plant_npm(tmp_path / "node")
    monkeypatch.chdir(tmp_path / "repo")
    monkeypatch.setenv("PATH", os.pathsep.join([".", str(tmp_path / "repo"), "relative", str(tmp_path / "node")]))
    assert setup._npm() == real


def test_no_safe_npm_raises_file_not_found(tmp_path, monkeypatch):
    setup = tool_module("openclaw", "setup")
    _plant_npm(tmp_path / "repo")
    monkeypatch.chdir(tmp_path / "repo")
    monkeypatch.setenv("PATH", os.pathsep.join(["", ".", str(tmp_path / "repo")]))
    with pytest.raises(FileNotFoundError):
        setup._npm()
