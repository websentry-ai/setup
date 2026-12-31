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

    def test_whole_file_copies_in_tool_results_never_leave_the_device(self):
        copies = {k: "OLD-FILE" for k in ("originalFile", "originalFileContents", "original_file", "updated_file")}
        results = [{**copies, "filePath": "a.py", "structuredPatch": []}, "Error: denied", None, ["text"]]
        for sid, pad in (("copies", 0), ("copies-big", 2500)):  # read whole, and a slice at a time
            path = self.home / ".claude" / "projects" / "p" / f"{sid}.jsonl"
            _transcript(path, sid, [_call(n, self.web, "Bash", {"command": "ls"}, pad=pad) for n in range(4)])
            with path.open("a") as f:
                f.writelines(json.dumps({"type": "user", "sessionId": sid, "timestamp": _at(9), "toolUseResult": r,
                                         "message": {"role": "user", "content": []}}) + "\n" for r in results)
        for up in (setup, mdm):
            with self.subTest(uploader=up.__name__):
                sessions, _ = self._run(up)
                self.assertNotIn("OLD-FILE", json.dumps(sessions))
                for sid in ("copies", "copies-big"):
                    self.assertEqual([e["toolUseResult"] for s in sessions if s["session_id"] == sid
                                      for e in s["entries"] if "toolUseResult" in e],
                                     [{"filePath": "a.py", "structuredPatch": []}, *results[1:]])

    def test_a_cd_carries_to_the_next_call_on_the_same_line(self):
        self._install_hook()
        for up in (setup, mdm):
            with self.subTest(uploader=up.__name__):
                sessions, _ = self._run(up)
                self.assertEqual(self._marks(sessions, "multi"), ["acme/other", "acme/other"])

    def test_a_powershell_call_is_read_in_powershell_shape_as_the_live_hook_does(self):
        # A ; inside an @{ } hashtable separates its entries, so that cd never runs; a real one still moves the call.
        stored = _call(0, self.web, "PowerShell", {"command": f"$opts = @{{a=1; cd {self.other}; b=2}}; git push"})
        stored["message"]["content"].append({"type": "tool_use", "id": "toolu_ps_push", "name": "PowerShell",
                                             "input": {"command": "git push"}})
        moved = _call(1, self.web, "PowerShell", {"command": f"cd {self.other}; git push"})
        _transcript(self.home / ".claude" / "projects" / "p" / "ps.jsonl", "ps", [stored, moved])
        self._install_hook()
        for up in (setup, mdm):
            with self.subTest(uploader=up.__name__):
                sessions, _ = self._run(up)
                self.assertEqual(self._marks(sessions, "ps"), ["acme/web", "acme/web", "acme/other"])

    def test_the_hook_is_never_loaded_as_root(self):
        self._install_hook()
        for up in (setup, mdm):
            for real, effective in ((0, 0), (1000, 0), (0, 1000)):
                with self.subTest(uploader=up.__name__, real=real, effective=effective), \
                        patch.object(up.os, "getuid", return_value=real, create=True), \
                        patch.object(up.os, "geteuid", return_value=effective, create=True), \
                        patch.object(up.importlib.util, "spec_from_file_location",
                                     wraps=up.importlib.util.spec_from_file_location) as load:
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

    def _prompts_sent(self, sessions, sid):
        return [e["message"]["content"] for s in sessions if s["session_id"] == sid for e in s["entries"]
                if e.get("type") == "user"]

    def test_an_exchange_that_fits_only_without_its_marks_is_still_sent(self):
        for up in (setup, mdm):
            with self.subTest(uploader=up.__name__):
                # The smallest cap that still carries every exchange unmarked: marks push the biggest one over it.
                low, high = 2000, 8000
                while low < high:
                    mid = (low + high) // 2
                    sessions, _ = self._run(up, chunk=mid)
                    low, high = (low, mid) if len(self._prompts_sent(sessions, "big")) == 6 else (mid + 1, high)
                self._install_hook()
                sessions, _ = self._run(up, chunk=low)
                self.assertEqual(self._prompts_sent(sessions, "big"), [f"ask {n}" for n in range(6)])
                self.assertIn(None, self._marks(sessions, "big"))
                big = [s for s in sessions if s["session_id"] == "big"]
                self.assertTrue(all(len(json.dumps(s)) <= low for s in big))
                for hooks in (self.home / ".claude" / "hooks", self.managed / "hooks"):
                    (hooks / "unbound.py").unlink()


    def test_a_streamed_exchange_keeps_its_subagent_usage_before_its_marks(self):
        path = self.home / "stream.jsonl"
        lines = [{"type": "user", "sessionId": "st", "timestamp": _at(0), "cwd": str(self.web),
                  "message": {"role": "user", "content": "ask"}},
                 {**_call(0, self.web, "Bash", {"command": "git push"}, pad=3000), "sessionId": "st"}]
        path.write_text("".join(json.dumps(line) + "\n" for line in lines))
        head = {"session_id": "st", "transcript_path": str(path),
                "subagents": [{"type": "assistant", "timestamp": _at(0), "isSidechain": True,
                               "message": {"id": "agent_0", "usage": {"output_tokens": 7}}}]}
        self._install_hook()
        for up in (setup, mdm):
            with self.subTest(uploader=up.__name__):
                def read(cap, hook):
                    with patch.object(up, "_BACKFILL_HOOK", None, create=True), \
                            patch.object(up, "_BACKFILL_HOOK_PATH", hook, create=True), \
                            patch.object(up, "_BACKFILL_ROOTS", {}, create=True), redirect_stdout(io.StringIO()):
                        piece, _ = up._backfill_read_slice(json.loads(json.dumps(head)), None, cap)
                    return piece
                # The smallest cap that carries the subagent usage unmarked: the marks no longer fit beside it.
                low, high = 2000, 8000
                while low < high:
                    mid = (low + high) // 2
                    low, high = (low, mid) if (read(mid, None) or {}).get("subagents") else (mid + 1, high)
                piece = read(low, self.home / ".claude" / "hooks" / "unbound.py")
                self.assertEqual(piece.get("subagents"), head["subagents"])
                self.assertNotIn("unbound_project", json.dumps(piece))
                # With room to spare, both go.
                self.assertIn("unbound_project", json.dumps(read(low + 200, self.home / ".claude" / "hooks" / "unbound.py")))

class WholeFileSliceTestCase(unittest.TestCase):
    """A session read whole and cut into slices keeps an exchange that fits only without its marks."""

    def test_an_exchange_over_the_cap_only_with_its_marks_is_sent_unmarked(self):
        entries = [{"type": "user", "sessionId": "s", "timestamp": _at(0), "message": {"role": "user", "content": "ask"}},
                   _call(0, "/w", "Bash", {"command": "git push"}, pad=3000)]
        cap = len(json.dumps({"session_id": "s", "record_index_base": 0, "entries": entries}))
        entries[1]["message"]["content"][1]["unbound_project"] = "acme/web"
        for up in (setup, mdm):
            with self.subTest(uploader=up.__name__):
                session = json.loads(json.dumps({"session_id": "s", "entries": entries}))
                with redirect_stdout(io.StringIO()):
                    [piece] = list(up._backfill_slice_session(session, cap))
                self.assertEqual(len(piece["entries"]), 2)
                self.assertNotIn("unbound_project", json.dumps(piece))
                self.assertLessEqual(len(json.dumps(piece)), cap)

    def test_an_exchange_keeps_its_subagent_usage_before_its_marks(self):
        # Subagent records carry billed tokens the uploader sent before marks existed; marks give way first.
        entries = [{"type": "user", "sessionId": "s", "timestamp": _at(0), "message": {"role": "user", "content": "ask"}},
                   _call(0, "/w", "Bash", {"command": "git push"}, pad=3000)]
        subagents = [{"type": "assistant", "timestamp": _at(0), "isSidechain": True,
                      "message": {"id": "agent_0", "usage": {"output_tokens": 7}}}]
        # The slicer counts one separator per subagent record, 2 bytes over the exact length.
        cap = len(json.dumps({"session_id": "s", "record_index_base": 0, "entries": entries, "subagents": subagents})) + 2
        entries[1]["message"]["content"][1]["unbound_project"] = "acme/web"
        for up in (setup, mdm):
            with self.subTest(uploader=up.__name__):
                session = json.loads(json.dumps({"session_id": "s", "entries": entries, "subagents": subagents}))
                with redirect_stdout(io.StringIO()):
                    [piece] = list(up._backfill_slice_session(session, cap))
                self.assertEqual(piece.get("subagents"), subagents)
                self.assertNotIn("unbound_project", json.dumps(piece))
