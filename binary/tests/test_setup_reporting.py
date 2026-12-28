"""WEB-6392: what `unbound-hook setup` tells the backend about its own run.

Driven end to end through setup_cmd.run against a real HTTP server on 127.0.0.1,
so the curl requests are the ones a Mac sends. The vendored modules' root-only
primitives are stubbed by the `env` fixture, as in test_setup_migration.
"""

import json
import os
import stat
import re
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from unbound_hook import __version__, setup_cmd
from test_setup_migration import env  # noqa: F401  (the shared sandbox fixture)

REAL_POST_JSON = setup_cmd._post_json
ISO_Z = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


class _Recorder(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"))
        except ValueError:
            body = raw
        self.server.requests.append({"path": self.path, "headers": dict(self.headers), "body": body})
        status, answer = self.server.answer(self.path)
        data = json.dumps(answer).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


@pytest.fixture
def backend(monkeypatch):
    """A local stand-in for both the backend and the gateway. The env fixture keeps
    setup off the network; these tests let it talk to this server only."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Recorder)
    server.requests = []
    server.answer = lambda path: (200, {"status": "ok", "success": True, "accepted": 1})
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(setup_cmd, "_post_json", REAL_POST_JSON)
    server.url = "http://127.0.0.1:%d" % server.server_address[1]
    yield server
    server.shutdown()
    server.server_close()


def _run(backend, *extra):
    return setup_cmd.run(["--api-key", "admin-key", "--backend-url", backend.url,
                          "--gateway-url", backend.url, *extra])


def _run_reports(backend):
    return [r for r in backend.requests if r["path"] == "/api/v1/automations/mdm/install-report/"]


def test_curl_may_repeat_a_run_report_but_never_hook_errors(monkeypatch):
    once = []
    sender = SimpleNamespace(_nscurl_first=lambda *args: once.append(args[-1]) or ((200, b"{}"), 0))
    monkeypatch.setattr(setup_cmd, "load_mdm_setup_module", lambda tool: sender)
    opts = {"backend_url": "https://backend.example", "api_key": "key", "skip_managed_settings": False}
    setup_cmd._send_run_report(opts, "serial", "start", dict)
    setup_cmd._post_hook_errors("https://gateway.example/v1/hooks/errors", "key", "claude-code", "sha", [{"message": "m"}])
    assert once == [False, True]


# --- Step 2: start and end reports -------------------------------------------

def test_setup_reports_its_start_first_and_its_end_last(env, backend):
    assert _run(backend) == 0
    reports = _run_reports(backend)
    assert [r["body"]["phase"] for r in reports] == ["start", "end"]
    assert backend.requests[0] is reports[0] and backend.requests[-1] is reports[-1]

    start, end = reports[0]["body"], reports[1]["body"]
    assert start["serial_number"] == end["serial_number"] == "TESTSERIAL1"
    assert start["install_mode"] == end["install_mode"] == "binary"
    assert start["runtime_version"] == __version__
    assert isinstance(start["os_version"], str) and start["os_version"]
    assert ISO_Z.match(start["timestamps"]["started_at"])
    assert ISO_Z.match(end["timestamps"]["completed_at"])
    assert end["user_homes"] == {"configured": 1, "skipped": 0}
    assert isinstance(end["preflight_warnings"], list)
    # A run report never carries a tool list: the backend would read it as a full snapshot.
    assert "components" not in start and "components" not in end
    # The same credentials onboard.sh's exit report uses: the MDM admin key.
    assert all(r["headers"]["X-API-KEY"] == "admin-key" for r in reports)


def test_antigravity_counts_the_homes_it_configured(env, backend, monkeypatch):
    """Antigravity's config writes are tallied like every other tool's: alone it counts its home configured,
    and a failed write there counts the home skipped."""
    _run(backend, "--tools", "antigravity")
    assert _run_reports(backend)[-1]["body"]["user_homes"] == {"configured": 1, "skipped": 0}
    backend.requests.clear()
    monkeypatch.setattr(env["modules"]["antigravity"], "write_unbound_config_for_user", lambda *a, **k: False)
    _run(backend)
    assert _run_reports(backend)[-1]["body"]["user_homes"] == {"configured": 0, "skipped": 1}


def test_a_run_without_managed_settings_reports_that_mode(env, backend):
    assert _run(backend, "--skip-managed-settings") == 0
    assert {r["body"]["install_mode"] for r in _run_reports(backend)} == {"binary-skip"}


def test_a_home_whose_config_write_failed_counts_as_skipped(env, backend, monkeypatch):
    monkeypatch.setattr(env["modules"]["cursor"], "write_unbound_config_for_user", lambda *a, **k: False)
    assert _run(backend) == 1  # cursor defers, as before
    end = _run_reports(backend)[-1]["body"]
    assert end["user_homes"] == {"configured": 0, "skipped": 1}


def test_a_missing_hook_binary_is_a_preflight_warning(env, backend, monkeypatch, tmp_path):
    monkeypatch.setattr(setup_cmd, "HOOK_BINARY", tmp_path / "gone" / "unbound-hook")
    assert _run(backend) == 0
    warnings = _run_reports(backend)[-1]["body"]["preflight_warnings"]
    assert warnings == [f"hook binary not found at {tmp_path / 'gone' / 'unbound-hook'}"]


def test_an_installed_hook_binary_leaves_no_preflight_warning(env, backend, monkeypatch, tmp_path):
    binary = tmp_path / "unbound-hook"
    binary.write_text("#!/bin/sh\n")
    monkeypatch.setattr(setup_cmd, "HOOK_BINARY", binary)
    assert _run(backend) == 0
    assert _run_reports(backend)[-1]["body"]["preflight_warnings"] == []


def test_a_device_without_a_serial_sends_no_run_report(env, backend, monkeypatch):
    for m in env["modules"].values():
        monkeypatch.setattr(m, "get_device_identifier", lambda: None)
    _run(backend)
    assert _run_reports(backend) == []


def test_an_unreachable_backend_changes_nothing_about_the_run(env, backend, capsys):
    rc = setup_cmd.run(["--api-key", "admin-key", "--backend-url", "http://127.0.0.1:9",
                        "--gateway-url", "http://127.0.0.1:9"])
    assert rc == 0
    assert (env["tmp"] / "managed-claude" / "managed-settings.json").exists()
    out = capsys.readouterr().out
    assert "[report] install-report start not sent" in out
    assert "[report] install-report end not sent" in out


def test_a_backend_error_changes_nothing_about_the_run(env, backend, capsys):
    backend.answer = lambda path: (500, {"error": "boom"})
    assert _run(backend) == 0
    assert [r["body"]["phase"] for r in _run_reports(backend)] == ["start", "end"]
    assert "[report] install-report end not sent: HTTP 500" in capsys.readouterr().out


# --- Step 3: every tool's outcome, every run -----------------------------------

# One footprint per tool that proves it is installed, under the patched machine root.
FOOTPRINTS = {
    "claude-code": "opt/homebrew/bin/claude",
    "cursor": "Applications/Cursor.app",
    "codex": "usr/local/bin/codex",
    "copilot": "Applications/Visual Studio Code.app",
    "augment": "opt/homebrew/bin/auggie",
    "antigravity": "Applications/Antigravity.app",
}
TOOL_TYPES = {"claude-code": "claude-code", "cursor": "cursor", "codex": "codex",
              "copilot": "copilot", "augment": "augment_code", "antigravity": "antigravity"}
NAMES = {"claude-code": "Claude Code", "cursor": "Cursor", "codex": "Codex",
         "copilot": "GitHub Copilot", "augment": "Augment", "antigravity": "Antigravity"}


def _install(root, relpath):
    path = root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.mkdir() if relpath.endswith(".app") else path.write_text("")


@pytest.fixture
def machine(env, tmp_path, monkeypatch):
    root = tmp_path / "machine"
    root.mkdir()
    monkeypatch.setattr(setup_cmd, "_MACHINE_ROOT", root)
    return root


def _reports(env, tool):
    return [k for a, k in env["notified"] if a[1] == TOOL_TYPES[tool]]


def test_a_tool_whose_setup_raises_after_its_key_reports_deferred(env, machine, monkeypatch):
    """Otherwise the backend keeps the last run's 'configured' for a tool whose setup just failed."""
    def boom(m):
        raise RuntimeError("disk full")
    monkeypatch.setattr(setup_cmd, "_write_cursor_enterprise_hooks", boom)
    setup_cmd.run(["--api-key", "admin-key"])
    [cursor] = _reports(env, "cursor")
    assert (cursor["status"], cursor["reason"]) == ("deferred", "error: disk full")


def test_every_installed_tool_reports_configured_and_where_it_wrote(env, machine):
    for relpath in FOOTPRINTS.values():
        _install(machine, relpath)
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    written = {
        "claude-code": str(env["tmp"] / "managed-claude" / "managed-settings.json"),
        "cursor": str(env["tmp"] / "enterprise-cursor" / "hooks.json"),
        "codex": str(env["tmp"] / "managed-codex" / "hooks.json"),
        "copilot": "~/.copilot/hooks/unbound.json",
        "augment": str(env["tmp"] / "managed-augment" / "settings.json"),
        "antigravity": "~/.gemini/config/hooks.json",
    }
    for tool in FOOTPRINTS:
        [report] = _reports(env, tool)
        assert (report["status"], report["reason"], report["written_to"]) == ("configured", None, written[tool])


@pytest.mark.parametrize("tool", sorted(FOOTPRINTS))
def test_a_tool_that_is_not_installed_is_reported_skipped_and_still_written(env, machine, tool):
    for other, relpath in FOOTPRINTS.items():
        if other != tool:
            _install(machine, relpath)
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    [report] = _reports(env, tool)
    assert (report["status"], report["reason"]) == ("skipped", f"{NAMES[tool]} is not installed")
    # Reporting only: the config is written all the same, so the hook works once the tool arrives.
    assert report["written_to"]
    assert all(_reports(env, other)[0]["status"] == "configured" for other in FOOTPRINTS if other != tool)


@pytest.mark.parametrize("tool,relpath", [
    ("claude-code", "HOME/.local/bin/claude"), ("claude-code", "HOME/.claude.json"),
    ("claude-code", "HOME/.nvm/versions/node/v22.1.0/bin/claude"), ("claude-code", "Applications/Claude.app"),
    ("cursor", "HOME/Applications/Cursor.app"), ("cursor", "HOME/.local/bin/cursor-agent"),
    ("cursor", "Applications/Grok Build.app"), ("cursor", "HOME/Applications/Grok Build.app"),
    ("codex", "opt/homebrew/bin/codex"), ("codex", "HOME/.codex/auth.json"), ("codex", "Applications/Codex.app"),
    ("copilot", "usr/local/bin/copilot"), ("copilot", "HOME/.bun/bin/copilot"),
    ("copilot", "Applications/Visual Studio Code - Insiders.app"),
    ("augment", "usr/local/bin/auggie"), ("augment", "HOME/.local/bin/auggie"),
])
def test_each_install_location_counts_as_installed(env, machine, tool, relpath):
    if relpath.startswith("HOME/"):
        _install(env["home"], relpath[len("HOME/"):])
    else:
        _install(machine, relpath)
    setup_cmd.run(["--api-key", "admin-key"])
    assert _reports(env, tool)[0]["status"] == "configured"


def test_our_own_files_do_not_count_as_the_tool_being_installed(env, machine):
    # A re-run finds the files the first run wrote; none of them is the tool.
    setup_cmd.run(["--api-key", "admin-key"])
    env["notified"].clear()
    setup_cmd.run(["--api-key", "admin-key"])
    assert {k["status"] for _, k in env["notified"]} == {"skipped"}


def test_a_failed_write_is_reported_deferred_with_the_printed_reason(env, machine, monkeypatch):
    _install(machine, FOOTPRINTS["cursor"])
    monkeypatch.setattr(setup_cmd, "_write_cursor_enterprise_hooks", lambda m: (False, False))
    assert setup_cmd.run(["--api-key", "admin-key"]) == 1
    [report] = _reports(env, "cursor")
    assert (report["status"], report["reason"]) == ("deferred", "enterprise hooks.json write failed")


def test_a_deferred_tool_is_reported_even_when_it_is_not_installed(env, machine, monkeypatch):
    monkeypatch.setattr(setup_cmd, "_write_codex_system_hooks", lambda m: False)
    assert setup_cmd.run(["--api-key", "admin-key"]) == 1
    [report] = _reports(env, "codex")
    assert (report["status"], report["reason"]) == ("deferred", "codex system hooks.json write failed")


def test_a_skipped_scan_is_reported_skipped_not_configured(env, machine, capsys):
    env["tmp"].joinpath("unbound-discovery").write_text(
        "#!/bin/sh\necho 'Scan skipped: another scan is running'\nexit 0\n")
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    out = capsys.readouterr().out
    assert "  discovery    skipped (another scan is running)" in out
    # The scan's own output still reaches the MDM log.
    assert "Scan skipped: another scan is running" in out.split("[discovery] coding-tool scan")[1]


def test_a_completed_scan_is_still_configured(env, machine, capsys):
    env["tmp"].joinpath("unbound-discovery").write_text("#!/bin/sh\necho 'Scan complete'\nexit 0\n")
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    assert "  discovery    configured" in capsys.readouterr().out


@pytest.mark.parametrize("tool", sorted(TOOL_TYPES))
def test_the_notifier_sends_status_reason_and_where_it_wrote(tool, monkeypatch):
    from unbound_hook._loader import load_mdm_setup_module
    m = load_mdm_setup_module(tool)
    sent = []
    monkeypatch.setattr(m.subprocess, "run", lambda cmd, **kw: sent.append(json.loads(kw["input"])))
    m.notify_setup_complete("k", TOOL_TYPES[tool], backend_url="https://b", status="skipped",
                            reason="r" * 600, written_to="/p" * 300)
    m.notify_setup_complete("k", TOOL_TYPES[tool], backend_url="https://b")
    skipped, plain = sent
    assert (skipped["status"], skipped["reason"], skipped["written_to"]) == ("skipped", "r" * 500, ("/p" * 300)[:500])
    # An old-style call sends the body it always did: a missing status means configured.
    assert not {"status", "reason", "written_to"} & set(plain)


# --- Step 7: forward hook errors stuck in error.log ------------------------------

ERROR_LOGS = {"claude-code": ".claude/hooks/error.log", "cursor": ".cursor/hooks/error.log",
              "codex": ".codex/hooks/error.log", "copilot": ".copilot/hooks/error.log",
              "augment": ".augment/hooks/error.log"}
STATE = ".error_log_forwarded"


def _log(home, tool, lines, key="per-device-key"):
    """An error.log for the tool, and (unless key is None) the device key a previous run left in the
    home's config, which is what the hooks, and so forwarding, report with."""
    path = home / ERROR_LOGS[tool]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(line + "\n" for line in lines))
    config = home / ".unbound" / "config.json"
    if key is not None and not config.exists():
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"api_key": key, "device_token": key}))
    return path


# Entries are stamped an hour before the test run, so the seven-day limit never ages them out.
BASE = datetime.now(timezone.utc).replace(microsecond=123) - timedelta(hours=1)


def _utc(n, days_ago=0):
    return (BASE + timedelta(seconds=n) - timedelta(days=days_ago)).isoformat().replace("+00:00", "Z")


def _pacific(n):
    """How Cursor's and Copilot's hooks stamp: local time with its offset."""
    return (BASE + timedelta(seconds=n)).astimezone(timezone(timedelta(hours=-8))).isoformat()


def _forwarded(backend):
    return [r for r in backend.requests if r["path"] == "/v1/hooks/errors"]


def test_errors_newer_than_the_last_forwarded_one_go_to_the_gateway(env, backend):
    log = _log(env["home"], "claude-code", [f"{_utc(n)}: gateway unreachable {n}" for n in range(3)])
    log.with_name(STATE).write_text(_utc(0))
    _run(backend)
    [request] = _forwarded(backend)
    assert request["headers"]["Authorization"] == "Bearer per-device-key"
    body = request["body"]
    assert body["hook_source"] == "claude-code" and len(body["hook_sha"]) == 12
    assert [(e["timestamp"], e["message"]) for e in body["errors"]] == [
        (_utc(1), "gateway unreachable 1"), (_utc(2), "gateway unreachable 2")]
    assert log.with_name(STATE).read_text().rsplit(" ", 1)[0] == f"{_utc(2)} 1"


def test_errors_go_ten_to_a_request_and_none_is_sent_twice(env, backend):
    log = _log(env["home"], "claude-code", [f"{_utc(n)}: e{n}" for n in range(25)])
    _run(backend)
    assert [len(r["body"]["errors"]) for r in _forwarded(backend)] == [10, 10, 5]
    assert [e["message"] for r in _forwarded(backend) for e in r["body"]["errors"]] == [f"e{n}" for n in range(25)]
    assert log.with_name(STATE).read_text().rsplit(" ", 1)[0] == f"{_utc(24)} 1"
    backend.requests.clear()
    _run(backend)
    assert _forwarded(backend) == []


def test_an_unreachable_gateway_saves_nothing_and_the_next_run_sends_it_all(env, backend):
    log = _log(env["home"], "claude-code", [f"{_utc(n)}: e{n}" for n in range(3)])
    rc = setup_cmd.run(["--api-key", "admin-key", "--backend-url", backend.url,
                        "--gateway-url", "http://127.0.0.1:9"])
    assert rc == 0
    assert not log.with_name(STATE).exists()
    _run(backend)
    assert [e["message"] for r in _forwarded(backend) for e in r["body"]["errors"]] == ["e0", "e1", "e2"]


def test_a_refused_request_saves_nothing(env, backend):
    log = _log(env["home"], "claude-code", [f"{_utc(0)}: e0"])
    # The gateway answers an unknown key with 200 and success false.
    backend.answer = lambda path: (200, {"success": False, "reason": "invalid_key"})
    assert _run(backend) == 0
    assert len(_forwarded(backend)) == 1
    assert not log.with_name(STATE).exists()


def test_each_tool_and_each_home_keeps_its_own_place(env, backend, monkeypatch, tmp_path):
    other = tmp_path / "other-home"
    other.mkdir()
    for m in env["modules"].values():
        monkeypatch.setattr(m, "get_all_user_homes", lambda: [("alice", env["home"]), ("bob", other)])
    # Cursor's and Copilot's hooks stamp local time with its offset.
    _log(env["home"], "cursor", [f"{_pacific(0)}: cursor broke"])
    _log(env["home"], "copilot", [f"{_pacific(1)}: copilot broke"])
    _log(env["home"], "codex", [f"{_utc(1)}: codex broke"])
    _log(other, "claude-code", [f"{_utc(2)}: bob's claude broke"])
    _log(other, "augment", [f"{_utc(3)}: auggie broke"])
    _run(backend)
    sent = {r["body"]["hook_source"]: [e["message"] for e in r["body"]["errors"]] for r in _forwarded(backend)}
    assert sent == {"cursor": ["cursor broke"], "copilot": ["copilot broke"], "codex": ["codex broke"],
                    "claude-code": ["bob's claude broke"], "augment_code": ["auggie broke"]}
    assert (env["home"] / ".copilot/hooks" / STATE).read_text().rsplit(" ", 1)[0] == f"{_pacific(1)} 1"
    assert (other / ".claude/hooks" / STATE).exists() and not (env["home"] / ".claude/hooks" / STATE).exists()
    # Cursor's setup removes the python-era ~/.cursor/hooks; its sent log comes back with its place.
    assert sorted(p.name for p in (env["home"] / ".cursor/hooks").iterdir()) == [STATE, "error.log"]


def test_lines_before_the_first_entry_are_skipped_and_later_ones_continue_it(env, backend):
    _log(env["home"], "claude-code", ["not an entry", f"{_utc(5)}: real one", "  continued text"])
    _run(backend)
    assert [e["message"] for r in _forwarded(backend) for e in r["body"]["errors"]] == ["real one\n  continued text"]


def test_a_multi_line_entry_goes_up_whole_cut_and_redacted(env, backend):
    _log(env["home"], "claude-code", [
        f"{_utc(0)}: Traceback (most recent call last):",
        '  File "unbound.py", line 9, in post',
        "    Authorization: Bearer sk-live-123",
        "ValueError: boom " + "x" * 3000,
        f"{_utc(1)}: next entry",
    ])
    _run(backend)
    first, second = _messages(backend)
    assert first.startswith('Traceback (most recent call last):\n  File "unbound.py", line 9, in post\n')
    assert "Bearer [REDACTED]" in first and "sk-live-123" not in first
    assert len(first) <= 2000
    assert second == "next entry"


# --- F9: the run reports' inputs fail open ---------------------------------------

def _first_call_raises(module, name, monkeypatch):
    """Raises on run()'s own call only: the tools call the same function afterwards."""
    real, calls = getattr(module, name), []

    def flaky(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError(f"{name} broke")
        return real(*a, **k)
    monkeypatch.setattr(module, name, flaky)


def _installs_everything(env):
    assert (env["tmp"] / "managed-claude" / "managed-settings.json").exists()
    assert (env["tmp"] / "managed-codex" / "hooks.json").exists()
    assert (env["tmp"] / "enterprise-cursor" / "hooks.json").exists()
    assert (env["home"] / ".copilot" / "hooks" / "unbound.json").exists()
    assert len(env["notified"]) == len(setup_cmd.SETUP_TOOLS)  # one report per tool


def test_a_serial_lookup_that_raises_costs_only_the_run_reports(env, backend, monkeypatch):
    _first_call_raises(env["modules"]["claude-code"], "get_device_identifier", monkeypatch)
    assert _run(backend) == 0
    _installs_everything(env)
    assert _run_reports(backend) == []


def test_a_home_lookup_that_raises_costs_only_the_home_counts(env, backend, monkeypatch):
    _first_call_raises(env["modules"]["claude-code"], "get_all_user_homes", monkeypatch)
    assert _run(backend) == 0
    _installs_everything(env)
    start, end = (r["body"] for r in _run_reports(backend))
    assert "user_homes" not in end
    assert "no user homes found" not in end["preflight_warnings"]


def test_preflight_checks_that_raise_cost_only_the_warnings(env, backend, monkeypatch):
    monkeypatch.setattr(setup_cmd, "_preflight_warnings", lambda homes: 1 / 0)
    assert _run(backend) == 0
    _installs_everything(env)
    assert _run_reports(backend)[-1]["body"]["preflight_warnings"] == []


# --- F7: a per-run cap and an age limit on forwarded errors ------------------------

def _messages(backend):
    return [e["message"] for r in _forwarded(backend) for e in r["body"]["errors"]]


def test_a_huge_log_sends_only_its_25_newest_entries(env, backend):
    # About 4 MB in 40,000 lines, just under the read cap: the gateway must not get 4,000 requests.
    lines = [f"{_utc(n / 100)}: flood {n} " + "x" * 50 for n in range(40000)]
    log = _log(env["home"], "claude-code", lines)
    assert 3.5e6 < log.stat().st_size < 4 * 1024 * 1024
    _run(backend)
    assert len(_forwarded(backend)) <= 3
    assert [m.split()[1] for m in _messages(backend)] == [str(n) for n in range(39975, 40000)]
    assert log.with_name(STATE).read_text().rsplit(" ", 1)[0] == f"{_utc(39999 / 100)} 1"


def test_entries_older_than_seven_days_are_never_sent(env, backend):
    log = _log(env["home"], "claude-code", [f"{_utc(0, days_ago=8)}: stale", f"{_utc(1, days_ago=6)}: recent"])
    _run(backend)
    assert _messages(backend) == ["recent"]
    # Not even when the last forwarded entry is older still.
    log.write_text(f"{_utc(0, days_ago=8)}: stale again\n")
    log.with_name(STATE).write_text(_utc(0, days_ago=30))
    backend.requests.clear()
    _run(backend)
    assert _messages(backend) == []


def test_forwarded_errors_carry_a_category_of_their_own(env, backend):
    _log(env["home"], "claude-code", [f"{_utc(0)}: e0"])
    _run(backend)
    assert [e["category"] for r in _forwarded(backend) for e in r["body"]["errors"]] == ["forwarded_error_log"]


# --- S-U2: version managers and editor extensions count as installed -------------

@pytest.mark.parametrize("tool,relpath", [
    ("claude-code", ".volta/bin/claude"),
    ("codex", "Library/pnpm/codex"),
    ("copilot", ".local/share/fnm/node-versions/v22.11.0/installation/bin/copilot"),
    ("claude-code", ".fnm/node-versions/v20.1.0/installation/bin/claude"),
    ("augment", ".asdf/shims/auggie"),
    ("codex", ".local/share/mise/shims/codex"),
    ("claude-code", ".local/share/mise/installs/node/22.1.0/bin/claude"),
    ("augment", ".vscode/extensions/augment.vscode-augment-0.512.0"),
    ("augment", ".vscode-insiders/extensions/augment.vscode-augment-0.512.0"),
    ("augment", ".cursor/extensions/augment.vscode-augment-0.512.0-darwin-arm64"),
])
def test_installs_through_version_managers_and_editors_count(env, machine, tool, relpath):
    _install(env["home"], relpath)
    setup_cmd.run(["--api-key", "admin-key"])
    assert _reports(env, tool)[0]["status"] == "configured"


# --- S-U4: setup runs as root over paths the user controls -----------------------

def _as_user_like_the_real_one(env, monkeypatch):
    """The real _run_as_user answers None when fn raises in the user's child; the env stub raises instead."""
    def run_as(username, fn, *args, _timeout=None, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:
            return None
    for m in env["modules"].values():
        monkeypatch.setattr(m, "_run_as_user", run_as)


@pytest.mark.parametrize("tool", ["claude-code", "cursor", "codex", "copilot", "augment", "antigravity"])
def test_a_check_run_as_the_user_answers_through_each_tools_own_runner(tool, monkeypatch):
    """setup_cmd hands every tool's module to _as_user, claude-code's included (the error forwarding and
    Cursor's log keeping use it). Each module's real _run_as_user must take the bounded call and answer."""
    from unbound_hook._loader import load_mdm_setup_module
    m = load_mdm_setup_module(tool)
    # The Windows branch runs fn in this process, so the real runner answers without root.
    monkeypatch.setattr(m.platform, "system", lambda: "Windows")
    assert setup_cmd._as_user(m, "alice", lambda a, b: a + b, 2, 3) == 5


def test_an_error_log_that_is_a_link_is_never_read_through(env, backend, monkeypatch, tmp_path):
    _as_user_like_the_real_one(env, monkeypatch)
    other = tmp_path / "other-home"
    other.mkdir()
    for m in env["modules"].values():
        monkeypatch.setattr(m, "get_all_user_homes", lambda: [("alice", env["home"]), ("bob", other)])
    # alice points her log at a file she must not be able to make setup read and send.
    secret = tmp_path / "root-only.txt"
    secret.write_text(f"{_utc(0)}: root secret\n")
    log = env["home"] / ERROR_LOGS["claude-code"]
    log.parent.mkdir(parents=True)
    log.symlink_to(secret)
    _log(other, "claude-code", [f"{_utc(1)}: bob's error"])
    _run(backend)
    assert _messages(backend) == ["bob's error"]
    assert not log.with_name(STATE).exists()


def test_a_state_file_that_is_a_link_is_replaced_not_followed(env, backend, tmp_path):
    log = _log(env["home"], "claude-code", [f"{_utc(0)}: e0", f"{_utc(1)}: e1"])
    # Read through, the link's target would say everything was already sent; written through, it gets overwritten.
    victim = tmp_path / "victim.txt"
    victim.write_text(_utc(100))
    log.with_name(STATE).symlink_to(victim)
    _run(backend)
    assert _messages(backend) == ["e0", "e1"]
    assert victim.read_text() == _utc(100)
    state = log.with_name(STATE)
    assert not state.is_symlink() and state.read_text().rsplit(" ", 1)[0] == f"{_utc(1)} 1"


# --- S-U5: what reaches the gateway, and Sentry behind it ------------------------

def test_the_key_and_bearer_tokens_are_redacted_and_messages_cut(env, backend):
    _log(env["home"], "claude-code", [
        f"{_utc(0)}: POST failed for per-device-key with Authorization: Bearer sk-live-abc123",
        f"{_utc(1)}: retry said bearer tok_lower and gave up",
        f"{_utc(2)}: " + "y" * 5000])
    _run(backend)
    assert _messages(backend) == ["POST failed for [REDACTED] with Authorization: Bearer [REDACTED]",
                                  "retry said Bearer [REDACTED] and gave up", "y" * 2000]
    [request] = _forwarded(backend)
    assert not re.search(r"per-device-key|sk-live-abc123|tok_lower", json.dumps(request["body"]))


# --- Review #5: keys never ride on curl's argv ----------------------------------

def test_no_key_reaches_a_curl_command_line(env, backend, monkeypatch):
    """Any local user can read a process's argv with ps; the headers go in a 0600 file instead."""
    import subprocess as sp
    real_run, argvs, modes = sp.run, [], []

    def recording_run(cmd, *a, **k):
        if cmd and cmd[0] == "curl":
            argvs.append(list(cmd))
            for arg in cmd:
                if arg.startswith("@") and os.path.exists(arg[1:]):
                    modes.append(stat.S_IMODE(os.stat(arg[1:]).st_mode))
        return real_run(cmd, *a, **k)

    monkeypatch.setattr(setup_cmd.subprocess, "run", recording_run)
    _log(env["home"], "claude-code", [f"{_utc(0)}: e0"])
    assert _run(backend) == 0
    assert argvs, "the run made no curl calls"
    assert not [a for argv in argvs for a in argv if "admin-key" in a or "per-device-key" in a]
    assert modes and set(modes) == {0o600}
    # The headers still arrive.
    assert {r["headers"].get("X-API-KEY") for r in _run_reports(backend)} == {"admin-key"}
    assert _forwarded(backend)[0]["headers"]["Authorization"] == "Bearer per-device-key"


# --- Review #3: no forwarding where the place can't be saved --------------------

def test_a_log_whose_place_cannot_be_saved_is_not_forwarded_run_after_run(env, backend):
    log = _log(env["home"], "claude-code", [f"{_utc(n)}: e{n}" for n in range(3)])
    log.parent.chmod(0o555)  # the user can't write .error_log_forwarded beside it
    try:
        _run(backend)
        _run(backend)
    finally:
        log.parent.chmod(0o755)
    assert _forwarded(backend) == []
    assert not log.with_name(STATE).exists()


def test_a_save_that_fails_after_a_send_stops_that_home(env, backend, monkeypatch):
    _log(env["home"], "claude-code", [f"{_utc(n)}: e{n}" for n in range(15)])
    # What the real privilege drop hands back when the write inside it fails.
    monkeypatch.setattr(setup_cmd, "_save_forwarded", lambda log, state: None)
    _run(backend)
    # The first ten went out; with their place unsaved the rest wait rather than pile up repeats.
    assert [len(r["body"]["errors"]) for r in _forwarded(backend)] == [10]


# --- Review #4: one tool's refused key doesn't hold back the others --------------

def test_a_key_the_gateway_refuses_stops_only_that_tool(env, backend):
    ok = {"status": "ok", "success": True, "accepted": 1}

    def answer(path):
        refused = path == "/v1/hooks/errors" and backend.requests[-1]["body"].get("hook_source") == "codex"
        return (200, {"success": False, "reason": "invalid_key"}) if refused else (200, ok)

    backend.answer = answer
    _log(env["home"], "codex", [f"{_utc(0)}: codex broke"])
    _log(env["home"], "copilot", [f"{_pacific(1)}: copilot broke"])
    _run(backend)
    # Codex runs before Copilot; its refusal must not cost Copilot its turn.
    assert {r["body"]["hook_source"] for r in _forwarded(backend)} == {"codex", "copilot"}
    assert (env["home"] / ".copilot/hooks" / STATE).exists()
    assert not (env["home"] / ".codex/hooks" / STATE).exists()  # refused: retried next run


# --- Review #9: entries sharing the saved timestamp aren't lost ------------------

def test_an_entry_sharing_the_saved_timestamp_is_sent_after_the_log_rotates(env, backend):
    """The hook keeps its last 25 entries: after rotation drops one already sent at the saved stamp, a new
    entry stamped the same is still told apart from the sent one beside it."""
    same = _utc(9)
    log = _log(env["home"], "claude-code", [f"{same}: e1", f"{same}: e2"])
    _run(backend)
    assert _messages(backend) == ["e1", "e2"]
    log.write_text(f"{same}: e2\n{same}: e3\n")  # e1 rotated out, e3 added with the same stamp
    backend.requests.clear()
    _run(backend)
    assert _messages(backend) == ["e3"]
    backend.requests.clear()
    _run(backend)
    assert _messages(backend) == []


def test_a_place_saved_before_digests_still_reads(env, backend):
    """A place saved as '<stamp> <count>' (or a bare stamp) reads as before."""
    same = _utc(9)
    log = _log(env["home"], "claude-code", [f"{same}: e1", f"{same}: e2", f"{_utc(10)}: e3"])
    log.with_name(STATE).write_text(f"{same} 1")
    _run(backend)
    assert _messages(backend) == ["e2", "e3"]
    backend.requests.clear()
    _run(backend)
    assert _messages(backend) == []  # e1, sent by the old count, is not sent again


def test_an_entry_sharing_the_last_sent_timestamp_is_still_sent(env, backend):
    same = _utc(9)
    lines = [f"{_utc(n)}: e{n}" for n in range(9)] + [f"{same}: e9", f"{same}: e10"]
    _log(env["home"], "claude-code", lines)
    ok = {"status": "ok", "success": True, "accepted": 1}
    # The batch boundary (ten a request) falls between e9 and e10; the second request fails.
    backend.answer = lambda path: (503, {}) if len(_forwarded(backend)) == 2 else (200, ok)
    _run(backend)
    assert _messages(backend) == [f"e{n}" for n in range(11)]  # e10 was tried, not taken
    backend.requests.clear()
    backend.answer = lambda path: (200, ok)
    _run(backend)
    assert _messages(backend) == ["e10"]
    backend.requests.clear()
    _run(backend)
    assert _messages(backend) == []


# --- Review #7: nodenv, yarn, MacPorts and a custom npm prefix --------------------

@pytest.mark.parametrize("tool,relpath", [
    ("claude-code", "HOME/.nodenv/shims/claude"),
    ("codex", "HOME/.nodenv/versions/22.1.0/bin/codex"),
    ("copilot", "HOME/.yarn/bin/copilot"),
    ("augment", "HOME/.config/yarn/global/node_modules/.bin/auggie"),
    ("claude-code", "opt/local/bin/claude"),
])
def test_more_install_locations_count(env, machine, tool, relpath):
    if relpath.startswith("HOME/"):
        _install(env["home"], relpath[len("HOME/"):])
    else:
        _install(machine, relpath)
    setup_cmd.run(["--api-key", "admin-key"])
    assert _reports(env, tool)[0]["status"] == "configured"


@pytest.mark.parametrize("prefix", ["~/.npm-packages", "${HOME}/.npm-packages", "$HOME/.npm-packages", "HOME"])
def test_an_npm_prefix_from_npmrc_counts(env, machine, prefix):
    prefix = prefix.replace("HOME", str(env["home"])) if prefix == "HOME" else prefix
    if prefix == str(env["home"]):
        prefix = str(env["home"] / ".npm-packages")
    (env["home"] / ".npmrc").write_text(f"; comment\ninit-author-name=me\nprefix = {prefix}\n")
    _install(env["home"], ".npm-packages/bin/codex")
    setup_cmd.run(["--api-key", "admin-key"])
    assert _reports(env, "codex")[0]["status"] == "configured"
    assert _reports(env, "cursor")[0]["status"] == "skipped"


# --- Review #10: which tools are installed is worked out once per run -------------

def test_installed_tools_are_found_once_before_the_first_report(env, machine, monkeypatch):
    events, real = [], setup_cmd._tool_installed
    monkeypatch.setattr(setup_cmd, "_tool_installed",
                        lambda tool, homes: events.append(("check", tool)) or real(tool, homes))
    for m in env["modules"].values():
        monkeypatch.setattr(m, "notify_setup_complete", lambda *a, **k: events.append(("report", a[1])))
    _install(machine, FOOTPRINTS["codex"])
    assert setup_cmd.run(["--api-key", "admin-key"]) == 0
    checks = [tool for kind, tool in events if kind == "check"]
    assert sorted(checks) == sorted(FOOTPRINTS)  # once each
    first_report = next(i for i, (kind, _) in enumerate(events) if kind == "report")
    assert all(kind == "check" for kind, _ in events[:first_report])
    assert len(events[:first_report]) == len(FOOTPRINTS)


# --- Cursor: errors go out before the migration sweep deletes ~/.cursor/hooks -----

def test_cursor_errors_go_out_before_the_sweep_removes_their_log(env, backend):
    """env's one home belongs to the real user running the tests, so the migration sweep runs on it and
    removes ~/.cursor/hooks before Cursor's own setup step; the log and its place are kept across it."""
    log = _log(env["home"], "cursor", [f"{_pacific(0)}: cursor broke", f"{_pacific(1)}: cursor broke again"])
    (log.parent / "unbound.py").write_text("# python-era hook")
    _run(backend)
    assert not (log.parent / "unbound.py").exists()  # the sweep did run
    sent = [r for r in _forwarded(backend) if r["body"]["hook_source"] == "cursor"]
    assert [e["message"] for r in sent for e in r["body"]["errors"]] == ["cursor broke", "cursor broke again"]
    assert sent[0]["headers"]["Authorization"] == "Bearer per-device-key"
    # Gone with its log, so nothing can be sent twice.
    backend.requests.clear()
    _run(backend)
    assert [r for r in _forwarded(backend) if r["body"]["hook_source"] == "cursor"] == []


def test_cursor_errors_the_gateway_did_not_take_survive_the_sweep_for_the_next_run(env, backend):
    """The sweep still clears ~/.cursor/hooks, but an unsent log is put back so 'the next run retries' holds."""
    _log(env["home"], "cursor", [f"{_pacific(0)}: cursor broke", f"{_pacific(1)}: cursor broke again"])
    ok = backend.answer
    backend.answer = lambda path: (503, {}) if "/v1/hooks/errors" in path else ok(path)
    _run(backend)
    assert (env["home"] / ".cursor/hooks/error.log").exists()
    assert not (env["home"] / ".cursor/hooks/unbound.py").exists()  # the rest of the sweep still ran
    backend.answer = ok
    backend.requests.clear()
    _run(backend)
    sent = [r for r in _forwarded(backend) if r["body"]["hook_source"] == "cursor"]
    assert [e["message"] for r in sent for e in r["body"]["errors"]] == ["cursor broke", "cursor broke again"]


@pytest.mark.parametrize("before", [["cursor broke"], []])
def test_a_cursor_error_written_after_a_full_send_survives_the_sweep(env, backend, monkeypatch, before):
    """Everything in the log went out (or there was no log yet), then a hook added an error before the sweep:
    that error is kept and goes out next run, and nothing already sent goes again."""
    log = _log(env["home"], "cursor", [f"{_pacific(0)}: cursor broke"])
    if not before:
        log.unlink()
    real = setup_cmd._forward_hook_errors

    def a_hook_writes_after_forwarding(m, tool, *args, **kwargs):
        real(m, tool, *args, **kwargs)
        if tool == "cursor":
            with open(log, "a") as f:
                f.write(f"{_pacific(1)}: cursor broke after the send\n")

    monkeypatch.setattr(setup_cmd, "_forward_hook_errors", a_hook_writes_after_forwarding)
    _run(backend)
    monkeypatch.setattr(setup_cmd, "_forward_hook_errors", real)
    assert [e["message"] for r in _forwarded(backend) if r["body"]["hook_source"] == "cursor"
            for e in r["body"]["errors"]] == before
    backend.requests.clear()
    _run(backend)
    assert [e["message"] for r in _forwarded(backend) if r["body"]["hook_source"] == "cursor"
            for e in r["body"]["errors"]] == ["cursor broke after the send"]


def test_cursor_errors_unsent_survive_an_error_a_hook_writes_during_setup(env, backend, monkeypatch):
    """Cursor can run a hook while setup runs: what it adds and what the gateway had not taken both go out."""
    _log(env["home"], "cursor", [f"{_pacific(0)}: cursor broke", f"{_pacific(1)}: cursor broke again"])
    ok = backend.answer
    backend.answer = lambda path: (503, {}) if "/v1/hooks/errors" in path else ok(path)
    real = setup_cmd._ADAPTERS["cursor"]

    def cursor_runs_a_hook_meanwhile(opts):
        status = real(opts)
        log = env["home"] / ".cursor/hooks/error.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a") as f:  # a hook appends to its log
            f.write(f"{_pacific(2)}: cursor broke during setup\n")
        return status

    monkeypatch.setitem(setup_cmd._ADAPTERS, "cursor", cursor_runs_a_hook_meanwhile)
    _run(backend)
    monkeypatch.setitem(setup_cmd._ADAPTERS, "cursor", real)
    backend.answer = ok
    backend.requests.clear()
    _run(backend)
    sent = [r for r in _forwarded(backend) if r["body"]["hook_source"] == "cursor"]
    assert [e["message"] for r in sent for e in r["body"]["errors"]] == [
        "cursor broke", "cursor broke again", "cursor broke during setup"]


def test_an_oversized_cursor_log_is_kept_and_its_newest_errors_still_go_out(env, backend):
    """Bigger than the 4 MiB read cap: kept across the sweep by moving it, and forwarded from its tail."""
    old = [f"{_pacific(-800000)}: ancient {'x' * 200}"] * 25000  # over 5 MiB, all past the 7-day limit
    log = _log(env["home"], "cursor", old + [f"{_pacific(0)}: cursor broke", f"{_pacific(1)}: cursor broke again"])
    size = log.stat().st_size
    assert size > setup_cmd._USER_FILE_MAX_BYTES
    ok = backend.answer
    backend.answer = lambda path: (503, {}) if "/v1/hooks/errors" in path else ok(path)
    _run(backend)
    assert log.exists() and log.stat().st_size == size
    backend.answer = ok
    backend.requests.clear()
    _run(backend)
    sent = [r for r in _forwarded(backend) if r["body"]["hook_source"] == "cursor"]
    assert [e["message"] for r in sent for e in r["body"]["errors"]] == ["cursor broke", "cursor broke again"]


def test_errors_go_out_with_the_key_the_hooks_use(env, backend):
    """Forwarding runs before any tool fetches its key, so it uses the one the home's hooks report with."""
    (env["home"] / ".unbound").mkdir(exist_ok=True)
    (env["home"] / ".unbound" / "config.json").write_text(json.dumps({"device_token": "home-key"}))
    _log(env["home"], "codex", [f"{_utc(0)}: codex broke"], key=None)
    _run(backend)
    [request] = _forwarded(backend)
    assert request["headers"]["Authorization"] == "Bearer home-key"


def test_a_home_with_no_key_yet_forwards_nothing(env, backend):
    _log(env["home"], "codex", [f"{_utc(0)}: codex broke"], key=None)
    _run(backend)
    assert _forwarded(backend) == []


# --- Final review #1: one home's refused key doesn't stop the other homes ---------

def test_a_refused_key_in_one_home_leaves_the_other_homes_forwarding(env, backend, monkeypatch, tmp_path):
    other = tmp_path / "other-home"
    other.mkdir()
    for m in env["modules"].values():
        monkeypatch.setattr(m, "get_all_user_homes", lambda: [("alice", env["home"]), ("bob", other)])
    _log(env["home"], "codex", [f"{_utc(0)}: alice's codex broke"], key="revoked-key")
    _log(other, "codex", [f"{_utc(1)}: bob's codex broke"], key="bob-key")
    ok = {"status": "ok", "success": True, "accepted": 1}

    def answer(path):
        revoked = backend.requests[-1]["headers"].get("Authorization") == "Bearer revoked-key"
        return (200, {"success": False, "reason": "invalid_key"}) if revoked else (200, ok)

    backend.answer = answer
    _run(backend)
    assert _messages(backend) == ["alice's codex broke", "bob's codex broke"]
    assert (other / ".codex/hooks" / STATE).exists()
    assert not (env["home"] / ".codex/hooks" / STATE).exists()


# --- Final review #2: the key the hooks use, and redacted ------------------------

def test_forwarding_uses_and_redacts_the_key_the_hooks_read_first(env, backend):
    """The hooks read only device_token, so their errors belong to it; a leftover api_key is still redacted."""
    (env["home"] / ".unbound").mkdir(exist_ok=True)
    (env["home"] / ".unbound" / "config.json").write_text(
        json.dumps({"device_token": "token-key-2", "api_key": "api-key-1"}))
    _log(env["home"], "codex", [f"{_utc(0)}: request with api-key-1 failed"], key=None)
    _run(backend)
    [request] = _forwarded(backend)
    assert request["headers"]["Authorization"] == "Bearer token-key-2"
    assert _messages(backend) == ["request with [REDACTED] failed"]


def test_the_homes_other_token_and_common_credential_shapes_are_redacted(env, backend):
    vendor_key = "sk-" + "fake-" + "0" * 16  # built at runtime so secret scanners skip this fixture
    (env["home"] / ".unbound").mkdir(exist_ok=True)
    (env["home"] / ".unbound" / "config.json").write_text(
        json.dumps({"device_token": "token-key-2", "api_key": "api-key-1"}))
    _log(env["home"], "codex", [
        f"{_utc(0)}: old token token-key-2 was refused",
        f"{_utc(1)}: header X-API-KEY: hdr-secret-9 and ANTHROPIC_API_KEY=env-secret-8 set",
        f"{_utc(2)}: vendor key {vendor_key} leaked",
        f"{_utc(3)}: GET https://api.example.com/v1?key=url-secret-7&page=2 failed",
        f'{_utc(4)}: config {{"password": "pw-secret-6", "token":"tok-secret-5"}}'], key=None)
    _run(backend)
    body = json.dumps(_forwarded(backend)[0]["body"])
    for secret in ("token-key-2", "hdr-secret-9", "env-secret-8", vendor_key,
                   "url-secret-7", "pw-secret-6", "tok-secret-5"):
        assert secret not in body, secret
    assert _messages(backend)[3] == "GET https://api.example.com/v1?key=[REDACTED]&page=2 failed"


# --- Final review #6: each home's key is read once a run -------------------------

def test_each_homes_key_is_read_once_however_many_tools_log_there(env, backend, monkeypatch):
    reads, real = [], setup_cmd._home_device_key
    monkeypatch.setattr(setup_cmd, "_home_device_key", lambda home: reads.append(home) or real(home))
    for tool in ("claude-code", "codex", "copilot"):
        _log(env["home"], tool, [f"{_utc(0)}: {tool} broke"])
    _run(backend)
    assert {r["body"]["hook_source"] for r in _forwarded(backend)} == {"claude-code", "codex", "copilot"}
    assert reads == [env["home"]]
