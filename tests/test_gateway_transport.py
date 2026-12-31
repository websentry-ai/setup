"""nscurl on eligible Macs, today's curl everywhere else, for every hook that sends with it.

Each hook ships as one file, so the transport is copied into each. The detailed cases run
against claude-code in tests/claude_code/hooks/test_pretool_mcp.py; the first test here
keeps the copies equal to it, the rest drive each hook's own calls."""

import inspect
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from subprocess import TimeoutExpired
from types import SimpleNamespace
from unittest import mock

import pytest

from tests.conftest import load_module, tool_module

# These keep the key off every command line and send a policy check once, all their time limit allows.
KEY_OFF_ARGV = ["antigravity/hooks", "augment/hooks"]
TOOLS = ["claude-code/hooks", "codex/hooks", "cursor", "copilot/hooks"] + KEY_OFF_ARGV
URL = "https://gateway.example"
DENY = b'{"decision": "deny"}'
ALLOW = b'{"decision": "allow"}'
REFUSED = 0, b"", b"Load failed with error: Error Domain=NSURLErrorDomain Code=-1004"


def nscurl_reply(body=DENY, status=b"200 OK", headers=b"", error=b""):
    return 0, b"HTTP/1.1 " + status + b"\n" + headers + b"\n" + body, error


LOST = b'Load failed with error: Error Domain=NSURLErrorDomain Code=-1005 "The network connection was lost."'


@pytest.fixture(params=TOOLS)
def hook(request, monkeypatch, tmp_path):
    """The hook on an eligible Mac, its client processes faked from `replies` in order."""
    module = tool_module(request.param)
    for name in module.PROXY_ENV_NAMES + module.CERT_ENV_NAMES + ("XDG_CONFIG_HOME",):
        monkeypatch.delenv(name, raising=False)
    calls, replies, state = [], [], tmp_path / "state" / "nscurl"

    def run(argv, **kwargs):
        if argv[0].endswith("scutil"):
            return module.subprocess.CompletedProcess(argv, 0, b"", b"")
        client = "nscurl" if argv[0] == module.NSCURL_PATH else "curl"
        if request.param in KEY_OFF_ARGV or client == "nscurl" and request.param != TOOLS[0]:
            assert "Bearer" not in " ".join(argv)
        if "--effective-configuration-read" in argv:
            path = argv[argv.index("--effective-configuration-read") + 1]
            assert os.stat(path).st_mode & 0o077 == 0 or os.name == "nt"
            with open(path, "rb") as handle:
                assert b"Bearer key" in handle.read()
        if client == "nscurl":
            with open(argv[argv.index("-T") + 1], "rb") as handle:
                body = handle.read()
        else:
            body = kwargs["input"]
        if argv[-1].endswith("/skills/sync"):
            assert "Bearer" not in " ".join(argv)
        calls.append((client, argv, body))
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        code, out, *error = reply
        return module.subprocess.CompletedProcess(argv, code, out, b"".join(error))

    monkeypatch.setattr(module, "NSCURL_PATH", module.sys.executable)
    monkeypatch.setattr(module, "NSCURL_DIR", str(state))
    monkeypatch.setattr(module, "_nscurl_failed", False)
    monkeypatch.setattr(module, "get_nscurl_enabled", lambda: True)
    monkeypatch.setattr(module, "UNBOUND_GATEWAY_URL", URL)
    monkeypatch.setattr(module, "_transfer_curlrc", lambda env: None)
    monkeypatch.setattr(module, "log_error", mock.Mock())
    if hasattr(module, "RUNNING_CLOUD"):
        monkeypatch.setattr(module, "RUNNING_CLOUD", False)
    with mock.patch.object(module.sys, "platform", "darwin"), \
         mock.patch.object(module.os, "uname", return_value=mock.Mock(release="25.0.0"), create=True), \
         mock.patch.object(module.time, "sleep"), \
         mock.patch.object(module.subprocess, "run", run):
        yield SimpleNamespace(module=module, calls=calls, replies=replies, state=state,
                              checks_once=request.param in KEY_OFF_ARGV,
                              clients=lambda: [client for client, _, _ in calls])


# What the copies must differ in: the reference's text, then the copy's.
KEY_FILE = [
    ("        return None\n    try:\n        # A private",
     """        return None
    key_path = body_path + '-key'  # the same prefix, so a killed hook's key is removed with its body
    try:
        with os.fdopen(os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as key_file:
            key_file.write(_nscurl_key_config(api_key))
        # A private"""),
    ('"-H", f"Authorization: Bearer {api_key}"', '"--effective-configuration-read", key_path'),
    ("""        try:
            os.unlink(body_path)
        except OSError:  # never at the cost of the reply; a later send removes it
            pass
""", """        for path in (key_path, body_path):
            try:
                os.unlink(path)
            except OSError:  # never at the cost of the reply; a later send removes it
                pass
"""),
    ("        return None if NSCURL_NEVER_SENT",
     "        unread = b'effective configuration' in result.stderr\n        return None if unread or NSCURL_NEVER_SENT")]
KEY_OFF_CHILD = [("""        if _nscurl_usable(curl[-1]):
            try:
                sent = _post_json(curl[-1], api_key, body, 10, 0).returncode == 0
            except subprocess.TimeoutExpired:
                sent = False
            if _nscurl_failed and not sent:  # better reported twice than lost
                _post_json(curl[-1], api_key, body, 10, 1)
        else:
            subprocess.run(curl, input=body)
""", """        # Its curl, unlike the one given, keeps the key off the argv.
        try:
            sent = _post_json(curl[-1], api_key, body, 10, 0).returncode == 0
        except subprocess.TimeoutExpired:
            sent = False
        if _nscurl_failed and not sent:  # better reported twice than lost
            _post_json(curl[-1], api_key, body, 10, 1)
""")]
UPLOAD_LIMIT = [("timeout: float, attempt: int) ->", "timeout: float, attempt: int,\n               nscurl_limit: float = 60) ->"),
                ("body, deadline - time.monotonic())", "body, min(nscurl_limit, deadline - time.monotonic()))")]
DIFFERENCES = {(tool, name): pairs for tools, name, pairs in [
    (["augment/hooks"], "_post_json", UPLOAD_LIMIT),  # its Stop hook has 10 seconds
    (TOOLS[1:], "_post_with_nscurl", KEY_FILE), (KEY_OFF_ARGV, "_post_in_background", KEY_OFF_CHILD),
    (KEY_OFF_ARGV, "_pause_nscurl", [("'nscurl')", "'nscurl', report_to_gateway=False)")]),  # they wait for a report
] for tool in tools}


@pytest.mark.parametrize("tool", TOOLS[1:])
@pytest.mark.parametrize("name", ["_system_proxy_configured", "_nscurl_usable", "_post_with_curl",
                                  "_post_with_nscurl", "_remove_leftover_bodies", "_post_json",
                                  "_nscurl_paused", "_pause_nscurl", "_check_pause_can_be_saved",
                                  "_post_in_background"])
def test_every_hook_carries_the_same_transport(tool, name):
    source = inspect.getsource(getattr(tool_module(tool), name))
    if tool in KEY_OFF_ARGV and name == "_post_with_curl":
        pytest.skip("sends the key from a private file")
    expected = inspect.getsource(getattr(tool_module(TOOLS[0]), name))
    for theirs, ours in DIFFERENCES.get((tool, name), []):
        assert expected.count(theirs) == 1
        expected = expected.replace(theirs, ours)
    if tool == "copilot/hooks":  # its cloud sandbox stays on `curl -q`
        source = source.replace("not RUNNING_CLOUD and ", "").replace('_curl_base() + ["-fsSL"', '["curl", "-fsSL"')
    assert source == expected
    for constant in ("NSCURL_PATH", "NSCURL_PAUSE_SECONDS", "NSCURL_NEVER_SENT"):
        assert getattr(tool_module(tool), constant) == getattr(tool_module(TOOLS[0]), constant)


@pytest.mark.parametrize("tool", TOOLS[1:])
def test_every_hook_builds_the_same_key_file(tool):
    source = inspect.getsource(tool_module(tool)._nscurl_key_config)
    assert source == inspect.getsource(tool_module(KEY_OFF_ARGV[0])._nscurl_key_config)


def test_a_pretool_check_goes_out_once_over_nscurl(hook, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda command: "/opt/homebrew/bin/curl")
    for name in hook.module.CERT_ENV_NAMES:
        with mock.patch.dict(os.environ, {name: "/company-ca.pem"}):
            assert not hook.module._nscurl_usable(URL), name
    monkeypatch.setattr("shutil.which", lambda command: "/usr/bin/curl")
    for name in hook.module.CERT_ENV_NAMES:
        monkeypatch.setenv(name, "/company-ca.pem")
    hook.replies[:] = [nscurl_reply()]
    assert hook.module.send_to_hook_api({"a": 1}, "key") == {"decision": "deny"}
    assert hook.clients() == ["nscurl"]
    _, argv, body = hook.calls[0]
    assert argv[-1] == URL + "/v1/hooks/pretool"
    assert json.loads(body) == {"a": 1}
    assert not os.path.exists(argv[argv.index("-T") + 1])


SENDS = [(lambda module: module.send_to_hook_api({"a": 1}, "key"), DENY, {"decision": "deny"}),
         (lambda module: module.poll_approval_status("key", ["p"], "app", timeout=5), DENY, "deny"),
         (lambda module: module.send_to_api({"a": 1}, "key"), b"", True)]


@pytest.mark.parametrize("send, reply, expected", SENDS)
def test_a_body_that_cannot_be_deleted_never_changes_the_outcome(hook, monkeypatch, send, reply, expected):
    hook.module.tempfile.gettempdir()  # settles on a folder by deleting a file from it
    monkeypatch.setattr(hook.module.os, "unlink", mock.Mock(side_effect=PermissionError("busy")))
    hook.replies[:] = [nscurl_reply(reply), (0, ALLOW), (0, ALLOW)]
    assert send(hook.module) == expected
    assert hook.clients() == ["nscurl"]


def test_a_body_that_cannot_be_deleted_does_not_hide_why_the_send_failed(hook, monkeypatch):
    hook.module.tempfile.gettempdir()
    monkeypatch.setattr(hook.module.os, "unlink", mock.Mock(side_effect=PermissionError("busy")))
    hook.replies[:] = [TimeoutExpired("nscurl", 20)]
    with pytest.raises(TimeoutExpired):
        hook.module._post_json(URL, "key", b"{}", 20, 0)


def test_the_body_is_private_and_the_temp_folder_is_never_listed(hook):
    modes, run, listdir = [], hook.module.subprocess.run, os.listdir

    def look(argv, **kwargs):
        if "-T" in argv:
            path = argv[argv.index("-T") + 1]
            modes.append((os.path.dirname(path), os.stat(path).st_mode & 0o777, os.stat(os.path.dirname(path)).st_mode & 0o777))
        return run(argv, **kwargs)

    hook.replies[:] = [nscurl_reply()]
    with mock.patch.object(hook.module.subprocess, "run", look), \
         mock.patch.object(hook.module.os, "listdir", side_effect=listdir) as listed:
        hook.module.send_to_hook_api({"a": 1}, "key")
    assert modes == [(str(hook.state), 0o600, 0o700)]
    assert {call.args[0] for call in listed.call_args_list} <= {str(hook.state)}


@pytest.mark.parametrize("enabled", [True, False])
def test_a_body_left_by_a_killed_hook_is_removed_by_the_next_send(hook, monkeypatch, enabled):
    monkeypatch.setattr(hook.module, "get_nscurl_enabled", lambda: enabled)
    hook.state.mkdir(parents=True)
    old = time.time() - 600
    for name, age in (("body-finished", old), ("body-killed", old), ("body-sending", None), ("other", old)):
        (hook.state / name).write_bytes(b"transcript")
        if age:
            os.utime(hook.state / name, (age, age))
    listdir, unlink = os.listdir, os.unlink

    def taken_first(path):
        if path.endswith("body-finished"):  # another hook removed it just before
            raise FileNotFoundError(path)
        unlink(path)

    monkeypatch.setattr(hook.module.os, "listdir", lambda path: sorted(listdir(path)))
    monkeypatch.setattr(hook.module.os, "unlink", taken_first)
    hook.replies[:] = [nscurl_reply(b"") if enabled else (0, b"")]
    assert hook.module.send_to_api({"a": 1}, "key") is True
    assert sorted(listdir(hook.state)) == ["body-finished", "body-sending", "other"] + ["paused"] * enabled


@pytest.mark.parametrize("first", [
    (0, b""), REFUSED, nscurl_reply(b"", b"500 Error"), nscurl_reply(b'{"decision": "de'),
    nscurl_reply(b"", b"302 Found"),
    nscurl_reply(b'{"decision": "de', headers=b"Transfer-Encoding: chunked\n"),
    nscurl_reply(b'{"decision": "de', headers=b"Content-Length: 20\n"),
    nscurl_reply(b"", headers=b"Content-Encoding: gzip\nTransfer-Encoding: chunked\n"),
    nscurl_reply(b" ", headers=b"Transfer-Encoding: chunked\n"),
    nscurl_reply(b"", error=LOST), nscurl_reply(b"", headers=b"Content-Length: 19\n")])
def test_a_failed_or_cut_off_nscurl_reply_goes_to_curl(hook, first):
    hook.replies[:] = [first, (0, DENY)]
    if hook.checks_once and b"500 Error" in first[1]:  # the gateway's own failure, final as it is with curl
        assert hook.module.send_to_hook_api({"a": 1}, "key") == {}
        assert hook.clients() == ["nscurl"]
        return
    assert hook.module.send_to_hook_api({"a": 1}, "key") == {"decision": "deny"}
    assert hook.clients() == ["nscurl", "curl"]


@pytest.mark.parametrize("failure, reason", [
    (TimeoutExpired("nscurl", 20), "no answer in "), (PermissionError(13, "blocked"), "could not start, errno 13"),
    (RuntimeError("unexpected"), "no answer in "), ((0, b""), "nscurl: no reply (no error code)"),
    (REFUSED, "NSURLErrorDomain Code=-1004"), (nscurl_reply(b"", b"403 Forbidden"), "nscurl: HTTP/1.1 403 (no error code)"),
    (nscurl_reply(b"", error=LOST + b' "https://private.example" ' + LOST), "nscurl: incomplete reply (NSURLErrorDomain Code=-1005)")])
def test_a_mac_where_nscurl_fails_pays_for_it_once_and_logs_why(hook, failure, reason):
    hook.replies[:] = [failure, (0, DENY), (0, DENY)]
    for _ in range(2):
        assert hook.module.send_to_hook_api({"a": 1}, "key") == {"decision": "deny"}
    assert hook.clients() == ["nscurl", "curl", "curl"]
    [logged] = [call for call in hook.module.log_error.call_args_list if call.args[1] == "nscurl"]
    assert logged.args[0].startswith("nscurl failed, so curl only for an hour: " + reason)
    assert "private.example" not in logged.args[0]
    assert logged.kwargs == ({"report_to_gateway": False} if hook.checks_once else {})


def test_the_logged_reason_is_never_an_earlier_send_s(hook):
    hook.replies[:] = [nscurl_reply(), (0, DENY)]
    send = lambda: hook.module.send_to_hook_api({"a": 1}, "key")
    assert send() == {"decision": "deny"}
    with mock.patch.object(hook.module, "_check_pause_can_be_saved", side_effect=PermissionError(13, "read-only")):
        assert send() == {"decision": "deny"}
    assert hook.clients() == ["nscurl", "curl"]
    assert hook.module.log_error.call_args.args[0].endswith(": could not start, errno 13")


def test_a_gateway_outage_does_not_pause_nscurl(hook):
    curls = 1 if hook.checks_once else 2
    hook.replies[:] = [REFUSED] + [(7, b"")] * curls + [nscurl_reply()]
    assert hook.module.send_to_hook_api({"a": 1}, "key") == {}
    hook.module._nscurl_failed = False  # as in the next hook process
    assert hook.module.send_to_hook_api({"a": 1}, "key") == {"decision": "deny"}
    assert hook.clients() == ["nscurl"] + ["curl"] * curls + ["nscurl"]


@pytest.mark.parametrize("status", [b"500 Error", b"503 Busy", b"429 Slow Down", b"408 Timeout"])
def test_a_busy_gateway_does_not_pause_nscurl(hook, status):
    curl = [] if hook.checks_once else [(0, DENY)]
    hook.replies[:] = [nscurl_reply(b"", status)] + curl + [nscurl_reply()]
    assert hook.module.send_to_hook_api({"a": 1}, "key") == ({"decision": "deny"} if curl else {})
    assert hook.module.send_to_hook_api({"a": 1}, "key") == {"decision": "deny"}
    assert hook.clients() == ["nscurl"] + ["curl"] * len(curl) + ["nscurl"]


def test_a_pause_lasts_an_hour_and_a_new_failure_starts_another(hook):
    hook.replies[:] = [(0, b""), (0, DENY)] * 2 + [(0, DENY)]
    for minutes, clients in ((61, ["nscurl", "curl"]), (59, ["nscurl", "curl"]), (0, ["curl"])):
        hook.calls.clear()
        assert hook.module.send_to_hook_api({"a": 1}, "key") == {"decision": "deny"}
        assert hook.clients() == clients
        old = time.time() - minutes * 60
        os.utime(hook.state / "paused", (old, old))


def test_without_a_place_to_save_a_pause_nscurl_is_never_started(hook, monkeypatch):
    hook.state.mkdir(parents=True)
    for folder in ("/dev/null/x", str(hook.state)):  # one that cannot exist, one that takes no new file
        monkeypatch.setattr(hook.module, "NSCURL_DIR", folder)
        hook.calls.clear()
        hook.replies[:] = [(0, DENY)] * 2
        mkstemp = hook.module.tempfile.mkstemp

        def read_only(*args, dir=None, **kwargs):
            if dir == folder:
                raise PermissionError("read-only")
            return mkstemp(*args, dir=dir, **kwargs)

        with mock.patch.object(hook.module.tempfile, "mkstemp", read_only):
            for _ in range(2):
                assert hook.module.send_to_hook_api({"a": 1}, "key") == {"decision": "deny"}
        assert hook.clients() == ["curl", "curl"]


@pytest.mark.skipif(os.name == "nt", reason="named pipes are a Unix file type")
def test_a_pause_that_is_a_named_pipe_never_blocks_the_hook(hook):
    hook.state.mkdir(parents=True)
    os.mkfifo(hook.state / "paused")
    old = time.time() - 3 * 86400
    os.utime(hook.state / "paused", (old, old))
    hook.replies[:] = [(0, DENY)]
    assert hook.module.send_to_hook_api({"a": 1}, "key") == {"decision": "deny"}
    assert hook.clients() == ["curl"]


# One hook run: an eligible Mac whose nscurl sends nothing back, and a curl that is answered.
ONE_HOOK = """
import importlib.util, os, sys, types
spec = importlib.util.spec_from_file_location("hook", sys.argv[1])
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)
sys.platform = "darwin"
os.uname = lambda: types.SimpleNamespace(release="25.0.0")
hook.NSCURL_PATH = sys.argv[2]
hook._system_proxy_configured = lambda: False
hook.get_nscurl_enabled = lambda: True
hook.time.sleep = lambda seconds: None
hook.RUNNING_CLOUD = False
sys.exit(hook.send_to_hook_api({"a": 1}, "key") != {"decision": "deny"})
"""


@pytest.mark.skipif(os.name == "nt", reason="the stand-ins are shell scripts")
@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize("paused, expected", [
    ("usable", ["nscurl", "curl", "curl", "curl"]), ("a folder", ["curl"] * 3), ("locked", ["curl"] * 3)])
def test_the_next_hook_process_never_pays_for_nscurl_again(tmp_path, tool, paused, expected):
    """Where `paused` cannot be replaced, a new file beside it still can be made, which must not be enough."""
    state, log = tmp_path / ".unbound" / "nscurl", tmp_path / "log"
    state.mkdir(parents=True)
    if paused == "a folder":
        (state / "paused").mkdir()
        os.utime(state / "paused", (0, 0))
    if paused == "locked":
        if not shutil.which("chflags"):
            pytest.skip("needs macOS file flags")
        (state / "paused").touch()
        os.utime(state / "paused", (0, 0))
        subprocess.run(["chflags", "uchg", str(state / "paused")], check=True)
    for name, reply in (("nscurl", ""), ("curl", DENY.decode())):
        client = tmp_path / "bin" / name
        client.parent.mkdir(exist_ok=True)
        client.write_text(f"#!/bin/sh\ncat >/dev/null </dev/null\necho {name} >> '{log}'\nprintf '%s' '{reply}'\n")
        client.chmod(0o755)
    hook_file = Path(__file__).resolve().parent.parent / tool / "unbound.py"
    env = {"HOME": str(tmp_path), "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "UNBOUND_GATEWAY_URL": URL}
    try:
        for _ in range(3):
            subprocess.run([sys.executable, "-c", ONE_HOOK, str(hook_file), str(tmp_path / "bin" / "nscurl")],
                           env=env, check=True, timeout=30)
        assert log.read_text().split() == expected
    finally:
        if paused == "locked":
            subprocess.run(["chflags", "nouchg", str(state / "paused")], check=True)


# One prompt through the hook's own entry point, as the tool runs it on an eligible Mac.
ONE_PROMPT = ONE_HOOK.split("hook.get_nscurl_enabled")[0] + "hook.RUNNING_CLOUD = False\nhook.main()\n"
PROMPT_EVENTS = {"cursor": "beforeSubmitPrompt"}


@pytest.mark.skipif(os.name == "nt", reason="the stand-ins are shell scripts")
@pytest.mark.parametrize("tool", TOOLS)
def test_the_org_switch_turns_nscurl_on_and_off_from_the_next_prompt(tmp_path, tool):
    log, reply = tmp_path / "log", tmp_path / "reply"
    (tmp_path / "bin").mkdir()
    for name, head in (("nscurl", "HTTP/1.1 200 OK\\n\\n"), ("curl", "")):
        client = tmp_path / "bin" / name
        client.write_text(f"""#!/bin/sh
case "$*" in *{URL}/v1/hooks/pretool*) echo {name} >> '{log}';; esac
printf '{head}'; cat '{reply}'
""")
        client.chmod(0o755)
    hook_file = Path(__file__).resolve().parent.parent / tool / "unbound.py"
    env = {"HOME": str(tmp_path), "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
           "UNBOUND_GATEWAY_URL": URL, "UNBOUND_DEVICE_TOKEN": "key"}
    event = {"hook_event_name": PROMPT_EVENTS.get(tool, "UserPromptSubmit"), "session_id": "s",
             "conversation_id": "s", "generation_id": "g", "prompt": "hello", "cwd": str(tmp_path)}
    if tool == "antigravity/hooks":
        event = {"hookEventName": "PreInvocation", "conversationId": "s", "invocationNum": 0, "lastUserInput": "hello"}
    if tool == "augment/hooks":  # it has no prompt hook
        event.update(hook_event_name="PreToolUse", tool_name="launch-process", tool_input={"command": "ls"})
    event = json.dumps(event)

    def prompt(**switch):
        log.write_text("")
        reply.write_text(json.dumps({"decision": "allow", **switch}))
        subprocess.run([sys.executable, "-c", ONE_PROMPT, str(hook_file), str(tmp_path / "bin" / "nscurl")],
                       input=event, text=True, env=env, check=True, timeout=30, capture_output=True)
        return log.read_text().split()

    assert prompt(policy_check_failure_action="allow") == ["nscurl"]  # nothing saved yet
    assert prompt(nscurl_enabled=False) == ["nscurl"]  # other settings saved, the switch still unknown
    assert prompt(nscurl_enabled=True) == ["curl"]
    assert prompt() == ["nscurl"]  # a reply without the switch keeps the last answer
    assert prompt(nscurl_enabled=False) == ["nscurl"]
    assert prompt() == ["curl"]
    assert prompt(nscurl_enabled=True) == ["curl"]
    assert prompt(repo_policies=[]) == ["nscurl"]  # a refresh from a gateway rolled back to before the switch
    assert prompt() == ["curl"]


REPO_REPORT = "hook._repo_gate_post('{}', 'key')"
ERROR_REPORT = "hook._should_report = lambda: True; hook.report_error_to_gateway('boom', 'general', 'key')"
NSCURL_HANGS = """send = hook._post_with_nscurl
def hang(*args):
    send(*args)
    raise hook.subprocess.TimeoutExpired("nscurl", 10)
hook._post_with_nscurl = hang
"""
NEVER_SENT = "echo 'Error Domain=NSURLErrorDomain Code=-1004' >&2"


@pytest.mark.skipif(os.name == "nt", reason="the stand-ins are shell scripts")
@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize("report, nscurl, expected", [
    (REPO_REPORT, "printf 'HTTP/1.1 200 OK\\n\\n'", ["nscurl"]),
    (ERROR_REPORT, "printf 'HTTP/1.1 200 OK\\n\\n'", ["nscurl"]),
    (REPO_REPORT, NEVER_SENT, ["nscurl", "curl"]),
    (REPO_REPORT, ":", ["nscurl", "curl"]),
    (REPO_REPORT, "printf 'HTTP/1.1 307 Moved\\n\\n'", ["nscurl", "curl"]),
    (NSCURL_HANGS + REPO_REPORT, ":", ["nscurl", "curl"]),
    (REPO_REPORT, "printf 'HTTP/1.1 500 Error\\n\\n'", ["nscurl"]),
    ("hook._nscurl_failed = True; " + REPO_REPORT, ":", ["curl"]),
    ("hook.get_nscurl_enabled = lambda: False; " + REPO_REPORT, ":", ["curl"])])
def test_a_background_report_never_holds_the_hook_and_is_not_lost(tmp_path, tool, report, nscurl, expected):
    if tool in KEY_OFF_ARGV and report == ERROR_REPORT:
        pytest.skip("waits for its error report")
    log, release, state = tmp_path / "log", tmp_path / "release", tmp_path / ".unbound" / "nscurl"
    log.touch()
    (tmp_path / "bin").mkdir()
    for name, reply in (("nscurl", nscurl), ("curl", ":")):
        client = tmp_path / "bin" / name
        client.write_text(f"#!/bin/sh\nuntil [ -e '{release}' ]; do sleep 0.05; done\n"
                          f"echo {name} >> '{log}'\necho \"$*\" >> '{tmp_path / 'argv'}'\n{reply}\n")
        client.chmod(0o755)
    hook_file = Path(__file__).resolve().parent.parent / tool / "unbound.py"
    code = ONE_HOOK.split("sys.exit")[0] + report + "\nprint('answered')\n"
    env = {"HOME": str(tmp_path), "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "UNBOUND_GATEWAY_URL": URL}
    try:
        # Returns only once the hook has exited and nothing still holds its output open.
        run = subprocess.run([sys.executable, "-c", code, str(hook_file), str(tmp_path / "bin" / "nscurl")],
                             env=env, capture_output=True, text=True, timeout=30)
        assert (run.stdout, run.stderr, run.returncode, log.read_text()) == ("answered\n", "", 0, "")
    finally:
        release.touch()
    deadline = time.time() + 15
    while time.time() < deadline and (log.read_text().split() != expected or list(state.glob("body-*"))):
        time.sleep(0.05)
    time.sleep(0.3)
    assert log.read_text().split() == expected
    assert not list(state.glob("body-*"))
    paused = state / "paused"
    assert (paused.exists() and time.time() - paused.stat().st_mtime < 60) is (expected == ["nscurl", "curl"])
    if tool in KEY_OFF_ARGV and "nscurl" in expected:
        assert "Bearer" not in (tmp_path / "argv").read_text()


@pytest.mark.parametrize("replies, clients", [
    ([nscurl_reply(b"")], ["nscurl"]), ([REFUSED, (0, b"")], ["nscurl", "curl"]),
    ([nscurl_reply(b"", b"500 Error")], ["nscurl"])])
def test_an_error_report_that_is_waited_for_uses_it_too(hook, monkeypatch, replies, clients):
    if not hook.checks_once:
        pytest.skip("sends error reports in the background")
    monkeypatch.setattr(hook.module, "_should_report", lambda: True)
    hook.replies[:] = replies
    hook.module.report_error_to_gateway("boom", "general", "key")
    assert hook.clients() == clients
    assert hook.calls[0][1][-1] == URL + "/v1/hooks/errors"


def test_a_check_after_an_error_report_nscurl_hung_on_goes_straight_to_curl(hook, monkeypatch):
    if not hook.checks_once:
        pytest.skip("sends error reports in the background")
    monkeypatch.setattr(hook.module, "_should_report", lambda: True)
    hook.replies[:] = [TimeoutExpired("nscurl", 10), (0, DENY)]
    hook.module.report_error_to_gateway("boom", "general", "key")
    assert hook.module.send_to_hook_api({"a": 1}, "key") == {"decision": "deny"}
    assert hook.clients() == ["nscurl", "curl"]
    assert hook.module._nscurl_paused()


PLAN = b'{"install": [], "remove": ["old"]}'


@pytest.mark.parametrize("first", [
    None, REFUSED, TimeoutExpired("nscurl", 10), PermissionError("blocked"), (0, b""), nscurl_reply(b""),
    nscurl_reply(b"", b"401 No"), nscurl_reply(b"", b"302 Found"), nscurl_reply(b'{"install": ['),
    nscurl_reply(b"<html>"), nscurl_reply(b"[]"),
    (255, b"", b"Can't deserialize effective configuration from path 'x', no error")])
def test_a_skill_sync_uses_it_and_falls_back_to_curl(hook, first):
    if not hasattr(hook.module, "_skill_sync_with_nscurl"):
        pytest.skip("syncs no skills, or sends them as every other request")
    curl_plan = PLAN + b"\n200" if hook.checks_once else PLAN  # antigravity's curl prints the status too
    hook.replies[:] = [first, (0, curl_plan)] if first else [nscurl_reply(PLAN)]
    assert hook.module._request_skill_sync("key", {"installed": []}) == json.loads(PLAN)
    assert hook.clients() == ["nscurl"] + (["curl"] if first else [])
    _, argv, body = hook.calls[0]
    assert "--effective-configuration-read" in argv and "Content-Type: application/json" in argv
    assert json.loads(body) == {"installed": []}
    assert os.listdir(hook.state) == ["paused"]


def test_a_skill_plan_over_4_mb_is_refused_unparsed(hook, monkeypatch):
    if not hasattr(hook.module, "_skill_sync_with_nscurl"):
        pytest.skip("syncs no skills, or sends them as every other request")
    parsed, loads = [], json.loads
    monkeypatch.setattr(hook.module.json, "loads", lambda text, **kwargs: parsed.append(len(text)) or loads(text, **kwargs))
    plan = b'{"install": [], "remove": [], "x": "' + b"y" * 4 * 1024 * 1024 + b'"}'
    hook.replies[:] = [nscurl_reply(plan, headers=b"Content-Length: %d\n" % len(plan))]
    assert hook.module._request_skill_sync("key", {}) is None
    assert hook.clients() == ["nscurl"]
    assert max(parsed, default=0) < 4 * 1024 * 1024


@pytest.mark.parametrize("reply, clients, logged", [
    (nscurl_reply(b""), ["nscurl"], False), (nscurl_reply(b"", b"500 Error"), ["nscurl"], True)])
def test_the_mcp_diagnostic_uses_it_too(hook, reply, clients, logged):
    if "claude-code" not in hook.module.__file__:
        pytest.skip("only claude-code uploads it with curl")
    hook.replies[:] = [reply]
    hook.module._upload_mcp_diagnostic({"server": "x"}, "key")
    assert hook.clients() == clients
    assert hook.module.log_error.called is logged


@pytest.mark.parametrize("reply, resent", [
    (nscurl_reply(b"{}"), False), (nscurl_reply(b"", b"500 Error"), True), (REFUSED, True),
    (TimeoutExpired("nscurl", 30), True), (None, True)])
def test_copilots_mcp_diagnostic_uses_it_and_falls_back_to_python(hook, reply, resent):
    if "copilot" not in hook.module.__file__:
        pytest.skip("only copilot uploads it with python")
    hook.replies[:] = [reply] if reply else []
    with mock.patch.object(hook.module.urllib.request, "build_opener") as opener, \
         mock.patch.object(hook.module, "get_nscurl_enabled", return_value=bool(reply)):
        hook.module._upload_mcp_diagnostic({"server": "x"}, "key")
    assert hook.clients() == (["nscurl"] if reply else [])
    assert opener.return_value.open.called is resent


def test_saving_a_pause_does_not_depend_on_replacing_a_file(hook):
    hook.replies[:] = [(0, b""), (0, DENY), (0, DENY)]
    with mock.patch.object(hook.module.os, "replace", side_effect=PermissionError("read-only")):
        for _ in range(2):
            assert hook.module.send_to_hook_api({"a": 1}, "key") == {"decision": "deny"}
    assert hook.clients() == ["nscurl", "curl", "curl"]


def test_a_pause_lost_after_the_check_changes_no_answer_and_the_next_failure_saves_it(hook):
    """The one gap left: storage that breaks while nscurl runs. The next hook tries nscurl once more."""
    hook.replies[:] = [nscurl_reply(), (0, b""), (0, DENY), (0, b""), (0, DENY), (0, DENY)]
    send = lambda: hook.module.send_to_hook_api({"a": 1}, "key")
    assert send() == {"decision": "deny"}
    with mock.patch.object(hook.module.os, "utime", side_effect=OSError("disk error")):
        assert send() == {"decision": "deny"}
    assert [send(), send()] == [{"decision": "deny"}] * 2
    assert hook.clients() == ["nscurl", "nscurl", "curl", "nscurl", "curl", "curl"]


def test_checking_that_a_pause_can_be_saved_keeps_one_another_hook_just_saved(hook):
    hook.state.mkdir(parents=True)
    hook.module._check_pause_can_be_saved()
    assert not hook.module._nscurl_paused()
    hook.module._pause_nscurl()
    hook.module._check_pause_can_be_saved()
    assert hook.module._nscurl_paused()


@pytest.mark.parametrize("first", [
    (0, b""), (-9, b""), (0, b"", LOST), TimeoutExpired("nscurl", 20), nscurl_reply(b"", error=LOST),
    nscurl_reply(b"", b"500 Error"), nscurl_reply(b"", b"302 Found")])
@pytest.mark.parametrize("send, attempts, failed", [
    (lambda module: module.send_to_hook_api({"a": 1}, "key"), 2, {}),
    (lambda module: module.send_to_api({"a": 1}, "key"), 3, False)])
def test_a_request_that_may_have_arrived_is_sent_no_more_often_than_on_staging(hook, first, send, attempts, failed):
    """And when curl fails too, the answer is what it is today."""
    hook.replies[:] = [first] + [(7, b"")] * 5
    assert send(hook.module) == failed
    if attempts == 2 and hook.checks_once and not isinstance(first, TimeoutExpired) and b"500 Error" in first[1]:
        attempts = 1  # a lost reply is the one case sent twice where a check is otherwise sent once
    assert hook.clients() == ["nscurl"] + ["curl"] * (attempts - 1)
    assert not hook.module._nscurl_paused()


@pytest.mark.parametrize("first", [REFUSED, PermissionError("blocked"), (0, b"", b"_kCFStreamErrorCodeKey=-2106")])
def test_a_request_that_never_left_keeps_every_curl_attempt(hook, first):
    hook.replies[:] = [first, (7, b""), (0, DENY)]
    answer = hook.module.send_to_hook_api({"a": 1}, "key")
    if hook.checks_once:
        assert (answer, hook.clients()) == ({}, ["nscurl", "curl"])
    else:
        assert (answer, hook.clients()) == ({"decision": "deny"}, ["nscurl", "curl", "curl"])


@pytest.mark.parametrize("nscurl, curl, answer", [
    ("hangs", (0, DENY), {"decision": "deny"}), (nscurl_reply(), "hangs", {"decision": "deny"}),
    (nscurl_reply(), (7, b""), {"decision": "deny"}), ("hangs", "hangs", {}),
    (nscurl_reply(), (0, DENY), {"decision": "deny"})])
def test_a_check_slow_on_nscurl_takes_the_first_answer_of_the_two(hook, monkeypatch, nscurl, curl, answer):
    """A slow deny still counts, and curl asks again with its usual time limit, or all Augment leaves of it."""
    if not hook.checks_once:
        pytest.skip("curl gets the second attempt")
    augment = hasattr(hook.module, "PRETOOL_LAST_MOMENT")
    if augment:
        monkeypatch.setattr(hook.module, "PRETOOL_LAST_MOMENT", 1013)
    monkeypatch.setattr(hook.module, "NSCURL_CHECK_PATIENCE", 0.5)
    now, limits, run = [1000.0], [], hook.module.subprocess.run
    curl_asked, over = threading.Event(), threading.Event()

    def slow(argv, **kwargs):
        if argv[0].endswith("scutil"):
            return run(argv, **kwargs)
        limits.append(kwargs["timeout"])
        if argv[0] == hook.module.NSCURL_PATH:
            now[0] = 1003.0
            curl_asked.wait(10)
            over.wait(0.3)  # a curl that fails is heard first
        else:
            curl_asked.set()
        if (nscurl if argv[0] == hook.module.NSCURL_PATH else curl) == "hangs":
            over.wait(1)
            now[0] = 1012.0
            raise TimeoutExpired(argv[0], kwargs["timeout"])
        return run(argv, **kwargs)

    hook.replies[:] = [reply for reply in (curl, nscurl) if reply != "hangs"]
    with mock.patch.object(hook.module.time, "monotonic", lambda: now[0]), \
         mock.patch.object(hook.module.subprocess, "run", slow):
        before = set(threading.enumerate())
        assert hook.module.send_to_hook_api({"a": 1}, "key") == answer
        over.set()
        for thread in set(threading.enumerate()) - before:
            thread.join()
    assert limits == [12, 10 if augment else 12]
    assert hook.module._nscurl_paused() is (nscurl == "hangs")  # a slow gateway says nothing against nscurl
    assert os.listdir(hook.state) == ["paused"]


def test_a_check_nscurl_never_sent_leaves_curl_the_rest_of_the_time_limit(hook):
    if not hook.checks_once:
        pytest.skip("only a check sent once shares its time limit")
    now, limits, run = [1000.0], [], hook.module.subprocess.run

    def refuse(argv, **kwargs):
        if not argv[0].endswith("scutil"):
            limits.append(kwargs["timeout"])
            now[0] += 3
        return run(argv, **kwargs)

    hook.replies[:] = [REFUSED, (0, DENY)]
    with mock.patch.object(hook.module.time, "monotonic", lambda: now[0]), \
         mock.patch.object(hook.module.subprocess, "run", refuse):
        assert hook.module.send_to_hook_api({"a": 1}, "key") == {"decision": "deny"}
    assert limits == [12, 9]


def test_a_check_nscurl_never_sent_is_not_asked_twice_when_the_gateway_is_slow(hook, monkeypatch):
    if not hook.checks_once:
        pytest.skip("only these ask curl beside a slow nscurl")
    monkeypatch.setattr(hook.module, "NSCURL_CHECK_PATIENCE", 0.1)
    run = hook.module.subprocess.run

    def slow_gateway(argv, **kwargs):
        reply = run(argv, **kwargs)
        if argv[0] == "curl":
            threading.Event().wait(0.5)
        return reply

    hook.replies[:] = [REFUSED, (0, DENY)]
    with mock.patch.object(hook.module.subprocess, "run", slow_gateway):
        assert hook.module.send_to_hook_api({"a": 1}, "key") == {"decision": "deny"}
    assert hook.clients() == ["nscurl", "curl"]


@pytest.mark.parametrize("moment", ["not started yet", "just failed"])
def test_curl_is_asked_when_nscurl_was_not_waiting_as_its_patience_ran_out(hook, monkeypatch, moment):
    if not hook.checks_once:
        pytest.skip("only these ask curl beside a slow nscurl")
    monkeypatch.setattr(hook.module, "NSCURL_CHECK_PATIENCE", 0.2)
    run, post, curl_asked = hook.module.subprocess.run, hook.module._post_with_nscurl, threading.Event()

    def delayed(*args):
        if moment == "just failed":
            result = post(*args)
            threading.Event().wait(0.3)
            return result
        threading.Event().wait(0.3)
        return post(*args)

    def client(argv, **kwargs):
        if argv[0] == hook.module.NSCURL_PATH and moment == "not started yet":
            curl_asked.wait(2)
            raise TimeoutExpired(argv[0], kwargs["timeout"])
        if argv[0] == "curl":
            curl_asked.set()
        return run(argv, **kwargs)

    hook.replies[:] = [(0, DENY)] if moment == "not started yet" else [(0, b""), (0, DENY)]
    monkeypatch.setattr(hook.module, "_post_with_nscurl", delayed)
    before = set(threading.enumerate())
    with mock.patch.object(hook.module.subprocess, "run", client):
        assert hook.module.send_to_hook_api({"a": 1}, "key") == {"decision": "deny"}
        for thread in set(threading.enumerate()) - before:
            thread.join()
    assert hook.clients().count("curl") == 1


@pytest.mark.parametrize("error", [b"Can't read effective configuration from path 'x'",
                                   b"Can't deserialize effective configuration from path 'x', no error"])
def test_a_key_file_nscurl_cannot_read_sends_with_curl(hook, error):
    hook.replies[:] = [(255, b"", error), (0, DENY)]
    assert hook.module.send_to_hook_api({"a": 1}, "key") == {"decision": "deny"}
    assert hook.clients() == ["nscurl", "curl"]


@pytest.mark.parametrize("body", [b'{"decision":}', b"{", b"[1,"])
def test_a_complete_reply_that_is_not_json_is_not_sent_again(hook, body):
    hook.replies[:] = [nscurl_reply(body, headers=b"Content-Length: %d\n" % len(body)), (0, DENY)]
    assert hook.module.send_to_hook_api({"a": 1}, "key") == {}
    assert hook.clients() == ["nscurl"]


@pytest.mark.parametrize("answer", [ALLOW, DENY])
@pytest.mark.parametrize("headers", [b"", b"Content-Length: 21\n", b"Content-Encoding: gzip\nContent-Length: 900\n"])
def test_a_complete_answer_is_final(hook, answer, headers):
    answer = answer.ljust(21)
    hook.replies[:] = [nscurl_reply(answer, headers=headers)]
    assert hook.module.send_to_hook_api({"a": 1}, "key") == json.loads(answer)
    assert hook.clients() == ["nscurl"]


@pytest.mark.parametrize("headers", [b"", b"Content-Length: 0\n"])
def test_an_accepted_check_is_never_sent_again(hook, headers):
    hook.replies[:] = [nscurl_reply(b"", headers=headers)]
    assert hook.module.send_to_hook_api({"a": 1}, "key") == {}
    assert hook.clients() == ["nscurl"]


def test_the_approval_poll_and_upload_use_it_too(hook):
    hook.replies[:] = [nscurl_reply(b'{"decision": "allow"}'), nscurl_reply(b"")]
    assert hook.module.poll_approval_status("key", ["p"], "app", timeout=5) == "approved"
    assert hook.module.send_to_api({"a": 1}, "key") is True
    assert hook.clients() == ["nscurl", "nscurl"]


def test_an_augment_upload_leaves_curl_time_before_the_stop_hook_is_killed(hook):
    if "augment" not in hook.module.__file__:
        pytest.skip("only augment ends a Stop hook at 10 seconds")
    limits, run = [], hook.module.subprocess.run

    def timed(argv, **kwargs):
        if not argv[0].endswith("scutil"):
            limits.append(kwargs["timeout"])
        return run(argv, **kwargs)

    hook.replies[:] = [TimeoutExpired("nscurl", 5), (0, b""), (0, b"")]
    with mock.patch.object(hook.module.subprocess, "run", timed):
        assert hook.module.send_to_api({"a": 1}, "key") is True
        assert hook.module.send_to_api({"a": 1}, "key") is True  # paused by now, so curl keeps the whole limit
    assert hook.clients() == ["nscurl", "curl", "curl"]
    assert limits == [5, 10, 10]


def test_an_augment_upload_nscurl_never_sent_leaves_curl_the_whole_limit(hook):
    if "augment" not in hook.module.__file__:
        pytest.skip("only augment ends a Stop hook at 10 seconds")
    limits, run = [], hook.module.subprocess.run

    def timed(argv, **kwargs):
        if not argv[0].endswith("scutil"):
            limits.append(kwargs["timeout"])
        return run(argv, **kwargs)

    hook.replies[:] = [REFUSED, (0, b"")]
    with mock.patch.object(hook.module.subprocess, "run", timed):
        assert hook.module.send_to_api({"a": 1}, "key") is True
    assert hook.clients() == ["nscurl", "curl"]
    assert limits[0] == 5 and 9 < limits[1] <= 10


def test_an_augment_error_report_leaves_time_for_the_check_after_it(hook, monkeypatch):
    if "augment" not in hook.module.__file__:
        pytest.skip("only augment ends a PreToolUse hook at 15 seconds")
    monkeypatch.setattr(hook.module, "_should_report", lambda: True)
    limits, run = [], hook.module.subprocess.run

    def timed(argv, **kwargs):
        if not argv[0].endswith("scutil"):
            limits.append(kwargs["timeout"])
        return run(argv, **kwargs)

    hook.replies[:] = [TimeoutExpired("nscurl", 2), (0, DENY)]
    with mock.patch.object(hook.module.subprocess, "run", timed):
        hook.module.report_error_to_gateway("boom", "general", "key")
        assert hook.module.send_to_hook_api({"a": 1}, "key") == {"decision": "deny"}
    assert hook.clients() == ["nscurl", "curl"]
    assert limits[0] <= 2 and limits[1] == 12


def test_an_older_mac_sends_exactly_as_before(hook):
    hook.replies[:] = [(0, DENY)]
    with mock.patch.object(hook.module.os, "uname", return_value=mock.Mock(release="24.6.0"), create=True):
        assert hook.module.send_to_hook_api({"a": 1}, "key") == {"decision": "deny"}
    if hook.checks_once:
        (client, argv, body), = hook.calls
        at = next(i for i, arg in enumerate(argv) if arg.startswith("@/"))  # the auth header's private file
        assert (client, argv[:at - 1] + argv[at + 1:], body) == (
            "curl", ["curl", "-fsSL", "-X", "POST", "-H", "Content-Type: application/json", "--data-binary", "@-",
                     URL + "/v1/hooks/pretool"], b'{"a": 1}')
        return
    assert hook.calls == [("curl", ["curl", "-fsSL", "-X", "POST", "-H", "Authorization: Bearer key",
                                    "-H", "Content-Type: application/json", "--data-binary", "@-",
                                    URL + "/v1/hooks/pretool"], b'{"a": 1}')]


def test_the_copilot_cloud_sandbox_keeps_its_own_curl(hook, monkeypatch):
    if not hasattr(hook.module, "RUNNING_CLOUD"):
        pytest.skip("only copilot runs in a cloud sandbox")
    monkeypatch.setattr(hook.module, "RUNNING_CLOUD", True)
    hook.replies[:] = [(0, DENY)]
    assert hook.module.send_to_hook_api({"a": 1}, "key") == {"decision": "deny"}
    assert hook.calls[0][1][:2] == ["curl", "-q"]


# --- The setup scripts: one nscurl attempt, then curl --------------------------------------------------

SETUPS = [f"{tool}/{script}" for tool in [*TOOLS, "pi"] for script in ("setup.py", "mdm/setup.py")]
UPLOADERS = [path for path in SETUPS if path.startswith(("claude-code", "codex", "copilot"))]
ACCEPTED = nscurl_reply(b'{"api_key": "device-key"}')
MACOS_ONLY = pytest.mark.skipif(os.name == "nt", reason="nscurl is macOS only")


@pytest.fixture
def setup(request, monkeypatch, tmp_path):
    """A setup script on an eligible Mac with the switch saved on, its client processes faked from `replies`."""
    module = load_module(request.param)
    calls, replies, probes = [], [], [nscurl_reply(b"<html>", status=b"404 Not Found")]
    proxies = [b""]

    def run(argv, **kwargs):
        if argv[0].endswith("scutil"):
            return subprocess.CompletedProcess(argv, 0, proxies[0], b"")
        client, files = "curl", {}
        if argv[0] == module.NSCURL_PATH:
            client = "nscurl"
            assert "secret-key" not in " ".join(argv)
            files = {flag: os.pread(int(argv[argv.index(flag) + 1].rsplit("/", 1)[1]), 1 << 20, 0)
                     for flag in ("-T", "--effective-configuration-read") if flag in argv}
        probe = client == "nscurl" and argv[-1] == URL + "/"
        if not probe:
            calls.append(SimpleNamespace(client=client, argv=argv, files=files, timeout=kwargs["timeout"]))
        reply = (probes if probe else replies).pop(0)
        if isinstance(reply, Exception):
            raise reply
        code, out, *error = reply
        return subprocess.CompletedProcess(argv, code, out.decode() if kwargs.get("text") else out, b"".join(error))

    hooks = tmp_path / ".claude" / "hooks"
    hooks.mkdir(parents=True)
    (hooks / ".policy_cache.json").write_text('{"nscurl_enabled": true}')
    for name in (module.NSCURL_ENV, "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY", "CURL_CA_BUNDLE",
                 "SSL_CERT_FILE", "SSL_CERT_DIR", "CURL_HOME", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("pwd.getpwuid", lambda uid: SimpleNamespace(pw_dir=str(tmp_path)))
    if "mdm" in request.param:
        monkeypatch.setattr(module, "get_all_user_homes", lambda: [("someone", tmp_path), ("unreadable", tmp_path)])
        # Pi's answers come back as JSON, so a tuple arrives as a list.
        monkeypatch.setattr(module, "_run_as_user", lambda username, fn, *args, _timeout=None:
                            list(fn(*args)) if username == "someone" else None)
    monkeypatch.setattr(module, "NSCURL_PATH", sys.executable)
    monkeypatch.setattr(module.sys, "platform", "darwin")
    monkeypatch.setattr(module.os, "uname", lambda: SimpleNamespace(release="25.0.0"))
    monkeypatch.setattr(module.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(module.subprocess, "run", run)
    return SimpleNamespace(module=module, calls=calls, replies=replies, probes=probes, proxies=proxies, home=tmp_path,
                           managed="mdm" in request.param, clients=lambda: [call.client for call in calls])


def _curl_reply(body=b"ok", status=b"200"):
    return 0, body + b"\n" + status


@pytest.mark.parametrize("path", SETUPS[1:])
def test_every_setup_script_carries_the_same_sender(path):
    names = ["_saved_nscurl_switch", "_nscurl_usable", "_nscurl_config", "_run_nscurl", "_nscurl_reply", "_nscurl_first"]
    names += ["_nscurl_switch_on"] if "mdm" in path else []
    for name in names:
        assert inspect.getsource(getattr(load_module(path), name)) == \
            inspect.getsource(getattr(load_module(SETUPS[1]), name)), name


@MACOS_ONLY
@pytest.mark.parametrize("setup", SETUPS, indirect=True)
def test_setup_messages_go_out_once_over_nscurl_with_the_key_hidden(setup, monkeypatch):
    for name in ("SSL_CERT_FILE", "CURL_CA_BUNDLE", "SSL_CERT_DIR"):
        monkeypatch.setenv(name, "/company-ca.pem")
    monkeypatch.setattr("shutil.which", lambda command: "/usr/bin/curl")
    module = setup.module
    sends = [lambda: module.notify_setup_complete("secret-key", "tool", backend_url=URL)]
    if setup.managed:
        sends += [lambda: module._removal_post(URL, {}, "secret-key") == 200,
                  lambda: module.fetch_api_key_from_mdm(URL, "app", "secret-key", "serial") == "device-key"]
        if hasattr(module, "_post_hook_json"):
            sends += [lambda: module._post_hook_json(URL, {}, {"Authorization": "Bearer secret-key"})[0] == 200]
    setup.replies[:] = [ACCEPTED] * len(sends)
    assert all(send() is not False for send in sends)
    assert setup.clients() == ["nscurl"] * len(sends)
    assert all(b"secret-key" in call.files["--effective-configuration-read"] for call in setup.calls)


@MACOS_ONLY
@pytest.mark.parametrize("setup", SETUPS, indirect=True)
@pytest.mark.parametrize("failure, clients", [
    (TimeoutExpired("nscurl", 10), ["nscurl"]), (nscurl_reply(status=b"502 Bad Gateway"), ["nscurl"]),
    (nscurl_reply(b"part", headers=b"Content-Length: 9\n"), ["nscurl"]),
    (nscurl_reply(b"<html>", status=b"403 Forbidden"), ["nscurl", "curl"]), (REFUSED, ["nscurl", "curl"])])
def test_setup_complete_is_never_repeated_once_it_may_have_arrived(setup, failure, clients):
    """The backend reads a second fresh install as tampering."""
    setup.replies[:] = [failure, _curl_reply()]
    done = setup.module.notify_setup_complete("secret-key", "tool", backend_url=URL)
    assert setup.clients() == clients
    assert not setup.managed or bool(done) is (len(clients) == 2)


@MACOS_ONLY
@pytest.mark.parametrize("setup", SETUPS, indirect=True)
@pytest.mark.parametrize("reason", ["silent network", "refused", "proxy", "proxy setting", "curlrc", "old macOS", "paused",
                                    "off", "SSL_CERT_FILE", "CURL_CA_BUNDLE", "SSL_CERT_DIR"])
def test_a_mac_nscurl_does_not_suit_gives_curl_the_whole_time(setup, monkeypatch, reason):
    module, paused = setup.module, setup.home / ".unbound" / "nscurl" / "paused"
    if reason in ("silent network", "refused"):
        setup.probes[:] = [TimeoutExpired("nscurl", 12) if reason == "silent network" else REFUSED]
    elif reason == "proxy":
        monkeypatch.setenv("HTTPS_PROXY", "http://proxy")
    elif reason == "proxy setting":
        setup.proxies[:] = [b"  HTTPSEnable : 1\n"]
    elif reason == "curlrc":
        (setup.home / ".curlrc").write_text("")
    elif reason == "old macOS":
        monkeypatch.setattr(module.os, "uname", lambda: SimpleNamespace(release="24.6.0"))
    elif reason.isupper():
        monkeypatch.setenv(reason, "/company-ca.pem")
        monkeypatch.setattr("shutil.which", lambda command: "/opt/homebrew/bin/curl")
    elif reason == "paused":
        paused.parent.mkdir(parents=True)
        paused.write_text("")
    else:
        (setup.home / ".claude/hooks/.policy_cache.json").write_text('{"nscurl_enabled": false}')
    setup.replies[:] = [_curl_reply()]
    module.notify_setup_complete("secret-key", "tool", backend_url=URL)
    assert setup.clients() == ["curl"] and setup.calls[0].timeout in (10, 13)


@MACOS_ONLY
@pytest.mark.parametrize("setup", SETUPS, indirect=True)
@pytest.mark.parametrize("minutes, client", [(59, "curl"), (61, "nscurl")])
def test_setup_follows_a_pause_for_an_hour(setup, minutes, client):
    paused, started = setup.home / ".unbound" / "nscurl" / "paused", time.time() - minutes * 60
    paused.parent.mkdir(parents=True)
    paused.write_text("")
    os.utime(paused, (started, started))
    setup.replies[:] = [ACCEPTED if client == "nscurl" else _curl_reply()]
    setup.module.notify_setup_complete("secret-key", "tool", backend_url=URL)
    assert setup.clients() == [client]


@MACOS_ONLY
@pytest.mark.parametrize("setup, homes, client", [
    *[(path, ["new"], "nscurl") for path in SETUPS], *[(path, [], "nscurl") for path in SETUPS if "mdm" in path],
    *[(path, ["new", "off"], "curl") for path in SETUPS if "mdm" in path]], indirect=["setup"])
def test_setup_uses_nscurl_until_a_hook_saves_the_switch(setup, monkeypatch, homes, client):
    (setup.home / "off").mkdir()
    (setup.home / ".claude").rename(setup.home / "off" / ".claude")
    (setup.home / "off/.claude/hooks/.policy_cache.json").write_text('{"nscurl_enabled": false}')
    if setup.managed:
        monkeypatch.setattr(setup.module, "get_all_user_homes", lambda: [("someone", setup.home / name) for name in homes])
    setup.replies[:] = [ACCEPTED if client == "nscurl" else _curl_reply()]
    setup.module.notify_setup_complete("secret-key", "tool", backend_url=URL)
    assert setup.clients() == [client]


@MACOS_ONLY
@pytest.mark.parametrize("setup", UPLOADERS, indirect=True)
@pytest.mark.parametrize("status, reply", [
    (200, nscurl_reply(b"", headers=b"Content-Length: 0\n")), (204, nscurl_reply(b"", status=b"204 No Content"))])
def test_a_chat_upload_uses_nscurl_and_reads_back_its_reply(setup, status, reply):
    setup.replies[:] = [reply]
    assert setup.module._backfill_http_request(URL, "PUT", {"User-Agent": "Unbound"}, b"chats", 300) == (status, b"")
    assert setup.calls[0].files["-T"] == b"chats"
    assert "User-Agent: Unbound nscurl" in setup.calls[0].argv


@MACOS_ONLY
@pytest.mark.parametrize("setup", UPLOADERS, indirect=True)
@pytest.mark.parametrize("status", [b"302 Found", b"403 Forbidden", b"503 Service Unavailable"])
def test_curl_repeats_an_upload_nscurl_was_refused(setup, status):
    setup.replies[:] = [nscurl_reply(b"<html>", status=status), _curl_reply(), ACCEPTED]
    send = lambda: setup.module._backfill_http_request(URL, "POST", {}, b"{}", 30)[0]
    assert [send(), send()] == [200, 200]
    assert setup.clients() == ["nscurl", "curl", "nscurl"]


@MACOS_ONLY
@pytest.mark.parametrize("setup", UPLOADERS, indirect=True)
@pytest.mark.parametrize("failure", [
    REFUSED, nscurl_reply(b"part", headers=b"Content-Length: 9\n"), nscurl_reply(b'{"cut": '),
    nscurl_reply(b"{}", error=LOST), TimeoutExpired("nscurl", 30), OSError("no nscurl")])
def test_curl_takes_over_the_run_once_nscurl_gets_no_whole_reply(setup, failure):
    setup.replies[:] = [failure, _curl_reply(), _curl_reply()]
    send = lambda: setup.module._backfill_http_request(URL, "POST", {"Authorization": "Bearer secret-key"}, b"{}", 30)
    assert [send(), send()] == [(200, b"ok")] * 2
    assert setup.clients() == ["nscurl", "curl", "curl"]


@MACOS_ONLY
@pytest.mark.parametrize("setup", UPLOADERS, indirect=True)
@pytest.mark.parametrize("method, limits", [("PUT", ("240", 260)), ("POST", ("300", 1160))])
def test_curl_only_has_the_time_nscurl_left_an_upload(setup, monkeypatch, method, limits):
    clock = iter([0.0] + [60.0] * 9)
    monkeypatch.setattr(setup.module.time, "monotonic", lambda: next(clock))
    setup.replies[:] = [REFUSED, _curl_reply()]
    setup.module._backfill_http_request(URL, method, {}, b"chats", 300)
    curl = setup.calls[1]
    assert (curl.argv[curl.argv.index("--max-time") + 1], curl.timeout) == limits


@MACOS_ONLY
def test_setup_follows_the_switch_the_last_hook_saved(tmp_path):
    read = load_module(SETUPS[0])._saved_nscurl_switch
    assert read(tmp_path) == (0.0, True)
    for age, folder, saved in ((2, ".claude/hooks", '{"nscurl_enabled": true}'), (1, ".codex/hooks", "{}"),
                               (0, ".cursor/hooks", "not json")):
        (tmp_path / folder).mkdir(parents=True)
        cache = tmp_path / folder / ".policy_cache.json"
        cache.write_text(saved)
        os.utime(cache, (1000 - age, 1000 - age))
    assert read(tmp_path) == (998.0, True)  # a cache without the switch says nothing about it
    (tmp_path / ".codex/hooks/.policy_cache.json").write_text('{"nscurl_enabled": false}')
    os.utime(tmp_path / ".codex/hooks/.policy_cache.json", (999, 999))
    assert read(tmp_path) == (999.0, False)
    os.utime(tmp_path / ".claude/hooks/.policy_cache.json", (2000, 2000))
    assert read(tmp_path) == (2000.0, True)
    os.unlink(tmp_path / ".cursor/hooks/.policy_cache.json")
    os.mkfifo(tmp_path / ".cursor/hooks/.policy_cache.json")
    assert read(tmp_path) == (2000.0, True)
