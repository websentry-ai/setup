"""Shared loading for the setup test suite.

Every tool ships its own `unbound.py` and `setup.py`, so a bare `import unbound`
resolves to whichever directory happens to be on sys.path first. Tests load the
module they mean, by repo-relative path, through `load_module` below.
"""

import importlib.util
import json
import math
import os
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
    monkeypatch.setenv("_UNBOUND_SETUP_NSCURL", "")  # a Mac with nscurl on, or nothing saved, would really send
    removals = tmp_path_factory.mktemp("removals")
    for module in list(_CACHE.values()):
        if hasattr(module, "REMOVALS_DIR"):
            monkeypatch.setattr(module, "REMOVALS_DIR", str(removals))


# CI splits the suite across TEST_SHARD_TOTAL runners; this one runs shard TEST_SHARD_INDEX (from 0).
DURATIONS_FILE = Path(__file__).with_name("test_durations.json")
# A file longer than this share of one shard is cut into slices, so one big file cannot hold a shard open.
_SLICE_OF_SHARD = 0.25


def plan_shards(items, total, durations):
    """Each test's shard: files dealt longest first onto the least-loaded shard, long files cut into slices.

    `durations` holds seconds per test file; a file it does not know is weighed at the average per-test time.
    Every test lands on exactly one shard, and the plan depends only on the collected tests and the durations.
    """
    files = {}
    for item in items:
        files.setdefault(item.nodeid.split("::", 1)[0], []).append(item)
    known = [path for path in files if path in durations]
    known_tests = sum(len(files[path]) for path in known)
    per_test = sum(durations[path] for path in known) / known_tests if known_tests else 1.0
    weights = {path: durations.get(path, per_test * len(tests)) for path, tests in files.items()}
    slice_cap = (sum(weights.values()) / total) * _SLICE_OF_SHARD or 1.0
    units = []
    for path, tests in files.items():
        count = min(len(tests), max(1, math.ceil(weights[path] / slice_cap)))
        for part in range(count):
            chunk = tests[part * len(tests) // count:(part + 1) * len(tests) // count]
            units.append((weights[path] * len(chunk) / len(tests), path, part, chunk))
    loads, plan = [0.0] * total, {}
    for weight, _path, _part, chunk in sorted(units, key=lambda unit: (-unit[0], unit[1], unit[2])):
        shard = min(range(total), key=lambda index: (loads[index], index))
        loads[shard] += weight
        for item in chunk:
            plan[item.nodeid] = shard
    return plan, loads


def pytest_collection_modifyitems(config, items):
    total = int(os.environ.get("TEST_SHARD_TOTAL") or 1)
    if total <= 1:
        return
    index = int(os.environ["TEST_SHARD_INDEX"])
    durations = json.loads(DURATIONS_FILE.read_text(encoding="utf-8")) if DURATIONS_FILE.exists() else {}
    plan, _loads = plan_shards(items, total, durations)
    kept = [item for item in items if plan[item.nodeid] == index]
    dropped = [item for item in items if plan[item.nodeid] != index]
    if dropped:
        config.hook.pytest_deselected(items=dropped)
    items[:] = kept


_file_seconds = {}


def pytest_runtest_logreport(report):
    """Totals each file's setup, call and teardown time, for refreshing test_durations.json."""
    # A subtest's time is already inside its test's call phase.
    if isinstance(report, pytest.SubtestReport):
        return
    path = report.nodeid.split("::", 1)[0]
    _file_seconds[path] = _file_seconds.get(path, 0.0) + report.duration


def pytest_sessionfinish(session):
    out = os.environ.get("TEST_DURATIONS_OUT")
    # Under xdist the workers report to the controller, which is the one process that sees every file.
    if out and not hasattr(session.config, "workerinput"):
        Path(out).write_text(json.dumps(dict(sorted(_file_seconds.items())), indent=1) + "\n", encoding="utf-8")
