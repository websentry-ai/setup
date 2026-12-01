"""
Tests for the SessionEnd hook in copilot/hooks/unbound.py and both installers.

A session can end before a final Stop fires, leaving its last turn unreported. SessionEnd
runs the same flush so that turn still lands. A turn already sent is deliberately left
alone: usage is part of the backend's request id, so re-sending would add a second row
rather than complete the first.
"""

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from tests.conftest import tool_module

unbound = tool_module("copilot/hooks")
setup = tool_module("copilot/hooks", "setup")
mdm = tool_module("copilot/hooks/mdm", "setup")

SESSION = "sess-end"
CLI = "/h/.copilot/session-state/" + SESSION + "/events.jsonl"


class TestSessionEndIsRegistered(unittest.TestCase):
    """Copilot aliases the PascalCase key to its internal sessionEnd event."""

    def test_both_installers_register_session_end(self):
        for module in (setup, mdm):
            config = module._copilot_hooks_config(Path("/x/unbound.py"))
            self.assertIn("SessionEnd", config["hooks"], module.__name__)

    def test_the_entry_matches_the_shape_of_the_others(self):
        for module in (setup, mdm):
            hooks = module._copilot_hooks_config(Path("/x/unbound.py"))["hooks"]
            self.assertEqual(set(hooks["SessionEnd"][0]), set(hooks["Stop"][0]))
            self.assertEqual(hooks["SessionEnd"][0]["type"], "command")
            self.assertGreater(hooks["SessionEnd"][0]["timeoutSec"], 0)

    def test_the_existing_events_are_untouched(self):
        for module in (setup, mdm):
            hooks = module._copilot_hooks_config(Path("/x/unbound.py"))["hooks"]
            for name in ("SessionStart", "UserPromptSubmit", "PreToolUse",
                         "PostToolUse", "Stop"):
                self.assertIn(name, hooks, name)


class TestTranscriptPathRecovery(unittest.TestCase):
    """sessionEnd carries sessionId, timestamp, cwd and reason, but no transcript path."""

    @staticmethod
    def _log(name, sess, path=None):
        event = {"hook_event_name": name, "session_id": sess}
        if path:
            event["transcript_path"] = path
        return {"timestamp": "t", "event": event}

    def _recover(self, logs, session=SESSION, path=None):
        event = {"hook_event_name": "SessionEnd"}
        if session:
            event["session_id"] = session
        if path:
            event["transcript_path"] = path
        with patch.object(unbound, "load_existing_logs", lambda: logs):
            return unbound._transcript_path_for_session(event)

    def test_it_comes_from_this_session_s_newest_event_that_had_one(self):
        logs = [self._log("UserPromptSubmit", SESSION, CLI),
                self._log("Stop", SESSION, CLI),
                self._log("SessionEnd", SESSION)]
        self.assertEqual(self._recover(logs), CLI)

    def test_another_session_s_path_is_not_borrowed(self):
        logs = [self._log("Stop", "other", "/h/.copilot/session-state/other/events.jsonl"),
                self._log("SessionEnd", SESSION)]
        self.assertIsNone(self._recover(logs))

    def test_no_session_id_recovers_nothing(self):
        self.assertIsNone(self._recover([self._log("Stop", SESSION, CLI)], session=None))

    def test_a_non_string_path_is_ignored(self):
        logs = [self._log("Stop", SESSION, CLI),
                {"timestamp": "t", "event": {"hook_event_name": "Stop",
                                             "session_id": SESSION,
                                             "transcript_path": {"corrupt": 1}}}]
        self.assertEqual(self._recover(logs), CLI)

    def test_nothing_logged_recovers_nothing(self):
        self.assertIsNone(self._recover([]))

    def test_a_row_that_omits_session_id_is_still_matched(self):
        # matched by stop_session_key, like the window floor and log cleanup, so a Stop
        # that carries only a transcript path still supplies the path
        logs = [{"timestamp": "t", "event": {"hook_event_name": "Stop",
                                             "transcript_path": CLI}}]
        self.assertEqual(self._recover(logs), CLI)

    def test_an_event_with_no_identity_recovers_nothing(self):
        logs = [self._log("Stop", SESSION, CLI)]
        with patch.object(unbound, "load_existing_logs", lambda: logs):
            self.assertIsNone(unbound._transcript_path_for_session({}))


class TestBothSessionIdSpellings(unittest.TestCase):
    """Copilot sends the conversation id under either spelling and sessionEnd uses the
    camelCase one. The turn-start and session-model lookups key on it, so reading only the
    snake_case name would cost the exchange its start time and its model attribution."""

    SNAKE = {"hook_event_name": "SessionEnd", "session_id": SESSION}
    CAMEL = {"hook_event_name": "SessionEnd", "sessionId": SESSION}

    def test_the_watermark_key_is_the_same_either_way(self):
        self.assertEqual(unbound.stop_session_key(self.SNAKE),
                         unbound.stop_session_key(self.CAMEL))
        self.assertEqual(unbound.stop_session_key(self.CAMEL), SESSION)

    def test_transcript_recovery_works_from_the_camel_case_payload(self):
        logs = [{"timestamp": "t", "event": {"hook_event_name": "Stop",
                                             "session_id": SESSION,
                                             "transcript_path": CLI}}]
        with patch.object(unbound, "load_existing_logs", lambda: logs):
            self.assertEqual(unbound._transcript_path_for_session(self.CAMEL), CLI)
            self.assertEqual(unbound._transcript_path_for_session(self.SNAKE), CLI)

    def test_the_turn_start_lookup_resolves_for_the_normalized_id(self):
        logs = [{"timestamp": "t1", "event": {"hook_event_name": "UserPromptSubmit",
                                              "session_id": SESSION}}]
        with patch.object(unbound, "load_existing_logs", lambda: logs):
            resolved = self.CAMEL.get("session_id") or self.CAMEL.get("sessionId")
            self.assertEqual(unbound.get_turn_start_timestamp_for_session(resolved), "t1")
            self.assertIsNone(unbound.get_turn_start_timestamp_for_session(None))


def _log_stop_hook_ran(path):
    """What the CLI appends to events.jsonl once a Stop hook finishes."""
    with open(path, "a", encoding="utf-8") as transcript:
        transcript.write(json.dumps({"type": "hook.end", "data": {"hookType": "agentStop", "success": True}}) + "\n")


def _write_transcript(path, prompts):
    """A transcript holding one turn per (prompt, reply) pair, in the shape both surfaces write."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for index, (prompt, reply) in enumerate(prompts):
        lines.append({"type": "user.message", "id": "u%d" % index, "data": {"content": prompt}})
        lines.append({"type": "assistant.message", "data": {"content": reply}})
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    return str(path)


class _HookRun(unittest.TestCase):
    """Drives main() with a stdin payload against a temp HOME, with the network faked."""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.copilot_home = self.home / ".copilot"
        log_dir = self.copilot_home / "hooks"
        log_dir.mkdir(parents=True)
        self.audit_log = log_dir / "agent-audit.log"
        self.error_log = log_dir / "error.log"
        self.sent = []
        self.reported = []

        def send(exchange, api_key):
            self.sent.append(exchange)
            return True

        patches = [
            patch.dict(unbound.os.environ, {"HOME": str(self.home),
                                            "COPILOT_HOME": str(self.copilot_home)}),
            patch.object(unbound, "LOG_DIR", log_dir),
            patch.object(unbound, "AUDIT_LOG", self.audit_log),
            patch.object(unbound, "ERROR_LOG", self.error_log),
            patch.object(unbound, "_COPILOT_STORE", self.copilot_home / "session-store.db"),
            patch.object(unbound, "get_api_key", return_value="key"),
            patch.object(unbound, "send_to_api", send),
            patch.object(unbound, "report_error_to_gateway",
                         lambda message, *a, **k: self.reported.append(message)),
            patch.object(unbound, "build_account_identity", return_value={}),
            patch.object(unbound, "build_github_context", return_value=None),
            patch.object(unbound, "_emit", lambda text: None),
            patch.object(unbound.sys, "argv", ["unbound.py"]),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def hook(self, payload):
        with patch.object(unbound.sys.stdin, "read", return_value=json.dumps(payload)):
            unbound.main()

    def prompt_logged(self, session, path=None):
        event = {"hook_event_name": "UserPromptSubmit", "session_id": session}
        if path:
            event["transcript_path"] = path
        unbound.append_to_audit_log({"timestamp": "2026-12-01T10:00:00Z", "event": event})

    def cli_transcript(self, session, prompts):
        return _write_transcript(
            self.copilot_home / "session-state" / session / "events.jsonl", prompts)

    def errors(self):
        logged = self.error_log.read_text() if self.error_log.exists() else ""
        return [line for line in logged.splitlines() if line] + self.reported

    def sent_replies(self):
        return [m["content"] for exchange in self.sent for m in exchange["messages"]
                if m.get("role") == "assistant"]


class TestSessionEndWithoutTranscriptPath(_HookRun):
    """sessionEnd never carries a transcript path, so the hook finds the transcript itself."""

    def test_a_session_ended_before_its_first_stop_still_sends_its_turn(self):
        self.cli_transcript(SESSION, [("fix the bug", "fixed")])
        self.prompt_logged(SESSION)
        self.hook({"hook_event_name": "SessionEnd", "sessionId": SESSION, "reason": "exit"})
        self.assertEqual(self.sent_replies(), ["fixed"])
        self.assertEqual(self.errors(), [])

    def test_a_vscode_session_ended_before_its_first_stop_still_sends_its_turn(self):
        _write_transcript(self.home / ".config" / "Code" / "User" / "workspaceStorage" / "abc"
                          / "GitHub.copilot-chat" / "transcripts" / (SESSION + ".jsonl"),
                          [("rename it", "renamed")])
        self.hook({"hook_event_name": "SessionEnd", "sessionId": SESSION})
        self.assertEqual(self.sent_replies(), ["renamed"])
        self.assertEqual(self.errors(), [])

    def test_a_session_with_no_turn_sends_nothing_and_logs_nothing(self):
        self.hook({"hook_event_name": "SessionEnd", "sessionId": SESSION, "reason": "exit"})
        self.assertEqual(self.sent, [])
        self.assertEqual(self.errors(), [])

    def test_a_started_session_with_no_turn_sends_nothing_and_logs_nothing(self):
        # The CLI writes the session's transcript before its first prompt.
        transcript = self.copilot_home / "session-state" / SESSION / "events.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text(json.dumps({"type": "session.start",
                                          "data": {"sessionId": SESSION}}) + "\n")
        self.hook({"hook_event_name": "SessionEnd", "sessionId": SESSION})
        self.assertEqual(self.sent, [])
        self.assertEqual(self.errors(), [])

    def test_a_turn_already_sent_by_its_stop_is_not_sent_again(self):
        path = self.cli_transcript(SESSION, [("fix the bug", "fixed")])
        self.hook({"hook_event_name": "Stop", "session_id": SESSION, "transcript_path": path})
        self.hook({"hook_event_name": "SessionEnd", "sessionId": SESSION})
        self.assertEqual(self.sent_replies(), ["fixed"])
        self.assertEqual(self.errors(), [])

    def test_a_stop_without_a_transcript_path_is_still_an_error(self):
        # Stop documents transcript_path, so its absence is unexpected and stays visible.
        self.hook({"hook_event_name": "Stop", "session_id": SESSION})
        self.assertEqual(self.sent, [])
        self.assertTrue(any("transcript missing" in line for line in self.errors()))


class TestCleanupKeepsEndingSessionsFindable(_HookRun):
    """Cleanup keeps only the newest session's rows. Another session that is still open must
    keep its newest Stop, the only row that records where its transcript is."""

    def setUp(self):
        super().setUp()
        limit = patch.object(unbound, "AUDIT_LOG_TOTAL_LIMIT", 6)
        limit.start()
        self.addCleanup(limit.stop)

    def _busy_other_session(self, session="sess-b", stops=6):
        turns = []
        for index in range(stops):
            turns.append(("other %d" % index, "other reply %d" % index))
            path = self.cli_transcript(session, turns)
            self.hook({"hook_event_name": "Stop", "session_id": session, "transcript_path": path})
        return path

    def test_an_evicted_session_still_sends_its_last_turn_at_session_end(self):
        # A VS Code remote transcript: nothing on disk names it, only the logged Stop does.
        transcript = (self.home / ".vscode-server" / "data" / "User" / "workspaceStorage" / "h"
                      / "GitHub.copilot-chat" / "transcripts" / (SESSION + ".jsonl"))
        path = _write_transcript(transcript, [("first", "first reply")])
        self.prompt_logged(SESSION, path)
        self.hook({"hook_event_name": "Stop", "session_id": SESSION, "transcript_path": path})
        self._busy_other_session()
        # A second turn lands, then the window closes before its Stop fires.
        _write_transcript(transcript, [("first", "first reply"), ("second", "second reply")])
        self.hook({"hook_event_name": "SessionEnd", "sessionId": SESSION})
        self.assertEqual(self.sent_replies().count("second reply"), 1)
        self.assertEqual(self.sent_replies().count("first reply"), 1)
        self.assertEqual(self.errors(), [])

    def test_a_turnless_session_end_does_not_evict_the_open_session(self):
        b_path = self._busy_other_session(stops=3)
        self.hook({"hook_event_name": "SessionEnd", "sessionId": "sess-empty"})
        self.hook({"hook_event_name": "SessionEnd", "sessionId": "sess-empty-2"})
        self.hook({"hook_event_name": "SessionEnd", "sessionId": "sess-empty-3"})
        stops = [log for log in unbound.load_existing_logs()
                 if log["event"].get("hook_event_name") == "Stop"
                 and log["event"].get("transcript_path") == b_path]
        self.assertEqual(len(stops), 3, "the open session's rows were evicted")
        self.assertEqual(self.errors(), [])

    def test_a_resumed_session_keeps_its_new_prompt_over_an_idle_one(self):
        # A's retained Stop sits before B's rows; once A resumes, A is the newest session, not B.
        a_path = self.cli_transcript(SESSION, [("first", "first reply")])
        self.prompt_logged(SESSION, a_path)
        self.hook({"hook_event_name": "Stop", "session_id": SESSION, "transcript_path": a_path})
        self._busy_other_session()
        self.prompt_logged(SESSION, a_path)
        unbound.cleanup_old_logs()
        prompts = [log for log in unbound.load_existing_logs()
                   if log["event"].get("hook_event_name") == "UserPromptSubmit"
                   and log["event"].get("session_id") == SESSION]
        self.assertEqual(len(prompts), 1, "the resumed session's prompt was evicted")

    def test_the_log_stays_bounded(self):
        for index in range(30):
            path = self.cli_transcript("s%d" % index, [("p", "r")])
            self.hook({"hook_event_name": "Stop", "session_id": "s%d" % index,
                       "transcript_path": path})
        # The newest session's rows, plus one Stop and one marker for each of the 20 before it.
        self.assertLessEqual(len(unbound.load_existing_logs()),
                             unbound.AUDIT_LOG_TOTAL_LIMIT + 40)

    def test_the_active_session_stays_bounded_while_another_keeps_its_stop(self):
        # B's retained Stop keeps two sessions in the log, which must not exempt A from the limit.
        self._busy_other_session(stops=1)
        turns = []
        for index in range(40):
            turns.append(("prompt %d" % index, "reply %d" % index))
            path = self.cli_transcript(SESSION, turns)
            self.hook({"hook_event_name": "Stop", "session_id": SESSION, "transcript_path": path})
        rows = [log for log in unbound.load_existing_logs()
                if log["event"].get("hook_event_name") != unbound.FORWARDED_TOOLS_EVENT]
        self.assertLessEqual(len(rows), unbound.AUDIT_LOG_TOTAL_LIMIT + unbound.KEPT_SESSION_STOPS)

    def test_a_turn_whose_marker_was_evicted_is_not_sent_again(self):
        a_path = self.cli_transcript(SESSION, [("first", "first reply")])
        self.prompt_logged(SESSION, a_path)
        self.hook({"hook_event_name": "Stop", "session_id": SESSION, "transcript_path": a_path})
        _log_stop_hook_ran(a_path)
        for index in range(unbound.KEPT_SESSION_MARKERS + 2):
            self._busy_other_session(session="o%d" % index, stops=1)
        self.hook({"hook_event_name": "SessionEnd", "sessionId": SESSION})
        self.assertEqual(self.sent_replies().count("first reply"), 1)

    def test_a_sent_turn_is_not_resent_when_copilot_writes_to_the_transcript_at_exit(self):
        now = datetime.now(timezone.utc).isoformat()
        a_path = self.cli_transcript(SESSION, [])
        Path(a_path).write_text("".join(json.dumps(line) + "\n" for line in [
            {"type": "user.message", "id": "u0", "timestamp": now, "data": {"content": "first"}},
            {"type": "assistant.message", "timestamp": now, "data": {"content": "first reply"}},
        ]), encoding="utf-8")
        self.prompt_logged(SESSION, a_path)
        self.hook({"hook_event_name": "Stop", "session_id": SESSION, "transcript_path": a_path})
        _log_stop_hook_ran(a_path)
        for index in range(unbound.KEPT_SESSION_MARKERS + 2):
            self._busy_other_session(session="o%d" % index, stops=1)
        # The CLI logs the SessionEnd hook and its shutdown in events.jsonl before the hook runs.
        later = datetime.now(timezone.utc).isoformat()
        with open(a_path, "a", encoding="utf-8") as transcript:
            for kind in ("hook.start", "session.shutdown"):
                transcript.write(json.dumps({"type": kind, "timestamp": later, "data": {}}) + "\n")
        self.hook({"hook_event_name": "SessionEnd", "sessionId": SESSION})
        self.assertEqual(self.sent_replies().count("first reply"), 1)

    def test_a_turn_with_no_stop_is_sent_though_other_sessions_sent_after_it(self):
        now = datetime.now(timezone.utc).isoformat()
        a_path = self.cli_transcript(SESSION, [])
        Path(a_path).write_text("".join(json.dumps(line) + "\n" for line in [
            {"type": "user.message", "id": "u0", "timestamp": now, "data": {"content": "first"}},
            {"type": "assistant.message", "timestamp": now, "data": {"content": "first reply"}},
        ]), encoding="utf-8")
        self.prompt_logged(SESSION, a_path)
        for index in range(unbound.KEPT_SESSION_MARKERS + 2):
            self._busy_other_session(session="o%d" % index, stops=1)
        self.hook({"hook_event_name": "SessionEnd", "sessionId": SESSION})
        self.assertEqual(self.sent_replies().count("first reply"), 1)

    def test_a_turn_written_after_other_sessions_sent_is_still_sent(self):
        for index in range(unbound.KEPT_SESSION_MARKERS + 2):
            self._busy_other_session(session="o%d" % index, stops=1)
        a_path = self.cli_transcript(SESSION, [("first", "first reply")])
        self.prompt_logged(SESSION, a_path)
        self.hook({"hook_event_name": "SessionEnd", "sessionId": SESSION})
        self.assertEqual(self.sent_replies().count("first reply"), 1)

