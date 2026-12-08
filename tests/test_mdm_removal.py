"""Who removed a managed tool: the uninstall event a clear sends, and the receipt it leaves.

Every MDM script, before its clear deletes anything, posts POST /api/v1/setup/removed/ once per device key
the homes hold, then writes a root-only receipt. The next managed setup run sends that receipt as `removal`
in setup/complete and deletes it only after a 2xx. The backend reads initiated_by "mdm" as an admin removal
(grey) and "user" as an uninstall with an Unbound command (yellow). Curl is faked at subprocess.run."""

import json
import os
import stat
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from tests.conftest import load_module
from tests.test_mdm_setup_status import Run

MODULES = {
    "claude-code": "claude-code/hooks/mdm/setup.py",
    "cursor": "cursor/mdm/setup.py",
    "codex": "codex/hooks/mdm/setup.py",
    "copilot": "copilot/hooks/mdm/setup.py",
    "augment": "augment/hooks/mdm/setup.py",
    "antigravity": "antigravity/hooks/mdm/setup.py",
    "pi": "pi/mdm/setup.py",
}
# The tool_type each script sends in setup/complete, which names its receipt too.
TOOL_TYPES = {"claude-code": "claude-code", "cursor": "cursor", "codex": "codex", "copilot": "copilot",
              "augment": "augment_code", "antigravity": "antigravity", "pi": "pi"}
TOOLS = sorted(MODULES)
ME = os.geteuid()  # the test user, who owns every file a test writes


class Curl:
    """curl at subprocess.run: records each POST (url, argv, the -H @file headers, JSON body) and answers
    with `status`. Anything that isn't curl is answered by `others`, or run for real."""

    def __init__(self, monkeypatch, module):
        self.posts, self.status, self.error, self.others, self.attempts = [], 200, None, {}, 0
        real = subprocess.run

        def run(cmd, *args, **kwargs):
            if not cmd or cmd[0] != "curl":
                answer = self.others.get(cmd[0])
                return answer(cmd) if answer else real(cmd, *args, **kwargs)
            self.attempts += 1
            if self.error:
                raise self.error
            header_file = next(a[1:] for a in cmd if a.startswith("@") and a != "@-")
            headers = dict(line.split(": ", 1) for line in Path(header_file).read_text().splitlines() if line)
            data = kwargs["input"]
            self.posts.append({"url": next(a for a in cmd if a.startswith("http")), "argv": list(cmd),
                               "headers": headers, "body": json.loads(data.decode() if isinstance(data, bytes) else data)})
            return subprocess.CompletedProcess(cmd, 0 if self.status < 400 else 22,
                                               stdout=b'{"recorded": true}\n%d' % self.status, stderr=b"")
        monkeypatch.setattr(module.subprocess, "run", run)

    def removed(self):
        return [p for p in self.posts if p["url"].endswith("/api/v1/setup/removed/")]


class Stdin:
    def __init__(self, tty):
        self.tty = tty

    def isatty(self):
        return self.tty


def _config(home, **config):
    (home / ".unbound").mkdir(parents=True)
    (home / ".unbound" / "config.json").write_text(json.dumps(config))


@pytest.fixture
def device(tmp_path, monkeypatch):
    """A root MDM run of one tool's script over three homes: alice and bob share a device key, carol has
    her own and no base_url. Returns (module, curl, removals dir)."""
    def make(tool):
        m = load_module(MODULES[tool])
        homes = []
        for name in ("alice", "bob", "carol"):
            home = tmp_path / name
            home.mkdir()
            homes.append((name, home))
        _config(homes[0][1], device_token="key-shared", base_url="https://backend.test")
        _config(homes[1][1], device_token="key-shared", base_url="https://backend.test")
        _config(homes[2][1], device_token="key-carol")
        removals = tmp_path / "removals"
        monkeypatch.setattr(m, "REMOVALS_DIR", str(removals))
        monkeypatch.setattr(m, "get_all_user_homes", lambda: list(homes))
        monkeypatch.setattr(m, "_run_as_user", lambda username, fn, *a, _timeout=None, **k: fn(*a, **k))
        monkeypatch.setattr(m, "get_device_identifier", lambda: "SERIAL1")
        monkeypatch.setattr(m.os, "geteuid", lambda: 0)
        monkeypatch.setattr(sys, "stdin", Stdin(False))
        for name in ("SUDO_USER", "UNBOUND_BACKEND_URL"):
            monkeypatch.delenv(name, raising=False)
        return m, Curl(monkeypatch, m), removals
    return make


MDM = ["setup.py", "--clear", "--initiated-by", "mdm"]


# --- initiated_by ------------------------------------------------------------------------------------

@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize("argv, euid, sudo_user, tty, expected", [
    (MDM, 0, None, False, "mdm"),
    (["setup.py", "--clear"], 0, None, False, "user"),  # not asked for
    (["setup.py", "--clear", "--initiated-by", "user"], 0, None, False, "user"),
    (["setup.py", "--clear", "--initiated-by"], 0, None, False, "user"),  # no value
    (MDM, 501, None, False, "user"),  # not root
    (MDM, 0, "alice", False, "user"),  # a person with sudo
    (MDM, 0, None, True, "user"),  # a person at a terminal
])
def test_only_an_unattended_root_run_that_asks_is_an_admin_removal(device, monkeypatch, tool, argv, euid,
                                                                    sudo_user, tty, expected):
    m, curl, _ = device(tool)
    monkeypatch.setattr(m.os, "geteuid", lambda: euid)
    monkeypatch.setattr(sys, "stdin", Stdin(tty))
    if sudo_user:
        monkeypatch.setenv("SUDO_USER", sudo_user)
    m.record_removal(TOOL_TYPES[tool], argv)
    assert {p["body"]["initiated_by"] for p in curl.removed()} == {expected}


@pytest.mark.parametrize("whoami, expected", [('"nt authority\\system","S-1-5-18"', "mdm"),
                                              ('"acme\\admin","S-1-5-21-1-2-3-500"', "user")])
def test_on_windows_only_system_is_an_admin_removal(device, monkeypatch, whoami, expected):
    m, curl, _ = device("claude-code")
    monkeypatch.setattr(m.platform, "system", lambda: "Windows")
    curl.others["whoami"] = lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout=whoami + "\n", stderr="")
    curl.others["icacls"] = lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")
    m.record_removal("claude-code", MDM)
    assert {p["body"]["initiated_by"] for p in curl.removed()} == {expected}


# --- The uninstall event -----------------------------------------------------------------------------

@pytest.mark.parametrize("tool", TOOLS)
def test_the_event_goes_once_per_device_key_with_the_removal_context(device, monkeypatch, tool):
    m, curl, _ = device(tool)
    monkeypatch.setenv("SUDO_USER", "alice")
    m.record_removal(TOOL_TYPES[tool], ["setup.py", "--clear"])
    events = curl.removed()
    assert [(e["url"], e["headers"]["X-API-KEY"]) for e in events] == [
        ("https://backend.test/api/v1/setup/removed/", "key-shared"),
        ("https://backend.getunbound.ai/api/v1/setup/removed/", "key-carol"),
    ]
    body = events[0]["body"]
    assert set(body) == {"tool_type", "serial_number", "managed", "initiated_by", "source", "command",
                         "local_user", "removal_id", "cleared_at"}
    assert (body["tool_type"], body["serial_number"], body["managed"], body["initiated_by"]) == (
        TOOL_TYPES[tool], "SERIAL1", True, "user")
    assert (body["source"], body["command"], body["local_user"]) == ("setup_script", "setup.py --clear", "alice")
    assert str(uuid.UUID(body["removal_id"])) == body["removal_id"]
    assert body["cleared_at"].endswith("+00:00")
    assert events[1]["body"] == body, "one removal, told once per key"
    argv = events[0]["argv"]
    assert argv[argv.index("-m") + 1] == "5"
    assert not any("key-shared" in a for a in argv), "the key never goes on curl's argv"


@pytest.mark.parametrize("backend, proto", [("http://backend.test", "=https"),
                                            ("https://backend.test", "=https"),
                                            ("http://localhost:8080", "=http,https"),
                                            ("http://127.0.0.1:8080", "=http,https")])
def test_the_event_goes_over_https_except_to_this_machine(device, monkeypatch, backend, proto):
    """The device key rides in the header, so only a local dev backend may take it over plain http."""
    m, curl, _ = device("codex")
    monkeypatch.setenv("UNBOUND_BACKEND_URL", backend)
    m.record_removal("codex", MDM)
    argv = curl.removed()[0]["argv"]
    assert argv[argv.index("--proto") + 1] == proto


def test_the_machine_backend_url_wins_over_config(device, monkeypatch):
    m, curl, _ = device("codex")
    monkeypatch.setenv("UNBOUND_BACKEND_URL", "https://tenant.example/")
    m.record_removal("codex", MDM)
    assert {e["url"] for e in curl.removed()} == {"https://tenant.example/api/v1/setup/removed/"}


def test_a_home_without_a_key_sends_nothing(device, tmp_path):
    m, curl, removals = device("cursor")
    for name in ("alice", "bob", "carol"):
        (tmp_path / name / ".unbound" / "config.json").write_text("{}")
    m.record_removal("cursor", MDM)
    assert curl.removed() == []
    assert (removals / "cursor.json").exists(), "the receipt doesn't need a key"


def test_the_clear_variables_are_honoured(device, monkeypatch):
    m, curl, _ = device("copilot")
    rid = str(uuid.uuid4())
    monkeypatch.setenv("UNBOUND_CLEAR_SOURCE", "unbound_cli")
    monkeypatch.setenv("UNBOUND_CLEAR_COMMAND", "unbound nuke " + "x" * 300)
    monkeypatch.setenv("UNBOUND_REMOVAL_ID", rid.upper())
    m.record_removal("copilot", MDM)
    body = curl.removed()[0]["body"]
    assert (body["source"], body["removal_id"]) == ("unbound_cli", rid)
    assert body["command"] == ("unbound nuke " + "x" * 300)[:200]


@pytest.mark.parametrize("source, expected", [("unbound_hook", ("unbound_hook", "unbound-hook clear")),
                                              ("something_else", ("setup_script", "setup.py --clear"))])
def test_an_unknown_source_reads_as_the_script(device, monkeypatch, source, expected):
    m, curl, _ = device("augment")
    monkeypatch.setenv("UNBOUND_CLEAR_SOURCE", source)
    m.record_removal("augment_code", MDM)
    body = curl.removed()[0]["body"]
    assert (body["source"], body["command"]) == expected


@pytest.mark.parametrize("bad", ["", "not-a-uuid", "1234"])
def test_a_bad_removal_id_is_replaced(device, monkeypatch, bad):
    m, curl, _ = device("antigravity")
    monkeypatch.setenv("UNBOUND_REMOVAL_ID", bad)
    m.record_removal("antigravity", MDM)
    rid = curl.removed()[0]["body"]["removal_id"]
    assert rid != bad and uuid.UUID(rid).version == 4


def test_a_long_local_user_is_capped(device, monkeypatch):
    m, curl, _ = device("pi")
    monkeypatch.setenv("SUDO_USER", "u" * 300)
    m.record_removal("pi", MDM)
    assert curl.removed()[0]["body"]["local_user"] == "u" * 100


@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("curl", 8), OSError("curl not found")])
def test_a_failed_event_still_leaves_the_receipt(device, tool, error):
    m, curl, removals = device(tool)
    curl.error = error
    assert m.record_removal(TOOL_TYPES[tool], MDM) is None  # never raises
    assert json.loads((removals / f"{TOOL_TYPES[tool]}.json").read_text())["initiated_by"] == "mdm"


@pytest.mark.parametrize("offline", ["timeout", "no answer"])
def test_an_offline_backend_is_tried_once_per_process(device, monkeypatch, offline):
    """No answer to the first event means the backend is down; later keys and tools skip it, the receipts don't."""
    m, curl, removals = device("claude-code")
    if offline == "timeout":
        curl.error = subprocess.TimeoutExpired("curl", 8)
    else:
        curl.status = 0
    m.record_removal("claude-code", MDM)
    assert curl.attempts == 1, "carol's key was not tried after alice's got no answer"
    assert os.environ.get("UNBOUND_REMOVAL_OFFLINE") == "1"
    # Another tool's module in the same process, as in unbound-hook clear, over the same homes.
    other = load_module(MODULES["cursor"])
    for name in ("REMOVALS_DIR", "get_all_user_homes", "_run_as_user", "get_device_identifier"):
        monkeypatch.setattr(other, name, getattr(m, name))
    other.record_removal("cursor", MDM)
    assert curl.attempts == 1
    assert sorted(p.name for p in removals.iterdir()) == ["claude-code.json", "cursor.json"]


def test_an_answer_of_any_status_is_not_offline(device):
    m, curl, _ = device("codex")
    curl.status = 500
    m.record_removal("codex", MDM)
    assert curl.attempts == 2, "a 500 is an answer: every key still gets its event"
    assert "UNBOUND_REMOVAL_OFFLINE" not in os.environ


@pytest.mark.skipif(os.name == "nt", reason="the read forks only on POSIX")
@pytest.mark.parametrize("tool", TOOLS)
def test_a_home_whose_user_stops_the_read_is_skipped(device, monkeypatch, tool):
    """The config read runs as the home's user, who can SIGSTOP it: the clear gives up on that home only."""
    import signal
    import time
    real_run_as_user = load_module(MODULES[tool])._run_as_user  # before the fixture replaces it
    m, curl, removals = device(tool)
    me = __import__("getpass").getuser()
    homes = m.get_all_user_homes()
    monkeypatch.setattr(m, "get_all_user_homes", lambda: [(me, home) for _, home in homes])
    monkeypatch.setattr(m, "_run_as_user", real_run_as_user)
    monkeypatch.setattr(os, "setgroups", lambda groups: None)  # the drop itself needs root
    monkeypatch.setattr(m, "REMOVAL_USER_SECONDS", 0.5)
    real_read = m._removal_home_config
    # In the forked child for alice's home only: the user stops it mid-read.
    monkeypatch.setattr(m, "_removal_home_config", lambda home: (
        os.kill(os.getpid(), signal.SIGSTOP) if home.name == "alice" else None) or real_read(home))
    started = time.monotonic()
    m.record_removal(TOOL_TYPES[tool], MDM)
    assert time.monotonic() - started < 10
    assert [e["headers"]["X-API-KEY"] for e in curl.removed()] == ["key-shared", "key-carol"], \
        "alice's home was skipped; bob's copy of the shared key and carol's still went"
    assert (removals / f"{TOOL_TYPES[tool]}.json").exists()


# --- The MDM admin key: only it can make grey ---------------------------------------------------

def test_an_admin_removal_with_the_mdm_key_is_one_event_with_that_key(device):
    m, curl, _ = device("claude-code")
    m.record_removal("claude-code", MDM, mdm_key="mdm-admin-key")
    events = curl.removed()
    # The default backend, not alice's base_url: a home's config never steers the admin key.
    assert [(e["url"], e["headers"]["X-API-KEY"]) for e in events] == [
        ("https://backend.getunbound.ai/api/v1/setup/removed/", "mdm-admin-key")], "the device keys are not needed"
    assert events[0]["body"]["initiated_by"] == "mdm"
    assert not any("mdm-admin-key" in a for a in events[0]["argv"]), "the key never goes on curl's argv"


@pytest.mark.parametrize("status", [401, 500])
def test_an_mdm_key_the_backend_refuses_falls_back_to_the_device_keys(device, status):
    m, curl, _ = device("codex")
    curl.status = status  # an answer, so not offline: the device keys still get theirs
    m.record_removal("codex", MDM, mdm_key="mdm-admin-key")
    assert [e["headers"]["X-API-KEY"] for e in curl.removed()] == ["mdm-admin-key", "key-shared", "key-carol"]


def test_without_an_mdm_key_only_the_device_keys_post(device):
    m, curl, _ = device("cursor")
    m.record_removal("cursor", MDM, mdm_key=None)
    assert [e["headers"]["X-API-KEY"] for e in curl.removed()] == ["key-shared", "key-carol"]


def test_the_mdm_key_never_vouches_for_a_user_removal(device, monkeypatch):
    m, curl, _ = device("copilot")
    monkeypatch.setenv("SUDO_USER", "alice")  # a person ran it, even though the wrapper had the key
    m.record_removal("copilot", MDM, mdm_key="mdm-admin-key")
    assert [e["headers"]["X-API-KEY"] for e in curl.removed()] == ["key-shared", "key-carol"]


@pytest.mark.parametrize("planted", ["https://evil.test", "http://127.0.0.1:9999", "http://localhost:9999"])
def test_a_home_s_base_url_never_receives_the_mdm_key(device, tmp_path, monkeypatch, planted):
    """A user owns their config.json: a base_url there must not pull the org's admin key to their listener."""
    m, curl, _ = device("claude-code")
    (tmp_path / "alice" / ".unbound" / "config.json").write_text(json.dumps({"device_token": "x", "base_url": planted}))
    monkeypatch.setenv("UNBOUND_BACKEND_URL", planted)  # nor a variable a user's environment could carry
    m.record_removal("claude-code", MDM, mdm_key="mdm-admin-key")
    assert [(e["url"], e["headers"]["X-API-KEY"]) for e in curl.removed()] == [
        ("https://backend.getunbound.ai/api/v1/setup/removed/", "mdm-admin-key")]


def test_the_mdm_key_goes_to_the_backend_the_wrapper_named(device):
    m, curl, _ = device("codex")
    m.record_removal("codex", MDM, mdm_key="mdm-admin-key", mdm_backend="https://tenant.example")
    assert [(e["url"], e["headers"]["X-API-KEY"]) for e in curl.removed()] == [
        ("https://tenant.example/api/v1/setup/removed/", "mdm-admin-key")]


@pytest.mark.parametrize("backend", ["http://tenant.example", "http://localhost:8080", "http://127.0.0.1:8080"])
def test_the_mdm_key_is_never_sent_over_http(device, backend):
    """A local listener is exactly the attack, so not even localhost gets the admin key in the clear."""
    m, curl, _ = device("cursor")
    m.record_removal("cursor", MDM, mdm_key="mdm-admin-key", mdm_backend=backend)
    assert [e["headers"]["X-API-KEY"] for e in curl.removed()] == ["key-shared", "key-carol"], \
        "refused, so the device keys report it instead"


def test_each_device_key_still_goes_to_its_own_home_s_url(device, tmp_path):
    """A user's key only ever reaches the URL that same user wrote, so the device-key posts may keep it."""
    m, curl, _ = device("copilot")
    (tmp_path / "carol" / ".unbound" / "config.json").write_text(json.dumps(
        {"device_token": "key-carol", "base_url": "https://carol.example"}))
    curl.status = 403
    m.record_removal("copilot", MDM, mdm_key="mdm-admin-key")
    assert [(e["url"], e["headers"]["X-API-KEY"]) for e in curl.removed()] == [
        ("https://backend.getunbound.ai/api/v1/setup/removed/", "mdm-admin-key"),
        ("https://backend.test/api/v1/setup/removed/", "key-shared"),
        ("https://carol.example/api/v1/setup/removed/", "key-carol")]


@pytest.mark.parametrize("tool", TOOLS)
def test_each_main_takes_the_mdm_key_out_of_its_env_before_clearing(monkeypatch, tool):
    """main() reads UNBOUND_MDM_KEY once and drops it, so no child it starts (curl, a user's fork) inherits it."""
    m = load_module(MODULES[tool])
    seen = {}
    monkeypatch.setenv("UNBOUND_MDM_KEY", "mdm-admin-key")
    monkeypatch.setenv("UNBOUND_MDM_BACKEND_URL", "tenant.example/")
    monkeypatch.setattr(m.sys, "argv", ["setup.py", "--clear", "--initiated-by", "mdm"])
    monkeypatch.setattr(m, "clear_setup", lambda argv=None, mdm_key=None, mdm_backend=None: seen.update(
        key=mdm_key, backend=mdm_backend, env=[os.environ.get(v) for v in ("UNBOUND_MDM_KEY",
                                                                           "UNBOUND_MDM_BACKEND_URL")]) or True)
    assert m.main() is True
    assert seen == {"key": "mdm-admin-key", "backend": "https://tenant.example", "env": [None, None]}


# --- The receipt -------------------------------------------------------------------------------------

@pytest.mark.parametrize("tool", TOOLS)
def test_the_receipt_is_the_event_body_root_only(device, tool):
    m, curl, removals = device(tool)
    m.record_removal(TOOL_TYPES[tool], MDM)
    receipt = removals / f"{TOOL_TYPES[tool]}.json"
    assert json.loads(receipt.read_text()) == curl.removed()[0]["body"]
    assert stat.S_IMODE(receipt.stat().st_mode) == 0o644
    assert stat.S_IMODE(removals.stat().st_mode) == 0o755
    assert [p.name for p in removals.iterdir()] == [receipt.name], "no temp file left behind"


def test_a_receipt_is_not_written_through_a_link(device, tmp_path):
    m, curl, removals = device("claude-code")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    removals.symlink_to(elsewhere)
    m.record_removal("claude-code", MDM)
    assert list(elsewhere.iterdir()) == []
    assert len(curl.removed()) == 2, "the event still went"


def _windows(m, curl, monkeypatch, owner="S-1-5-32-544", owners=None):
    """Windows at the subprocess boundary: whoami says SYSTEM, icacls is recorded, Get-Acl answers owner, or the
    owner `owners` names for that path."""
    monkeypatch.setattr(m.platform, "system", lambda: "Windows")
    calls = []
    owners = {str(p): sid for p, sid in (owners or {}).items()}
    curl.others["whoami"] = lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout='"x","S-1-5-18"\n', stderr="")
    curl.others["icacls"] = lambda cmd: calls.append(cmd[2:]) or subprocess.CompletedProcess(cmd, 0, b"", b"")
    curl.others["powershell"] = lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout=next(
        (sid for p, sid in owners.items() if f"'{p}'" in cmd[-1]), owner) + "\n", stderr="")
    return calls


def _reparse_points(monkeypatch, *paths):
    """os.lstat reports these as junctions, as Windows would for a user-made link. It follows the file, not
    the name, since a rename moves a reparse point along with it."""
    real = os.lstat
    links = {(real(p).st_dev, real(p).st_ino) for p in paths}

    def lstat(path, *a, **k):
        info = real(path, *a, **k)
        if (info.st_dev, info.st_ino) in links:
            return __import__("types").SimpleNamespace(
                st_mode=info.st_mode, st_uid=info.st_uid, st_nlink=info.st_nlink, st_dev=info.st_dev,
                st_ino=info.st_ino, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return info
    monkeypatch.setattr(os, "lstat", lstat)


def test_windows_locks_the_folder_to_system_and_administrators(device, monkeypatch):
    m, curl, removals = device("claude-code")
    calls = _windows(m, curl, monkeypatch)
    m.record_removal("claude-code", MDM)
    # The reset first: it drops any ACE a user added to a folder they made in ProgramData beforehand.
    # /L acts on a link itself, never on where it points.
    assert calls == [["/reset", "/L"],
                     ["/inheritance:r", "/grant:r", "*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F",
                      "*S-1-5-32-545:(OI)(CI)RX", "/L"], ["/setowner", "*S-1-5-32-544", "/L"]]
    assert (removals / "claude-code.json").exists()


def test_windows_writes_nothing_into_a_folder_that_did_not_end_up_admin_owned(device, monkeypatch):
    m, curl, removals = device("claude-code")
    _windows(m, curl, monkeypatch, owners={removals: "S-1-5-21-1-2-3-1001"})  # the parent is an admin's
    m.record_removal("claude-code", MDM)
    assert list(removals.iterdir()) == []
    assert len(curl.removed()) == 2, "the event still went"


def test_windows_writes_nothing_under_a_parent_a_user_owns(device, monkeypatch):
    """A user who made %ProgramData%\\Unbound could swap a locked removals for a junction before the write."""
    m, curl, removals = device("claude-code")
    calls = _windows(m, curl, monkeypatch, owners={removals.parent: "S-1-5-21-1-2-3-1001"})
    m.record_removal("claude-code", MDM)
    assert calls == [], "not even created and locked under that parent"
    assert not removals.exists()
    assert len(curl.removed()) == 2, "the event still went"


def test_windows_writes_nothing_into_a_folder_that_fails_the_check_after_locking(device, monkeypatch):
    m, curl, removals = device("claude-code")
    calls = _windows(m, curl, monkeypatch)
    real_lock = m._lock_windows_removals_dir

    def lock_then_swap(directory):  # the folder is replaced by a junction right after it is locked
        real_lock(directory)
        _reparse_points(monkeypatch, directory)
    monkeypatch.setattr(m, "_lock_windows_removals_dir", lock_then_swap)
    m.record_removal("claude-code", MDM)
    assert len(calls) == 3
    assert list(removals.iterdir()) == []
    assert len(curl.removed()) == 2, "the event still went"


@pytest.mark.parametrize("linked", ["removals", "its parent"])
def test_windows_refuses_a_junctioned_folder_before_touching_it(device, monkeypatch, linked):
    m, curl, removals = device("claude-code")
    calls = _windows(m, curl, monkeypatch)
    removals.mkdir()
    _reparse_points(monkeypatch, removals if linked == "removals" else removals.parent)
    m.record_removal("claude-code", MDM)
    assert calls == [], "no icacls on a link: it would act on the target"
    assert list(removals.iterdir()) == []
    assert len(curl.removed()) == 2, "the event still went"


# --- The next setup run reports it -------------------------------------------------------------------

def _plant(removals, tool_type, **extra):
    removals.mkdir(mode=0o755, exist_ok=True)
    receipt = dict({"tool_type": tool_type, "initiated_by": "mdm", "removal_id": str(uuid.uuid4()),
                    "source": "unbound_hook", "command": "unbound-hook clear", "local_user": "root",
                    "cleared_at": "2026-11-30T10:00:00+00:00", "serial_number": "SERIAL1", "managed": True},
                   **extra)
    path = removals / f"{tool_type}.json"
    path.write_text(json.dumps(receipt))
    path.chmod(0o644)
    return path, receipt


@pytest.fixture
def setup_run(tmp_path, monkeypatch):
    """A tool's real main() with root and network stubbed (test_mdm_setup_status's Run), a sandboxed
    receipt folder, curl faked at subprocess.run, and notify_setup_complete answering `answer`."""
    def make(tool, answer):
        r = Run(tool, tmp_path, monkeypatch)
        r.removals = tmp_path / "removals"
        monkeypatch.setattr(r.m, "REMOVALS_DIR", str(r.removals))
        r.curl = Curl(monkeypatch, r.m)  # an admin receipt's re-post never leaves the machine
        monkeypatch.setattr(r.m, "notify_setup_complete", lambda key, tool_type, **k: r.reports.append(
            dict(k, api_key=key, tool_type=tool_type)) or answer)
        return r
    return make


SETUP_TOOLS = [t for t in TOOLS if t != "pi"]


@pytest.mark.parametrize("tool", SETUP_TOOLS)
def test_the_next_setup_run_sends_the_receipt_and_deletes_it_on_a_2xx(setup_run, tool):
    r = setup_run(tool, True)
    path, receipt = _plant(r.removals, TOOL_TYPES[tool])
    assert r() is True
    assert r.report["removal"] == receipt
    assert not path.exists()


@pytest.mark.parametrize("tool", SETUP_TOOLS)
def test_a_receipt_the_backend_did_not_take_stays_for_the_next_run(setup_run, tool):
    r = setup_run(tool, False)
    path, receipt = _plant(r.removals, TOOL_TYPES[tool])
    assert r() is True
    assert r.report["removal"] == receipt
    assert path.exists()


@pytest.mark.parametrize("tool", SETUP_TOOLS)
def test_no_receipt_sends_the_body_it_always_sent(setup_run, tool):
    r = setup_run(tool, True)
    assert r() is True
    assert "removal" not in r.report


def _bad_receipts():
    def world_writable(path):
        path.chmod(0o666)

    def folder_writable(path):
        path.parent.chmod(0o777)

    def linked(path):
        real = path.with_name("real.json")
        path.rename(real)
        path.symlink_to(real)

    def hard_linked(path):
        os.link(path, path.with_name("other.json"))

    def other_tool(path):
        path.write_text(json.dumps({"tool_type": "cursor"}))

    def not_json(path):
        path.write_text("{")

    def not_an_object(path):
        path.write_text("[]")
    return [world_writable, folder_writable, linked, hard_linked, other_tool, not_json, not_an_object]


@pytest.mark.parametrize("spoil", _bad_receipts(), ids=lambda f: f.__name__)
def test_a_receipt_an_admin_could_not_have_written_is_ignored(setup_run, spoil):
    r = setup_run("claude-code", True)
    path, _ = _plant(r.removals, "claude-code")
    spoil(path)
    assert r() is True
    assert "removal" not in r.report
    assert os.path.lexists(path), "an ignored receipt isn't ours to delete"


def test_a_receipt_owned_by_another_user_is_ignored(setup_run, monkeypatch):
    r = setup_run("codex", True)
    path, _ = _plant(r.removals, "codex")
    monkeypatch.setattr(r.m.os, "geteuid", lambda: 0)  # root runs setup; the file is the test user's
    assert r() is True
    assert "removal" not in r.report
    assert path.exists()


@pytest.mark.parametrize("owner, trusted", [("S-1-5-18", True), ("S-1-5-32-544", True),
                                            ("S-1-5-21-1-2-3-1001", False)])
def test_on_windows_a_receipt_is_trusted_only_from_system_or_administrators(setup_run, monkeypatch, owner,
                                                                           trusted):
    r = setup_run("cursor", True)
    path, receipt = _plant(r.removals, "cursor")
    curl = Curl(monkeypatch, r.m)
    curl.others["powershell"] = lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout=owner + "\n", stderr="")
    monkeypatch.setattr(r.m, "_removal_is_windows", lambda: True)
    assert r() is True
    assert r.report.get("removal") == (receipt if trusted else None)


@pytest.mark.parametrize("linked", ["the receipt", "its folder"])
def test_on_windows_a_receipt_through_a_junction_is_ignored(setup_run, monkeypatch, linked):
    r = setup_run("cursor", True)
    path, _ = _plant(r.removals, "cursor")
    curl = Curl(monkeypatch, r.m)
    curl.others["powershell"] = lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout="S-1-5-18\n", stderr="")
    monkeypatch.setattr(r.m, "_removal_is_windows", lambda: True)
    _reparse_points(monkeypatch, path if linked == "the receipt" else r.removals)
    assert r() is True
    assert "removal" not in r.report


@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize("status, kept", [(200, False), (201, False), (500, True), (403, True)])
def test_setup_complete_carries_the_receipt_and_says_whether_it_landed(device, monkeypatch, tool, status, kept):
    """At the curl boundary: the receipt rides in setup/complete as `removal`, and only a 2xx deletes it."""
    m, curl, removals = device(tool)
    monkeypatch.setattr(m.os, "geteuid", lambda: ME)  # the planted receipt is the test user's
    path, receipt = _plant(removals, TOOL_TYPES[tool])
    curl.status = status
    m.report_with_removal_receipt(TOOL_TYPES[tool], lambda **extra: m.notify_setup_complete(
        "device-key", TOOL_TYPES[tool], backend_url="https://backend.test", **extra))
    (post,) = curl.posts
    assert post["url"] == "https://backend.test/api/v1/setup/complete/"
    assert post["body"]["removal"] == receipt
    assert path.exists() is kept
    assert [p.name for p in removals.iterdir()] == ([path.name] if kept else []), "no claim left behind"


def _only(removals, tool_type):
    """The folder holds just <tool_type>.json: no claim was left behind."""
    assert sorted(p.name for p in removals.iterdir()) == [f"{tool_type}.json"]


@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize("when", ["before the request", "after the request", "just before a delete"])
@pytest.mark.parametrize("answer", [200, 500])
def test_a_receipt_replaced_at_any_point_of_the_report_survives(device, monkeypatch, tool, when, answer):
    """A clear that overlaps this setup writes a newer receipt; nothing the older one's report does touches it."""
    m, curl, removals = device(tool)
    monkeypatch.setattr(m.os, "geteuid", lambda: ME)  # the planted receipt is the test user's
    path, older = _plant(removals, TOOL_TYPES[tool])
    newer = dict(older, removal_id=str(uuid.uuid4()))
    curl.status = answer
    if when == "just before a delete":
        real_unlink, landed = os.unlink, []

        def unlink(target, *a, **k):  # the clear lands between any check and the delete it guards
            if Path(target).parent == removals and not landed:
                landed.append(m.write_removal_receipt(newer))
            return real_unlink(target, *a, **k)
        monkeypatch.setattr(os, "unlink", unlink)

    def notify(**extra):
        if when == "before the request":
            m.write_removal_receipt(newer)
        result = m.notify_setup_complete("device-key", TOOL_TYPES[tool], backend_url="https://backend.test", **extra)
        if when == "after the request":
            m.write_removal_receipt(newer)
        return result

    m.report_with_removal_receipt(TOOL_TYPES[tool], notify)
    assert curl.posts[0]["body"]["removal"] == older
    assert json.loads(path.read_text()) == newer, "the newer receipt waits for the next run"
    _only(removals, TOOL_TYPES[tool])


@pytest.mark.parametrize("tool", TOOLS)
def test_a_failed_report_puts_the_receipt_back(device, monkeypatch, tool):
    m, curl, removals = device(tool)
    monkeypatch.setattr(m.os, "geteuid", lambda: ME)
    path, receipt = _plant(removals, TOOL_TYPES[tool])
    curl.status = 500
    m.report_with_removal_receipt(TOOL_TYPES[tool], lambda **extra: m.notify_setup_complete(
        "device-key", TOOL_TYPES[tool], backend_url="https://backend.test", **extra))
    assert json.loads(path.read_text()) == receipt
    assert path.stat().st_nlink == 1, "a put-back receipt still passes the next run's trust check"
    _only(removals, TOOL_TYPES[tool])


def _windows_rename(monkeypatch):
    """os.rename as on Windows: it refuses an existing target instead of replacing it."""
    real = os.rename

    def rename(src, dst, *a, **k):
        if os.path.lexists(dst):
            raise FileExistsError(17, "Cannot create a file when that file already exists", str(dst))
        return real(src, dst, *a, **k)
    monkeypatch.setattr(os, "rename", rename)
    monkeypatch.setattr(os, "link", lambda *a, **k: pytest.fail("Windows puts a claim back by rename"))


@pytest.mark.parametrize("newer_lands", [False, True])
def test_on_windows_a_failed_report_puts_the_receipt_back_by_rename(device, monkeypatch, newer_lands):
    m, curl, removals = device("claude-code")
    monkeypatch.setattr(m.os, "geteuid", lambda: ME)
    path, older = _plant(removals, "claude-code")
    newer = dict(older, removal_id=str(uuid.uuid4()))
    curl.others["powershell"] = lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout="S-1-5-18\n", stderr="")
    monkeypatch.setattr(m, "_removal_is_windows", lambda: True)
    _windows_rename(monkeypatch)
    curl.status = 500

    def notify(**extra):
        if newer_lands:  # written as the clear does, minus the Windows ACL calls
            path.write_text(json.dumps(newer))
        return m.notify_setup_complete("device-key", "claude-code", backend_url="https://backend.test", **extra)

    m.report_with_removal_receipt("claude-code", notify)
    assert curl.posts[0]["body"]["removal"] == older
    assert json.loads(path.read_text()) == (newer if newer_lands else older)
    _only(removals, "claude-code")


def test_a_claim_a_killed_run_left_is_reported_after_a_day(device, monkeypatch):
    """A run killed mid-report (a wrapper's timeout) strands its claim; after a day it goes back and is sent."""
    import time
    m, curl, removals = device("codex")
    monkeypatch.setattr(m.os, "geteuid", lambda: ME)
    _, receipt = _plant(removals, "codex")
    old = removals / f"codex.json.sending-{int(time.time()) - 2 * 86400}-123-abc"
    os.rename(removals / "codex.json", old)
    recent = removals / f"codex.json.sending-{int(time.time()) - 60}-456-def"
    other_tool = removals / f"cursor.json.sending-{int(time.time()) - 2 * 86400}-789-ghi"
    for leftover in (recent, other_tool):
        leftover.write_text("{}")
    m.report_with_removal_receipt("codex", lambda **extra: m.notify_setup_complete(
        "device-key", "codex", backend_url="https://backend.test", **extra))
    assert curl.posts[0]["body"]["removal"] == receipt
    assert not old.exists() and not (removals / "codex.json").exists(), "reported, then deleted"
    assert recent.exists(), "a claim under a day old may still belong to a run in flight"
    assert other_tool.exists(), "each tool's run returns only its own claims"


def test_a_stale_claim_loses_to_a_newer_receipt(device, monkeypatch):
    import time
    m, curl, removals = device("codex")
    monkeypatch.setattr(m.os, "geteuid", lambda: ME)
    path, older = _plant(removals, "codex")
    old = removals / f"codex.json.sending-{int(time.time()) - 2 * 86400}-123-abc"
    os.rename(path, old)
    _, newer = _plant(removals, "codex")
    m.report_with_removal_receipt("codex", lambda **extra: m.notify_setup_complete(
        "device-key", "codex", backend_url="https://backend.test", **extra))
    assert curl.posts[0]["body"]["removal"] == newer
    assert list(removals.iterdir()) == []


@pytest.mark.parametrize("tool", SETUP_TOOLS)
def test_the_next_setup_re_posts_an_admin_receipt_with_the_mdm_key_first(setup_run, monkeypatch, tool):
    """An offline admin clear can only turn grey this way: setup/complete itself is sent with a device key."""
    r = setup_run(tool, True)
    _, receipt = _plant(r.removals, TOOL_TYPES[tool])  # initiated_by mdm
    curl = Curl(monkeypatch, r.m)
    order = []
    real_notify = r.m.notify_setup_complete
    monkeypatch.setattr(r.m, "notify_setup_complete", lambda *a, **k: order.append("setup/complete") or real_notify(*a, **k))
    real_run = r.m.subprocess.run
    monkeypatch.setattr(r.m.subprocess, "run", lambda cmd, *a, **k: (
        order.append("removed") if cmd and cmd[0] == "curl" and any("/setup/removed/" in str(c) for c in cmd) else None)
        or real_run(cmd, *a, **k))
    assert r() is True
    (event,) = curl.removed()
    assert (event["headers"]["X-API-KEY"], event["body"]) == ("admin-key", receipt)
    assert event["url"] == "https://backend.getunbound.ai/api/v1/setup/removed/"
    assert order == ["removed", "setup/complete"]
    assert r.report["removal"] == receipt


@pytest.mark.parametrize("tool", SETUP_TOOLS)
def test_an_admin_receipt_the_mdm_key_could_not_re_post_waits_for_the_next_run(setup_run, monkeypatch, tool):
    """setup/complete carries a device key, which reads as a user removal: it must not consume an admin receipt."""
    r = setup_run(tool, True)
    path, receipt = _plant(r.removals, TOOL_TYPES[tool])
    curl = Curl(monkeypatch, r.m)
    curl.status = 503
    assert r() is True
    assert [e["headers"]["X-API-KEY"] for e in curl.removed()] == ["admin-key"]
    assert "removal" not in r.report
    assert json.loads(path.read_text()) == receipt
    _only(r.removals, TOOL_TYPES[tool])


@pytest.mark.parametrize("backend, status, says", [
    ("http://onprem.example", 200, "http://onprem.example is not https"),
    ("https://backend.test", 403, "the backend refused the MDM key (HTTP 403)"),
])
def test_a_re_post_that_can_never_land_says_why(device, monkeypatch, capsys, backend, status, says):
    """An on-prem http tenant, or a key that isn't the org's MDM key, never shows grey: the log says why."""
    m, curl, removals = device("antigravity")
    monkeypatch.setattr(m.os, "geteuid", lambda: ME)
    _plant(removals, "antigravity")
    curl.status = status
    m.report_with_removal_receipt("antigravity", lambda **extra: True, mdm_key="mdm-admin-key", backend_url=backend)
    lines = [line for line in capsys.readouterr().out.splitlines() if "Removed by Admin" in line]
    assert len(lines) == 1 and says in lines[0], lines


@pytest.mark.parametrize("folder", ["a junction", "user-owned", "a junctioned parent", "a user-owned parent"])
def test_on_windows_a_receipt_folder_an_admin_does_not_hold_is_left_alone(setup_run, monkeypatch, folder):
    """SYSTEM renames and deletes in this folder: one a standard user made or linked is never touched."""
    import time
    r = setup_run("cursor", True)
    path, receipt = _plant(r.removals, "cursor")
    stale = r.removals / f"cursor.json.sending-{int(time.time()) - 2 * 86400}-1-a"
    stale.write_text("{}")
    curl = Curl(monkeypatch, r.m)
    user = "S-1-5-21-1-2-3-1001"
    owners = {"user-owned": {str(r.removals): user},
              "a user-owned parent": {str(r.removals.parent): user}}.get(folder, {})
    curl.others["powershell"] = lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout=next(
        (sid for p, sid in owners.items() if f"'{p}'" in cmd[-1]), "S-1-5-18") + "\n", stderr="")
    monkeypatch.setattr(r.m, "_removal_is_windows", lambda: True)
    if folder == "a junction":
        _reparse_points(monkeypatch, r.removals)
    elif folder == "a junctioned parent":
        _reparse_points(monkeypatch, r.removals.parent)
    assert r() is True
    assert "removal" not in r.report
    assert curl.removed() == [], "no re-post with the admin key"
    assert json.loads(path.read_text()) == receipt, "not renamed"
    assert stale.exists(), "the stale-claim cleanup did not run either"


@pytest.mark.parametrize("tool", SETUP_TOOLS)
def test_a_user_receipt_is_not_re_posted(setup_run, monkeypatch, tool):
    r = setup_run(tool, True)
    _, receipt = _plant(r.removals, TOOL_TYPES[tool], initiated_by="user")
    curl = Curl(monkeypatch, r.m)
    assert r() is True
    assert curl.removed() == []
    assert r.report["removal"] == receipt


def test_pi_s_next_setup_re_posts_an_admin_receipt_with_the_mdm_key(device, monkeypatch):
    m, curl, removals = device("pi")
    monkeypatch.setattr(m.os, "geteuid", lambda: ME)  # the planted receipt is the test user's
    _, receipt = _plant(removals, "pi")
    m.report_with_removal_receipt("pi", lambda **extra: m.notify_setup_complete(
        "device-key", "pi", backend_url="https://backend.test", **extra),
        mdm_key="mdm-admin-key", backend_url="https://backend.test")
    (event,) = curl.removed()
    assert (event["headers"]["X-API-KEY"], event["body"]) == ("mdm-admin-key", receipt)
    assert [p["url"] for p in curl.posts] == ["https://backend.test/api/v1/setup/removed/",
                                              "https://backend.test/api/v1/setup/complete/"]


# --- pi's clear and setup, end to end ---------------------------------------------------------------

def test_pi_clear_tells_the_backend_before_it_removes_the_extension(device, monkeypatch, tmp_path):
    m, curl, removals = device("pi")
    seen = []
    real = m._clear_in_home
    monkeypatch.setattr(m, "_clear_in_home", lambda extdir: seen.append(len(curl.removed())) or real(extdir))
    monkeypatch.setattr(m.sys, "argv", MDM)
    assert m.main() is True
    assert seen and set(seen) == {2}, "both events went before the first home was cleared"
    assert json.loads((removals / "pi.json").read_text())["initiated_by"] == "mdm"


# --- The copies stay equal ---------------------------------------------------------------------------

SHARED = ("_removals_dir", "_removal_is_windows", "_running_as_windows_system", "_stdin_is_a_terminal",
          "_removal_initiated_by", "_console_user", "_removal_local_user", "_removal_id", "removal_context",
          "_removal_home_config", "_removal_post", "send_removal_events", "_lock_windows_removals_dir",
          "_removal_reparse_point", "_refuse_windows_links",
          "write_removal_receipt", "record_removal", "_windows_owner_sid", "_receipt_is_trusted",
          "read_removal_receipt", "report_with_removal_receipt", "_return_stale_claims", "_claim_receipt",
          "_return_claim", "take_mdm_key", "_removal_url", "_removal_home_keys", "_post_removal",
          "_post_mdm_removal", "_windows_removals_dir_trusted",
          "REMOVAL_DIRS", "REMOVAL_EVENT_SECONDS", "REMOVAL_MAX_BYTES", "REMOVAL_DEFAULT_BACKEND",
          "REMOVAL_WINDOWS_OWNERS", "REMOVAL_OFFLINE_ENV", "REMOVAL_USER_SECONDS",
          "REMOVAL_CLAIM_MAX_AGE_SECONDS")


@pytest.mark.parametrize("name", SHARED)
def test_every_copy_is_identical(name):
    import inspect

    def value(tool):
        obj = getattr(load_module(MODULES[tool]), name)
        return inspect.getsource(obj) if callable(obj) else obj
    first = value("claude-code")
    assert all(value(tool) == first for tool in TOOLS), name

