import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "binary" / "src"
ENTRY = SRC / "entry.py"
BUILT_BINARY = Path(
    os.environ.get("UNBOUND_HOOK_BINARY", REPO / "binary" / "dist" / "unbound-hook" / "unbound-hook")
)

sys.path.insert(0, str(SRC))

TOOL_PY = {
    "claude-code": REPO / "claude-code" / "hooks" / "unbound.py",
    "cursor": REPO / "cursor" / "unbound.py",
    "copilot": REPO / "copilot" / "hooks" / "unbound.py",
    "codex": REPO / "codex" / "hooks" / "unbound.py",
    "augment": REPO / "augment" / "hooks" / "unbound.py",
    "antigravity": REPO / "antigravity" / "hooks" / "unbound.py",
}


def _run(cmd, payload, home, extra_env=None, stdin_close=False):
    env = {**os.environ, "HOME": str(home)}
    # Dead local port: hooks fail open on gateway errors, and tests must
    # never talk to the real gateway.
    env.setdefault("UNBOUND_GATEWAY_URL", "http://127.0.0.1:9")
    env.pop("UNBOUND_HOOK_FROZEN", None)
    env.pop("UNBOUND_DEVICE_TOKEN", None)
    env.pop("UNBOUND_CLAUDE_API_KEY", None)
    env.pop("UNBOUND_CURSOR_API_KEY", None)
    env.pop("UNBOUND_COPILOT_API_KEY", None)
    env.pop("UNBOUND_CODEX_API_KEY", None)
    env.pop("UNBOUND_AUGMENT_API_KEY", None)
    env.pop("UNBOUND_ANTIGRAVITY_API_KEY", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        cmd,
        input=None if stdin_close else payload,
        capture_output=True, text=True, timeout=60, env=env,
    )


def run_python_path(tool, payload, home, extra_env=None):
    """The existing serving path: python3 <tool's unbound.py>."""
    return _run([sys.executable, str(TOOL_PY[tool])], payload, home, extra_env)


def run_cli_dev(args, payload, home, extra_env=None, stdin_close=False):
    """The CLI via the dev entry (unfrozen unless UNBOUND_HOOK_FROZEN set)."""
    return _run([sys.executable, str(ENTRY)] + args, payload, home, extra_env, stdin_close)


def run_binary(args, payload, home, extra_env=None, stdin_close=False):
    """The built frozen binary (skip the test when not built)."""
    if not BUILT_BINARY.exists():
        pytest.skip(f"built binary not found at {BUILT_BINARY}; run binary/build.sh")
    return _run([str(BUILT_BINARY)] + args, payload, home, extra_env, stdin_close)


@pytest.fixture(autouse=True)
def _removals_stay_in_the_sandbox(tmp_path_factory, monkeypatch):
    """Every vendored module keeps its removal receipts in a sandbox, and no test inherits the clear's
    removal variables."""
    from unbound_hook import _loader
    for name in ("UNBOUND_CLEAR_SOURCE", "UNBOUND_CLEAR_COMMAND", "UNBOUND_REMOVAL_ID", "UNBOUND_REMOVAL_OFFLINE"):
        monkeypatch.delenv(name, raising=False)
    removals = str(tmp_path_factory.mktemp("removals"))
    for module in list(_loader._cache.values()):
        if hasattr(module, "REMOVALS_DIR"):
            monkeypatch.setattr(module, "REMOVALS_DIR", removals)
    real_load = _loader._load

    def load(path, module_name):
        module = real_load(path, module_name)
        if hasattr(module, "REMOVALS_DIR") and module.REMOVALS_DIR is None:
            module.REMOVALS_DIR = removals  # first loaded during this test
        return module
    monkeypatch.setattr(_loader, "_load", load)


@pytest.fixture(autouse=True)
def browser_extension(tmp_path_factory, monkeypatch):
    """The Chrome extension installer writes machine-wide files and restarts Chrome, so every test gets it
    pointed at a sandbox. Returns the module and that sandbox."""
    import types
    from unbound_hook._loader import load_browser_extension_module
    m = load_browser_extension_module()
    root = tmp_path_factory.mktemp("chrome")
    restarts = []
    monkeypatch.setattr(m, "_system", lambda: "darwin")
    monkeypatch.setattr(m, "MAC_POLICY", root / "com.google.Chrome.plist")
    monkeypatch.setattr(m, "host_dir", lambda system: root / "host")
    monkeypatch.setattr(m, "manifest_path", lambda system: root / "nmh" / "com.unbound.host.json")
    monkeypatch.setattr(m, "check_admin_privileges", lambda: True)
    monkeypatch.setattr(m, "_admin_owned", lambda path, system: True)
    monkeypatch.setattr(m, "restart_chrome", lambda: restarts.append(1) or True)
    monkeypatch.setattr(m, "subprocess", types.SimpleNamespace(run=lambda *a, **k: None))  # killall cfprefsd
    return types.SimpleNamespace(module=m, root=root, restarts=restarts,
                                 manifest=root / "nmh" / "com.unbound.host.json")


@pytest.fixture
def sandbox_home(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    return home


@pytest.fixture
def discovery_enabled_home(sandbox_home):
    """Sandbox home with an api key and base_url present — the state in which
    SessionStart dispatches a discovery run."""
    (sandbox_home / ".unbound").mkdir()
    (sandbox_home / ".unbound" / "config.json").write_text(json.dumps(
        {"device_token": "test-key", "base_url": "https://backend.example"}))
    return sandbox_home
