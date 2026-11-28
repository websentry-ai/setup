"""The backfill uploaders mark each tool call with the repository it worked in, looked up on the device by the
installed hook, so a backfilled push records where the code went as a live one does."""

import io
import json
import shutil
import subprocess
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tests.conftest import tool_module

mdm = tool_module("claude-code/hooks/mdm", "setup")
setup = tool_module("claude-code/hooks", "setup")
HOOK = Path(__file__).resolve().parents[3] / "claude-code" / "hooks" / "unbound.py"
CHUNK = 8000


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _clone(path, slug):
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "remote", "add", "origin", f"https://github.com/{slug}.git")
    return path


def _at(minute):
    return f"2026-09-01T10:{minute:02d}:00.000Z"


def _call(n, cwd, name, tool_input, pad=0):
    return {"type": "assistant", "sessionId": None, "timestamp": _at(n), "cwd": str(cwd),
            "message": {"id": f"msg_{n}", "role": "assistant", "content": [
                {"type": "text", "text": "x" * pad},
                {"type": "tool_use", "id": f"toolu_{n}", "name": name, "input": tool_input}],
                "usage": {"input_tokens": 1, "output_tokens": 1}}}


def _transcript(path, sid, calls):
    lines = []
    for n, call in enumerate(calls):
        lines.append({"type": "user", "sessionId": sid, "timestamp": _at(n), "cwd": call["cwd"],
                      "message": {"role": "user", "content": f"ask {n}"}})
        lines.append({**call, "sessionId": sid})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))


def _fake_http(sessions, bodies):
    def http(url, method, headers, body=None, timeout=30):
        if url.endswith("/upload-url/"):
            return 200, json.dumps({"upload_url": "https://s3/put", "object_key": "k"}).encode()
        if method == "PUT":
            bodies.append(len(body))
            sessions.extend(json.loads(body.decode("utf-8"))["sessions"])
        return 200, b"{}"
    return http


class BackfillCallRepositoryTestCase(unittest.TestCase):
    """The real run_backfill of each uploader against real repositories; only the network is faked."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.web = _clone(self.home / "src" / "web", "acme/web")
        self.other = _clone(self.home / "src" / "other", "acme/other")
        self.outside = self.home / "notes"
        self.outside.mkdir()
        projects = self.home / ".claude" / "projects" / "p"
        calls = [
            _call(0, self.web, "Bash", {"command": "git push origin main"}),
            _call(1, self.web, "Write", {"file_path": str(self.other / "a.py"), "content": "x"}),
            _call(2, self.outside, "Bash", {"command": "git push"}),
        ]
        _transcript(projects / "small.jsonl", "small", calls)
        # Over one chunk, so it is read and sent a slice at a time.
        _transcript(projects / "big.jsonl", "big", [_call(n, self.web, "Bash", {"command": "git push"}, pad=2500)
                                                     for n in range(6)])
        # One line holding two calls: the cd in the first moves the second, as in the live hook.
        two = _call(0, self.web, "Bash", {"command": f"cd {self.other}"})
        two["message"]["content"].append({"type": "tool_use", "id": "toolu_push", "name": "Bash",
                                          "input": {"command": "git push"}})
        _transcript(projects / "multi.jsonl", "multi", [two])
        self.managed = self.home / "managed"

    def _install_hook(self):
        for hooks in (self.home / ".claude" / "hooks", self.managed / "hooks"):
            hooks.mkdir(parents=True, exist_ok=True)
            shutil.copy(HOOK, hooks / "unbound.py")

    def _run(self, up, chunk=CHUNK):
        sessions, bodies = [], []
        # Each run starts from no saved progress, so it sends the whole history.
        for state in (self.home / ".claude" / "hooks").glob(".unbound_*backfill*"):
            state.unlink()
        with ExitStack() as stack:
            for ctx in (patch.object(up, "_backfill_http_request", side_effect=_fake_http(sessions, bodies)),
                        patch.object(up, "_backfill_force_config", return_value=(None, None)),
                        patch.object(up, "_backfill_account_email", return_value=None),
                        patch.object(up, "get_device_identifier", return_value="SERIAL"),
                        patch.object(up, "BACKFILL_CHUNK_BYTES", chunk),
                        patch.object(up, "_BACKFILL_HOOK", None, create=True),
                        patch.object(up, "_BACKFILL_HOOK_PATH", None, create=True),
                        patch.object(up, "_BACKFILL_ROOTS", {}, create=True),
                        redirect_stdout(io.StringIO())):
                stack.enter_context(ctx)
            if up is mdm:
                stack.enter_context(patch.object(mdm, "_run_as_user", side_effect=lambda u, fn, *a, **k: fn(*a, **k)))
                stack.enter_context(patch.object(mdm, "get_managed_settings_dir", return_value=self.managed))
                budget = iter([True] * 20 + [False] * 100)
                stack.enter_context(patch.object(mdm._BackfillRun, "has_time_for_a_batch",
                                                 side_effect=lambda: next(budget)))
                mdm.run_backfill("key", "https://backend", [("alice", self.home)])
            else:
                stack.enter_context(patch.object(setup.Path, "home", return_value=self.home))
                stack.enter_context(patch.object(setup.os, "nice"))
                setup.run_backfill("key", "https://backend", self.home / ".claude")
        return sessions, bodies

    @staticmethod
    def _marks(sessions, sid):
        return [block.get("unbound_project") for s in sessions if s["session_id"] == sid for e in s["entries"]
                if e.get("type") == "assistant" for block in e["message"]["content"] if block["type"] == "tool_use"]

    def test_each_call_carries_the_repository_the_live_hook_would_record(self):
        self._install_hook()
        for up in (setup, mdm):
            with self.subTest(uploader=up.__name__):
                sessions, _ = self._run(up)
                self.assertEqual(self._marks(sessions, "small"), ["acme/web", "acme/other", None])

    def test_a_transcript_sent_a_slice_at_a_time_is_marked_and_each_slice_still_fits(self):
        # Two exchanges fit this cap only without their marks, so a slice that left the marks uncounted would overflow.
        tight = 6320
        self._install_hook()
        for up in (setup, mdm):
            with self.subTest(uploader=up.__name__):
                sessions, _ = self._run(up, chunk=tight)
                big = [s for s in sessions if s["session_id"] == "big"]
                self.assertEqual(self._marks(sessions, "big"), ["acme/web"] * 6)
                self.assertTrue(all(len(json.dumps(s)) <= tight for s in big), [len(json.dumps(s)) for s in big])

    def test_a_cd_carries_to_the_next_call_on_the_same_line(self):
        self._install_hook()
        for up in (setup, mdm):
            with self.subTest(uploader=up.__name__):
                sessions, _ = self._run(up)
                self.assertEqual(self._marks(sessions, "multi"), ["acme/other", "acme/other"])

    def test_the_hook_is_never_loaded_as_root(self):
        self._install_hook()
        for up in (setup, mdm):
            with self.subTest(uploader=up.__name__), patch.object(up.os, "geteuid", return_value=0, create=True), \
                    patch.object(up.importlib.util, "spec_from_file_location", wraps=up.importlib.util.spec_from_file_location) as load:
                sessions, _ = self._run(up)
                self.assertEqual(self._marks(sessions, "small"), [None, None, None])
                load.assert_not_called()

    def test_windows_mdm_runs_no_lookups(self):
        # It runs as SYSTEM, and git refuses a repository that account does not own.
        self._install_hook()
        with patch.object(mdm.platform, "system", return_value="Windows"):
            sessions, _ = self._run(mdm)
        self.assertEqual(self._marks(sessions, "small"), [None, None, None])

    def test_without_an_installed_hook_the_history_still_goes_unmarked(self):
        for up in (setup, mdm):
            with self.subTest(uploader=up.__name__):
                sessions, _ = self._run(up)
                self.assertEqual(self._marks(sessions, "small"), [None, None, None])
                self.assertEqual(self._marks(sessions, "big"), [None] * 6)
