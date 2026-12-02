"""Shared loading for the setup test suite.

Every tool ships its own `unbound.py` and `setup.py`, so a bare `import unbound`
resolves to whichever directory happens to be on sys.path first. Tests load the
module they mean, by repo-relative path, through `load_module` below.
"""

import importlib.util
import sys
import tempfile
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

_CACHE = {}

# A clear writes, and a setup run reads, a machine-wide removal receipt: never the real one from a test.
_REMOVALS_SANDBOX = tempfile.mkdtemp(prefix="unbound-test-removals-")


def load_module(relpath: str):
    """Import a repo file under a name derived from its path, so two tools' modules
    of the same basename can be loaded into one pytest run without colliding."""
    key = str(relpath)
    if key in _CACHE:
        return _CACHE[key]
    path = REPO / relpath
    if not path.exists():
        raise FileNotFoundError(path)
    alias = "unbound_setup_tests." + key.replace("/", "_").replace("-", "_")[:-3]
    spec = importlib.util.spec_from_file_location(alias, path)
    module = importlib.util.module_from_spec(spec)
    # Registered before exec so a module that imports itself by name still resolves.
    sys.modules[alias] = module
    spec.loader.exec_module(module)
    # Backfill is gated off in the shipped installers while a tool's request id changes.
    # Its machinery still has to stay covered, so tests run with it on; the shipped value
    # is asserted from source in test_setup_contract.
    if hasattr(module, "BACKFILL_ENABLED"):
        module.BACKFILL_ENABLED = True
    if hasattr(module, "REMOVALS_DIR"):
        module.REMOVALS_DIR = _REMOVALS_SANDBOX
    _CACHE[key] = module
    return module


def tool_module(tool: str, kind: str = "unbound"):
    """`tool` is the directory a tool's code lives in, e.g. "claude-code/hooks"."""
    return load_module("%s/%s.py" % (tool, kind))


@pytest.fixture(autouse=True)
def _run_clock_starts_with_the_test(monkeypatch):
    """An installer's run clock starts at import, so without this a test inherits the age of the session."""
    for module in list(_CACHE.values()):
        if hasattr(module, "_SCRIPT_START"):
            monkeypatch.setattr(module, "_SCRIPT_START", time.time())


@pytest.fixture(autouse=True)
def _removals_stay_in_the_sandbox(tmp_path_factory, monkeypatch):
    """Each test gets its own receipt folder and none of the clear's removal variables."""
    for name in ("UNBOUND_CLEAR_SOURCE", "UNBOUND_CLEAR_COMMAND", "UNBOUND_REMOVAL_ID", "UNBOUND_REMOVAL_OFFLINE"):
        monkeypatch.delenv(name, raising=False)
    removals = tmp_path_factory.mktemp("removals")
    for module in list(_CACHE.values()):
        if hasattr(module, "REMOVALS_DIR"):
            monkeypatch.setattr(module, "REMOVALS_DIR", str(removals))
