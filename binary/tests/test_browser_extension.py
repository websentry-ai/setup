"""The binary is the Chrome extension's native host, and setup/clear manage the extension through the
vendored installer (unbound-browser-extension/setup.py)."""

import json
import plistlib
import struct
import subprocess
import sys

import pytest

from conftest import ENTRY
from unbound_hook import clear_cmd, setup_cmd
from unbound_hook._loader import load_mdm_setup_module
from unbound_hook._resources import HOOK_BINARY

ORIGIN = "chrome-extension://dhmncefokekbnfblnlcdappkednipdlc/"


def _ask_host(home, stdin=None):
    message = json.dumps({"type": "get_key"}).encode()
    framed = struct.pack("=I", len(message)) + message if stdin is None else stdin
    proc = subprocess.run([sys.executable, str(ENTRY), ORIGIN], input=framed, capture_output=True,
                          env={"HOME": str(home), "PATH": "/usr/bin:/bin"}, timeout=30)
    return proc


def _reply(proc):
    (length,) = struct.unpack("=I", proc.stdout[:4])
    assert length == len(proc.stdout) - 4, "stdout must hold the framed reply and nothing else"
    return json.loads(proc.stdout[4:])


def test_started_by_chrome_the_binary_answers_as_the_native_host(sandbox_home):
    (sandbox_home / ".unbound").mkdir()
    (sandbox_home / ".unbound" / "config.json").write_text(json.dumps(
        {"device_token": "tok", "gateway_url": "https://gw.example"}))
    proc = _ask_host(sandbox_home)
    assert proc.returncode == 0
    assert _reply(proc) == {"ok": True, "api_key": "tok", "gateway_url": "https://gw.example"}


def test_the_host_reports_a_missing_config_in_its_reply(sandbox_home):
    proc = _ask_host(sandbox_home)
    assert proc.returncode == 0
    assert _reply(proc) == {"ok": False, "error": "config unreadable: FileNotFoundError"}


def test_the_host_prints_nothing_when_chrome_closes_the_pipe(sandbox_home):
    proc = _ask_host(sandbox_home, stdin=b"")
    assert (proc.returncode, proc.stdout) == (0, b"")


def test_the_flag_is_off_unless_asked_for():
    assert setup_cmd._parse_args(["--api-key", "k"])["include_browser_extension"] is False
    assert setup_cmd._parse_args(["--api-key", "k", "--include-browser-extension"])["include_browser_extension"] is True


def test_setup_makes_the_binary_the_host_and_restarts_chrome_only_on_a_change(browser_extension, capsys):
    assert setup_cmd._setup_browser_extension() == ("configured", None)
    manifest = json.loads(browser_extension.manifest.read_text())
    assert manifest["path"] == str(HOOK_BINARY)
    assert manifest["allowed_origins"] == [ORIGIN]
    assert not (browser_extension.root / "host" / "unbound_host.py").exists()
    policy = plistlib.loads(browser_extension.module.MAC_POLICY.read_bytes())
    assert policy["ExtensionInstallForcelist"] == [browser_extension.module.FORCELIST_ENTRY]
    assert capsys.readouterr().out == "\u2705 Unbound extension installed\n"
    assert setup_cmd._setup_browser_extension() == ("configured", None)
    assert browser_extension.restarts == [1]


def test_setup_refuses_a_binary_users_can_write(browser_extension, monkeypatch):
    monkeypatch.setattr(browser_extension.module, "_admin_owned", lambda path, system: path != str(HOOK_BINARY))
    with pytest.raises(OSError):
        setup_cmd._setup_browser_extension()
    assert not browser_extension.manifest.exists()
    assert not browser_extension.module.MAC_POLICY.exists()


def _clear(monkeypatch):
    m0 = load_mdm_setup_module("claude-code")
    monkeypatch.setattr(m0, "check_admin_privileges", lambda: True)
    monkeypatch.setattr(m0, "_remove_env_var_for_all_users", lambda name: True)
    monkeypatch.setattr(clear_cmd, "CLEAR_TOOLS", ())
    monkeypatch.setattr(clear_cmd.migration, "run_sweep", lambda: ("ok", None))
    return clear_cmd.run([])


def test_clear_removes_the_extension_and_its_host(browser_extension, monkeypatch):
    setup_cmd._setup_browser_extension()
    assert _clear(monkeypatch) == 0
    assert not browser_extension.manifest.exists()
    assert not browser_extension.module.MAC_POLICY.exists()


def test_clear_on_a_device_without_the_extension_still_succeeds(browser_extension, monkeypatch, capsys):
    assert _clear(monkeypatch) == 0
    assert "extension" not in capsys.readouterr().out


def test_a_failed_extension_clear_fails_the_clear(browser_extension, monkeypatch, capsys):
    monkeypatch.setattr(browser_extension.module, "clear_setup", lambda: False)
    assert _clear(monkeypatch) == 1
    assert "browser-extension" in capsys.readouterr().err
