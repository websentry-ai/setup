"""nscurl on eligible Macs, today's curl everywhere else, for every hook that sends with it.

Each hook ships as one file, so the transport is copied into each. The detailed cases run
against claude-code in tests/claude_code/hooks/test_pretool_mcp.py; the first test here
keeps the copies equal to it, the rest drive each hook's own calls."""

import inspect
import json
import os
from subprocess import TimeoutExpired
from types import SimpleNamespace
from unittest import mock

import pytest

from tests.conftest import tool_module

TOOLS = ["claude-code/hooks", "codex/hooks", "cursor", "copilot/hooks"]
URL = "https://gateway.example"
DENY = b'{"decision": "deny"}'


def nscurl_reply(body=DENY, status=b"200 OK", headers=b"", error=b""):
    return 0, b"HTTP/1.1 " + status + b"\n" + headers + b"\n" + body, error


LOST = b'Load failed with error: Error Domain=NSURLErrorDomain Code=-1005 "The network connection was lost."'


@pytest.fixture(params=TOOLS)
def hook(request, monkeypatch, tmp_path):
    """The hook on an eligible Mac, its client processes faked from `replies` in order."""
    module = tool_module(request.param)
    for name in module.PROXY_ENV_NAMES + module.CERT_ENV_NAMES + ("XDG_CONFIG_HOME",):
        monkeypatch.delenv(name, raising=False)
    calls, replies = [], []

    def run(argv, **kwargs):
        if argv[0].endswith("scutil"):
            return module.subprocess.CompletedProcess(argv, 0, b"", b"")
        client = "nscurl" if argv[0] == module.NSCURL_PATH else "curl"
        if client == "nscurl":
            with open(argv[argv.index("-T") + 1], "rb") as handle:
                body = handle.read()
        else:
            body = kwargs["input"]
        calls.append((client, argv, body))
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        code, out, *error = reply
        return module.subprocess.CompletedProcess(argv, code, out, b"".join(error))

    monkeypatch.setattr(module, "NSCURL_PATH", module.sys.executable)
    monkeypatch.setattr(module, "NSCURL_PAUSE_PATH", str(tmp_path / "state" / "nscurl-paused"))
    monkeypatch.setattr(module, "_nscurl_failed", False)
    monkeypatch.setattr(module, "UNBOUND_GATEWAY_URL", URL)
    monkeypatch.setattr(module, "_transfer_curlrc", lambda env: None)
    monkeypatch.setattr(module, "log_error", mock.Mock())
    if hasattr(module, "RUNNING_CLOUD"):
        monkeypatch.setattr(module, "RUNNING_CLOUD", False)
    with mock.patch.object(module.sys, "platform", "darwin"), \
         mock.patch.object(module.os, "uname", return_value=mock.Mock(release="25.0.0"), create=True), \
         mock.patch.object(module.time, "sleep"), \
         mock.patch.object(module.subprocess, "run", run):
        yield SimpleNamespace(module=module, calls=calls, replies=replies,
                              clients=lambda: [client for client, _, _ in calls])


@pytest.mark.parametrize("tool", TOOLS[1:])
@pytest.mark.parametrize("name", ["_system_proxy_configured", "_nscurl_usable", "_post_with_curl",
                                  "_post_with_nscurl", "_remove_leftover_bodies", "_post_json",
                                  "_nscurl_paused", "_pause_nscurl"])
def test_every_hook_carries_the_same_transport(tool, name):
    source = inspect.getsource(getattr(tool_module(tool), name))
    if tool == "copilot/hooks":  # its cloud sandbox stays on `curl -q`
        source = source.replace("not RUNNING_CLOUD and ", "").replace('_curl_base() + ["-fsSL"', '["curl", "-fsSL"')
    assert source == inspect.getsource(getattr(tool_module(TOOLS[0]), name))


def test_a_pretool_check_goes_out_once_over_nscurl(hook):
    hook.replies[:] = [nscurl_reply()]
    assert hook.module.send_to_hook_api({"a": 1}, "key") == {"decision": "deny"}
    assert hook.clients() == ["nscurl"]
    _, argv, body = hook.calls[0]
    assert argv[-1] == URL + "/v1/hooks/pretool"
    assert json.loads(body) == {"a": 1}
    assert not os.path.exists(argv[argv.index("-T") + 1])


def test_a_body_left_by_a_killed_hook_is_removed_by_the_next_send(hook, tmp_path, monkeypatch):
    monkeypatch.setattr(hook.module.tempfile, "tempdir", str(tmp_path))
    old = hook.module.time.time() - 600
    for name, age in (("unbound-nscurl-killed", old), ("unbound-nscurl-sending", None), ("unbound-other", old)):
        (tmp_path / name).write_bytes(b"transcript")
        if age:
            os.utime(tmp_path / name, (age, age))
    listdir = os.listdir  # another hook's file, gone by the time it is looked at
    monkeypatch.setattr(hook.module.os, "listdir", lambda path: ["unbound-nscurl-finished", *listdir(path)])
    hook.replies[:] = [nscurl_reply()]
    assert hook.module.send_to_hook_api({"a": 1}, "key") == {"decision": "deny"}
    assert sorted(listdir(tmp_path)) == ["unbound-nscurl-sending", "unbound-other"]


@pytest.mark.parametrize("first", [
    (0, b""), nscurl_reply(b"", b"500 Error"), nscurl_reply(b'{"decision": "de'),
    nscurl_reply(b"", error=LOST), nscurl_reply(b"", headers=b"Content-Length: 19\n")])
def test_a_failed_or_cut_off_nscurl_reply_goes_to_curl(hook, first):
    hook.replies[:] = [first, (0, DENY)]
    assert hook.module.send_to_hook_api({"a": 1}, "key") == {"decision": "deny"}
    assert hook.clients() == ["nscurl", "curl"]


@pytest.mark.parametrize("failure", [
    TimeoutExpired("nscurl", 20), PermissionError("blocked"), RuntimeError("unexpected"), (0, b""),
    nscurl_reply(b"", b"403 Forbidden")])
def test_a_mac_where_nscurl_fails_pays_for_it_once(hook, failure):
    hook.replies[:] = [failure, (0, DENY), (0, DENY)]
    for _ in range(2):
        assert hook.module.send_to_hook_api({"a": 1}, "key") == {"decision": "deny"}
    assert hook.clients() == ["nscurl", "curl", "curl"]


def test_a_gateway_outage_does_not_pause_nscurl(hook):
    hook.replies[:] = [(0, b""), (7, b""), (7, b""), nscurl_reply()]
    assert hook.module.send_to_hook_api({"a": 1}, "key") == {}
    assert hook.module.send_to_hook_api({"a": 1}, "key") == {"decision": "deny"}
    assert hook.clients() == ["nscurl", "curl", "curl", "nscurl"]


def test_nscurl_is_tried_again_after_a_day_and_an_unwritable_home_is_harmless(hook):
    hook.module._pause_nscurl()
    old = hook.module.time.time() - 25 * 3600
    os.utime(hook.module.NSCURL_PAUSE_PATH, (old, old))
    assert hook.module._nscurl_usable(URL)
    hook.module.NSCURL_PAUSE_PATH = "/dev/null/x/nscurl-paused"
    hook.replies[:] = [(0, b""), (0, DENY)]
    assert hook.module.send_to_hook_api({"a": 1}, "key") == {"decision": "deny"}


@pytest.mark.parametrize("headers", [b"", b"Content-Length: 0\n"])
def test_an_accepted_check_is_never_sent_again(hook, headers):
    hook.replies[:] = [nscurl_reply(b"", headers=headers)]
    assert hook.module.send_to_hook_api({"a": 1}, "key") == {}
    assert hook.clients() == ["nscurl"]


@pytest.mark.parametrize("failure", [TimeoutExpired("nscurl", 20), (0, b"")])
def test_skills_sync_also_leaves_nscurl_alone_after_a_failure(hook, failure):
    if not hasattr(hook.module, "_post_json_without_retry_loop"):
        pytest.skip("only Claude Code syncs skills with nscurl")
    hook.replies[:] = [failure, (0, b"{}"), (0, b"{}")]
    for _ in range(2):
        assert hook.module._post_json_without_retry_loop(URL, "key", b"{}", 20).stdout == b"{}"
    assert hook.clients() == ["nscurl", "curl", "curl"]


def test_the_approval_poll_and_upload_use_it_too(hook):
    hook.replies[:] = [nscurl_reply(b'{"decision": "allow"}'), nscurl_reply(b"")]
    assert hook.module.poll_approval_status("key", ["p"], "app", timeout=5) == "approved"
    assert hook.module.send_to_api({"a": 1}, "key") is True
    assert hook.clients() == ["nscurl", "nscurl"]


def test_an_older_mac_sends_exactly_as_before(hook):
    hook.replies[:] = [(0, DENY)]
    with mock.patch.object(hook.module.os, "uname", return_value=mock.Mock(release="24.6.0"), create=True):
        assert hook.module.send_to_hook_api({"a": 1}, "key") == {"decision": "deny"}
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
