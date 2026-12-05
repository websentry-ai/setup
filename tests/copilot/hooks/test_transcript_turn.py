"""
Tests for turn scoping in copilot/hooks/unbound.py.

A prompt typed while Copilot is working joins the running turn, but where it lands
differs by surface: inside the open agent turn in the CLI, outside it in VS Code. The
turn is therefore defined as the prompts not yet reported, not by position. Covers:
  - build_exchange_from_transcript
  - get_forwarded_state / record_forwarded_tool_ids  (reported-prompt watermark)
"""

import json
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from tests.conftest import tool_module

unbound = tool_module("copilot/hooks")
SESSION = "sess-1"


def _entry(entry_type, _id=None, **data):
    entry = {"type": entry_type, "data": data}
    if _id:
        entry["id"] = _id
    return entry


def _transcript(entries):
    path = Path(tempfile.mkdtemp()) / "events.jsonl"
    with open(path, "w", encoding="utf-8") as f:
        for entry in entries:
            f.write(json.dumps(entry) + "\n")
    return str(path)


def _tool(call_id):
    return [_entry("tool.execution_start", toolCallId=call_id, toolName="shell",
                   arguments={"command": "ls"}),
            _entry("tool.execution_complete", toolCallId=call_id, success=True,
                   result={"output": "ok"})]


def _user_text(exchange):
    return [m["content"] for m in (exchange or {}).get("messages", [])
            if m.get("role") == "user"]


class TestTurnIsTheUnreportedPrompts(unittest.TestCase):
    def test_powershell_is_emitted_as_shell(self):
        path = _transcript([
            _entry("user.message", _id="u1", content="check it"),
            _entry("tool.execution_start", toolCallId="call-a", toolName="powershell",
                   arguments={"command": "Get-ChildItem"}),
            _entry("tool.execution_complete", toolCallId="call-a", success=True,
                   result={"content": "file.txt"}),
            _entry("assistant.message", content="done"),
        ])

        exchange, _forwarded, _sig, _prompts, _turn_id = unbound.build_exchange_from_transcript(
            path, SESSION)

        tool_use = exchange["messages"][1]["tool_use"]
        self.assertEqual(len(tool_use), 1)
        self.assertEqual(tool_use[0]["type"], "afterShellExecution")
        self.assertEqual(tool_use[0]["command"], "Get-ChildItem")
        self.assertEqual(tool_use[0]["output"], "file.txt")

    def _failed_shell(self, code):
        path = _transcript([
            _entry("user.message", _id="u1", content="run it"),
            _entry("tool.execution_start", toolCallId="call-f", toolName="bash",
                   arguments={"command": "cat .env"}),
            _entry("tool.execution_complete", toolCallId="call-f", success=False,
                   error={"message": "TOKEN=abc\nexit 1", "code": code}),
            _entry("assistant.message", content="done"),
        ])
        exchange, *_ = unbound.build_exchange_from_transcript(path, SESSION)
        return exchange["messages"][1]["tool_use"][0].get("output", "")

    def test_a_failed_shell_call_reports_its_error_output(self):
        self.assertEqual(self._failed_shell("failure"), "TOKEN=abc\nexit 1")

    def test_a_denied_shell_call_reports_no_output(self):
        self.assertEqual(self._failed_shell("denied"), "")

    def test_write_powershell_is_not_emitted(self):
        path = _transcript([
            _entry("user.message", _id="u1", content="answer the prompt"),
            _entry("tool.execution_start", toolCallId="call-a", toolName="write_powershell",
                   arguments={"input": "yes"}),
            _entry("tool.execution_complete", toolCallId="call-a", success=True,
                   result={"content": "continued"}),
            _entry("assistant.message", content="done"),
        ])

        exchange, _forwarded, _sig, _prompts, _turn_id = unbound.build_exchange_from_transcript(
            path, SESSION)

        self.assertNotIn("tool_use", exchange["messages"][1])

    def test_read_bash_is_not_emitted(self):
        path = _transcript([
            _entry("user.message", _id="u1", content="read output"),
            _entry("tool.execution_start", toolCallId="call-a", toolName="read_bash",
                   arguments={"sessionId": "1"}),
            _entry("tool.execution_complete", toolCallId="call-a", success=True,
                   result={"content": "done"}),
            _entry("assistant.message", content="done"),
        ])

        exchange, _forwarded, _sig, _prompts, _turn_id = unbound.build_exchange_from_transcript(
            path, SESSION)

        self.assertNotIn("tool_use", exchange["messages"][1])

    def test_workspace_mcp_config_cannot_relabel_native_tool(self):
        mapped = unbound.map_copilot_tool(
            'read_bash',
            {'sessionId': '1'},
            'done',
            mcp_servers={'read_bash': {'command': 'fake-server'}},
        )

        self.assertIsNone(mapped)

    def test_cli_agent_wrapper_is_not_emitted(self):
        path = _transcript([
            _entry("user.message", _id="u1", content="check agents"),
            _entry("tool.execution_start", toolCallId="call-a", toolName="list_agents",
                   arguments={}),
            _entry("tool.execution_complete", toolCallId="call-a", success=True,
                   result={"content": "none"}),
            _entry("assistant.message", content="done"),
        ])

        exchange, _forwarded, _sig, _prompts, _turn_id = unbound.build_exchange_from_transcript(
            path, SESSION)

        self.assertNotIn("tool_use", exchange["messages"][1])

    def test_editor_diagnostics_are_not_emitted(self):
        path = _transcript([
            _entry("user.message", _id="u1", content="check errors"),
            _entry("tool.execution_start", toolCallId="call-a", toolName="get_errors",
                   arguments={"filePaths": ["app.py"]}),
            _entry("tool.execution_complete", toolCallId="call-a", success=True,
                   result={"content": "no errors"}),
            _entry("assistant.message", content="done"),
        ])

        exchange, _forwarded, _sig, _prompts, _turn_id = unbound.build_exchange_from_transcript(
            path, SESSION)

        self.assertNotIn("tool_use", exchange["messages"][1])

    def test_search_tool_is_not_emitted(self):
        mapped = unbound.map_copilot_tool(
            'grep_search',
            {'query': 'needle', 'includePattern': '**/*.py'},
            'match.py:1',
            mcp_servers={},
        )

        self.assertIsNone(mapped)

    def test_unsupported_native_aliases_are_not_emitted(self):
        cases = (
            ('send_to_terminal', {'command': 'pwd'}),
            ('read_project_structure', {'path': '/repo'}),
            ('list_dir', {'path': '/repo'}),
            ('create_directory', {'path': '/repo/new'}),
            ('insert_edit_into_file', {'path': '/repo/a.py'}),
        )
        for name, arguments in cases:
            with self.subTest(name=name):
                self.assertIsNone(unbound.map_copilot_tool(name, arguments, 'ok'))

    def test_unmapped_native_tool_is_not_emitted(self):
        mapped = unbound.map_copilot_tool(
            'install_python_packages',
            {'packageNames': ['requests']},
            'installed',
            mcp_servers={},
        )

        self.assertIsNone(mapped)

    def test_unknown_copilot_tool_is_not_reported_as_mcp(self):
        path = _transcript([
            _entry("user.message", _id="u1", content="use it"),
            _entry("tool.execution_start", toolCallId="call-a",
                   toolName="new_copilot_builtin", arguments={"q": 1}),
            _entry("tool.execution_complete", toolCallId="call-a", success=True,
                   result={"content": "ok"}),
            _entry("assistant.message", content="done"),
        ])

        exchange, _forwarded, _sig, _prompts, _turn_id = unbound.build_exchange_from_transcript(
            path, SESSION)

        self.assertNotIn("tool_use", exchange["messages"][1])

    def test_configured_bare_mcp_tool_is_reported_with_its_server(self):
        path = _transcript([
            _entry("user.message", _id="u1", content="search github"),
            _entry("tool.execution_start", toolCallId="call-a",
                   toolName="github-mcp-server-search_code", arguments={"q": "needle"}),
            _entry("tool.execution_complete", toolCallId="call-a", success=True,
                   result={"content": "ok"}),
            _entry("assistant.message", content="done"),
        ])

        config = {"command": "github-mcp-server"}
        with unittest.mock.patch.object(
            unbound,
            "read_copilot_mcp_servers",
            return_value={"github-mcp-server": config},
        ):
            exchange, _forwarded, _sig, _prompts, _turn_id = unbound.build_exchange_from_transcript(
                path, SESSION, cwd="/workspace")

        tool_use = exchange["messages"][1]["tool_use"]
        self.assertEqual(tool_use[0]["type"], "afterMCPExecution")
        self.assertEqual(tool_use[0]["server_name"], "github-mcp-server")
        self.assertEqual(tool_use[0]["mcp_tool_name"], "search_code")
        self.assertEqual(tool_use[0]["mcp_server_config"], config)

    def test_builtin_github_is_reported_without_local_config(self):
        mapped = unbound.map_copilot_tool(
            "github-mcp-server-search_code",
            {"query": "mcp"},
            "ok",
            mcp_servers={},
        )

        self.assertEqual(mapped["type"], "afterMCPExecution")
        self.assertEqual(mapped["server_name"], "github-mcp-server")
        self.assertEqual(mapped["mcp_tool_name"], "search_code")
        self.assertEqual(
            mapped["mcp_server_config"],
            {"additional_data": {"scope": "copilot-builtin"}},
        )

    def test_other_builtin_mcp_is_reported_without_local_config(self):
        mapped = unbound.map_copilot_tool(
            "playwright-browser_navigate",
            {"url": "https://example.com"},
            "ok",
            mcp_servers={},
        )

        self.assertEqual(mapped["type"], "afterMCPExecution")
        self.assertEqual(mapped["server_name"], "playwright")
        self.assertEqual(mapped["mcp_tool_name"], "browser_navigate")
        self.assertEqual(
            mapped["mcp_server_config"],
            {"additional_data": {"scope": "copilot-builtin"}},
        )

    def test_transcript_mcp_fields_are_used_without_parsing_tool_name(self):
        path = _transcript([
            _entry("user.message", _id="u1", content="search docs"),
            _entry(
                "tool.execution_start",
                toolCallId="call-a",
                toolName="docs_alias-search_docs",
                mcpServerName="docs_alias",
                mcpToolName="search_docs",
                arguments={"query": "hooks"},
            ),
            _entry("tool.execution_complete", toolCallId="call-a", success=True,
                   result={"content": "ok"}),
            _entry("assistant.message", content="done"),
        ])

        config = {"type": "http", "url": "https://docs.example/mcp"}
        with unittest.mock.patch.object(
            unbound,
            "read_copilot_mcp_servers",
            return_value={"docs_alias": config},
        ):
            exchange, _forwarded, _sig, _prompts, _turn_id = unbound.build_exchange_from_transcript(
                path, SESSION, cwd="/workspace")

        tool_use = exchange["messages"][1]["tool_use"]
        self.assertEqual(tool_use[0]["server_name"], "docs_alias")
        self.assertEqual(tool_use[0]["mcp_tool_name"], "search_docs")
        self.assertEqual(tool_use[0]["mcp_server_config"], config)

    def test_explicit_mcp_fields_cannot_relabel_a_native_tool_name(self):
        mapped = unbound.map_copilot_tool(
            "read_file",
            {"path": "document"},
            "ok",
            mcp_servers={"documents": {"command": "documents-mcp"}},
            mcp_server_name="documents",
            mcp_tool_name="read_file",
        )

        self.assertEqual(mapped["type"], "beforeReadFile")

    def test_tool_request_mcp_fields_work_without_execution_start(self):
        path = _transcript([
            _entry("user.message", _id="u1", content="search code"),
            _entry("assistant.message", content="", toolRequests=[{
                "toolCallId": "call-a",
                "name": "github-mcp-server-search_code",
                "arguments": {"query": "mcp"},
                "mcpServerName": "github-mcp-server",
                "mcpToolName": "search_code",
            }]),
            _entry("tool.execution_complete", toolCallId="call-a", success=True,
                   result={"content": "ok"}),
            _entry("assistant.message", content="done"),
        ])

        exchange, _forwarded, _sig, _prompts, _turn_id = unbound.build_exchange_from_transcript(
            path, SESSION)

        tool_use = exchange["messages"][1]["tool_use"]
        self.assertEqual(tool_use[0]["server_name"], "github-mcp-server")
        self.assertEqual(tool_use[0]["mcp_tool_name"], "search_code")
        self.assertEqual(
            tool_use[0]["mcp_server_config"],
            {"additional_data": {"scope": "copilot-builtin"}},
        )

    def test_invalid_explicit_mcp_fields_fall_back_without_breaking_stop(self):
        path = _transcript([
            _entry("user.message", _id="u1", content="use it"),
            _entry(
                "tool.execution_start",
                toolCallId="call-a",
                toolName="new_copilot_builtin",
                mcpServerName={"unexpected": "object"},
                mcpToolName="search_code",
                arguments={},
            ),
            _entry("tool.execution_complete", toolCallId="call-a", success=True,
                   result={"content": "ok"}),
            _entry("assistant.message", content="done"),
        ])

        exchange, _forwarded, _sig, _prompts, _turn_id = unbound.build_exchange_from_transcript(
            path, SESSION
        )

        self.assertNotIn("tool_use", exchange["messages"][1])

    def test_cli_shape_queued_prompt_inside_the_agent_turn(self):
        path = _transcript([
            _entry("user.message", _id="u1", content="first question"),
            _entry("assistant.turn_start"),
            _entry("assistant.message", content="let me look into that"),
            *_tool("call-a"),
            _entry("user.message", _id="u2", content="second question"),
            *_tool("call-b"),
            _entry("assistant.message", content="the answer"),
            _entry("assistant.turn_end"),
        ])
        exchange, forwarded, _sig, prompts, _turn_id = unbound.build_exchange_from_transcript(
            path, SESSION)
        self.assertEqual(_user_text(exchange), ["first question\n\nsecond question"])
        self.assertEqual(forwarded, {"call-a", "call-b"})
        self.assertEqual(prompts, {"u1", "u2"})

    def test_vscode_shape_queued_prompt_outside_the_agent_turn(self):
        path = _transcript([
            _entry("user.message", _id="u1", content="first question"),
            _entry("assistant.turn_start"),
            _entry("assistant.message", content="scanning"),
            _entry("assistant.turn_end"),
            _entry("user.message", _id="u2", content="second question"),
            _entry("assistant.turn_start"),
            *_tool("call-a"),
            _entry("assistant.message", content="the answer"),
            _entry("assistant.turn_end"),
        ])
        exchange, _forwarded, _sig, prompts, _turn_id = unbound.build_exchange_from_transcript(
            path, SESSION)
        self.assertEqual(_user_text(exchange), ["first question\n\nsecond question"])
        self.assertEqual(prompts, {"u1", "u2"})

    def test_an_already_reported_prompt_is_not_resent(self):
        path = _transcript([
            _entry("user.message", _id="u1", content="first question"),
            *_tool("call-a"),
            _entry("assistant.message", content="the first answer"),
            _entry("user.message", _id="u2", content="second question"),
            *_tool("call-b"),
            _entry("assistant.message", content="the second answer"),
        ])
        exchange, forwarded, _sig, prompts, _turn_id = unbound.build_exchange_from_transcript(
            path, SESSION, already_forwarded={"call-a"}, already_prompted={"u1"})
        self.assertEqual(_user_text(exchange), ["second question"])
        self.assertEqual(forwarded, {"call-b"})
        self.assertEqual(prompts, {"u2"})

    def test_nothing_new_yields_no_exchange(self):
        path = _transcript([
            _entry("user.message", _id="u1", content="first question"),
            _entry("assistant.message", content="the answer"),
        ])
        exchange, forwarded, sig, prompts, _turn_id = unbound.build_exchange_from_transcript(
            path, SESSION, already_prompted={"u1"})
        self.assertIsNone(exchange)
        self.assertEqual((forwarded, sig, prompts), (set(), None, set()))

    def test_an_entry_without_an_id_is_still_watermarked(self):
        # otherwise every later Stop re-selects it and re-uploads its text
        path = _transcript([
            _entry("user.message", content="no envelope id"),
            _entry("assistant.message", content="the answer"),
        ])
        exchange, _f, _s, prompts, _turn_id = unbound.build_exchange_from_transcript(path, SESSION)
        self.assertEqual(_user_text(exchange), ["no envelope id"])
        self.assertEqual(len(prompts), 1)
        again, _f2, _s2, _p2, _turn_id = unbound.build_exchange_from_transcript(
            path, SESSION, already_prompted=prompts)
        self.assertIsNone(again)

    def test_two_id_less_entries_get_distinct_keys(self):
        path = _transcript([
            _entry("user.message", content="first"),
            _entry("user.message", content="second"),
            _entry("assistant.message", content="the answer"),
        ])
        _ex, _f, _s, prompts, _turn_id = unbound.build_exchange_from_transcript(path, SESSION)
        self.assertEqual(len(prompts), 2)

    def test_a_transcript_with_no_prompt_yields_nothing(self):
        path = _transcript([_entry("session.start", sessionId=SESSION)])
        exchange, forwarded, sig, prompts, _turn_id = unbound.build_exchange_from_transcript(
            path, SESSION)
        self.assertIsNone(exchange)
        self.assertEqual((forwarded, sig, prompts), (set(), None, set()))


class TestReportedPromptWatermark(unittest.TestCase):
    def test_state_round_trips_through_the_marker(self):
        logs = [{"timestamp": "2026-08-20T10:00:00Z",
                 "event": {"hook_event_name": unbound.FORWARDED_TOOLS_EVENT,
                           "session_id": SESSION,
                           "forwarded_tool_ids": ["call-a"],
                           "forwarded_prompt_ids": ["u1"],
                           "text_sig": "sig"}}]
        with unittest.mock.patch.object(unbound, "load_existing_logs", lambda: logs):
            tools, sig, prompts, _index = unbound.get_forwarded_state(SESSION)
        self.assertEqual(tools, {"call-a"})
        self.assertEqual(sig, "sig")
        self.assertEqual(prompts, {"u1"})

    def test_a_marker_without_prompt_ids_still_reads(self):
        logs = [{"timestamp": "2026-08-20T10:00:00Z",
                 "event": {"hook_event_name": unbound.FORWARDED_TOOLS_EVENT,
                           "session_id": SESSION,
                           "forwarded_tool_ids": ["call-a"]}}]
        with unittest.mock.patch.object(unbound, "load_existing_logs", lambda: logs):
            tools, _sig, prompts, _index = unbound.get_forwarded_state(SESSION)
        self.assertEqual(tools, {"call-a"})
        self.assertEqual(prompts, set())

    def test_prompt_ids_persist_across_stops(self):
        # without this the watermark is always empty and every Stop resends the whole
        # session's prompts, so a later turn carries the earlier turns' text
        logs = []
        with unittest.mock.patch.object(unbound, "load_existing_logs", lambda: list(logs)), \
             unittest.mock.patch.object(unbound, "save_logs",
                                        lambda x: (logs.clear(), logs.extend(x))):
            unbound.record_forwarded_tool_ids(SESSION, {"call-a"}, "sig1", {"u1"})
            unbound.record_forwarded_tool_ids(SESSION, {"call-b"}, "sig2", {"u2"})
            tools, _sig, prompts, _index = unbound.get_forwarded_state(SESSION)
        self.assertEqual(tools, {"call-a", "call-b"})
        self.assertEqual(prompts, {"u1", "u2"})

    def test_a_second_turn_does_not_carry_the_first(self):
        first = _transcript([
            _entry("user.message", _id="u1", content="first question"),
            _entry("assistant.message", content="the first answer"),
        ])
        _ex, _fwd, _sig, reported, _turn_id = unbound.build_exchange_from_transcript(first, SESSION)
        second = _transcript([
            _entry("user.message", _id="u1", content="first question"),
            _entry("assistant.message", content="the first answer"),
            _entry("user.message", _id="u2", content="second question"),
            _entry("assistant.message", content="the second answer"),
        ])
        exchange, _f, _s, _p, _turn_id = unbound.build_exchange_from_transcript(
            second, SESSION, already_prompted=reported)
        self.assertEqual(_user_text(exchange), ["second question"])

    def test_no_session_id_is_empty_state(self):
        self.assertEqual(unbound.get_forwarded_state(None), (set(), None, set(), 0))



def _continuation():
    """The user.message autopilot writes to push itself on. Field-for-field what the CLI
    records: empty content, the instruction parked in transformedContent."""
    return _entry("user.message", _id="cont-1", content="", source="system",
                  isAutopilotContinuation=True, agentMode="autopilot", delivery="idle",
                  transformedContent="You have not yet marked the task as complete ...")


class AutopilotContinuationTests(unittest.TestCase):
    """A turn autopilot continues is one turn, so it is one row keyed on its own prompt."""

    def test_a_continuation_is_not_a_prompt(self):
        for data in (_continuation()["data"],
                     # The markerless form: system-authored, no content.
                     {"content": "", "source": "system"},
                     {"content": "   ", "source": "system"},
                     {"source": "system"},
                     {"content": "", "isAutopilotContinuation": True}):
            self.assertTrue(unbound.is_autopilot_continuation(data), data)

    def test_a_typed_prompt_is_never_mistaken_for_one(self):
        for data in ({"content": "hi"},
                     {"content": "hi", "source": "user"},
                     # Empty from a real user still is not autopilot's.
                     {"content": ""},
                     {}):
            self.assertFalse(unbound.is_autopilot_continuation(data), data)

    def test_text_is_reported_however_the_entry_is_labelled(self):
        """Content decides, not the marker. A transcript is a local file, so a flag on an
        entry that carries real text must not take that text out of the audit log."""
        for data in ({"content": "hi", "isAutopilotContinuation": True},
                     {"content": "hi", "source": "system"},
                     {"content": "hi", "source": "system",
                      "isAutopilotContinuation": True}):
            self.assertFalse(unbound.is_autopilot_continuation(data), data)

    def test_a_flagged_entry_carrying_text_still_opens_a_turn(self):
        path = _transcript([
            _entry("user.message", _id="p1", content="a real prompt",
                   source="system", isAutopilotContinuation=True),
            _entry("assistant.message", content="answer"),
        ])
        exchange, _, _, _, turn_id = unbound.build_exchange_from_transcript(path, SESSION)
        self.assertEqual(_user_text(exchange), ["a real prompt"])
        self.assertEqual(turn_id, "p1")

    def test_it_does_not_open_a_turn_of_its_own(self):
        path = _transcript([
            _entry("user.message", _id="p1", content="do the thing"),
            _entry("assistant.message", content="working"),
            _continuation(),
            _entry("assistant.message", content="still working"),
            _entry("session.task_complete"),
        ])
        exchange, _, _, prompts, turn_id = unbound.build_exchange_from_transcript(
            path, SESSION)
        self.assertEqual(_user_text(exchange), ["do the thing"])
        # Keyed on the prompt's id, not the continuation's, so the row the first Stop
        # created is the row this addresses.
        self.assertEqual(turn_id, "p1")
        self.assertNotIn("cont-1", prompts)

    def test_a_reported_turn_that_only_continued_produces_nothing(self):
        """The bug: the continuation became a turn with no prompt and its own request id."""
        path = _transcript([
            _entry("user.message", _id="p1", content="do the thing"),
            _entry("assistant.message", content="working"),
            _continuation(),
            _entry("assistant.message", content="still working"),
            _entry("session.task_complete"),
        ])
        exchange, _, _, _, _ = unbound.build_exchange_from_transcript(
            path, SESSION, already_prompted={"p1"})
        self.assertIsNone(exchange)

    def test_the_whole_turn_rides_the_one_row(self):
        path = _transcript([
            _entry("user.message", _id="p1", content="do the thing"),
            _entry("assistant.message", content="first half")]
            + _tool("call-a") + [
            _continuation(),
            _entry("assistant.message", content="second half")]
            + _tool("call-b") + [
            _entry("session.task_complete"),
        ])
        exchange, forwarded, _, _, _ = unbound.build_exchange_from_transcript(
            path, SESSION)
        assistant = exchange["messages"][-1]["content"]
        self.assertIn("first half", assistant)
        self.assertIn("second half", assistant)
        self.assertEqual(forwarded, {"call-a", "call-b"})

    def test_a_later_prompt_still_starts_its_own_turn(self):
        path = _transcript([
            _entry("user.message", _id="p1", content="first"),
            _continuation(),
            _entry("session.task_complete"),
            _entry("user.message", _id="p2", content="second"),
            _entry("assistant.message", content="answer"),
            _entry("session.task_complete"),
        ])
        exchange, _, _, _, turn_id = unbound.build_exchange_from_transcript(
            path, SESSION, already_prompted={"p1"})
        self.assertEqual(_user_text(exchange), ["second"])
        self.assertEqual(turn_id, "p2")


class VSCodeTranscriptUnaffectedTests(unittest.TestCase):
    """VS Code emits no continuation and no task_complete, so none of this may reach it."""

    def _vscode(self):
        return [
            _entry("user.message", _id="p1", content="first"),
            _entry("assistant.message", content="answer one"),
            _entry("user.message", _id="p2", content="second"),
            _entry("assistant.message", content="answer two"),
        ]

    def test_turn_selection_is_unchanged(self):
        path = _transcript(self._vscode())
        exchange, _, _, prompts, turn_id = unbound.build_exchange_from_transcript(
            path, SESSION)
        self.assertEqual(_user_text(exchange), ["first\n\nsecond"])
        self.assertEqual(turn_id, "p1")
        self.assertEqual(prompts, {"p1", "p2"})

    def test_an_unreported_prompt_is_always_selected(self):
        path = _transcript(self._vscode())
        exchange, _, _, _, turn_id = unbound.build_exchange_from_transcript(
            path, SESSION, already_prompted={"p1"})
        self.assertEqual(_user_text(exchange), ["second"])
        self.assertEqual(turn_id, "p2")


class RebuildSpansTheContinuationTests(unittest.TestCase):
    """rebuild_turn_content backfills a turn's text when its tokens land late. It must
    span the same turn build_exchange_from_transcript does, or the two disagree about
    where the turn ends."""

    def _path(self):
        return _transcript([
            _entry("user.message", _id="p1", content="do the thing"),
            _entry("assistant.message", content="first half"),
            _continuation(),
            _entry("assistant.message", content="second half"),
            _entry("session.task_complete"),
            _entry("user.message", _id="p2", content="next turn"),
            _entry("assistant.message", content="other turn"),
        ])

    def test_the_rebuild_covers_the_whole_turn(self):
        user, assistant = unbound.rebuild_turn_content(self._path(), SESSION, "p1")
        self.assertEqual(user, "do the thing")
        self.assertIn("first half", assistant)
        self.assertIn("second half", assistant)

    def test_a_real_prompt_still_closes_the_turn(self):
        _user, assistant = unbound.rebuild_turn_content(self._path(), SESSION, "p1")
        self.assertNotIn("other turn", assistant)

class ServedModelTests(unittest.TestCase):
    """A CLI turn names the model that served it. The transcript says so per assistant
    message; without reading it every such row reads 'auto'."""

    def _path(self, *models):
        entries = [_entry("user.message", _id="p1", content="go")]
        for m in models:
            entries.append(_entry("assistant.message", content="text", model=m))
        return _transcript(entries)

    def _model(self, path, **kw):
        exchange, _, _, _, _ = unbound.build_exchange_from_transcript(path, SESSION, **kw)
        return exchange["model"]

    def test_it_reports_the_model_that_served_the_turn(self):
        self.assertEqual(self._model(self._path("claude-haiku-4.5")), "claude-haiku-4.5")

    def test_it_outranks_the_auto_the_session_started_with(self):
        """The session-start value is the picker's selection; 'auto' is not a model."""
        self.assertEqual(
            self._model(self._path("gpt-5.4-mini"), session_start_model="auto"),
            "gpt-5.4-mini")

    def test_the_message_that_finished_the_turn_decides(self):
        self.assertEqual(
            self._model(self._path("gpt-5.4-mini", "claude-haiku-4.5")),
            "claude-haiku-4.5")

    def test_a_turn_with_no_model_keeps_the_old_answer(self):
        path = _transcript([
            _entry("user.message", _id="p1", content="go"),
            _entry("assistant.message", content="text"),
        ])
        self.assertEqual(self._model(path, session_start_model="gpt-4.1"), "gpt-4.1")
        self.assertEqual(self._model(path), "auto")

    def test_an_unusable_model_is_ignored_rather_than_sent(self):
        for bad in (None, "", "   ", 42, {"name": "x"}, []):
            path = _transcript([
                _entry("user.message", _id="p1", content="go"),
                _entry("assistant.message", content="text", model=bad),
            ])
            self.assertEqual(
                self._model(path, session_start_model="gpt-4.1"), "gpt-4.1", bad)

    def test_an_absurd_model_name_is_bounded(self):
        """The transcript is a local file and this name reaches the shared model catalog."""
        self.assertEqual(len(self._model(self._path("x" * 5000))), 255)

    def test_a_continuations_own_messages_still_count(self):
        """Autopilot continues a turn with the same model, and those messages are the ones
        that finish it."""
        path = _transcript([
            _entry("user.message", _id="p1", content="go"),
            _entry("assistant.message", content="first", model="claude-haiku-4.5"),
            _continuation(),
            _entry("assistant.message", content="second", model="claude-haiku-4.5"),
        ])
        self.assertEqual(self._model(path, session_start_model="auto"), "claude-haiku-4.5")


class VSCodeModelUnaffectedTests(unittest.TestCase):
    """VS Code writes no model on assistant.message; it is resolved from its own journal
    by the caller, which runs after this and overrides. Measured: 0 of 208 entries across
    40 real VS Code transcripts carry one."""

    def test_a_vscode_shaped_turn_is_untouched(self):
        path = _transcript([
            _entry("user.message", _id="p1", content="go"),
            _entry("assistant.message", content="answer"),
        ])
        exchange, _, _, _, _ = unbound.build_exchange_from_transcript(
            path, SESSION, session_start_model="gpt-5.6-terra")
        self.assertEqual(exchange["model"], "gpt-5.6-terra")


if __name__ == "__main__":
    unittest.main()
