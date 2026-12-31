"""`mdm/jamf-setup.sh` runs after a pkg the admin deployed from their own Jamf.
Same sandbox as the onboard.sh tests: system tools are PATH stubs, and only a
private copy of the script has PREFIX and the root check rewritten.
"""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests import test_mdm_onboard_sh
from tests.conftest import REPO
from tests.test_mdm_onboard_sh import (
    BASELINE_ARGV,
    BASH,
    HOOK_STUB,
    OLD_CLEAR_HOOK_STUB,
    STUBS,
    TENANT_FRONTEND,
    VERSION,
    _write_exec,
    jamf,
)

pytestmark = pytest.mark.skipif(not os.path.exists(BASH), reason="needs /bin/bash")


def _script(prefix: Path) -> str:
    text = (REPO / "mdm/jamf-setup.sh").read_text()
    assert text.count('PREFIX="/opt/unbound"\n') == 1
    text = text.replace('PREFIX="/opt/unbound"\n', f'PREFIX="{prefix}"\n')
    assert text.count("/etc/grok/managed_config.toml") == 1
    text = text.replace("/etc/grok/managed_config.toml", f"{prefix}-grok.toml")
    assert text.count("[[ $EUID -eq 0 ]]") == 1
    return text.replace("[[ $EUID -eq 0 ]]", "[[ 0 -eq 0 ]]")


class Sandbox:
    def __init__(self, root: Path, hook_body=HOOK_STUB):
        self.root = root
        self.prefix = root / "prefix"
        self.bin = root / "bin"
        self.bin.mkdir()
        for name, body in STUBS.items():
            _write_exec(self.bin / name, f"#!/bin/bash\n{body}\n")
        hook_dir = self.prefix / VERSION / "unbound-hook"
        hook_dir.mkdir(parents=True)
        _write_exec(hook_dir / "unbound-hook", hook_body)
        (self.prefix / "current").symlink_to(self.prefix / VERSION)
        self.script = root / "jamf-setup.sh"
        self.script.write_text(_script(self.prefix))

    def run(self, *args):
        env = {
            "PATH": f"{self.bin}:/usr/bin:/bin:/usr/sbin:/sbin",
            "SANDBOX": str(self.root),
            "STUB_INSTALLED_VERSION": VERSION,
            "HOME": str(self.root),
        }
        return subprocess.run([BASH, str(self.script), *args], env=env,
                              capture_output=True, text=True, timeout=60)

    def hook_env(self):
        """'<UNBOUND_MDM_KEY> <UNBOUND_MDM_BACKEND_URL>' as each hook call saw them."""
        log = self.root / "hook-env.log"
        return log.read_text().splitlines() if log.exists() else []

    def _records(self, name):
        log = self.root / name
        if not log.exists():
            return []
        return [rec.split("\0") for rec in log.read_text().split("\0\n") if rec]

    def hook_calls(self):
        return self._records("hook-argv.log")

    def curl_calls(self):
        return self._records("curl.log")

    def reports(self):
        calls = self.curl_calls()
        assert all(any("install-report" in a for a in c) for c in calls), calls
        return [json.loads(c[c.index("-d") + 1]) for c in calls]


@pytest.fixture
def sandbox(tmp_path):
    return Sandbox(tmp_path)


def _setup_argv(sandbox, *args):
    result = sandbox.run(*args)
    assert result.returncode == 0, result.stderr
    calls = sandbox.hook_calls()
    assert len(calls) == 1, calls
    return calls[0]


def test_script_parses_under_system_bash():
    assert subprocess.run([BASH, "-n", str(REPO / "mdm/jamf-setup.sh")]).returncode == 0


@pytest.mark.parametrize("params", [
    ["K"],
    ["K", "", "", "", "", "", ""],
    ["K", "", "", "", "", "", "", "   "],
])
def test_api_key_alone_is_the_baseline(sandbox, params):
    assert _setup_argv(sandbox, *jamf(*params)) == BASELINE_ARGV


def test_parameter_5_still_passes_the_flag_for_older_runtimes(sandbox):
    # A runtime from before the host became the default installs it only with this flag; a current one ignores it.
    assert _setup_argv(sandbox, *jamf("K", "include-browser-extension")) == BASELINE_ARGV + [
        "--include-browser-extension"]


@pytest.mark.parametrize("old_value", ["STALE-DISCOVERY-KEY", "true", "1"])
def test_parameter_5_holding_anything_else_is_the_baseline(sandbox, old_value):
    assert _setup_argv(sandbox, *jamf("K", old_value)) == BASELINE_ARGV


def test_tenant_urls_and_tokens_combine(sandbox):
    argv = _setup_argv(sandbox, *jamf(
        "K", "ignored-discovery-key", "https://tenant-backend.example.com",
        "https://tenant-api.example.com", "", "backfill", "skip-managed-settings",
        TENANT_FRONTEND))
    assert argv == [
        "setup", "--api-key", "K",
        "--backend-url", "https://tenant-backend.example.com",
        "--gateway-url", "https://tenant-api.example.com",
        "--frontend-url", TENANT_FRONTEND,
        "--backfill", "--skip-managed-settings",
    ]


@pytest.mark.parametrize("slot, value", [(8, "backfill"), (9, "clear"), (10, "backfill")])
def test_a_token_in_the_wrong_slot_does_nothing(sandbox, slot, value):
    params = ["K", "", "", "", "", "", ""]
    params[slot - 4] = value
    assert _setup_argv(sandbox, *jamf(*params)) == BASELINE_ARGV


def test_success_downloads_nothing_and_reports_once(sandbox):
    _setup_argv(sandbox, *jamf("K"))
    [report] = sandbox.reports()
    assert report["exit_code"] == 0 and report["step"] == "setup"
    assert report["installer_version"] == VERSION
    assert report["serial_number"] == "TESTSERIAL"
    [call] = sandbox.curl_calls()
    assert "https://backend.getunbound.ai/api/v1/automations/mdm/install-report/" in call
    assert "K" not in " ".join(call) and (sandbox.root / "curl-stdin.log").read_text() == "X-API-KEY: K\n"


def test_missing_runtime_fails_and_reports_the_step(sandbox):
    (sandbox.prefix / "current").unlink()
    result = sandbox.run(*jamf("K"))
    assert result.returncode == 1
    assert "add the pkg to this policy" in result.stderr
    assert "UNBOUND_INSTALL_FAILED step=runtime_check code=1" in result.stderr
    [report] = sandbox.reports()
    assert report["exit_code"] == 1 and report["step"] == "runtime_check"


def test_setup_failure_exit_code_is_kept(tmp_path):
    sandbox = Sandbox(tmp_path, hook_body="#!/bin/bash\nexit 3\n")
    result = sandbox.run(*jamf("K"))
    assert result.returncode == 3
    assert "UNBOUND_INSTALL_FAILED step=setup code=3" in result.stderr
    [report] = sandbox.reports()
    assert report["exit_code"] == 3


def test_missing_api_key_is_rejected_without_a_report(sandbox):
    result = sandbox.run(*jamf(""))
    assert result.returncode == 2
    assert "API key (parameter 4) is required" in result.stderr
    assert sandbox.hook_calls() == [] and sandbox.curl_calls() == []


@pytest.mark.parametrize("misplaced", ["--skip-managed-settings", "-x", " --backfill"])
def test_parameter_11_holding_a_flag_is_rejected(sandbox, misplaced):
    result = sandbox.run(*jamf("K", "", "", "", "", "", "", misplaced))
    assert result.returncode == 2
    assert "frontend url (parameter 11) must be a URL" in result.stderr
    assert sandbox.hook_calls() == []


def test_frontend_url_reaches_setup_as_one_unexpanded_argument(sandbox):
    url = "https://tenant-app.example.com/path with space?q=*"
    argv = _setup_argv(sandbox, *jamf("K", "", "", "", "", "", "", url))
    assert argv == BASELINE_ARGV + ["--frontend-url", url]


@pytest.mark.parametrize("key", ["K", ""])
def test_clear_marks_the_removal_as_the_mdm_s_and_sends_nothing_itself(sandbox, key):
    """The binary's clear sends the uninstall event, with the device keys it finds; the script sends nothing."""
    result = sandbox.run(*jamf(key, "", "", "", "clear"))
    assert result.returncode == 0, result.stderr
    assert "UNBOUND_CLEAR_OK" in result.stdout
    assert sandbox.hook_calls() == [["clear", "--initiated-by", "mdm"]]
    assert not sandbox.prefix.exists()
    assert sandbox.curl_calls() == []


@pytest.mark.parametrize("key, backend, seen", [
    ("MDM-KEY", "", "MDM-KEY https://backend.getunbound.ai"),
    ("MDM-KEY", "backend.example.com/", "MDM-KEY https://backend.example.com"),
    ("", "", "<unset> <unset>"),
])
def test_clear_hands_the_admin_key_and_its_backend_over_in_env_never_argv(sandbox, key, backend, seen):
    result = sandbox.run(*jamf(key, "", backend, "", "clear"))
    assert result.returncode == 0, result.stderr
    assert sandbox.hook_calls() == [["clear", "--initiated-by", "mdm"]], "the key is never on argv"
    assert sandbox.hook_env() == [seen]


def test_clear_falls_back_to_a_plain_clear_on_an_older_runtime(tmp_path):
    """A runtime from before --initiated-by exits 2 on it; the teardown must still run."""
    sandbox = Sandbox(tmp_path, hook_body=OLD_CLEAR_HOOK_STUB)
    result = sandbox.run(*jamf("K", "", "", "", "clear"))
    assert result.returncode == 0, result.stderr
    assert sandbox.hook_calls() == [["clear", "--initiated-by", "mdm"], ["clear"]]
    assert (tmp_path / "old-clear-ran").exists()
    assert "binary teardown complete" in result.stdout
    assert "UNBOUND_CLEAR_OK" in result.stdout


@pytest.mark.parametrize("backend, expected", [
    ("backend.example.com", "https://backend.example.com"),
    ("https://backend.example.com/", "https://backend.example.com"),
    ("  backend.example.com//  ", "https://backend.example.com"),
    ("http://backend.example.com", "http://backend.example.com"),
])
def test_report_url_is_normalized_like_setup(sandbox, backend, expected):
    argv = _setup_argv(sandbox, *jamf("K", "", backend))
    [call] = sandbox.curl_calls()
    assert f"{expected}/api/v1/automations/mdm/install-report/" in call
    assert argv[argv.index("--backend-url") + 1] == backend


def test_a_clear_that_keeps_the_runtime_still_stops_the_daemon(tmp_path):
    sandbox = Sandbox(tmp_path)
    _write_exec(sandbox.bin / "launchctl", '#!/bin/bash\necho "$1" >> "$SANDBOX/launchctl.log"\n')
    Path(f"{sandbox.prefix}-grok.toml").write_text("# >>> unbound cursor hooks\n")  # its end is missing
    result = sandbox.run(*jamf("K", "", "", "", "clear"))
    assert result.returncode == 1 and sandbox.prefix.exists()
    assert "bootout" in (tmp_path / "launchctl.log").read_text()


# --- The install report over nscurl, in both scripts ---------------------------------------------------

def test_both_scripts_carry_the_same_report_sender():
    senders = [re.search(r'^# macOS\'s nscurl.*?^post_report\(\) \{.*?^\}', (REPO / path).read_text(), re.S | re.M)[0]
               for path in ("mdm/jamf-setup.sh", "mdm/onboard.sh.tmpl")]
    assert senders[0] == senders[1]


NSCURL_STUB = """#!/bin/bash
printf '%s\\0' "$@" >> "$SANDBOX/nscurl.log"; printf '\\n' >> "$SANDBOX/nscurl.log"
[[ "${@: -1}" == */install-report/ ]] || { cat "$SANDBOX/probe"; exit 0; }
cat /dev/fd/3 > "$SANDBOX/config"; cat /dev/fd/4 > "$SANDBOX/upload"
cat "$SANDBOX/reply"
"""
REFUSED = "Error Domain=NSURLErrorDomain Code=-1004 "


@pytest.fixture(params=[Sandbox, test_mdm_onboard_sh.Sandbox], ids=["jamf-setup", "onboard"])
def mac(request, tmp_path):
    """Either script on a Mac nscurl suits, with the organization's switch saved on."""
    if sys.platform != "darwin":
        pytest.skip("nscurl is macOS only")
    box = request.param(tmp_path)
    _write_exec(box.bin / "sw_vers", "#!/bin/bash\necho 26.0\n")
    _write_exec(box.bin / "scutil", '#!/bin/bash\ncat "$SANDBOX/proxies"\n')
    _write_exec(box.bin / "nscurl", NSCURL_STUB)
    text = box.script.read_text()
    assert text.count('NSCURL="/usr/bin/nscurl"') == 1 and text.count("/Users/") == 2
    box.script.write_text(text.replace("/usr/bin/nscurl", str(box.bin / "nscurl")).replace("/Users/", f"{tmp_path}/Users/"))
    box.home = tmp_path / "Users" / "some one"
    (box.home / ".claude/hooks").mkdir(parents=True)
    (box.home / ".claude/hooks/.policy_cache.json").write_text('{"other": null, "nscurl_enabled": true}')
    for name, content in (("proxies", ""), ("probe", "HTTP/1.1 404 Not Found\r\n\r\n"), ("reply", "HTTP/1.1 200 OK\r\n\r\n{}")):
        (tmp_path / name).write_text(content)
    # macOS scans a new script on its first run, which on a busy Mac outlasts the 2 seconds scutil gets.
    subprocess.run([box.bin / "scutil"], env={"SANDBOX": str(tmp_path)}, check=True)

    def senders():
        result = box.run(*jamf('K"&1'))
        assert result.returncode == 0, result.stderr
        return [client for client in ("nscurl", "curl")
                for call in box._records(f"{client}.log") if "-X" in call or "-M" in call], result.stderr
    box.senders = senders
    return box


def test_the_report_goes_out_over_nscurl_with_the_key_hidden(mac):
    settings = "export SSL_CERT_FILE=/ca.pem CURL_CA_BUNDLE=/ca.pem SSL_CERT_DIR=/certs\n"
    text = mac.script.read_text()
    assert text.count("== /usr/bin/curl ") == 1
    mac.script.write_text(settings + text.replace("== /usr/bin/curl ", f"== '{mac.bin}/curl' "))
    assert mac.senders() == (["nscurl"], "")
    assert 'K"&1' not in (mac.root / "nscurl.log").read_text()
    assert "<string>K\"&amp;1</string>" in (mac.root / "config").read_text()
    assert json.loads((mac.root / "upload").read_text())["exit_code"] == 0


@pytest.mark.parametrize("reply, senders", [
    ("HTTP/1.1 100 Continue\r\n\r\nHTTP/2 200 OK\r\n\r\n", ["nscurl"]),
    ("HTTP/1.1 403 Forbidden\r\n\r\n", ["nscurl", "curl"]), ("HTTP/1.1 502 Bad Gateway\r\n\r\n", ["nscurl", "curl"]),
    (REFUSED, ["nscurl", "curl"]), ("Error Domain=NSURLErrorDomain Code=-1005 ", ["nscurl", "curl"]), ("", ["nscurl", "curl"])])
def test_curl_sends_the_report_unless_nscurl_got_a_yes(mac, reply, senders):
    (mac.root / "reply").write_text(reply)
    assert mac.senders() == (senders, "")


@pytest.mark.parametrize("minutes, client", [(58, "curl"), (62, "nscurl")])
def test_the_report_follows_a_pause_for_an_hour(mac, minutes, client):
    paused, started = mac.home / ".unbound/nscurl/paused", time.time() - minutes * 60
    paused.parent.mkdir(parents=True)
    paused.write_text("")
    os.utime(paused, (started, started))
    assert mac.senders() == ([client], "")


def test_the_report_still_goes_out_when_bash_can_write_no_temporary_file(mac):
    """As on a full disk, which is one of the failures the report is for."""
    inner = mac.root / "inner.sh"
    mac.script.rename(inner)
    mac.script.write_text("exec /usr/bin/sandbox-exec -p '(version 1)(allow default)"
                          f"(deny file-write* (regex #\"/sh-thd\"))' /bin/bash '{inner}' \"$@\"\n")
    assert mac.senders() == (["curl"], "")
    assert (mac.root / "curl-stdin.log").read_text() == 'X-API-KEY: K"&1\n'


@pytest.mark.parametrize("reason", ["no reply", "old macOS", "curlrc", "proxy", "SSL_CERT_FILE", "CURL_CA_BUNDLE", "SSL_CERT_DIR",
                                    "paused", "off", "newer hook says off", "newer hook says nothing"])
def test_curl_sends_the_report_where_nscurl_does_not_suit(mac, reason):
    cache = mac.home / ".claude/hooks/.policy_cache.json"
    if reason == "no reply":
        (mac.root / "probe").write_text(REFUSED)
    elif reason == "old macOS":
        _write_exec(mac.bin / "sw_vers", "#!/bin/bash\necho 15.6\n")
    elif reason == "curlrc":
        (mac.root / ".curlrc").write_text("")
    elif reason == "proxy":
        (mac.root / "proxies").write_text("  ProxyAutoConfigEnable : 1\n")
    elif reason.isupper():  # and the curl on PATH is not Apple's
        mac.script.write_text(f"export {reason}=/ca.pem\n" + mac.script.read_text())
    elif reason == "paused":
        (mac.home / ".unbound/nscurl").mkdir(parents=True)
        (mac.home / ".unbound/nscurl/paused").write_text("")
    else:
        newer = {"newer hook says off": '{"nscurl_enabled": false}', "newer hook says nothing": "{}"}.get(reason)
        if reason != "newer hook says off":
            cache.write_text('{"nscurl_enabled": false}')
        if newer:
            (mac.home / ".codex/hooks").mkdir(parents=True)
            (mac.home / ".codex/hooks/.policy_cache.json").write_text(newer)
            os.utime(cache, (1000, 1000))
    assert mac.senders() == (["curl"], "")


@pytest.mark.parametrize("cache", ["none", "pipe", "without the switch"])
def test_the_report_goes_out_over_nscurl_until_a_hook_saves_the_switch(mac, cache):
    path = mac.home / ".claude/hooks/.policy_cache.json"
    path.unlink()
    if cache == "pipe":
        os.mkfifo(path)
    elif cache != "none":
        path.write_text('{"tools_to_check": []}')
    assert mac.senders() == (["nscurl"], "")
