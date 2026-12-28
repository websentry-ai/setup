"""The discovery key is retired, but orgs that set one up long ago still have it
in MDM policies and crons. Every form of it must parse and be ignored — and it
must never reach the per-tool MDM scripts, which reject unknown arguments."""

import os
import subprocess
from types import SimpleNamespace

import pytest

from tests.conftest import REPO, load_module

onboard = load_module("mdm/onboard.py")


@pytest.fixture(autouse=True)
def _no_pi_on_this_machine(monkeypatch):
    # The Pi step is covered in test_mdm_onboard_pi.py; these must not depend on
    # whether the machine running them has pi.
    monkeypatch.setattr(onboard, "pi_detected", lambda: False)


@pytest.mark.parametrize("argv", [
    ["--api-key", "K", "--discovery-key", "STALE"],
    ["--api-key", "K", "--discovery-key"],
    ["--discovery-key", "--api-key", "K"],
    ["--discovery-key", "STALE", "--api-key", "K", "--backfill"],
])
def test_discovery_key_is_consumed_and_never_forwarded(argv):
    api_key, discovery_key, mdm_args, _backend, _clear, _skip = onboard.parse_args(argv)
    assert api_key == "K"
    assert discovery_key is not None
    assert "--discovery-key" not in mdm_args
    assert "STALE" not in mdm_args


def test_clear_still_works_with_a_stale_discovery_key():
    _api, discovery_key, mdm_args, _backend, is_clear, _skip = onboard.parse_args(
        ["--clear", "--discovery-key", "STALE"])
    assert is_clear
    assert discovery_key == "STALE"
    assert mdm_args == ["--clear", "--initiated-by", "mdm"]


def test_every_tool_s_clear_is_marked_as_the_mdm_s(monkeypatch):
    """Each installer reports an unattended root clear with this flag as an admin removal."""
    calls = {}
    monkeypatch.setattr(onboard, "check_admin_privileges", lambda: True)
    monkeypatch.setattr(onboard, "run_tool", lambda name, url, args, env=None: calls.setdefault(name, args) or True)
    monkeypatch.setattr(onboard.platform, "system", lambda: "Linux")
    monkeypatch.setattr(onboard.sys, "argv", ["onboard.py", "--clear"])
    assert onboard.main() == 0
    assert calls.pop(onboard.BROWSER_EXTENSION[0]) == ["--clear"]  # it is not an MDM tool script
    assert len(calls) == len(onboard.TOOLS) + 1  # pi's clear always runs
    assert all(args == ["--clear", "--initiated-by", "mdm"] for args in calls.values()), calls


@pytest.mark.parametrize("argv, handed, key, backend", [
    (["--clear", "--api-key", "MDM-KEY"], {}, "MDM-KEY", None),
    (["--clear", "--api-key", "MDM-KEY", "--backend-url", "https://tenant.example"], {}, "MDM-KEY",
     "https://tenant.example"),
    # onboard.ps1 hands the key over in env and the backend on argv
    (["--clear", "--backend-url", "https://tenant.example"], {"UNBOUND_MDM_KEY": "MDM-KEY"}, "MDM-KEY",
     "https://tenant.example"),
    (["--clear"], {}, None, None),
])
def test_each_clear_gets_the_admin_key_in_env_never_argv(monkeypatch, argv, handed, key, backend):
    seen = {}
    for name, value in handed.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(onboard, "check_admin_privileges", lambda: True)
    monkeypatch.setattr(onboard, "run_tool", lambda name, url, args, env=None: seen.setdefault(name, (
        [a for a in args if a not in ("--backend-url", "https://tenant.example")],
        (env or {}).get("UNBOUND_MDM_KEY"), (env or {}).get("UNBOUND_MDM_BACKEND_URL"),
        os.environ.get("UNBOUND_MDM_KEY"))) or True)
    monkeypatch.setattr(onboard.platform, "system", lambda: "Linux")
    monkeypatch.setattr(onboard.sys, "argv", ["onboard.py"] + argv)
    assert onboard.main() == 0
    # The extension's clear reports nothing to the backend, so it gets no admin key.
    assert seen.pop(onboard.BROWSER_EXTENSION[0]) == (["--clear"], None, None, None)
    assert len(seen) == len(onboard.TOOLS) + 1
    # (argv, the key and backend in the child's env, the key left in onboard's own env for other children)
    assert all(v == (["--clear", "--initiated-by", "mdm"], key, backend, None) for v in seen.values()), seen


def test_setup_gets_no_admin_key_in_env(monkeypatch):
    seen = {}
    monkeypatch.setattr(onboard, "check_admin_privileges", lambda: True)
    monkeypatch.setattr(onboard, "run_tool", lambda name, url, args, env=None: seen.setdefault(name, env) or True)
    monkeypatch.setattr(onboard, "fetch_device_owner_key", lambda key, url: None)
    monkeypatch.setattr(onboard.sys, "argv", ["onboard.py", "--api-key", "MDM-KEY"])
    # The installer writes UNBOUND_API_KEY as every user's device token, so the admin key must never reach it.
    monkeypatch.setenv("UNBOUND_API_KEY", "MDM-KEY")
    assert onboard.main() == 0
    ext_env = seen.pop(onboard.BROWSER_EXTENSION[0])
    assert "UNBOUND_API_KEY" not in ext_env and "UNBOUND_MDM_KEY" not in ext_env
    assert set(seen.values()) == {None}


@pytest.mark.parametrize("argv, expected", [
    (["--clear", "--initiated-by", "mdm"], ["--clear", "--initiated-by", "mdm"]),  # onboard.ps1 passes it
    (["--clear", "--initiated-by", "user"], ["--clear", "--initiated-by", "user"]),
    (["--api-key", "K"], ["--api-key", "K"]),  # only a clear is a removal
])
def test_the_flag_is_added_once_and_only_to_a_clear(argv, expected):
    assert onboard.parse_args(argv)[2] == expected


def test_api_key_and_backend_url_still_pass_through():
    api_key, discovery_key, mdm_args, backend, _clear, skip = onboard.parse_args(
        ["--api-key", "K", "--backend-url", "https://b", "--skip-managed-settings"])
    assert (api_key, backend, skip, discovery_key) == ("K", "https://b", True, None)
    assert mdm_args == ["--api-key", "K", "--backend-url", "https://b"]


def test_device_identity_matches_the_per_tool_mdm_scripts():
    """Steps 1-5 enroll the device under the per-tool scripts' identifier; step 6
    must resolve the same one or the backend mints a second owner for one machine."""
    per_tool = load_module("claude-code/hooks/mdm/setup.py")
    assert onboard.get_device_identifier() == per_tool.get_device_identifier()


@pytest.mark.parametrize("nscurl_says, clients", [
    (b'HTTP/1.1 200 OK\r\n\r\n{"api_key": "OWNER-KEY"}', ["nscurl"]),
    (b"HTTP/1.1 403 Forbidden\r\n\r\n", ["nscurl", "curl"]), (b"", ["nscurl", "curl"]), (None, ["curl"])])
def test_the_owner_key_lookup_tries_nscurl_first(monkeypatch, nscurl_says, clients):
    """With the sender of the real Claude Code installer; None is that installer failing to download."""
    ran = []

    def fetch_script(url):
        assert url.startswith(onboard._RAW_SETUP) and nscurl_says is not None
        return (REPO / url[len(onboard._RAW_SETUP) + 1:]).read_bytes()

    def run(cmd, **kwargs):
        ran.append(os.path.basename(cmd[0]))
        assert "ADMIN-KEY" not in " ".join(cmd)
        if ran[-1] == "nscurl":
            return subprocess.CompletedProcess(cmd, 0, nscurl_says, b"")
        return subprocess.CompletedProcess(cmd, 0, '{"api_key": "OWNER-KEY"}\n200', "")

    monkeypatch.setenv("_UNBOUND_SETUP_NSCURL", "1")
    monkeypatch.setattr(onboard, "fetch_script", fetch_script)
    monkeypatch.setattr(onboard, "get_device_identifier", lambda: "SERIAL")
    monkeypatch.setattr(onboard.sys, "platform", "darwin")
    monkeypatch.setattr(onboard.os, "uname", lambda: SimpleNamespace(release="25.0.0"), raising=False)
    monkeypatch.setattr(onboard.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(onboard.subprocess, "run", run)
    assert onboard.fetch_device_owner_key("ADMIN-KEY", "https://b") == "OWNER-KEY"
    assert ran == clients


@pytest.mark.parametrize("platform, release", [("linux", "6.1.0"), ("win32", ""), ("darwin", "24.6.0")])
def test_the_owner_key_lookup_downloads_no_sender_where_there_is_no_nscurl(monkeypatch, platform, release):
    monkeypatch.setattr(onboard, "fetch_script", lambda url: pytest.fail("downloaded"))
    monkeypatch.setattr(onboard.sys, "platform", platform)
    monkeypatch.setattr(onboard.os, "uname", lambda: SimpleNamespace(release=release), raising=False)
    assert onboard._nscurl_answer("https://b/", "ADMIN-KEY") is None


def test_unresolvable_owner_skips_discovery_without_failing_the_enrollment(monkeypatch, capsys):
    """Five clean tool installs must not be reported as a failed enrollment just
    because the owner key could not be resolved. `unbound-hook setup` returns
    ("skipped", ...) here; this path has to agree."""
    monkeypatch.setattr(onboard, "check_admin_privileges", lambda: True)
    monkeypatch.setattr(onboard, "run_tool", lambda name, url, args, env=None: True)
    monkeypatch.setattr(onboard, "fetch_device_owner_key", lambda key, url: None)
    monkeypatch.setattr(onboard, "run_discovery", lambda *a: pytest.fail("no key, no scan"))
    monkeypatch.setattr(onboard.sys, "argv", ["onboard.py", "--api-key", "K"])

    assert onboard.main() == 0
    out = capsys.readouterr().out
    assert "Discovery (skipped)" in out
    assert "MDM onboarding complete" in out


def test_a_scan_that_actually_fails_is_still_a_failure(monkeypatch, capsys):
    monkeypatch.setattr(onboard, "check_admin_privileges", lambda: True)
    monkeypatch.setattr(onboard, "run_tool", lambda name, url, args, env=None: True)
    monkeypatch.setattr(onboard, "fetch_device_owner_key", lambda key, url: "owner-key")
    monkeypatch.setattr(onboard, "run_discovery", lambda *a: False)
    monkeypatch.setattr(onboard.sys, "argv", ["onboard.py", "--api-key", "K"])

    assert onboard.main() == 1
    assert "failure(s): Discovery" in capsys.readouterr().out


def test_a_tool_that_does_not_declare_backfill_never_receives_the_flag():
    """The flag was declared per tool and then never consulted, so --backfill reached
    every installer including the ones that reject it."""
    asked = ["--api-key", "K", "--backfill"]
    assert onboard.tool_arguments(asked, True, False, False) == asked
    assert onboard.tool_arguments(asked, False, False, False) == ["--api-key", "K"]


def test_the_tool_table_declares_backfill_only_where_a_store_exists():
    supports = {name: flag for name, _url, flag, _skip in onboard.TOOLS}
    assert supports["GitHub Copilot"] is True
    assert supports["Claude Code"] is True
    assert supports["Codex"] is True
    # No historical transcript store to walk.
    assert supports["Cursor"] is False
    assert supports["Augment"] is False
    assert supports["Antigravity"] is False


def test_skip_cowork_passes_through_to_every_tool():
    """Claude Code's installer reads it; the others skip a flag they do not know."""
    _, _, mdm_args, _, _, _ = onboard.parse_args(["--api-key", "K", "--skip-cowork"])
    assert "--skip-cowork" in mdm_args
    assert onboard.tool_arguments(mdm_args, True, True, False) == mdm_args
    assert onboard.tool_arguments(mdm_args, False, False, False) == mdm_args


def _run_with_extension(monkeypatch, argv, extension_ok=True):
    calls = {}
    name, url = onboard.BROWSER_EXTENSION
    monkeypatch.setenv("UNBOUND_API_KEY", "AMBIENT")
    monkeypatch.setattr(onboard, "check_admin_privileges", lambda: True)
    monkeypatch.setattr(onboard, "run_tool", lambda tool, tool_url, args, env=None: (
        calls.setdefault(tool, (tool_url, args, env)) and (tool != name or extension_ok)))
    monkeypatch.setattr(onboard, "fetch_device_owner_key", lambda key, backend: None)
    monkeypatch.setattr(onboard.platform, "system", lambda: "Linux")
    monkeypatch.setattr(onboard.sys, "argv", ["onboard.py"] + argv)
    return onboard.main(), calls, name, url


@pytest.mark.parametrize("argv, extension_args", [
    (["--api-key", "MDM-KEY"], []),
    (["--api-key", "MDM-KEY", "--backfill"], []),
    # The old flag is ignored: it changes nothing, and it reaches no installer.
    (["--api-key", "MDM-KEY", "--include-browser-extension"], []),
    (["--include-browser-extension", "--api-key", "MDM-KEY", "--backfill"], []),
    (["--clear", "--include-browser-extension"], ["--clear"]),
    (["--clear"], ["--clear"]),
    (["--clear", "--api-key", "MDM-KEY"], ["--clear"]),
])
def test_every_run_runs_the_extension_installer_with_no_key(monkeypatch, argv, extension_args):
    code, calls, name, url = _run_with_extension(monkeypatch, argv)
    assert code == 0
    ext_url, ext_args, ext_env = calls.pop(name)
    # The installer writes any key it is given as every user's device token.
    assert (ext_url, ext_args) == (url, extension_args)
    assert "UNBOUND_API_KEY" not in ext_env and "UNBOUND_MDM_KEY" not in ext_env
    assert all("--include-browser-extension" not in args for _url, args, _env in calls.values()), calls


def test_an_install_lists_the_extension_step_in_its_summary(monkeypatch, capsys):
    code, _calls, name, _url = _run_with_extension(monkeypatch, ["--api-key", "MDM-KEY"])
    assert code == 0
    assert name in capsys.readouterr().out.splitlines()[-1]


def test_a_failed_extension_step_fails_the_run(monkeypatch, capsys):
    code, _calls, name, _url = _run_with_extension(
        monkeypatch, ["--api-key", "K"], extension_ok=False)
    assert code == 1
    assert f"failure(s): {name}" in capsys.readouterr().out


def test_skip_managed_settings_is_still_appended_only_where_declared():
    """Same builder now decides both flags, so the other one has to keep working."""
    base = ["--api-key", "K"]
    assert onboard.tool_arguments(base, False, True, True) == base + ["--skip-managed-settings"]
    assert onboard.tool_arguments(base, False, False, True) == base
    assert onboard.tool_arguments(base, False, True, False) == base


def _step_timeouts(monkeypatch, argv):
    """Run onboard.main() with downloads and children faked; return each tool
    step's subprocess timeout, keyed by the temp dir's tool slug."""
    timeouts = {}

    class _Done:
        returncode = 0

    def _fake_run(cmd, *args, timeout=None, **kwargs):
        if cmd and cmd[0] == onboard.sys.executable:
            slug = os.path.basename(os.path.dirname(cmd[2]))[len("unbound-mdm-"):].rsplit("-", 1)[0]
            timeouts[slug] = timeout
        return _Done()

    monkeypatch.setattr(onboard, "check_admin_privileges", lambda: True)
    monkeypatch.setattr(onboard, "fetch_script", lambda url: b"")
    monkeypatch.setattr(onboard.subprocess, "run", _fake_run)
    monkeypatch.setattr(onboard, "fetch_device_owner_key", lambda key, url: None)
    monkeypatch.setattr(onboard.sys, "argv", ["onboard.py"] + argv)
    assert onboard.main() == 0
    return timeouts


def test_backfill_steps_get_the_longer_timeout_only_with_backfill(monkeypatch):
    """A backfilling tool soft-stops at 10 min and hard-kills its backfill at 11; the
    watchdog must sit beyond both, and only for the tools that actually backfill."""
    with_backfill = _step_timeouts(monkeypatch, ["--api-key", "K", "--backfill"])
    assert with_backfill == {
        "claude-code": 720, "cursor": 600, "codex": 720, "github-copilot": 720, "augment": 600,
        "antigravity": 600, "browser-extension": 600,
    }
    without = _step_timeouts(monkeypatch, ["--api-key", "K"])
    assert set(without.values()) == {600}
