"""Small launcher for this tool's MDM installer, served at getunbound.ai/setup/<tool>/mdm-install.

The installer is too big for the dashboard's `python3 -c "$(curl ...)"` on Linux (128 KiB per
argument; piping into `python3 -I -` has no limit), so this downloads it, runs it with every
argument passed through, and exits with its exit code.
Every <tool>/mdm/bootstrap.py is this file with only TOOL_PATH changed.
"""

import sys

# This runs as root, so drop the current and the script's folder from the import path before
# importing anything else (os is not preloaded under -S).
if __name__ == "__main__":
    if not (sys.flags.isolated or getattr(sys.flags, "safe_path", False)):
        del sys.path[0]
    sys.path[:] = [p for p in sys.path if p not in ("", ".")]

import os

if __name__ == "__main__":
    try:
        _cwd = os.path.realpath(os.getcwd())
        sys.path[:] = [p for p in sys.path if os.path.realpath(p) != _cwd]
    except OSError:
        pass

import shutil
import subprocess
import tempfile

TOOL_PATH = "claude-code/gateway"
_RAW_SETUP = "https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main"


def installer_url():
    return "%s/%s/mdm/setup.py" % (_RAW_SETUP, TOOL_PATH)


def fetch(url, path):
    """Downloads `url` to `path`, raising on a network error, a non-2xx status or an empty body."""
    # -q first: this runs as root, so it must not pick up options such as `insecure` from a curlrc.
    # -o, not stdout: curl can truncate a file between retries but not a pipe.
    cmd = ["curl", "-q", "-fsSL", "--proto-redir", "=https",
           "--retry", "2", "--retry-max-time", "120", "--max-time", "60",
           "-H", "User-Agent: unbound-mdm-bootstrap/1.0", "-o", path, "--", url]
    try:
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=200)
    except subprocess.TimeoutExpired:
        raise RuntimeError("request timed out")
    except FileNotFoundError:
        raise RuntimeError("curl not found on PATH")
    except OSError as e:
        raise RuntimeError("could not run curl: %s" % e)
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError("curl exited %d: %s" % (result.returncode, detail or "no output"))
    try:
        with open(path, "rb") as f:
            empty = not f.read().strip()
    except OSError:
        empty = True  # curl creates no file for an empty body
    if empty:
        raise RuntimeError("empty response")


def main(argv):
    url = installer_url()
    # A private directory, not the shared temp dir: Python imports from the script's directory.
    tmpdir = tempfile.mkdtemp(prefix="unbound-mdm-")
    try:
        path = os.path.join(tmpdir, "setup.py")
        try:
            fetch(url, path)
        except RuntimeError as e:
            print("Could not download the Unbound %s installer from %s: %s" % (TOOL_PATH, url, e),
                  file=sys.stderr)
            return 1
        try:
            code = subprocess.call([sys.executable, "-I", path] + list(argv))
        except KeyboardInterrupt:
            return 130
        # A child killed by a signal reports -N; exit as a shell would, with 128 + N.
        return 128 - code if code < 0 else code
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
