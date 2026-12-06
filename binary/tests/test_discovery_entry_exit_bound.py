"""The frozen entry calls discovery's main() in the SAME process, so anything a
run leaves behind is left behind here -- in the binary MDM installs fleet-wide
and starts from a root LaunchDaemon.

Discovery arms a SIGALRM to bound a cleanup that has stalled. Left pending, it
ends this process after a scan that actually succeeded: the daemon dies by
signal instead of exiting 0, and the device is recorded as having failed a
discovery it completed. That is the failure these cover, from the caller's side
rather than from inside discovery.

The two that need discovery itself run only where a coding-discovery-tool
checkout is named, the same way the bundle build names it (UNBOUND_DISCOVERY_SRC);
the fail-open one needs nothing and runs everywhere.
"""
import importlib.util
import logging
import os
import signal
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
ENTRY = REPO / "packaging" / "unbound_discovery_entry.py"
DISCOVERY_SRC = os.environ.get("UNBOUND_DISCOVERY_SRC")

needs_discovery = pytest.mark.skipif(
    not DISCOVERY_SRC,
    reason="set UNBOUND_DISCOVERY_SRC to a coding-discovery-tool checkout",
)
needs_alarm = pytest.mark.skipif(
    not hasattr(signal, "alarm"), reason="no alarm on this platform"
)


def _load_entry():
    spec = importlib.util.spec_from_file_location("unbound_discovery_entry", ENTRY)
    entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entry)
    return entry


@pytest.fixture
def discovery_on_path(monkeypatch):
    """The bundle puts coding_discovery_tools on the path; this does the same so
    the real module is imported rather than a stand-in."""
    monkeypatch.syspath_prepend(str(Path(DISCOVERY_SRC) / "scripts"))
    for name in [m for m in sys.modules if m.startswith("coding_discovery_tools")]:
        monkeypatch.delitem(sys.modules, name, raising=False)


def test_entry_idles_without_config_and_never_reaches_discovery(monkeypatch, caplog):
    """The wrapper's one behavioural addition, and the path every device takes
    before its tenant config arrives: exit 0 without touching discovery. Nothing
    in the backstop work may change that -- a daemon that fails here is a device
    that looks broken on day one."""
    monkeypatch.delenv("UNBOUND_API_KEY", raising=False)
    monkeypatch.setattr(sys, "argv", ["unbound-discovery", "--domain", "https://x"])

    monkeypatch.delitem(sys.modules, "coding_discovery_tools.ai_tools_discovery",
                        raising=False)

    with caplog.at_level(logging.INFO):
        assert _load_entry().main() == 0

    assert "idling" in caplog.text
    assert "coding_discovery_tools.ai_tools_discovery" not in sys.modules, \
        "the no-config path imported discovery instead of idling before it"


@needs_discovery
@needs_alarm
def test_the_mcp_scan_route_leaves_no_alarm_pending(monkeypatch, discovery_on_path):
    """The route the agent hooks take for every unknown MCP server, so the one
    that runs most. It must not inherit or leave a bound of its own."""
    monkeypatch.setattr(sys, "argv", ["unbound-discovery", "mcp-scan"])
    entry = _load_entry()

    try:
        entry.main()
    except SystemExit:
        pass

    assert signal.alarm(0) == 0, "the mcp-scan route left an alarm pending"


class _AcceptsEverything(BaseHTTPRequestHandler):
    """Enough backend for a run to finish cleanly, which is the point: the clean
    return is the path where a leaked bound does its damage."""

    def _answer(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"status":"ok"}')

    do_GET = do_POST = do_PUT = _answer

    def log_message(self, *_args):
        pass


@pytest.fixture
def local_backend():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _AcceptsEverything)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@needs_discovery
@needs_alarm
def test_a_real_run_through_the_entry_is_never_ended_by_a_signal(local_backend):
    """The whole point, run for real, and the only test here that exercises the
    two repos composed: the wrapper calls discovery, discovery returns, and the
    wrapper carries on to its own exit. A bound left armed across that return
    shows up as death by a signal -- which is how it showed up on the macOS CI
    legs, where it killed the runner rather than failing a test.

    Slow, because it is a real scan of a real machine; there is no flag to narrow
    one, so it is kept behind UNBOUND_DISCOVERY_SRC rather than made cheap and
    unreal."""
    home = tempfile.mkdtemp(prefix="entry-bound-")
    proc = subprocess.run(
        [sys.executable, str(ENTRY), "--api-key", "k", "--domain", local_backend],
        env={**os.environ, "PYTHONPATH": str(Path(DISCOVERY_SRC) / "scripts"),
             "HOME": home, "USERPROFILE": home},
        capture_output=True, text=True, timeout=1800,
    )

    assert proc.returncode >= 0, (
        f"the entry was killed by signal {-proc.returncode}: a run left its exit"
        " bound armed and it fired into the wrapper afterwards"
    )
    assert proc.returncode == 0, (
        f"a clean run exited {proc.returncode}; stderr tail:\n"
        + "\n".join(proc.stderr.splitlines()[-15:])
    )
