"""The contract every installer must honour, for every setup.py in the repo.

These are deliberately shallow and total: they cover every tool rather than
every branch of one tool, so a new tool cannot ship without the basics. Deeper
per-tool behaviour lives beside the tool it belongs to.
"""

import hashlib
import json
import subprocess
import sys

import pytest

from tests.conftest import REPO, load_module

# Every installer, keyed by the path a reader would name it by.
SETUPS = sorted(
    str(p.relative_to(REPO))
    for p in REPO.glob("*/**/setup.py")
    if "node_modules" not in p.parts and "binary" not in p.parts
    and "tests" not in p.parts
)

# Installers that offer a teardown. Read off the source so a tool that gains one
# is covered the day it does.
def _has(relpath, name):
    return ("def %s(" % name) in (REPO / relpath).read_text()


CLEARABLE = [s for s in SETUPS if _has(s, "clear_setup")]

# Every tool's hook script, keyed by the path a reader would name it by.
HOOKS = sorted(
    str(p.relative_to(REPO))
    for p in REPO.glob("*/**/unbound.py")
    if "node_modules" not in p.parts and "binary" not in p.parts
    and "tests" not in p.parts and "packaging" not in p.parts
)


def test_the_inventory_is_not_empty():
    """A glob that silently matched nothing would make this whole file vacuous."""
    assert len(SETUPS) >= 15, SETUPS
    assert CLEARABLE, "no installer exposes clear_setup"


def test_every_installer_offering_clear_is_actually_covered():
    """CLEARABLE is derived by reading source, so a rename would quietly shrink the
    teardown coverage instead of failing. Tie it to the flag the installer advertises."""
    advertises = [s for s in SETUPS if '"--clear"' in (REPO / s).read_text()
                  or "'--clear'" in (REPO / s).read_text()]
    missing = sorted(set(advertises) - set(CLEARABLE))
    assert not missing, "advertise --clear but expose no clear_setup: %s" % missing


@pytest.mark.parametrize("relpath", SETUPS)
class TestEveryInstaller:
    def test_it_imports_without_side_effects(self, relpath):
        """Importing must not touch the machine: everything happens under main()."""
        mod = load_module(relpath)
        assert hasattr(mod, "main"), "%s: no main()" % relpath

    def test_it_compiles(self, relpath):
        r = subprocess.run([sys.executable, "-m", "py_compile", str(REPO / relpath)],
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr

    def test_it_declares_the_gateway_it_defaults_to(self, relpath):
        """Every installer routes somewhere; the default must be ours and explicit."""
        src = (REPO / relpath).read_text()
        if "gateway" not in relpath and "GATEWAY" not in src:
            pytest.skip("hooks-only installer with no gateway default")
        assert "getunbound.ai" in src, relpath


@pytest.mark.parametrize("relpath", CLEARABLE)
class TestEveryTeardown:
    def test_clearing_a_pristine_machine_is_a_no_op(self, relpath, tmp_path):
        """Nothing installed means nothing to remove, and no traceback."""
        home = tmp_path / "home"
        home.mkdir()
        r = subprocess.run(
            [sys.executable, str(REPO / relpath), "--clear"],
            capture_output=True, text=True, timeout=120,
            env={"HOME": str(home), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                 "SHELL": "/bin/zsh"},
        )
        assert "Traceback" not in r.stderr, r.stderr[-600:]
        # An MDM installer refuses without root rather than clearing; both are fine.
        assert r.returncode in (0, 1), "exit %d\n%s" % (r.returncode, r.stderr[-400:])

    def test_clearing_leaves_a_foreign_config_alone(self, relpath, tmp_path):
        """The rule the whole repo turns on: remove only what we installed."""
        home = tmp_path / "home"
        (home / ".claude").mkdir(parents=True)
        rc = home / ".zprofile"
        rc.write_text('export ANTHROPIC_BASE_URL="https://llm.acme-corp.internal"\n'
                      'export CLAUDE_CODE_USE_BEDROCK=1\n')
        settings = home / ".claude" / "settings.json"
        settings.write_text(json.dumps({"model": "opus", "permissions": {"allow": []}}))
        subprocess.run(
            [sys.executable, str(REPO / relpath), "--clear"],
            capture_output=True, text=True, timeout=120,
            env={"HOME": str(home), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                 "SHELL": "/bin/zsh"},
        )
        assert "llm.acme-corp.internal" in rc.read_text(), \
            "%s cleared somebody else's endpoint" % relpath
        assert "CLAUDE_CODE_USE_BEDROCK" in rc.read_text(), relpath
        assert json.loads(settings.read_text())["model"] == "opus", relpath


@pytest.mark.parametrize("relpath", SETUPS)
def test_no_installer_hardcodes_a_developer_home(relpath):
    """A path baked in from somebody's laptop is a bug that only shows in the field."""
    src = (REPO / relpath).read_text()
    for needle in ("/Users/", "/home/runner", "C:\\\\Users\\\\"):
        for line in src.splitlines():
            if needle in line and not line.lstrip().startswith("#"):
                assert '"' not in line.split(needle)[0][-2:], \
                    "%s hardcodes a home: %s" % (relpath, line.strip()[:80])


# Installers that walk history. The force request is org-wide on the backend, with no
# tool in it, so every one of these must ask for it or an admin's request is silently
# honoured by some tools and ignored by others.
BACKFILLERS = [s for s in SETUPS if _has(s, "run_backfill")]


def test_the_backfiller_inventory_is_not_empty():
    """Derived by reading source, so a rename would quietly empty this and pass."""
    assert len(BACKFILLERS) >= 6, BACKFILLERS


@pytest.mark.parametrize("relpath", BACKFILLERS)
def test_every_backfiller_asks_for_the_force_request(relpath):
    """The backend stores one timestamp for the organization and does not scope it to a
    tool, so a backfiller that never asks makes the request a lie for that tool."""
    assert _has(relpath, "_backfill_force_config"), (
        "%s walks history but never asks whether the org requested a re-walk" % relpath)


def test_every_installer_reads_the_force_request_the_same_way():
    """Six copies of one function. Byte-identical or a fix lands in one tool only."""
    import ast

    bodies = {}
    for relpath in BACKFILLERS:
        tree = ast.parse((REPO / relpath).read_text())
        fn = next((n for n in ast.walk(tree)
                   if isinstance(n, ast.FunctionDef) and n.name == "_backfill_force_config"), None)
        assert fn is not None, relpath
        bodies.setdefault(ast.dump(fn), []).append(relpath)
    assert len(bodies) == 1, "copies have drifted: %s" % list(bodies.values())


@pytest.mark.parametrize("relpath", BACKFILLERS)
class TestEveryForceRequestReader:
    """Each installer carries its own copy, so a bad copy has to fail on its own."""

    @staticmethod
    def _read(module, payload, code=200):
        from unittest.mock import patch
        body = json.dumps(payload).encode("utf-8")
        with patch.object(module, "_backfill_http_request", lambda *a, **k: (code, body)):
            return module._backfill_force_config("key", "https://backend")

    def test_it_reads_a_request_and_its_window(self, relpath):
        module = load_module(relpath)
        assert self._read(module, {"force_backfill_requested_epoch": 1787893680,
                                   "force_backfill_days": 45}) == (1787893680.0, 45)

    def test_no_request_means_no_window(self, relpath):
        module = load_module(relpath)
        assert self._read(module, {}) == (None, None)
        assert self._read(module, {"force_backfill_days": 45}) == (None, None)

    def test_an_unusable_window_falls_back_to_the_installer_default(self, relpath):
        # None, not 30: the caller owns the default. bool is an int subclass, and 0 or a
        # negative would reach back to the epoch.
        module = load_module(relpath)
        for bad in (True, False, 0, -5, "45", 45.5, [45], {"d": 45}):
            assert self._read(module, {"force_backfill_requested_epoch": 1787893680,
                                       "force_backfill_days": bad})[1] is None, bad

    def test_a_failed_call_never_forces(self, relpath):
        module = load_module(relpath)
        assert self._read(module, {"force_backfill_requested_epoch": 1787893680},
                          code=500) == (None, None)


def _link_then_put(put_codes, clock, put_seconds):
    """A fake _backfill_http_request: every upload-url call hands out a new link, PUTs answer put_codes in turn
    and take put_seconds(their cap) on the clock."""
    calls, codes = [], iter(put_codes)

    def http(url, method, headers, body=None, timeout=30):
        calls.append((method, url, body))
        if url.endswith("/upload-url/"):
            link = sum(1 for c in calls if c[1].endswith("/upload-url/"))
            return 200, json.dumps({"upload_url": "https://s3/put-%d" % link, "object_key": "key-%d" % link}).encode()
        if method != "PUT":
            return 200, b"{}"
        clock[0] += put_seconds(timeout)
        return next(codes), b"{}"
    return calls, http


@pytest.mark.parametrize("relpath", BACKFILLERS)
class TestEveryBackfillUploadSurvivesASlowUplink:
    """WEB-6527: a chunk that needed over 30s was timed out four times by curl and dropped without a word. Each
    installer carries its own copy of the upload, so each is held to the same behaviour."""

    @staticmethod
    def _curl(module, method, timeout, returncode=0, stdout=b"\n200"):
        from unittest.mock import patch
        with patch.object(module.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], returncode, stdout, b"")
            result = module._backfill_http_request("https://host/x", method, {}, body=b"{}", timeout=timeout)
        return result, run.call_args[0][0], run.call_args[1]["timeout"]

    @staticmethod
    def _upload(module, monkeypatch, put_codes, put_seconds=lambda cap: 60):
        """(landed, links asked for, PUT urls, object keys confirmed); a failed PUT stalls out after 60s by default."""
        clock = [1000.0]
        calls, http = _link_then_put(put_codes, clock, put_seconds)
        monkeypatch.setattr(module, "_backfill_http_request", http)
        monkeypatch.setattr(module.time, "sleep", lambda seconds: None)
        monkeypatch.setattr(module.time, "time", lambda: clock[0])
        # Only the managed claude-code installer has a run clock.
        monkeypatch.setattr(module, "_SCRIPT_START", clock[0], raising=False)
        landed = module._backfill_upload_chunk("key", "https://backend", [{"session_id": "s"}])
        links = sum(1 for _, url, _ in calls if url.endswith("/upload-url/"))
        puts = [url for method, url, _ in calls if method == "PUT"]
        confirmed = [json.loads(body)["object_key"] for _, url, body in calls if url.endswith("/from-s3/")]
        return landed, links, puts, confirmed

    def test_a_put_is_cut_when_it_stalls_and_is_never_re_sent_by_curl(self, relpath):
        module = load_module(relpath)
        _, argv, process_timeout = self._curl(module, "PUT", timeout=500)
        flags = dict(zip(argv, argv[1:]))
        assert flags["--max-time"] == "500" and flags["--retry"] == "0"
        assert flags["--speed-time"] == str(module.BACKFILL_PUT_STALL_SECONDS) == "60"
        assert flags["--speed-limit"] == str(module.BACKFILL_PUT_STALL_BYTES_PER_SECOND)
        assert process_timeout == 520

    def test_every_other_request_keeps_its_flags(self, relpath):
        module = load_module(relpath)
        result, argv, process_timeout = self._curl(module, "POST", timeout=30)
        assert argv[:13] == ["curl", "-sS", "-X", "POST", "-w", "\n%{http_code}", "--max-time", "30",
                             "--retry", "3", "--retry-delay", "2", "--retry-connrefused"]
        assert "--speed-time" not in argv
        assert (result, process_timeout) == ((200, b""), 140)

    def test_a_curl_failure_reads_as_a_negative_code_and_an_http_error_as_itself(self, relpath):
        module = load_module(relpath)
        assert self._curl(module, "PUT", 500, returncode=28, stdout=b"\n000")[0] == (-28, b"")
        assert self._curl(module, "PUT", 500, returncode=28, stdout=b"")[0] == (-28, b"")
        # curl reports the interim 100 Continue when the upload stalls after it; that is still a stall.
        assert self._curl(module, "PUT", 500, returncode=28, stdout=b"\n100")[0] == (-28, b"")
        assert self._curl(module, "PUT", 500, stdout=b"denied\n403")[0] == (403, b"denied")

    def test_a_timed_out_request_logs_neither_the_key_nor_the_upload_link(self, relpath, monkeypatch, capsys):
        from unittest.mock import patch
        module = load_module(relpath)
        monkeypatch.setattr(module, "DEBUG", True)
        argv = ["curl", "-H", "Authorization: Bearer secret-key", "https://s3/put?X-Amz-Signature=signed"]
        with patch.object(module.subprocess, "run", side_effect=subprocess.TimeoutExpired(argv, 520)):
            result = module._backfill_http_request(
                "https://s3/put?X-Amz-Signature=signed", "PUT", {"Authorization": "Bearer secret-key"}, timeout=500)
        logged = "".join(capsys.readouterr())
        assert result == (-28, b"")
        assert "timed out after 520s" in logged
        assert "secret-key" not in logged and "X-Amz-Signature" not in logged

    def test_slow_failed_attempts_share_one_budget_where_there_is_no_run_clock(self, relpath, monkeypatch):
        module = load_module(relpath)
        if hasattr(module, "_backfill_put_budget_seconds"):
            pytest.skip("the managed claude-code installer clips each attempt to its run clock instead")
        # Two 140s attempts leave 20s of the chunk's 300s, under the floor: no third link, no third PUT.
        landed, links, puts, confirmed = self._upload(module, monkeypatch, [503, 503, 200], lambda cap: 140)
        assert (landed, links, len(puts), confirmed) == (False, 2, 2, [])
        # The second attempt is capped at what the first left, not at a fresh 300s.
        caps = []
        self._upload(module, monkeypatch, [503, 200], lambda cap: caps.append(cap) or 140)
        assert caps == [300, 160]

    def test_a_stalled_put_is_sent_again_on_a_fresh_link(self, relpath, monkeypatch):
        landed, links, puts, confirmed = self._upload(load_module(relpath), monkeypatch, [-28, 503, 200])
        assert landed and links == 3
        assert puts == ["https://s3/put-1", "https://s3/put-2", "https://s3/put-3"]
        assert confirmed == ["key-3"]

    def test_a_put_that_ran_to_its_cap_is_not_sent_again(self, relpath, monkeypatch):
        # Still moving but too slow for the cap: a second attempt would fail the same way.
        landed, links, puts, confirmed = self._upload(load_module(relpath), monkeypatch, [-28, 200],
                                                      put_seconds=lambda cap: cap)
        assert (landed, links, puts, confirmed) == (False, 1, ["https://s3/put-1"], [])

    def test_a_put_s3_itself_timed_out_is_sent_again(self, relpath, monkeypatch):
        module = load_module(relpath)
        clock = [1000.0]
        answers = iter([(400, b"<Error><Code>RequestTimeout</Code></Error>"), (408, b""), (200, b"")])
        calls = []

        def http(url, method, headers, body=None, timeout=30):
            calls.append(method)
            if url.endswith("/upload-url/"):
                return 200, json.dumps({"upload_url": "https://s3/put", "object_key": "k"}).encode()
            return next(answers) if method == "PUT" else (200, b"{}")

        monkeypatch.setattr(module, "_backfill_http_request", http)
        monkeypatch.setattr(module.time, "sleep", lambda seconds: None)
        monkeypatch.setattr(module.time, "time", lambda: clock[0])
        monkeypatch.setattr(module, "_SCRIPT_START", clock[0], raising=False)
        assert module._backfill_upload_chunk("key", "https://backend", [{"session_id": "s"}]) is True
        assert calls.count("PUT") == 3

    def test_a_refused_put_is_not_sent_again(self, relpath, monkeypatch):
        landed, _, puts, confirmed = self._upload(load_module(relpath), monkeypatch, [403, 200])
        assert (landed, puts, confirmed) == (False, ["https://s3/put-1"], [])

    def test_a_put_that_keeps_stalling_is_given_up_after_a_few_attempts(self, relpath, monkeypatch):
        module = load_module(relpath)
        landed, _, puts, confirmed = self._upload(module, monkeypatch, [-28] * 10)
        assert (landed, len(puts), confirmed) == (False, module.BACKFILL_PUT_ATTEMPTS, [])


MDM_BACKFILLERS = [s for s in BACKFILLERS if "/mdm/" in s]


SOFT_STOPPERS = [s for s in MDM_BACKFILLERS if _has(s, "_backfill_soft_stop")]


def test_the_soft_stopper_inventory_is_codex_and_copilot():
    assert SOFT_STOPPERS == ["codex/hooks/mdm/setup.py", "copilot/hooks/mdm/setup.py"]


@pytest.mark.parametrize("relpath", SOFT_STOPPERS)
class TestAScriptRunStopsItselfBeforeTheWatchdog:
    """WEB-6527: these installers had no run clock, so a slow history ran until onboard's 720s watchdog killed
    the tool and reported its setup as failed. Run as a script they now stop themselves; the packaged binary,
    which has no watchdog, is left unbounded."""

    @staticmethod
    def _run(module, monkeypatch, capsys, as_script, chunk_seconds):
        """(chunks sent, homes whose cutoff was saved, output) for four one-session chunks."""
        from pathlib import Path
        clock = [1000.0]
        sessions = [{"session_id": "s%d" % n, "entries": [{"text": "x" * 120}]} for n in range(4)]
        sent, cutoffs = [], []

        def run_as_user(username, fn, *args, **kwargs):
            if fn is module._backfill_collect_sessions:
                return sessions, False, False
            if fn is module._backfill_write_cutoff:
                cutoffs.append(username)
            return None

        def upload(api_key, backend_url, chunk, *args, **kwargs):
            sent.append([s["session_id"] for s in chunk])
            clock[0] += chunk_seconds
            return True

        monkeypatch.setattr(module.time, "time", lambda: clock[0])
        monkeypatch.setattr(module, "_SCRIPT_START", clock[0])
        monkeypatch.setattr(module, "BACKFILL_CHUNK_BYTES", 200)
        monkeypatch.setattr(module, "_run_as_user", run_as_user)
        monkeypatch.setattr(module, "_backfill_force_config", lambda *a: (None, None))
        monkeypatch.setattr(module, "_backfill_upload_chunk", upload)
        homes = [("alice", Path("/home/alice"))]
        if as_script:
            with module._backfill_soft_stop(module.BACKFILL_SOFT_STOP_SECONDS):
                module.run_backfill("key", "https://backend", homes)
        else:
            module.run_backfill("key", "https://backend", homes)
        return sent, cutoffs, capsys.readouterr().out

    def test_the_script_stops_before_a_chunk_that_no_longer_fits_and_keeps_its_cutoff(
            self, relpath, monkeypatch, capsys):
        module = load_module(relpath)
        sent, cutoffs, out = self._run(module, monkeypatch, capsys, True, 200)
        # 200s a chunk against a 600s stop less 40s for from-s3: the fourth would start with none left.
        assert sent == [["s0"], ["s1"], ["s2"]]
        assert cutoffs == []
        assert "Queued 3 past sessions. More history remains" in out and "failed" not in out
        assert module._backfill_stop_at is None

    def test_a_run_already_out_of_time_starts_no_backfill_work_at_all(self, relpath, monkeypatch, capsys):
        from pathlib import Path
        module = load_module(relpath)
        clock, touched = [1000.0], []
        monkeypatch.setattr(module.time, "time", lambda: clock[0])
        # 200s before the stop: enough for one PUT, not for the config request and walk ahead of it.
        monkeypatch.setattr(module, "_SCRIPT_START", clock[0] - 400)
        monkeypatch.setattr(module, "_run_as_user", lambda *a, **k: touched.append("walk"))
        monkeypatch.setattr(module, "_backfill_force_config", lambda *a: touched.append("config") or (None, None))
        with module._backfill_soft_stop(module.BACKFILL_SOFT_STOP_SECONDS):
            module.run_backfill("key", "https://backend", [("alice", Path("/home/alice"))])
        # Neither the config request (up to a minute of retries) nor the transcript walk is begun.
        assert touched == []
        assert "no time left in this run" in capsys.readouterr().out

    def test_the_packaged_binary_path_is_left_unbounded(self, relpath, monkeypatch, capsys):
        module = load_module(relpath)
        sent, cutoffs, out = self._run(module, monkeypatch, capsys, False, 200)
        assert sent == [["s0"], ["s1"], ["s2"], ["s3"]]
        assert cutoffs == ["alice"]
        assert "queued 4 past sessions" in out

    def test_a_put_is_capped_by_the_time_left_before_the_stop(self, relpath, monkeypatch):
        module = load_module(relpath)
        clock, caps = [1000.0], []
        calls, http = _link_then_put([200], clock, lambda cap: caps.append(cap) or 10)
        monkeypatch.setattr(module, "_backfill_http_request", http)
        monkeypatch.setattr(module.time, "time", lambda: clock[0])
        monkeypatch.setattr(module, "_backfill_stop_at", clock[0] + 140)
        assert module._backfill_upload_chunk("key", "https://backend", [{"session_id": "s"}]) is True
        assert caps == [100]
        # With under the floor left no link is asked for, and it reads as a stop, not a failed upload.
        del calls[:]
        monkeypatch.setattr(module, "_backfill_stop_at", clock[0] + 60)
        assert module._backfill_upload_chunk("key", "https://backend", [{"session_id": "s"}]) is None
        assert calls == []


class TestCollectorShapeMatchesEveryUnpacker:
    """The managed collector is unpacked by the installer AND by the packaged
    `unbound-hook backfill --dry-run`. Both must agree on how many values it
    returns, or the odd one out raises ValueError at runtime."""

    @staticmethod
    def _return_arities(path, fn_name):
        import ast
        tree = ast.parse((REPO / path).read_text(encoding="utf-8"))
        fn = next(n for n in ast.walk(tree)
                  if isinstance(n, ast.FunctionDef) and n.name == fn_name)
        return {len(n.value.elts) if isinstance(n.value, ast.Tuple) else 1
                for n in ast.walk(fn) if isinstance(n, ast.Return) and n.value is not None}

    @pytest.mark.parametrize("relpath", MDM_BACKFILLERS)
    def test_every_exit_returns_the_same_number_of_values(self, relpath):
        # An early return that is one value short is invisible until a device hits
        # exactly that path, and its ValueError aborts the whole run.
        arities = self._return_arities(relpath, "_backfill_collect_sessions")
        assert arities == {3}, f"{relpath}: mixed arities {sorted(arities)}"

    def test_the_packaged_dry_run_unpacks_what_the_collectors_return(self):
        import ast
        path = "binary/src/unbound_hook/backfill_cmd.py"
        src = (REPO / path).read_text(encoding="utf-8")
        targets = [n.targets[0] for n in ast.walk(ast.parse(src))
                   if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Tuple)
                   and isinstance(n.value, ast.Name) and n.value.id == "result"]
        assert targets, f"{path}: no `<tuple> = result` unpack found — did it get renamed?"
        for t in targets:
            assert len(t.elts) == 3, f"{path}: unpacks {len(t.elts)}, collectors return 3"


def test_every_hook_is_in_the_inventory():
    """A glob that silently matched nothing would make the check below vacuous."""
    assert len(HOOKS) == 6, HOOKS


@pytest.mark.parametrize("relpath", HOOKS)
def test_no_hook_fetches_its_own_source(relpath):
    # A hook is replaced by re-running its installer, never by rewriting itself:
    # naming this repo's raw URL is how an in-script updater comes back.
    assert "raw.githubusercontent.com/websentry-ai/setup" not in (
        REPO / relpath).read_text(encoding="utf-8")


# Installers that ship an unbound.py, and so can report which version is deployed.
# Gateway-mode and openclaw write no hook script and are deliberately excluded.
HOOK_NOTIFIERS = sorted(s for s in SETUPS if _has(s, "hook_script_hash"))
NOTIFIERS = sorted(s for s in SETUPS if _has(s, "notify_setup_complete"))


def _notify_body(relpath, **kwargs):
    """The JSON body an installer would POST, captured at the curl boundary."""
    module = load_module(relpath)
    captured = {}

    def fake_run(cmd, **kw):
        captured["body"] = json.loads(kw["input"].decode())

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(module.subprocess, "run", fake_run)
        module.notify_setup_complete("k", "claude-code", backend_url="https://b", **kwargs)
    return captured["body"]


def test_the_hook_notifier_inventory_is_every_hook_installer():
    """Five tools with a user-level and an MDM installer, plus Antigravity's user-level one.
    A drop here means a tool silently stopped reporting its hook version."""
    assert len(HOOK_NOTIFIERS) == 11, HOOK_NOTIFIERS


@pytest.mark.parametrize("relpath", NOTIFIERS)
def test_notify_body_is_unchanged_when_the_new_fields_are_absent(relpath):
    # A caller passing neither field must send the exact body it always sent, so
    # old installers keep working against the new backend and vice versa.
    body = _notify_body(relpath)
    assert "hook_hash" not in body
    assert "install_mode" not in body


@pytest.mark.parametrize("relpath", HOOK_NOTIFIERS)
def test_every_hook_installer_forwards_hash_and_mode(relpath):
    body = _notify_body(relpath, hook_hash="d" * 64, install_mode="mdm")
    assert body["hook_hash"] == "d" * 64
    assert body["install_mode"] == "mdm"


@pytest.mark.parametrize("relpath", HOOK_NOTIFIERS)
def test_hook_script_hash_is_sha256_and_survives_a_missing_file(relpath, tmp_path):
    module = load_module(relpath)
    script = tmp_path / "unbound.py"
    script.write_bytes(b"print('hook')\n")
    assert module.hook_script_hash(script) == hashlib.sha256(b"print('hook')\n").hexdigest()
    # A hash is never worth failing an install over.
    assert module.hook_script_hash(tmp_path / "gone.py") is None
    assert module.hook_script_hash(None) is None


@pytest.mark.parametrize("relpath", [s for s in BACKFILLERS if "copilot" in s])
def test_copilot_backfill_ships_enabled(relpath):
    """Both installers ship the same value, or a device re-walks under one path and not
    the other. Read from source, because the loader turns it on for every module it
    imports and would hide the flag's shipped value."""
    assert "BACKFILL_ENABLED = True" in (REPO / relpath).read_text(), relpath


def test_visual_studio_sweep_ships_enabled():
    """The only thing between "the sweep runs" and "it does not". Read from source for the
    same reason as the flag above: the loader rewrites these on every module it imports.

    Deliberately its own knob, not a reading of BACKFILL_ENABLED: the sweep is Visual
    Studio's only delivery, while the re-walk replays turns a live hook already sent."""
    source = (REPO / "copilot/hooks/mdm/setup.py").read_text()
    assert "VS_SWEEP_ENABLED = True" in source


# Installers MDM runs with stdout redirected. On Windows that pipe encodes as cp1252,
# where one non-ASCII character in a status line takes down the whole run.
MDM_ENTRY_POINTS = [s for s in SETUPS if "/mdm/" in s] + ["mdm/onboard.py"]


def test_the_mdm_entry_point_inventory_is_not_empty():
    """Derived by reading paths, so a move would quietly empty this and pass."""
    assert len(MDM_ENTRY_POINTS) >= 5, MDM_ENTRY_POINTS


@pytest.mark.parametrize("relpath", MDM_ENTRY_POINTS)
def test_stdout_cannot_raise_out_of_an_mdm_install(relpath):
    """The guard has to be main's first statement: anything printed before it runs is
    printed unprotected, and the first status line is exactly where this bites."""
    import ast

    tree = ast.parse((REPO / relpath).read_text(encoding="utf-8"))
    main = next((n for n in tree.body
                 if isinstance(n, ast.FunctionDef) and n.name == "main"), None)
    assert main is not None, f"{relpath} has no module-level main()"

    body = main.body
    first = body[1] if (isinstance(body[0], ast.Expr)
                        and isinstance(body[0].value, ast.Constant)
                        and isinstance(body[0].value.value, str)
                        and len(body) > 1) else body[0]
    assert (isinstance(first, ast.Expr) and isinstance(first.value, ast.Call)
            and isinstance(first.value.func, ast.Name)
            and first.value.func.id == "_stdout_never_raises"), (
        f"{relpath}: main() must call _stdout_never_raises() first")


@pytest.mark.parametrize("relpath", MDM_ENTRY_POINTS)
def test_the_guard_survives_a_stream_that_cannot_encode(relpath):
    """Run the real guard against cp1252 streams, which is what Windows hands MDM.

    stdout and stderr get their own wrapper: aliased to one object, a guard that
    stopped reconfiguring either stream would still pass."""
    import io as _io

    def narrow():
        raw = _io.BytesIO()
        return raw, _io.TextIOWrapper(raw, encoding="cp1252", newline="")

    module = load_module(relpath)
    line = "status \u2705 and dash \u2014\n"
    out_raw, out = narrow()
    err_raw, err = narrow()
    for stream in (out, err):
        with pytest.raises(UnicodeEncodeError):
            stream.write(line)
            stream.flush()

    real_out, real_err = sys.stdout, sys.stderr
    try:
        sys.stdout, sys.stderr = out, err
        module._stdout_never_raises()
    finally:
        sys.stdout, sys.stderr = real_out, real_err

    for stream, raw in ((out, out_raw), (err, err_raw)):
        stream.write(line)
        stream.flush()
        assert raw.getvalue().endswith(line.encode("utf-8"))
