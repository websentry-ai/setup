"""WEB-6034: every hook reports the checked-out branch at the repo root its project came from."""

import io
import json
import os
import subprocess
from unittest.mock import patch

import pytest

from tests.conftest import tool_module

HOOKS = {
    "claude-code": "claude-code/hooks",
    "cursor": "cursor",
    "copilot": "copilot/hooks",
    "codex": "codex/hooks",
    "augment": "augment/hooks",
    "antigravity": "antigravity/hooks",
}
# Per-call resolvers: file-path candidates (codex, copilot, cursor) vs a tool call (claude-code, augment, antigravity).
PATH_HOOKS = ["codex", "copilot", "cursor"]
TOOL_HOOKS = ["claude-code", "augment", "antigravity"]

BRANCH = "feat/checkout-v2"
WORKTREE_BRANCH = "fix/other"


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    """A clone of acme/web checked out on a feature branch, with a src/ subdir."""
    r = tmp_path / "web"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    _git(r, "remote", "add", "origin", "https://github.com/acme/web.git")
    _git(r, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init")
    _git(r, "switch", "-q", "-c", BRANCH)
    (r / "src").mkdir()
    return r


def _resolve(tool, module, path, cache):
    """(project, branch, host) a hook resolves for a write at `path`."""
    if tool in TOOL_HOOKS:
        return module._repo_and_host_for_tool_use("Write", {"file_path": path}, None, cache)[:3]
    return module._repo_for_paths([os.path.dirname(str(path))], cache)


@pytest.mark.parametrize("tool", sorted(HOOKS))
class TestBranchHelper:
    def test_reads_the_branch_from_any_directory_in_the_checkout(self, tool, repo):
        m = tool_module(HOOKS[tool])
        assert m._git_branch(str(repo / "src")) == BRANCH

    def test_detached_head_has_no_branch(self, tool, repo):
        _git(repo, "checkout", "-q", "--detach")
        m = tool_module(HOOKS[tool])
        assert m._git_branch(str(repo)) is None

    def test_outside_a_repo_and_no_root_are_none(self, tool, tmp_path):
        m = tool_module(HOOKS[tool])
        assert m._git_branch(str(tmp_path)) is None
        assert m._git_branch(None) is None

    def test_git_failure_fails_open(self, tool, repo):
        m = tool_module(HOOKS[tool])
        with patch.object(m.subprocess, "run", side_effect=OSError("no git")):
            assert m._git_branch(str(repo)) is None


@pytest.mark.parametrize("tool", sorted(HOOKS))
class TestPerCallResolution:
    def test_a_file_deep_in_the_repo_resolves_project_and_branch(self, tool, repo):
        m = tool_module(HOOKS[tool])
        assert _resolve(tool, m, str(repo / "src" / "a.py"), {}) == ("acme/web", BRANCH, "github.com")

    def test_a_linked_worktree_reports_its_own_branch(self, tool, repo, tmp_path):
        wt = tmp_path / "web-wt"
        _git(repo, "worktree", "add", "-q", str(wt), "-b", WORKTREE_BRANCH)
        m = tool_module(HOOKS[tool])
        cache = {}
        assert _resolve(tool, m, str(repo / "src" / "a.py"), cache) == ("acme/web", BRANCH, "github.com")
        assert _resolve(tool, m, str(wt / "b.py"), cache) == ("acme/web", WORKTREE_BRANCH, "github.com")

    def test_a_bash_cd_moves_the_shell_into_the_other_checkout(self, tool, repo, tmp_path):
        if tool not in TOOL_HOOKS:
            pytest.skip("shell tracking across cd lives in the tool-use resolvers")
        wt = tmp_path / "web-wt"
        _git(repo, "worktree", "add", "-q", str(wt), "-b", WORKTREE_BRANCH)
        m = tool_module(HOOKS[tool])
        project, branch, host, shell_dir = m._repo_and_host_for_tool_use("Bash", {"command": "cd %s && touch b.py" % wt}, str(repo), {})
        assert (project, branch, host, shell_dir) == ("acme/web", WORKTREE_BRANCH, "github.com", str(wt))

    def test_older_setup_scripts_still_unpack_three_values(self, tool, repo):
        if tool not in TOOL_HOOKS:
            pytest.skip("only the tool-use resolvers are loaded by the setup backfill")
        m = tool_module(HOOKS[tool])
        project, branch, shell_dir = m._repo_for_tool_use("Bash", {"command": "ls"}, str(repo), {})
        assert (project, branch, shell_dir) == ("acme/web", BRANCH, str(repo))

    def test_outside_a_repo_resolves_nothing(self, tool, tmp_path):
        m = tool_module(HOOKS[tool])
        assert _resolve(tool, m, str(tmp_path / "x.py"), {}) == (None, None, None)

    def test_a_repo_without_origin_skips_the_branch_lookup(self, tool, tmp_path):
        r = tmp_path / "local-only"
        r.mkdir()
        _git(r, "init", "-q", "-b", "main")
        m = tool_module(HOOKS[tool])
        with patch.object(m, "_git_branch", wraps=m._git_branch) as spy:
            assert _resolve(tool, m, str(r / "a.py"), {}) == (None, None, None)
        spy.assert_not_called()

    def test_detached_head_keeps_the_project_and_drops_the_branch(self, tool, repo):
        _git(repo, "checkout", "-q", "--detach")
        m = tool_module(HOOKS[tool])
        assert _resolve(tool, m, str(repo / "src" / "a.py"), {}) == ("acme/web", None, "github.com")

    def test_the_branch_is_read_once_per_repo_root(self, tool, repo):
        m = tool_module(HOOKS[tool])
        cache = {}
        with patch.object(m, "_git_branch", wraps=m._git_branch) as spy:
            _resolve(tool, m, str(repo / "src" / "a.py"), cache)
            _resolve(tool, m, str(repo / "b.py"), cache)
        assert spy.call_count == 1


@pytest.fixture
def home(tmp_path, monkeypatch):
    """An empty home, so the machine's own SSH config decides nothing."""
    h = tmp_path / "home"
    (h / ".ssh").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("USERPROFILE", str(h))
    return h


@pytest.mark.parametrize("tool", sorted(HOOKS))
@pytest.mark.usefixtures("home")
class TestGitHost:
    @pytest.mark.parametrize("url,host", [
        ("https://github.com/acme/web.git", "github.com"),
        ("git@gitlab.com:acme/web.git", "gitlab.com"),
        ("ssh://git@git.acme.io:2222/acme/web.git", "git.acme.io"),
        ("https://jdoe:secret@GitHub.com:443/acme/web.git", "github.com"),
        ("file:///srv/git/web", None),
        ("C:/src/acme/web.git", None),
        ("C:\\src\\acme\\web.git", None),
        ("ssh://git@[2001:db8::1]:22/acme/web.git", "[2001:db8::1]"),
        ("git@github-work:acme/web.git", "github-work"),
    ])
    def test_reads_the_host_without_its_login_or_port(self, tool, url, host):
        assert tool_module(HOOKS[tool])._git_host(url) == host

    @pytest.mark.parametrize("config,host", [
        ("Host github-work\n  HostName github.com\n", "github.com"),
        ("Host=github-work\nHostName=GitHub.com\n", "github.com"),
        ("Host *-work !gitlab-work\n  HostName github.com\n", "github.com"),
        ("Host github-work\n  HostName %h.corp.example\n", "github-work"),
        ("Host github-work\n  HostName github.com\nHost *\n  HostName other.example\n", "github.com"),
        ("Match host github-work\n  HostName evil.example\n", "github-work"),
        ("Host other\n  HostName github.com\n", "github-work"),
        ("Host github-work\n  HostName 'quoted host'\n", "github-work"),
        ("Host github-work\n  HostName 2001:db8::1\nHost *\n  HostName github.com\n", "github-work"),
    ])
    def test_an_ssh_alias_names_the_site_its_config_gives(self, tool, home, config, host):
        (home / ".ssh" / "config").write_text(config)
        m = tool_module(HOOKS[tool])
        assert m._git_host("git@github-work:acme/web.git") == host
        assert m._git_host("ssh://git@github-work/acme/web.git") == host

    def test_an_included_config_is_read(self, tool, home):
        (home / ".ssh" / "config.d").mkdir()
        (home / ".ssh" / "config.d" / "work").write_text("Host github-work\n  HostName github.com\n")
        (home / ".ssh" / "config").write_text("Include config.d/*\n")
        assert tool_module(HOOKS[tool])._git_host("git@github-work:acme/web.git") == "github.com"

    def test_a_sites_own_name_is_not_remapped(self, tool, home):
        (home / ".ssh" / "config").write_text("Host github.com\n  HostName ssh.github.com\n  Port 443\n")
        assert tool_module(HOOKS[tool])._git_host("git@github.com:acme/web.git") == "github.com"

    def test_an_unusable_name_in_an_included_file_ends_the_search(self, tool, home):
        (home / ".ssh" / "config.d").mkdir()
        (home / ".ssh" / "config.d" / "work").write_text("Host github-work\n  HostName 2001:db8::1\n")
        (home / ".ssh" / "config").write_text("Include config.d/*\nHost *\n  HostName github.com\n")
        assert tool_module(HOOKS[tool])._git_host("git@github-work:acme/web.git") == "github-work"

    @pytest.mark.parametrize("config,url,host", [
        ("Host github-work\n  HostName ssh.github.com\n  Port 443\n", "git@github-work:acme/web.git", "github.com"),
        ("", "ssh://git@altssh.gitlab.com:443/acme/web.git", "gitlab.com"),
        ("Host ghe.acme.com\n  HostName 10.2.3.4\n", "git@ghe.acme.com:acme/web.git", "ghe.acme.com"),
        ("Host gitlab.acme.com\n  HostName gitlab-ssh.acme.com\n", "git@gitlab.acme.com:acme/web.git", "gitlab.acme.com"),
        ("Host github.com-work\n  HostName github.com\n", "git@github.com-work:acme/web.git", "github.com"),
        ("Host github-work\n  HostName github.com # work account\n", "git@github-work:acme/web.git", "github.com"),
        ("", "file://localhost/srv/acme/web.git", None),
        ("", "gcrypt::git@github.com:acme/web.git", None),
        ("Host ghe\n  HostName 10.2.3.4\n", "git@ghe:acme/web.git", "ghe"),
        ("Host github-work\n  HostName github.com\n", "git+ssh://git@github-work/acme/web.git", "github.com"),
        ("Host other\n  HostName x.example\nMatch all\nHost github-work\n  HostName github.com\n",
         "git@github-work:acme/web.git", "github.com"),
        ("Host other\n  User x\nMatch all\n  HostName github.com\n", "git@github-work:acme/web.git", "github.com"),
        ("Host gh\n  HostName github.com.\n", "git@gh:acme/web.git", "github.com"),
        ("", "https://github.com./acme/web.git", "github.com"),
    ])
    def test_an_ssh_remote_names_its_site(self, tool, home, config, url, host):
        (home / ".ssh" / "config").write_text(config)
        assert tool_module(HOOKS[tool])._git_host(url) == host

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes are POSIX-only")
    def test_an_include_that_matches_a_folder_or_pipe_is_skipped(self, tool, home):
        (home / ".ssh" / "config.d").mkdir()
        os.mkfifo(str(home / ".ssh" / "config.d" / "pipe"))
        (home / ".ssh" / "config").write_text("Include config.d/*\nInclude /dev\nHost github-work\n  HostName github.com\n")
        assert tool_module(HOOKS[tool])._git_host("git@github-work:acme/web.git") == "github.com"

    def test_an_unreadable_include_only_drops_the_host(self, tool, home):
        (home / ".ssh" / "config").write_text("Include /x\0y/*\nHost gh\n  HostName github.com\n")
        assert tool_module(HOOKS[tool])._git_host("git@gh:acme/web.git") == "gh"

    def test_an_include_of_its_own_folder_reads_each_file_once(self, tool, home):
        (home / ".ssh" / "config").write_text("Include ~/.ssh/*\nHost github-work\n  HostName github.com\n")
        for name in ("id_rsa", "known_hosts", "a", "b"):
            (home / ".ssh" / name).write_text("x\n")
        m = tool_module(HOOKS[tool])
        real_open = open
        opened = []

        def counting_open(path, *args, **kwargs):
            opened.append(str(path))
            return real_open(path, *args, **kwargs)
        with patch("builtins.open", side_effect=counting_open):
            assert m._git_host("git@github-work:acme/web.git") == "github.com"
        assert len(opened) == len(set(opened)) <= 5

    def test_an_https_host_is_never_looked_up(self, tool, home):
        (home / ".ssh" / "config").write_text("Host github.com\n  HostName other.example\n")
        assert tool_module(HOOKS[tool])._git_host("https://github.com/acme/web.git") == "github.com"

    def test_no_ssh_is_run_to_read_the_alias(self, tool, home):
        (home / ".ssh" / "config").write_text("Host github-work\n  HostName github.com\n")
        m = tool_module(HOOKS[tool])
        with patch.object(m.subprocess, "run", side_effect=AssertionError("ran a process")):
            assert m._git_host("git@github-work:acme/web.git") == "github.com"

    def test_a_gitlab_origin_keeps_the_bare_project_and_sends_its_host(self, tool, repo):
        _git(repo, "remote", "set-url", "origin", "git@gitlab.com:acme/web.git")
        m = tool_module(HOOKS[tool])
        assert _resolve(tool, m, str(repo / "src" / "a.py"), {}) == ("acme/web", BRANCH, "gitlab.com")


def _tool_uses(exchange):
    return [tu for msg in exchange["messages"] for tu in (msg.get("tool_use") or [])]


class TestClaudeCodePayload:
    def test_tool_call_and_turn_carry_the_branch(self, repo):
        unbound = tool_module("claude-code/hooks")
        events = [
            {"event": {"hook_event_name": "UserPromptSubmit", "session_id": "s", "prompt": "edit a.py"}},
            {"event": {"hook_event_name": "PostToolUse", "session_id": "s", "tool_name": "Write",
                       "tool_input": {"file_path": str(repo / "src" / "a.py"), "content": "x"},
                       "tool_response": {}}},
        ]
        exchange = unbound.build_llm_exchange(events, stop_assistant_message="done", cwd=str(repo))
        [tu] = _tool_uses(exchange)
        assert (tu["project"], tu["git_branch"], tu.get("git_host")) == ("acme/web", BRANCH, "github.com")
        assert (exchange["project"], exchange["git_branch"], exchange.get("git_host")) == ("acme/web", BRANCH, "github.com")

    def test_a_call_outside_any_repo_carries_none(self, repo, tmp_path):
        unbound = tool_module("claude-code/hooks")
        events = [
            {"event": {"hook_event_name": "UserPromptSubmit", "session_id": "s", "prompt": "edit"}},
            {"event": {"hook_event_name": "PostToolUse", "session_id": "s", "tool_name": "Write",
                       "tool_input": {"file_path": str(tmp_path / "notes.txt"), "content": "x"},
                       "tool_response": {}}},
        ]
        exchange = unbound.build_llm_exchange(events, stop_assistant_message="done", cwd=str(repo))
        [tu] = _tool_uses(exchange)
        assert (tu["project"], tu["git_branch"], tu.get("git_host")) == (None, None, None)
        assert exchange["git_branch"] == BRANCH

    def test_a_turn_in_a_repo_without_origin_carries_no_branch(self, tmp_path):
        r = tmp_path / "local-only"
        r.mkdir()
        _git(r, "init", "-q", "-b", "main")
        unbound = tool_module("claude-code/hooks")
        events = [{"event": {"hook_event_name": "UserPromptSubmit", "session_id": "s", "prompt": "hi"}}]
        exchange = unbound.build_llm_exchange(events, stop_assistant_message="done", cwd=str(r))
        assert (exchange["project"], exchange["git_branch"], exchange.get("git_host")) == (None, None, None)


class TestCursorPayload:
    def test_file_edit_and_turn_carry_the_branch(self, repo):
        unbound = tool_module("cursor")
        base = {"conversation_id": "c", "generation_id": "g", "model": "auto",
                "workspace_roots": [str(repo)]}
        events = [
            {"timestamp": "2026-08-20T10:00:00Z", "event": dict(base, hook_event_name="beforeSubmitPrompt", prompt="edit")},
            {"timestamp": "2026-08-20T10:00:05Z", "event": dict(base, hook_event_name="afterFileEdit",
                                                                 file_path=str(repo / "src" / "a.py"), edits=[])},
            {"timestamp": "2026-08-20T10:00:08Z", "event": dict(base, hook_event_name="afterAgentResponse", text="done")},
            {"timestamp": "2026-08-20T10:00:10Z", "event": dict(base, hook_event_name="stop")},
        ]
        exchange = unbound.build_llm_exchange(events)
        [tu] = _tool_uses(exchange)
        assert (tu["project"], tu["git_branch"], tu.get("git_host")) == ("acme/web", BRANCH, "github.com")
        assert (exchange["project"], exchange["git_branch"], exchange.get("git_host")) == ("acme/web", BRANCH, "github.com")


class TestCopilotPayload:
    def test_mapped_write_carries_the_branch(self, repo):
        unbound = tool_module("copilot/hooks")
        mapped = unbound.map_copilot_tool("write", {"filePath": str(repo / "src" / "a.py"), "content": "x"},
                                          "ok", shell_state={"dir": str(repo)}, root_projects={})
        assert (mapped["project"], mapped["git_branch"], mapped.get("git_host")) == ("acme/web", BRANCH, "github.com")

    @pytest.mark.parametrize("name,args,content", [
        ("replace_string_in_file", {"filePath": "a.py", "oldString": "OLD", "newString": "NEW"}, "NEW"),
        ("multi_replace_string_in_file", {"replacements": [{"filePath": "a.py", "oldString": "OLD", "newString": "N1"},
                                                           {"filePath": "a.py", "oldString": "OLD", "newString": "N2"}]},
         "N1\nN2"),
        ("str_replace", {"path": "a.py", "old_str": "OLD", "new_str": "NEW"}, "NEW"),
        ("replace_string_in_file", {"filePath": "a.py", "oldString": "OLD", "newString": ""}, ""),
    ])
    def test_an_edit_carries_its_new_text_not_the_replaced_text(self, tmp_path, name, args, content):
        unbound = tool_module("copilot/hooks")
        mapped = unbound.map_copilot_tool(name, args, "The file was edited.", shell_state={"dir": str(tmp_path)},
                                          root_projects={})
        # The mapper drops empty fields: a deletion writes no text, so its entry has nothing to audit.
        assert mapped.get("content", "") == content

    def test_a_multi_file_replace_takes_its_path_and_repo_from_the_replacements(self, repo):
        unbound = tool_module("copilot/hooks")
        path = str(repo / "src" / "a.py")
        mapped = unbound.map_copilot_tool("multi_replace_string_in_file", {"replacements": [
            {"filePath": path, "oldString": "OLD", "newString": "NEW"}]}, "ok", shell_state={"dir": str(repo)},
            root_projects={})
        assert (mapped["file_path"], mapped["project"]) == (path, "acme/web")

    def test_a_patch_rides_whole_for_the_backend_to_read(self, tmp_path):
        unbound = tool_module("copilot/hooks")
        patch_text = "*** Begin Patch\n*** Update File: a.py\n-OLD\n+NEW\n*** End Patch"
        mapped = unbound.map_copilot_tool("apply_patch", {"input": patch_text}, "ok",
                                          shell_state={"dir": str(tmp_path)}, root_projects={})
        assert mapped["input"] == patch_text

    def test_unresolved_write_has_no_branch_key(self, tmp_path):
        unbound = tool_module("copilot/hooks")
        mapped = unbound.map_copilot_tool("write", {"filePath": str(tmp_path / "x.py"), "content": "x"},
                                          "ok", shell_state={"dir": str(tmp_path)}, root_projects={})
        assert "project" not in mapped and "git_branch" not in mapped and "git_host" not in mapped


    def test_turn_carries_the_branch(self, repo, tmp_path):
        unbound = tool_module("copilot/hooks")
        transcript = tmp_path / "events.jsonl"
        transcript.write_text("\n".join(json.dumps(line) for line in [
            {"type": "user.message", "id": "u1", "data": {"content": "edit a.py"}},
            {"type": "assistant.message", "id": "a1", "data": {"content": "done"}},
        ]) + "\n")
        exchange = unbound.build_exchange_from_transcript(str(transcript), "S", cwd=str(repo))[0]
        assert (exchange["project"], exchange["git_branch"], exchange.get("git_host")) == ("acme/web", BRANCH, "github.com")


class TestCodexPayload:
    def test_shell_call_carries_the_branch(self, repo, tmp_path):
        unbound = tool_module("codex/hooks")
        transcript = tmp_path / "rollout.jsonl"
        transcript.write_text("\n".join(json.dumps(line) for line in [
            {"type": "response_item", "timestamp": "2026-08-20T10:00:05Z",
             "payload": {"type": "function_call", "call_id": "c1", "name": "exec_command",
                         "arguments": json.dumps({"cmd": "ls " + str(repo / "src")})}},
            {"type": "response_item", "timestamp": "2026-08-20T10:00:06Z",
             "payload": {"type": "function_call_output", "call_id": "c1", "output": "a.py"}},
        ]) + "\n")
        [tu] = unbound.parse_codex_transcript_for_tools(str(transcript), session_cwd=str(repo))
        assert (tu["project"], tu["git_branch"], tu.get("git_host")) == ("acme/web", BRANCH, "github.com")


class TestAugmentPayload:
    def test_tool_call_and_turn_carry_the_branch(self, repo):
        unbound = tool_module("augment/hooks")
        stop = {"session_id": "s", "hook_event_name": "Stop", "cwd": str(repo),
                "conversation": {"userPrompt": "edit a.py", "agentTextResponse": "done"}}
        post = [{"event": {"hook_event_name": "PostToolUse", "tool_name": "Write",
                           "tool_input": {"file_path": "src/a.py", "content": "x"}, "tool_use_id": "tu-1"}}]
        exchange = unbound.build_llm_exchange(stop, post)
        [tu] = _tool_uses(exchange)
        assert (tu["project"], tu["git_branch"], tu.get("git_host")) == ("acme/web", BRANCH, "github.com")
        assert (exchange["project"], exchange["git_branch"], exchange.get("git_host")) == ("acme/web", BRANCH, "github.com")


class TestClaudeCodeTurnBranchFromWrites:
    """WEB-7793: a session opened in a folder holding several repos is filed under the branch its writes hit."""

    @pytest.fixture(autouse=True)
    def hook(self, tmp_path, monkeypatch):
        self.unbound = tool_module("claude-code/hooks")
        self.sent = []
        monkeypatch.setattr(self.unbound, "AUDIT_LOG", tmp_path / "audit.log")
        monkeypatch.setattr(self.unbound, "get_api_key", lambda: "K")
        monkeypatch.setattr(self.unbound, "process_user_prompt_submit", lambda event, key: {})
        monkeypatch.setattr(self.unbound, "build_account_identity", lambda *a, **k: {})
        monkeypatch.setattr(self.unbound, "send_to_api", lambda exchange, key: self.sent.append(exchange))
        self.workspace = tmp_path / "workspace"
        self.workspace.mkdir()
        self.web = self._clone("web", "feat/web-a")
        self.api = self._clone("api", "feat/api-b")

    def _clone(self, name, branch, *init_args):
        r = self.workspace / name
        r.mkdir()
        _git(r, "init", "-q", "-b", "main", *init_args)
        _git(r, "remote", "add", "origin", "https://github.com/acme/%s.git" % name)
        _git(r, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init")
        _git(r, "switch", "-q", "-c", branch)
        return r

    def _send(self, cwd, **event):
        event = dict(event, session_id="s", cwd=str(cwd))
        with patch.object(self.unbound.sys, "stdin", io.StringIO(json.dumps(event))), \
                patch.object(self.unbound.sys, "stdout", io.StringIO()):
            self.unbound.main()

    def _prompt(self, cwd=None):
        self._send(cwd or self.workspace, hook_event_name="UserPromptSubmit", prompt="go")

    def _write(self, path, cwd=None):
        self._send(cwd or self.workspace, hook_event_name="PostToolUse", tool_name="Write",
                   tool_input={"file_path": str(path), "content": "x"}, tool_response={})

    def _read(self, path):
        self._send(self.workspace, hook_event_name="PostToolUse", tool_name="Read",
                   tool_input={"file_path": str(path)}, tool_response={})

    def _bash(self, command):
        self._send(self.workspace, hook_event_name="PostToolUse", tool_name="Bash",
                   tool_input={"command": command}, tool_response={})

    def _stop(self, cwd=None):
        self._send(cwd or self.workspace, hook_event_name="Stop", last_assistant_message="done")
        exchange = self.sent.pop()
        return exchange["project"], exchange["git_branch"], exchange.get("git_host")

    def test_the_repo_written_most_names_the_turn_and_reads_or_commands_do_not(self):
        self._prompt()
        self._write(self.web / "a.py")
        self._read(self.api / "x.py")
        self._write(self.web / "b.py")
        self._bash("cd %s && git status" % self.api)
        self._read(self.api / "y.py")
        assert self._stop() == ("acme/web", "feat/web-a", "github.com")

    def test_the_branch_is_the_one_checked_out_when_the_write_ran(self):
        self._prompt()
        self._write(self.web / "a.py")
        _git(self.web, "switch", "-q", "-c", "feat/later")
        assert self._stop() == ("acme/web", "feat/web-a", "github.com")

    def test_a_tie_goes_to_the_later_write(self):
        self._prompt()
        self._write(self.web / "a.py")
        self._write(self.api / "b.py")
        assert self._stop() == ("acme/api", "feat/api-b", "github.com")

    def test_a_turn_without_writes_keeps_the_sessions_last_write_branch(self):
        self._prompt()
        self._write(self.web / "a.py")
        self._write(self.api / "b.py")
        self._write(self.api / "c.py")
        self._stop()
        _git(self.api, "switch", "-q", "-c", "feat/later")
        self._prompt()
        self._read(self.web / "a.py")
        assert self._stop() == ("acme/api", "feat/api-b", "github.com")

    def test_a_session_that_never_wrote_stays_untagged(self):
        self._prompt()
        self._read(self.web / "a.py")
        self._bash("cd %s && git status" % self.api)
        assert self._stop() == (None, None, None)

    def test_a_session_opened_in_a_repo_keeps_that_repos_branch(self):
        self._prompt(cwd=self.web)
        self._write(self.api / "b.py", cwd=self.web)
        self._write(self.api / "c.py", cwd=self.web)
        assert self._stop(cwd=self.web) == ("acme/web", "feat/web-a", "github.com")

    def test_a_write_in_a_linked_worktree_reads_the_worktrees_own_head(self):
        worktree = self.workspace / "web-wt"
        _git(self.web, "worktree", "add", "-q", str(worktree), "-b", "fix/in-worktree")
        self._prompt()
        self._write(worktree / "a.py")
        _git(worktree, "switch", "-q", "-c", "fix/later")
        assert self._stop() == ("acme/web", "fix/in-worktree", "github.com")

    def test_a_write_on_detached_head_keeps_the_repo_and_no_branch(self):
        _git(self.web, "checkout", "-q", "--detach")
        self._prompt()
        self._write(self.web / "a.py")
        _git(self.web, "switch", "-q", "feat/web-a")
        assert self._stop() == ("acme/web", None, "github.com")

    def test_the_write_call_carries_its_write_time_branch(self):
        self._prompt()
        self._write(self.web / "a.py")
        _git(self.web, "switch", "-q", "-c", "feat/later")
        self._send(self.workspace, hook_event_name="Stop", last_assistant_message="done")
        [tu] = _tool_uses(self.sent.pop())
        assert (tu["project"], tu["git_branch"]) == ("acme/web", "feat/web-a")

    def test_a_reftable_repo_takes_the_branch_git_reads_at_turn_end(self):
        try:
            reftable = self._clone("rt", "feat/rt", "--ref-format=reftable")
        except subprocess.CalledProcessError:
            pytest.skip("installed git cannot create reftable repos")
        self._prompt()
        self._write(reftable / "a.py")
        assert self._stop() == ("acme/rt", "feat/rt", "github.com")

    def test_a_write_whose_head_cannot_be_read_takes_the_branch_read_at_turn_end(self):
        head = self.web / ".git" / "HEAD"
        head.chmod(0)
        if os.access(head, os.R_OK):
            pytest.skip("running as a user that reads any file")
        self._prompt()
        try:
            self._write(self.web / "a.py")
        finally:
            head.chmod(0o644)
        _git(self.web, "switch", "-q", "-c", "feat/later")
        assert self._stop() == ("acme/web", "feat/later", "github.com")

    def test_the_last_write_outlives_audit_log_trimming(self):
        self._prompt()
        self._write(self.api / "a.py")
        self._stop()
        self._prompt()
        for index in range(self.unbound.AUDIT_LOG_TOTAL_LIMIT + 5):
            self._read(self.web / ("r%d.py" % index))
        self._stop()
        self._prompt()
        self._read(self.web / "a.py")
        assert self._stop() == ("acme/api", "feat/api-b", "github.com")
