"""Small launcher for this tool's MDM installer.

getunbound.ai/setup/<tool>/mdm-install serves this file instead of the installer itself,
so the MDM commands admins already deploy keep working on every platform:

  sudo python3 -c "$(curl -fsSL https://getunbound.ai/setup/<tool>/mdm-install)" --api-key KEY
  curl -fsSL https://getunbound.ai/setup/<tool>/mdm-install | sudo python3 - --api-key KEY

The `-c` form passes the whole script as one command-line argument, which Linux caps at
128 KiB. The installers are larger than that, so this launcher stays small: it downloads the
installer to a temp file, runs it with every argument passed through, and exits with the
installer's exit code. A failed or empty download exits non-zero with a message.

Every <tool>/mdm/bootstrap.py is this file with only TOOL_PATH changed;
tests/test_mdm_bootstrap.py keeps them identical and small.
"""

import os
import subprocess
import sys
import tempfile

TOOL_PATH = "claude-code/gateway"
_RAW_SETUP = "https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main"


def installer_url():
    return "%s/%s/mdm/setup.py" % (_RAW_SETUP, TOOL_PATH)


def fetch(url):
    """Returns the body at `url`, raising on a network error, a non-2xx status or an empty body."""
    # -q first: this runs as root, so it must not pick up options such as `insecure` from a curlrc.
    cmd = ["curl", "-q", "-fsSL", "--retry", "2", "--max-time", "60",
           "-H", "User-Agent: unbound-mdm-bootstrap/1.0", "--", url]
    try:
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=200)
    except subprocess.TimeoutExpired:
        raise RuntimeError("request timed out")
    except OSError:
        raise RuntimeError("curl not found on PATH")
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError("curl exited %d: %s" % (result.returncode, detail or "no output"))
    if not result.stdout.strip():
        raise RuntimeError("empty response")
    return result.stdout


def main(argv):
    url = installer_url()
    try:
        script = fetch(url)
    except RuntimeError as e:
        print("Could not download the Unbound %s installer from %s: %s" % (TOOL_PATH, url, e),
              file=sys.stderr)
        return 1

    fd, path = tempfile.mkstemp(prefix="unbound-mdm-%s-" % TOOL_PATH.replace("/", "-"), suffix=".py")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(script)
        try:
            code = subprocess.call([sys.executable, path] + list(argv))
        except KeyboardInterrupt:
            return 130
        # A child killed by a signal reports -N; exit as a shell would, with 128 + N.
        return 128 - code if code < 0 else code
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
