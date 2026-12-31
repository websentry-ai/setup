#!/usr/bin/env python3

import os
import signal
import select
import random
import stat
import shutil
import sys
import time
import platform
import re
import subprocess
import hashlib
import inspect
import getpass
import uuid
import json
import plistlib
import types
import sqlite3
from datetime import datetime, timedelta, timezone
import tempfile
import urllib.parse
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Tuple, List, Optional, Dict
try:
    import pwd
except ImportError:
    pwd = None

DEBUG = False
SCRIPT_URL = "https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main/copilot/hooks/unbound.py"
DEFAULT_GATEWAY_URL = "https://api.getunbound.ai"
MDM_RETRY_JITTER_SECONDS = 30  # spreads a fleet-wide MDM push so retries do not re-synchronise

BACKFILL_CHUNK_BYTES = 14 * 1024 * 1024
BACKFILL_TOOL_TYPE = "copilot"
BACKFILL_MAX_FILE_BYTES = 50 * 1024 * 1024
BACKFILL_MAX_LINES_PER_FILE = 50000
BACKFILL_MAX_SESSIONS_PER_RUN = 5000
BACKFILL_MAX_AGE_DAYS = 30
BACKFILL_STATE_FILE = '.unbound_last_backfill'
# An S3 PUT is given up on only after this long below this speed, then re-sent on a fresh link.
BACKFILL_PUT_STALL_SECONDS = 60
BACKFILL_PUT_STALL_BYTES_PER_SECOND = 1024
BACKFILL_PUT_ATTEMPTS = 3
BACKFILL_PUT_MAX_SECONDS = 300  # one chunk's PUT attempts share this, so retries cannot stack past a watchdog
BACKFILL_PUT_MIN_SECONDS = 45  # with less than this left of it, no further attempt starts
# Run as a script (onboard's 720s per-tool watchdog), the backfill stops itself here; the packaged binary sets no stop.
_SCRIPT_START = time.time()
BACKFILL_SOFT_STOP_SECONDS = 600
SWEEP_ONLY_SOFT_STOP_SECONDS = 480  # without --backfill onboard's watchdog is 600s, not 720s
BACKFILL_FROM_S3_RESERVE_SECONDS = 40
# What a re-walk needs before its first chunk: the config request's retries (about 66s) and the walk itself.
BACKFILL_START_MARGIN_SECONDS = 120
_backfill_stop_at: Optional[float] = None
# Both sides key a turn on the transcript's own id now, so a re-walk lands on the rows
# the hook already wrote.
BACKFILL_ENABLED = True

# Separate from BACKFILL_ENABLED: Visual Studio has no live hook and so no rows to duplicate.
VS_SWEEP_ENABLED = True
VS_STATE_FILE = '.unbound_last_vs_sweep'
# How far a first sweep reaches without --backfill.
VS_FIRST_RUN_DAYS = 1


def normalize_url(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return value
    if not (value.startswith("http://") or value.startswith("https://")):
        value = f"https://{value}"
    return value.rstrip("/")


def debug_print(message: str) -> None:
    if DEBUG:
        print(f"[DEBUG] {message}")


def _become_user(info) -> None:
    """Drop to the user with their own groups, as Copilot runs: a file shared through
    a group must read the same here as it does to Copilot."""
    try:
        os.initgroups(info.pw_name, info.pw_gid)
    except OSError:
        os.setgroups([])
    os.setgid(info.pw_gid)
    os.setuid(info.pw_uid)


# A limit for every privilege-dropped call, set by a caller that must not be held by
# a user pausing one (the binary's setup); None (a backfill's case) waits as long as it takes.
_RUN_AS_USER_TIMEOUT = None


def _run_as_user(username, fn, *args, _timeout=None, **kwargs):
    """Fork and execute fn(*args, **kwargs) as the unprivileged user `username`.
    Returns whatever fn returns on success, or None on failure.

    Security-critical primitive: any MDM op that writes inside a user's
    home dir must go through this. Running file ops as root against
    attacker-controlled paths invites symlink-following privilege
    escalation (e.g. `ln -s /Library/LaunchDaemons ~/.unbound` redirecting
    a root chmod/chown). After privilege drop, symlinks targeting
    root-only paths fail naturally with EACCES.

    On Windows (no fork, single-user MDM context, not vulnerable to this
    class), executes fn directly.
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

    r_fd, w_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(r_fd)
        try:
            _become_user(info)
            # setuid alone leaves $HOME pointing at root, so a Path.home() /
            # expanduser('~') inside fn would resolve to root's home, not the
            # user's. Callers pass explicit home_dir today; this hardens against
            # a future slip and keeps the env consistent with the dropped uid.
            os.environ['HOME'] = info.pw_dir
            result = fn(*args, **kwargs)
            import pickle
            os.write(w_fd, pickle.dumps(result, protocol=pickle.HIGHEST_PROTOCOL))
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
        # A list, not bytes +=: bytes concatenation copies the whole buffer per chunk,
        # so a multi-GB pickle made this read quadratic and pinned a core past the timeout.
        chunks = []
        # The child runs as the user, who can pause it: a caller can bound the wait
        # (a backfill can't be bounded; a quick check can).
        limit = _RUN_AS_USER_TIMEOUT if _timeout is None else _timeout
        deadline = None if limit is None else time.monotonic() + limit
        while True:
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and (remaining <= 0 or not select.select([r_fd], [], [], remaining)[0]):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
                break
            try:
                chunk = os.read(r_fd, 1 << 20)
            except OSError:
                break
            if not chunk:
                break
            chunks.append(chunk)
        os.close(r_fd)
        data = b''.join(chunks)
        del chunks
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
        try:
            import pickle
            return pickle.loads(data) if data else None
        except Exception:
            return None


def check_admin_privileges() -> bool:
    try:
        system = platform.system().lower()
        if system in ["darwin", "linux"]:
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
    system = platform.system().lower()
    try:
        if system == "darwin":
            # ioreg's IOPlatformSerialNumber key is locale-stable; system_profiler's
            # "Serial Number" label is localized and fails on non-English macOS.
            result = subprocess.run(
                ["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                capture_output=True,
                text=True,
                timeout=10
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

        elif system == "linux":
            try:
                result = subprocess.run(
                    ["dmidecode", "-s", "system-serial-number"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    stderr=subprocess.DEVNULL
                )
                if result.returncode == 0:
                    device_id = result.stdout.strip()
                    if device_id:
                        return device_id
            except Exception:
                debug_print("dmidecode failed, trying machine-id")

            for machine_id_path in ['/etc/machine-id', '/var/lib/dbus/machine-id']:
                try:
                    with open(machine_id_path, 'r', encoding='utf-8') as f:
                        device_id = f.read().strip()
                        if device_id:
                            return device_id
                except Exception:
                    continue

            try:
                result = subprocess.run(
                    ["hostname"],
                    capture_output=True,
                    text=True,
                    timeout=10
                )
                if result.returncode == 0:
                    hostname = result.stdout.strip()
                    if hostname:
                        return hostname
            except Exception:
                pass

            return None

        elif system == "windows":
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
    user_homes = []
    system = platform.system().lower()

    try:
        if system == "darwin":
            for user in pwd.getpwall():
                uid = user.pw_uid
                username = user.pw_name
                home_dir = Path(user.pw_dir)

                if uid >= 500 and home_dir.exists() and home_dir.is_dir():
                    if str(home_dir).startswith('/Users/') and username not in ['Shared', 'Guest']:
                        user_homes.append((username, home_dir))
                        debug_print(f"Found user: {username} -> {home_dir}")

        elif system == "linux":
            for user in pwd.getpwall():
                uid = user.pw_uid
                username = user.pw_name
                home_dir = Path(user.pw_dir)

                if uid >= 1000 and home_dir.exists() and home_dir.is_dir():
                    if str(home_dir).startswith('/home/'):
                        user_homes.append((username, home_dir))
                        debug_print(f"Found user: {username} -> {home_dir}")

        elif system == "windows":
            system_drive = os.environ.get("SystemDrive", "C:")
            users_dir = Path(system_drive + r"\Users")
            if users_dir.exists():
                try:
                    for user_dir in users_dir.iterdir():
                        if user_dir.is_dir() and user_dir.name not in ['Public', 'Default User', 'Administrator', 'All Users']:
                            user_homes.append((user_dir.name, user_dir))
                            debug_print(f"Found user: {user_dir.name} -> {user_dir}")
                except Exception as e:
                    debug_print(f"Error scanning Windows users directory: {e}")

        return user_homes
    except Exception as e:
        debug_print(f"Error enumerating users: {e}")
        return []


def append_to_file(file_path: Path, line: str, var_name: str = None) -> bool:
    try:
        file_path.parent.mkdir(parents=True, exist_ok=True)

        lines = []
        if file_path.exists():
            try:
                with open(file_path, "r", encoding="utf-8") as f:
                    lines = f.readlines()
            except Exception:
                lines = []

        if var_name:
            export_prefix = f"export {var_name}="
            lines = [l for l in lines if not l.strip().startswith(export_prefix)]

        normalized_line = line.rstrip()
        line_exists = any(l.rstrip() == normalized_line for l in lines)

        if not line_exists:
            lines.append(f"{line}\n")
            with open(file_path, "w", encoding="utf-8") as f:
                f.writelines(lines)
            return True
        elif var_name:
            with open(file_path, "w", encoding="utf-8") as f:
                f.writelines(lines)
            return True

        return True
    except Exception as e:
        print(f"Failed to modify {file_path}: {e}")
        return False


def check_env_var_exists(rc_file: Path, var_name: str, value: str) -> bool:
    if not rc_file.exists():
        return False
    try:
        with open(rc_file, 'r', encoding='utf-8') as f:
            lines = f.readlines()
        export_line = f'export {var_name}="{value}"'
        return any(l.rstrip() == export_line for l in lines)
    except Exception:
        return False


def set_env_var_for_user(username: str, home_dir: Path, var_name: str, value: str) -> Tuple[bool, bool]:
    """Set env var in user's shell rc files. Privilege-drops on Unix."""
    system = platform.system().lower()

    if system == "windows":
        debug_print(f"Writing to system registry (Windows)")
        try:
            subprocess.run(
                ["setx", var_name, value, "/M"],
                check=False, capture_output=True, timeout=10,
            )
            debug_print(f"Set {var_name} system-wide on Windows")
            return True, True
        except Exception as e:
            debug_print(f"Failed to set {var_name} on Windows: {e}")
            return False, False

    if system == "darwin":
        rc_files = [home_dir / ".zprofile", home_dir / ".bash_profile"]
    elif system == "linux":
        rc_files = [home_dir / ".zshrc", home_dir / ".bashrc"]
    else:
        return False, False

    debug_print(f"Writing to shell files: {[str(f) for f in rc_files]}")
    export_line = f'export {var_name}="{value}"'

    def _do():
        _success = False
        _changed = False
        for rc_file in rc_files:
            try:
                exists_already = check_env_var_exists(rc_file, var_name, value)
                if append_to_file(rc_file, export_line, var_name):
                    debug_print(f"Updated {rc_file}")
                    _success = True
                    if not exists_already:
                        _changed = True
            except Exception as e:
                debug_print(f"Failed to update {rc_file}: {e}")
        return _success, _changed

    _repair_user_ownership(username, rc_files)
    result = _run_as_user(username, _do)
    if result is None:
        debug_print(f"Could not set env var for {username}")
        return False, False
    return result


def set_env_var_system_wide(var_name: str, value: str) -> Tuple[bool, bool]:
    try:
        # On Windows, `setx /M` writes machine-wide in one call — no per-user iteration.
        if platform.system().lower() == "windows":
            return set_env_var_for_user(None, None, var_name, value)

        user_homes = get_all_user_homes()

        if not user_homes:
            print("No user home directories found")
            return False, False

        success_count = 0
        changed_count = 0

        for username, home_dir in user_homes:
            debug_print(f"Setting {var_name} for user: {username}")
            success, changed = set_env_var_for_user(username, home_dir, var_name, value)
            if success:
                success_count += 1
            if changed:
                changed_count += 1

        if success_count > 0:
            print(f"   Set for {success_count} user(s)")
            return True, changed_count > 0
        else:
            print("Failed to set environment variable for any users")
            return False, False

    except Exception as e:
        print(f"Failed to set system-wide environment variable: {e}")
        return False, False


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


def fetch_api_key_from_mdm(base_url: str, app_name: str, auth_api_key: str, device_id: str) -> Optional[str]:
    params = f"serial_number={device_id}&app_type=copilot"
    if app_name:
        params = f"app_name={app_name}&{params}"
    url = f"{base_url.rstrip('/')}/api/v1/automations/mdm/get_application_api_key/?{params}"

    debug_print(f"Fetching API key from: {url}")

    try:
        time.sleep(random.uniform(0, MDM_RETRY_JITTER_SECONDS))
        answer, _ = _nscurl_first(url, "GET", {"Authorization": f"Bearer {auth_api_key}"}, None, 30)
        result = subprocess.CompletedProcess(
            [], 0, f"{answer[1].decode('utf-8')}\n{answer[0]}") if answer else subprocess.run(
            ["curl", "-fsSL", "-w", "\n%{http_code}",
             "--max-time", "30", "--retry", "7", "--retry-max-time", "180", "--retry-connrefused",
             "-H", f"Authorization: Bearer {auth_api_key}", url],
            capture_output=True,
            text=True,
            timeout=300
        )

        output_lines = result.stdout.strip().split('\n')
        if len(output_lines) < 2:
            print("Invalid response from server")
            return None

        http_code = output_lines[-1]
        response_body = '\n'.join(output_lines[:-1])

        debug_print(f"HTTP status: {http_code}")
        debug_print(f"Response length: {len(response_body)}")

        if http_code != "200":
            print(f"API request failed with status {http_code}")
            return None

        try:
            data = json.loads(response_body)
            api_key = data.get("api_key")
            if not api_key:
                print("No api_key in response")
                return None
            user_email = data.get("email")
            first_name = data.get("first_name")
            last_name = data.get("last_name")
            print(f"User email: {user_email}")
            print(f"Name: {first_name} {last_name}")
            return api_key
        except json.JSONDecodeError:
            print("Invalid JSON response from server")
            return None

    except subprocess.TimeoutExpired:
        print("Request timed out")
        return None
    except Exception as e:
        debug_print(f"Request failed: {e}")
        print("Failed to fetch API key")
        return None


def remove_env_var_on_windows_machine(var_name: str) -> str:
    """Remove machine-wide (HKLM) env var on Windows.

    Returns "cleared", "not_found", or "failed".
    """
    reg_path = "HKLM\\SYSTEM\\CurrentControlSet\\Control\\Session Manager\\Environment"
    try:
        query = subprocess.run(
            ["reg", "query", reg_path, "/V", var_name],
            capture_output=True, timeout=10,
        )
        if query.returncode != 0:
            return "not_found"
        subprocess.run(
            ["reg", "delete", reg_path, "/F", "/V", var_name],
            check=True, capture_output=True, timeout=10,
        )
        debug_print(f"Removed {var_name} from system environment")
        return "cleared"
    except subprocess.CalledProcessError:
        return "failed"
    except Exception as e:
        debug_print(f"Failed to remove {var_name}: {e}")
        return "failed"


def remove_env_var_from_user(username: str, home_dir: Path, var_name: str) -> str:
    """Remove env var from user's shell rc files. Privilege-drops on Unix.

    Returns "cleared", "not_found", or "failed".
    """
    system = platform.system().lower()

    if system == "windows":
        return remove_env_var_on_windows_machine(var_name)

    if system == "darwin":
        rc_files = [home_dir / ".zprofile", home_dir / ".bash_profile"]
    elif system == "linux":
        rc_files = [home_dir / ".zshrc", home_dir / ".bashrc"]
    else:
        return "failed"

    export_prefix = f"export {var_name}="

    def _do():
        cleared = False
        had_error = False
        for rc_file in rc_files:
            if not rc_file.exists():
                continue
            try:
                with open(rc_file, 'r', encoding='utf-8') as f:
                    lines = f.readlines()
                new_lines = [l for l in lines if not l.strip().startswith(export_prefix)]
                if len(new_lines) < len(lines):
                    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0)
                    fd = os.open(str(rc_file), flags, 0o644)
                    with os.fdopen(fd, 'w', encoding='utf-8') as f:
                        f.writelines(new_lines)
                    debug_print(f"Removed {var_name} from {rc_file}")
                    cleared = True
            except Exception as e:
                debug_print(f"Failed to update {rc_file}: {e}")
                had_error = True
        if cleared:
            return "cleared"
        if had_error:
            return "failed"
        return "not_found"

    result = _run_as_user(username, _do)
    if result in ("cleared", "not_found", "failed"):
        return result
    return "failed"


def _repair_user_ownership(username: str, paths: List[Path]) -> None:
    """Root-context best-effort: reclaim ownership of any of `paths` that exist
    as a real, user-home file/dir owned by another user, so the upcoming
    privilege-dropped write can touch it. A prior root-context run can leave
    ~/.unbound or a shell rc file root-owned, which the dropped user then can't
    write (EACCES).

    Runs as root on user-controlled paths, so it is hardened against a local
    escalation: open with O_NOFOLLOW (a symlink fails ELOOP) and fchown the
    resulting fd, so the inode inspected is the inode chowned — no path TOCTOU.
    Refuse any regular file with extra hard links (st_nlink != 1): a hardlink to
    a sensitive root-owned file (e.g. /etc/shadow) would otherwise be handed to
    the user. Directories can't be hard-linked and a non-root user can't create
    a root-owned dir, so they're safe to reclaim. No-op on Windows / without
    pwd; only fires on the abnormal uid-mismatch case; never raises."""
    if platform.system().lower() == "windows" or pwd is None:
        return
    try:
        info = pwd.getpwnam(username)
    except KeyError:
        return
    uid, gid = info.pw_uid, info.pw_gid
    o_nofollow = getattr(os, "O_NOFOLLOW", None)
    if o_nofollow is None:
        return  # can't open safely without the symlink guard — skip, don't degrade it
    flags = os.O_RDONLY | o_nofollow | getattr(os, "O_NONBLOCK", 0)
    for path in paths:
        try:
            fd = os.open(str(path), flags)
        except OSError:
            continue  # missing, a symlink (O_NOFOLLOW -> ELOOP), or no access
        try:
            st = os.fstat(fd)
            safe = stat.S_ISDIR(st.st_mode) or (stat.S_ISREG(st.st_mode) and st.st_nlink == 1)
            if safe and st.st_uid != uid:
                os.fchown(fd, uid, gid)
        except OSError as e:
            debug_print(f"_repair_user_ownership: could not chown {path}: {e}")
        finally:
            os.close(fd)


def write_unbound_config_for_user(username: str, home_dir: Path, api_key: str, urls: dict = None) -> bool:
    """Write API key to ~/.unbound/config.json for a given user.
    Privilege-drops to the target user before any FS op."""
    config_dir = home_dir / ".unbound"
    config_file = config_dir / "config.json"

    # A prior root-context run may have left these root-owned; repair ownership
    # (symlink-guarded) before dropping so the write below doesn't fail EACCES.
    _repair_user_ownership(username, [config_dir, config_file])

    def _write():
        if platform.system().lower() == "windows":
            config_dir.mkdir(parents=True, exist_ok=True)
        else:
            config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if platform.system().lower() != "windows":
            try:
                os.chmod(config_dir, 0o700)
            except OSError:
                pass
        config = {}
        if config_file.exists():
            try:
                with open(config_file, 'r', encoding='utf-8') as f:
                    config = json.loads(f.read())
            except (json.JSONDecodeError, OSError):
                config = {}
        config['device_token'] = api_key
        config.pop('api_key', None)
        if urls:
            config.update({k: v for k, v in urls.items() if v})
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(str(config_file), flags, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(json.dumps(config, indent=2))
        return True

    if _run_as_user(username, _write) is None:
        debug_print(f"Could not write config for {username}")
        return False
    return True


def download_file(url: str, dest_path: Path) -> bool:
    # Fetch beside dest_path and swap in whole: a hook firing mid-download, or a
    # dropped connection, must never leave the live file partly written.
    tmp_path = dest_path.with_name(f"{dest_path.name}.{os.getpid()}.tmp")
    try:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        # Only temps a killed run left behind: a live download is never older than
        # curl's 30s timeout, and must not lose its file to a concurrent run.
        for stale in dest_path.parent.glob(f"{dest_path.name}.*.tmp"):
            try:
                if time.time() - stale.stat().st_mtime > 300:
                    stale.unlink()
            except FileNotFoundError:
                pass
        debug_print(f"Downloading {url} to {dest_path}")
        result = subprocess.run(
            ["curl", "-fsSL", "-o", str(tmp_path), url],
            capture_output=True,
            timeout=30
        )
        if result.returncode != 0:
            return False
        if dest_path.exists():
            shutil.copymode(dest_path, tmp_path)
        os.replace(tmp_path, dest_path)
        debug_print(f"File downloaded successfully: {dest_path}")
        return True
    except (subprocess.TimeoutExpired, OSError) as e:
        print(f"Failed to download {url}: {e}")
        return False
    finally:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass


def _apply_gateway_url(text: str, gateway_url: str) -> str:
    if not gateway_url or gateway_url == DEFAULT_GATEWAY_URL:
        return text
    return text.replace(f'"{DEFAULT_GATEWAY_URL}"', json.dumps(gateway_url))


def _fetch_hook_script(gateway_url: str) -> Optional[str]:
    staging_dir = Path(tempfile.mkdtemp(prefix="unbound-copilot-"))
    source_script = staging_dir / "unbound.py"
    try:
        if not download_file(SCRIPT_URL, source_script):
            return None
        return _apply_gateway_url(source_script.read_text(encoding="utf-8"), gateway_url)
    except Exception as e:
        debug_print(f"Could not read downloaded unbound.py: {e}")
        return None
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


def _write_file(path: Path, data: str, mode: int) -> None:
    # Write beside path and swap in whole, so a hook firing mid-write never runs a partial script.
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.unlink()
    except FileNotFoundError:
        pass
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(str(tmp), flags, mode)
    try:
        try:
            f = os.fdopen(fd, 'w', encoding='utf-8')
        except Exception:
            os.close(fd)
            raise
        with f:
            if os.name == "posix":
                os.fchmod(f.fileno(), mode)
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _copilot_hooks_config(script_path: Path) -> Dict:
    """Build the ~/.copilot/hooks/unbound.json config for Copilot events.
    Copilot delivers hook_event_name in the payload, so no per-event env is needed."""
    bash_cmd = f'"{script_path}"'
    launcher = "py -3" if shutil.which("py") else "python"
    powershell_cmd = f'{launcher} "{script_path}"'

    event_timeouts = {
        "SessionStart": 30,
        "UserPromptSubmit": 60,
        "PreToolUse": 600,
        "PostToolUse": 30,
        "Stop": 60,
        # Copilot aliases this to its internal sessionEnd. It closes the gap where a
        # session ends before a final Stop fires, leaving the last turn unreported.
        "SessionEnd": 60,
    }

    hooks = {}
    for event_name, timeout_sec in event_timeouts.items():
        hooks[event_name] = [
            {
                "type": "command",
                "command": bash_cmd,
                "bash": bash_cmd,
                "powershell": powershell_cmd,
                "timeout": timeout_sec,
                "timeoutSec": timeout_sec,
            }
        ]

    return {"version": 1, "hooks": hooks}


def install_hooks_for_user(username: str, home_dir: Path, script_text: str) -> bool:
    """Install unbound.py and unbound.json into a user's ~/.copilot/hooks, writing
    as the target user so a symlink in their home cannot redirect a root write."""
    hooks_dir = home_dir / ".copilot" / "hooks"
    script_path = hooks_dir / "unbound.py"
    hooks_json = hooks_dir / "unbound.json"
    script_mode = 0o755 if platform.system().lower() in ("darwin", "linux") else 0o644

    def _install():
        try:
            hooks_dir.mkdir(parents=True, exist_ok=True)
            _write_file(script_path, script_text, script_mode)
            _write_file(hooks_json, json.dumps(_copilot_hooks_config(script_path), indent=2), 0o644)
            return True
        except Exception as e:
            debug_print(f"install for {username} failed: {e}")
            raise

    ok = bool(_run_as_user(username, _install))
    debug_print(f"{'Installed' if ok else 'Failed to install'} Copilot hooks for {username}")
    return ok


def clear_hooks_for_user(username: str, home_dir: Path) -> str:
    """Remove unbound.py and unbound.json from a user's ~/.copilot/hooks.
    Privilege-drops to the target user before any FS op.

    Returns "cleared", "not_found", or "failed".
    """
    hooks_dir = home_dir / ".copilot" / "hooks"
    script_path = hooks_dir / "unbound.py"
    hooks_json = hooks_dir / "unbound.json"

    def _clear():
        cleared = False
        had_error = False
        any_existed = False
        for path in (script_path, hooks_json):
            try:
                if path.exists():
                    any_existed = True
                    path.unlink()
                    debug_print(f"Removed {path}")
                    cleared = True
            except Exception as e:
                debug_print(f"Failed to remove {path}: {e}")
                had_error = True
        # Remove the hook's own logs too — they exist only because of us, so a
        # clear/nuke takes them. Kept out of the status tally above so a user
        # with only stale logs still reports "not_found".
        for _log in ("agent-audit.log", "error.log"):
            try:
                (hooks_dir / _log).unlink()
                debug_print(f"Removed {hooks_dir / _log}")
            except FileNotFoundError:
                pass
            except Exception as e:
                debug_print(f"Failed to remove {hooks_dir / _log}: {e}")
        if cleared:
            return "cleared"
        if had_error or any_existed:
            return "failed"
        return "not_found"

    result = _run_as_user(username, _clear)
    if result in ("cleared", "not_found", "failed"):
        return result
    return "failed"


def _backfill_session_id_from_path(transcript_path: Path) -> Optional[str]:
    # CLI: <home>/.copilot/session-state/<id>/events.jsonl → parent dir name.
    # VS Code: .../GitHub.copilot-chat/transcripts/<id>.jsonl → file stem.
    name = transcript_path.parent.name if transcript_path.stem == 'events' else transcript_path.stem
    return name or None


_BACKFILL_HOOK_MODULE = None
_BACKFILL_HOOK_SOURCE = None


def _backfill_load_hook_module():
    global _BACKFILL_HOOK_MODULE
    if _BACKFILL_HOOK_MODULE is not None:
        return _BACKFILL_HOOK_MODULE
    if not isinstance(_BACKFILL_HOOK_SOURCE, str) or not _BACKFILL_HOOK_SOURCE:
        return None
    try:
        module = types.ModuleType("unbound_copilot_backfill_hook")
        exec(compile(_BACKFILL_HOOK_SOURCE, "unbound.py", "exec"), module.__dict__)
        _BACKFILL_HOOK_MODULE = module
        return module
    except Exception as exc:
        debug_print(f"could not load installed hook for MCP resolution: {exc}")
        return None


def _backfill_mcp_tool_provenance(
    entries: List[Dict], home_dir: Optional[Path] = None
) -> Dict[str, Dict[str, Any]]:
    hook = _backfill_load_hook_module()
    if hook is None:
        return {}
    try:
        # Only MCP provenance is read here, so past shell calls get no ssh -G or DNS lookups, as calls that never ran.
        skip_transfers = {"ran": False} if "ran" in inspect.signature(hook.map_copilot_tool).parameters else {}
        cwd = None
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            data = entry.get("data") or {}
            candidate = entry.get("cwd") or data.get("cwd")
            if isinstance(candidate, str) and candidate:
                cwd = candidate
                break
        if cwd and home_dir is not None and platform.system().lower() == 'windows':
            try:
                Path(cwd).resolve().relative_to(home_dir.resolve())
            except (OSError, RuntimeError, ValueError):
                cwd = None
        mcp_servers = hook.read_copilot_mcp_servers(cwd)
        provenance = {}
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            data = entry.get("data") or {}
            requests = data.get("toolRequests") if entry.get("type") == "assistant.message" else None
            if entry.get("type") == "tool.execution_start":
                requests = [{
                    "toolCallId": data.get("toolCallId"),
                    "name": data.get("toolName"),
                    "arguments": data.get("arguments"),
                    "mcpServerName": data.get("mcpServerName"),
                    "mcpToolName": data.get("mcpToolName"),
                }]
            for request in requests or []:
                if not isinstance(request, dict):
                    continue
                call_id = request.get("toolCallId")
                tool_name = request.get("name")
                if not isinstance(call_id, str) or not isinstance(tool_name, str):
                    continue
                arguments = request.get("arguments")
                normalizer = getattr(hook, "_normalize_arguments", None)
                if callable(normalizer):
                    arguments = normalizer(arguments)
                elif not isinstance(arguments, dict):
                    arguments = {}
                mapped = hook.map_copilot_tool(
                    tool_name, arguments, "", mcp_servers=mcp_servers,
                    mcp_server_name=request.get("mcpServerName"),
                    mcp_tool_name=request.get("mcpToolName"),
                    cwd=cwd,
                    **skip_transfers,
                )
                if not isinstance(mapped, dict) or mapped.get("type") != "afterMCPExecution":
                    continue
                server_name = mapped.get("server_name")
                if isinstance(server_name, str) and server_name:
                    item = {
                        "tool_name": tool_name,
                        "server_name": server_name,
                    }
                    mcp_tool_name = mapped.get("mcp_tool_name")
                    if isinstance(mcp_tool_name, str) and mcp_tool_name:
                        item["mcp_tool_name"] = mcp_tool_name
                    mcp_server_config = mapped.get("mcp_server_config")
                    if isinstance(mcp_server_config, dict) and mcp_server_config:
                        item["mcp_server_config"] = mcp_server_config
                    provenance[call_id] = item
        return provenance
    except Exception as exc:
        debug_print(f"could not resolve backfill MCP calls: {exc}")
        return {}


def _backfill_collect_session(
    transcript_path: Path, home_dir: Optional[Path] = None
) -> Optional[Dict]:
    entries = []
    session_id = None
    try:
        with open(transcript_path, 'r', encoding='utf-8') as f:
            for lineno, line in enumerate(f):
                if lineno >= BACKFILL_MAX_LINES_PER_FILE:
                    break
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                entries.append(entry)
                if not session_id and isinstance(entry, dict):
                    if entry.get('type') == 'session.start':
                        sid = _backfill_entry_data(entry).get('sessionId')
                        if sid:
                            session_id = sid
    except (OSError, UnicodeDecodeError):
        return None
    except Exception:
        return None

    if not session_id:
        session_id = _backfill_session_id_from_path(transcript_path)

    if not session_id or not entries:
        return None
    session = {'session_id': session_id, 'entries': entries}
    mcp_tool_provenance = _backfill_mcp_tool_provenance(entries, home_dir)
    if mcp_tool_provenance:
        session['mcp_tool_provenance'] = mcp_tool_provenance
    usage = _backfill_session_usage(transcript_path, session_id, entries)
    # any(), not truthiness: every turn now gets a slot, and a list of empty ones says
    # nothing the backend cannot work out itself.
    if any(usage):
        session['usage'] = usage
    models = _backfill_session_models(transcript_path, session_id, entries)
    if any(models):
        session['models'] = models
    return session


# KEEP IN SYNC: copilot/hooks/unbound.py's usage readers. Same stores, same cache and
# finality rules; historical sessions are already final so there is no waiting here.
_BACKFILL_USAGE_FIELDS = ('input_tokens', 'output_tokens',
                          'cache_read_input_tokens', 'cache_creation_input_tokens')
# No separator, drive letter or dot-only name can appear, so an id can only ever name a
# file directly inside chatSessions/ and cannot escape it by construction.
_BACKFILL_SAFE_ID_CHARS = frozenset('abcdefghijklmnopqrstuvwxyz'
                                    'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-')
# On Windows these resolve to devices wherever they appear, so opening one would attach to
# the device and hang the run rather than miss a file.
_BACKFILL_RESERVED_DEVICE_NAMES = frozenset(['con', 'prn', 'aux', 'nul']
                                            + ['com%d' % n for n in range(1, 10)]
                                            + ['lpt%d' % n for n in range(1, 10)])
_BACKFILL_MAX_LINE_CHARS = 1 << 20


def _backfill_is_regular_file(path: Path) -> bool:
    """A FIFO or device node here would block the run, so opening is gated on a real file
    rather than on mere existence. Symlinks are followed: anything able to plant one inside
    the user's own home could edit this script instead."""
    try:
        return path.is_file()
    except OSError:
        return False


def _backfill_safe_path_component(value) -> bool:
    return (isinstance(value, str) and 1 <= len(value) <= 128
            and not set(value) - _BACKFILL_SAFE_ID_CHARS and value not in ('.', '..')
            and value.split('.')[0].lower() not in _BACKFILL_RESERVED_DEVICE_NAMES)


def _backfill_capped_lines(handle, max_lines, max_chars):
    """Lines from an untrusted journal, bounded in count and in length. A count cap alone
    does not bound memory: one oversized line is still read whole before the count is seen.
    In text mode the readline hint counts characters, so utf-8 bounds the bytes at 4x that.
    Draining an oversize line is charged against the same budget, so the whole read costs at
    most max_lines readline calls however the file is shaped."""
    count = 0
    while count < max_lines:
        line = handle.readline(max_chars)
        if not line:
            return
        count += 1
        if len(line) >= max_chars and not line.endswith('\n'):
            while count < max_lines:  # drop the rest of an oversize line rather than buffer it
                rest = handle.readline(max_chars)
                count += 1
                if not rest or rest.endswith('\n'):
                    break
            continue
        yield line


def _backfill_cli_usage(transcript_path: Path, session_id: str) -> List[Dict]:
    """Per-turn usage from the CLI's own store, ordered by turn. Its input_tokens counts
    both cache tiers, so they come back out to leave the fresh input the gateway prices."""
    # <copilot home>/session-state/<id>/events.jsonl: the store sits beside session-state,
    # so a relocated COPILOT_HOME and MDM's per-user homes both resolve from the path.
    parents = transcript_path.parents
    if len(parents) < 3:
        return []
    store = parents[2] / 'session-store.db'
    if not _backfill_is_regular_file(store):
        return []
    conn = None
    try:
        conn = sqlite3.connect(str(store), timeout=1.0)
        conn.execute('PRAGMA query_only = 1')
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'"
                            " AND name = 'assistant_usage_events'").fetchone():
            return []
        rows = conn.execute(
            'SELECT turn_index, input_tokens, output_tokens, cache_read_tokens,'
            ' cache_write_tokens FROM assistant_usage_events WHERE session_id = ?'
            ' ORDER BY turn_index, id', (session_id,)).fetchall()
        # Totals stay inside the guard: a non-numeric column would otherwise raise out of
        # the collector and abort the whole backfill run.
        by_turn: Dict = {}
        for turn, row_input, row_output, cache_read, cache_write in rows:
            totals = by_turn.setdefault(turn if isinstance(turn, int) else 0,
                                        dict((f, 0) for f in _BACKFILL_USAGE_FIELDS))
            cache_read = max(int(cache_read or 0), 0)
            cache_write = max(int(cache_write or 0), 0)
            totals['input_tokens'] += max(int(row_input or 0) - cache_read - cache_write, 0)
            totals['output_tokens'] += max(int(row_output or 0), 0)
            totals['cache_read_input_tokens'] += cache_read
            totals['cache_creation_input_tokens'] += cache_write
    except Exception as e:
        debug_print(f"backfill cli usage read failed: {e}")
        return []
    finally:
        if conn is not None:
            conn.close()
    return [by_turn[t] for t in sorted(by_turn)]


def _backfill_vscode_store(transcript_path: Path, session_id: str) -> Optional[Path]:
    """VS Code's chat journal for a session, a sibling of the copilot-chat transcript
    directory, or None when the path is not a VS Code transcript."""
    if transcript_path.parent.name != 'transcripts':
        return None
    if not _backfill_safe_path_component(session_id):
        return None
    store = transcript_path.parent.parent.parent / 'chatSessions' / (session_id + '.jsonl')
    return store if _backfill_is_regular_file(store) else None


def _backfill_vscode_requests(store: Path) -> Dict:
    """Requests by ordinal, replayed from the append-only journal: a base snapshot
    followed by path-keyed patches, last write wins."""
    requests: Dict = {}
    next_index = 0

    def _merge(index, obj):
        if not isinstance(obj, dict):
            return
        entry = requests.setdefault(index, {})
        for field in ('promptTokens', 'completionTokens', 'timestamp', 'elapsedMs',
                      'servedBy', 'modelId'):
            if obj.get(field) is not None:
                entry[field] = obj[field]

    try:
        with open(store, 'r', encoding='utf-8') as handle:
            for line in _backfill_capped_lines(handle, BACKFILL_MAX_LINES_PER_FILE,
                                               _BACKFILL_MAX_LINE_CHARS):
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                key, value = record.get('k'), record.get('v')
                if key is None:
                    for obj in (value or {}).get('requests') or []:
                        _merge(next_index, obj)
                        next_index += 1
                    continue
                keypath = [str(part) for part in key] if isinstance(key, list) else [str(key)]
                if keypath == ['requests'] and isinstance(value, list):
                    for obj in value:
                        _merge(next_index, obj)
                        next_index += 1
                elif len(keypath) == 3 and keypath[0] == 'requests':
                    try:
                        _merge(int(keypath[1]), {keypath[2]: value})
                    except ValueError:
                        continue
    except Exception as e:
        debug_print(f"backfill vscode journal read failed: {e}")
        return {}
    return requests


def _backfill_epoch(value):
    """Journal stamps are epoch millis, transcript stamps are ISO with a Z or an offset."""
    if value is None or value == '' or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value / 1000.0 if value > 10_000_000_000 else float(value)
    try:
        # A stamp without an offset takes the platform path, which raises OSError on
        # Windows for pre-epoch dates; naming it keeps an odd transcript from aborting a run.
        return datetime.fromisoformat(str(value).replace('Z', '+00:00')).timestamp()
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _backfill_turn_ceilings(entries: List[Dict]) -> List[float]:
    """Close of each turn, counted the way the backend counts them: one per user.message it
    accepts. Turns are divided at their close, not their start, because VS Code stamps a
    request when it is created, fractionally BEFORE the prompt reaches the transcript.
    Dividing on prompts would hand every request to the turn before it."""
    starts = [index for index, entry in enumerate(entries)
              if _backfill_is_user_message(entry)]
    ceilings: List[float] = []
    previous = float('-inf')
    for position, start in enumerate(starts):
        if position + 1 >= len(starts):
            ceilings.append(float('inf'))
            continue
        latest = None
        for entry in entries[start:starts[position + 1]]:
            stamp = _backfill_epoch(entry.get('timestamp')) if isinstance(entry, dict) else None
            if stamp is not None and (latest is None or stamp > latest):
                latest = stamp
        # An undated turn closes where the last one did, so it claims nothing rather than
        # swallowing its neighbours. Never earlier than the turn before it: the scan below
        # takes the first ceiling a request fits under, which needs them non-decreasing.
        latest = previous if latest is None else max(latest, previous)
        ceilings.append(latest)
        previous = latest
    return ceilings


def _backfill_requests_by_turn(requests: Dict, ceilings: List[float]) -> Dict:
    """Journal requests grouped by the turn whose window they ran in. An undated request
    belongs to no turn: better an estimate than someone else's tokens."""
    by_turn: Dict = {}
    for index in sorted(requests):
        entry = requests[index]
        stamp = _backfill_epoch(entry.get('timestamp'))
        if stamp is None:
            continue
        for turn, ceiling in enumerate(ceilings):
            if stamp <= ceiling:
                by_turn.setdefault(turn, []).append(entry)
                break
    return by_turn


def _backfill_vscode_usage(transcript_path: Path, session_id: str,
                           entries: List[Dict]) -> List[Dict]:
    """Per-turn usage from VS Code's own chat store, one entry per turn the backend counts.
    elapsedMs is written after the final counts, so it is what marks a request finished; the
    counts alone appear mid-stream and climb. A turn with nothing finished reports {} and is
    estimated. No cache split."""
    store = _backfill_vscode_store(transcript_path, session_id)
    if store is None:
        return []
    usage: List[Dict] = []
    # Guarded: a non-numeric count or an unreadable stamp in the journal would otherwise
    # raise out of the collector and abort the whole backfill run, not just this session.
    try:
        ceilings = _backfill_turn_ceilings(entries)
        if not ceilings:
            return []
        by_turn = _backfill_requests_by_turn(_backfill_vscode_requests(store), ceilings)
        for turn in range(len(ceilings)):
            totals = dict((f, 0) for f in _BACKFILL_USAGE_FIELDS)
            counted = False
            for entry in by_turn.get(turn, []):
                prompt, completion = entry.get('promptTokens'), entry.get('completionTokens')
                if prompt is None or completion is None or entry.get('elapsedMs') is None:
                    continue
                totals['input_tokens'] += max(int(prompt), 0)
                totals['output_tokens'] += max(int(completion), 0)
                counted = True
            usage.append(totals if counted else {})
    except (TypeError, ValueError, OSError, OverflowError) as e:
        debug_print(f"backfill vscode usage totals failed: {e}")
        return []
    return usage


def _backfill_vscode_models(transcript_path: Path, session_id: str,
                            entries: List[Dict]) -> List[str]:
    """Model per request, in journal order. The transcript carries none at all, which is
    why these rows otherwise read 'auto'. Prefer the model that served the request, which
    names the real one behind an 'auto' pick; the selection is there either way. Gaps stay
    as '' so positions still line up with the transcript's exchanges."""
    store = _backfill_vscode_store(transcript_path, session_id)
    if store is None:
        return []
    models = []
    # Same guard as the usage collector: a model name is never worth aborting a run for.
    try:
        ceilings = _backfill_turn_ceilings(entries)
        if not ceilings:
            return []
        by_turn = _backfill_requests_by_turn(_backfill_vscode_requests(store), ceilings)
        for turn in range(len(ceilings)):
            name = ''
            # The turn's last request, matching the live collector, so a mid-turn model
            # switch is costed the same whether the row came from a hook or a re-walk.
            for entry in by_turn.get(turn, [])[-1:]:
                served = entry.get('servedBy')
                if isinstance(served, str) and served:
                    name = served
                    break
                selected = entry.get('modelId')
                if isinstance(selected, str) and selected:
                    # Selections are namespaced (copilot/claude-haiku-4.5); the catalog is not.
                    name = selected.split('/', 1)[-1]
            models.append(name)
    except (TypeError, ValueError, OSError, OverflowError) as e:
        debug_print(f"backfill vscode models failed: {e}")
        return []
    return models


def _backfill_session_usage(transcript_path: Path, session_id: str,
                            entries: List[Dict]) -> List[Dict]:
    """One usage dict per exchange, in transcript order. Copilot forwards no usage, so
    without this the backend tiktoken-estimates from visible text and misses cache reads,
    tool definitions and system instructions."""
    if transcript_path.stem == 'events':
        return _backfill_cli_usage(transcript_path, session_id)
    return _backfill_vscode_usage(transcript_path, session_id, entries)


def _backfill_session_models(transcript_path: Path, session_id: str,
                             entries: List[Dict]) -> List[str]:
    """One model name per exchange, in transcript order. Only VS Code needs this: the CLI
    transcript records model_change and per-message models, which the server already reads."""
    if transcript_path.stem == 'events':
        return []
    return _backfill_vscode_models(transcript_path, session_id, entries)


def _backfill_vscode_workspace_roots(home_dir: Path) -> List[Path]:
    # VS Code stores Copilot transcripts under workspaceStorage; the base differs
    # by OS and by stable/Insiders build.
    system = platform.system().lower()
    editors = ('Code', 'Code - Insiders')
    bases: List[Path] = []
    if system == 'darwin':
        for editor in editors:
            bases.append(home_dir / 'Library' / 'Application Support' / editor / 'User' / 'workspaceStorage')
    elif system == 'windows':
        for editor in editors:
            bases.append(home_dir / 'AppData' / 'Roaming' / editor / 'User' / 'workspaceStorage')
    else:
        for editor in editors:
            bases.append(home_dir / '.config' / editor / 'User' / 'workspaceStorage')
    return bases


def _backfill_state_path(home: Path, name: str = BACKFILL_STATE_FILE) -> Path:
    return home / '.copilot' / 'hooks' / name


def _backfill_read_cutoff(home: Path, name: str = BACKFILL_STATE_FILE,
                          max_age_days: int = BACKFILL_MAX_AGE_DAYS) -> float:
    """mtime cutoff for transcript selection: the last successful backfill when
    cached (so cron reruns only seed sessions touched since), else 30 days ago."""
    default_cutoff = time.time() - (max_age_days * 86400)
    try:
        last = float(_backfill_state_path(home, name).read_text().strip())
    except (OSError, ValueError):
        return default_cutoff
    # Ignore corrupt or future timestamps (clock skew).
    if last <= 0 or last > time.time():
        return default_cutoff
    return last


def _backfill_write_cutoff(home: Path, ts: float, name: str = BACKFILL_STATE_FILE) -> None:
    # Write via temp + atomic replace so an overlapping cron run never reads a
    # half-written timestamp.
    try:
        path = _backfill_state_path(home, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / f'{path.name}.{os.getpid()}.tmp'
        tmp.write_text(str(ts))
        os.replace(tmp, path)
    except OSError as e:
        debug_print(f"failed to persist backfill timestamp: {e}")


def _backfill_should_include(p: Path, cutoff_mtime: float) -> bool:
    # Skip hidden, symlinked, oversized (50MB cap), or stale (>30 day) files.
    if p.name.startswith('.'):
        return False
    if not p.is_file() or p.is_symlink():
        return False
    try:
        st = p.stat()
        if st.st_size > BACKFILL_MAX_FILE_BYTES:
            return False
        if st.st_mtime < cutoff_mtime:
            return False
    except OSError:
        return False
    return True


def _backfill_iter_transcripts(home_dir: Path, cutoff_mtime: float):
    cli_root = home_dir / '.copilot' / 'session-state'
    if cli_root.exists():
        for p in cli_root.glob('*/events.jsonl'):
            if _backfill_should_include(p, cutoff_mtime):
                yield p
    for base in _backfill_vscode_workspace_roots(home_dir):
        if not base.exists():
            continue
        for p in base.glob('*/GitHub.copilot-chat/transcripts/*.jsonl'):
            if _backfill_should_include(p, cutoff_mtime):
                yield p


def _backfill_collect_sessions(home_dir: Path, force_epoch=None,
                               force_days=None) -> Tuple[List[Dict], bool, bool]:
    previous_env = {}
    if platform.system().lower() == 'windows':
        values = {
            'HOME': str(home_dir),
            'USERPROFILE': str(home_dir),
            'APPDATA': str(home_dir / 'AppData' / 'Roaming'),
        }
        for name, value in values.items():
            previous_env[name] = os.environ.get(name)
            os.environ[name] = value
    try:
        cutoff_mtime = _backfill_read_cutoff(home_dir)
        forced = force_epoch is not None and force_epoch > cutoff_mtime
        if forced:
            # The organization's window when it set one, otherwise this installer's own
            # default. Widen only: a window narrower than what this device had already
            # reached would skip the band in between, and the successful run then advances
            # the cutoff past it, so that history is never visited again.
            window = time.time() - ((force_days or BACKFILL_MAX_AGE_DAYS) * 86400)
            cutoff_mtime = min(cutoff_mtime, window)
        sessions = []
        capped = False
        for transcript_path in sorted(_backfill_iter_transcripts(home_dir, cutoff_mtime)):
            if len(sessions) >= BACKFILL_MAX_SESSIONS_PER_RUN:
                capped = True
                break
            session = _backfill_collect_session(transcript_path, home_dir)
            if session:
                sessions.append(session)
        return sessions, capped, forced
    finally:
        for name, value in previous_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _backfill_edr_headers(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    # Stable, identifiable UA + ops headers so SOC tooling can whitelist by signature.
    headers = {
        'User-Agent': f'Unbound-Setup/{BACKFILL_TOOL_TYPE}-backfill ({platform.platform()})',
        'X-Unbound-Operation': 'backfill',
        'X-Unbound-Tool': BACKFILL_TOOL_TYPE,
    }
    if extra:
        headers.update(extra)
    return headers


def _backfill_http_request(url: str, method: str, headers: Dict[str, str], body: Optional[bytes] = None, timeout: int = 30) -> Tuple[int, bytes]:
    answer, seconds_left = _nscurl_first(url, method, headers, body, timeout)
    if answer:
        return answer
    if method == 'PUT':
        timeout = seconds_left
    # curl subprocess, not urllib: the frozen binary ships no CA bundle, so
    # Python's ssl fails CERTIFICATE_VERIFY_FAILED; curl uses the system trust
    # store (the corporate-CA/Zscaler contract every other call here relies on).
    # --retry rides out transient backend errors (5xx/429/timeout/conn-refused)
    # so a flaky gateway during onboard doesn't drop a chunk; --max-time caps
    # each attempt and the subprocess budget below outlasts all the retries.
    cmd = ["curl", "-sS", "-X", method, "-w", "\n%{http_code}", "--max-time", str(timeout)]
    if method == 'PUT':
        # A slow upload runs to the total cap, a stalled one is cut; the caller re-sends, on a fresh link.
        cmd += ["--speed-limit", str(BACKFILL_PUT_STALL_BYTES_PER_SECOND),
                "--speed-time", str(BACKFILL_PUT_STALL_SECONDS), "--retry", "0"]
        process_timeout = timeout + 20
    else:
        cmd += ["--retry", "3", "--retry-delay", "2", "--retry-connrefused"]
        process_timeout = timeout * 3 + seconds_left + 20
    for header_name, header_value in headers.items():
        cmd += ["-H", f"{header_name}: {header_value}"]
    if body is not None:
        cmd += ["--data-binary", "@-"]
    cmd += ["--", url]  # -- stops option parsing so a '-'-leading URL can't be read as a flag
    try:
        result = subprocess.run(cmd, input=body, capture_output=True, timeout=process_timeout)
    except subprocess.TimeoutExpired as e:
        # Not str(e): it carries the whole curl command, auth header and upload link included.
        debug_print(f"{method} request timed out after {e.timeout}s")
        return -28, b''  # curl's own timeout exit, negated
    except OSError as e:
        debug_print(f"HTTP request failed: {e}")
        return 0, b''
    # A transport failure reads as curl's exit code negated, so it can be told from an HTTP status.
    transport_failure = -abs(result.returncode)
    if result.returncode != 0:
        # curl transport error (DNS/TLS/refused); -sS keeps the message on stderr.
        debug_print(f"curl exit {result.returncode}: {(result.stderr or b'').decode('utf-8', 'replace').strip()}")
    out = result.stdout or b''
    # curl appended "\n<http_code>" after the response body; split it off.
    sep = out.rfind(b'\n')
    if sep == -1:
        debug_print(f"HTTP request failed: curl exit {result.returncode}")
        return transport_failure, b''
    try:
        code = int(out[sep + 1:].strip() or b'0')
    except ValueError:
        debug_print(f"HTTP request failed: curl exit {result.returncode}")
        return transport_failure, b''
    # An interim status such as 100 from a transfer that then died is the transport failure, not an answer.
    if result.returncode != 0 and code < 200:
        return transport_failure, b''
    return code, out[:sep]


def _backfill_force_config(api_key: str, backend_url: str) -> Tuple[Optional[float], Optional[int]]:
    """When the organization last asked every device to re-walk its full history, and how
    far back that walk should reach. Either may be None.

    A device honours the request only if its own last backfill predates it, so the request
    expires by itself once each device has acted on it -- nobody has to switch it back off.
    The window is optional: without one the walk uses this installer's own default, which
    is what every device did before the organization could set it."""
    try:
        code, body = _backfill_http_request(
            # tool_type is a metrics label only; the request itself is org-wide.
            f"{backend_url.rstrip('/')}/api/v1/coding-tools/backfill/config/"
            f"?tool_type={BACKFILL_TOOL_TYPE}",
            method='GET',
            headers=_backfill_edr_headers({'Authorization': f'Bearer {api_key}'}),
            timeout=15,
        )
        if code < 200 or code >= 300:
            debug_print(f"backfill config request failed: HTTP {code}")
            return None, None
        config = json.loads(body.decode('utf-8'))
        requested = config.get('force_backfill_requested_epoch')
        if isinstance(requested, bool) or not isinstance(requested, (int, float)):
            return None, None
        days = config.get('force_backfill_days')
        # bool is an int subclass, so True would otherwise read as a one-day window.
        if isinstance(days, bool) or not isinstance(days, int) or days < 1:
            days = None
        return float(requested), days
    except Exception as e:
        debug_print(f"backfill config read failed: {e}")
        return None, None


def _backfill_run_seconds_left() -> float:
    # What a PUT may still take before the soft stop, leaving from-s3 its turn; unbounded when no stop is set.
    if _backfill_stop_at is None:
        return float('inf')
    return _backfill_stop_at - time.time() - BACKFILL_FROM_S3_RESERVE_SECONDS


def _backfill_out_of_run_time() -> bool:
    return _backfill_run_seconds_left() < BACKFILL_PUT_MIN_SECONDS


class _BackfillOutOfTime(Exception):
    """A chunk was left unsent because it would not fit before the soft stop; carries the sessions sent so far."""


def _backfill_upload_chunk(api_key: str, backend_url: str, sessions: List[Dict],
                           force: bool = False, backfilled: bool = True) -> Optional[bool]:
    # None when the run's soft stop left no time for the PUT: a stop, not a failed upload.
    payload = {'tool_type': BACKFILL_TOOL_TYPE, 'sessions': sessions}
    if force:
        # Marks this upload as the org's requested re-walk. The server still checks the
        # request itself, so this only narrows what force applies to; it cannot grant it.
        payload['force'] = True
    if not backfilled:
        # First delivery, not a replay: it must reach the live-only consumers.
        payload['backfilled'] = False
    payload_bytes = json.dumps(payload).encode('utf-8')

    auth_headers = _backfill_edr_headers({
        'Authorization': f'Bearer {api_key}',
        'Content-Type': 'application/json',
    })

    chunk_started = time.time()

    def put_seconds_left() -> int:
        return int(min(BACKFILL_PUT_MAX_SECONDS - (time.time() - chunk_started), _backfill_run_seconds_left()))

    for _ in range(BACKFILL_PUT_ATTEMPTS):
        if put_seconds_left() < BACKFILL_PUT_MIN_SECONDS:
            debug_print("S3 PUT not retried: the chunk's time is used up")
            return None if _backfill_out_of_run_time() else False
        code, body = _backfill_http_request(
            f"{backend_url.rstrip('/')}/api/v1/coding-tools/backfill/upload-url/",
            method='POST',
            headers=auth_headers,
            body=json.dumps({'tool_type': BACKFILL_TOOL_TYPE}).encode('utf-8'),
            timeout=30,
        )
        if code < 200 or code >= 300:
            debug_print(f"upload-url request failed: HTTP {code}")
            return False
        try:
            url_resp = json.loads(body.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            debug_print("upload-url response was not JSON")
            return False

        upload_url = url_resp.get('upload_url')
        object_key = url_resp.get('object_key')
        if not upload_url or not object_key:
            debug_print("upload-url response missing fields")
            return False

        # Measured after the link request, which comes out of the same budget.
        put_cap = put_seconds_left()
        if put_cap < BACKFILL_PUT_MIN_SECONDS:
            debug_print("S3 PUT not started: the link request used the chunk's time")
            return None if _backfill_out_of_run_time() else False
        put_started = time.time()
        code, put_answer = _backfill_http_request(
            upload_url,
            method='PUT',
            headers=_backfill_edr_headers({'Content-Type': 'application/json'}),
            body=payload_bytes,
            timeout=put_cap,
        )
        if 200 <= code < 300:
            break
        debug_print(f"S3 PUT failed: HTTP {code}")
        timed_out_at_s3 = code == 408 or (code == 400 and b'RequestTimeout' in put_answer)
        if (0 <= code < 500 and not timed_out_at_s3) or (code < 0 and time.time() - put_started >= put_cap - 1):
            # Refused, or still moving when the cap cut it: another attempt would end the same way.
            return False
        # A stall (S3 calls it out itself after ~20s of silence), another transport failure or a 5xx:
        # the next attempt asks for a fresh link.
    else:
        return False

    code, _ = _backfill_http_request(
        f"{backend_url.rstrip('/')}/api/v1/coding-tools/backfill/from-s3/",
        method='POST',
        headers=auth_headers,
        body=json.dumps({'tool_type': BACKFILL_TOOL_TYPE, 'object_key': object_key}).encode('utf-8'),
        timeout=30,
    )
    if code < 200 or code >= 300:
        debug_print(f"from-s3 request failed: HTTP {code}")
        return False

    return True


def _backfill_entry_data(entry) -> Dict:
    """A transcript entry's data object. It is whatever the JSONL held, so a truthy
    non-dict must never reach .get(): that raises past the collectors and stops every
    remaining session from being backfilled."""
    data = entry.get('data') if isinstance(entry, dict) else None
    return data if isinstance(data, dict) else {}


def _backfill_is_user_message(entry) -> bool:
    # Mirror server-side parse_copilot_session: a new exchange starts on a user.message
    # whose data.content is a non-blank string. Non-string content starts no exchange
    # there, so counting one here would shift every later record_index.
    if not isinstance(entry, dict) or entry.get('type') != 'user.message':
        return False
    content = _backfill_entry_data(entry).get('content')
    return isinstance(content, str) and bool(content.strip())


def _backfill_exchange_boundaries(entries: List[Dict]) -> List[int]:
    return [i for i, entry in enumerate(entries) if _backfill_is_user_message(entry)]


def _backfill_tool_call_ids(entries: List[Dict]):
    call_ids = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        data = _backfill_entry_data(entry)
        if entry.get('type') == 'assistant.message':
            for request in data.get('toolRequests') or []:
                if isinstance(request, dict) and isinstance(request.get('toolCallId'), str):
                    call_ids.add(request['toolCallId'])
        elif entry.get('type') in ('tool.execution_start', 'tool.execution_complete'):
            if isinstance(data.get('toolCallId'), str):
                call_ids.add(data['toolCallId'])
    return call_ids


def _backfill_slice_session(session: Dict, max_chunk_bytes: int, dropped: Optional[set] = None):
    """Yield session payloads ≤ max_chunk_bytes. Sessions that already fit are
    yielded as-is. Oversized sessions are split at server-side exchange
    boundaries; each slice carries record_index_base = cumulative exchange
    count of all earlier slices so the server's per-record UUID5 seed stays
    globally stable per (org, tool, session, record_index)."""
    session_id = session.get('session_id')
    entries = session.get('entries') or []
    session_usage = session.get('usage') or []
    session_models = session.get('models') or []
    session_provenance = session.get('mcp_tool_provenance') or {}
    try:
        if len(json.dumps(session).encode('utf-8')) <= max_chunk_bytes:
            yield session
            return
        # +2 for the `, ` separator json.dumps puts between array elements.
        entry_sizes = [len(json.dumps(e).encode('utf-8')) + 2 for e in entries]
    except (TypeError, ValueError):
        debug_print(f"skipping unserializable session {session_id}")
        return

    boundaries = _backfill_exchange_boundaries(entries)
    n = len(entries)
    record_index_base = 0
    start_idx = 0
    while start_idx < n:
        ends = [b for b in boundaries if b > start_idx]
        if not ends or ends[-1] < n:
            ends.append(n)

        wrap = len(json.dumps({
            'session_id': session_id,
            'record_index_base': record_index_base,
            'entries': [],
        }).encode('utf-8'))
        cum = wrap
        cursor = start_idx
        last_fit_end = None
        last_fit_base_count = 0
        for end_idx in ends:
            cum += sum(entry_sizes[cursor:end_idx])
            cursor = end_idx
            # -2: last entry has no trailing `, ` and `[]` was counted in wrap.
            if cum - 2 > max_chunk_bytes:
                break
            last_fit_end = end_idx
            last_fit_base_count = sum(1 for b in boundaries if start_idx <= b < end_idx)

        if last_fit_end is None:
            debug_print(f"skipped session {session_id}: smallest exchange slice exceeds {max_chunk_bytes} bytes")
            if dropped is not None:
                dropped.add(session_id)
            return

        fit_ends = [end_idx for end_idx in ends if end_idx <= last_fit_end]
        slice_payload = None
        while fit_ends:
            candidate_end = fit_ends.pop()
            candidate_count = sum(
                1 for boundary in boundaries if start_idx <= boundary < candidate_end
            )
            candidate_entries = entries[start_idx:candidate_end]
            candidate = {
                'session_id': session_id,
                'record_index_base': record_index_base,
                'entries': candidate_entries,
            }
            # Per-session, so every slice carries it or the slice maps to no device.
            for key in ('device_serial', 'user_email', 'agent_surface'):
                if session.get(key):
                    candidate[key] = session[key]
            usage_slice = session_usage[
                record_index_base:record_index_base + candidate_count
            ]
            if usage_slice:
                candidate['usage'] = usage_slice
            models_slice = session_models[
                record_index_base:record_index_base + candidate_count
            ]
            if any(models_slice):
                candidate['models'] = models_slice
            call_ids = _backfill_tool_call_ids(candidate_entries)
            provenance_slice = {
                call_id: session_provenance[call_id]
                for call_id in call_ids
                if call_id in session_provenance
            }
            if provenance_slice:
                candidate['mcp_tool_provenance'] = provenance_slice
            if len(json.dumps(candidate).encode('utf-8')) <= max_chunk_bytes:
                slice_payload = candidate
                last_fit_end = candidate_end
                last_fit_base_count = candidate_count
                break
        if slice_payload is None:
            debug_print(f"skipped session {session_id}: smallest exchange slice exceeds {max_chunk_bytes} bytes")
            if dropped is not None:
                dropped.add(session_id)
            return
        yield slice_payload
        record_index_base += last_fit_base_count
        start_idx = last_fit_end


def _backfill_send_sessions(api_key: str, backend_url: str, sessions: List[Dict],
                            forced: bool = False,
                            backfilled: bool = True) -> Tuple[int, int, int]:
    """Return (sessions_sent, chunks_sent, chunks_failed). sessions_sent counts distinct
    input session_ids delivered whole: one landed slice proves nothing about the rest, and
    counting a part-delivered session would advance the cutoff past what it never sent."""
    chunks_total = 0
    chunks_sent = 0
    sessions_sent_ids: set = set()
    current_chunk: List[Dict] = []
    current_size = 2

    def _flush():
        nonlocal current_chunk, current_size, chunks_total, chunks_sent
        if not current_chunk:
            return
        if _backfill_out_of_run_time():
            raise _BackfillOutOfTime(len(sessions_sent_ids - dropped))
        landed = _backfill_upload_chunk(api_key, backend_url, current_chunk, forced, backfilled)
        if landed is None:
            raise _BackfillOutOfTime(len(sessions_sent_ids - dropped))
        chunks_total += 1
        if landed:
            chunks_sent += 1
            for s in current_chunk:
                sessions_sent_ids.add(s.get('session_id'))
        current_chunk = []
        current_size = 2

    dropped: set = set()
    for session in sessions:
        for slice_session in _backfill_slice_session(session, BACKFILL_CHUNK_BYTES, dropped):
            try:
                slice_bytes = len(json.dumps(slice_session).encode('utf-8'))
            except (TypeError, ValueError):
                dropped.add(slice_session.get('session_id'))
                continue
            if slice_bytes > BACKFILL_CHUNK_BYTES:
                dropped.add(slice_session.get('session_id'))
                continue
            if current_chunk and current_size + slice_bytes + 1 > BACKFILL_CHUNK_BYTES:
                _flush()
            current_chunk.append(slice_session)
            current_size += slice_bytes + 1

    _flush()
    return len(sessions_sent_ids - dropped), chunks_sent, chunks_total - chunks_sent


@contextmanager
def _backfill_soft_stop(soft_stop_seconds: int):
    """For main()'s uploads: they stop themselves before onboard's per-tool watchdog would kill the installer."""
    global _backfill_stop_at
    _backfill_stop_at = _SCRIPT_START + soft_stop_seconds
    try:
        yield
    finally:
        _backfill_stop_at = None


def run_backfill(api_key: str, backend_url: str, user_homes: List[Tuple[str, Path]],
                 hook_source: Optional[str] = None) -> None:
    """Walk every user's Copilot CLI + VS Code transcripts and seed historical sessions.

    MDM /get_application_api_key/ returns one per-device key and attribution is
    by device, so all profiles' history is seeded under that single key — the
    same model as install, which configures every user profile."""
    if not BACKFILL_ENABLED:
        debug_print("backfill is disabled for this tool — skipping")
        return
    if os.environ.get('UNBOUND_BACKFILL_DISABLED') == '1':
        debug_print("UNBOUND_BACKFILL_DISABLED=1 — skipping backfill")
        return

    global _BACKFILL_HOOK_MODULE, _BACKFILL_HOOK_SOURCE
    if hook_source is not None:
        _BACKFILL_HOOK_MODULE = None
        _BACKFILL_HOOK_SOURCE = hook_source
    try:
        if not user_homes:
            debug_print("no user homes found — skipping backfill")
            return
        if _backfill_run_seconds_left() < BACKFILL_PUT_MIN_SECONDS + BACKFILL_START_MARGIN_SECONDS:
            # The config request and the walk come before the first chunk and are not free either.
            print("[backfill] Skipped — no time left in this run; history is sent on the next run.")
            return

        started_at = time.time()
        # Fetched once, before privileges are dropped: one call per device, not per profile.
        force_epoch, force_days = _backfill_force_config(api_key, backend_url)
        # Kept apart by whether the profile they came from is actually behind the org's
        # request. Merging them would assert force over a profile that never asked for
        # it, letting its settled sessions be reopened.
        forced_sessions = []
        sessions = []
        collected_homes: List[Tuple[str, Path]] = []
        for username, home_dir in user_homes:
            result = _run_as_user(username, _backfill_collect_sessions, home_dir,
                                  force_epoch, force_days)
            if result is None:
                # Could not read this user's home (fork/perms) — don't advance its
                # cutoff, or we'd permanently skip its history on the next run.
                continue
            user_sessions, capped, home_forced = result
            if user_sessions:
                debug_print(f"Found {len(user_sessions)} sessions for user: {username}")
                (forced_sessions if home_forced else sessions).extend(user_sessions)
            # Capped homes still have unprocessed files — leave their cutoff so the
            # overflow stays eligible on the next run.
            if not capped:
                collected_homes.append((username, home_dir))

        total = len(forced_sessions) + len(sessions)
        if not total:
            for username, home_dir in collected_homes:
                _run_as_user(username, _backfill_write_cutoff, home_dir, started_at)
            print("[backfill] No past sessions found.")
            return

        print(f"[backfill] Found {total} past sessions. Uploading (this may take a few minutes)...")
        sessions_sent = 0
        chunks_failed = 0
        out_of_time = False
        for batch, forced in ((forced_sessions, True), (sessions, False)):
            if not batch:
                continue
            try:
                sent, _, failed = _backfill_send_sessions(api_key, backend_url, batch, forced)
            except _BackfillOutOfTime as stop:
                sessions_sent += stop.args[0]
                out_of_time = True
                break
            sessions_sent += sent
            chunks_failed += failed

        if out_of_time:
            # The cutoff stays where it was, so the next run starts this history again.
            print(f"[backfill] Queued {sessions_sent} past sessions. More history remains for the next run.")
        elif sessions_sent == 0:
            print(f"[backfill] No sessions queued (all {chunks_failed} uploads failed).")
        elif chunks_failed:
            print(f"[backfill] Done — queued {sessions_sent} past sessions ({chunks_failed} chunks failed).")
        else:
            for username, home_dir in collected_homes:
                _run_as_user(username, _backfill_write_cutoff, home_dir, started_at)
            print(f"[backfill] Done — queued {sessions_sent} past sessions for processing.")
    except Exception as e:
        print(f"[backfill] Skipped due to error: {e}", file=sys.stderr)


def _vs_with_user_home(home_dir: Path, fn, *args):
    """Point Path.home() at the scanned user; under MDM this runs as SYSTEM."""
    previous = {name: os.environ.get(name) for name in ('HOME', 'USERPROFILE')}
    for name in previous:
        os.environ[name] = str(home_dir)
    try:
        return fn(*args)
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _vs_collect_for_user(home_dir: Path, seed_history: bool = False) -> Optional[Dict]:
    hook = _backfill_load_hook_module()
    if hook is None or not hasattr(hook, 'collect_visual_studio_sessions'):
        return None
    first_run = not _backfill_state_path(home_dir, VS_STATE_FILE).exists()
    days = BACKFILL_MAX_AGE_DAYS if seed_history else VS_FIRST_RUN_DAYS
    cutoff = _backfill_read_cutoff(home_dir, VS_STATE_FILE, days)
    # Pinned before delivery: the default is relative to now, so a failed sweep moves it.
    if first_run:
        _backfill_write_cutoff(home_dir, cutoff, VS_STATE_FILE)
    sessions, truncated, resume_at = _vs_with_user_home(
        home_dir, hook.collect_visual_studio_sessions, cutoff)
    return {'sessions': sessions or [], 'first_run': first_run,
            'truncated': truncated, 'resume_at': resume_at}


def run_visual_studio_sweep(api_key: str, backend_url: str,
                            user_homes: List[Tuple[str, Path]],
                            hook_source: Optional[str] = None,
                            device_serial: Optional[str] = None,
                            seed_history: bool = False) -> None:
    """Upload each user's Visual Studio conversations touched since their last sweep.

    An ordinary sweep is the only delivery those turns get, so it declares itself
    not-backfilled. The --backfill seed is the exception: it reaches a month back and
    says so. Never raises; runs at the tail of a successful install."""
    if not VS_SWEEP_ENABLED or platform.system().lower() != 'windows':
        return
    if os.environ.get('UNBOUND_VS_SWEEP_DISABLED') == '1':
        debug_print("UNBOUND_VS_SWEEP_DISABLED=1 - skipping visual studio sweep")
        return
    global _BACKFILL_HOOK_MODULE, _BACKFILL_HOOK_SOURCE
    if hook_source is not None:
        _BACKFILL_HOOK_MODULE = None
        _BACKFILL_HOOK_SOURCE = hook_source
    started_at = time.time()
    for username, home_dir in user_homes:
        # Per user, so one unreadable tree does not skip everyone after it.
        try:
            if home_dir is None:
                continue
            result = _run_as_user(username, _vs_collect_for_user, home_dir, seed_history)
            if not result or not result.get('sessions'):
                continue
            sessions = result['sessions']
            # Or the server attributes these rows to the upload key's application.
            if device_serial:
                for session in sessions:
                    session['device_serial'] = device_serial
            historical = bool(result.get('first_run') and seed_history)
            try:
                sent, _, failed = _backfill_send_sessions(
                    api_key, backend_url, sessions, backfilled=historical)
            except _BackfillOutOfTime:
                # The cutoff stays where it was, so the next sweep sends these again.
                print("[visual-studio] Out of time; the rest goes on the next run.")
                break
            # Anything not delivered must leave the cutoff where it is.
            if failed or sent < len(sessions):
                debug_print("visual studio: %d of %d session(s) delivered for %s, retrying next run"
                            % (sent, len(sessions), username))
                continue
            # A capped walk resumes past what it read, not from where it started.
            mark = started_at
            if result.get('truncated'):
                mark = result.get('resume_at')
                if not mark:
                    continue
            _run_as_user(username, _backfill_write_cutoff, home_dir, mark, VS_STATE_FILE)
            print(f"[visual-studio] Queued {sent} conversation(s) for {username}")
        except Exception as e:
            print(f"[visual-studio] Skipped {username} due to error: {e}", file=sys.stderr)


def detect_install_state() -> Optional[str]:
    """Inspect each user's ~/.copilot/hooks BEFORE it gets overwritten.
    Existence-based: these files change across versions, so content checks
    are unreliable — only file existence is trustworthy. Per user, the pair is
    the unbound.json config and the unbound.py hook script. 'fresh' (no user
    has either file), 'persisted' (at least one user has both), 'tampered' (any
    user has one but not the other), or None on any error. Tampered wins: a
    single user with an incomplete pair flags the device even if others are
    intact."""
    try:
        any_complete = False
        for _username, home_dir in get_all_user_homes():
            hooks_dir = home_dir / ".copilot" / "hooks"
            config_path = hooks_dir / "unbound.json"
            script_path = hooks_dir / "unbound.py"
            config_exists = config_path.exists()
            script_exists = script_path.exists()
            if not config_exists and not script_exists:
                continue
            if config_exists and script_exists:
                any_complete = True
            else:
                return 'tampered'
        return 'persisted' if any_complete else 'fresh'
    except Exception as e:
        debug_print(f"detect_install_state failed: {e}")
        return None


def hook_script_hash(script_path) -> Optional[str]:
    """sha256 of the hook script this run installed, so the backend can tell which
    hook version a device is running. None when absent or unreadable.

    The script sits in a user's home, and error forwarding hashes it before this run
    replaces it, so it is read as a user's file: not through a link, never a FIFO
    or device, and within a size cap."""
    try:
        return hashlib.sha256(_read_user_file(Path(script_path))).hexdigest()
    except Exception:
        return None


TOOL_NAME, TOOL_CLI = "GitHub Copilot", "copilot"
HOOK_ERROR_LOG = (".copilot/hooks/error.log", "copilot")  # this tool's log under a home, and its hook_source
# The Copilot CLI; VS Code (Copilot ships in it) or its Copilot extensions; Visual Studio (Copilot ships in
# it: the installer's instance registry, as the hook's _vs_installed reads it, and the Copilot chat log its
# sweep reads); or the JetBrains Copilot plugin: its own config (the hook and discovery read it) and its
# folder in an IDE's per-user config (the JetBrains and Google vendor folders discovery scans).
_VSCODE_MAC = ("Applications/Visual Studio Code.app", "Applications/Visual Studio Code - Insiders.app")
_COPILOT_EXTENSIONS = (".vscode/extensions/github.copilot-*", ".vscode-insiders/extensions/github.copilot-*")
_JETBRAINS_PLUGIN = tuple(f"{{root}}/{vendor}/*/plugins/github-copilot-intellij" for vendor in ("JetBrains", "Google"))
# Per OS: (machine-wide paths, paths under a home), beside the CLI's own folders.
TOOL_FOOTPRINTS = {
    "darwin": (_VSCODE_MAC, _VSCODE_MAC + _COPILOT_EXTENSIONS + (".config/github-copilot/intellij",)
               + tuple(p.format(root="Library/Application Support") for p in _JETBRAINS_PLUGIN)),
    "linux": (("usr/share/code", "usr/share/code-insiders", "usr/bin/code", "snap/bin/code",
               "var/lib/flatpak/app/com.visualstudio.code"),
              (".local/share/flatpak/app/com.visualstudio.code",) + _COPILOT_EXTENSIONS
              + (".config/github-copilot/intellij",) + tuple(p.format(root=".config") for p in _JETBRAINS_PLUGIN)),
    "windows": (("Program Files/Microsoft VS Code", "ProgramData/Microsoft/VisualStudio/Packages/_Instances/*"),
                ("AppData/Local/Programs/Microsoft VS Code", "AppData/Local/Programs/Microsoft VS Code Insiders",
                 "AppData/Local/Temp/VSGitHubCopilotLogs/*_VSGitHubCopilot.chat.log",
                 "AppData/Local/github-copilot/intellij") + _COPILOT_EXTENSIONS
                + tuple(p.format(root="AppData/Roaming") for p in _JETBRAINS_PLUGIN)),
}

# --- Whether the tool is installed (WEB-6392) ---------------------------------------------
# For the setup/complete status only: a tool with none of its files on disk is reported skipped,
# "<Tool> is not installed", and its config is written all the same. Existence checks only (and
# ~/.npmrc, read without following a link, for its prefix); a check that fails counts as installed.
# Every tool's MDM script runs on its own, so each one carries this same code with its own
# footprints, kept equal by tests/test_tool_installed.py; the unbound-hook binary calls it too.
_UNIX_HOME_CLI_DIRS = (
    ".local/bin", ".bun/bin", ".npm-global/bin", ".nvm/versions/node/*/bin", ".volta/bin",
    ".local/share/fnm/node-versions/*/installation/bin", ".fnm/node-versions/*/installation/bin",
    ".asdf/shims", ".local/share/mise/shims", ".local/share/mise/installs/*/*/bin",
    ".nodenv/shims", ".nodenv/versions/*/bin", ".yarn/bin", ".config/yarn/global/node_modules/.bin")
# Where a CLI lands, per OS: (machine-wide folders, folders under a user's home).
_CLI_DIRS = {
    "darwin": (("opt/homebrew/bin", "usr/local/bin", "opt/local/bin"), _UNIX_HOME_CLI_DIRS + ("Library/pnpm",)),
    "linux": (("usr/local/bin", "usr/bin", "snap/bin", "var/lib/flatpak/exports/bin"),
              _UNIX_HOME_CLI_DIRS + (".local/share/pnpm", ".local/share/flatpak/exports/bin")),
    "windows": (("ProgramData/chocolatey/bin", "Program Files/nodejs"),
                ("AppData/Roaming/npm", "AppData/Local/pnpm", "AppData/Local/Volta/bin", "AppData/Roaming/nvm/*",
                 "scoop/shims", ".local/bin", ".bun/bin")),
}
_CLI_SUFFIXES = {"windows": ("", ".exe", ".cmd", ".ps1")}


def _install_root(system: str) -> Path:
    return Path((os.environ.get("SystemDrive") or "C:") + "\\") if system == "windows" else Path("/")


def _found(root: Path, relpath: str) -> bool:
    """Something is at relpath; a place that can't be looked at counts as found."""
    try:
        return any(root.glob(relpath)) if "*" in relpath else (root / relpath).exists()
    except OSError:
        return True


def _npmrc_cli_dir(home: Path, system: str) -> Optional[Path]:
    """Where npm puts CLIs for a prefix the user set in ~/.npmrc, or None."""
    try:
        fd = os.open(str(home / ".npmrc"), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        text = os.read(fd, 65536).decode("utf-8", "replace")
    except OSError:
        return None
    finally:
        os.close(fd)
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() == "prefix":
            value = value.strip().strip("\"'")
            for token in ("${HOME}", "$HOME"):
                value = value.replace(token, str(home))
            if value.startswith("~/"):
                value = str(home) + value[1:]
            if not os.path.isabs(value):
                return None
            return Path(value) if system == "windows" else Path(value) / "bin"
    return None


def tool_installed(user_homes, system: Optional[str] = None, machine_root: Optional[Path] = None) -> bool:
    """Whether any of this tool's footprints is on the machine or in a user's home."""
    try:
        system = system or platform.system().lower()
        root = machine_root if machine_root is not None else _install_root(system)
        machine_dirs, home_dirs = _CLI_DIRS.get(system, ((), ()))
        machine_files, home_files = TOOL_FOOTPRINTS.get(system, ((), ()))
        names = [TOOL_CLI + suffix for suffix in _CLI_SUFFIXES.get(system, ("",))]
        machine = [f"{d}/{n}" for d in machine_dirs for n in names] + list(machine_files)
        per_home = [f"{d}/{n}" for d in home_dirs for n in names] + list(home_files)
        if any(_found(root, rel) for rel in machine):
            return True
        for _, home in user_homes:
            if home is None:
                continue
            npm_dir = _npmrc_cli_dir(Path(home), system)
            if any(_found(Path(home), rel) for rel in per_home) or (
                    npm_dir is not None and any(_found(npm_dir, n) for n in names)):
                return True
        return False
    except Exception:
        return True


# --- Stuck hook errors (WEB-6392) -----------------------------------------------------------
# A hook reports an error to the gateway at most once a minute and never retries, so the rest wait in
# its error.log. Each run sends this tool's entries (HOOK_ERROR_LOG) newer than the last one forwarded,
# per home and with that home's own key, as the unbound-hook binary does on a Mac. Every tool's MDM script
# runs on its own, so each one carries this same code, kept equal by tests/test_mdm_hook_errors.py.
# Beside each error.log: "<timestamp> <n>", the newest entry the gateway accepted and how many entries
# stamped exactly then were sent (two can share a stamp, and a request can end between them).
FORWARDED_STATE_NAME = ".error_log_forwarded"
HOOK_ERRORS_PER_REQUEST = 10  # the gateway takes at most ten
# error.log is the user's to write: per home, a run sends at most the newest 25 (what a hook keeps) and
# nothing older than a week, so a flooded or first-seen log costs at most three requests.
HOOK_ERRORS_PER_RUN = 25
HOOK_ERROR_MAX_AGE = timedelta(days=7)
# Sentry groups by category: forwarded entries group together, apart from the hook's live reports.
FORWARDED_ERROR_CATEGORY = "forwarded_error_log"
HOOK_ERROR_TIMEOUT_SECONDS = 5  # forwarding must never hold setup up
HOOK_ERROR_USER_TIMEOUT = 30  # a step run as the user, who can pause it, ends after this
_HOOK_ERROR_LINE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})): (.*)$")
_USER_FILE_MAX_BYTES = 4 * 1024 * 1024
# A user's file: never followed if it is a link, never waited on if it is a FIFO, never text-mode on Windows.
_USER_FILE_FLAGS = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
_BEARER = re.compile(r"""(?i)\b(Bearer|(?:Proxy-)?Authorization\s*[:=]\s*"?Basic)\s+[^\s"',;]+""")
_NAMED_SECRET = re.compile(r"""(?i)\b([A-Za-z0-9_-]*(?:api[_-]?key|token|secret|password|passwd))("?\s*[:=]\s*"?)([^\s"',;&}]+)""")
_URL_SECRET = re.compile(r"(?i)([?&](?:key|token|api_key|access_token|sig|signature)=)[^&\s\"]+")
_VENDOR_KEY = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{10,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")


def _log_time(text):
    """An entry's timestamp as an aware datetime (hooks write UTC 'Z' or local time with its offset), else None."""
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else None


def _refuse_links_on_the_way(path: Path) -> None:
    """Windows: SYSTEM opens a user's path itself, so a link or junction anywhere on it is refused before the
    open, and _refuse_if_redirected checks the opened file after it. A part not made yet is skipped."""
    if os.name != "nt":
        return
    path = Path(os.path.abspath(str(path)))
    for part in (path, *path.parents):
        try:
            st = os.lstat(part)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400:  # a reparse point
            raise OSError(f"{part} is a link or junction")


def _refuse_if_redirected(fd: int, path: Path) -> None:
    """Windows has no O_NOFOLLOW, and SYSTEM opens a user's files itself: the file opened must be the one at
    the path asked for, with no link or junction anywhere on the way. Closes fd and raises OSError if not."""
    if os.name != "nt":
        return
    import ctypes
    import msvcrt
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetFinalPathNameByHandleW.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
    kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    kernel32.GetLongPathNameW.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
    kernel32.GetLongPathNameW.restype = wintypes.DWORD

    def plain(name):
        return "\\\\" + name[8:] if name.startswith("\\\\?\\UNC\\") else name[4:] if name.startswith("\\\\?\\") else name

    final, asked = ctypes.create_unicode_buffer(32768), ctypes.create_unicode_buffer(32768)
    got = kernel32.GetFinalPathNameByHandleW(msvcrt.get_osfhandle(fd), final, len(final), 0)
    # The path asked for in its long form (a temp folder is often given as C:\\Users\\RUNNER~1\\...).
    wanted = kernel32.GetLongPathNameW(os.path.abspath(str(path)), asked, len(asked))
    # A hard link has no other path to find, so a file with more than one name is refused as well.
    if not (0 < got < len(final) and 0 < wanted < len(asked) and os.fstat(fd).st_nlink == 1
            and os.path.normcase(plain(final.value)) == os.path.normcase(plain(asked.value))):
        os.close(fd)
        raise OSError(f"{path} is reached through a link or junction")


def _read_user_file(path: Path) -> bytes:
    """A user's regular file, whole and within _USER_FILE_MAX_BYTES. Raises OSError for anything else."""
    _refuse_links_on_the_way(path)
    fd = os.open(str(path), os.O_RDONLY | _USER_FILE_FLAGS)
    _refuse_if_redirected(fd, path)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(f"{path} is not a regular file")
    with os.fdopen(fd, "rb") as f:
        data = f.read(_USER_FILE_MAX_BYTES + 1)
    if len(data) > _USER_FILE_MAX_BYTES:
        raise OSError(f"{path} is larger than {_USER_FILE_MAX_BYTES} bytes")
    return data


def _read_user_file_tail(path: Path, max_bytes: int) -> bytes:
    """A user's regular file's last max_bytes, from a whole line on: a long log is read from its end."""
    _refuse_links_on_the_way(path)
    fd = os.open(str(path), os.O_RDONLY | _USER_FILE_FLAGS)
    _refuse_if_redirected(fd, path)
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        os.close(fd)
        raise OSError(f"{path} is not a regular file")
    with os.fdopen(fd, "rb") as f:
        if st.st_size <= max_bytes:
            return f.read(max_bytes)
        f.seek(st.st_size - max_bytes)
        data = f.read(max_bytes)
    return data.split(b"\n", 1)[1] if b"\n" in data else b""


def _replace_user_file(path: Path, data: bytes) -> None:
    """Write data (0600) beside path and rename it over: a link or FIFO there is replaced, not written
    through, and a failed write leaves the old file in place. Windows goes through _replace_user_file_nt."""
    if os.name == "nt":
        return _replace_user_file_nt(path, data)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    _refuse_links_on_the_way(tmp)
    if os.path.lexists(tmp):
        tmp.unlink()
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | _USER_FILE_FLAGS, 0o600)
    try:
        _refuse_if_redirected(fd, tmp)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _replace_user_file_nt(path: Path, data: bytes) -> None:
    """Windows, where SYSTEM writes a user's file itself: the folder is opened and checked first, the temporary
    file is created new in it and checked, and the rename goes by handle into that same opened folder, so a
    link or junction swapped in after a check can't move the write anywhere else. A failure deletes the
    temporary file by its handle and leaves the old file in place."""
    import ctypes
    import msvcrt
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                     wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.GetFinalPathNameByHandleW.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
    kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    kernel32.GetLongPathNameW.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
    kernel32.GetLongPathNameW.restype = wintypes.DWORD
    kernel32.SetFileInformationByHandle.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    kernel32.SetFileInformationByHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    # kernel32's FileRenameInfo makes the name a full path, which a RootDirectory then rejects (error 87), so the
    # rename goes to ntdll, which takes the name relative to the folder handle as given.
    ntdll = ctypes.WinDLL("ntdll")
    ntdll.NtSetInformationFile.argtypes = (wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, wintypes.ULONG,
                                           ctypes.c_int)
    ntdll.NtSetInformationFile.restype = wintypes.LONG
    ntdll.RtlNtStatusToDosError.argtypes = (wintypes.LONG,)
    ntdll.RtlNtStatusToDosError.restype = wintypes.ULONG
    invalid = wintypes.HANDLE(-1).value

    def plain(name):
        return "\\\\" + name[8:] if name.startswith("\\\\?\\UNC\\") else name[4:] if name.startswith("\\\\?\\") else name

    def is_at(handle, asked):
        final, long_asked = ctypes.create_unicode_buffer(32768), ctypes.create_unicode_buffer(32768)
        got = kernel32.GetFinalPathNameByHandleW(handle, final, len(final), 0)
        wanted = kernel32.GetLongPathNameW(asked, long_asked, len(long_asked))
        return (0 < got < len(final) and 0 < wanted < len(long_asked)
                and os.path.normcase(plain(final.value)) == os.path.normcase(plain(long_asked.value)))

    class _Disposition(ctypes.Structure):
        _fields_ = [("DeleteFile", wintypes.BOOLEAN)]

    class _IoStatus(ctypes.Structure):
        _fields_ = [("Status", ctypes.c_void_p), ("Information", ctypes.c_size_t)]

    class _Rename(ctypes.Structure):
        _fields_ = [("ReplaceIfExists", wintypes.DWORD), ("RootDirectory", wintypes.HANDLE),
                    ("FileNameLength", wintypes.DWORD), ("FileName", ctypes.c_wchar * (len(path.name) + 1))]

    folder = os.path.abspath(str(path.parent))
    # FILE_TRAVERSE | FILE_ADD_FILE | FILE_READ_ATTRIBUTES | SYNCHRONIZE, a link on the way followed so the check sees it.
    folder_handle = kernel32.CreateFileW(folder, 0x20 | 0x2 | 0x80 | 0x100000, 0x7, None, 3, 0x02000000, None)
    if folder_handle in (None, invalid):
        raise ctypes.WinError(ctypes.get_last_error())
    fd, renamed = None, False
    try:
        if not is_at(folder_handle, folder):
            raise OSError(f"{path.parent} is reached through a link or junction")
        tmp = os.path.join(folder, f".{path.name}.{os.getpid()}.{os.urandom(4).hex()}.tmp")
        # GENERIC_WRITE | DELETE | FILE_READ_ATTRIBUTES, CREATE_NEW, never opened through a link already there.
        handle = kernel32.CreateFileW(tmp, 0x40000000 | 0x10000 | 0x80, 0x7, None, 1, 0x80 | 0x00200000, None)
        if handle in (None, invalid):
            raise ctypes.WinError(ctypes.get_last_error())
        fd = msvcrt.open_osfhandle(handle, os.O_WRONLY | getattr(os, "O_BINARY", 0))
        if not is_at(handle, tmp):
            raise OSError(f"{tmp} is reached through a link or junction")
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        rename = _Rename(1, folder_handle, len(path.name) * 2, path.name)
        status = ntdll.NtSetInformationFile(handle, ctypes.byref(_IoStatus()), ctypes.byref(rename),
                                            ctypes.sizeof(rename), 10)  # FileRenameInformation, relative to the folder
        if status != 0:
            raise ctypes.WinError(ntdll.RtlNtStatusToDosError(status))
        renamed = True
    finally:
        if fd is not None:
            if not renamed:
                disposition = _Disposition(True)
                kernel32.SetFileInformationByHandle(msvcrt.get_osfhandle(fd), 4, ctypes.byref(disposition),
                                                    ctypes.sizeof(disposition))  # FileDispositionInfo
            os.close(fd)
        kernel32.CloseHandle(folder_handle)


def _forwarded_place(log: Path):
    """(timestamp, how many entries stamped then were sent, their digests or None) from the state file;
    (None, 0, None) for none. Without digests (written before them) the count alone says which were sent,
    and a bare timestamp means every entry stamped then was."""
    try:
        parts = _read_user_file(log.with_name(FORWARDED_STATE_NAME)).decode().split()
    except (OSError, UnicodeDecodeError):
        return None, 0, None
    last = _log_time(parts[0]) if parts else None
    sent_then = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else float("inf")
    digests = parts[2].split(",") if len(parts) == 3 and parts[1].isdigit() else None
    return (last, sent_then, digests) if last else (None, 0, None)


def _unsent_hook_errors(log: Path) -> list:
    """Runs as the home's user: the newest HOOK_ERRORS_PER_RUN entries after the last one forwarded and
    newer than HOOK_ERROR_MAX_AGE, oldest first. Each carries the 'state' to save once it is sent."""
    floor = datetime.now(timezone.utc) - HOOK_ERROR_MAX_AGE
    last, sent_then, sent_digests = _forwarded_place(log)
    parsed = []
    for line in _read_user_file_tail(log, _USER_FILE_MAX_BYTES).decode("utf-8", "replace").splitlines():
        match = _HOOK_ERROR_LINE.match(line)
        if not match:  # a message's own later lines (a traceback); they go with the entry they follow
            if parsed:
                parsed[-1]["message"] = (parsed[-1]["message"] + "\n" + line)[:2000]
            continue
        parsed.append({"timestamp": match.group(1), "message": match.group(2)[:2000],
                       "category": FORWARDED_ERROR_CATEGORY})
    # Entries stamped with the saved time are told apart by digest: the hook keeps only its last 25, so
    # rotation can drop a sent one and leave a count that no longer lines up.
    unmatched = list(sent_digests or ())
    entries, seen_then, kept_then = [], 0, []
    for entry in parsed:
        when = _log_time(entry["timestamp"])
        if when is None or when <= floor or (last is not None and when < last):
            continue
        if last is not None and when == last:
            digest = _entry_digest(entry["message"])
            if sent_digests is not None:
                if digest in unmatched:
                    unmatched.remove(digest)
                    kept_then.append(digest)
                    continue  # sent already
            else:
                seen_then += 1
                if seen_then <= sent_then:
                    kept_then.append(digest)
                    continue  # sent already, by the count a place without digests carries
        entries.append((when, entry))
    entries.sort(key=lambda entry: entry[0])  # stable: entries sharing a stamp keep the log's order
    chosen = entries[-HOOK_ERRORS_PER_RUN:]
    for i, (when, entry) in enumerate(chosen):
        stamped = [e for other, e in chosen[:i + 1] if other == when]
        earlier = kept_then if when == last else []
        digests = earlier + [_entry_digest(e["message"]) for e in stamped]
        entry["state"] = f"{entry['timestamp']} {len(digests)} {','.join(digests)}"
    return [entry for _, entry in chosen]


def _entry_digest(message: str) -> str:
    """A short digest that tells one sent entry from another stamped at the same time."""
    return hashlib.sha256(message.encode("utf-8", "replace")).hexdigest()[:12]


def _save_forwarded(log: Path, state: str) -> bool:
    """Runs as the home's user."""
    _replace_user_file(log.with_name(FORWARDED_STATE_NAME), state.encode("utf-8"))
    return True


def _redact_hook_error(message: str, secrets) -> str:
    """The home's own keys, then common credential shapes, each value replaced and its name kept."""
    for secret in secrets:
        if secret:
            message = message.replace(secret, "[REDACTED]")
    message = _BEARER.sub(lambda found: ("Bearer" if found.group(1).lower() == "bearer" else found.group(1)) + " [REDACTED]",
                          message)
    message = _NAMED_SECRET.sub(r"\1\2[REDACTED]", message)
    message = _URL_SECRET.sub(r"\1[REDACTED]", message)
    return _VENDOR_KEY.sub("[REDACTED]", message)


def _post_hook_json(url, body, headers, seconds=None):
    """POST a JSON body (the system trust store, as every call here uses). Returns (http status,
    response bytes); status 0 when nothing came back. Never raises. seconds defaults to HOOK_ERROR_TIMEOUT_SECONDS.
    The headers carry the key, and any local
    user can read a process's argv, so they go to curl in a 0600 file (-H @file) that is removed afterwards."""
    header_file = None
    try:
        headers = {"Content-Type": "application/json", **headers}
        data = json.dumps(body).encode("utf-8")
        answer, seconds = _nscurl_first(url, "POST", headers, data, seconds or HOOK_ERROR_TIMEOUT_SECONDS, once=True)
        if answer:
            return answer
        fd, header_file = tempfile.mkstemp(prefix=".unbound-headers.")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("".join(f"{name}: {value}\n" for name, value in headers.items()))
        cmd = ["curl", "-sS", "-m", str(seconds), "-X", "POST", "-w", "\n%{http_code}",
               "-H", f"@{header_file}", "--data-binary", "@-", "--", url]
        result = subprocess.run(cmd, input=data, capture_output=True, timeout=seconds + 3)
        answer, _, code = (result.stdout or b"").rpartition(b"\n")
        return int(code.strip() or 0), answer
    except Exception:
        return 0, b""
    finally:
        if header_file:
            try:
                os.unlink(header_file)
            except OSError:
                pass


def _post_hook_errors(url, api_key, hook_source, hook_sha, batch, secrets=()) -> str:
    """The hook's own request shape and auth. 'sent' when the gateway took them; 'down' when it gave no
    answer or a 5xx; 'refused' when it answered no. It refuses only a key (200 with success false, or a
    4xx), never an entry, so a refusal is about this home's key and not about what the log holds."""
    errors = [{**{k: v for k, v in entry.items() if k != "state"},
               "message": _redact_hook_error(entry["message"], (api_key, *secrets))}
              for entry in batch]
    code, answer = _post_hook_json(url, {"errors": errors, "hook_source": hook_source, "hook_sha": hook_sha},
                                   {"Authorization": f"Bearer {api_key}"})
    if code <= 0 or code >= 500:
        return "down"
    try:
        taken = 200 <= code < 300 and json.loads(answer.decode("utf-8")).get("success") is True
    except (ValueError, AttributeError):
        taken = False
    return "sent" if taken else "refused"


def _writable_dir(path: Path) -> bool:
    """Runs as the home's user: the forwarded place can be saved in this folder."""
    return os.access(path, os.W_OK | os.X_OK)


def _home_device_key(home: Path):
    """Runs as the home's user: (the key its hooks report errors with, every key in ~/.unbound/config.json
    to redact), or None before setup first wrote it."""
    try:
        config = json.loads(_read_user_file(home / ".unbound" / "config.json").decode("utf-8"))
    except (OSError, ValueError):
        return None
    # The hooks read only device_token, so their errors are this key's.
    if not isinstance(config, dict):
        return None
    key = config.get("device_token")
    secrets = tuple(v for v in (config.get("api_key"), config.get("device_token")) if isinstance(v, str) and v)
    return (key, secrets) if isinstance(key, str) and key else None


def _forward_home_errors(username, log, send):
    """(entries sent, 'sent' or the verdict that stopped it, whether every unsent entry went out). The place
    is saved after each accepted request; where it can't be saved nothing more is sent, or every run would
    send the same entries again."""
    if _run_as_user(username, _writable_dir, log.parent, _timeout=HOOK_ERROR_USER_TIMEOUT) is not True:
        print(f"[errors] {log} skipped: its forwarded place can't be saved beside it")
        return 0, "sent", False
    entries = _run_as_user(username, _unsent_hook_errors, log, _timeout=HOOK_ERROR_USER_TIMEOUT)
    if entries is None:
        return 0, "sent", False
    for start in range(0, len(entries), HOOK_ERRORS_PER_REQUEST):
        batch = entries[start:start + HOOK_ERRORS_PER_REQUEST]
        verdict = send(batch)
        if verdict != "sent":
            return start, verdict, False
        if _run_as_user(username, _save_forwarded, log, batch[-1]["state"], _timeout=HOOK_ERROR_USER_TIMEOUT) is not True:
            print(f"[errors] {log}: forwarded place not saved; the rest waits for the next run")
            return start + len(batch), "sent", False
    return len(entries), "sent", True


def forward_hook_errors(user_homes, gateway_url, hook_path) -> list:
    """Forward every home's unsent error.log entries for this tool, with that home's own key, before this run
    changes anything. A gateway that is down ends forwarding for the run, so it costs one short timeout; a
    refused key is that home's own and skips only that home. Either way nothing is marked sent, and the next
    run retries. Never raises. Returns the (username, log) of every log not fully sent."""
    relpath, hook_source = HOOK_ERROR_LOG
    unsent, sent, down = [], 0, False
    try:
        hook_sha = (hook_script_hash(hook_path) or "unknown")[:12]
        url = gateway_url.rstrip("/") + "/v1/hooks/errors"
        for username, home_dir in user_homes:
            log = Path(home_dir) / relpath if home_dir is not None else None
            if log is None or not os.path.lexists(log):
                continue
            found = None if down else _run_as_user(username, _home_device_key, Path(home_dir),
                                                   _timeout=HOOK_ERROR_USER_TIMEOUT)
            if not found:
                unsent.append((username, log))  # the gateway is down, or no hook here has a key yet
                continue
            api_key, secrets = found
            count, verdict, done = _forward_home_errors(
                username, log, lambda batch: _post_hook_errors(url, api_key, hook_source, hook_sha, batch, secrets))
            sent += count
            if not done:
                unsent.append((username, log))
            if verdict == "refused":
                print(f"[errors] {TOOL_NAME} hook errors in {home_dir} not forwarded (key refused); the next run retries")
            elif verdict == "down":
                down = True
                print(f"[errors] {TOOL_NAME} hook errors not forwarded (gateway down); the next run retries")
    except Exception as e:
        print(f"[errors] {TOOL_NAME} hook errors not forwarded: {e}")
    if sent:
        print(f"[errors] forwarded {sent} {TOOL_NAME} hook errors")
    return unsent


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


def notify_setup_complete(api_key: str, tool_type: str, backend_url: str = "https://backend.getunbound.ai", install_state: Optional[str] = None, serial_number: Optional[str] = None,
                          hook_hash: Optional[str] = None, install_mode: Optional[str] = None,
                          status: Optional[str] = None, reason: Optional[str] = None,
                          written_to: Optional[str] = None, removal: Optional[dict] = None):
    """Notify backend how tool setup ended; True on a 2xx. Never fails the setup. status is configured, skipped or
    deferred; left out, the backend reads configured, as from older installers."""
    try:
        url = f"{backend_url.rstrip('/')}/api/v1/setup/complete/"
        body = {"tool_type": tool_type, "managed": True}
        if install_state is not None:
            body["install_state"] = install_state
        if serial_number is not None:
            body["serial_number"] = serial_number
        if hook_hash is not None:
            body["hook_hash"] = hook_hash
        if install_mode is not None:
            body["install_mode"] = install_mode
        for key, value in (("status", status), ("reason", reason), ("written_to", written_to)):
            if value is not None:
                body[key] = str(value)[:500]  # the backend's limit
        if removal is not None:
            body["removal"] = removal  # the receipt an earlier MDM clear left
        # The key goes to curl in a 0600 header file: any local user can read a process's arguments.
        code, _ = _post_hook_json(url, body, {"X-API-KEY": api_key}, seconds=10)
        debug_print("Setup completion notification sent")
        return 200 <= code < 300
    except Exception as e:
        debug_print(f"Could not notify backend: {e}")
        return False


# ── Copilot OTLP export ──────────────────────────────────────────────────────
# Copilot Chat reports each turn's model and token counts over OpenTelemetry.
# Pointing its exporter at the gateway is what makes Copilot cost and usage
# accurate; without it we only have what the hook can read off disk after the
# turn, which the tool writes seconds late.
#
# Configured through Copilot's managed settings now (configure_managed_telemetry).
# The keys below are what earlier versions wrote into each user's VS Code settings;
# the managed file outranks them, so they are only ever cleared.
OTEL_SETTING_KEYS = (
    "github.copilot.chat.otel.enabled",
    "github.copilot.chat.otel.exporterType",
    "github.copilot.chat.otel.otlpEndpoint",
    "github.copilot.chat.otel.headers",
    "github.copilot.chat.otel.captureContent",
)

_JSONC_TRAILING_COMMA_RE = re.compile(
    r'"(?:\\.|[^"\\])*"'   # string literal (preserved)
    r'|,(?=\s*[}\]])',     # trailing comma (dropped; brace left via lookahead)
    re.DOTALL,
)


def _jsonc_spans(text: str):
    """(start, end, is_comment) for every string literal and comment, in order.

    Scanned rather than matched: a regex for block comments backtracks badly on a
    run of unterminated `/*`, which is reachable from any user's settings file.
    """
    spans = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n:
                if text[j] == '\\':
                    j += 2
                    continue
                if text[j] == '"':
                    j += 1
                    break
                j += 1
            else:
                j = n
            spans.append((i, min(j, n), False))
            i = min(j, n)
        elif c == '/' and i + 1 < n and text[i + 1] == '/':
            j = i + 2
            while j < n and text[j] not in '\n\r':
                j += 1
            spans.append((i, j, True))
            i = j
        elif c == '/' and i + 1 < n and text[i + 1] == '*':
            j = text.find('*/', i + 2)
            j = n if j < 0 else j + 2
            spans.append((i, j, True))
            i = j
        else:
            i += 1
    return spans


def _strip_jsonc(text: str) -> str:
    """VS Code settings are JSONC: comments and trailing commas are legal there."""
    out, prev = [], 0
    for start, end, is_comment in _jsonc_spans(text):
        if is_comment:
            out.append(text[prev:start])
            prev = end
    out.append(text[prev:])
    return _JSONC_TRAILING_COMMA_RE.sub(
        lambda m: m.group(0) if m.group(0).startswith('"') else '', "".join(out))


def _within_home(directory: Path, home: Path) -> bool:
    """True when `directory` still resolves inside `home`, junctions followed."""
    try:
        return home.resolve(strict=False) in directory.resolve(strict=False).parents
    except OSError:
        return False


def vscode_user_dirs(home: Optional[Path] = None) -> List[Path]:
    """Existing VS Code user-settings directories for `home`.

    Only ones that exist: these settings are application-scoped, so creating a
    directory for an editor that is not installed just leaves dead config behind.
    """
    home = home or Path.home()
    system = platform.system()
    if system == "Windows":
        base = home / "AppData" / "Roaming"
    elif system == "Darwin":
        base = home / "Library" / "Application Support"
    else:
        base = home / ".config"
    # Checked here and again immediately before the rename: a junction or symlink on the
    # directory satisfies is_dir(), and on Windows the elevated MDM run has no privilege
    # drop, so discovery alone cannot bind the write that happens later.
    return [d for d in (base / "Code" / "User", base / "Code - Insiders" / "User")
            if d.is_dir() and _within_home(d, home)]


def _write_settings(settings_path: Path, updates: Dict[str, Any], home: Path) -> bool:
    """Apply `updates` to one settings.json. A value of None removes the key.

    Rewritten from the parsed document, so comments and layout in the file do not
    survive. Accepted: this is config the installer owns, and a dict also makes a
    duplicate or nested copy of one of these keys impossible to confuse for ours.
    """
    if settings_path.is_symlink():
        # Never write through a link: the MDM and binary paths reach every user's
        # home, and Windows grants no privilege drop to make that safe.
        print(f"⚠️  {settings_path} is a symlink; leaving it alone")
        return False

    current: Dict[str, Any] = {}
    if settings_path.exists():
        text = _read_settings_text(settings_path)
        if text is None:
            print(f"⚠️  Could not read {settings_path}; leaving it alone")
            return False
        if text.strip():
            parsed = _parse_jsonc_or_none(text)
            if not isinstance(parsed, dict):
                print(f"⚠️  {settings_path} is not a JSON object; leaving it alone")
                return False
            current = parsed

    for key, value in updates.items():
        if value is None:
            current.pop(key, None)
        else:
            current[key] = value
    merged = json.dumps(current, indent=2)

    try:
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        # Staged beside the target and renamed over it: a direct write truncates first,
        # so an interrupted one would leave the user with no settings at all.
        handle_fd, staged = tempfile.mkstemp(dir=str(settings_path.parent),
                                             prefix=".unbound-", suffix=".json")
        try:
            with os.fdopen(handle_fd, "w", encoding="utf-8") as handle:
                handle.write(merged)
            if os.name == "posix":
                # Owner-only whether or not the file existed: it now carries the API key.
                os.chmod(staged, 0o600)
            # Rechecked against the moment of the write, not of discovery: on Windows
            # nothing drops privileges, so the directory could have become a junction.
            if not _within_home(settings_path.parent, home):
                raise OSError(f"{settings_path.parent} no longer resolves inside the home")
            os.replace(staged, settings_path)
        except BaseException:
            try:
                os.unlink(staged)
            except OSError:
                pass
            raise
        return True
    except OSError as e:
        print(f"⚠️  Could not write {settings_path}: {e}")
        return False


# VS Code settings are a few KB; anything this large is not a settings file, and
# the comment scanners should not be handed unbounded input from a user's home.
MAX_SETTINGS_BYTES = 1024 * 1024


def _read_settings_text(path: Path) -> Optional[str]:
    """Settings text, or None if it cannot be read as text.

    Opened by descriptor, not by path: a FIFO reports size 0, so a stat-first cap never
    fires and the read blocks the install for every later profile. O_NOFOLLOW keeps a
    symlinked leaf from redirecting the read, and utf-8-sig accepts the BOM VS Code
    writes, while UnicodeDecodeError is a ValueError an OSError-only guard would miss.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        handle_fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(handle_fd).st_mode):
            print(f"⚠️  {path} is not a regular file; leaving it alone")
            return None
        chunks = []
        remaining = MAX_SETTINGS_BYTES + 1
        while remaining > 0:
            chunk = os.read(handle_fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        if len(data) > MAX_SETTINGS_BYTES:
            print(f"⚠️  {path} is too large to merge; leaving it alone")
            return None
        return data.decode("utf-8-sig")
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    finally:
        os.close(handle_fd)


def _parse_jsonc_or_none(text: str):
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    try:
        return json.loads(_strip_jsonc(text))
    except (json.JSONDecodeError, TypeError):
        return None


SYNC_IGNORE_KEY = "settingsSync.ignoredSettings"
OTEL_HEADERS_KEY = "github.copilot.chat.otel.headers"


def _sync_ignore_list(settings_path: Path):
    """settingsSync.ignoredSettings with our header entry removed.

    Earlier versions added it, because Settings Sync uploads user settings by default
    and would have carried the key off the machine. The exporter is configured through
    managed settings now, so this only takes our entry back out. The user's own entries
    stay, and None is how VS Code clears the list once nothing is left.
    """
    text = _read_settings_text(settings_path) if settings_path.exists() else None
    current = _parse_jsonc_or_none(text) if text else None
    existing = current.get(SYNC_IGNORE_KEY) if isinstance(current, dict) else None
    items = [i for i in existing if isinstance(i, str)] if isinstance(existing, list) else []
    return [i for i in items if i != OTEL_HEADERS_KEY] or None


def _is_secure_endpoint(url: str) -> bool:
    """https, or a loopback collector, which is how a local OTLP setup is tested."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "https":
        return True
    return parsed.scheme == "http" and (parsed.hostname or "").lower() in (
        "localhost", "127.0.0.1", "::1")


# Copilot reads managed settings from here, and this is a root-owned system path,
# which is why only the MDM installer configures the exporter. Precedence runs
# MDM > server-managed > file-based > user settings, so this outranks anything a
# developer sets in their own editor.
def managed_settings_path() -> Optional[Path]:
    """Where this OS reads Copilot's managed settings, or None if unsupported."""
    system = platform.system().lower()
    if system == "darwin":
        parent = Path("/Library/Application Support/GitHubCopilot")
    elif system == "linux":
        parent = Path("/etc/github-copilot")
    elif system == "windows":
        parent = Path(os.environ.get("ProgramFiles") or r"C:\Program Files") / "GitHubCopilot"
    else:
        return None
    return parent / "managed-settings.json"


def _read_managed_settings(target: Path):
    """The file's current contents, {} when absent, or None when unusable.

    None means leave it alone: overwriting a file we cannot parse would drop an
    administrator's settings we never got to see.
    """
    if not target.exists():
        return {}
    try:
        current = json.loads(target.read_text(encoding="utf-8-sig"))
    except (json.JSONDecodeError, OSError, ValueError) as e:
        print(f"⚠️  Could not read {target}: {e}")
        return None
    if not isinstance(current, dict):
        print(f"⚠️  {target} is not a JSON object")
        return None
    return current


def _managed_dir_is_trustworthy(parent: Path) -> bool:
    """Whether a write into this directory can be trusted not to be redirected.

    Owned by whoever is writing, which is root at install time, and writable by nobody
    else. A directory anyone else can write to lets them plant a symlink for root to
    write through, so the install refuses rather than tries to harden it."""
    if os.name != "posix":
        return True
    try:
        info = parent.stat()
    except OSError:
        return False
    return (info.st_uid == os.geteuid()
            and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH))


def _write_managed_settings(target: Path, data) -> None:
    """Replace the file in one step, so Copilot never reads a half-written one."""
    target.parent.mkdir(parents=True, exist_ok=True)
    if not _managed_dir_is_trustworthy(target.parent):
        raise OSError(f"{target.parent} is owned or writable by another account")
    # mkstemp, not a fixed name: it opens O_EXCL with a random name, so a symlink
    # planted at a predictable staging path cannot be written through as root.
    handle_fd, staged = tempfile.mkstemp(dir=str(target.parent),
                                         prefix=".unbound-", suffix=".json")
    try:
        with os.fdopen(handle_fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, indent=2) + "\n")
        # Readable by the signed-in user because that is who Copilot runs as, and not
        # group- or world-writable, which is what the loader enforces. See the docstring
        # for why the key it carries is acceptable at this mode.
        os.chmod(staged, 0o644)
        os.replace(staged, str(target))
    except Exception:
        # Never leave a half-written staging file beside the settings Copilot reads.
        try:
            os.unlink(staged)
        except OSError:
            pass
        raise


def configure_managed_telemetry(api_key: str,
                                gateway_url: str = DEFAULT_GATEWAY_URL,
                                path: Optional[Path] = None) -> bool:
    """Point Copilot's OTLP exporter at the gateway for every user on the device.

    Only the telemetry block is ours: anything else in the file is an administrator's
    and is preserved.

    The file carries the device's API key at 0644, which is deliberate and reviewed.
    Copilot runs as the signed-in user and has no per-user managed path, so a mode it
    cannot read means no telemetry at all. These are single-user devices, so there is
    no second local account to read it, and the key is per device rather than per user:
    every Copilot user on the machine already held the same value in their own settings.
    """
    endpoint = f"{normalize_url(gateway_url).rstrip('/')}/otel"
    if not _is_secure_endpoint(endpoint):
        # The key travels on every turn as a header; a plaintext endpoint would put it
        # on the wire each time.
        print(f"⚠️  Gateway URL is not https ({endpoint}); skipping Copilot telemetry export")
        return False

    target = path or managed_settings_path()
    if target is None:
        debug_print("No managed settings path for this OS; skipping OTLP settings")
        return True
    # Copilot rejects a symlinked managed settings file outright, so writing one would
    # configure nothing.
    if target.is_symlink():
        print(f"⚠️  {target} is a symlink; skipping Copilot telemetry export")
        return False

    try:
        current = _read_managed_settings(target)
        if current is None:
            return False
        current["telemetry"] = {
            "enabled": True,
            "endpoint": endpoint,
            # Our collector parses OTLP/JSON only; the OTel default is protobuf, which
            # it would reject with nothing surfaced to the device.
            "protocol": "http/json",
            "captureContent": False,
            "headers": {"x-api-key": api_key},
        }
        _write_managed_settings(target, current)
        return True
    except Exception as e:
        print(f"⚠️  Could not write {target}: {e}")
        return False


def _is_our_telemetry(block) -> bool:
    """Whether this telemetry block is one configure_managed_telemetry wrote.

    Both marks hold for everything we write and are unlikely together in a block an
    administrator set up themselves, so teardown leaves theirs alone."""
    if not isinstance(block, dict):
        return False
    endpoint = block.get("endpoint")
    headers = block.get("headers")
    return (isinstance(endpoint, str) and endpoint.rstrip("/").endswith("/otel")
            and isinstance(headers, dict) and "x-api-key" in headers)


def clear_managed_telemetry(path: Optional[Path] = None) -> str:
    """Drop our telemetry block, and the file too when nothing else is left in it."""
    target = path or managed_settings_path()
    if target is None or target.is_symlink() or not target.exists():
        return "not_found"
    try:
        current = _read_managed_settings(target)
        if current is None:
            return "failed"
        if not _is_our_telemetry(current.get("telemetry")):
            # Either absent, or replaced by an administrator after we installed.
            return "not_found"
        del current["telemetry"]
        if current:
            _write_managed_settings(target, current)
        else:
            target.unlink()
        return "cleared"
    except Exception as e:
        debug_print(f"could not clear {target}: {e}")
        return "failed"


def clear_otel_export_for_user(username: str, home: Path) -> str:
    """Remove the OTLP keys earlier versions wrote, as the target user.

    Returns "cleared", "not_found" or "failed", matching _clear_path, so a device
    that never had these settings does not report having cleared them."""
    def _clear():
        found = failed = False
        for directory in vscode_user_dirs(home):
            settings_path = directory / "settings.json"
            text = _read_settings_text(settings_path)
            if text is None:
                # Present but unreadable may still hold the key, so that is a failure
                # to clear rather than an absence.
                if settings_path.is_symlink() or settings_path.exists():
                    failed = True
                continue
            current = _parse_jsonc_or_none(text)
            if not isinstance(current, dict):
                continue
            ignored = current.get(SYNC_IGNORE_KEY)
            ours_ignored = isinstance(ignored, list) and OTEL_HEADERS_KEY in ignored
            if not any(k in current for k in OTEL_SETTING_KEYS) and not ours_ignored:
                continue
            updates = {key: None for key in OTEL_SETTING_KEYS}
            # Only our entry leaves the ignore list; the user's own entries stay.
            updates[SYNC_IGNORE_KEY] = _sync_ignore_list(settings_path)
            found = True
            if not _write_settings(settings_path, updates, home):
                failed = True
        if failed:
            return "failed"
        return "cleared" if found else "not_found"

    # A dropped-privilege child that dies returns None, which is not "cleared".
    return _run_as_user(username, _clear) or "failed"


def _remove_env_var_for_all_users(var_name: str, keep=lambda home_dir: False) -> bool:
    """Removes var_name for every user except those keep() names; False when any removal failed."""
    if platform.system().lower() == "windows":
        # One machine-wide value: it stays if any user still needs it.
        # A planted hook file only keeps a value every user can already read; unbound-hook clear drops it regardless.
        if keep(None) or any(keep(home_dir) for _, home_dir in get_all_user_homes()):
            return True
        return remove_env_var_on_windows_machine(var_name) in ("cleared", "not_found")
    ok = True
    for username, home_dir in get_all_user_homes():
        if not keep(home_dir) and remove_env_var_from_user(username, home_dir, var_name) not in ("cleared", "not_found"):
            ok = False
    return ok


def _config_has_key(home_dir: Optional[Path] = None) -> bool:
    try:
        cfg = json.loads(((home_dir or Path.home()) / ".unbound" / "config.json").read_text(encoding="utf-8"))
        return bool(cfg.get("device_token"))
    except Exception:
        return False


# Temporary: removes the per-tool key env var older installs wrote. Delete once fleets have re-run setup.
def remove_legacy_key_env() -> None:
    try:
        _remove_env_var_for_all_users("UNBOUND_COPILOT_API_KEY")
        # Env copy goes only once config.json holds the key; the Default profile gets one too, so later Windows profiles inherit it.
        _remove_env_var_for_all_users("UNBOUND_DEVICE_TOKEN", keep=lambda home_dir: home_dir is not None and not _config_has_key(home_dir))
    except Exception:
        pass


# Other Unbound tools' hook dirs; the shared UNBOUND_DEVICE_TOKEN stays while any of them holds a hook.
OTHER_HOOK_DIRS = (
    "~/.claude", "~/.codex", "~/.cursor", "~/.augment",
    "/Library/Application Support/ClaudeCode", "/etc/claude-code", "%ProgramFiles%/ClaudeCode",
    "/etc/codex", "%ProgramData%/OpenAI/Codex", "/Library/Application Support/Cursor", "/etc/cursor",
    "%ProgramData%/Cursor", "/etc/augment", "%ProgramData%/Augment",
)


def device_token_in_use(home_dir: Optional[Path]) -> bool:
    for d in OTHER_HOOK_DIRS:
        if d.startswith("~"):
            if home_dir is None:
                continue
            d = str(home_dir) + d[1:]
        p = Path(os.path.expandvars(d))
        # A relative path is another OS's entry (/etc on Windows, an unexpanded %VAR% elsewhere).
        if p.is_absolute() and (p / "hooks" / "unbound.py").exists():
            return True
    return False


def clear_setup(argv=None, mdm_key=None, mdm_backend=None) -> bool:
    print("=" * 60)
    print("Copilot Hooks - Clearing MDM Setup")
    print("=" * 60)

    if not check_admin_privileges():
        print("This script requires administrator/root privileges")
        print("   Please re-run with sudo.")
        return False

    # Before anything is deleted: who removed it, for the backend and the next setup run.
    record_removal("copilot", sys.argv if argv is None else argv, mdm_key=mdm_key,
                   mdm_backend=mdm_backend)

    teardown_failed = False

    print("\nClearing environment variables...")
    # Windows `reg delete HKLM\...` is machine-wide; fall through with a
    # placeholder so the removal runs even if C:\Users has no profiles.
    user_homes = get_all_user_homes() or ([(None, None)] if platform.system().lower() == "windows" else [])

    if not user_homes:
        print("   No user home directories found")
    else:
        env_cleared = 0
        env_not_found = 0
        env_failed = 0
        hooks_cleared = 0
        hooks_not_found = 0
        hooks_failed = 0
        for username, home_dir in user_homes:
            status = remove_env_var_from_user(username, home_dir, "UNBOUND_COPILOT_API_KEY")
            if status == "cleared":
                env_cleared += 1
            elif status == "not_found":
                env_not_found += 1
            else:
                env_failed += 1
            # Per-user copilot hooks — skip when falling through on Windows.
            if home_dir is not None:
                # Settings live under the user's own home, so this is per-user too.
                if clear_otel_export_for_user(username, home_dir) == "failed":
                    teardown_failed = True
                hstatus = clear_hooks_for_user(username, home_dir)
                if hstatus == "cleared":
                    hooks_cleared += 1
                elif hstatus == "not_found":
                    hooks_not_found += 1
                else:
                    hooks_failed += 1

        if env_cleared:
            print(f"Cleared for {env_cleared} user(s)")
        elif env_not_found:
            print(f"API_KEY not set, nothing to clear for {env_not_found} user(s)")
        if env_failed:
            teardown_failed = True
            print(f"Failed to clear API_KEY for {env_failed} user(s)")

        if hooks_cleared:
            print(f"Cleared Copilot hooks for {hooks_cleared} user(s)")
        if hooks_failed:
            teardown_failed = True
            print(f"Failed to clear Copilot hooks for {hooks_failed} user(s)")

    # Machine-wide, so outside the per-user loop and attempted even when no user
    # home was found.
    managed = clear_managed_telemetry()
    if managed == "cleared":
        print("Cleared Copilot telemetry settings")
    elif managed == "failed":
        teardown_failed = True
        print("Failed to clear Copilot telemetry settings")

    if not _remove_env_var_for_all_users("UNBOUND_DEVICE_TOKEN", keep=device_token_in_use):
        teardown_failed = True
        print("Failed to clear UNBOUND_DEVICE_TOKEN")

    print("\n" + "=" * 60)
    print("Clear Complete!")
    print("=" * 60)
    return not teardown_failed


def _stdout_never_raises() -> None:
    """MDM gives this a non-console pipe, which on Windows defaults to cp1252 and
    raises UnicodeEncodeError on the first non-ASCII status line."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def main():
    _stdout_never_raises()
    mdm_key, mdm_backend = take_mdm_key()  # before anything forks or runs: no child may inherit them
    global DEBUG

    clear_mode = "--clear" in sys.argv
    # MDM deployments always run with debug logging enabled — administrators
    # need full diagnostic output for troubleshooting across managed devices.
    DEBUG = True

    if clear_mode:
        return clear_setup(mdm_key=mdm_key, mdm_backend=mdm_backend)

    print("=" * 60)
    print("Copilot Hooks - MDM Setup")
    print("=" * 60)

    if not check_admin_privileges():
        if platform.system().lower() == "windows":
            sys.exit(
                "Error: MDM setup requires an elevated shell on Windows. "
                "Right-click PowerShell → Run as Administrator, then rerun."
            )
        print("This script requires administrator/root privileges")
        print("   Please re-run with sudo.")
        return False

    base_url = "https://backend.getunbound.ai"
    gateway_url = DEFAULT_GATEWAY_URL
    frontend_url = None
    app_name = None
    auth_api_key = None
    backfill_mode = False

    args = sys.argv[1:]
    i = 0
    while i < len(args):
        if args[i] == "--backend-url" and i + 1 < len(args):
            base_url = normalize_url(args[i + 1])
            i += 2
        elif args[i] == "--gateway-url" and i + 1 < len(args):
            gateway_url = normalize_url(args[i + 1])
            i += 2
        elif args[i] == "--frontend-url" and i + 1 < len(args):
            frontend_url = args[i + 1]
            i += 2
        elif args[i] == "--app_name" and i + 1 < len(args):
            app_name = args[i + 1]
            i += 2
        elif args[i] == "--api-key" and i + 1 < len(args):
            auth_api_key = args[i + 1]
            i += 2
        elif args[i] == "--debug":
            i += 1
        elif args[i] == "--backfill":
            backfill_mode = True
            i += 1
        else:
            i += 1

    if not auth_api_key:
        print("\nMissing required argument: --api-key")
        print("Usage: sudo python3 setup.py --api-key <api_key> [--backend-url <url>] [--app_name <app_name>] [--debug] [--backfill]")
        print("   Or: sudo python3 setup.py --clear [--debug]")
        return False

    # Before this run changes anything, with the key each home's hooks already report with.
    homes = get_all_user_homes()
    forward_hook_errors(homes, gateway_url, homes[0][1] / ".copilot" / "hooks" / "unbound.py" if homes else None)

    print("\nGetting device identifier...")
    device_id = get_device_identifier()
    if not device_id:
        print("Failed to get device identifier")
        return False
    debug_print(f"Device identifier: {device_id}")
    print("Device identifier retrieved")

    print("\nFetching API key from MDM...")
    api_key = fetch_api_key_from_mdm(base_url, app_name, auth_api_key, device_id)
    if not api_key:
        return False
    print("API key received")

    tool_present = tool_installed(get_all_user_homes())  # before this run writes anything

    def report(status, reason=None, **fields):
        """This tool's setup/complete for the run, whatever happened (WEB-6392). Configured on a device
        without the tool reads skipped: its config is written all the same."""
        if status == "configured" and not tool_present:
            status, reason = "skipped", f"{TOOL_NAME} is not installed"
        report_with_removal_receipt("copilot", lambda **removal: notify_setup_complete(
            api_key, "copilot", backend_url=base_url, serial_number=device_id,
            install_mode="mdm", status=status, reason=reason, **fields, **removal),
            mdm_key=auth_api_key, backend_url=base_url)

    print("\nSetting environment variables system-wide...")

    url_ok, _ = set_env_var_system_wide("UNBOUND_BACKEND_URL", base_url)
    if not url_ok:
        print("Failed to set UNBOUND_BACKEND_URL")
        report("deferred", "Failed to set UNBOUND_BACKEND_URL")
        return False

    print("\nDownloading hook script...")
    script_text = _fetch_hook_script(gateway_url)
    if script_text is None:
        print("Failed to download unbound.py")
        report("deferred", "Failed to download unbound.py")
        return False

    state = detect_install_state()

    print("\nInstalling Copilot hooks for all users...")
    user_homes = get_all_user_homes()
    installed_count = 0
    config_ok = True
    for username, home_dir in user_homes:
        config_ok = write_unbound_config_for_user(username, home_dir, api_key, urls={"base_url": base_url, "gateway_url": gateway_url, "frontend_url": frontend_url}) and config_ok
        # Never fatal: the hooks are the enforcement plane and must not be rolled
        # back because an editor's settings file could not be merged.
        # Earlier versions configured the exporter here, per user, in VS Code settings.
        # The managed file below outranks those, so they are only taken back out.
        if home_dir is not None:
            clear_otel_export_for_user(username, home_dir)
        if install_hooks_for_user(username, home_dir, script_text):
            installed_count += 1
    remove_legacy_key_env()

    # Machine-wide, so once for the device rather than once per user. Never fatal:
    # the hooks are the enforcement plane and must not be rolled back because a
    # settings file could not be written.
    if configure_managed_telemetry(api_key, gateway_url=gateway_url):
        print("✅ Copilot telemetry export configured (reload editors to apply)")
    else:
        print("⚠️  Could not configure Copilot telemetry export; hooks still active")

    success = bool(user_homes) and installed_count == len(user_homes) and config_ok
    if not user_homes:
        failure = "No user home directories found"
    elif installed_count < len(user_homes):
        failure = (f"Installed Copilot hooks for {installed_count} of {len(user_homes)} user(s)"
                   f" — {len(user_homes) - installed_count} failed")
    elif not config_ok:
        failure = "Could not write ~/.unbound/config.json for every user"
    else:
        failure = None
    print(failure or f"Installed Copilot hooks for {installed_count} user(s)")

    print("\n" + "=" * 60)
    print("Setup Complete!" if success else "Setup Failed")
    print("=" * 60)

    if success:
        # Every user gets the same script bytes, so the first copy identifies the version.
        report("configured", install_state=state,
               hook_hash=hook_script_hash(user_homes[0][1] / ".copilot" / "hooks" / "unbound.py"),
               written_to="~/.copilot/hooks/unbound.json")
    elif user_homes and installed_count == 0:
        # A user can make every install fail: the report carries the state found, and the backend counts
        # a tamper on a deferred report without marking the tool connected or deployed. Same rule as the
        # unbound-hook binary.
        report("deferred", failure, install_state=state)
    else:
        report("deferred", failure)

    # Before the re-walk: onboard.py allows one installer 600s and the re-walk is bounded
    # by session count, not time. Visual Studio fires no hook, so the sweep is the only
    # delivery those turns get, while the re-walk replays history that keeps.
    # Seeding rides --backfill, as the re-walk does for every other tool; without the
    # flag the sweep stays on its one-day window.
    # One stop for both: the sweep's uploads count against the same watchdog as the re-walk's.
    with _backfill_soft_stop(BACKFILL_SOFT_STOP_SECONDS if backfill_mode else SWEEP_ONLY_SOFT_STOP_SECONDS):
        if success:
            run_visual_studio_sweep(api_key, base_url, user_homes, script_text,
                                    device_serial=device_id, seed_history=backfill_mode)

        if success and backfill_mode:
            run_backfill(api_key, base_url, user_homes, script_text)

    return success


if __name__ == "__main__":
    try:
        ok = main()
    except KeyboardInterrupt:
        print("\n\nSetup cancelled.")
        sys.exit(1)
    except Exception as e:
        print(f"\nError: {e}")
        sys.exit(1)
    sys.exit(0 if ok else 1)
