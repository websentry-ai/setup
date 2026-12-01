"""getunbound.ai/setup/<tool>/mdm-install serves <tool>/mdm/bootstrap.py, which admins run as
`python3 -c "$(curl ...)"`. Linux caps one argument at 128 KiB, so the bootstrap must stay small
and fetch the installer itself, forwarding arguments and the exit code.
"""

import functools
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from tests.conftest import REPO, load_module

# Linux MAX_ARG_STRLEN is 131,072 bytes; leave headroom for the code around it.
ARGV_SCRIPT_LIMIT = 120 * 1024
BOOTSTRAP_LIMIT = 10 * 1024
RAW_LINE = '_RAW_SETUP = "https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main"'

INSTALLERS = sorted(
    p for p in REPO.glob("*/**/mdm/setup.py")
    if not any(part in ("node_modules", "binary", "tests") or part.startswith(".")
               for part in p.relative_to(REPO).parts)
)
TOOL_PATHS = [str(p.parent.parent.relative_to(REPO)) for p in INSTALLERS]
TEMPLATE = (REPO / "claude-code/hooks/mdm/bootstrap.py").read_text(encoding="utf-8")


def _bootstrap(tool_path):
    return REPO / tool_path / "mdm" / "bootstrap.py"


def test_every_mdm_installer_is_found():
    """A glob that matched nothing would make every check below vacuous."""
    assert {"claude-code/hooks", "codex/hooks", "copilot/hooks", "cursor", "pi"} <= set(TOOL_PATHS)


@pytest.mark.parametrize("tool_path", TOOL_PATHS)
def test_bootstrap_matches_the_template_for_its_tool(tool_path):
    path = _bootstrap(tool_path)
    assert path.exists(), "%s has an MDM installer but no mdm/bootstrap.py" % tool_path
    expected = TEMPLATE.replace('TOOL_PATH = "claude-code/hooks"', 'TOOL_PATH = "%s"' % tool_path)
    assert path.read_text(encoding="utf-8") == expected


@pytest.mark.parametrize("tool_path", TOOL_PATHS)
def test_bootstrap_stays_small(tool_path):
    assert _bootstrap(tool_path).stat().st_size < BOOTSTRAP_LIMIT


def test_onboard_still_fits_one_argument():
    """/setup/mdm/onboard serves onboard.py itself, also run through `python3 -c`."""
    assert (REPO / "mdm/onboard.py").stat().st_size < ARGV_SCRIPT_LIMIT


# ---------------------------------------------------------------------------
# Running a bootstrap against a local server that stands in for raw GitHub.
# ---------------------------------------------------------------------------
class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        pass


@pytest.fixture
def server(tmp_path):
    root = tmp_path / "raw"
    root.mkdir()
    handler = functools.partial(_Quiet, directory=str(root))
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield root, "http://127.0.0.1:%d" % httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()


def _local_bootstrap(tool_path, base):
    source = _bootstrap(tool_path).read_text(encoding="utf-8")
    assert RAW_LINE in source
    return source.replace(RAW_LINE, '_RAW_SETUP = "%s"' % base)


def _run(form, source, args, tmp_path, **kwargs):
    if form == "-c":
        cmd, stdin = [sys.executable, "-c", source] + args, None
    elif form == "stdin":
        cmd, stdin = [sys.executable, "-"] + args, source
    elif form == "stdin -I":
        cmd, stdin = [sys.executable, "-I", "-"] + args, source
    else:
        script = tmp_path / "bootstrap.py"
        script.write_text(source, encoding="utf-8")
        cmd, stdin = [sys.executable, str(script)] + args, None
    # The local test server must not go through a developer's proxy.
    env = dict(kwargs.pop("env", os.environ), no_proxy="127.0.0.1,localhost", NO_PROXY="127.0.0.1,localhost")
    return subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=60, env=env, **kwargs)


FAKE_INSTALLER = """\
import json, os, sys
here = os.path.dirname(os.path.abspath(sys.argv[0]))
print(json.dumps({"argv": sys.argv[1:], "dir": here, "mode": os.stat(here).st_mode & 0o777}))
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
"""
ARGS = ["--api-key", "ubnd_ak_x", "--frontend-url", "https://app.acme.example.com",
        "two words", "--", "--clear"]
FORMS = ["-c", "stdin", "stdin -I", "file"]


def _serve(root, tool_path, body):
    target = root / tool_path / "mdm" / "setup.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")


@pytest.mark.parametrize("form", FORMS)
def test_forwards_every_argument_and_cleans_up(form, server, tmp_path):
    root, base = server
    _serve(root, "codex/hooks", FAKE_INSTALLER)
    result = _run(form, _local_bootstrap("codex/hooks", base), ARGS, tmp_path)
    assert result.returncode == 0, result.stderr
    seen = json.loads(result.stdout.strip().splitlines()[-1])
    assert seen["argv"] == ARGS
    assert not os.path.exists(seen["dir"]), "temp copy of the installer was left behind"


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_installer_runs_from_a_private_directory(server, tmp_path):
    """Python imports from the script's directory, so a shared one would let other users plant modules."""
    root, base = server
    _serve(root, "codex/hooks", FAKE_INSTALLER)
    result = _run("-c", _local_bootstrap("codex/hooks", base), ["--clear"], tmp_path)
    assert result.returncode == 0, result.stderr
    seen = json.loads(result.stdout.strip().splitlines()[-1])
    assert os.path.realpath(seen["dir"]) != os.path.realpath(tempfile.gettempdir())
    assert seen["mode"] == 0o700


@pytest.mark.parametrize("form", FORMS)
def test_propagates_the_installer_exit_code(form, server, tmp_path, monkeypatch):
    root, base = server
    _serve(root, "cursor", FAKE_INSTALLER)
    monkeypatch.setenv("FAKE_EXIT", "7")
    result = _run(form, _local_bootstrap("cursor", base), ["--clear"], tmp_path)
    assert result.returncode == 7


@pytest.mark.parametrize("form", FORMS)
def test_missing_installer_fails_loudly(form, server, tmp_path):
    _root, base = server
    result = _run(form, _local_bootstrap("copilot/hooks", base), ["--clear"], tmp_path)
    assert result.returncode != 0
    assert "Could not download the Unbound copilot/hooks installer" in result.stderr
    assert "/copilot/hooks/mdm/setup.py" in result.stderr


@pytest.mark.parametrize("body", ["", "  \n"])
@pytest.mark.parametrize("form", FORMS)
def test_empty_installer_fails_loudly(form, body, server, tmp_path):
    root, base = server
    _serve(root, "pi", body)
    result = _run(form, _local_bootstrap("pi", base), ["--clear"], tmp_path)
    assert result.returncode != 0
    assert "empty response" in result.stderr


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0,
                    reason="as root the real installer would set up this machine")
def test_runs_the_real_installer_to_its_root_check(server, tmp_path):
    """End to end with the real 200 KB claude-code installer, as a non-root user."""
    root, base = server
    _serve(root, "claude-code/hooks",
           (REPO / "claude-code/hooks/mdm/setup.py").read_text(encoding="utf-8"))
    result = _run("-c", _local_bootstrap("claude-code/hooks", base),
                  ["--api-key", "ubnd_ak_x"], tmp_path)
    assert result.returncode == 1
    assert "requires administrator/root privileges" in result.stdout


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_onboard_runs_each_installer_from_a_private_directory(tmp_path, monkeypatch):
    """mdm/onboard.py downloads and runs the same installers as root."""
    onboard = load_module("mdm/onboard.py")
    report, marker = tmp_path / "seen.json", tmp_path / "planted-module-ran"
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    _plant(cwd, marker)
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("PYTHONPATH", ".")
    monkeypatch.setattr(onboard, "fetch_script", lambda url: (
        "import json, os, sys\n"
        "here = os.path.dirname(os.path.abspath(sys.argv[0]))\n"
        "json.dump({'dir': here, 'mode': os.stat(here).st_mode & 0o777}, open(sys.argv[1], 'w'))\n"
    ).encode())
    assert onboard.run_tool("Codex", "https://example.invalid/setup.py", [str(report)])
    seen = json.loads(report.read_text())
    assert os.path.realpath(seen["dir"]) != os.path.realpath(tempfile.gettempdir())
    assert seen["mode"] == 0o700
    assert not os.path.exists(seen["dir"])
    assert not marker.exists(), "installer imported from the current folder"


def test_a_retried_download_is_not_appended_to_the_partial_one(tmp_path):
    """curl --retry appends to a pipe but truncates a file, so a stalled first try must not corrupt the installer."""
    body = FAKE_INSTALLER.encode()
    calls = []

    class _StallOnce(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            calls.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if len(calls) == 1:
                self.wfile.write(body[:40])
                self.wfile.flush()
                time.sleep(4)
                return
            self.wfile.write(body)

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StallOnce)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        source = _local_bootstrap("cursor", "http://127.0.0.1:%d" % httpd.server_address[1])
        source = source.replace('"--max-time", "60"', '"--max-time", "2"')
        result = _run("-c", source, ["--clear"], tmp_path)
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert len(calls) == 2, "curl did not retry"
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip().splitlines()[-1])["argv"] == ["--clear"]


PLANTED = ["json.py", "shutil.py", "subprocess.py", "tempfile.py", "urllib/__init__.py"]


def _plant(folder, marker):
    """Modules a local user could leave in the folder an admin runs the command from."""
    for name in PLANTED:
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("open(%r, 'a').write(__name__ + '\\n')\n" % str(marker), encoding="utf-8")


@pytest.mark.parametrize("form", FORMS)
def test_nothing_is_imported_from_the_current_folder(form, server, tmp_path):
    root, base = server
    _serve(root, "codex/hooks", FAKE_INSTALLER)
    cwd, marker = tmp_path / "cwd", tmp_path / "planted-module-ran"
    cwd.mkdir()
    _plant(cwd, marker)
    env = dict(os.environ, PYTHONPATH=".")
    result = _run(form, _local_bootstrap("codex/hooks", base), ["--clear"], cwd, cwd=str(cwd), env=env)
    assert not marker.exists(), "imported from the current folder: %s" % marker.read_text()
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0,
                    reason="as root onboard would set up this machine")
@pytest.mark.parametrize("form", FORMS)
def test_onboard_imports_nothing_from_the_current_folder(form, tmp_path):
    cwd, marker = tmp_path / "cwd", tmp_path / "planted-module-ran"
    cwd.mkdir()
    _plant(cwd, marker)
    source = (REPO / "mdm/onboard.py").read_text(encoding="utf-8")
    env = dict(os.environ, PYTHONPATH=".")
    result = _run(form, source, ["--clear"], cwd, cwd=str(cwd), env=env)
    assert not marker.exists(), "imported from the current folder: %s" % marker.read_text()
    assert "administrator" in result.stdout + result.stderr
