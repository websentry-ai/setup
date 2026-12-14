"""A shell call that names a path outside any repository is still attributed to the repository it ran in."""

import json
import subprocess

import pytest

from tests.conftest import tool_module


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _clone(path, slug):
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    _git(path, "remote", "add", "origin", "https://github.com/%s.git" % slug)
    return path


@pytest.fixture
def repo(tmp_path):
    return _clone(tmp_path / "web", "acme/web")


@pytest.fixture
def outside(tmp_path):
    """An absolute path that is in no repository."""
    (tmp_path / "logs").mkdir()
    return tmp_path / "logs" / "push.txt"


def _commands(outside):
    return [
        "git push origin main 2>&1 | tail -5 > %s" % outside,
        'git commit -qm "fix %s handling" && git push' % outside,
    ]


def _tool_uses(exchange):
    return [tu for msg in exchange["messages"] for tu in (msg.get("tool_use") or [])]


def _claude_code(command, repo):
    hook = tool_module("claude-code/hooks")
    events = [
        {"event": {"hook_event_name": "UserPromptSubmit", "session_id": "s", "prompt": "push"}},
        {"event": {"hook_event_name": "PostToolUse", "session_id": "s", "tool_name": "Bash",
                   "tool_input": {"command": command}, "tool_response": {}}},
    ]
    [tu] = _tool_uses(hook.build_llm_exchange(events, stop_assistant_message="done", cwd=str(repo)))
    return tu.get("project")


def _augment(command, repo):
    hook = tool_module("augment/hooks")
    stop = {"session_id": "s", "hook_event_name": "Stop", "cwd": str(repo),
            "conversation": {"userPrompt": "push", "agentTextResponse": "done"}}
    post = [{"event": {"hook_event_name": "PostToolUse", "tool_name": "Bash",
                       "tool_input": {"command": command}, "tool_use_id": "tu-1"}}]
    [tu] = _tool_uses(hook.build_llm_exchange(stop, post))
    return tu.get("project")


def _antigravity(command, repo):
    hook = tool_module("antigravity/hooks")
    return hook._repo_for_tool_use("Bash", {"command": command}, str(repo), {})[0]


def _codex(command, repo, tmp_path):
    hook = tool_module("codex/hooks")
    transcript = tmp_path / "rollout.jsonl"
    transcript.write_text("\n".join(json.dumps(line) for line in [
        {"type": "response_item", "timestamp": "2026-08-20T10:00:05Z",
         "payload": {"type": "function_call", "call_id": "c1", "name": "exec_command",
                     "arguments": json.dumps({"cmd": command})}},
        {"type": "response_item", "timestamp": "2026-08-20T10:00:06Z",
         "payload": {"type": "function_call_output", "call_id": "c1", "output": "ok"}},
    ]) + "\n")
    [tu] = hook.parse_codex_transcript_for_tools(str(transcript), session_cwd=str(repo))
    return tu.get("project")


def _copilot(command, repo):
    hook = tool_module("copilot/hooks")
    mapped = hook.map_copilot_tool("bash", {"command": command}, "", shell_state={"dir": str(repo)}, root_projects={})
    return mapped.get("project")


def _cursor(command, repo):
    # A shell event that carries no cwd of its own falls back to the workspace root.
    hook = tool_module("cursor")
    base = {"conversation_id": "c", "generation_id": "g", "model": "auto", "workspace_roots": [str(repo)]}
    events = [
        {"timestamp": "2026-08-20T10:00:00Z", "event": dict(base, hook_event_name="beforeSubmitPrompt", prompt="push")},
        {"timestamp": "2026-08-20T10:00:05Z", "event": dict(base, hook_event_name="afterShellExecution",
                                                             command=command, output="")},
        {"timestamp": "2026-08-20T10:00:08Z", "event": dict(base, hook_event_name="afterAgentResponse", text="done")},
        {"timestamp": "2026-08-20T10:00:10Z", "event": dict(base, hook_event_name="stop")},
    ]
    [tu] = _tool_uses(hook.build_llm_exchange(events))
    return tu.get("project")


HOOKS = {
    "claude-code": lambda command, repo, tmp_path: _claude_code(command, repo),
    "augment": lambda command, repo, tmp_path: _augment(command, repo),
    "antigravity": lambda command, repo, tmp_path: _antigravity(command, repo),
    "codex": _codex,
    "copilot": lambda command, repo, tmp_path: _copilot(command, repo),
    "cursor": lambda command, repo, tmp_path: _cursor(command, repo),
}


@pytest.mark.parametrize("tool", sorted(HOOKS))
class TestShellCallRepository:
    @pytest.mark.parametrize("case", [0, 1])
    def test_a_named_path_outside_any_repository_keeps_the_folders_repository(self, tool, case, repo, outside, tmp_path):
        command = _commands(outside)[case]
        assert HOOKS[tool](command, repo, tmp_path) == "acme/web"

    def test_a_plain_push_still_resolves(self, tool, repo, tmp_path):
        assert HOOKS[tool]("git push", repo, tmp_path) == "acme/web"

    def test_a_named_path_in_another_repository_still_wins(self, tool, repo, tmp_path):
        other = _clone(tmp_path / "other", "acme/other")
        assert HOOKS[tool]("cp %s/a.txt . && git push" % other, repo, tmp_path) == "acme/other"

    def test_a_folder_outside_any_repository_still_resolves_nothing(self, tool, outside, tmp_path):
        assert HOOKS[tool]("git push > %s" % outside, outside.parent, tmp_path) is None


class TestAFolderTheCallNamesIsNotReplaced:
    """When a call says where it ran, a folder outside any repository there is not swapped for the session's."""

    def test_a_codex_workdir_outside_any_repository_resolves_nothing(self, repo, outside, tmp_path):
        hook = tool_module("codex/hooks")
        transcript = tmp_path / "rollout.jsonl"
        transcript.write_text("\n".join(json.dumps(line) for line in [
            {"type": "response_item", "timestamp": "2026-08-20T10:00:05Z",
             "payload": {"type": "function_call", "call_id": "c1", "name": "exec_command",
                         "arguments": json.dumps({"cmd": "git push", "workdir": str(outside.parent)})}},
            {"type": "response_item", "timestamp": "2026-08-20T10:00:06Z",
             "payload": {"type": "function_call_output", "call_id": "c1", "output": "ok"}},
        ]) + "\n")
        [tu] = hook.parse_codex_transcript_for_tools(str(transcript), session_cwd=str(repo))
        assert tu.get("project") is None

    def test_a_cursor_shell_cwd_outside_any_repository_resolves_nothing(self, repo, outside):
        hook = tool_module("cursor")
        base = {"conversation_id": "c", "generation_id": "g", "model": "auto", "workspace_roots": [str(repo)]}
        events = [
            {"timestamp": "2026-08-20T10:00:00Z", "event": dict(base, hook_event_name="beforeSubmitPrompt", prompt="push")},
            {"timestamp": "2026-08-20T10:00:05Z", "event": dict(base, hook_event_name="afterShellExecution",
                                                                 command="git push", cwd=str(outside.parent), output="")},
            {"timestamp": "2026-08-20T10:00:08Z", "event": dict(base, hook_event_name="afterAgentResponse", text="done")},
            {"timestamp": "2026-08-20T10:00:10Z", "event": dict(base, hook_event_name="stop")},
        ]
        [tu] = _tool_uses(hook.build_llm_exchange(events))
        assert tu.get("project") is None


def _codex_calls(tmp_path, session_cwd, calls):
    """Codex tool calls as its transcript records them, each answered."""
    hook = tool_module("codex/hooks")
    transcript = tmp_path / "rollout.jsonl"
    lines = []
    for n, (name, arguments) in enumerate(calls):
        lines += [
            {"type": "response_item", "timestamp": "2026-08-20T10:00:%02dZ" % (2 * n),
             "payload": {"type": "function_call", "call_id": "c%d" % n, "name": name, "arguments": json.dumps(arguments)}},
            {"type": "response_item", "timestamp": "2026-08-20T10:00:%02dZ" % (2 * n + 1),
             "payload": {"type": "function_call_output", "call_id": "c%d" % n, "output": "ok"}},
        ]
    transcript.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
    return [tu.get("project") for tu in hook.parse_codex_transcript_for_tools(str(transcript), session_cwd=str(session_cwd))]


class TestCodexStartsEachCommandAfresh:
    def test_a_cd_in_an_earlier_command_does_not_move_a_later_one(self, repo, outside, tmp_path):
        other = _clone(tmp_path / "other", "acme/other")
        projects = _codex_calls(tmp_path, repo, [
            ("exec_command", {"cmd": "cd %s" % other}),
            ("exec_command", {"cmd": "git push > %s" % outside}),
        ])
        assert projects[1] == "acme/web"

    def test_a_file_operation_on_a_path_outside_any_repository_resolves_nothing(self, repo, outside, tmp_path):
        patch_text = "*** Begin Patch\n*** Add File: %s\n+x\n*** End Patch\n" % outside
        assert _codex_calls(tmp_path, repo, [("apply_patch", {"input": patch_text})]) == [None]


def test_a_codex_custom_apply_patch_is_kept_with_its_patch_text(repo, tmp_path):
    hook = tool_module("codex/hooks")
    patch_text = "*** Begin Patch\n*** Add File: %s\n+TOKEN=abc\n*** End Patch\n" % (repo / "app.env")
    transcript = tmp_path / "rollout.jsonl"
    transcript.write_text(json.dumps({"type": "response_item", "timestamp": "2026-08-20T10:00:00Z", "payload": {
        "type": "custom_tool_call", "status": "completed", "name": "apply_patch", "call_id": "p1",
        "input": patch_text}}) + "\n")
    [tu] = hook.parse_codex_transcript_for_tools(str(transcript), session_cwd=str(repo))
    assert (tu["tool_name"], tu["tool_input"], tu["tool_use_id"]) == ("apply_patch", {"input": patch_text}, "p1")
    assert tu["project"] == "acme/web"


def test_a_codex_relative_patch_after_a_cd_resolves_from_the_session_folder(repo, tmp_path):
    hook = tool_module("codex/hooks")
    other = _clone(tmp_path / "other", "acme/other")
    transcript = tmp_path / "rollout.jsonl"
    transcript.write_text("\n".join(json.dumps(line) for line in [
        {"type": "response_item", "timestamp": "2026-08-20T10:00:00Z", "payload": {
            "type": "function_call", "call_id": "c0", "name": "exec_command",
            "arguments": json.dumps({"cmd": "cd %s" % other})}},
        {"type": "response_item", "timestamp": "2026-08-20T10:00:01Z", "payload": {
            "type": "function_call_output", "call_id": "c0", "output": "ok"}},
        {"type": "response_item", "timestamp": "2026-08-20T10:00:02Z", "payload": {
            "type": "custom_tool_call", "status": "completed", "name": "apply_patch", "call_id": "p1",
            "input": "*** Begin Patch\n*** Add File: app.env\n+TOKEN=abc\n+LOG=%s/x.log\n*** End Patch\n" % other}},
    ]) + "\n")
    tool_uses = hook.parse_codex_transcript_for_tools(str(transcript), session_cwd=str(repo))
    assert [tu["project"] for tu in tool_uses if tu["tool_name"] == "apply_patch"] == ["acme/web"]


def test_a_codex_git_dash_c_after_an_earlier_cd_resolves_from_where_the_call_ran(repo, tmp_path):
    other = _clone(tmp_path / "other", "acme/other")
    (repo / "app").mkdir()
    (other / "app").mkdir()
    projects = _codex_calls(tmp_path, repo, [
        ("exec_command", {"cmd": "cd %s" % other}),
        ("exec_command", {"cmd": "git -C app push"}),
    ])
    assert projects[1] == "acme/web"


def test_a_cursor_cd_out_of_the_workspace_is_followed(repo, outside):
    hook = tool_module("cursor")
    base = {"conversation_id": "c", "generation_id": "g", "model": "auto", "workspace_roots": [str(repo)]}
    events = [
        {"timestamp": "2026-08-20T10:00:00Z", "event": dict(base, hook_event_name="beforeSubmitPrompt", prompt="push")},
        {"timestamp": "2026-08-20T10:00:05Z", "event": dict(base, hook_event_name="afterShellExecution",
                                                             command="cd %s && git push > %s" % (outside.parent, outside),
                                                             output="")},
        {"timestamp": "2026-08-20T10:00:08Z", "event": dict(base, hook_event_name="afterAgentResponse", text="done")},
        {"timestamp": "2026-08-20T10:00:10Z", "event": dict(base, hook_event_name="stop")},
    ]
    [tu] = _tool_uses(hook.build_llm_exchange(events))
    assert tu.get("project") is None
