"""Pin the exact exec contract between the frozen hooks and the
unbound-discovery binary (B1 / cross-stream with the WEB-4787 entry wrapper).

The discovery binary's entry wrapper must accept exactly what these tests
assert the hooks exec:
  - full sweep:  <bin> --domain <backend_url>          (key via UNBOUND_API_KEY env)
  - mcp scan:    <bin> mcp-scan --name <n> --domain <backend_url>
                 (env: UNBOUND_API_KEY, UNBOUND_MCP_SERVER_JSON,
                  UNBOUND_MCP_SERVER_NAME, UNBOUND_MCP_DOMAIN)

If Stream B changes the wrapper's routing, these tests are the tripwire on
this side.
"""

import importlib.util
import json
import logging
import os
import sys
import types

import pytest

from conftest import REPO, TOOL_PY

MCP_SCAN_TOOLS = ("claude-code", "cursor", "codex")  # copilot has no mcp scan
SKILL_SYNC_TOOLS = {
    "claude-code": "UNBOUND_CLAUDE_API_KEY",
    "cursor": "UNBOUND_CURSOR_API_KEY",
    "copilot": "UNBOUND_COPILOT_API_KEY",
    "codex": "UNBOUND_CODEX_API_KEY",
}
API_KEY_ENV = {**SKILL_SYNC_TOOLS, "augment": "UNBOUND_AUGMENT_API_KEY",
               "antigravity": "UNBOUND_ANTIGRAVITY_API_KEY"}


@pytest.fixture
def frozen_module(tmp_path, monkeypatch, request):
    """Load a FRESH instance of a tool's hook module in frozen mode, with all
    filesystem touchpoints sandboxed and subprocess.Popen recorded."""
    tool = request.param
    monkeypatch.setenv("UNBOUND_HOOK_FROZEN", "1")
    monkeypatch.delenv(API_KEY_ENV[tool], raising=False)
    monkeypatch.delenv("UNBOUND_DEVICE_TOKEN", raising=False)
    monkeypatch.delenv("UNBOUND_BACKEND_URL", raising=False)
    spec = importlib.util.spec_from_file_location(
        f"frozen_contract_{tool.replace('-', '_')}", str(TOOL_PY[tool]))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert m.RUNNING_FROZEN is True

    fake_bin = tmp_path / "unbound-discovery"
    fake_bin.write_text("#!/bin/sh\n")
    config = tmp_path / "config.json"
    config.write_text(json.dumps(
        {"api_key": "contract-key", "base_url": "https://backend.example"}))
    monkeypatch.setattr(m, "FROZEN_DISCOVERY_BIN", str(fake_bin))
    monkeypatch.setattr(m, "UNBOUND_CONFIG_PATH", config)
    for attr in ("DISCOVERY_CACHE_PATH", "DISCOVERY_LOCK_PATH",
                 "DISCOVERY_DISPATCH_PATH", "ERROR_LOG", "LAST_REPORT_FILE"):
        if hasattr(m, attr):
            monkeypatch.setattr(m, attr, tmp_path / f"sandbox-{attr}")

    calls = []

    class _Proc:
        pid = 0

    def record_popen(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return _Proc()

    monkeypatch.setattr(m.subprocess, "Popen", record_popen)
    return m, calls


@pytest.mark.parametrize("frozen_module", list(TOOL_PY), indirect=True)
def test_frozen_discovery_exec_contract(frozen_module, monkeypatch):
    m, calls = frozen_module
    m._dispatch_discovery()
    assert len(calls) == 1, "expected exactly one discovery exec"
    cmd, kwargs = calls[0]
    assert cmd == [m.FROZEN_DISCOVERY_BIN, "--domain", "https://backend.example"]
    env = kwargs.get("env") or {}
    assert env.get("UNBOUND_API_KEY") == "contract-key"
    assert env.get("UNBOUND_SCAN_SOURCE") == "session_start"
    assert "--api-key" not in cmd, "key must travel via env, never argv"


@pytest.mark.parametrize("frozen_module", MCP_SCAN_TOOLS, indirect=True)
def test_frozen_mcp_scan_exec_contract(frozen_module):
    m, calls = frozen_module
    server_config = {"url": "https://mcp.example/sse", "type": "http"}
    m._dispatch_mcp_server_scan("contract-server", server_config)
    assert len(calls) == 1, "expected exactly one mcp-scan exec"
    cmd, kwargs = calls[0]
    assert cmd == [m.FROZEN_DISCOVERY_BIN, "mcp-scan",
                   "--name", "contract-server",
                   "--domain", "https://backend.example"]
    env = kwargs.get("env") or {}
    assert env.get("UNBOUND_API_KEY") == "contract-key"
    assert env.get("UNBOUND_MCP_SERVER_NAME") == "contract-server"
    assert env.get("UNBOUND_MCP_DOMAIN") == "https://backend.example"
    assert json.loads(env.get("UNBOUND_MCP_SERVER_JSON", "{}")) == server_config


@pytest.mark.parametrize(
    ("frozen_module", "tool"),
    [(tool, tool) for tool in SKILL_SYNC_TOOLS],
    indirect=["frozen_module"],
)
def test_frozen_skills_sync_exec_contract(frozen_module, monkeypatch, tool):
    m, calls = frozen_module
    monkeypatch.setenv("UNBOUND_HOOK_TOOL", tool)
    m._dispatch_skills_sync("contract-key")
    assert len(calls) == 1, "expected exactly one skills-sync exec"
    cmd, kwargs = calls[0]
    assert cmd == [m.sys.executable, "sync-skills", tool]
    env = kwargs.get("env") or {}
    assert env.get("UNBOUND_DEVICE_TOKEN") == "contract-key"
    assert "contract-key" not in cmd, "key must travel via env, never argv"


@pytest.mark.parametrize("frozen_module", ["claude-code"], indirect=True)
def test_frozen_skills_sync_defaults_the_tool(frozen_module, monkeypatch):
    m, calls = frozen_module
    monkeypatch.delenv("UNBOUND_HOOK_TOOL", raising=False)
    m._dispatch_skills_sync("contract-key")
    assert calls[0][0] == [m.sys.executable, "sync-skills", "claude-code"]


@pytest.mark.parametrize("frozen_module", list(TOOL_PY), indirect=True)
def test_frozen_discovery_missing_binary_skips_without_exec(frozen_module, monkeypatch):
    m, calls = frozen_module
    monkeypatch.setattr(m, "FROZEN_DISCOVERY_BIN", str(REPO / "does-not-exist"))
    m._dispatch_discovery()
    assert calls == [], "must not exec (or fall back to download) when binary missing"


def _load_discovery_entry(compiled=False):
    spec = importlib.util.spec_from_file_location(
        "unbound_discovery_entry", REPO / "packaging" / "unbound_discovery_entry.py"
    )
    entry = importlib.util.module_from_spec(spec)
    if compiled:
        entry.__compiled__ = object()  # what Nuitka defines in a compiled module
    spec.loader.exec_module(entry)
    return entry


def _install_fake_memory_fix_helper(monkeypatch, helper_main):
    for name in ("coding_discovery_tools", "coding_discovery_tools.memory_fix_helper"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    package = types.ModuleType("coding_discovery_tools")
    package.__path__ = []
    helper = types.ModuleType("coding_discovery_tools.memory_fix_helper")
    helper.main = helper_main
    monkeypatch.setitem(sys.modules, "coding_discovery_tools", package)
    monkeypatch.setitem(sys.modules, "coding_discovery_tools.memory_fix_helper", helper)


def test_entry_memory_fix_runs_helper_and_strips_token(monkeypatch):
    seen_argv = []

    def helper_main():
        seen_argv.append(list(sys.argv))
        return 2

    _install_fake_memory_fix_helper(monkeypatch, helper_main)
    monkeypatch.setattr(sys, "argv", ["unbound-discovery", "memory-fix", "--extra"])
    assert _load_discovery_entry().main() == 2
    assert seen_argv == [["unbound-discovery", "--extra"]]


def test_entry_memory_fix_runs_without_any_config(monkeypatch, capsys):
    monkeypatch.delenv("UNBOUND_API_KEY", raising=False)
    calls = []
    _install_fake_memory_fix_helper(monkeypatch, lambda: calls.append(1) or 0)
    monkeypatch.setattr(sys, "argv", ["unbound-discovery", "memory-fix"])
    assert _load_discovery_entry().main() == 0
    assert calls == [1], "memory-fix must not fall into the no-config idle branch"
    assert capsys.readouterr().out == ""


def test_entry_memory_fix_missing_helper_exits_3_with_empty_stdout(monkeypatch, capsys):
    monkeypatch.delitem(sys.modules, "coding_discovery_tools.memory_fix_helper", raising=False)
    monkeypatch.setitem(sys.modules, "coding_discovery_tools", types.ModuleType("coding_discovery_tools"))
    monkeypatch.setattr(sys, "argv", ["unbound-discovery", "memory-fix"])
    assert _load_discovery_entry().main() == 3
    assert capsys.readouterr().out == ""


def test_entry_memory_fix_broken_helper_import_exits_1_not_3(monkeypatch, capsys):
    _install_fake_memory_fix_helper(monkeypatch, lambda: 0)
    monkeypatch.delattr(sys.modules["coding_discovery_tools.memory_fix_helper"], "main")
    monkeypatch.setattr(sys, "argv", ["unbound-discovery", "memory-fix"])
    assert _load_discovery_entry().main() == 1
    assert capsys.readouterr().out == ""


def test_entry_in_a_nuitka_build_is_frozen_and_points_at_its_own_binary(monkeypatch):
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(sys, "executable", sys.executable)
    _load_discovery_entry(compiled=True)
    assert sys.frozen is True
    assert sys.executable == os.path.join(os.path.abspath(REPO / "packaging"), "unbound-discovery")


def test_hook_entry_in_a_nuitka_build_points_at_its_own_binary(monkeypatch):
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", None, raising=False)
    monkeypatch.setattr(sys, "executable", sys.executable)
    spec = importlib.util.spec_from_file_location(
        "unbound_hook_entry", REPO / "packaging" / "nuitka" / "unbound_hook_entry.py"
    )
    entry = importlib.util.module_from_spec(spec)
    entry.__compiled__ = object()  # what Nuitka defines in a compiled module
    spec.loader.exec_module(entry)
    bundle = os.path.abspath(REPO / "packaging" / "nuitka")
    assert sys.frozen is True
    assert sys._MEIPASS == bundle
    assert sys.executable == os.path.join(bundle, "unbound-hook")


@pytest.mark.parametrize("supported, exit_code", [(True, 0), (False, 1)])
def test_entry_memory_fix_selftest_exits_by_the_agents_answer(monkeypatch, supported, exit_code):
    seen_users = []
    _install_fake_memory_fix_helper(monkeypatch, lambda: 0)
    agent = types.ModuleType("coding_discovery_tools.memory_fix")
    agent.supports_fixes = lambda users: seen_users.append(users) or supported
    monkeypatch.setitem(sys.modules, "coding_discovery_tools.memory_fix", agent)
    monkeypatch.setattr(sys, "argv", ["unbound-discovery", "memory-fix-selftest", "ann"])
    assert _load_discovery_entry().main() == exit_code
    assert seen_users == [["ann"]]


def test_entry_memory_fix_helper_crash_exits_1(monkeypatch, capsys):
    def helper_main():
        raise RuntimeError("boom")

    _install_fake_memory_fix_helper(monkeypatch, helper_main)
    monkeypatch.setattr(sys, "argv", ["unbound-discovery", "memory-fix"])
    assert _load_discovery_entry().main() == 1
    assert capsys.readouterr().out == ""


def test_entry_idles_without_config_and_never_reaches_discovery(monkeypatch, caplog):
    """The wrapper's one behavioural addition, and the path every device takes
    before its tenant config arrives: the binary is installed fleet-wide and runs
    from a root LaunchDaemon, so with nothing configured it has to log a line and
    exit 0 rather than let the script exit 1. A daemon that fails here is a device
    that looks broken on day one.

    The routes above cover memory-fix; this is the no-config one.
    """
    monkeypatch.delenv("UNBOUND_API_KEY", raising=False)
    monkeypatch.setattr(sys, "argv", ["unbound-discovery", "--domain", "https://x"])
    monkeypatch.delitem(sys.modules, "coding_discovery_tools.ai_tools_discovery",
                        raising=False)

    with caplog.at_level(logging.INFO):
        assert _load_discovery_entry().main() == 0

    assert "idling" in caplog.text
    assert "coding_discovery_tools.ai_tools_discovery" not in sys.modules, \
        "the no-config path imported discovery instead of idling before it"
