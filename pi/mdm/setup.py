#!/usr/bin/env python3
"""Install the Unbound extension for the Pi Coding Agent for EVERY user on this device.

Run as root, once per device, from an MDM (Jamf and friends):

    sudo python3 setup.py --api-key <admin key> [--backend-url <url>] [--gateway-url <url>]
    sudo python3 setup.py --clear

What lands on disk, per enumerated user: one file, `<home>/.pi/agent/extensions/unbound/
index.js`, mode 0644, owned by that user, plus a sibling `index.js.sha256` so an operator
can verify it by hand. The key is placed where the extension looks for it: an
`export UNBOUND_PI_API_KEY=...` line in that user's shell rc files, and `device_token` in that
user's `~/.unbound/config.json` -- the latter ONLY when it is absent (see below).

Writing into another user's home as root is the dangerous part of this script, so every
in-home write goes through three primitives, all of them ported from
`augment/hooks/mdm/setup.py`:

  1. `_run_as_user` -- fork, then setgroups/setgid/setuid before touching anything. After
     the drop, a symlink in the home pointing at a root-only path fails with EACCES all by
     itself instead of handing root's authority to whoever planted it.
  2. `_repair_user_ownership` -- walks the path one component at a time, each opened
     O_NOFOLLOW relative to the previous component's descriptor (openat) and anchored at the
     passwd home, so a symlinked PARENT cannot redirect the repair out of the home the way a
     whole-path O_NOFOLLOW allowed. It then fchowns the resulting DESCRIPTOR, so the inode
     inspected is the inode chowned and there is no path TOCTOU. A regular file carrying
     extra hard links (st_nlink != 1) is refused outright: a hard link to a sensitive
     root-owned file would otherwise be given away. Directories are reclaimed only when
     root- or self-owned, and the home directory itself is never touched.
  3. The drop itself opens `index.js` with O_NOFOLLOW too, and runs the same `index.ts`
     shadow guard the per-user installer runs -- per home, so one user's leftover cannot
     silently defeat enforcement for that user.

Two deliberate divergences from the Augment analog, both called out at the code:

  * `config.json`'s `device_token` is not assigned unconditionally. That file is the shared
    identity store for unbound-cli and five other tools; overwriting a key the user minted
    with `unbound login` would silently repoint all of them at this device key. It IS
    replaced when this installer is the one that wrote it -- recognised by a
    `pi_mdm_api_key_sha256` digest recorded beside it -- or a revoked key would survive every
    later push in the one tier a GUI-launched pi reads. A leftover `api_key` is always
    removed: no hook or CLI reads it any more.
  * an `export` line is only written after `_is_safe_env_value()` passes, because an rc file
    is a shell script and an unvalidated value in it is command injection. The rc file is
    also published with its group and other bits stripped: the line holds a plaintext key,
    the analog's 0644 is world-readable, and a macOS home is 0755 by default.

About the sha256 sidecar: `pi/index.js.sha256` is fetched from the same origin, over the
same TLS, from the same ref as the artifact itself. It catches a truncated or corrupt
download and a stale-vs-fresh mismatch, and it gives the backend an honest `hook_hash`. It
is NOT a supply-chain control -- anyone who could replace the artifact could replace the
sidecar in the same commit. Said plainly so the reader knows how much assurance this is.

LIMITATION, stated up front because it is the honest framing of what this buys you: pi has
no managed or enterprise settings file. `pi --no-extensions`, a `PI_CODING_AGENT_DIR`
pointed somewhere else, or an SDK embedder passing `noExtensions` each bypass the extension
entirely, and nothing in this script can prevent that. This is advisory control over a
machine whose user is an administrator of it, not tamper resistance. `coding-discovery-tool`
still reports that pi is INSTALLED, so a bypassing device remains visible as "has pi"; the
"has pi but no Unbound extension" finding is backlog. See `pi/mdm/README.md`.

Root cannot read the target user's `PI_CODING_AGENT_DIR`, so this installer covers the
default agent directory only. The README says so too.
"""

import getpass
import hashlib
import json
import os
import platform
import plistlib
import random
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

try:
    import pwd
except ImportError:  # Windows has no pwd; every user of it below is branch-guarded.
    pwd = None


# Same host and ref as every other artifact this repo fetches (unbound-cli setup.js:14).
# The sidecar is derived from the artifact URL so the two can never point at different refs.
ARTIFACT_URL = "https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main/pi/index.js"
SHA_URL = ARTIFACT_URL + ".sha256"

DEFAULT_GATEWAY_URL = "https://api.getunbound.ai"
DEFAULT_BACKEND_URL = "https://backend.getunbound.ai"

# Spreads a fleet-wide MDM push so a thousand devices' retries do not re-synchronise.
MDM_RETRY_JITTER_SECONDS = 30

# hooks-ts/packages/core/src/constants.ts:27 PI_AGENT_DIR_SEGMENTS -- keep in lockstep.
PI_AGENT_DIR_SEGMENTS = (".pi", "agent")

# The extension's tier-1 key source (constants.ts:8 ENV_API_KEY_PI). pi-specific by design:
# writing the generic UNBOUND_API_KEY instead would hand this device key to six other tools.
ENV_API_KEY_PI = "UNBOUND_PI_API_KEY"

# How this installer remembers which `device_token` in the shared config.json is its own, so a
# rotation can replace the value it wrote without ever touching one the user manages. A
# digest, not the key: the field is provenance, and the key itself is already in the same
# file. Read by nothing else -- the other tools read named fields and ignore extras.
MDM_KEY_PROVENANCE_FIELD = "pi_mdm_api_key_sha256"

# Home enumeration, per platform. These are the analog's values
# (augment/hooks/mdm/setup.py:356-398), lifted into constants so the test suite can point
# them at a tmp tree instead of asserting against the machine it runs on.
MACOS_HOME_PREFIX = '/Users/'
LINUX_HOME_PREFIX = '/home/'
MACOS_UID_FLOOR = 500          # first real macOS account; 0-499 are system accounts
LINUX_UID_FLOOR = 1000         # Debian/RH convention for the first human user
MACOS_SKIP_USERS = ("Shared", "Guest")
WINDOWS_USERS_DIRNAME = "Users"
WINDOWS_SKIP_PROFILES = ("Public", "Default", "Default User", "Administrator", "All Users")

# Files in the extension dir that pi resolves BEFORE our index.js, and files that merely
# change resolution and so only warrant a warning.
SHADOW_NAMES = ("index.ts",)
WARN_NAMES = ("package.json",)
DISABLED_SUFFIX = ".unbound-disabled"

# Exactly the files this installer writes, and so exactly what --clear may remove.
INSTALLED_NAMES = ("index.js", "index.js.sha256")

# Marks a publish-by-rename temp. The full name adds a pid and random bytes -- see
# _unique_tmp_path -- so two concurrent writers can never share one temp file.
TMP_MARKER = ".unbound-tmp"

# bash reads only the FIRST of these that exists, in this order (bash(1), INVOCATION). The
# order is load-bearing: creating an earlier one shadows a later one the user relies on.
BASH_LOGIN_FILES = (".bash_profile", ".bash_login", ".profile")

# The charset an env value may contain before it is written into a shell rc file. An rc file
# is executed by the user's login shell, so anything outside this set -- a quote, a $, a
# backtick, a semicolon, a newline -- would be code rather than data. Real API keys are
# base64url/hex-ish, so this is not a restriction in practice.
SAFE_ENV_VALUE_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:-")
MAX_ENV_VALUE_LEN = 512

DEBUG = False


def debug_print(message: str) -> None:
    """Print message only if DEBUG mode is enabled."""
    if DEBUG:
        print(f"[DEBUG] {message}")


def normalize_url(domain: str) -> str:
    """Accept a bare host or a full URL and return a scheme-qualified, unslashed base."""
    if not domain:
        return domain
    domain = domain.strip()
    if domain.startswith("http://") or domain.startswith("https://"):
        url = domain
    else:
        url = f"https://{domain}"
    return url.rstrip('/')


def _stdout_never_raises() -> None:
    """MDM gives this a non-console pipe, which on Windows defaults to cp1252 and raises
    UnicodeEncodeError on the first status line containing a check mark. Both streams are
    reconfigured: a traceback on stderr is as fatal to a Jamf policy as one on stdout."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def curl_with_auth(auth_headers, curl_args, *, input=None, text: bool = False,
                   timeout: int = 30):
    """Run curl with the secret auth header(s) kept OFF the argv.

    On a multi-user host the curl argv is world-readable through `ps` and
    /proc/<pid>/cmdline, so passing `Authorization: Bearer <key>` as `-H "<header>"` would
    leak it -- including the PRIVILEGED admin key this script is handed. Write the header
    line(s) to a 0600 temp file and pass `-H @<tmpfile>`, deleting it in a finally. Returns
    the CompletedProcess, or None if the header file could not be written.
    """
    fd, tmp_path = tempfile.mkstemp(prefix=".curlhdr.", suffix=".txt")
    try:
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write("\n".join(auth_headers) + "\n")
        except OSError:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            return None
        cmd = ["curl", *curl_args, "-H", f"@{tmp_path}"]
        return subprocess.run(cmd, input=input, capture_output=True, text=text,
                              timeout=timeout)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _run_as_user(username, fn, *args, _timeout=None, **kwargs):
    """Fork and execute fn(*args, **kwargs) as the unprivileged user `username`.
    Returns whatever fn returns on success, or None on failure.

    Security-critical primitive: every MDM op that writes inside a user's home must go
    through it. File ops run as root against paths the user controls invite
    symlink-following privilege escalation; after the drop, such a symlink fails with
    EACCES on its own. setgroups/setgid come BEFORE setuid -- the other order leaves the
    child in root's supplementary groups because setuid drops the ability to change them.

    On Windows (no fork, single-user MDM context) executes fn directly. _timeout bounds the wait
    for the child, which runs as the user and can be paused by them; past it the child is killed.
    """
    if platform.system().lower() == "windows":
        try:
            return fn(*args, **kwargs)
        except Exception:
            return None
    if pwd is None:
        return None
    try:
        info = pwd.getpwnam(username)
    except KeyError:
        return None
    uid, gid = info.pw_uid, info.pw_gid

    r_fd, w_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(r_fd)
        try:
            os.setgroups([])
            os.setgid(gid)
            os.setuid(uid)
            # setuid alone leaves $HOME pointing at root's home, so a Path.home() inside fn
            # would resolve to the wrong home. Callers pass an explicit home today; this
            # keeps the env consistent with the dropped uid regardless.
            os.environ['HOME'] = info.pw_dir
            result = fn(*args, **kwargs)
            # json, and deliberately nothing that can execute on decode. This pipe crosses a
            # privilege boundary in the dangerous direction: the writer has already dropped
            # to the unprivileged user and the reader is still root, so a decoder that can
            # construct objects would turn any influence over these bytes into code
            # execution as root on every managed device. json is data-only, and every value
            # that crosses here is a status string, a bool, None, or a short list of those.
            # (The stdlib module this deliberately avoids is not named anywhere in this file:
            # naming it keeps semgrep's rule for it firing on the mitigation comment itself.
            # See PR #352 for the review thread.)
            os.write(w_fd, json.dumps(result).encode('utf-8'))
            os.close(w_fd)
            os._exit(0)
        except Exception:
            try:
                os.close(w_fd)
            except OSError:
                pass
            os._exit(1)
    else:
        os.close(w_fd)
        data = b''
        deadline = None if _timeout is None else time.monotonic() + _timeout
        while True:
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and (remaining <= 0 or not select.select([r_fd], [], [], remaining)[0]):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
                break
            try:
                chunk = os.read(r_fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            data += chunk
        os.close(r_fd)
        try:
            if deadline is None:
                _, status = os.waitpid(pid, 0)
            else:  # paused after closing the pipe, it would still hold the wait
                while True:
                    done, status = os.waitpid(pid, os.WNOHANG)
                    if done:
                        break
                    if time.monotonic() > deadline:
                        os.kill(pid, signal.SIGKILL)
                        os.waitpid(pid, 0)
                        return None
                    time.sleep(0.05)
        except OSError:
            return None
        if os.WEXITSTATUS(status) != 0:
            return None
        if not data:
            return None
        try:
            result = json.loads(data.decode('utf-8'))
        except Exception:
            return None
        # Check the shape before use rather than trusting whatever crossed the boundary.
        # Callers return a status string, a bool, None, or a small list of those -- anything
        # else is a failure rather than something to pass along. NOTE a tuple becomes a
        # list across json; the one caller that returns a pair unpacks either identically.
        if result is None or isinstance(result, (str, bool, list)):
            return result
        debug_print(f"Unexpected result shape across the privilege drop: {type(result)}")
        return None


def check_admin_privileges() -> bool:
    """True only when this process can actually write into another user's home."""
    try:
        system = platform.system().lower()
        if system in ("darwin", "linux"):
            return os.geteuid() == 0
        if system == "windows":
            import ctypes
            try:
                return bool(ctypes.windll.shell32.IsUserAnAdmin())
            except Exception:
                return False
        return False
    except Exception as e:
        debug_print(f"Failed to check privileges: {e}")
        return False


_PLACEHOLDER_SERIALS = {
    '', '0', '00000000', '000000000', '0000000000', '000000000000', 'none',
    'na', 'n/a', 'unknown', 'default', 'default string',
    'to be filled by o.e.m.', 'to be filled by oem', 'serialnumber',
    'system serial number', 'serial number', 'chassis serial number',
    'system manufacturer', 'not applicable', 'not specified',
    'not available', 'oem', 'o.e.m.', 'invalid', '123456789', 'xxxxxxxx',
    'xxxxxxxxxxxxxx',
}


def get_device_identifier() -> Optional[str]:
    """The device serial the backend keys this report on. None when it cannot be read."""
    system = platform.system().lower()
    try:
        if system == "darwin":
            # ioreg's IOPlatformSerialNumber key is locale-stable; system_profiler's
            # "Serial Number" label is localized and fails on non-English macOS.
            result = subprocess.run(
                ["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                capture_output=True, text=True, timeout=10,
            )
            if result.returncode == 0:
                for line in result.stdout.split('\n'):
                    if 'IOPlatformSerialNumber' in line:
                        parts = line.split('=')
                        if len(parts) >= 2:
                            serial = parts[1].strip().strip('"').strip()
                            if serial:
                                return serial
            return None

        if system == "linux":
            try:
                result = subprocess.run(
                    ["dmidecode", "-s", "system-serial-number"],
                    capture_output=True, text=True, timeout=10, stderr=subprocess.DEVNULL,
                )
                if result.returncode == 0 and result.stdout.strip():
                    return result.stdout.strip()
            except Exception:
                debug_print("dmidecode failed, trying machine-id")
            for machine_id_path in ('/etc/machine-id', '/var/lib/dbus/machine-id'):
                try:
                    with open(machine_id_path, 'r', encoding='utf-8') as f:
                        device_id = f.read().strip()
                        if device_id:
                            return device_id
                except Exception:
                    continue
            try:
                result = subprocess.run(["hostname"], capture_output=True, text=True,
                                        timeout=10)
                if result.returncode == 0 and result.stdout.strip():
                    return result.stdout.strip()
            except Exception:
                pass
            return None

        if system == "windows":
            try:
                result = subprocess.run(
                    ["powershell", "-NoProfile", "-Command",
                     "(Get-CimInstance -ClassName Win32_BIOS).SerialNumber"],
                    capture_output=True, text=True, timeout=10,
                )
                serial = result.stdout.strip() if result.returncode == 0 else ""
                if serial and serial.lower() not in _PLACEHOLDER_SERIALS:
                    return serial
            except Exception:
                pass
            return None

    except Exception as e:
        debug_print(f"Failed to get device identifier: {e}")
        return None


def get_all_user_homes() -> List[Tuple[str, Path]]:
    """Every real human user on this device, as (username, home). Never raises.

    The rules are the analog's (augment/hooks/mdm/setup.py:356-398): a uid floor, a home
    prefix, and a per-platform skip list. Anything that fails -- a broken directory service,
    no `pwd` module, an unrecognised platform -- yields an empty list, because a raise here
    would abort the device run before a single home was considered.
    """
    user_homes: List[Tuple[str, Path]] = []
    system = platform.system().lower()

    try:
        if system == "darwin":
            for user in pwd.getpwall():
                uid = user.pw_uid
                username = user.pw_name
                home_dir = Path(user.pw_dir)
                if uid >= MACOS_UID_FLOOR and home_dir.exists() and home_dir.is_dir():
                    if str(home_dir).startswith(MACOS_HOME_PREFIX) \
                            and username not in MACOS_SKIP_USERS:
                        user_homes.append((username, home_dir))
                        debug_print(f"Found user: {username} -> {home_dir}")

        elif system == "linux":
            for user in pwd.getpwall():
                uid = user.pw_uid
                username = user.pw_name
                home_dir = Path(user.pw_dir)
                # No Shared/Guest skip here: on Linux a user with either name is a real one.
                if uid >= LINUX_UID_FLOOR and home_dir.exists() and home_dir.is_dir():
                    if str(home_dir).startswith(LINUX_HOME_PREFIX):
                        user_homes.append((username, home_dir))
                        debug_print(f"Found user: {username} -> {home_dir}")

        elif system == "windows":
            # No pwd here, so the profile directories under %SystemDrive%\Users ARE the
            # list. os.sep rather than a literal backslash so this stays exercisable from a
            # POSIX test runner; on Windows os.sep is the backslash the analog hardcodes.
            system_drive = os.environ.get("SystemDrive", "C:")
            users_dir = Path(system_drive + os.sep + WINDOWS_USERS_DIRNAME)
            if users_dir.exists():
                try:
                    for user_dir in sorted(users_dir.iterdir()):
                        if user_dir.is_dir() and user_dir.name not in WINDOWS_SKIP_PROFILES:
                            user_homes.append((user_dir.name, user_dir))
                            debug_print(f"Found user: {user_dir.name} -> {user_dir}")
                except Exception as e:
                    debug_print(f"Error scanning the Windows users directory: {e}")

        return user_homes
    except Exception as e:
        debug_print(f"Error enumerating users: {e}")
        return []


def _unique_tmp_path(target: Path) -> Path:
    """A temp name beside `target` that belongs to this writer alone.

    One shared `<name>.unbound-tmp`, unlinked before every open, was a lost-update race with
    a silent wrong answer: writer B unlinks A's open temp, creates its own at the same name,
    and A's `os.replace` then publishes B's half-written file over the destination and
    reports success. An MDM push landing while that user runs `unbound setup pi` is the
    reachable version -- both write `~/.unbound/config.json`. With the pid and four random
    bytes in the name, O_EXCL means what it says and the failure path unlinks only our own.
    """
    return target.with_name(f"{target.name}{TMP_MARKER}.{os.getpid()}.{os.urandom(4).hex()}")


def _unlink_legacy_tmp(target: Path) -> None:
    """Remove the pre-unique fixed-name temp an older killed run could have left behind.

    Safe to unlink unconditionally because no writer creates this exact name any more, so it
    can only be debris -- and unlike globbing the unique names, it can never take out a live
    writer's temp file.
    """
    try:
        os.unlink(str(target.with_name(target.name + TMP_MARKER)))
    except OSError:
        pass


def _relative_parts(base: Path, path) -> List[str]:
    """The path components of `path` strictly below `base`, or [] when it is not below it.

    Lexical on purpose. Resolving the path first is exactly what re-opens the escape this
    exists to close: the caller walks these components one at a time with O_NOFOLLOW, so a
    symlink among them is refused at open time rather than silently followed here.
    """
    try:
        parts = Path(path).relative_to(base).parts
    except (ValueError, TypeError):
        return []
    if any(part in ("", os.curdir, os.pardir) for part in parts):
        return []
    return list(parts)


def _open_below(base_fd: int, parts: List[str], flags: int, o_directory: int) -> Optional[int]:
    """A descriptor for `base_fd`/`parts`, opening EVERY component with O_NOFOLLOW (openat).

    Each component is opened relative to the descriptor of the one before it, so a symlink
    anywhere along the way is an ELOOP that ends the walk -- there is no path string for the
    kernel to re-resolve. Every component but the last must be a real directory, verified on
    the fstat as well as with O_DIRECTORY, because O_DIRECTORY is not guaranteed to exist.
    Returns None on any refusal, and closes every descriptor it opened except the one it
    hands back.
    """
    fd = os.dup(base_fd)  # dup so walking can close as it goes without closing the anchor
    try:
        for index, part in enumerate(parts):
            last = index == len(parts) - 1
            nxt = os.open(part, flags if last else flags | o_directory, dir_fd=fd)
            os.close(fd)
            fd = nxt
            if not last and not stat.S_ISDIR(os.fstat(fd).st_mode):
                return None
        opened, fd = fd, None
        return opened
    except OSError:
        return None  # missing, a symlink (ELOOP), a fifo, not a directory, or no access
    finally:
        if fd is not None:
            os.close(fd)


def _repair_user_ownership(username: str, base, paths: List[Path]) -> None:
    """Root-context best-effort: hand back any of `paths` a previous root run left owned by
    the wrong uid, so the upcoming privilege-dropped write does not fail EACCES.

    This runs as root against paths the user controls, so it is hardened against local
    escalation -- and the hardening is on EVERY path component, not just the last one.
    O_NOFOLLOW on a full path only ever protected the final component: with
    `~/.pi/agent/extensions` replaced by a symlink to `/etc`, opening
    `~/.pi/agent/extensions/unbound` follows that link without complaint and root hands
    `/etc/unbound` to the user. So each component is opened separately, O_NOFOLLOW, relative
    to the descriptor of the component before it, starting from `base` -- the account's home
    out of the passwd database, which is root's own configuration rather than anything the
    user can retarget. A symlink, a non-directory or a missing component anywhere along the
    way simply ends that path's repair.

    `base` itself is NEVER chowned. Home ownership is deliberately root-owned on real
    accounts (an sshd ChrootDirectory, an admin-locked kiosk account), changing it breaks
    those logins, and nothing this installer writes needs it: if `~/.pi` cannot be created,
    the privilege-dropped write should just fail for that user.

    The inode inspected is the inode chowned -- fchown on the descriptor -- so there is no
    path TOCTOU. A regular file with extra hard links (st_nlink != 1) is refused: a hard link
    to a sensitive root-owned file planted at our target path would otherwise be given away.
    Directories are reclaimed ONLY when root- or self-owned; a directory owned by some other
    non-root user is left alone, because handing it over would be an over-reach rather than a
    repair. No-op on Windows or without pwd; only fires on the abnormal uid-mismatch case;
    never raises.
    """
    if platform.system().lower() == "windows" or pwd is None:
        return
    o_nofollow = getattr(os, "O_NOFOLLOW", None)
    if o_nofollow is None:
        return  # cannot open safely without the symlink guard -- skip, never degrade it
    if os.open not in getattr(os, "supports_dir_fd", ()):
        return  # no openat, so no way to pin a component to its parent -- skip
    try:
        info = pwd.getpwnam(username)
    except KeyError:
        return
    uid, gid = info.pw_uid, info.pw_gid
    base = Path(base)
    if not base.is_absolute():
        return
    o_directory = getattr(os, "O_DIRECTORY", 0)
    o_nonblock = getattr(os, "O_NONBLOCK", 0)
    walk_flags = os.O_RDONLY | o_nofollow | o_nonblock
    try:
        # The anchor is opened by path, following symlinks: it is the passwd home, which is
        # root's configuration. Nothing below it is followed.
        base_fd = os.open(str(base), os.O_RDONLY | o_nonblock | o_directory)
    except OSError as e:
        debug_print(f"_repair_user_ownership: no anchor directory at {base}: {e}")
        return
    try:
        for path in paths:
            parts = _relative_parts(base, path)
            if not parts:
                continue  # the anchor itself, or outside it -- neither is ours to repair
            fd = _open_below(base_fd, parts, walk_flags, o_directory)
            if fd is None:
                continue
            try:
                st = os.fstat(fd)
                if stat.S_ISDIR(st.st_mode):
                    if st.st_uid != uid and st.st_uid in (0, uid):
                        os.fchown(fd, uid, gid)
                elif stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
                    if st.st_uid != uid:
                        os.fchown(fd, uid, gid)
            except OSError as e:
                debug_print(f"_repair_user_ownership: could not chown {path}: {e}")
            finally:
                os.close(fd)
    finally:
        os.close(base_fd)


# --- the artifact ------------------------------------------------------------------------


def download_file(url: str, dest_path) -> bool:
    """curl one URL to one path. Returns False on any failure and never raises."""
    dest_path = Path(dest_path)
    try:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        debug_print(f"Downloading {url} to {dest_path}")
        result = subprocess.run(["curl", "-fsSL", "-o", str(dest_path), url],
                                capture_output=True, timeout=30)
        return result.returncode == 0
    except Exception as e:
        # A missing curl or a timed-out fetch is a refusal, not a traceback.
        print(f"❌ Failed to download {url}: {e}")
        return False


def artifact_sha256(path) -> Optional[str]:
    """sha256 of the bytes on disk, or None when the file is missing or unreadable.

    Deliberately NOT named hook_script_hash: tests/test_setup_contract.py asserts exactly
    10 installers define that name, and pi ships no unbound.py hook script -- what is
    hashed here is the extension bundle itself.
    """
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except Exception:
        return None


def parse_sha256_sidecar(text) -> Optional[str]:
    """The digest out of a `shasum -a 256` line, or None if this is not one.

    Accepts a bare 64-hex line and the two-field `<digest>  pi/index.js` form (including
    the `*` binary-mode marker). Anything else -- empty, wrong length, non-hex, or a line
    naming some other file -- returns None, which every caller turns into a refusal.
    """
    if not isinstance(text, str):
        return None
    tokens = text.strip().split()
    if not tokens or len(tokens) > 2:
        return None
    digest = tokens[0].strip().lower()
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        return None
    if len(tokens) == 2:
        named = os.path.basename(tokens[1].lstrip("*"))
        if named != "index.js":
            return None
    return digest


def verify_artifact(path, sidecar_text) -> Tuple[bool, Optional[str], Optional[str]]:
    """(ok, computed, expected) -- both digests come back so the caller can name them."""
    expected = parse_sha256_sidecar(sidecar_text)
    computed = artifact_sha256(path)
    ok = bool(expected) and bool(computed) and expected == computed
    return ok, computed, expected


def fetch_artifact() -> Optional[Tuple[bytes, str]]:
    """Download and verify the extension ONCE for the whole device. (payload, digest) or None.

    Once, before the home loop, deliberately: a per-home download would give a corrupt or
    mid-publish artifact N chances to reach one user and not another, and would multiply a
    fleet-wide push by the number of accounts on each device. A failure here refuses the
    whole run, so a bad artifact reaches zero homes rather than all of them.
    """
    staging = None
    try:
        # 0700 and root-owned, so a partly-downloaded artifact is never readable by the
        # users we are about to install for.
        staging = tempfile.mkdtemp(prefix=".unbound-pi-mdm.")
        try:
            os.chmod(staging, 0o700)
        except OSError as e:
            debug_print(f"Could not tighten the staging dir: {e}")
        staged = Path(staging) / "index.js"
        staged_sidecar = Path(staging) / "index.js.sha256"

        if not download_file(ARTIFACT_URL, staged):
            print(f"❌ Could not download the pi extension from {ARTIFACT_URL}")
            return None
        if not download_file(SHA_URL, staged_sidecar):
            print(f"❌ Could not download the integrity sidecar from {SHA_URL}")
            print("   The artifact and its sidecar are committed together, so a missing")
            print("   sidecar means that ref is inconsistent. Refusing to install.")
            return None
        try:
            sidecar_text = staged_sidecar.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            print(f"❌ Could not read the downloaded sidecar: {e}")
            return None

        ok, computed, expected = verify_artifact(staged, sidecar_text)
        if not ok:
            print(f"❌ Integrity check failed for {ARTIFACT_URL}")
            if expected is None:
                # A sidecar that is not a sha256 line at all: say that, rather than
                # printing "expects None" and looking like a digest mismatch.
                print(f"   {SHA_URL} is not a sha256 sidecar: {sidecar_text.strip()[:60]!r}")
            else:
                print(f"   {SHA_URL} expects {expected[:16]}...")
            print(f"   the downloaded bytes are {str(computed)[:16]}...")
            print("   Nothing was written in any home; existing installs are untouched.")
            return None
        try:
            payload = staged.read_bytes()
        except OSError as e:
            print(f"❌ Could not read the verified artifact: {e}")
            return None
        print(f"✅ Verified the pi extension ({len(payload)} bytes, {computed[:16]}...)")
        return payload, computed
    finally:
        if staging:
            shutil.rmtree(staging, ignore_errors=True)


# --- where the extension goes ------------------------------------------------------------


def resolve_agent_dir(home) -> Optional[Path]:
    """`<home>/.pi/agent`, or None when `home` is not an absolute path.

    The per-user installer also honours the target user's PI_CODING_AGENT_DIR
    (hooks-ts/packages/core/src/cache.ts:68-95). This one deliberately does not and takes
    no env seam: that variable lives in the TARGET user's shell environment, which root
    running from an MDM cannot read, and reading root's own copy of it would install every
    user's extension into one attacker- or admin-chosen directory. MDM therefore covers the
    default agent directory only, and pi/mdm/README.md says so.
    """
    home_str = "" if home is None else str(home)
    if not home_str or not os.path.isabs(home_str):
        return None
    return Path(home_str).joinpath(*PI_AGENT_DIR_SEGMENTS)


def extension_dir(agent_dir) -> Path:
    """`<agent dir>/extensions/unbound` -- one directory per extension, ours is `unbound`."""
    return Path(agent_dir) / "extensions" / "unbound"


def artifact_path(agent_dir) -> Path:
    """The file this installer writes. `.js`, because the artifact is a JS bundle."""
    return extension_dir(agent_dir) / "index.js"


def sidecar_path(agent_dir) -> Path:
    """The digest written beside the artifact, so --clear can remove both."""
    return extension_dir(agent_dir) / "index.js.sha256"


def _next_free_name(path) -> Path:
    """`path`, or `path.1`, `path.2`, ... -- the first name nothing occupies."""
    path = Path(path)
    if not path.exists():
        return path
    for n in range(1, 1000):
        candidate = path.with_name(f"{path.name}.{n}")
        if not candidate.exists():
            return candidate
    return path.with_name(f"{path.name}.{os.getpid()}")


def handle_shadow_files(extdir) -> bool:
    """Move aside anything pi would resolve before our index.js. False means give up.

    pi resolves index.ts BEFORE index.js in an extension directory, so one user's leftover
    .ts wins silently for that user: pi starts, logs no load error, and no policy check
    ever fires. The developer's file is renamed, never deleted.
    """
    extdir = Path(extdir)
    for name in SHADOW_NAMES:
        candidate = extdir / name
        if not candidate.exists():
            continue
        moved_to = _next_free_name(extdir / (name + DISABLED_SUFFIX))
        try:
            candidate.rename(moved_to)
        except Exception as e:
            print(f"❌ A {name} would shadow index.js and could not be moved aside: {e}")
            return False
        print(f"⚠️  Found {name}, which would shadow index.js -- pi resolves it first.")
        print(f"   Moved it to {moved_to.name}; it was not deleted. Nothing else changed.")
    for name in WARN_NAMES:
        if (extdir / name).exists():
            print(f"⚠️  A {name} is present in {extdir}; it can change how pi resolves")
            print("   this directory. Continuing -- remove it if the extension misbehaves.")
    return True


def _drop_in_home(extdir: Path, target: Path, sidecar: Path, payload: bytes,
                  digest: str) -> str:
    """Write the extension. Runs with root already dropped to the target user.

    Returns "installed", "persisted", or "failed: <reason>" -- a string rather than a raise,
    because this crosses a fork boundary and one user's bad home must not end the run.
    """
    try:
        extdir.mkdir(mode=0o755, parents=True, exist_ok=True)
    except OSError as e:
        return f"failed: could not create {extdir} ({e})"
    try:
        # mkdir's mode is masked by umask and does nothing for a directory that existed.
        os.chmod(extdir, 0o755)
    except OSError as e:
        debug_print(f"Could not set the mode on {extdir}: {e}")

    # Read before the write, or every run would look like a first one.
    state = "persisted" if target.exists() else "installed"

    if not handle_shadow_files(extdir):
        return "failed: a shadowing file could not be moved aside"

    # A symlink planted at index.js by the user is refused rather than written through --
    # the same guard O_NOFOLLOW gave us, kept explicit now that the bytes go to a temp file
    # and are renamed into place. os.replace would replace the link rather than follow it,
    # which is safe, but refusing is the behaviour this installer already promises.
    try:
        if os.path.islink(str(target)):
            return f"failed: {target} is a symlink"
    except OSError as e:
        return f"failed: could not inspect {target} ({e})"

    # Write a sibling temp file and rename it in, never O_TRUNC on the target. A truncating
    # write that then fails leaves a previously working extension truncated in that user's
    # home, and pi loads the broken file silently -- the user is unprotected with no error
    # anywhere. os.replace is atomic within a directory.
    tmp = _unique_tmp_path(target)
    # O_EXCL belongs to the TEMP file only -- it must never be reused for a destination that
    # legitimately already exists, which is how a shared `flags` variable silently turned
    # every repeat fleet push into a stale sidecar.
    tmp_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
    try:
        # Debris from a killed pre-unique run, never another live writer's temp.
        _unlink_legacy_tmp(target)
        fd = os.open(str(tmp), tmp_flags, 0o644)
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
            f.flush()
            # fsync before the rename, or a crash can publish a name whose bytes never
            # reached the disk.
            os.fsync(f.fileno())
        try:
            # 0644 so pi can read it; O_CREAT's mode is masked by umask, so set it
            # explicitly before publishing the name.
            os.chmod(str(tmp), 0o644)
        except OSError as e:
            debug_print(f"Could not set the mode on {tmp}: {e}")
        os.replace(str(tmp), str(target))
    except OSError as e:
        try:
            os.unlink(str(tmp))
        except OSError:
            pass
        return f"failed: could not write {target} ({e})"

    # Re-read from disk, so the hook_hash this device reports is provably the bytes in the
    # home rather than the bytes we downloaded.
    if artifact_sha256(target) != digest:
        return "failed: the bytes written do not match the verified artifact"

    # Atomic, and NOT O_EXCL: on every push after the first this file already exists, and an
    # EEXIST swallowed here would leave the previous digest next to new bytes -- so
    # `shasum -a 256 -c` would fail in every managed home and no later run could repair it.
    if not _atomic_write_text(sidecar, f"{digest}  index.js\n", 0o644):
        debug_print("Could not write the local sidecar")

    return state


def install_for_user(username: str, home_dir, payload: bytes, digest: str) -> str:
    """Drop the verified extension into one user's home. "installed"/"persisted"/"failed: …".

    Never raises: the caller is a loop over every account on the device, and one unwritable
    home must cost that user their coverage and nothing more.
    """
    agent_dir = resolve_agent_dir(home_dir)
    if agent_dir is None:
        return "failed: no absolute home directory to install under"
    extdir = extension_dir(agent_dir)
    target = artifact_path(agent_dir)
    sidecar = sidecar_path(agent_dir)

    # A previous root-context run can leave these root-owned, which the dropped user then
    # cannot write. Repair first (symlink- and hardlink-guarded), then drop. The home itself
    # is the anchor, not a repaired path: see _repair_user_ownership.
    _repair_user_ownership(username, home_dir, [agent_dir.parent, agent_dir,
                                                extdir.parent, extdir, target, sidecar])

    result = _run_as_user(username, _drop_in_home, extdir, target, sidecar, payload, digest)
    if not isinstance(result, str):
        return "failed: the privilege-dropped write did not complete"
    return result


def detect_install_state(user_homes) -> str:
    """'persisted' when any enumerated home already carries the extension, else 'fresh'.

    Device-scope and read BEFORE the loop, so "persisted" means "this device already had
    it". 'tampered', the backend's third value, is never reported: it means "managed config
    present but hook script gone", and pi has no managed config to compare against.
    """
    try:
        for _, home_dir in user_homes:
            agent_dir = resolve_agent_dir(home_dir)
            if agent_dir is not None and artifact_path(agent_dir).exists():
                return "persisted"
        return "fresh"
    except Exception as e:
        debug_print(f"detect_install_state failed: {e}")
        return "fresh"


# --- the per-application key --------------------------------------------------------------


NSCURL_PATH = "/usr/bin/nscurl"
# "1" while this run may use nscurl, "" once it may not. In env, so every tool's module and later fork shares it.
NSCURL_ENV = "_UNBOUND_SETUP_NSCURL"
# Errors nscurl prints only when no connection was made, so nothing was sent.
NSCURL_NEVER_SENT = re.compile(
    rb"NSURLErrorDomain Code=-(?:1003|1004|1006|1009|1022|120[0-6])\b|_kCFStreamErrorCodeKey=-2106\b")


def _saved_nscurl_switch(home) -> Tuple[float, bool]:
    """(when, the org's nscurl switch) as a hook under this home last saved it; setup itself is never told it.
    On until a hook has, and off for the hour after one found that nscurl does not work here."""
    saved = [(0.0, True)]
    for hooks_dir in (".claude/hooks", ".codex/hooks", ".copilot/hooks", ".cursor/hooks",
                      ".gemini/antigravity-hooks", ".augment/hooks"):
        try:
            fd = os.open(os.path.join(home, hooks_dir, ".policy_cache.json"), os.O_RDONLY | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as f:
                switch = json.loads(f.read(1 << 24)).get("nscurl_enabled")
                if isinstance(switch, bool):
                    saved.append((os.fstat(fd).st_mtime, switch))
        except (OSError, ValueError, AttributeError):
            continue
    when, switch = max(saved)
    try:
        paused = os.stat(os.path.join(home, ".unbound/nscurl/paused")).st_mtime
    except OSError:
        paused = 0
    return when, switch and abs(time.time() - paused) >= 3600


def _nscurl_switch_on() -> bool:
    """The latest answer any home on this Mac holds, each read as its own user."""
    return max((tuple(_run_as_user(username, _saved_nscurl_switch, home, _timeout=5) or (0.0, False))
                for username, home in get_all_user_homes()), default=(0.0, True))[1]


def _nscurl_usable() -> bool:
    """nscurl ignores curl's settings, so any keeps a Mac on curl, except certificates that Apple's curl would only add."""
    if sys.platform != "darwin" or int(os.uname().release.split(".")[0]) < 25 or not os.access(NSCURL_PATH, os.X_OK):
        return False
    if any(os.environ.get(name) for name in ("https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY")):
        return False
    if shutil.which("curl") != "/usr/bin/curl" and any(
            os.environ.get(name) for name in ("CURL_CA_BUNDLE", "SSL_CERT_FILE", "SSL_CERT_DIR")):
        return False
    import pwd
    folders = {os.environ.get(name) for name in ("CURL_HOME", "XDG_CONFIG_HOME", "HOME")} - {None, ""}
    folders.add(pwd.getpwuid(os.geteuid()).pw_dir)  # curl looks here too, whatever HOME says
    if any(os.path.isfile(os.path.join(folder, name))
           for folder in folders for name in (".curlrc", "curlrc", ".config/curlrc")):
        return False
    if not _nscurl_switch_on():
        return False
    proxies = subprocess.run(["/usr/sbin/scutil", "--proxy"], capture_output=True, timeout=2)
    return proxies.returncode == 0 and not re.search(
        rb"\b(HTTPEnable|HTTPSEnable|SOCKSEnable|ProxyAutoConfigEnable|ProxyAutoDiscoveryEnable) : 1\b",
        proxies.stdout)


def _nscurl_config(headers: Dict[str, str]) -> bytes:
    """An nscurl configuration that adds these headers: nscurl reads no header file, and any local user can read its
    arguments. The other settings are nscurl's own defaults, which a configuration without them would turn off."""
    uid = plistlib.UID
    strings = [*headers, *headers.values()]
    refs = [uid(5 + i) for i in range(len(strings))]
    return plistlib.dumps({
        "$version": 100000, "$archiver": "NSKeyedArchiver", "$top": {"root": uid(1)},
        "$objects": [
            "$null",
            {"$class": uid(3), "HTTPAdditionalHeaders": uid(2), "TLSMinimumSupportedProtocol": 8,
             "HTTPMaximumConnectionsPerHost": 6, "timeoutIntervalForRequest": 60.0,
             "allowsCellularAccess": True, "allowsConstrainedNetworkAccess": True, "_allowsVirtualInterfaces": True,
             "_allowsTLSSessionResumption": True, "_allowsTLSFallback": True, "usesClassicLoadingMode": True},
            {"$class": uid(4), "NS.keys": refs[:len(headers)], "NS.objects": refs[len(headers):]},
            {"$classname": "NSURLSessionConfiguration", "$classes": ["NSURLSessionConfiguration", "NSObject"]},
            {"$classname": "NSDictionary", "$classes": ["NSDictionary", "NSObject"]},
            *strings,
        ]}, fmt=plistlib.FMT_BINARY)


def _run_nscurl(url: str, method: str, headers: Dict[str, str], body: Optional[bytes],
                seconds: int) -> subprocess.CompletedProcess:
    secret = {name: value for name, value in headers.items() if name in ("Authorization", "X-API-KEY")}
    # Already deleted when nscurl reads them, so a killed run leaves no key or chat on disk.
    with tempfile.TemporaryFile() as config, tempfile.TemporaryFile() as upload:
        for file, data in ((config, _nscurl_config(secret)), (upload, body or b"")):
            file.write(data)
            file.seek(0)
        args = [NSCURL_PATH, "-i", "--ignore-location", "--fast-connect-timeout", "-m", str(seconds), "-M", method,
                "--effective-configuration-read", f"/dev/fd/{config.fileno()}",
                "-H", "Accept-Encoding: identity"]  # as curl asks; a compressed reply cut short can print nothing
        if body is not None:
            args += ["-T", f"/dev/fd/{upload.fileno()}"]
        for name in headers.keys() - secret.keys():
            # Named, so the server's logs tell nscurl's requests from curl's.
            args += ["-H", f"{name}: {headers[name]}{' nscurl' if name == 'User-Agent' else ''}"]
        return subprocess.run(args + [url], capture_output=True, timeout=seconds,
                              pass_fds=(config.fileno(), upload.fileno()))


def _nscurl_reply(result: subprocess.CompletedProcess) -> Optional[Tuple[int, bytes]]:
    """(HTTP status, reply), or None without a whole one: nscurl exits 0 whatever happened."""
    reply = re.sub(rb"\A(?:HTTP/\S+ 1\d\d.*?\r?\n\r?\n)+", b"", result.stdout, flags=re.DOTALL)
    head, *rest = re.split(rb"\r?\n\r?\n", reply, maxsplit=1)
    status, payload = re.match(rb"HTTP/\S+ (\d{3})", head), b"".join(rest)
    if not status or b"Load failed with error" in result.stderr:
        return None
    # nscurl still prints the 200 of a reply it lost part of.
    if status.group(1).startswith(b"2"):
        length = re.search(rb"(?im)^content-length:[ \t]*(\d+)", head)
        if length and len(payload) != int(length.group(1)):
            return None
        if not length and status.group(1) != b"204":
            json.loads(payload.decode("utf-8"))
    return int(status.group(1)), payload


def _nscurl_first(url: str, method: str, headers: Dict[str, str], body: Optional[bytes], seconds: int,
                  once: bool = False) -> Tuple[Optional[Tuple[int, bytes]], int]:
    """(nscurl's answer, or None when curl should send it; the seconds curl then has). macOS's nscurl negotiates
    post-quantum key exchange and its curl does not. `once` is for a message the server must not get twice: curl
    does not repeat one that may have arrived, and its answer is then nscurl's error, or status 0 without one."""
    if not url.startswith("https://"):
        return None, seconds
    if NSCURL_ENV not in os.environ:
        os.environ[NSCURL_ENV] = ""
        try:
            # Outside any message's time limit: a network can drop nscurl's larger handshake without a word.
            if _nscurl_usable() and _run_nscurl("/".join(url.split("/", 3)[:3]) + "/", "GET", {}, None,
                                                12).stdout.startswith(b"HTTP/"):
                os.environ[NSCURL_ENV] = "1"
        except Exception:
            pass
    if not os.environ[NSCURL_ENV]:
        return None, seconds
    started, reply, never_sent = time.monotonic(), None, False
    try:
        result = _run_nscurl(url, method, headers, body, seconds)
        never_sent = bool(NSCURL_NEVER_SENT.search(result.stderr))
        reply = _nscurl_reply(result)
    except Exception:  # not logged: it can carry the upload link
        pass
    if not reply:
        os.environ[NSCURL_ENV] = ""  # the rest of the run is curl's
    status = reply[0] if reply else 0
    if 200 <= status < 300 or once and not never_sent and not 300 <= status < 500:
        return reply or (0, b""), 0
    return None, max(1, int(seconds - (time.monotonic() - started)))


def fetch_api_key_from_mdm(base_url: str, app_name: Optional[str], auth_api_key: str,
                           device_id: str) -> Optional[str]:
    """Exchange the admin key for this org's pi application key. None on any failure.

    `app_type=pi` is what makes the backend mint a PI application key rather than a
    `default` one (device_handlers.py VALID_APP_TYPES already contains it). The params are
    urlencoded because a serial number can contain a space or an `&`, either of which would
    otherwise truncate or inject query parameters.
    """
    query = [("serial_number", device_id), ("app_type", "pi")]
    if app_name:
        query.insert(0, ("app_name", app_name))
    params = urllib.parse.urlencode(query)
    url = f"{base_url.rstrip('/')}/api/v1/automations/mdm/get_application_api_key/?{params}"
    debug_print(f"Fetching the pi application key from: {url}")

    try:
        # Jitter first: a fleet-wide push otherwise has every device retrying in lockstep.
        time.sleep(random.uniform(0, MDM_RETRY_JITTER_SECONDS))
        answer, _ = _nscurl_first(url, "GET", {"Authorization": f"Bearer {auth_api_key}"}, None, 30)
        # The PRIVILEGED admin key goes off-argv, via curl_with_auth's 0600 header file.
        result = subprocess.CompletedProcess(
            [], 0, f"{answer[1].decode('utf-8')}\n{answer[0]}") if answer else curl_with_auth(
            [f"Authorization: Bearer {auth_api_key}"],
            ["-fsSL", "-w", "\n%{http_code}",
             "--max-time", "30", "--retry", "7", "--retry-max-time", "180",
             "--retry-connrefused", url],
            text=True,
            timeout=300,
        )
        if result is None:
            print("❌ Failed to fetch the pi application key")
            return None

        output_lines = (result.stdout or "").strip().split('\n')
        if len(output_lines) < 2:
            print("❌ Invalid response from the server")
            return None
        http_code = output_lines[-1]
        response_body = '\n'.join(output_lines[:-1])
        debug_print(f"HTTP status: {http_code}")

        if http_code != "200":
            print(f"❌ The API key request failed with status {http_code}")
            return None
        try:
            data = json.loads(response_body)
        except json.JSONDecodeError:
            print("❌ Invalid JSON in the server's response")
            return None
        if not isinstance(data, dict):
            print("❌ Unexpected response shape from the server")
            return None
        api_key = data.get("api_key")
        if not api_key:
            print("❌ No api_key in the response")
            return None
        print(f"Application: {data.get('email')} ({data.get('first_name')} "
              f"{data.get('last_name')})")
        return api_key
    except subprocess.TimeoutExpired:
        print("❌ The API key request timed out")
        return None
    except Exception as e:
        debug_print(f"Request failed: {e}")
        print("❌ Failed to fetch the pi application key")
        return None


def _is_safe_env_value(value) -> bool:
    """True when `value` is safe to interpolate into a shell rc file.

    An rc file is executed by the user's login shell, so a value containing a quote, a `$`,
    a backtick, a `;` or a newline would be COMMAND rather than data -- and this one is
    written into every account on the device. The gate is an allow-list, not an escape
    routine: escaping is easy to get subtly wrong, and a real API key needs none of those
    characters. This is an addition to the Augment analog, not a port of it.
    """
    if not isinstance(value, str) or not value:
        return False
    if len(value) > MAX_ENV_VALUE_LEN:
        return False
    return all(c in SAFE_ENV_VALUE_CHARS for c in value)


def rc_files_for(home_dir) -> List[Path]:
    """The login-shell files an `export` line has to land in, per platform.

    The bash file is CHOSEN rather than fixed, because bash reads only the FIRST of
    `.bash_profile`, `.bash_login`, `.profile` that exists. Always writing `.bash_profile`
    created it for a user who relied on one of the other two, and from that moment every new
    terminal silently stopped sourcing their PATH and environment -- a breakage this installer
    caused and `--clear` could not undo. Writing to whichever file bash already reads both
    avoids the shadowing and puts the export where it actually runs.

    zsh has no such chain -- it sources `.zshenv`, `.zprofile`, `.zshrc` and `.zlogin`, so
    `.zprofile` is unconditional -- and the Linux pair are interactive rc files, not a
    first-match login sequence.
    """
    system = platform.system().lower()
    home_dir = Path(home_dir)
    if system == "darwin":
        return [home_dir / ".zprofile", _bash_login_file(home_dir)]
    if system == "linux":
        return [home_dir / ".zshrc", home_dir / ".bashrc"]
    return []


def _bash_login_file(home_dir: Path) -> Path:
    """The bash login profile bash itself would read, or `.bash_profile` to create if none.

    Existence is checked, not followed: a broken symlink at `.bash_profile` is still the name
    bash resolves first, so it stays the target rather than being stepped over.
    """
    for name in BASH_LOGIN_FILES:
        candidate = home_dir / name
        try:
            if candidate.exists() or candidate.is_symlink():
                return candidate
        except OSError:
            continue
    return home_dir / BASH_LOGIN_FILES[0]


def append_to_file(file_path: Path, line: str, var_name: Optional[str] = None,
                   holds_secret: bool = False) -> bool:
    """Append `line` to `file_path` exactly once. With `var_name`, any previous
    `export <var_name>=` line is dropped first, so a repeated MDM push rotates the value
    rather than growing the file. `holds_secret` publishes the result owner-only.

    A plain open, not O_NOFOLLOW: this already runs as the target user (inside
    _run_as_user), where a symlink grants nothing the user does not already have -- and a
    shell rc file symlinked into a dotfiles repo is a common, legitimate setup that
    O_NOFOLLOW would break.
    """
    try:
        file_path.parent.mkdir(parents=True, exist_ok=True)
        lines = []
        if file_path.exists():
            try:
                # surrogateescape, and NEVER a fallback to an empty list. A single non-UTF-8
                # byte -- an accented name in a comment, a stray 0x80 -- used to raise here,
                # get swallowed into `lines = []`, and then the truncating write below
                # replaced the user's entire shell profile with one export line. As root,
                # for every account on the device, on every push. surrogateescape decodes
                # such bytes into lone surrogates that the matching write turns back into
                # the original bytes, so the file round-trips byte-for-byte.
                with open(file_path, "r", encoding="utf-8", errors="surrogateescape") as f:
                    lines = f.readlines()
            except OSError as e:
                # Unreadable for a real reason (permissions, EIO). Refuse rather than
                # rewrite: failing to set the variable costs this one account its
                # enforcement, while rewriting a file we could not read costs them their
                # shell profile. The caller records this as a per-user failure.
                print(f"Refusing to rewrite {file_path}, which could not be read: {e}")
                return False
        if var_name:
            export_prefix = f"export {var_name}="
            lines = [l for l in lines if not l.strip().startswith(export_prefix)]
        normalized_line = line.rstrip()
        if not any(l.rstrip() == normalized_line for l in lines):
            # Terminate the last retained line first. readlines() keeps terminators as they
            # are and writelines() adds none, so a profile whose final line has no newline
            # got our export CONCATENATED onto it: `export EDITOR=vim` became
            # `export EDITOR=vimexport UNBOUND_PI_API_KEY="..."`, which breaks the user's
            # setting and our own line at once -- and a final `# comment` swallows the export
            # whole, leaving the account silently unprotected. Only on the append path: a
            # no-op push must not rewrite a file it has nothing to add to.
            if lines and not lines[-1].endswith("\n"):
                lines[-1] += "\n"
            lines.append(f"{line}\n")
        return _rewrite_rc_file(file_path, lines, holds_secret=holds_secret)
    except Exception as e:
        print(f"Failed to modify {file_path}: {e}")
        return False


def _atomic_write_text(path, text: str, mode: int = 0o644) -> bool:
    """Replace one file's contents with no truncate-in-place window, refusing a symlink.

    A plain O_TRUNC open makes the destination the failure window: an interrupt, ENOSPC or
    EIO after that open leaves the file empty or half-written. For `~/.unbound/config.json`
    that means logging the user out of all six tools that share it, not just pi.

    Unlike the user installer's equivalent, and unlike `_rewrite_rc_file`, this REFUSES a
    symlinked destination rather than following it: root is writing into someone else's
    home, where a planted link is an attack rather than a dotfiles convention. That is the
    guard O_NOFOLLOW gave us before the write went via a temp file.
    """
    try:
        target = Path(path)
        if os.path.islink(str(target)):
            debug_print(f"Refusing to write {target}: it is a symlink")
            return False
        tmp = _unique_tmp_path(target)
        try:
            # Debris from a killed pre-unique run, never another live writer's temp.
            _unlink_legacy_tmp(target)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
            fd = os.open(str(tmp), flags, mode)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                # fsync before the rename, or a crash can publish a name whose bytes never
                # reached the disk.
                os.fsync(f.fileno())
            try:
                os.chmod(str(tmp), mode)
            except OSError as e:
                debug_print(f"Could not set the mode on {tmp}: {e}")
            os.replace(str(tmp), str(target))
            return True
        except OSError:
            try:
                os.unlink(str(tmp))
            except OSError:
                pass
            raise
    except Exception as e:
        debug_print(f"Could not write {path}: {e}")
        return False


def _rewrite_rc_file(file_path: Path, lines, holds_secret: bool = False) -> bool:
    """Replace one shell rc file's contents without a truncate-in-place window.

    A plain `open(path, "w")` truncates first, so a write that then fails (ENOSPC, EIO, a
    killed MDM run) leaves the user with an empty or half-written shell profile. Writing a
    sibling temp file and renaming makes the outcome all-or-nothing.

    A shell rc file symlinked into a dotfiles repo is a common, legitimate setup, so the
    link is resolved and the REAL file is rewritten: os.replace on the link path would
    replace the link itself and silently detach the user from their dotfiles.

    `holds_secret` publishes the file with the group and other bits stripped, because the
    content we are adding is a plaintext API key. The default 0644 -- which is what a shell
    profile normally is, and what the Augment analog writes -- is world-readable, and a macOS
    home is 0755 by default, so every other local account (including the service accounts
    this installer deliberately skips) could read the key straight out of `~/.zprofile`.
    Tightening only ever REMOVES bits: a profile the user keeps at 0600 stays 0600, and the
    owner's own bits are untouched, because the login shell reading the file runs as them.
    """
    try:
        target = Path(os.path.realpath(str(file_path)))
        mode = 0o644
        try:
            if target.exists():
                # Keep whatever the user had -- an rc file is sometimes 0600 on purpose.
                mode = stat.S_IMODE(target.stat().st_mode)
        except OSError:
            pass
        if holds_secret:
            mode &= ~(stat.S_IRWXG | stat.S_IRWXO)
        tmp = _unique_tmp_path(target)
        try:
            # Debris from a killed pre-unique run, never another live writer's temp.
            _unlink_legacy_tmp(target)
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
            with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape") as f:
                f.writelines(lines)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.chmod(str(tmp), mode)
            except OSError as e:
                debug_print(f"Could not set the mode on {tmp}: {e}")
            os.replace(str(tmp), str(target))
            return True
        except OSError as e:
            try:
                os.unlink(str(tmp))
            except OSError:
                pass
            print(f"Failed to rewrite {target}: {e}")
            return False
    except Exception as e:
        print(f"Failed to rewrite {file_path}: {e}")
        return False


def check_env_var_exists(rc_file: Path, var_name: str, value: str) -> bool:
    """True when this exact export line is already in the file, so a repeat is a no-op."""
    rc_file = Path(rc_file)
    if not rc_file.exists():
        return False
    try:
        with open(rc_file, 'r', encoding='utf-8') as f:
            lines = f.readlines()
        export_line = f'export {var_name}="{value}"'
        return any(l.rstrip() == export_line for l in lines)
    except Exception:
        return False


def set_env_var_for_user(username: str, home_dir, var_name: str,
                         value: str) -> Tuple[bool, bool]:
    """Put `export <var_name>="<value>"` in one user's rc files. (success, changed).

    The charset gate comes FIRST and refuses before any file is touched: these files are
    executed by the user's shell. Privilege-drops on Unix, so the line is written by the
    user who owns the file.
    """
    if not _is_safe_env_value(value):
        print(f"❌ Refusing to write {var_name}: the value contains characters that are not")
        print("   safe in a shell rc file. Nothing was written for this user.")
        return False, False

    system = platform.system().lower()
    if system == "windows":
        try:
            # `setx /M` is machine-wide in one call -- no per-user iteration on Windows.
            subprocess.run(["setx", var_name, value, "/M"], check=False,
                           capture_output=True, timeout=10)
            return True, True
        except Exception as e:
            debug_print(f"Failed to set {var_name} on Windows: {e}")
            return False, False

    rc_files = rc_files_for(home_dir)
    if not rc_files:
        return False, False
    export_line = f'export {var_name}="{value}"'

    def _do():
        _success = False
        _changed = False
        for rc_file in rc_files:
            try:
                exists_already = check_env_var_exists(rc_file, var_name, value)
                # holds_secret: the line being added is the plaintext application key.
                if append_to_file(rc_file, export_line, var_name, holds_secret=True):
                    _success = True
                    if not exists_already:
                        _changed = True
            except Exception as e:
                debug_print(f"Failed to update {rc_file}: {e}")
        # A list, not a tuple: this value crosses the privilege drop as json, which has no
        # tuple type, so returning a list keeps the round trip lossless by construction.
        return [_success, _changed]

    _repair_user_ownership(username, home_dir, rc_files)
    result = _run_as_user(username, _do)
    if not isinstance(result, list) or len(result) != 2:
        debug_print(f"Could not set {var_name} for {username}")
        return False, False
    return bool(result[0]), bool(result[1])


def _warn_if_shadowing_and_empty(rc_file: Path, remaining_lines) -> None:
    """Name the one thing `--clear` cannot undo: a `.bash_profile` an OLDER version of this
    installer created, which now shadows the `.bash_login` or `.profile` the user relies on.

    Removing the export empties the file but does not un-shadow it, and bash still reads the
    empty file first. The file is NOT deleted: an empty `.bash_profile` is sometimes a
    deliberate way to suppress `.profile`, and silently removing a shell profile from someone's
    home on an uninstall path is a worse failure than the one being reported. So the operator
    is told, precisely, and decides. Current versions never create this situation --
    `rc_files_for` writes to whichever login file bash already reads.
    """
    if rc_file.name != BASH_LOGIN_FILES[0]:
        return
    if any(line.strip() for line in remaining_lines):
        return
    shadowed = [name for name in BASH_LOGIN_FILES[1:] if (rc_file.parent / name).exists()]
    if not shadowed:
        return
    print(f"⚠️  {rc_file} is now empty, and bash reads it BEFORE "
          f"{' and '.join(shadowed)}.")
    print("   An older version of this installer created it. Delete it by hand to restore")
    print(f"   {shadowed[0]}; it is left in place because an empty profile is sometimes")
    print("   deliberate, and removing a shell profile is not ours to guess at.")


def remove_env_var_from_user(username: str, home_dir, var_name: str) -> str:
    """Strip our export line from one user's rc files. "cleared"/"not_found"/"failed"."""
    system = platform.system().lower()
    if system == "windows":
        reg_path = "HKLM\\SYSTEM\\CurrentControlSet\\Control\\Session Manager\\Environment"
        try:
            query = subprocess.run(["reg", "query", reg_path, "/V", var_name],
                                   capture_output=True, timeout=10)
            if query.returncode != 0:
                return "not_found"
            subprocess.run(["reg", "delete", reg_path, "/F", "/V", var_name],
                           check=True, capture_output=True, timeout=10)
            return "cleared"
        except Exception as e:
            debug_print(f"Failed to remove {var_name}: {e}")
            return "failed"

    rc_files = rc_files_for(home_dir)
    if not rc_files:
        return "failed"
    export_prefix = f"export {var_name}="

    def _do():
        cleared = False
        had_error = False
        for rc_file in rc_files:
            if not rc_file.exists():
                continue
            try:
                # surrogateescape so a non-UTF-8 byte anywhere in the file does not make the
                # whole removal fail (it used to leave our export in place and report
                # "failed"), and so the bytes we do not understand are written back
                # unchanged. The rewrite goes through the same atomic helper as the append.
                with open(rc_file, 'r', encoding='utf-8', errors='surrogateescape') as f:
                    lines = f.readlines()
                new_lines = [l for l in lines if not l.strip().startswith(export_prefix)]
                if len(new_lines) < len(lines):
                    if _rewrite_rc_file(rc_file, new_lines):
                        cleared = True
                        _warn_if_shadowing_and_empty(rc_file, new_lines)
                    else:
                        had_error = True
            except Exception as e:
                debug_print(f"Failed to update {rc_file}: {e}")
                had_error = True
        if cleared:
            return "cleared"
        return "failed" if had_error else "not_found"

    result = _run_as_user(username, _do)
    return result if result in ("cleared", "not_found", "failed") else "failed"


def _key_provenance(api_key: str) -> str:
    """The digest this installer records beside a key it wrote, to recognise it on the next push.

    A digest rather than the key: the field exists to answer "is the value in this file still
    the one we put there?", and storing a second copy of the secret to answer that would be
    gratuitous (the first copy is two lines above it in the same 0600 file).
    """
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


def write_unbound_config_for_user(username: str, home_dir, api_key: str,
                                  urls: Optional[dict] = None) -> bool:
    """Merge the key and the tenant URLs into one user's ~/.unbound/config.json.

    An rc export is invisible to an already-open shell and to a GUI-launched pi, so this is
    what makes the CURRENT session work -- which is also why a key this installer wrote here
    has to stay rotatable. Privilege-drops before any filesystem op.
    """
    home_dir = Path(home_dir)
    config_dir = home_dir / ".unbound"
    config_file = config_dir / "config.json"

    # A previous root-context run can leave these root-owned; repair (symlink-guarded)
    # before dropping, or the write below fails EACCES.
    _repair_user_ownership(username, home_dir, [config_dir, config_file])

    def _write():
        if platform.system().lower() == "windows":
            config_dir.mkdir(parents=True, exist_ok=True)
        else:
            config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                os.chmod(config_dir, 0o700)
            except OSError:
                pass
        config = {}
        if config_file.exists():
            try:
                with open(config_file, 'r', encoding='utf-8') as f:
                    config = json.loads(f.read())
            except json.JSONDecodeError:
                # Parsed as nothing, so there is nothing in it left to lose.
                config = {}
            except OSError as e:
                # A file we could not READ is a file we know nothing about. Publishing a fresh
                # object over it would drop this user's email, org and the device token six tools
                # authenticate with -- and would hand them the device key in its place, which
                # is the exact clobber the ownership check above exists to prevent. Same rule
                # as append_to_file: refuse rather than rewrite what we could not read.
                debug_print(f"Refusing to rewrite {config_file}, which could not be read: {e}")
                return False
        if not isinstance(config, dict):
            config = {}
        # DELIBERATE DIVERGENCE from augment/hooks/mdm/setup.py, which assigns
        # config['device_token'] unconditionally. This file is the shared identity store for
        # unbound-cli and five other tools (Cursor, Claude Code, Codex, Copilot, Augment):
        # on a device where the user has run `unbound login`, overwriting device_token would
        # silently repoint ALL of them at this device key.
        #
        # But a blanket "never overwrite" was the other half of the bug. The value this
        # installer wrote on the FIRST push is also an existing value, so once the org
        # revoked that key a later push updated only the rc exports and left the dead key in
        # config.json -- and config.json is precisely the tier a GUI-launched pi, or any
        # already-open shell, reads. The extension authenticated with a revoked key and
        # failed open, after a redeployment that reported success.
        #
        # So ownership is tracked instead of guessed: the value is replaced when it is
        # absent, when it is already the key we are about to write, or when its digest
        # matches the one we recorded the last time we wrote it. Anything else is the user's
        # own credential and is kept.
        existing = config.get("device_token")
        existing = existing.strip() if isinstance(existing, str) else ""
        if (not existing or existing == api_key
                or config.get(MDM_KEY_PROVENANCE_FIELD) == _key_provenance(existing)):
            config["device_token"] = api_key
            config[MDM_KEY_PROVENANCE_FIELD] = _key_provenance(api_key)
        # No hook or CLI reads api_key any more, so a leftover one is dropped whoever wrote it.
        config.pop("api_key", None)
        if urls:
            # URLs are tenant configuration, not identity, so they DO update unconditionally.
            config.update({k: v for k, v in urls.items() if v})
        # Atomic, and still refusing a symlink: an interrupt during a truncating write would
        # leave this shared identity file empty, logging the user out of all six tools.
        if not _atomic_write_text(config_file, json.dumps(config, indent=2), 0o600):
            return False
        try:
            os.chmod(config_file, 0o600)
        except OSError:
            pass
        return True

    if _run_as_user(username, _write) is True:
        return True
    debug_print(f"Could not write the unbound config for {username}")
    return False


# --- the device report -------------------------------------------------------------------


# --- Removal record: who removed this tool, told to the backend before a clear deletes anything ---------

# Where an MDM clear leaves its receipt for the next managed setup run. Root-only, so a user can't forge one.
REMOVAL_DIRS = {"darwin": "/Library/Application Support/Unbound/removals",
                "linux": "/var/lib/unbound/removals",
                "windows": "%ProgramData%\\Unbound\\removals"}
REMOVALS_DIR = None  # tests point this at a sandbox; None is this OS's entry above
REMOVAL_EVENT_SECONDS = 5
REMOVAL_USER_SECONDS = 5  # a home's config read runs as its user, who can pause it
REMOVAL_CLAIM_MAX_AGE_SECONDS = 24 * 3600  # a claim older than this is a crashed run's
REMOVAL_MAX_BYTES = 64 * 1024
REMOVAL_DEFAULT_BACKEND = "https://backend.getunbound.ai"
# SYSTEM and Administrators: the only owners a Windows receipt is trusted from.
REMOVAL_WINDOWS_OWNERS = ("S-1-5-18", "S-1-5-32-544")
# Set once an event gets no answer, so the rest of the run (every tool's module in unbound-hook clear) skips it.
REMOVAL_OFFLINE_ENV = "UNBOUND_REMOVAL_OFFLINE"


def _removals_dir() -> Path:
    if REMOVALS_DIR is not None:
        return Path(REMOVALS_DIR)
    system = platform.system().lower()
    return Path(os.path.expandvars(REMOVAL_DIRS.get(system, REMOVAL_DIRS["linux"])))


def _removal_is_windows() -> bool:
    return platform.system().lower() == "windows"


def _running_as_windows_system() -> bool:
    try:
        result = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"],
                                capture_output=True, text=True, timeout=10)
    except Exception:
        return False
    return result.returncode == 0 and '"S-1-5-18"' in result.stdout


def _stdin_is_a_terminal() -> bool:
    try:
        return bool(sys.stdin is not None and sys.stdin.isatty())
    except (AttributeError, ValueError, OSError):
        return False


def _removal_initiated_by(argv) -> str:
    """mdm only for an unattended root run that asks for it: sudo or a terminal means a person ran it."""
    argv = [str(a) for a in (argv or [])]
    asked = any(a == "--initiated-by" and argv[i + 1:i + 2] == ["mdm"] for i, a in enumerate(argv))
    if not asked or os.environ.get("SUDO_USER") or _stdin_is_a_terminal():
        return "user"
    if _removal_is_windows():
        return "mdm" if _running_as_windows_system() else "user"
    return "mdm" if os.geteuid() == 0 else "user"


def _console_user() -> Optional[str]:
    if platform.system().lower() != "darwin" or pwd is None:
        return None
    try:
        uid = os.stat("/dev/console").st_uid
        return pwd.getpwuid(uid).pw_name if uid != 0 else None
    except (OSError, KeyError):
        return None


def _removal_local_user() -> str:
    user = os.environ.get("SUDO_USER") or _console_user()
    if not user:
        try:
            user = getpass.getuser()
        except Exception:
            user = ""
    return user[:100]


def _removal_id() -> str:
    try:
        return str(uuid.UUID(os.environ.get("UNBOUND_REMOVAL_ID", "")))
    except ValueError:
        return str(uuid.uuid4())


def removal_context(tool_type: str, argv) -> dict:
    """The body of the uninstall event and of the receipt: who removed tool_type from this device, and how."""
    source = os.environ.get("UNBOUND_CLEAR_SOURCE")
    if source not in ("unbound_cli", "unbound_hook"):
        source = "setup_script"
    command = os.environ.get("UNBOUND_CLEAR_COMMAND") or (
        "unbound-hook clear" if source == "unbound_hook" else "setup.py --clear")
    return {
        "tool_type": tool_type,
        "serial_number": get_device_identifier(),
        "managed": True,
        "initiated_by": _removal_initiated_by(argv),
        "source": source,
        "command": command[:200],
        "local_user": _removal_local_user(),
        "removal_id": _removal_id(),
        "cleared_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def _removal_home_config(home):
    """Runs as the home's user: (device key, base_url) from ~/.unbound/config.json, or None."""
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(str(Path(home) / ".unbound" / "config.json"), flags), "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return None
            config = json.loads(f.read(REMOVAL_MAX_BYTES).decode("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(config, dict):
        return None
    key = config.get("device_token")
    base_url = config.get("base_url")
    if not isinstance(key, str) or not key or "\n" in key or "\r" in key:
        return None
    return key, base_url if isinstance(base_url, str) else None


def _removal_post(url: str, body: dict, api_key: str) -> int:
    """POST body; the HTTP status, 0 when none came back. Never raises. The key goes in a 0600
    header file, since any local user can read a process's arguments."""
    header_file = None
    try:
        data = json.dumps(body).encode("utf-8")
        answer, seconds = _nscurl_first(url, "POST", {"Content-Type": "application/json", "X-API-KEY": api_key}, data,
                                        REMOVAL_EVENT_SECONDS)
        if answer:
            return answer[0]
        fd, header_file = tempfile.mkstemp(prefix=".unbound-removal.")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(f"Content-Type: application/json\nX-API-KEY: {api_key}\n")
        host = url.split("://", 1)[-1].split("/", 1)[0].rsplit("@", 1)[-1].split(":", 1)[0]
        proto = "=http,https" if host in ("localhost", "127.0.0.1") else "=https"  # the key is in the header
        cmd = ["curl", "-q", "-sS", "--proto", proto, "-m", str(seconds),
               "-X", "POST", "-w", "\n%{http_code}", "-H", f"@{header_file}", "--data-binary", "@-", "--", url]
        result = subprocess.run(cmd, input=data, capture_output=True, timeout=seconds + 3)
        return int((result.stdout or b"").rpartition(b"\n")[2].strip() or 0)
    except Exception:
        return 0
    finally:
        if header_file:
            try:
                os.unlink(header_file)
            except OSError:
                pass


def take_mdm_key() -> Tuple[Optional[str], Optional[str]]:
    """(the MDM admin key, its backend) a wrapper handed this run in env, taken out of env before anything forks
    or runs. Only the admin sets these; a home's config.json is its user's, so the key never goes where it says."""
    key = os.environ.pop("UNBOUND_MDM_KEY", None) or None
    backend = os.environ.pop("UNBOUND_MDM_BACKEND_URL", None) or None
    return key, normalize_url(backend) if backend else None


def _removal_url(base_url: Optional[str]) -> str:
    backend = os.environ.get("UNBOUND_BACKEND_URL") or base_url or REMOVAL_DEFAULT_BACKEND
    return backend.rstrip("/") + "/api/v1/setup/removed/"


def _removal_home_keys() -> list:
    """(username, device key, base_url) for each distinct device key the homes' config.json hold."""
    found, seen = [], set()
    for username, home_dir in get_all_user_homes():
        config = (_run_as_user(username, _removal_home_config, Path(home_dir), _timeout=REMOVAL_USER_SECONDS)
                  if home_dir is not None else None)
        if config and config[0] not in seen:
            seen.add(config[0])
            found.append((username, config[0], config[1]))
    return found


def _post_removal(url: str, context: dict, key: str, who: str) -> int:
    """One uninstall event; no answer marks the backend down for the rest of the run."""
    code = _removal_post(url, context, key)
    print(f"[removal] {context['tool_type']} uninstall event {who}: HTTP {code or 'no answer'}")
    if not code:
        os.environ[REMOVAL_OFFLINE_ENV] = "1"
    return code


def _post_mdm_removal(body: dict, mdm_key: str, backend: Optional[str], who: str) -> int:
    """The admin key goes only to the admin's own backend, and only over https: a local listener is the attack.
    -1 when it is refused, which callers treat as an answer that is not a 2xx."""
    url = (backend or REMOVAL_DEFAULT_BACKEND).rstrip("/") + "/api/v1/setup/removed/"
    if not url.lower().startswith("https://"):
        print(f"[removal] {body.get('tool_type')} uninstall event {who} refused: {url} is not https")
        return -1
    return _post_removal(url, body, mdm_key, who)


def send_removal_events(context: dict, mdm_key: Optional[str] = None, mdm_backend: Optional[str] = None) -> int:
    """POST the removal. When the MDM itself removed it and handed over its admin key, once with that key, the
    only one the backend takes as an admin removal. Otherwise, or when that is refused, once per distinct device
    key the homes hold. Returns how many went out. Once one gets no answer the backend is taken as down for
    the run: the receipt still reports the removal."""
    if os.environ.get(REMOVAL_OFFLINE_ENV) == "1":
        print(f"[removal] {context['tool_type']} uninstall event skipped: the backend did not answer earlier")
        return 0
    homes = _removal_home_keys()
    sent = 0
    if mdm_key and context["initiated_by"] == "mdm":
        code = _post_mdm_removal(context, mdm_key, mdm_backend, "with the MDM key")
        sent += 1
        if not code or 200 <= code < 300:
            return sent
    for username, key, base_url in homes:
        sent += 1
        if not _post_removal(_removal_url(base_url), context, key, f"for {username}"):
            break
    return sent


def _removal_reparse_point(path: Path) -> bool:
    """A Windows junction or link, which a user who made the folder in ProgramData could point anywhere."""
    try:
        attributes = getattr(os.lstat(path), "st_file_attributes", 0)
    except FileNotFoundError:
        return False
    return bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _refuse_windows_links(directory: Path) -> None:
    for path in (directory.parent, directory):
        if _removal_reparse_point(path):
            raise OSError(f"{path} is a link")


def _lock_windows_removals_dir(directory: Path) -> None:
    """Only SYSTEM and Administrators may write here; users may read. The reset drops any ACE a user added
    to a folder they made beforehand; /L acts on a link itself, never on where it points."""
    for args in (["/reset"], ["/inheritance:r", "/grant:r", "*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F",
                  "*S-1-5-32-545:(OI)(CI)RX"], ["/setowner", "*S-1-5-32-544"]):
        subprocess.run(["icacls", str(directory), *args, "/L"], capture_output=True, timeout=30, check=True)


def write_removal_receipt(context: dict) -> Path:
    """<removals dir>/<tool_type>.json, root-owned 0644 in a 0755 dir. Raises when it can't be written."""
    directory = _removals_dir()
    windows = _removal_is_windows()
    if windows:
        _refuse_windows_links(directory)
        # A user who made the parent could swap a locked folder for a junction before the write below.
        if os.path.isdir(directory.parent) and _windows_owner_sid(directory.parent) not in REMOVAL_WINDOWS_OWNERS:
            raise OSError(f"{directory.parent} is not owned by SYSTEM or Administrators")
    directory.mkdir(mode=0o755, parents=True, exist_ok=True)
    if windows:
        _refuse_windows_links(directory)
        _lock_windows_removals_dir(directory)
        if not _windows_removals_dir_trusted(directory):
            raise OSError(f"{directory} failed its check after locking")
    else:
        if not stat.S_ISDIR(os.lstat(directory).st_mode):
            raise OSError(f"{directory} is not a directory")
        os.chmod(directory, 0o755)
    fd, tmp = tempfile.mkstemp(dir=str(directory), prefix=".receipt.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(context, f)
        os.chmod(tmp, 0o644)
        path = directory / f"{context['tool_type']}.json"
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def record_removal(tool_type: str, argv, mdm_key: Optional[str] = None, mdm_backend: Optional[str] = None) -> None:
    """Before a clear deletes anything: the uninstall event, then the receipt. Never raises, never fails the clear.
    mdm_key and mdm_backend are the MDM admin key and its backend the wrapper handed over, if any."""
    try:
        context = removal_context(tool_type, argv)
    except Exception as e:
        print(f"[removal] {tool_type}: not recorded: {e}")
        return
    try:
        send_removal_events(context, mdm_key, mdm_backend)
    except Exception as e:
        print(f"[removal] {tool_type}: uninstall event not sent: {e}")
    try:
        print(f"[removal] receipt written to {write_removal_receipt(context)}")
    except Exception as e:
        print(f"[removal] {tool_type}: receipt not written: {e}")


def _windows_owner_sid(path: Path) -> Optional[str]:
    quoted = str(path).replace("'", "''")
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             f"(Get-Acl -LiteralPath '{quoted}').GetOwner([System.Security.Principal.SecurityIdentifier]).Value"],
            capture_output=True, text=True, timeout=30)
    except Exception:
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _receipt_is_trusted(path: Path, info) -> bool:
    """Only an admin could have written it: a plain file owned by root (Windows: SYSTEM or Administrators)
    that nobody else can write, in a folder nobody else can write."""
    if not stat.S_ISREG(info.st_mode):
        return False
    if _removal_is_windows():
        return (not _removal_reparse_point(path) and not _removal_reparse_point(path.parent)
                and _windows_owner_sid(path) in REMOVAL_WINDOWS_OWNERS)
    folder = os.lstat(path.parent)
    return (info.st_uid in (0, os.geteuid()) and not info.st_mode & 0o022 and info.st_nlink == 1
            and stat.S_ISDIR(folder.st_mode) and folder.st_uid in (0, os.geteuid())
            and not folder.st_mode & 0o022)


def _return_stale_claims(directory: Path, tool_type: str) -> None:
    """A claim a killed run left behind goes back as <tool_type>.json after a day, unless a newer receipt is there;
    a younger one may belong to a run in flight."""
    prefix = f"{tool_type}.json.sending-"
    try:
        names = os.listdir(directory)
    except OSError:
        return
    for name in names:
        try:
            claimed_at = int(name[len(prefix):].split("-", 1)[0]) if name.startswith(prefix) else None
        except ValueError:
            continue
        if claimed_at is not None and time.time() - claimed_at > REMOVAL_CLAIM_MAX_AGE_SECONDS:
            _return_claim(directory / name, tool_type)


def _windows_removals_dir_trusted(directory: Path) -> bool:
    """SYSTEM renames and deletes in this folder, so on Windows it must not be a link, nor sit under one, and
    only SYSTEM or Administrators may own it and its parent: a standard user can make folders in ProgramData."""
    if not os.path.isdir(directory):
        return False
    try:
        _refuse_windows_links(directory)
    except OSError as e:
        print(f"[removal] receipts not read: {e}")
        return False
    for path in (directory, directory.parent):
        if _windows_owner_sid(path) not in REMOVAL_WINDOWS_OWNERS:
            print(f"[removal] receipts not read: {path} is not owned by SYSTEM or Administrators")
            return False
    return True


def _claim_receipt(tool_type: str) -> Optional[Path]:
    """Rename <tool_type>.json to a name only this run uses, before reading it. A clear during the report then
    writes a fresh <tool_type>.json, which nothing here touches. None when there is no receipt."""
    directory = _removals_dir()
    if _removal_is_windows() and not _windows_removals_dir_trusted(directory):
        return None
    _return_stale_claims(directory, tool_type)
    claim = directory / f"{tool_type}.json.sending-{int(time.time())}-{os.getpid()}-{uuid.uuid4().hex}"
    try:
        os.rename(directory / f"{tool_type}.json", claim)
    except FileNotFoundError:
        return None
    return claim


def _return_claim(claim: Path, tool_type: str) -> None:
    """Put an unsent claim back as <tool_type>.json, unless a clear has written a newer one, which supersedes it.
    Both moves refuse an existing target, so a newer receipt is never overwritten."""
    path = claim.parent / f"{tool_type}.json"
    try:
        if _removal_is_windows():
            os.rename(claim, path)
        else:
            os.link(claim, path, follow_symlinks=False)
            os.unlink(claim)
        return
    except FileExistsError:
        pass
    except (OSError, NotImplementedError) as e:
        print(f"[removal] {claim} not put back: {e}")
        return
    try:
        os.unlink(claim)
        print(f"[removal] {path} is newer; dropped {claim.name}")
    except OSError:
        pass


def read_removal_receipt(tool_type: str) -> Optional[Tuple[Path, dict]]:
    """(claimed path, receipt) for the receipt an earlier MDM clear left for tool_type, or None when there is
    none to trust. A receipt that is there but untrusted is put back as it was."""
    claim = _claim_receipt(tool_type)
    if claim is None:
        return None
    receipt = None
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(str(claim), flags), "rb") as f:
            if _receipt_is_trusted(claim, os.fstat(f.fileno())):
                receipt = json.loads(f.read(REMOVAL_MAX_BYTES).decode("utf-8"))
            else:
                print(f"[removal] ignored the {tool_type} receipt: not written by an admin")
    except (OSError, ValueError) as e:
        print(f"[removal] ignored the {tool_type} receipt: {e}")
    if receipt is not None and (not isinstance(receipt, dict) or receipt.get("tool_type") != tool_type):
        print(f"[removal] ignored the {tool_type} receipt: not a {tool_type} receipt")
        receipt = None
    if receipt is None:
        _return_claim(claim, tool_type)
        return None
    return claim, receipt


def report_with_removal_receipt(tool_type: str, notify, mdm_key: Optional[str] = None,
                                backend_url: Optional[str] = None):
    """notify(**extra) sends this run's setup/complete and returns True on a 2xx. A receipt an earlier MDM
    clear left goes along as extra removal=..., and is deleted only once the backend has taken it. An admin
    removal's receipt is first sent again with mdm_key, the run's admin key, since setup/complete carries a
    device key, which the backend never takes as an admin removal."""
    try:
        found = read_removal_receipt(tool_type)
    except Exception as e:
        print(f"[removal] {tool_type}: receipt not read: {e}")
        found = None
    if found and mdm_key and found[1].get("initiated_by") == "mdm":
        code = _post_mdm_removal(found[1], mdm_key, backend_url, "sent again with the MDM key")
        if code == -1 or 400 <= code < 500:
            why = (f"{backend_url} is not https" if code == -1
                   else f"the backend refused the MDM key (HTTP {code})")
            print(f"[removal] the {tool_type} removal can't show as Removed by Admin: {why}")
        if not code or not 200 <= code < 300:
            # setup/complete's device key would read it as a user removal: keep it for a run that gets through.
            print(f"[removal] the {tool_type} admin receipt waits for the next run")
            _return_claim(found[0], tool_type)
            found = None
    result = None
    try:
        result = notify(**({"removal": found[1]} if found else {}))
    finally:
        if found and result is True:
            try:
                os.unlink(found[0])
                print(f"[removal] reported the {tool_type} receipt")
            except OSError as e:
                print(f"[removal] reported, but {found[0]} stays: {e}")
        elif found:
            _return_claim(found[0], tool_type)
    return result


def notify_setup_complete(api_key: str, tool_type: str, backend_url: str = DEFAULT_BACKEND_URL,
                          install_state: Optional[str] = None,
                          serial_number: Optional[str] = None,
                          hook_hash: Optional[str] = None,
                          install_mode: Optional[str] = None,
                          removal: Optional[dict] = None):
    """Tell the backend this tool is set up. Never fails the setup.

    POST /api/v1/setup/complete/ -- the same endpoint every other installer reports to, and
    the only one that carries a tool_type. (The device-level Jamf telemetry endpoint is a
    different thing entirely: it has no tool_type, it is posted by the fleet bootstrap's
    exit trap, and this installer must not post it.)

    The body is assembled BY PRESENCE and the signature is the one every other installer
    ships: tests/test_setup_contract.py calls this directly on every setup.py in the repo
    and asserts that a caller passing neither hook_hash nor install_mode sends the exact
    body it always sent. Returns True when the POST looked like it landed, else None.
    """
    try:
        url = f"{backend_url.rstrip('/')}/api/v1/setup/complete/"
        body = {"tool_type": tool_type}
        if install_state is not None:
            body["install_state"] = install_state
        if serial_number is not None:
            body["serial_number"] = serial_number
        if hook_hash is not None:
            body["hook_hash"] = hook_hash
        if install_mode is not None:
            body["install_mode"] = install_mode
        if removal is not None:
            body["removal"] = removal  # the receipt an earlier MDM clear left
        data = json.dumps(body)
        answer, seconds = _nscurl_first(url, "POST", {"X-API-KEY": api_key, "Content-Type": "application/json"},
                                        data.encode(), 10, once=True)
        if answer:
            return True if 200 <= answer[0] < 300 else None
        # X-API-KEY off-argv via a 0600 temp header file; body off-argv via stdin.
        result = curl_with_auth(
            [f"X-API-KEY: {api_key}"],
            ["-fsSL", "-X", "POST",
             "-H", "Content-Type: application/json",
             "--data-binary", "@-", url],
            input=data.encode(),
            timeout=seconds,
        )
        if result is None or getattr(result, "returncode", 1) != 0:
            debug_print("Setup completion notification did not land")
            return None
        debug_print("Setup completion notification sent")
        return True
    except Exception as e:
        debug_print(f"Could not notify backend: {e}")
        return None


# --- teardown ----------------------------------------------------------------------------


def _clear_path(path, label: str) -> str:
    """Remove one file we wrote. "cleared"/"not_found"/"failed", never raises."""
    path = Path(path)
    try:
        if not path.exists():
            return "not_found"
        path.unlink()
        return "cleared"
    except Exception as e:
        debug_print(f"Failed to clear {label}: {e}")
        return "failed"


def _clear_in_home(extdir: Path) -> List[str]:
    """Remove our two files from one extension dir. Runs with privileges dropped."""
    return [_clear_path(extdir / name, name) for name in INSTALLED_NAMES]


def clear_setup(argv=None, mdm_key=None, mdm_backend=None) -> bool:
    """Undo this installer across every home: our two files, and our export line.

    Never touches ~/.unbound/config.json -- its device_token is shared with five other tools, so
    removing it would log the user out of all of them. Before it removes anything it posts the
    uninstall event and leaves a receipt for the next setup run (record_removal).
    """
    print("=" * 60)
    print("Pi Coding Agent Extension - Clearing MDM Setup")
    print("=" * 60)

    if not check_admin_privileges():
        print("This script requires administrator/root privileges")
        print("   Please re-run with sudo.")
        return False

    # Before anything is deleted: who removed it, for the backend and the next setup run.
    record_removal("pi", sys.argv if argv is None else argv, mdm_key=mdm_key,
                   mdm_backend=mdm_backend)

    user_homes = get_all_user_homes()
    if platform.system().lower() == "windows" and not user_homes:
        # `reg delete HKLM\...` is machine-wide, so the env removal still has work to do
        # even when there are no profiles under the users directory.
        user_homes = [(None, None)]
    if not user_homes:
        print("No user home directories found; nothing to clear.")
        print("Clear Complete!")
        return True

    any_failed = False
    for username, home_dir in user_homes:
        if home_dir is not None:
            agent_dir = resolve_agent_dir(home_dir)
            if agent_dir is None:
                print(f"  {username}: skipped (no absolute home)")
                continue
            extdir = extension_dir(agent_dir)
            _repair_user_ownership(username, home_dir, [extdir, artifact_path(agent_dir),
                                                        sidecar_path(agent_dir)])
            statuses = _run_as_user(username, _clear_in_home, extdir)
            if statuses is None:
                any_failed = True
                statuses = ["failed"] * len(INSTALLED_NAMES)
            elif "failed" in statuses:
                any_failed = True
            files = ", ".join(f"{n}: {s}" for n, s in zip(INSTALLED_NAMES, statuses))
        else:
            files = "n/a"
        env_status = remove_env_var_from_user(username, home_dir, ENV_API_KEY_PI)
        if env_status == "failed":
            any_failed = True
        print(f"  {username}: {files}; {ENV_API_KEY_PI}: {env_status}")

    print("\nThe extension directories, and every other file in them, were left in place.")
    print("~/.unbound/config.json was NOT touched: its device_token is shared with the other")
    print("Unbound tools on this device.")
    print("=" * 60)
    print("Clear Complete!")
    print("=" * 60)
    return not any_failed


# --- arguments and main ------------------------------------------------------------------


def _flag_value(argv, flag: str) -> Optional[str]:
    """The token after `flag`, or None -- including when `flag` is the last token."""
    for i, arg in enumerate(argv):
        if arg == flag and i + 1 < len(argv):
            return argv[i + 1]
    return None


def parse_args(argv) -> dict:
    """The flags the MDM bootstrap passes, plus --clear and --debug."""
    backend = _flag_value(argv, "--backend-url")
    gateway = _flag_value(argv, "--gateway-url")
    frontend = _flag_value(argv, "--frontend-url")
    return {
        "api_key": _flag_value(argv, "--api-key"),
        "app_name": _flag_value(argv, "--app_name"),
        "backend_url": normalize_url(backend) if backend else DEFAULT_BACKEND_URL,
        "gateway_url": normalize_url(gateway) if gateway else DEFAULT_GATEWAY_URL,
        "frontend_url": normalize_url(frontend) if frontend else None,
        "clear": "--clear" in argv,
        "debug": "--debug" in argv,
    }


def _print_summary(rows) -> None:
    """One table, one line per account, so an MDM log says exactly who got what."""
    print("\n" + "=" * 60)
    print("Per-user result")
    print("-" * 60)
    width = max([len(r[0] or "?") for r in rows] + [4])
    for username, extension, key in rows:
        print(f"  {(username or '?').ljust(width)}  extension: {extension}; key: {key}")
    print("=" * 60)


def main() -> bool:
    _stdout_never_raises()
    mdm_key, mdm_backend = take_mdm_key()  # before anything forks or runs: no child may inherit them
    global DEBUG

    args = parse_args(sys.argv)
    # MDM deployments always run with debug logging enabled -- administrators need full
    # diagnostic output for troubleshooting across managed devices they cannot log into.
    DEBUG = True

    # --clear is answered first: it needs no admin key, only each home's device key for the uninstall event.
    if args["clear"]:
        return clear_setup(mdm_key=mdm_key, mdm_backend=mdm_backend)

    print("=" * 60)
    print("Pi Coding Agent Extension - MDM Setup")
    print("=" * 60)

    if not check_admin_privileges():
        print("This script requires administrator/root privileges")
        print("   Please re-run with sudo. No user home was touched.")
        return False

    if not args["api_key"]:
        print("\nMissing required argument: --api-key <admin api key>")
        print("Usage: sudo python3 setup.py --api-key <api_key> [--backend-url <url>]")
        print("            [--gateway-url <url>] [--frontend-url <url>] [--app_name <name>] [--debug]")
        print("   Or: sudo python3 setup.py --clear [--debug]")
        return False

    print("\nGetting the device identifier...")
    device_id = get_device_identifier()
    if not device_id:
        print("❌ Failed to get the device identifier; the report would not be attributable.")
        return False
    debug_print(f"Device identifier: {device_id}")

    user_homes = get_all_user_homes()
    if not user_homes:
        print("❌ No user home directories found; nothing to install.")
        return False
    print(f"Found {len(user_homes)} user(s): {', '.join(n for n, _ in user_homes)}")

    # Read the device's state BEFORE anything is written, or every run reports 'fresh'.
    install_state = detect_install_state(user_homes)

    print("\nFetching the pi application key...")
    # Once per device, not once per home: the endpoint is keyed on (app_name,
    # serial_number) and carries no user, so a per-user fetch would return the identical
    # key while multiplying a fleet-wide push by the number of accounts on the machine.
    api_key = fetch_api_key_from_mdm(args["backend_url"], args["app_name"],
                                     args["api_key"], device_id)
    if not api_key:
        print("❌ Could not obtain the pi application key; refusing to install a keyless")
        print("   extension, which would be inert and would look installed.")
        return False

    print("\nFetching the extension...")
    fetched = fetch_artifact()
    if fetched is None:
        return False
    payload, digest = fetched

    urls = {"base_url": args["backend_url"], "gateway_url": args["gateway_url"],
            "frontend_url": args["frontend_url"]}

    rows = []
    installed_any = False
    covered_any = False
    for username, home_dir in user_homes:
        print(f"\n--- {username} ---")
        extension_status = install_for_user(username, home_dir, payload, digest)
        extension_ok = extension_status in ("installed", "persisted")
        if extension_ok:
            installed_any = True
        env_ok, _ = set_env_var_for_user(username, home_dir, ENV_API_KEY_PI, api_key)
        config_ok = write_unbound_config_for_user(username, home_dir, api_key, urls=urls)
        # An installed extension with no key is inert (config.ts resolves no key from an
        # absent env var and an absent config), so coverage needs BOTH halves. Either key
        # location is enough on its own: the rc export serves new shells, config.json serves
        # the current one and GUI launches.
        if extension_ok and (env_ok or config_ok):
            covered_any = True
        if env_ok and config_ok:
            key_status = "rc + config.json"
        elif env_ok:
            key_status = "rc only (config.json failed)"
        elif config_ok:
            key_status = "config.json only (rc failed)"
        else:
            key_status = "failed"
        print(f"  {username}: {extension_status}; key: {key_status}")
        rows.append((username, extension_status, key_status))

    _print_summary(rows)

    # Exactly one report per device run, after the loop, with the state read before it. A
    # run where every home failed still reports -- the backend's view of the fleet would
    # otherwise silently omit the devices that need attention most.
    try:
        reported = report_with_removal_receipt("pi", lambda **removal: notify_setup_complete(
            api_key, "pi", backend_url=args["backend_url"], install_state=install_state,
            serial_number=device_id, hook_hash=digest, install_mode="mdm", **removal,
        ), mdm_key=args["api_key"], backend_url=args["backend_url"])
    except Exception as e:
        # notify_setup_complete swallows internally, so this is belt-and-braces -- but the
        # rule is absolute: nothing about reporting may change whether the install succeeded,
        # because the extension is on disk and enforcing either way.
        debug_print(f"The report raised out of notify_setup_complete: {e}")
        reported = None
    if reported is not True:
        print("⚠️  Could not report this install to the backend. Install-state reporting is")
        print("   best-effort and does not change the outcome above.")

    if not installed_any:
        print("❌ The extension reached no user on this device. See the table above.")
        return False

    # Installed is not configured. An account whose rc files AND config.json both failed has
    # an extension that loads, reads no key and enforces nothing -- and exiting zero there
    # told the MDM everything was fine, so nothing was ever remediated. The extension stays
    # on disk (removing it would be worse), but the run is a failure.
    if not covered_any:
        print("❌ The extension is installed, but no account has a key it can read: every")
        print(f"   {ENV_API_KEY_PI} export and every config.json write failed. The extension")
        print("   loads and enforces nothing. See the key column above, fix the permissions")
        print("   on those files, and re-run this push.")
        return False

    print("=" * 60)
    print("✅ Setup complete")
    print("   Each user picks the extension up the next time they start pi.")
    print("   Reminder: pi has no managed config, so --no-extensions or a redirected")
    print("   PI_CODING_AGENT_DIR bypasses it. See pi/mdm/README.md.")
    print("=" * 60)
    return True


if __name__ == "__main__":
    try:
        ok = main()
    except KeyboardInterrupt:
        print("\n\n⚠️  Setup cancelled.")
        sys.exit(1)
    except Exception as e:
        print(f"\n❌ Error: {e}")
        sys.exit(1)
    sys.exit(0 if ok else 1)
