"""The packaged hook's bytecode stays valid after packaging changes file timestamps."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "packaging" / "scripts" / "compile-vendored.sh"

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the bundle is built on macOS")


def _compile(bundle):
    return subprocess.run(["bash", str(SCRIPT), str(bundle), sys.executable], capture_output=True, text=True)


def _import_log(module):
    code = ("import importlib.util, sys; spec = importlib.util.spec_from_file_location('hook', sys.argv[1]); "
            "spec.loader.exec_module(importlib.util.module_from_spec(spec))")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    return subprocess.run([sys.executable, "-v", "-B", "-c", code, str(module)],
                          capture_output=True, text=True, env=env, check=True).stderr


def test_cached_bytecode_is_used_after_the_source_timestamp_changes(tmp_path):
    module = tmp_path / "unbound-hook" / "_internal" / "vendored" / "claude-code" / "hooks" / "unbound.py"
    module.parent.mkdir(parents=True)
    shutil.copy(REPO / "claude-code" / "hooks" / "unbound.py", module)

    result = _compile(tmp_path / "unbound-hook")
    assert result.returncode == 0, result.stderr
    os.utime(module, (1, 1))

    pyc = module.parent / "__pycache__" / f"unbound.{sys.implementation.cache_tag}.pyc"
    assert f"code object from '{pyc}'" in _import_log(module)

    # A changed source still wins over the cache.
    module.write_text("VALUE = 1\n")
    assert f"code object from '{pyc}'" not in _import_log(module)


def test_a_bundle_without_vendored_modules_fails_the_build(tmp_path):
    result = _compile(tmp_path)
    assert result.returncode == 1
    assert "expected one vendored/" in result.stderr
