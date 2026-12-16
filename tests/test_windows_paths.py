"""WEB-6740: Windows paths (C:\\x, C:/x, Git Bash /c/x) resolve to a repo and branch like /x does."""

import os
import subprocess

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
TOOL_HOOKS = ["claude-code", "augment"]
BRANCH = "feat/windows"

windows_only = pytest.mark.skipif(os.name != "nt", reason="needs a real Windows filesystem")


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _git_bash_path(path):
    """C:\\Users\\x -> /c/Users/x, the way Git Bash prints it."""
    drive, rest = os.path.splitdrive(str(path))
    return "/" + drive[0].lower() + rest.replace("\\", "/")


def _make_repo(r):
    r.mkdir(parents=True)
    _git(r, "init", "-q", "-b", "main")
    _git(r, "remote", "add", "origin", "https://github.com/acme/web.git")
    _git(r, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init")
    _git(r, "switch", "-q", "-c", BRANCH)
    (r / "src").mkdir()
    return r


@pytest.fixture
def repo(tmp_path):
    return _make_repo(tmp_path / "web")


@pytest.mark.parametrize("tool", sorted(HOOKS))
class TestPathHelpers:
    """String-only checks, so they run on every OS."""

    def test_drive_paths_are_absolute_only_on_windows(self, tool, monkeypatch):
        m = tool_module(HOOKS[tool])
        monkeypatch.setattr(m, "_WINDOWS_PATHS", True)
        assert m._is_abs_path("C:\\repo\\a.py")
        assert m._is_abs_path("c:/repo/a.py")
        assert m._is_abs_path("/repo/a.py")
        assert m._is_abs_path("\\\\server\\share\\repo\\a.py")
        assert not m._is_abs_path("C:repo")
        assert not m._is_abs_path("src\\a.py")
        monkeypatch.setattr(m, "_WINDOWS_PATHS", False)
        assert not m._is_abs_path("C:\\repo\\a.py")
        assert not m._is_abs_path("\\\\server\\share\\repo\\a.py")
        assert m._is_abs_path("/repo/a.py")

    def test_git_bash_drive_becomes_a_windows_drive(self, tool, monkeypatch):
        m = tool_module(HOOKS[tool])
        monkeypatch.setattr(m, "_WINDOWS_PATHS", True)
        assert m._native_path("/c/Users/me/web") == "C:/Users/me/web"
        assert m._native_path("\\d\\work\\web") == "D:\\work\\web"
        assert m._native_path("/c") == "C:\\"
        assert m._native_path("/tmp/web") == "/tmp/web"
        assert m._native_path("C:\\Users\\me") == "C:\\Users\\me"

    def test_other_systems_leave_paths_alone(self, tool, monkeypatch):
        m = tool_module(HOOKS[tool])
        monkeypatch.setattr(m, "_WINDOWS_PATHS", False)
        assert m._native_path("/c/Users/me/web") == "/c/Users/me/web"


@windows_only
@pytest.mark.parametrize("tool", sorted(HOOKS))
class TestWindowsResolution:
    def test_a_git_bash_path_finds_the_repo_root(self, tool, repo):
        m = tool_module(HOOKS[tool])
        assert os.path.normcase(m._find_git_root(_git_bash_path(repo / "src"))) == os.path.normcase(str(repo))

    def test_a_forward_slash_drive_path_in_a_command_is_found(self, tool, repo):
        m = tool_module(HOOKS[tool])
        target = str(repo / "src").replace("\\", "/")
        assert target in m._ABS_PATH_RE.findall("ls %s" % target)


@windows_only
@pytest.mark.parametrize("tool", TOOL_HOOKS)
class TestWindowsShellTracking:
    def test_a_git_bash_cd_resolves_project_and_branch(self, tool, repo):
        m = tool_module(HOOKS[tool])
        command = "cd %s && git status" % _git_bash_path(repo)
        project, branch, _, _ = m._repo_for_tool_use("Bash", {"command": command}, None, {})
        assert (project, branch) == ("acme/web", BRANCH)

    def test_a_quoted_forward_slash_cd_resolves_project_and_branch(self, tool, repo):
        m = tool_module(HOOKS[tool])
        command = 'cd "%s" && git status' % str(repo).replace("\\", "/")
        project, branch, _, _ = m._repo_for_tool_use("Bash", {"command": command}, None, {})
        assert (project, branch) == ("acme/web", BRANCH)

    def test_a_relative_write_after_a_git_bash_cd_resolves_project_and_branch(self, tool, repo):
        m = tool_module(HOOKS[tool])
        _, _, _, shell_dir = m._repo_for_tool_use("Bash", {"command": "cd %s" % _git_bash_path(repo)}, None, {})
        project, branch, _, _ = m._repo_for_tool_use("Write", {"file_path": "src/a.py"}, shell_dir, {})
        assert (project, branch) == ("acme/web", BRANCH)

    def test_a_backslash_file_path_resolves_project_and_branch(self, tool, repo):
        m = tool_module(HOOKS[tool])
        path = str(repo / "src" / "a.py")
        project, branch, _, _ = m._repo_for_tool_use("Write", {"file_path": path}, None, {})
        assert (project, branch) == ("acme/web", BRANCH)


ALLOWED_ONLY = [{"github_org": "allowed"}]


def _gate_candidates(tool, m, cwd, command=None, file_path=None):
    """Paths the repo-scope gate judges for one shell command or one file write."""
    if tool == "claude-code":
        tool_name, tool_input = ("Bash", {"command": command}) if command else ("Write", {"file_path": file_path})
        return m._tool_use_path_candidates(tool_name, tool_input, cwd)[0]
    if tool == "cursor":
        if command:
            return m._repo_gate_candidates({"cwd": cwd}, m._REPO_GATE_SHELL_TOOL, command)
        return m._repo_gate_candidates({"cwd": cwd, "file_path": file_path}, "Write", None)
    shell_tool = next(iter(m._REPO_GATE_SHELL_TOOLS))
    if command:
        return m._repo_gate_candidates(shell_tool, {"command": command}, cwd)
    return m._repo_gate_candidates("Write", {"file_path": file_path}, cwd)


@windows_only
@pytest.mark.parametrize("tool", sorted(HOOKS))
class TestWindowsRepoGate:
    """A write into a repo outside the allowed org is caught, not let through."""

    def test_a_backslash_write_path_is_judged(self, tool, repo, tmp_path):
        m = tool_module(HOOKS[tool])
        candidates = _gate_candidates(tool, m, str(tmp_path), file_path=str(repo / "src" / "a.py"))
        assert m._repo_gate_violating_repo(candidates, ALLOWED_ONLY, {}) == "acme/web"

    def test_a_git_bash_path_in_a_command_is_judged(self, tool, repo, tmp_path):
        m = tool_module(HOOKS[tool])
        command = "touch %s/a.txt" % _git_bash_path(repo)
        candidates = _gate_candidates(tool, m, str(tmp_path), command=command)
        assert m._repo_gate_violating_repo(candidates, ALLOWED_ONLY, {}) == "acme/web"

    @pytest.mark.parametrize("quote", ['"', "'"])
    @pytest.mark.parametrize("spelling", ["drive", "git-bash"])
    def test_a_quoted_path_with_a_space_is_judged(self, tool, tmp_path, quote, spelling):
        m = tool_module(HOOKS[tool])
        spaced = _make_repo(tmp_path / "John Smith" / "web")
        target = str(spaced / "a.txt") if spelling == "drive" else _git_bash_path(spaced / "a.txt")
        command = "touch %s%s%s" % (quote, target, quote)
        candidates = _gate_candidates(tool, m, str(tmp_path), command=command)
        assert m._repo_gate_violating_repo(candidates, ALLOWED_ONLY, {}) == "acme/web"


class TestCodexPatchHeaders:
    """apply_patch names files on unquoted header lines, so a path with a space must survive."""

    def test_a_patch_into_a_spaced_repo_is_judged(self, tmp_path):
        m = tool_module("codex/hooks")
        spaced = _make_repo(tmp_path / "John Smith" / "web")
        patch_text = "*** Begin Patch\n*** Update File: %s\n@@\n-a\n+b\n*** End Patch\n" % (spaced / "a.py")
        candidates = m._repo_gate_candidates("apply_patch", {"command": patch_text}, str(tmp_path))
        assert m._repo_gate_violating_repo(candidates, ALLOWED_ONLY, {}) == "acme/web"

    def test_relative_patch_headers_add_no_candidates(self):
        m = tool_module("codex/hooks")
        patch_text = "*** Begin Patch\n*** Add File: src/a.py\n+x\n*** End Patch\n"
        assert m._patch_header_paths({"command": patch_text}) == []


class TestCopilotPatchHeaders:
    def test_a_patch_into_a_spaced_repo_is_judged(self, tmp_path):
        m = tool_module("copilot/hooks")
        spaced = _make_repo(tmp_path / "John Smith" / "web")
        patch_text = "*** Begin Patch\n*** Update File: %s\n@@\n-a\n+b\n*** End Patch\n" % (spaced / "a.py")
        candidates = m._repo_gate_candidates("Edit", {"input": patch_text}, str(tmp_path))
        assert m._repo_gate_violating_repo(candidates, ALLOWED_ONLY, {}) == "acme/web"


# --- WEB-6392: MDM setup runs as SYSTEM and opens users' files itself on Windows ---------------------

MDM_SCRIPTS = {
    "claude-code": "claude-code/hooks/mdm",
    "cursor": "cursor/mdm",
    "codex": "codex/hooks/mdm",
    "copilot": "copilot/hooks/mdm",
    "augment": "augment/hooks/mdm",
    "antigravity": "antigravity/hooks/mdm",
}


@windows_only
@pytest.mark.parametrize("tool", sorted(MDM_SCRIPTS))
def test_setup_never_reads_or_writes_a_users_file_through_a_junction(tool, tmp_path):
    """A user can point their hooks folder at one only SYSTEM can read: error forwarding must not read the
    error.log there, nor save its forwarded place there. A file at its own path still reads."""
    import _winapi
    m = tool_module(MDM_SCRIPTS[tool], "setup")
    private = tmp_path / "private"
    private.mkdir()
    (private / "error.log").write_text("2026-01-01T00:00:00.000Z: system secret\n")
    hooks = tmp_path / "home" / ".cursor" / "hooks"
    hooks.parent.mkdir(parents=True)
    _winapi.CreateJunction(str(private), str(hooks))
    with pytest.raises(OSError):
        m._read_user_file(hooks / "error.log")
    with pytest.raises(OSError):
        m._read_user_file_tail(hooks / "error.log", 1024)
    with pytest.raises(OSError):
        m._replace_user_file(hooks / ".error_log_forwarded", b"2026-01-01T00:00:00.000Z 1")
    assert sorted(p.name for p in private.iterdir()) == ["error.log"]
    os.link(private / "error.log", hooks.parent / "hard-linked.log")  # a second name for the same file
    with pytest.raises(OSError):
        m._read_user_file(hooks.parent / "hard-linked.log")
    plain = tmp_path / "plain.log"
    plain.write_bytes(b"ok\n")
    assert m._read_user_file(plain) == b"ok\n"
    assert m._read_user_file_tail(plain, 1024) == b"ok\n"
    m._replace_user_file(tmp_path / "state", b"saved")
    assert (tmp_path / "state").read_bytes() == b"saved"


@windows_only
@pytest.mark.parametrize("tool", sorted(MDM_SCRIPTS))
def test_saving_the_place_stays_in_the_folder_checked_when_a_junction_is_swapped_in(tool, tmp_path, monkeypatch):
    """SYSTEM saves the forwarded place: swapping the hooks folder for a junction after setup checked it,
    while the file is being written, must not move the write into a folder only SYSTEM can write."""
    import _winapi
    m = tool_module(MDM_SCRIPTS[tool], "setup")
    private = tmp_path / "private"
    private.mkdir()
    hooks = tmp_path / "home" / "hooks"
    hooks.mkdir(parents=True)
    real_write, swapped = os.write, []

    def write(fd, data):
        if not swapped:
            try:
                os.rename(hooks, tmp_path / "home" / "moved")
                _winapi.CreateJunction(str(private), str(hooks))
                swapped.append(True)
            except OSError:  # Windows refused to move the folder, so nothing could be swapped in
                swapped.append(False)
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", write)
    try:
        m._replace_user_file(hooks / ".error_log_forwarded", b"2026-01-01T00:00:00.000Z 1")
    except OSError:
        pass
    monkeypatch.undo()
    assert swapped, "the write must run between the checks and the rename"
    assert list(private.iterdir()) == []


@windows_only
@pytest.mark.parametrize("tool", sorted(MDM_SCRIPTS))
def test_saving_the_place_replaces_the_old_one_and_leaves_no_temporary_file(tool, tmp_path):
    m = tool_module(MDM_SCRIPTS[tool], "setup")
    state = tmp_path / ".error_log_forwarded"
    state.write_bytes(b"old")
    m._replace_user_file(state, b"new")
    assert state.read_bytes() == b"new"
    assert [p.name for p in tmp_path.iterdir()] == [".error_log_forwarded"]


@windows_only
def test_cursor_cleanup_keeps_only_the_log_and_its_place(tmp_path):
    m = tool_module("cursor/mdm", "setup")
    home = tmp_path / "home"
    hooks = home / ".cursor" / "hooks"
    (hooks / "old").mkdir(parents=True)
    (hooks / "old" / "x.txt").write_text("x")
    for name in ("unbound.py", "error.log", ".error_log_forwarded"):
        (hooks / name).write_text(name)
    (home / ".cursor" / "hooks.json").write_text("{}")
    assert m.remove_user_level_hooks("u", home) is True
    assert not (home / ".cursor" / "hooks.json").exists()
    assert sorted(p.name for p in hooks.iterdir()) == [".error_log_forwarded", "error.log"]


@windows_only
@pytest.mark.parametrize("where", ["hooks", "inside"])
def test_cursor_cleanup_never_deletes_through_a_junction(tmp_path, where):
    """SYSTEM clears ~/.cursor/hooks: a junction there, or inside it, is never followed to delete elsewhere."""
    import _winapi
    m = tool_module("cursor/mdm", "setup")
    private = tmp_path / "private"
    private.mkdir()
    for name in ("precious.txt", "unbound.py"):
        (private / name).write_text("SYSTEM's")
    home = tmp_path / "home"
    hooks = home / ".cursor" / "hooks"
    if where == "hooks":
        hooks.parent.mkdir(parents=True)
        _winapi.CreateJunction(str(private), str(hooks))
    else:
        hooks.mkdir(parents=True)
        (hooks / "unbound.py").write_text("old hook")
        _winapi.CreateJunction(str(private), str(hooks / "inner"))
    m.remove_user_level_hooks("u", home)
    assert sorted(p.name for p in private.iterdir()) == ["precious.txt", "unbound.py"]
    if where == "inside":
        assert not os.path.lexists(hooks / "inner") and not (hooks / "unbound.py").exists()
