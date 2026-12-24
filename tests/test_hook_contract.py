"""The contract every tool's hook must honour, for every tool that ships one.

A hook sits between the developer and their editor, so the bar is the same
everywhere: answer a basic event, never block on anything unexpected, and never
exit non-zero. These run the real `unbound.py` as a subprocess, the way the
editor invokes it, against a gateway address nothing is listening on.
"""

import contextlib
import json
import subprocess
import sys
from unittest import mock

import pytest

from tests.conftest import REPO, tool_module

# Every tool that ships a hook, and the event names it is invoked with.
HOOKS = {
    "claude-code": REPO / "claude-code" / "hooks" / "unbound.py",
    "cursor": REPO / "cursor" / "unbound.py",
    "copilot": REPO / "copilot" / "hooks" / "unbound.py",
    "codex": REPO / "codex" / "hooks" / "unbound.py",
    "augment": REPO / "augment" / "hooks" / "unbound.py",
    "antigravity": REPO / "antigravity" / "hooks" / "unbound.py",
}

# A port nothing listens on: a hook that reaches the network must still fail open.
DEAD_GATEWAY = "http://127.0.0.1:9"


def run_hook(tool, payload, home, extra_env=None):
    env = {
        "HOME": str(home),
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "UNBOUND_GATEWAY_URL": DEAD_GATEWAY,
    }
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, str(HOOKS[tool])],
        input=payload if isinstance(payload, str) else json.dumps(payload),
        capture_output=True, text=True, timeout=60, env=env,
    )


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    h.mkdir()
    return h


@pytest.mark.parametrize("tool", sorted(HOOKS))
class TestEveryHookFailsOpen:
    """Whatever arrives, the editor keeps working."""

    def test_a_basic_prompt_is_answered_without_blocking(self, tool, home):
        r = run_hook(tool, {"hook_event_name": "UserPromptSubmit",
                            "session_id": "S1",
                            "prompt": "list the files in this repo",
                            "cwd": str(home)}, home)
        assert r.returncode == 0, r.stderr[-400:]
        if r.stdout.strip():
            body = json.loads(r.stdout)
            assert body.get("decision") != "block"

    def test_a_basic_tool_call_is_answered_without_blocking(self, tool, home):
        r = run_hook(tool, {"hook_event_name": "PreToolUse",
                            "session_id": "S1",
                            "tool_name": "Bash",
                            "tool_input": {"command": "ls -la"},
                            "cwd": str(home)}, home)
        assert r.returncode == 0, r.stderr[-400:]
        if r.stdout.strip():
            body = json.loads(r.stdout)
            assert body.get("decision") != "block"
            assert (body.get("hookSpecificOutput", {})
                        .get("permissionDecision") != "deny")

    def test_stdout_is_json_or_empty(self, tool, home):
        """The editor parses stdout; a stray print would break it."""
        r = run_hook(tool, {"hook_event_name": "PreToolUse", "session_id": "S1",
                            "tool_name": "Bash", "tool_input": {"command": "ls"},
                            "cwd": str(home)}, home)
        if r.stdout.strip():
            json.loads(r.stdout)

    @pytest.mark.parametrize("payload", [
        "", "   ", "not json at all", "[]", "null", "123", '{"unclosed":',
        json.dumps({}), json.dumps({"hook_event_name": "Nonexistent"}),
        json.dumps({"hook_event_name": None}),
        json.dumps({"hook_event_name": "PreToolUse", "tool_input": "not-a-dict"}),
        json.dumps({"hook_event_name": "PreToolUse", "tool_name": None,
                    "tool_input": {"command": None}}),
    ])
    def test_malformed_input_never_blocks_the_editor(self, tool, home, payload):
        r = run_hook(tool, payload, home)
        assert r.returncode == 0, "%s: exit %d on %r" % (tool, r.returncode, payload[:40])
        if r.stdout.strip():
            body = json.loads(r.stdout)
            assert body.get("decision") != "block"

    def test_an_unreachable_gateway_never_blocks(self, tool, home):
        """Fail-open is the rule: a gateway that is down must not stop the user."""
        r = run_hook(tool, {"hook_event_name": "PreToolUse", "session_id": "S1",
                            "tool_name": "Bash",
                            "tool_input": {"command": "git status"},
                            "cwd": str(home)},
                     home, {"UNBOUND_GATEWAY_URL": DEAD_GATEWAY})
        assert r.returncode == 0, r.stderr[-400:]
        if r.stdout.strip():
            assert json.loads(r.stdout).get("decision") != "block"

    def test_a_closed_stdin_is_survivable(self, tool, home):
        env = {"HOME": str(home), "PATH": "/usr/bin:/bin",
               "UNBOUND_GATEWAY_URL": DEAD_GATEWAY}
        r = subprocess.run([sys.executable, str(HOOKS[tool])],
                           stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, timeout=60, env=env)
        assert r.returncode == 0, r.stderr[-400:]


# Where each tool's hook module lives, for the in-process budget probe.
MODULES = {
    "claude-code": "claude-code/hooks",
    "cursor": "cursor",
    "copilot": "copilot/hooks",
    "codex": "codex/hooks",
    "augment": "augment/hooks",
    "antigravity": "antigravity/hooks",
}

# A tool added to HOOKS but not here would keep the fail-open checks and silently lose
# the budget check, which is the kind of gap nothing reports.
assert set(MODULES) == set(HOOKS), "MODULES and HOOKS disagree on the tool list"

# The host kills the hook at these, and a killed hook never reaches its fail-open return.
# augment installs _hook(15000) milliseconds. cursor sets seconds and gives its gated
# events 15000, but leaves beforeSubmitPrompt on an undocumented default, so it takes the
# conservative 60 the other installers write rather than a number nobody has verified.
HOOK_CAP_SECONDS = {"augment": 15}
DEFAULT_HOOK_CAP_SECONDS = 60

# Nothing above models interpreter start, the stdin read or the fail-open write, and the
# cap is a hard kill, so a budget that merely lands under it has no room to actually land.
UNMODELLED_ALLOWANCE = 2


def pretool_budget(tool):
    """What send_to_hook_api actually spends and returns when the gateway never answers,
    measured off the real calls rather than restated from the module's constants."""
    module = tool_module(MODULES[tool])

    def is_probe(argv):  # the local macOS proxy lookup, which is not a gateway attempt
        return argv[0].endswith("scutil")

    def no_gateway(argv, **kwargs):
        if is_probe(argv):
            return module.subprocess.CompletedProcess(argv, 0, b"", b"")
        raise module.subprocess.TimeoutExpired(argv, 1)

    # log_error appends to the real ~/<tool>/hooks/error.log and rotates it to 25 lines,
    # so an unpatched probe evicts a developer's live diagnostics on their own machine.
    patches = [
        mock.patch.object(module.subprocess, "run", side_effect=no_gateway),
        mock.patch.object(module.time, "sleep"),
        mock.patch.object(module, "log_error"),
    ]
    # Only copilot has a cloud branch; create=True elsewhere would turn a rename of it
    # into a silent no-op, and the probe would then measure the cloud budget instead.
    if hasattr(module, "RUNNING_CLOUD"):
        patches.append(mock.patch.object(module, "RUNNING_CLOUD", False))
    with contextlib.ExitStack() as stack:
        run, sleep = (stack.enter_context(p) for p in patches[:2])
        for extra in patches[2:]:
            stack.enter_context(extra)
        result = module.send_to_hook_api({"a": 1}, "key")
    timeouts = [c.kwargs["timeout"] for c in run.call_args_list if not is_probe(c.args[0])]
    waited = sum(c.args[0] for c in sleep.call_args_list)
    waited += sum(c.kwargs["timeout"] for c in run.call_args_list if is_probe(c.args[0]))
    return timeouts, waited, result, sleep.call_count


@pytest.mark.parametrize("tool", sorted(MODULES))
def test_the_pretool_budget_fits_inside_the_hook_timeout(tool):
    """A gateway that never answers must leave time for the fail-open return. Overshoot
    and the host kills the hook instead, which the user sees as a timeout warning."""
    timeouts, slept, result, sleeps = pretool_budget(tool)
    assert timeouts, "send_to_hook_api never called curl"
    assert result == {}, "a gateway that never answers must still fail open"
    # Bounding only the total lets the retry shape drift; one sleep per gap pins it.
    assert sleeps == len(timeouts) - 1, (
        "%s slept %d times across %d attempts" % (tool, sleeps, len(timeouts)))
    worst_case = sum(timeouts) + slept
    cap = HOOK_CAP_SECONDS.get(tool, DEFAULT_HOOK_CAP_SECONDS)
    assert worst_case + UNMODELLED_ALLOWANCE < cap, (
        "%s spends %.1fs worst case against a %ds hook timeout; it would be killed "
        "before it can fail open" % (tool, worst_case, cap))
