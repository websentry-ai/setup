#!/usr/bin/env python3

import os
import random
import stat
import shutil
import sys
import time
import select
import platform
import plistlib
import subprocess
import signal
import threading
import hashlib
import bisect
import getpass
import uuid
import importlib.util
import json
import re
import tempfile
from datetime import datetime, timedelta, timezone
import shlex
from pathlib import Path
from typing import Tuple, List, Optional, Dict
try:
    import pwd
except ImportError:
    pwd = None

DEBUG = False
SCRIPT_URL = "https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main/claude-code/hooks/unbound.py"
DEFAULT_GATEWAY_URL = "https://api.getunbound.ai"
MDM_RETRY_JITTER_SECONDS = 30  # spreads a fleet-wide MDM push so retries do not re-synchronise

BACKFILL_CHUNK_BYTES = 14 * 1024 * 1024
BACKFILL_TOOL_TYPE = "claude-code"
# A transcript over one chunk is read a slice at a time (_backfill_read_slice), so this only stops a runaway file.
BACKFILL_MAX_FILE_BYTES = 1024 ** 3
# Lines read from one subagent file, or scanned for a transcript's session id.
BACKFILL_MAX_LINES_PER_FILE = 50000
# Usage records of the subagents one session ran; the server reads at most this many.
BACKFILL_MAX_SUBAGENT_REPLIES = 50000
# The server parses at most this many entries of a session or slice, so a slice never holds more.
BACKFILL_MAX_ENTRIES_PER_SLICE = 10000
BACKFILL_MAX_SESSIONS_PER_RUN = 5000
BACKFILL_BATCH_BYTES = 32 * 1024 * 1024  # transcript bytes held in memory per batch
BACKFILL_MAX_BATCHES_PER_HOME = 200
BACKFILL_MAX_AGE_DAYS = 30
BACKFILL_STATE_FILE = '.unbound_last_backfill'
# Where each transcript too big to read whole stopped, beside the walk's state, which other writes replace.
BACKFILL_RESUME_FILE = '.unbound_backfill_resume'
# How a run that could not send its closing report ended, for the next run to send as previous_outcome.
BACKFILL_OUTCOME_FILE = '.unbound_backfill_outcome'
BACKFILL_OUTCOMES = ('completed', 'stopped_by_time_limit', 'stopped_by_cap', 'failed')
_SCRIPT_START = time.time()
# All measured from script start. No new batch starts unless it can land before the
# soft stop (margin: 90s or 1.5x the slowest batch so far); the hard kill backs it up
# inside onboard.py's 720s watchdog.
BACKFILL_SOFT_STOP_SECONDS = 600
BACKFILL_MIN_MARGIN_SECONDS = 90
BACKFILL_DEADLINE_SECONDS = 660
# An S3 PUT is given up on only after this long below this speed, then re-sent on a fresh link.
BACKFILL_PUT_STALL_SECONDS = 60
BACKFILL_PUT_STALL_BYTES_PER_SECOND = 1024
BACKFILL_PUT_ATTEMPTS = 3
# A PUT is capped by the time left before the soft stop, less from-s3's turn; under the floor none starts.
BACKFILL_FROM_S3_RESERVE_SECONDS = 40
BACKFILL_PUT_MIN_SECONDS = 45
# from-s3 is sized to end this long before the hard deadline, and never given less than the floor per attempt.
BACKFILL_FROM_S3_SLACK_SECONDS = 10
BACKFILL_FROM_S3_MIN_SECONDS = 5
# Kept free at the end of the soft stop for the run's closing report (outcome and counts): data stops this early.
# A last data PUT can run to its cap, so this must hold the closing upload's PUT floor and its link request
# (30s an attempt); from-s3 has a reserve of its own.
BACKFILL_LINK_REQUEST_SECONDS = 30
BACKFILL_STATS_RESERVE_SECONDS = BACKFILL_PUT_MIN_SECONDS + BACKFILL_LINK_REQUEST_SECONDS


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
    uid, gid = info.pw_uid, info.pw_gid

    r_fd, w_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(r_fd)
        try:
            os.setgroups([])
            os.setgid(gid)
            os.setuid(uid)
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
        # The child runs as the user, who can pause it: a caller can bound the wait (WEB-6392).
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


def fetch_api_key_from_mdm(base_url: str, app_name: str, auth_api_key: str, device_id: str,
                           app_type: str = "claude-code") -> Optional[str]:
    params = f"serial_number={device_id}&app_type={app_type}"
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


def remove_env_var_on_windows_machine(var_name: str, only_if=None) -> str:
    """Remove machine-wide (HKLM) env var on Windows. With only_if, removes it only when
    the recorded value is accepted.

    Returns "cleared", "not_found", or "failed".
    """
    reg_path = "HKLM\\SYSTEM\\CurrentControlSet\\Control\\Session Manager\\Environment"
    try:
        query = subprocess.run(
            ["reg", "query", reg_path, "/V", var_name],
            capture_output=True, text=True, timeout=10,
        )
        if query.returncode != 0:
            return "not_found"
        if only_if is not None:
            recorded = _registry_value(query.stdout, var_name)
            if recorded is None:
                debug_print(f"Could not read {var_name} from the registry")
                return "failed"
            if not only_if(recorded):
                debug_print(f"{var_name} left in place: not set by this setup")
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


UNBOUND_GATEWAY_URL = "https://api.getunbound.ai"
UNBOUND_KEY_HELPER_BODY = "echo $UNBOUND_API_KEY"


def _is_unbound_base_url(value) -> bool:
    """Whether ANTHROPIC_BASE_URL is the default Unbound gateway.

    Device-wide scope, so it consults no per-account record on purpose: this decides what
    comes out of managed settings the whole device shares, and one user's config must not
    be able to authorise that. A --gateway-url endpoint is still recognised, per user and
    only for that user's own export, by _unbound_base_url_matcher; and the drop-in this
    setup writes is identified by being that file rather than by the value inside it."""
    return isinstance(value, str) and value.strip().rstrip("/") == UNBOUND_GATEWAY_URL


def _recorded_gateway_url_for_user(username, home_dir) -> str:
    """The gateway URL this install recorded for one user, read as that user. It says
    which endpoint we pointed *them* at, so it authorises removing *their* export and
    nothing else. Never consulted for the system-wide managed settings: one account's
    record must not decide what comes out of a file the whole device shares.

    Windows falls back to a single (None, None) entry when it finds no user profiles, so
    there may be no home to read; that answers "no record", not an error."""
    if home_dir is None:
        return ""
    config_file = home_dir / ".unbound" / "config.json"

    def _read():
        try:
            fd = os.open(str(config_file), os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
            with os.fdopen(fd, 'r', encoding='utf-8') as handle:
                config = json.loads(handle.read())
        except (OSError, ValueError):
            return ""
        # A config that is not an object has no gateway to report; .get would raise, and
        # this runs on the install path where anything raising aborts the setup.
        if not isinstance(config, dict):
            return ""
        recorded = config.get("gateway_url")
        return recorded.strip().rstrip("/") if isinstance(recorded, str) else ""

    result = _run_as_user(username, _read) if username else _read()
    return result or ""


def _machine_env_is_set(var_name: str) -> bool:
    """Whether the machine-wide environment holds this variable. UNBOUND_API_KEY is
    written by nothing but this setup, so its presence is proof the setup ran on this
    device -- device-level evidence, unlike a per-account record."""
    reg_path = "HKLM\\SYSTEM\\CurrentControlSet\\Control\\Session Manager\\Environment"
    try:
        result = subprocess.run(["reg", "query", reg_path, "/V", var_name],
                                capture_output=True, timeout=10)
    except Exception:
        return False
    return result.returncode == 0


_OWNERSHIP_EVIDENCE = {}


def _freeze_ownership_evidence(managed_dir=None) -> None:
    """Freeze what teardown judges ownership by, before teardown removes the very things
    that evidence consists of. Clearing sweeps UNBOUND_API_KEY out of the machine
    environment and unlinks the drop-in part-way through its own run, so reading either
    one live means the same file gets a different verdict depending on when it is asked.

    The first freeze of a run wins. A later call would re-read state this run has already
    changed -- hooks mode freezes, deletes the key, then enters the managed-settings step
    and would freeze again from a machine it has just altered."""
    if _OWNERSHIP_EVIDENCE:
        return
    try:
        if managed_dir is None:
            managed_dir = get_managed_settings_dir()
    except OSError:
        return
    _OWNERSHIP_EVIDENCE["installed_here"] = _machine_env_is_set("UNBOUND_API_KEY")
    _OWNERSHIP_EVIDENCE["dropin_present"] = (
        managed_dir / "managed-settings.d" / "unbound.json").exists()
    _OWNERSHIP_EVIDENCE["gateway_url"] = _read_managed_gateway_url()


def _installed_here() -> bool:
    if "installed_here" in _OWNERSHIP_EVIDENCE:
        return _OWNERSHIP_EVIDENCE["installed_here"]
    return _machine_env_is_set("UNBOUND_API_KEY")


def _dropin_present(managed_dir) -> bool:
    if "dropin_present" in _OWNERSHIP_EVIDENCE:
        return _OWNERSHIP_EVIDENCE["dropin_present"]
    return (managed_dir / "managed-settings.d" / "unbound.json").exists()


def _managed_settings_is_exactly_ours(settings, managed_dir) -> bool:
    """Whether a managed settings file is the one this setup writes on the fallback path.

    Three things have to hold, because the shape alone proves nothing: an env block
    holding just the token and the base URL is also the ordinary env-only managed layout
    an organisation writes for Bedrock or their own gateway.

    The drop-in must be absent. The install prefers managed-settings.d/unbound.json
    exactly so it does not touch a sibling flat file, so a drop-in on disk means the flat
    file beside it belongs to somebody else whatever it contains.

    And this setup must actually have run on the device, which UNBOUND_API_KEY in the
    machine environment proves because nothing else writes it. That is what lets a custom
    gateway be recognised here without the endpoint vouching for itself: an organisation's
    own Bedrock settings sit on a device that has no such key. This shape only ever occurs
    on Windows; the Unix install writes an apiKeyHelper, not an env block."""
    if _dropin_present(managed_dir):
        return False
    if not isinstance(settings, dict) or set(settings) != {"env"}:
        return False
    env = settings.get("env")
    if not (isinstance(env, dict)
            and set(env) == {"ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"}):
        return False
    return _installed_here()


def _managed_settings_gateway_url(path) -> str:
    """The base URL in a managed settings file's env block, or ""."""
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
        with os.fdopen(fd, 'r', encoding='utf-8') as handle:
            settings = json.loads(handle.read())
    except (OSError, ValueError):
        return ""
    if not isinstance(settings, dict):
        return ""
    env = settings.get("env")
    if not isinstance(env, dict):
        return ""
    recorded = env.get("ANTHROPIC_BASE_URL")
    return recorded.strip().rstrip("/") if isinstance(recorded, str) else ""



def _read_managed_gateway_url() -> str:
    """The gateway URL this setup recorded on the device. Device-level state we own, so
    unlike a per-account record it can authorise removing the machine-wide route, which
    matters on a Windows device that has no user profiles to read.

    The drop-in first: nothing else writes that file. The install falls back to the shared
    managed-settings.json when it cannot create the drop-in directory, and there it writes
    the whole file, so that one counts only when its entire content is what the install
    produces -- an administrator's own settings carry other keys and stay theirs."""
    try:
        managed_dir = get_managed_settings_dir()
    except OSError:
        return ""
    dropin = _managed_settings_gateway_url(
        managed_dir / "managed-settings.d" / "unbound.json")
    if dropin:
        return dropin
    # The install writes the flat file instead when it cannot create the drop-in
    # directory. It counts only under the same proof teardown uses for that file.
    flat = managed_dir / "managed-settings.json"
    try:
        settings = json.loads(flat.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not _managed_settings_is_exactly_ours(settings, managed_dir):
        return ""
    return _managed_settings_gateway_url(flat)

def _recorded_managed_gateway_url() -> str:
    """The recorded gateway, from the snapshot when teardown has frozen one. The record
    lives in files this run also clears, so reading it live afterwards loses it."""
    if "gateway_url" in _OWNERSHIP_EVIDENCE:
        return _OWNERSHIP_EVIDENCE["gateway_url"]
    return _read_managed_gateway_url()


def _unbound_base_url_matcher(username, home_dir):
    """Accepts our default gateway, or the one recorded for this user. The record is read
    here rather than inside the predicate: the removal runs under a privilege drop, and a
    second drop nested in the first cannot call setgroups."""
    # On Windows this removal is not per user at all: remove_env_var_from_user deletes the
    # machine-wide HKLM value, which the whole device shares. A record any account can
    # write must not authorise that, so there it is ignored and only the default gateway
    # and the drop-in this setup owns count. On Unix the removal edits that user's own rc
    # files, where their own record is exactly the right authority.
    recorded = ("" if platform.system().lower() == "windows"
                else _recorded_gateway_url_for_user(username, home_dir))
    # Read before the managed settings are cleared: teardown sweeps the environment first,
    # and afterwards the drop-in holding this record is gone.
    managed = _recorded_managed_gateway_url()

    def _matches(value):
        if _is_unbound_base_url(value):
            return True
        if not isinstance(value, str):
            return False
        candidate = value.strip().rstrip("/")
        return ((bool(recorded) and candidate == recorded)
                or (bool(managed) and candidate == managed))

    return _matches


def _export_value(line: str, prefix: str) -> str:
    return line.strip()[len(prefix):].strip().strip('"').strip("'")


def _is_unbound_key_helper_body(text) -> bool:
    """Exact against the body the gateway writer emits, apart from surrounding whitespace,
    so a CRLF or a trailing newline still matches but a script carrying anything else is
    somebody else's."""
    return isinstance(text, str) and text.strip() == UNBOUND_KEY_HELPER_BODY


def _registry_value(output: str, var_name: str):
    """The value `reg query` printed for var_name, or None when its output held no line
    for it. None is "could not tell", not "not ours" -- the caller reports failure rather
    than silently leaving our own value behind."""
    for line in (output or "").splitlines():
        parts = line.split(None, 2)
        if len(parts) >= 2 and parts[0].lower() == var_name.lower():
            return parts[2].strip() if len(parts) == 3 else ""
    return None


def _read_text_or_none(path):
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None


def _is_our_dropin(settings_path) -> bool:
    """Whether this settings file is the drop-in this setup creates. Nothing else writes
    it, so everything in it is ours -- including a self-hosted gateway URL, which no
    value check could recognise."""
    return (settings_path is not None
            and settings_path.name == "unbound.json"
            and settings_path.parent.name == "managed-settings.d")


def _is_unbound_key_helper_setting(value, managed_dir) -> bool:
    """Whether settings.json's apiKeyHelper is one this setup writes: the per-user script
    or the managed one. Judged on the value alone, so a helper that has already been
    deleted cannot make somebody else's setting look like ours."""
    if not isinstance(value, str):
        return False
    if value.strip() != str(managed_dir / "anthropic_key.sh"):
        return False
    # The path is a name anyone could choose, so the script there decides. Nothing there
    # means our own removal already ran; a dangling helper is broken either way.
    path = managed_dir / "anthropic_key.sh"
    return not path.exists() or _is_unbound_key_helper_body(_read_text_or_none(path))


def remove_env_var_from_user(username: str, home_dir: Path, var_name: str,
                             only_if=None) -> str:
    """Remove env var from user's shell rc files. Privilege-drops on Unix.
    With only_if, removes just the exports whose value it accepts -- a user may have their
    own export of the same variable in the other startup file.

    Returns "cleared", "not_found", or "failed".
    """
    system = platform.system().lower()

    if system == "windows":
        return remove_env_var_on_windows_machine(var_name, only_if)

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
                new_lines = [l for l in lines
                             if not (l.strip().startswith(export_prefix)
                                     and (only_if is None
                                          or only_if(_export_value(l, export_prefix))))]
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


def remove_gateway_artifacts_for_user(username: str, home_dir: Path) -> None:
    """Remove ~/.claude/anthropic_key.sh for a given user (leftover from gateway setup).
    Privilege-drops to the target user — `unlink` against an attacker-planted
    symlink would otherwise let a non-root user delete root-owned files."""
    key_helper_path = home_dir / ".claude" / "anthropic_key.sh"
    if not key_helper_path.exists():
        return

    def _unlink():
        try:
            # Read and unlink as the user: a helper of this name that we did not write
            # belongs to whoever did.
            if not _is_unbound_key_helper_body(
                    key_helper_path.read_text(encoding="utf-8")):
                return False
            key_helper_path.unlink()
            return True
        except Exception:
            return False

    if _run_as_user(username, _unlink):
        debug_print(f"Removed {key_helper_path} for {username}")


def _command_targets_hook(command: str, target: Path) -> bool:
    if not isinstance(command, str) or not command:
        # A non-string command is not ours; the checks below would raise on it.
        return False
    # Binary install: command invokes the /opt/unbound hook binary (require both
    # the prefix and the binary name so a foreign hook merely mentioning the path
    # isn't matched). Mirrors the managed _is_unbound_hook_command matcher.
    if "/opt/unbound/" in command and "unbound-hook" in command:
        return True
    try:
        # posix=False on Windows: shlex still groups a quoted argument, so a home
        # directory containing spaces stays one token; only the quotes it leaves behind
        # are stripped below.
        tokens = shlex.split(command, posix=(os.name != "nt"))
    except ValueError:
        return False
    tokens = [t.strip().strip('"').strip("'") for t in tokens]
    tokens = [t for t in tokens if t]
    if not tokens:
        return False
    launcher = os.path.basename(tokens[0]).lower()
    if launcher.endswith(".exe"):
        launcher = launcher[:-4]
    if launcher in ("py", "python", "python2", "python3"):
        tokens = tokens[1:]
        while tokens and tokens[0].startswith("-"):
            tokens = tokens[1:]
    if not tokens:
        return False
    normalized_target = os.path.normcase(os.path.normpath(str(target)))
    return os.path.normcase(os.path.normpath(tokens[0])) == normalized_target


def remove_user_level_hooks_for_user(username: str, home_dir: Path) -> None:
    """Strip Unbound's hook entries from ~/.claude/settings.json and delete
    ~/.claude/hooks/unbound.py for a given user. Without this, MDM-managed
    hooks fire alongside leftover user-level ones and every event runs twice.
    Only entries pointing to our own unbound.py are removed; unrelated user
    hooks are preserved. Privilege-drops to the target user."""
    settings_path = home_dir / ".claude" / "settings.json"
    script_path = home_dir / ".claude" / "hooks" / "unbound.py"

    def _is_unbound(cmd: str) -> bool:
        return _command_targets_hook(cmd, script_path)

    def _clean():
        # safe_to_unlink stays True only if the JSON no longer references
        # script_path. If the read/write fails partway, we leave the script
        # in place so a dangling hook entry doesn't point at a missing file.
        safe_to_unlink = True
        if settings_path.exists():
            try:
                with open(settings_path, 'r', encoding='utf-8') as f:
                    settings = json.load(f)
                if isinstance(settings, dict) and isinstance(settings.get("hooks"), dict):
                    hooks_block = settings["hooks"]
                    modified = False
                    for event in list(hooks_block.keys()):
                        event_config = hooks_block[event]
                        if not isinstance(event_config, list):
                            continue
                        new_event_config = []
                        for item in event_config:
                            if isinstance(item, dict) and isinstance(item.get("hooks"), list):
                                hooks_list = item["hooks"]
                                new_hooks = [
                                    h for h in hooks_list
                                    if not (isinstance(h, dict) and _is_unbound(h.get("command", "")))
                                ]
                                if len(new_hooks) == len(hooks_list):
                                    # No Unbound hooks here — preserve as-is so
                                    # we don't silently drop pre-existing empty
                                    # items the user authored.
                                    new_event_config.append(item)
                                else:
                                    modified = True
                                    if new_hooks:
                                        item["hooks"] = new_hooks
                                        new_event_config.append(item)
                            else:
                                new_event_config.append(item)
                        if new_event_config:
                            hooks_block[event] = new_event_config
                        else:
                            del hooks_block[event]
                            modified = True
                    if not hooks_block:
                        del settings["hooks"]
                        modified = True
                    if modified:
                        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0)
                        fd = os.open(str(settings_path), flags, 0o644)
                        with os.fdopen(fd, 'w', encoding='utf-8') as f:
                            json.dump(settings, f, indent=2)
                        debug_print(f"Stripped Unbound hooks from {settings_path}")
            except Exception as e:
                safe_to_unlink = False
                debug_print(f"Failed to clean {settings_path}: {e}")

        if safe_to_unlink and script_path.exists():
            try:
                script_path.unlink()
                debug_print(f"Removed {script_path}")
            except Exception as e:
                debug_print(f"Failed to remove {script_path}: {e}")
        return True

    _run_as_user(username, _clean)


def remove_hook_logs_for_user(username: str, home_dir: Path) -> None:
    """Remove the hook's own logs (agent-audit.log, error.log) from a user's
    ~/.claude/hooks on CLEAR/nuke — they exist only because of us. Kept separate
    from remove_user_level_hooks_for_user (which also runs at setup) so logs are
    dropped ONLY on clear. Privilege-drops to the user; unlink() removes the dir
    entry (a symlink, never its target)."""
    if home_dir is None:
        return  # Windows machine-wide placeholder — no per-user dir to clean
    hooks_dir = home_dir / ".claude" / "hooks"

    def _clear():
        for _log in ("agent-audit.log", "error.log"):
            try:
                (hooks_dir / _log).unlink()
                debug_print(f"Removed {hooks_dir / _log}")
            except FileNotFoundError:
                pass
            except Exception as e:
                debug_print(f"Failed to remove {hooks_dir / _log}: {e}")

    _run_as_user(username, _clear)


def get_managed_settings_dir() -> Path:
    """Get the system-wide managed settings directory for Claude Code."""
    system = platform.system().lower()
    if system == "darwin":
        return Path("/Library/Application Support/ClaudeCode")
    elif system == "linux":
        return Path("/etc/claude-code")
    elif system == "windows":
        program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
        return Path(program_files) / "ClaudeCode"
    else:
        raise OSError(f"Unsupported operating system: {system}")


def download_file(url: str, dest_path: Path, gateway_url: Optional[str] = None) -> bool:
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
        if gateway_url:
            rewrite_gateway_url_in_file(tmp_path, gateway_url)
        if dest_path.exists():
            shutil.copymode(dest_path, tmp_path)
        os.replace(tmp_path, dest_path)
        debug_print(f"File downloaded successfully: {dest_path}")
        return True
    except (subprocess.TimeoutExpired, OSError, ValueError) as e:
        print(f"Failed to download {url}: {e}")
        return False
    finally:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass


def rewrite_gateway_url_in_file(path: Path, gateway_url: str) -> None:
    """Replace the hardcoded default gateway URL inside a downloaded unbound.py."""
    if not gateway_url or gateway_url == DEFAULT_GATEWAY_URL:
        return
    # Raises on failure: download_file must never swap in a half-rewritten hook.
    text = path.read_text(encoding="utf-8")
    new_text = text.replace(f'"{DEFAULT_GATEWAY_URL}"', json.dumps(gateway_url))
    if new_text != text:
        path.write_text(new_text, encoding="utf-8")


# The settings file setup_managed_hooks last wrote: managed-settings.json, or on Windows the
# managed-settings.d drop-in when its folder could be made. main reports it as written_to.
_managed_settings_written: Optional[Path] = None


def setup_managed_hooks(gateway_url: str = DEFAULT_GATEWAY_URL, skip_settings: bool = False) -> bool:
    """Set up system-wide managed hooks for Claude Code: download unbound.py and
    configure managed-settings.json. With skip_settings, install only the script."""
    global _managed_settings_written
    _managed_settings_written = None
    system = platform.system().lower()
    try:
        managed_dir = get_managed_settings_dir()
        hooks_dir = managed_dir / "hooks"
        script_path = hooks_dir / "unbound.py"
        # Before this run removes the gateway's leftovers, which are what its ownership
        # checks read.
        _freeze_ownership_evidence(managed_dir)

        if skip_settings:
            settings_path = None
        # On Windows, prefer the drop-in directory to avoid clobbering an
        # existing admin-managed settings file; fall back if we can't create it.
        elif system == "windows":
            dropin_dir = managed_dir / "managed-settings.d"
            try:
                dropin_dir.mkdir(parents=True, exist_ok=True)
                settings_path = dropin_dir / "unbound.json"
            except Exception as e:
                debug_print(f"Could not create drop-in dir, falling back: {e}")
                managed_dir.mkdir(parents=True, exist_ok=True)
                settings_path = managed_dir / "managed-settings.json"
        else:
            managed_dir.mkdir(parents=True, exist_ok=True)
            settings_path = managed_dir / "managed-settings.json"

        hooks_dir.mkdir(parents=True, exist_ok=True)
        debug_print(f"Created managed settings directory: {managed_dir}")

        # Download unbound.py script
        if not download_file(SCRIPT_URL, script_path, gateway_url):
            print("Failed to download unbound.py")
            return False
        debug_print(f"Downloaded hook script: {script_path}")

        # Make script executable on Unix systems
        if system in ["darwin", "linux"]:
            os.chmod(script_path, 0o755)
            debug_print("Set script as executable")

        # No hook config of our own: the remote policy owns it. managed-settings.json
        # belongs to the admin in this mode and is neither read nor written.
        if skip_settings:
            if system in ["darwin", "linux"]:
                os.chmod(managed_dir, 0o755)
                os.chmod(hooks_dir, 0o755)
            debug_print("Installed hook script only; left managed settings untouched")
            return True

        # Read existing settings or create new
        settings = {}
        if settings_path.exists():
            try:
                with open(settings_path, 'r', encoding='utf-8') as f:
                    settings = json.load(f) or {}
            except Exception:
                settings = {}

        # Drop gateway MDM setup from the same file — leaving its apiKeyHelper
        # behind makes Claude Code run anthropic_key.sh, which echoes the now
        # removed UNBOUND_API_KEY and fails with "did not return a valid value".
        # One verdict per file: the env sweep already treats a flat file of exactly this
        # shape as ours, and stripping it must agree or the base URL stays behind while
        # its credential goes.
        ours = (_is_our_dropin(settings_path)
                or _managed_settings_is_exactly_ours(settings, get_managed_settings_dir()))
        if (ours or _is_unbound_key_helper_setting(settings.get("apiKeyHelper"),
                                                   get_managed_settings_dir())):
            settings.pop("apiKeyHelper", None)
        env = settings.get("env") if isinstance(settings.get("env"), dict) else None
        if env:
            # The gateway writes the token and the base URL together, so they go
            # together, and only out of a file that setup wrote or a pair it recognises.
            # A token in somebody else's file is their credential, not ours to delete.
            # Inside our own file the URL may since have been repointed; the credential
            # still comes out, because it would otherwise be sent to whatever that URL
            # now names.
            if ours or _is_unbound_base_url(env.get("ANTHROPIC_BASE_URL")):
                env.pop("ANTHROPIC_AUTH_TOKEN", None)
                env.pop("ANTHROPIC_BASE_URL", None)
            if not env:
                del settings["env"]

        # Configure hooks - quote the path to handle spaces. On Windows, invoke
        # via `py -3` (falling back to `python`) and tell Claude to run each
        # hook through PowerShell so the quoted launcher parses correctly.
        is_windows = system == "windows"
        if is_windows:
            launcher = "py -3" if shutil.which("py") else "python"
            hook_command = f'{launcher} "{script_path}"'
        else:
            hook_command = f'"{script_path}"'

        def _hook(entry: dict) -> dict:
            if is_windows:
                entry = {**entry, "shell": "powershell"}
            return entry
        hooks_config = {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        _hook({
                            "type": "command",
                            "command": hook_command,
                            "timeout": 15000
                        })
                    ]
                }
            ],
            "PostToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        _hook({
                            "type": "command",
                            "command": hook_command,
                            "async": True,
                            "timeout": 60
                        })
                    ]
                }
            ],
            # Claude reports a shell call that failed here instead, such as a command that exits non-zero.
            "PostToolUseFailure": [
                {
                    "matcher": "Bash|PowerShell",
                    "hooks": [
                        _hook({
                            "type": "command",
                            "command": hook_command,
                            "async": True,
                            "timeout": 60
                        })
                    ]
                }
            ],
            "UserPromptSubmit": [
                {
                    "hooks": [
                        _hook({
                            "type": "command",
                            "command": hook_command,
                            "timeout": 60
                        })
                    ]
                }
            ],
            "Stop": [
                {
                    "hooks": [
                        _hook({
                            "type": "command",
                            "command": hook_command,
                            "timeout": 60
                        })
                    ]
                }
            ],
            "SessionStart": [
                {
                    "matcher": "*",
                    "hooks": [
                        _hook({
                            "type": "command",
                            "command": hook_command,
                            "async": True,
                            "timeout": 60
                        })
                    ]
                }
            ],
            "SessionEnd": [
                {
                    "hooks": [
                        _hook({
                            "type": "command",
                            "command": hook_command,
                            "async": True,
                            "timeout": 60
                        })
                    ]
                }
            ]
        }

        settings["hooks"] = hooks_config
        # Refused, not resolved: write_text and the chmod below both follow a link,
        # and this runs as root, so following one writes wherever it points.
        if _is_reparse_point(settings_path):
            raise OSError(f"{settings_path} is a link; refusing to write through it as root")
        settings_path.write_text(json.dumps(settings, indent=2), encoding="utf-8")
        _managed_settings_written = settings_path
        debug_print(f"Created managed settings: {settings_path}")

        # Delete the gateway key helper only after the hooks settings are
        # written, so a failed write never strands managed-settings.json
        # pointing at a now-missing apiKeyHelper script.
        gateway_key_helper = managed_dir / "anthropic_key.sh"
        if gateway_key_helper.exists() and _is_unbound_key_helper_body(
                _read_text_or_none(gateway_key_helper)):
            try:
                gateway_key_helper.unlink()
                debug_print(f"Removed gateway key helper {gateway_key_helper}")
            except Exception as e:
                debug_print(f"Failed to remove {gateway_key_helper}: {e}")

        # Set permissions - readable by all users
        if system in ["darwin", "linux"]:
            os.chmod(managed_dir, 0o755)
            os.chmod(hooks_dir, 0o755)
            os.chmod(settings_path, 0o644)
            os.chmod(script_path, 0o755)

        return True

    except Exception as e:
        print(f"Failed to setup managed hooks: {e}")
        debug_print(f"Error details: {e}")
        return False


def _is_unbound_hook_command(cmd: str, script_path: Path) -> bool:
    """Ours when the command RUNS our managed hook or the /opt/unbound binary, not
    merely mentions one: a decoy like '/bin/true # <our path>' is not ours."""
    return _command_targets_hook(cmd, script_path)


def _unbound_hooks_registered(settings_candidates, script_path) -> Optional[bool]:
    """True when one of these configs registers OUR hook on any event. Any event, not
    the enforcing one alone: the install writes them together, and under-matching
    reports 'fresh', which the backend counts as a removal, so demanding one named
    event would accuse every device whose tool ships a different event set. False when
    none does, None when one could not be read. Unparseable raises, because the tool
    refuses such a file too. Same rule the uninstall strips by."""
    for settings_path in settings_candidates:
        if not settings_path.exists():
            continue
        try:
            with open(settings_path, "r", encoding="utf-8") as f:
                settings = json.load(f)
        except OSError as e:
            debug_print(f"Could not read {settings_path}: {e}")
            return None
        events = settings.get("hooks") if isinstance(settings, dict) else None
        for entries in events.values() if isinstance(events, dict) else ():
            for item in entries if isinstance(entries, list) else []:
                hooks = item.get("hooks") if isinstance(item, dict) else None
                for hook in hooks if isinstance(hooks, list) else []:
                    if isinstance(hook, dict) and _is_unbound_hook_command(
                            hook.get("command", ""), script_path):
                        return True
    return False


def _strip_unbound_hooks_from_settings(managed_dir: Path, script_path: Path,
                                       delete_when_empty: bool = True) -> Tuple[bool, bool]:
    """Remove ONLY our hook entries from the managed Claude config, preserving
    foreign content; managed-settings.json is shared with org/Enterprise policy.

    delete_when_empty removes a file that held nothing but our hooks — right for
    teardown, wrong mid-install. Returns (stripped_any, had_error). Leaves the
    hook script itself alone.
    """
    stripped_any = False
    had_error = False
    settings_candidates = [
        managed_dir / "managed-settings.d" / "unbound.json",
        managed_dir / "managed-settings.json",
    ]

    for settings_path in settings_candidates:
        if not settings_path.exists():
            continue
        try:
            with open(settings_path, "r", encoding="utf-8") as f:
                settings = json.load(f)
            modified = False
            hooks_block = settings.get("hooks") if isinstance(settings, dict) else None
            if isinstance(hooks_block, dict):
                for event in list(hooks_block.keys()):
                    event_config = hooks_block[event]
                    if not isinstance(event_config, list):
                        continue
                    new_config = []
                    for item in event_config:
                        # Only touch items with a real list of hooks; preserve
                        # everything else untouched (foreign items, dicts with
                        # no/"null" hooks). Drop an item only when every hook in
                        # it was ours.
                        if isinstance(item, dict) and isinstance(item.get("hooks"), list):
                            hooks = item["hooks"]
                            new_hooks = [
                                h for h in hooks
                                if not (isinstance(h, dict) and _is_unbound_hook_command(h.get("command", ""), script_path))
                            ]
                            if len(new_hooks) != len(hooks):
                                modified = True
                                if new_hooks:
                                    item["hooks"] = new_hooks
                                    new_config.append(item)
                            else:
                                new_config.append(item)
                        else:
                            new_config.append(item)
                    if new_config:
                        hooks_block[event] = new_config
                    else:
                        del hooks_block[event]
                        modified = True
                if not hooks_block:
                    del settings["hooks"]
            if modified:
                # unlink drops the link and os.replace swaps it for a regular file;
                # either way the admin's target is stranded, so a link is reported.
                if _is_reparse_point(settings_path):
                    print(f"Warning: {settings_path} is a link; left it alone. "
                          f"Remove the Unbound hook entries from its target by hand.")
                    had_error = True
                    continue
                # Delete the file only when nothing foreign remains (our
                # drop-in, or a managed-settings.json that held only our
                # hooks); otherwise rewrite in place so org policy survives.
                if delete_when_empty and isinstance(settings, dict) and not settings:
                    settings_path.unlink()
                    debug_print(f"Removed empty settings {settings_path}")
                else:
                    # tmp + os.replace so a crash never truncates org policy; the
                    # mode carries over so a tight umask cannot hide the file from
                    # the non-root users whose Claude Code has to read it.
                    try:
                        mode = stat.S_IMODE(settings_path.stat().st_mode)
                    except OSError:
                        mode = 0o644
                    tmp = settings_path.parent / f"{settings_path.name}.{os.getpid()}.tmp"
                    try:
                        tmp.write_text(json.dumps(settings, indent=2), encoding="utf-8")
                        os.chmod(tmp, mode)
                        os.replace(tmp, settings_path)
                    except Exception:
                        tmp.unlink(missing_ok=True)
                        raise
                    debug_print(f"Stripped our hooks from {settings_path}")
                stripped_any = True
        except Exception as e:
            debug_print(f"Failed to update {settings_path}: {e}")
            had_error = True

    return stripped_any, had_error


def clear_managed_hooks() -> str:
    """Strip ONLY our hook entries from the managed Claude config, preserving
    foreign content; managed-settings.json is shared with org/Enterprise policy.

    Returns "cleared", "not_found", or "failed".
    """
    try:
        managed_dir = get_managed_settings_dir()
        hooks_dir = managed_dir / "hooks"
        script_path = hooks_dir / "unbound.py"

        cleared_any = False
        had_error = False

        if script_path.exists():
            try:
                script_path.unlink()
                debug_print(f"Removed {script_path}")
                cleared_any = True
            except Exception as e:
                debug_print(f"Failed to remove {script_path}: {e}")
                had_error = True

        if hooks_dir.exists():
            try:
                if not any(hooks_dir.iterdir()):
                    hooks_dir.rmdir()
                    debug_print(f"Removed empty directory {hooks_dir}")
            except Exception as e:
                debug_print(f"Could not remove directory {hooks_dir}: {e}")

        stripped, strip_error = _strip_unbound_hooks_from_settings(managed_dir, script_path)
        cleared_any = cleared_any or stripped
        had_error = had_error or strip_error

        if cleared_any:
            return "cleared"
        if had_error:
            return "failed"
        return "not_found"

    except Exception as e:
        debug_print(f"Error clearing managed hooks: {e}")
        return "failed"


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
        _remove_env_var_for_all_users("UNBOUND_CLAUDE_API_KEY")
        # Env copy goes only once config.json holds the key; the Default profile gets one too, so later Windows profiles inherit it.
        _remove_env_var_for_all_users("UNBOUND_DEVICE_TOKEN", keep=lambda home_dir: home_dir is not None and not _config_has_key(home_dir))
    except Exception:
        pass


# Other Unbound tools' hook dirs; the shared UNBOUND_DEVICE_TOKEN stays while any of them holds a hook.
OTHER_HOOK_DIRS = (
    "~/.codex", "~/.cursor", "~/.copilot", "~/.augment",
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
    print("Claude Code Hooks - Clearing MDM Setup")
    print("=" * 60)

    if not check_admin_privileges():
        print("This script requires administrator/root privileges")
        print("   Please re-run with sudo.")
        return False

    # Before anything is deleted: who removed it, for the backend and the next setup run.
    record_removal("claude-code", sys.argv if argv is None else argv, mdm_key=mdm_key,
                   mdm_backend=mdm_backend)

    teardown_failed = False
    print("\nClearing environment variables...")
    # Windows `reg delete HKLM\...` is machine-wide; fall through with a
    # placeholder so the removal runs even if C:\Users has no profiles.
    user_homes = get_all_user_homes() or ([(None, None)] if platform.system().lower() == "windows" else [])

    if not user_homes:
        print("   No user home directories found")
    else:
        cleared = 0
        not_found = 0
        failed = 0
        for username, home_dir in user_homes:
            status = remove_env_var_from_user(username, home_dir, "UNBOUND_CLAUDE_API_KEY")
            remove_hook_logs_for_user(username, home_dir)
            if status == "cleared":
                cleared += 1
            elif status == "not_found":
                not_found += 1
            else:
                failed += 1

        if cleared:
            print(f"Cleared for {cleared} user(s)")
        elif not_found:
            print(f"API_KEY not set, nothing to clear for {not_found} user(s)")
        if failed:
            teardown_failed = True
            print(f"Failed to clear API_KEY for {failed} user(s)")

    print("\nClearing managed hooks...")
    status = clear_managed_hooks()
    managed_dir = get_managed_settings_dir()
    if status == "cleared":
        print(f"Cleared managed hooks from {managed_dir}")
    elif status == "not_found":
        print(f"Managed hooks not found in {managed_dir}")
    else:
        teardown_failed = True
        print(f"Failed to clear managed hooks in {managed_dir}")

    if not _remove_env_var_for_all_users("UNBOUND_DEVICE_TOKEN", keep=device_token_in_use):
        teardown_failed = True
        print("Failed to clear UNBOUND_DEVICE_TOKEN")

    # Not a teardown failure: Claude Desktop runs as before with the value left in place.
    print("\nClearing Cowork content capture...")
    clear_cowork_content_capture()

    print("\n" + "=" * 60)
    print("Clear Complete!")
    print("=" * 60)
    return not teardown_failed


def _backfill_ts(value):
    """A transcript timestamp as an aware UTC datetime, or None. Never raises: like the live hook, it takes ISO
    strings with or without an offset and epoch seconds or milliseconds."""
    try:
        if isinstance(value, str):
            at = datetime.fromisoformat(value.replace('Z', '+00:00'))
            return at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at.astimezone(timezone.utc)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.fromtimestamp(value / 1000.0 if value > 10_000_000_000 else value, timezone.utc)
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _backfill_usage_total(usage: Dict) -> int:
    """A reply's tokens summed as the live hook sums them: cache writes from their TTL split when present."""
    total = 0
    for key in ('input_tokens', 'output_tokens', 'cache_read_input_tokens'):
        try:
            total += int(usage.get(key) or 0)
        except (TypeError, ValueError):
            pass
    split = usage.get('cache_creation')
    keys, source = ((('ephemeral_5m_input_tokens', 'ephemeral_1h_input_tokens'), split) if isinstance(split, dict)
                    else (('cache_creation_input_tokens',), usage))
    for key in keys:
        try:
            total += int(source.get(key) or 0)
        except (TypeError, ValueError):
            pass
    return total


def _backfill_usage_record(entry) -> Optional[Dict]:
    """A subagent line's reply usage without its content, unwrapping a progress line."""
    if not isinstance(entry, dict):
        return None
    data = entry.get('data') if isinstance(entry.get('data'), dict) else {}
    line = data.get('message') if isinstance(data.get('message'), dict) else entry
    msg = line.get('message') if isinstance(line.get('message'), dict) else {}
    reply_id, usage = msg.get('id'), msg.get('usage')
    if line is entry and entry.get('type') != 'assistant':
        return None
    if not isinstance(reply_id, str) or not reply_id or not isinstance(usage, dict):
        return None
    return {'type': 'assistant', 'timestamp': line.get('timestamp'), 'isSidechain': line.get('isSidechain') is True,
            'message': {'id': reply_id, 'usage': usage}}


def _backfill_keep(kept, usage, sidechain) -> bool:
    """Whether a copy replaces the one kept: a copy outside a subagent wins, then the largest. The hook's rule."""
    return (kept is None or (kept[1] and not sidechain)
            or (kept[1] == sidechain and _backfill_usage_total(usage) > _backfill_usage_total(kept[0])))


def _backfill_advisors(usage: Dict) -> List[Dict]:
    iterations = usage.get('iterations')
    return [it for it in iterations if isinstance(it, dict) and it.get('type') == 'advisor_message'
            and it.get('model')] if isinstance(iterations, list) else []


def _backfill_subagent_usage(transcript_path: Path) -> List[Dict]:
    """One usage record per reply of the subagents this session ran, which Claude Code writes under subagents/
    beside the transcript: the reply's first line's time and its largest copy, as the live hook bills it. The
    server bills each to the turn that ran it. No content leaves the machine."""
    subdir = None
    for candidate in (transcript_path.with_suffix('') / 'subagents', transcript_path.parent / 'subagents'):
        if candidate.is_dir() and not _is_reparse_point(candidate) and not _is_reparse_point(candidate.parent):
            subdir = candidate
            break
    if subdir is None:
        return []
    # reply id -> (usage, sidechain) for the reply and each advisor turn in it, kept apart as the hook keeps them.
    replies, advisors, first = {}, {}, {}
    for path in sorted(_backfill_jsonl_files(subdir)):
        try:
            if not path.is_file() or path.stat().st_size > BACKFILL_MAX_FILE_BYTES:
                continue
            with open(path, 'r', encoding='utf-8') as f:
                # Bounded pieces: a line longer than a chunk is never held whole, and its pieces don't parse.
                for lineno, line in enumerate(iter(lambda: f.readline(BACKFILL_CHUNK_BYTES), '')):
                    if lineno >= BACKFILL_MAX_LINES_PER_FILE:
                        break
                    try:
                        record = _backfill_usage_record(json.loads(line))
                    except json.JSONDecodeError:
                        continue
                    if record is None:
                        continue
                    reply_id, at = record['message']['id'], _backfill_ts(record['timestamp'])
                    if reply_id not in replies and len(replies) >= BACKFILL_MAX_SUBAGENT_REPLIES:
                        continue
                    if at is not None and (reply_id not in first or at < first[reply_id][0]):
                        first[reply_id] = (at, record['timestamp'])
                    usage, sidechain = record['message']['usage'], record['isSidechain']
                    if _backfill_keep(replies.get(reply_id), usage, sidechain):
                        replies[reply_id] = (usage, sidechain)
                    parts = advisors.setdefault(reply_id, {})
                    for index, advisor in enumerate(_backfill_advisors(usage)):
                        if _backfill_keep(parts.get(index), advisor, sidechain):
                            parts[index] = (advisor, sidechain)
        except (OSError, UnicodeDecodeError):
            continue
    records = []
    for reply_id, (usage, sidechain) in replies.items():
        parts = advisors.get(reply_id)
        if parts:
            usage = dict(usage, iterations=[parts[i][0] for i in sorted(parts)])
        at, stamp = first.get(reply_id, (None, None))
        if at is not None and not isinstance(stamp, str):
            stamp = at.isoformat().replace('+00:00', 'Z')
        records.append({'type': 'assistant', 'timestamp': stamp, 'isSidechain': sidechain,
                        'message': {'id': reply_id, 'usage': usage}})
    epoch = datetime.fromtimestamp(0, timezone.utc)
    records.sort(key=lambda r: (first.get(r['message']['id']) is None,
                                first.get(r['message']['id'], (epoch,))[0]))
    return records


def _backfill_subagent_owners(entries: List[Dict], boundaries: List[int], records: List[Dict]) -> List[int]:
    """The entry each subagent reply rides with when a session is sliced: the last line of the first exchange that
    ends at or after the reply's first line, the turn the server bills it to. A later reply rides with the last."""
    starts = sorted(set([0] + [b for b in boundaries if b > 0]))
    ends, lasts, latest = [], [], None
    for k, start in enumerate(starts):
        stop = starts[k + 1] if k + 1 < len(starts) else len(entries)
        for entry in entries[start:stop]:
            if isinstance(entry, dict) and entry.get('type') in ('user', 'assistant', 'progress'):
                at = _backfill_ts(entry.get('timestamp'))
                if at is not None and (latest is None or at > latest):
                    latest = at
        if latest is not None:
            ends.append(latest)
            lasts.append(stop - 1)
    owners = []
    for record in records:
        at = _backfill_ts(record.get('timestamp'))
        k = bisect.bisect_left(ends, at) if at is not None else len(ends)
        owners.append(lasts[k] if k < len(lasts) else len(entries) - 1)
    return owners


_BACKFILL_HOOK_PATH: Optional[Path] = None
_BACKFILL_HOOK = None
_BACKFILL_ROOTS: Dict[str, tuple] = {}


def _backfill_use_hook(path: Optional[Path]) -> None:
    global _BACKFILL_HOOK_PATH, _BACKFILL_HOOK
    _BACKFILL_HOOK_PATH, _BACKFILL_HOOK = path, None


def _backfill_hook():
    """The installed hook, whose lookup finds a call's repository as the live hook does; loaded once, never as root."""
    global _BACKFILL_HOOK, _BACKFILL_HOOK_PATH
    # Neither the real nor the effective user may be root, so nothing git starts here can regain it.
    if _BACKFILL_HOOK is None and _BACKFILL_HOOK_PATH is not None and not (hasattr(os, 'getuid') and 0 in (os.getuid(), os.geteuid())):
        path, _BACKFILL_HOOK_PATH = _BACKFILL_HOOK_PATH, None
        try:
            spec = importlib.util.spec_from_file_location('unbound_backfill_hook', str(path))
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _BACKFILL_HOOK = module if callable(getattr(module, '_repo_for_tool_use', None)) else None
        except Exception as e:
            debug_print(f"backfill could not load the hook for repository lookups: {e!r}")
    return _BACKFILL_HOOK


def _backfill_mark_repositories(entry) -> None:
    """Mark each tool call on a transcript line with the repository it worked in, following its cds from the line's folder."""
    if not isinstance(entry, dict) or entry.get('type') != 'assistant':
        return
    message = entry.get('message')
    content = message.get('content') if isinstance(message, dict) else None
    hook = _backfill_hook() if isinstance(content, list) else None
    if hook is None:
        return
    shell_dir = entry.get('cwd') if isinstance(entry.get('cwd'), str) else None
    for block in content:
        if not (isinstance(block, dict) and block.get('type') == 'tool_use' and isinstance(block.get('input'), dict)):
            continue
        tool_input, command = block['input'], block['input'].get('command')
        # A PowerShell command is read in PowerShell's own shape first, as the live hook does.
        if block.get('name') == 'PowerShell' and isinstance(command, str) and hasattr(hook, '_transfer_powershell_text'):
            tool_input = {**tool_input, 'command': hook._transfer_powershell_text(command)}
        try:
            project, _, shell_dir = hook._repo_for_tool_use(block.get('name'), tool_input, shell_dir, _BACKFILL_ROOTS)
        except Exception:
            project = None
        if project:
            block['unbound_project'] = project


def _backfill_drop_file_copies(entry) -> None:
    """Drop the whole-file copies a file tool's result carries, as the live hook does."""
    result = entry.get('toolUseResult') if isinstance(entry, dict) else None
    if isinstance(result, dict):
        entry['toolUseResult'] = {k: v for k, v in result.items()
                                  if k not in ('originalFile', 'originalFileContents', 'original_file', 'updated_file')}


def _backfill_unmark(entries) -> bool:
    """Drop the repository marks from these lines; whether any were there."""
    dropped = False
    for entry in entries:
        message = entry.get('message') if isinstance(entry, dict) else None
        content = message.get('content') if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.pop('unbound_project', None) is not None:
                dropped = True
    return dropped


def _backfill_collect_session(transcript_path: Path) -> Optional[Dict]:
    """Read a transcript and return {session_id, entries} for server-side parsing.
    The client only JSON-decodes lines and pulls a session id — all semantic
    parsing happens server-side in
    webapp.services.coding_tools_backfill_service."""
    entries = []
    session_id = None
    try:
        with open(transcript_path, 'r', encoding='utf-8') as f:
            for lineno, line in enumerate(f):
                # The id is looked for only as far as _backfill_first_session_id looks; the content is read whole.
                if not session_id and lineno >= BACKFILL_MAX_LINES_PER_FILE:
                    return None
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except (json.JSONDecodeError, RecursionError):
                    continue
                _backfill_mark_repositories(entry)
                _backfill_drop_file_copies(entry)
                entries.append(entry)
                if not session_id:
                    sid = entry.get('sessionId') or entry.get('session_id')
                    if sid:
                        session_id = sid
    except (OSError, UnicodeDecodeError):
        return None
    except Exception:
        return None

    if not session_id or not entries:
        return None
    session = {'session_id': session_id, 'entries': entries}
    try:
        subagents = _backfill_subagent_usage(transcript_path)
    except Exception:
        # The session still uploads without its subagents rather than not at all.
        subagents = []
    if subagents:
        session['subagents'] = subagents
    return session


def _backfill_state_path(home: Path) -> Path:
    return home / '.claude' / 'hooks' / BACKFILL_STATE_FILE


def _backfill_read_state(home: Path) -> Dict[str, object]:
    """{completed_at, cursor, cursor_path, force_epoch}. completed_at is when a walk last
    finished; cursor/cursor_path/force_epoch mark a walk still in progress (position and
    the request it serves). A bare float, which finished walks still write so older
    installers can read it, is completed_at."""
    state: Dict[str, object] = {'completed_at': None, 'cursor': None, 'force_epoch': None,
                                'cursor_path': None}
    try:
        raw = json.loads(_backfill_state_path(home).read_text().strip())
    except (OSError, ValueError):
        return state
    if isinstance(raw, (int, float)):
        raw = {'completed_at': raw}
    if not isinstance(raw, dict):
        return state
    for key in ('completed_at', 'cursor', 'force_epoch'):
        value = raw.get(key)
        # Ignore corrupt or future timestamps (clock skew).
        if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value <= time.time():
            state[key] = float(value)
    path_value = raw.get('cursor_path')
    if isinstance(path_value, str) and path_value:
        state['cursor_path'] = path_value
    return state


def _backfill_walk_start(state: Dict[str, object], force_epoch, force_days) -> Tuple[Tuple[float, Optional[str]], bool]:
    """((mtime floor, tie-break path), forced) for a home's first batch in this run. With a
    path the position is exclusive — the walk resumes strictly after it in (mtime, path)
    order — so batches advance through files sharing one mtime."""
    done = state['completed_at'] or time.time() - (BACKFILL_MAX_AGE_DAYS * 86400)
    cursor = state['cursor']
    resume = (cursor, state['cursor_path']) if cursor is not None else (done, None)
    if cursor is not None and state['force_epoch'] is not None and (
            force_epoch is None or state['force_epoch'] == force_epoch):
        # Part-way through a request's walk: carry on, don't restart — also on a config
        # miss, since the server validates the flag and a cancelled request degrades it.
        return resume, True
    if force_epoch is not None and force_epoch > done:
        # The organization's window when it set one, otherwise this installer's own
        # default. Widen only: a window narrower than what this device had already
        # reached would skip the band in between, and the finished walk then advances
        # the cutoff past it, so that history is never visited again.
        window = time.time() - ((force_days or BACKFILL_MAX_AGE_DAYS) * 86400)
        return (resume if resume[0] <= window else (window, None)), True
    return resume, False


def _backfill_write_state_text(home: Path, text: str, name: str = BACKFILL_STATE_FILE) -> None:
    # Write via temp + atomic replace so an overlapping cron run never reads a
    # half-written state.
    try:
        path = _backfill_state_path(home).with_name(name)
        # Checked again at the write, before and after creating hooks: either folder can be linked by now.
        if _backfill_root_is_linked(home / '.claude', path.parent):
            debug_print("backfill state not written: .claude or its hooks folder is a link")
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        if _backfill_root_is_linked(home / '.claude', path.parent):
            debug_print("backfill state not written: .claude or its hooks folder is a link")
            return
        tmp = path.parent / f'{path.name}.{os.getpid()}.tmp'
        tmp.write_text(text)
        os.replace(tmp, path)
    except OSError as e:
        debug_print(f"failed to persist backfill state: {e}")


def _backfill_read_file_resume(home: Path, session: Dict, force_epoch) -> Optional[Dict]:
    """Where this transcript's next slice starts, saved by an earlier run, or None to send it from the top. A point
    saved for another file at this path, or outside the forced walk under way, is not used."""
    try:
        saved = json.loads(_backfill_state_path(home).with_name(BACKFILL_RESUME_FILE).read_text())
        saved = saved[session['transcript_path']]
        if (saved['file_id'] == session['file_id'] and (force_epoch is None or saved['force_epoch'] == force_epoch)
                and all(isinstance(saved[k], int) and not isinstance(saved[k], bool) and saved[k] >= 0
                        for k in ('offset', 'base'))):
            return {k: saved[k] for k in ('offset', 'base', 'latest')}
    except Exception:
        pass
    return None


def _backfill_write_file_resume(home: Path, session: Dict, resume: Dict, force_epoch, forced: bool = False) -> None:
    if forced and force_epoch is None:
        force_epoch = _backfill_read_state(home)['force_epoch']  # config miss mid-walk: keep the latch
    try:
        saved = json.loads(_backfill_state_path(home).with_name(BACKFILL_RESUME_FILE).read_text())
    except (OSError, ValueError):
        saved = {}
    # Transcripts deleted since are dropped, so it holds only the big transcripts still on disk.
    saved = {p: r for p, r in saved.items() if os.path.isfile(p)} if isinstance(saved, dict) else {}
    saved[session['transcript_path']] = dict(resume, file_id=session['file_id'], force_epoch=force_epoch)
    _backfill_write_state_text(home, json.dumps(saved), BACKFILL_RESUME_FILE)


def _backfill_write_cutoff(home: Path, ts: float) -> None:
    # A finished walk: a bare float, the format every installer version reads.
    _backfill_write_state_text(home, str(ts))


def _backfill_write_progress(home: Path, cursor: float, force_epoch: Optional[float],
                             cursor_path: Optional[str] = None, forced: bool = False) -> None:
    # A walk in progress: resume from cursor, keeping the last finished walk's time.
    state = _backfill_read_state(home)
    if forced and force_epoch is None:
        force_epoch = state['force_epoch']  # config miss mid-walk: keep the latch
    _backfill_write_state_text(home, json.dumps(
        {'cursor': cursor, 'cursor_path': cursor_path, 'force_epoch': force_epoch,
         'completed_at': state['completed_at']}))


def _backfill_jsonl_files(root: Path, skip_dirs=()):
    """Every .jsonl under root, never entering or yielding a symlink or Windows junction."""
    for dirpath, dirnames, filenames in os.walk(root):
        base = Path(dirpath)
        dirnames[:] = [d for d in dirnames if d not in skip_dirs and not _is_reparse_point(base / d)]
        for name in filenames:
            if name.endswith('.jsonl') and not _is_reparse_point(base / name):
                yield base / name


def _backfill_root_is_linked(*paths: Path) -> bool:
    """On Windows a linked .claude or projects folder can point into another profile, so it is not walked."""
    return platform.system().lower() == "windows" and any(_is_reparse_point(p) for p in paths)


# Size bands for transcripts over the cap, by upper bound, so a raised cap can be priced from real sizes.
BACKFILL_SKIP_BANDS = (('under_100mb', 100 * 1024 * 1024), ('under_250mb', 250 * 1024 * 1024),
                       ('under_500mb', 500 * 1024 * 1024), ('under_1gb', 1024 ** 3), ('1gb_or_more', None))


def _backfill_empty_stats() -> Dict:
    return {'files_seen': 0, 'unreadable': 0,
            'skipped_over_cap': {'count': 0, 'largest_bytes': 0, 'total_bytes': 0,
                                 'by_size': {name: {'count': 0, 'total_bytes': 0} for name, _ in BACKFILL_SKIP_BANDS}}}


# What this run could not send, for the server to report per device; MDM sends it once, after its uploads.
_backfill_uploader_stats = None


def _backfill_iter_transcripts(root: Path, cutoff_mtime: float, stats: Optional[Dict] = None):
    # Skip hidden, linked, oversized (50MB cap), or files older than cutoff. Subagent files go up with
    # their session (_backfill_subagent_usage). stats counts the transcripts seen and those over the cap.
    stats = stats if stats is not None else _backfill_empty_stats()
    for p in _backfill_jsonl_files(root, skip_dirs=('subagents',)):
        if p.name.startswith('.'):
            continue
        if not p.is_file():
            continue
        try:
            st = p.stat()
            stats['files_seen'] += 1
            if st.st_size > BACKFILL_MAX_FILE_BYTES:
                over = stats['skipped_over_cap']
                over['count'] += 1
                over['total_bytes'] += st.st_size
                over['largest_bytes'] = max(over['largest_bytes'], st.st_size)
                band = over['by_size'][next(n for n, upper in BACKFILL_SKIP_BANDS if upper is None or st.st_size < upper)]
                band['count'] += 1
                band['total_bytes'] += st.st_size
                continue
            if st.st_mtime < cutoff_mtime:
                continue
        except OSError:
            continue
        yield p


def _backfill_first_session_id(transcript_path: Path):
    """The session id _backfill_collect_session would file a transcript under, or None, by its rules up to that id.
    A file that breaks only after it is still counted readable: telling would mean reading every transcript whole."""
    try:
        with open(transcript_path, 'r', encoding='utf-8') as f:
            seen = 0
            # Read in bounded pieces and stopped after one chunk: a transcript the collector reads whole is no bigger.
            for lineno, line in enumerate(iter(lambda: f.readline(BACKFILL_CHUNK_BYTES), '')):
                seen += len(line)
                if lineno >= BACKFILL_MAX_LINES_PER_FILE or seen > BACKFILL_CHUNK_BYTES:
                    return None
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except (json.JSONDecodeError, RecursionError):
                    continue
                if not isinstance(entry, dict):
                    return None
                sid = entry.get('sessionId') or entry.get('session_id')
                if sid:
                    return sid
    except Exception:
        return None
    return None


def _backfill_walk_stats(root: Path) -> Dict:
    """uploader_stats for every transcript under root, whatever its age: how many, which are over the cap, and
    which can't be read."""
    stats = _backfill_empty_stats()
    for path in _backfill_iter_transcripts(root, 0, stats):
        if not _backfill_first_session_id(path):
            stats['unreadable'] += 1
    return stats


def _backfill_oldest_first(paths):
    """(mtime, size, path) oldest first, so a capped walk has a resume point."""
    stamped = []
    now = time.time()
    for p in paths:
        try:
            st = p.stat()
        except OSError:
            continue
        # A future-dated transcript (clock rollback, bad restore) would outrun any
        # storable cursor and pin the walk; it becomes eligible once the clock passes it.
        if st.st_mtime > now:
            continue
        stamped.append((st.st_mtime, st.st_size, p))
    stamped.sort(key=lambda t: (t[0], str(t[2])))
    return stamped


def _backfill_is_real_user_prompt(content) -> bool:
    # Mirror server-side parse_claude_code_session._is_real_user_prompt so the
    # client splits exactly where the server starts a new exchange.
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get('type')
            if btype in ('text', 'input_text'):
                if (block.get('text') or '').strip():
                    return True
            elif btype == 'image':
                return True
    return False


def _backfill_is_exchange_start(entry) -> bool:
    """A real user prompt outside a subagent: where the server starts a new exchange."""
    if not isinstance(entry, dict) or entry.get('isSidechain') or entry.get('type') != 'user':
        return False
    # Another session's message (e.g. a subagent hand-back) is model output, not a prompt.
    if isinstance(entry.get('origin'), dict) and entry['origin'].get('kind') == 'peer':
        return False
    msg = entry.get('message')
    return isinstance(msg, dict) and msg.get('role') == 'user' and _backfill_is_real_user_prompt(msg.get('content'))


def _backfill_exchange_boundaries(entries: List[Dict]) -> List[int]:
    return [i for i, entry in enumerate(entries) if _backfill_is_exchange_start(entry)]


def _backfill_slice_session(session: Dict, max_chunk_bytes: int):
    """Yield session payloads ≤ max_chunk_bytes. Sessions that already fit are
    yielded as-is. Oversized sessions are split at server-side exchange
    boundaries; each slice carries record_index_base = cumulative exchange
    count of all earlier slices so the server's per-record UUID5 seed stays
    globally stable per (org, tool, session, record_index)."""
    session_id = session.get('session_id')
    entries = session.get('entries') or []
    subagents = session.get('subagents') or []
    # A slice is a fresh dict, so the identity has to be carried over explicitly or
    # an oversized session silently loses the attribution the whole change is for.
    identity = {k: session[k] for k in ('device_serial', 'user_email') if session.get(k)}
    try:
        if (len(entries) <= BACKFILL_MAX_ENTRIES_PER_SLICE
                and len(json.dumps(session).encode('utf-8')) <= max_chunk_bytes):
            yield session
            return
        # +2 for the `, ` separator json.dumps puts between array elements.
        entry_sizes = [len(json.dumps(e).encode('utf-8')) + 2 for e in entries]
        subagent_sizes = [len(json.dumps(r).encode('utf-8')) + 2 for r in subagents]
    except (TypeError, ValueError):
        debug_print(f"skipping unserializable session {session_id}")
        return

    boundaries = _backfill_exchange_boundaries(entries)
    # Each subagent reply rides with the exchange it is billed to, so a slice carries the replies its turns hold.
    owners = _backfill_subagent_owners(entries, boundaries, subagents)
    bare_sizes = list(entry_sizes)
    for size, owner in zip(subagent_sizes, owners):
        entry_sizes[owner] += size
    n = len(entries)
    # A slice cut again keeps its place in the session.
    record_index_base = session.get('record_index_base') or 0
    start_idx = 0
    while start_idx < n:
        ends = [b for b in boundaries if b > start_idx]
        if not ends or ends[-1] < n:
            ends.append(n)

        wrap = len(json.dumps({
            'session_id': session_id,
            'record_index_base': record_index_base,
            'entries': [],
            **({'subagents': []} if subagents else {}),
            **identity,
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
            # An exchange over the entry cap on its own still goes alone rather than ending the session.
            if last_fit_end is not None and end_idx - start_idx > BACKFILL_MAX_ENTRIES_PER_SLICE:
                break
            last_fit_end = end_idx
            last_fit_base_count = sum(1 for b in boundaries if start_idx <= b < end_idx)

        if last_fit_end is None and _backfill_unmark(entries[start_idx:ends[0]]):
            # Over only with its marks: sized again unmarked, as it was before marks existed.
            for i in range(start_idx, ends[0]):
                unmarked = len(json.dumps(entries[i]).encode('utf-8')) + 2
                entry_sizes[i] -= bare_sizes[i] - unmarked
                bare_sizes[i] = unmarked
            continue
        # An exchange that fits only without its subagent records still goes, without them, so its turns are kept.
        bare = last_fit_end is None and len(json.dumps({
            'session_id': session_id, 'record_index_base': record_index_base, 'entries': [], **identity,
        }).encode('utf-8')) + sum(bare_sizes[start_idx:ends[0]]) - 2 <= max_chunk_bytes
        if bare:
            last_fit_end = ends[0]
            last_fit_base_count = sum(1 for b in boundaries if start_idx <= b < last_fit_end)
        if last_fit_end is None:
            debug_print(f"skipped session {session_id}: smallest exchange slice exceeds {max_chunk_bytes} bytes")
            return

        slice_payload = {
            'session_id': session_id,
            'record_index_base': record_index_base,
            'entries': entries[start_idx:last_fit_end],
        }
        if subagents and not bare:
            slice_payload['subagents'] = [r for r, owner in zip(subagents, owners)
                                          if start_idx <= owner < last_fit_end]
        slice_payload.update(identity)
        yield slice_payload
        record_index_base += last_fit_base_count
        start_idx = last_fit_end


def _backfill_read_session(transcript_path: Path) -> Optional[Dict]:
    """A transcript up to one chunk read whole; a bigger one as its session id, path and subagent usage, read a slice
    at a time as it is sent (_backfill_read_slice). None when it names no session."""
    try:
        st = transcript_path.stat()
        if st.st_size <= BACKFILL_CHUNK_BYTES:
            return _backfill_collect_session(transcript_path)
    except OSError:
        return None
    session_id = _backfill_first_session_id(transcript_path)
    if not session_id:
        return None
    session = {'session_id': session_id, 'transcript_path': str(transcript_path), 'file_id': [st.st_dev, st.st_ino]}
    try:
        # Read once here, not once per slice.
        subagents = _backfill_subagent_usage(transcript_path)
    except Exception:
        subagents = []
    if subagents:
        session['subagents'] = subagents
    return session


def _backfill_exchanges(f, offset: int, max_bytes: int):
    """(exchange, last) for each exchange of a transcript opened in binary, read line by line from offset: its first
    line's offset, entries, their payload bytes, real prompts and newest time. One over max_bytes keeps no entries."""
    f.seek(offset)
    exchange, whole = None, True
    for raw in iter(lambda: f.readline(max_bytes), b''):
        at, offset, starts_line = offset, offset + len(raw), whole
        whole = raw.endswith(b'\n') or len(raw) < max_bytes
        if not (starts_line and whole):
            # Longer than any slice: read past in pieces, never held whole, and its exchange is too big to send.
            if exchange is None:
                exchange = {'offset': at, 'entries': None, 'bytes': 0, 'prompts': 0, 'newest': None}
            exchange['entries'] = None
            continue
        try:
            entry = json.loads(raw)
        except (ValueError, RecursionError):  # blank, undecodable, unparseable or nested too deep: skipped
            continue
        # Before its size is counted, so a slice still fits with the marks it carries.
        _backfill_mark_repositories(entry)
        _backfill_drop_file_copies(entry)
        starts = _backfill_is_exchange_start(entry)
        if starts and exchange is not None:
            exchange['end'] = at
            yield exchange, False
            exchange = None
        if exchange is None:
            exchange = {'offset': at, 'entries': [], 'bytes': 0, 'prompts': int(starts), 'newest': None}
        if exchange['entries'] is not None:
            exchange['entries'].append(entry)
            exchange['bytes'] += len(json.dumps(entry).encode('utf-8')) + 2
            if exchange['bytes'] > max_bytes and _backfill_unmark(exchange['entries']):
                # Over only with its marks: sent unmarked, as it was before marks existed.
                exchange['bytes'] = sum(len(json.dumps(e).encode('utf-8')) + 2 for e in exchange['entries'])
            if exchange['bytes'] > max_bytes:
                exchange['entries'] = None
        if isinstance(entry, dict) and entry.get('type') in ('user', 'assistant', 'progress'):
            when = _backfill_ts(entry.get('timestamp'))
            if when is not None and (exchange['newest'] is None or when > exchange['newest']):
                exchange['newest'] = when
    if exchange is not None:
        exchange['end'] = offset
        yield exchange, True


def _backfill_read_slice(session: Dict, resume: Optional[Dict], max_bytes: int):
    """(slice, resume) for a transcript too big to read whole: the whole exchanges from resume on that fit one slice,
    and where the next slice starts, or None after the last. None when the file can't be read."""
    resume = resume or {'offset': 0, 'base': 0, 'latest': None}
    records = session.get('subagents') or []
    piece = {'session_id': session['session_id'], 'record_index_base': resume['base'], 'entries': [],
             **({'subagents': []} if records else {}),
             **{k: session[k] for k in ('device_serial', 'user_email') if session.get(k)}}
    # +2: the last item of each array has no `, ` after it, as _backfill_slice_session counts it.
    room = max_bytes - len(json.dumps(piece).encode('utf-8')) + 2
    latest = _backfill_ts(resume['latest'])
    times = [_backfill_ts(r.get('timestamp')) for r in records]
    # A reply rides with the first exchange whose newest line reaches its time, so one at or before the cut went
    # earlier; one with no time rides with the last, as _backfill_subagent_owners assigns them.
    timed = sorted((t, i) for i, t in enumerate(times) if t is not None and (latest is None or t > latest))
    untimed = [i for i, t in enumerate(times) if t is None]
    sizes = [len(json.dumps(r).encode('utf-8')) + 2 for r in records]
    base, used, owned, k = resume['base'], 0, [], 0
    nxt = None
    try:
        with open(session['transcript_path'], 'rb') as f:
            st = os.fstat(f.fileno())
            if session.get('file_id') and [st.st_dev, st.st_ino] != list(session['file_id']):
                # Not the file the walk found: replaced, or swapped for a link since.
                debug_print(f"stopped reading {session['transcript_path']}: the file changed under the walk")
                return None
            if resume['offset']:
                if resume['offset'] <= st.st_size:
                    f.seek(resume['offset'] - 1)
                if resume['offset'] > st.st_size or f.read(1) != b'\n':
                    # No line starts there any more, so the file was replaced: send it from the top.
                    return _backfill_read_slice(session, None, max_bytes)
            for exchange, last in _backfill_exchanges(f, resume['offset'], room):
                newest = exchange['newest']
                reached = newest if newest is not None and (latest is None or newest > latest) else latest
                j = k if reached is None else bisect.bisect_right(timed, (reached, len(records)))
                j = len(timed) if last else j
                mine = [i for _, i in timed[k:j]] + (untimed if last else [])
                mine_bytes = sum(sizes[i] for i in mine)
                entries = exchange['entries']
                fits = entries is not None and used + exchange['bytes'] <= room and (
                    not piece['entries'] or len(piece['entries']) + len(entries) <= BACKFILL_MAX_ENTRIES_PER_SLICE)
                if piece['entries'] and not (fits and used + exchange['bytes'] + mine_bytes <= room):
                    if entries is None:
                        # Too big for any slice: passed over here rather than read again by the next one.
                        debug_print(f"skipped an exchange of session {session['session_id']} over {max_bytes} bytes")
                        base, latest = base + exchange['prompts'], reached
                        if last:
                            break
                    nxt = {'offset': exchange['end'] if entries is None else exchange['offset'], 'base': base,
                           'latest': latest.isoformat() if latest else None}
                    break
                if fits:
                    if used + exchange['bytes'] + mine_bytes > room and _backfill_unmark(entries):
                        # Its subagent usage fits only without the marks: they give way, as that usage went before them.
                        exchange['bytes'] = sum(len(json.dumps(e).encode('utf-8')) + 2 for e in entries)
                    piece['entries'] += entries
                    used += exchange['bytes']
                    # An exchange that fits only without its subagent records still goes, so its turns are kept.
                    if used + mine_bytes <= room:
                        owned += mine
                        used += mine_bytes
                else:
                    # Too big for any slice: the rest of the session still goes, and its prompt still counts.
                    debug_print(f"skipped an exchange of session {session['session_id']} over {max_bytes} bytes")
                base += exchange['prompts']
                latest, k = reached, j
                if not piece['entries']:
                    piece['record_index_base'] = base
    except Exception as e:
        # One unreadable transcript stops only itself.
        debug_print(f"could not read {session['transcript_path']}: {e!r}")
        return None
    if not piece['entries']:
        return None, nxt
    if records:
        piece['subagents'] = [records[i] for i in sorted(owned)]
    return piece, nxt


_DESKTOP_SESSION_MAX_BYTES = 512 * 1024
_IS_JUNCTION = getattr(os.path, 'isjunction', None)
# Reparse tags with this bit redirect to another path (junction, symlink, WSL link); OneDrive placeholders lack it.
_NAME_SURROGATE_BIT = 0x20000000


def _is_reparse_point(path: Path) -> bool:
    """Symlink, or a Windows directory junction. os.path.islink reports False for
    junctions and os.path.isjunction only exists on 3.12+, so the link's reparse tag
    is read too, and an unreadable path is treated as suspect."""
    try:
        if path.is_symlink() or (_IS_JUNCTION and _IS_JUNCTION(path)):
            return True
        return bool(getattr(os.lstat(path), 'st_reparse_tag', 0) & _NAME_SURROGATE_BIT)
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _claude_desktop_support_dirs(home: Path) -> List[Path]:
    r"""Claude Desktop app support dir(s) for a home. Team/SSO desktop sessions
    cache the active account's oauthAccount under local-agent-mode-sessions/ here.

    Taken from unbound.py, keyed off `home` instead of Path.home()/APPDATA: MDM
    backfill walks every profile, so per-process paths would resolve to the
    admin's for all of them. On Windows APPDATA is that user's
    <home>\AppData\Roaming.
    """
    system = platform.system().lower()
    if system == 'darwin':
        return [home / 'Library' / 'Application Support' / 'Claude']
    if system == 'windows':
        # MSIX/Store installs never write %APPDATA%\Claude — Windows redirects it
        # to a per-package LocalCache. Verified on a Windows Server 2022 box where
        # only the second path existed. Both are listed; missing ones are skipped.
        appdata = home / 'AppData'
        return [
            appdata / 'Roaming' / 'Claude',
            appdata / 'Local' / 'Packages' / 'Claude_pzs8sxrjxfjjc' / 'LocalCache' / 'Roaming' / 'Claude',
        ]
    return [home / '.config' / 'Claude']


def _desktop_session_email(home: Path) -> Optional[str]:
    """Fallback for Team/SSO Claude Desktop, where the desktop app doesn't hydrate
    oauthAccount into ~/.claude.json (anthropics/claude-code#57026) but does write
    the active account's oauthAccount (with emailAddress) into each per-session
    sandbox config. These configs are sandbox-writable and thus untrusted, so the
    email is returned only when every session that carries one agrees on a single
    address; any disagreement (multiple accounts, or a forged/injected config) or
    failure yields None, so backfill sends a blank email rather than a wrong one.
    Best effort — never raises. Copied from unbound.py, keyed off `home`."""
    timed = []
    try:
        bases = _claude_desktop_support_dirs(home)
    except Exception:
        return None
    for base in bases:
        # These live under a user-writable AppData. On Windows _run_as_user cannot
        # fork, so the MDM script globs every profile while still elevated; a planted
        # junction would otherwise walk SYSTEM out of the profile. Transcript
        # collection already skips symlinks, this mirrors that.
        if _is_reparse_point(base):
            debug_print("skipping reparse-point desktop support dir")
            continue
        try:
            base_real = base.resolve(strict=True)
        except OSError:
            continue
        try:
            # list() forces the lazy glob traversal to happen inside this guard —
            # a mid-iteration traversal error (e.g. an unreadable subdir) then only
            # skips this base instead of aborting the whole scan.
            candidates = list((base / 'local-agent-mode-sessions').glob('*/*/local_*/.claude/.claude.json'))
        except Exception:
            continue
        for path in candidates:
            # stat per file so one unreadable/vanished entry can't poison the sort.
            try:
                if not path.is_file() or _is_reparse_point(path):
                    continue
                # Resolving and re-containing catches a junction at any level of the
                # globbed path, not just the leaf.
                path.resolve(strict=True).relative_to(base_real)
                timed.append((path.stat().st_mtime, path))
            except (OSError, ValueError):
                continue
    timed.sort(key=lambda t: t[0], reverse=True)
    found = None
    found_key = None
    for _, path in timed:
        # A session that exists but can't be read (oversized, IO/parse error) is a
        # blind spot — it could belong to a different account, so we can't verify
        # agreement. Return blank rather than fall through to a possibly-stale email.
        # Bound the read itself (read MAX+1 bytes) rather than trusting a separate
        # stat(): a rewrite-after-stat race can't feed an unbounded file into read.
        try:
            with open(path, 'rb') as f:
                data = f.read(_DESKTOP_SESSION_MAX_BYTES + 1)
            if len(data) > _DESKTOP_SESSION_MAX_BYTES:
                return None
            oauth = json.loads(data.decode('utf-8')).get('oauthAccount')
        except Exception:
            return None
        if not isinstance(oauth, dict):
            continue
        raw = oauth.get('emailAddress')
        email = raw.strip() if isinstance(raw, str) else ''
        if not email:
            continue
        key = email.lower()
        if found_key is None:
            found, found_key = email, key
        elif key != found_key:
            return None  # accounts disagree — blank over wrong
    return found


def _backfill_account_email(home: Path) -> Optional[str]:
    """Signed-in email for a home, in the same order read_account_identity uses:
    oauthAccount in ~/.claude.json first, then the Team/SSO desktop session cache.

    Team/SSO desktop never hydrates oauthAccount, so skipping the fallback would
    leave exactly those users unattributed — the case this change exists to fix.
    """
    email = None
    try:
        account_file = home / '.claude.json'
        # Same reason the desktop-session scan is guarded: on Windows _run_as_user
        # cannot fork, so this read happens as SYSTEM across every profile. A link
        # planted here would otherwise pull another user's address into this
        # profile's sessions. Containment rather than refusal, so a dotfiles symlink
        # inside the same home still resolves.
        if _is_reparse_point(account_file):
            account_file.resolve(strict=True).relative_to(home.resolve(strict=True))
        config = json.loads(account_file.read_text(encoding='utf-8'))
        oauth = config.get('oauthAccount')
        if isinstance(oauth, dict):
            raw = oauth.get('emailAddress')
            if isinstance(raw, str) and raw.strip():
                email = raw.strip()
    except FileNotFoundError:
        debug_print("no .claude.json for this home")
    except Exception as e:
        debug_print(f"could not read oauthAccount: {e!r}")
    if not email:
        try:
            email = _desktop_session_email(home)
        except Exception as e:
            debug_print(f"desktop session email lookup failed: {e!r}")
            email = None
    if not email:
        debug_print("no signed-in email resolved; backfill will send none")
    return email


def _backfill_attach_identity(sessions: List[Dict], serial: Optional[str], email: Optional[str]) -> None:
    """Carry the device serial and signed-in email alongside the sessions.

    Without them the server attributes replayed history to whichever application
    owns the upload key, which under MDM is the admin's rather than the person who
    actually ran the session. Either field may be absent; the server maps on what
    it gets.
    """
    for session in sessions:
        if serial:
            session['device_serial'] = serial
        if email:
            session['user_email'] = email


def _backfill_read_batch(stamped) -> Tuple[List[Dict], object]:
    """Read (mtime, size, path) oldest first up to one batch. Returns (sessions, capped):
    capped is False, or the (mtime, path) position of the last file read — an exclusive
    resume point, so files sharing one mtime never pin the walk in place."""
    sessions: List[Dict] = []
    bytes_read, last, skipped = 0, None, 0
    capped = streaming = False
    for mtime, size, transcript_path in stamped:
        # Every session is held in memory (then pickled back through a pipe) before
        # upload, so a batch is bounded by bytes as well as count. A heavy profile
        # had one unbatched run reach 17 GB and outlive the MDM timeout. A transcript
        # over one chunk is sent a slice at a time (_backfill_stream_file), in a batch of its own.
        if len(sessions) >= BACKFILL_MAX_SESSIONS_PER_RUN or (last is not None and (
                streaming or size > BACKFILL_CHUNK_BYTES or bytes_read + size > BACKFILL_BATCH_BYTES)):
            capped = last
            break
        bytes_read += size
        last = (mtime, str(transcript_path))
        session = _backfill_read_session(transcript_path)
        if session:
            sessions.append(session)
            streaming = 'transcript_path' in session
            # Subagent usage rides with its session, so it is held in the batch too.
            bytes_read += len(json.dumps(session.get('subagents') or []))
        else:
            skipped += 1
    if skipped:
        debug_print(f"backfill batch skipped {skipped} transcripts with no readable session")
    return sessions, capped


def _backfill_collect_sessions(home_dir: Path, force_epoch=None, force_days=None,
                               start=None) -> Tuple[List[Dict], bool, bool]:
    # Must run inside _run_as_user (reads transcripts as the target user).
    # Returns (sessions, capped, forced). capped is False, or the (mtime, path) position
    # to resume strictly after: files are read in (mtime, path) order, so the next
    # batch (start) picks up there instead of re-reading the same slice forever.
    projects_root = home_dir / '.claude' / 'projects'
    if not projects_root.exists() or _backfill_root_is_linked(home_dir / '.claude', projects_root):
        # Three values like every other exit: the caller unpacks one shape, and a
        # profile with no history here was not behind the request either.
        return [], False, False
    position, forced = _backfill_walk_start(_backfill_read_state(home_dir), force_epoch, force_days)
    if start is not None:
        # A later batch of this run: the first batch already decided the window.
        position = start
    stamped = _backfill_oldest_first(_backfill_iter_transcripts(projects_root, position[0]))
    if position[1] is not None:
        stamped = [t for t in stamped if (t[0], str(t[2])) > position]
    sessions, capped = _backfill_read_batch(stamped)
    # Read here rather than in run_backfill: this runs privilege-dropped as the
    # owner, so another user's home is never read as root.
    _backfill_attach_identity(sessions, None, _backfill_account_email(home_dir))
    return sessions, capped, forced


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
        # No 100-continue wait: on a stalled server curl reported it as "HTTP 100".
        cmd += ["-H", "Expect:", "--data-binary", "@-"]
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
        # curl transport error (DNS/TLS/refused/timeout); -sS keeps the message on stderr.
        debug_print(f"{method} failed, curl exit {result.returncode}: "
                    f"{(result.stderr or b'').decode('utf-8', 'replace').strip()}")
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


def _backfill_put_budget_seconds(reserve: int = BACKFILL_STATS_RESERVE_SECONDS) -> int:
    # What one PUT may take and still leave from-s3 its turn, and the closing report its reserve, before the soft stop.
    return int(BACKFILL_SOFT_STOP_SECONDS - (time.time() - _SCRIPT_START)) - BACKFILL_FROM_S3_RESERVE_SECONDS - reserve


def _backfill_has_time_for_a_chunk(reserve: int = BACKFILL_STATS_RESERVE_SECONDS) -> bool:
    return _backfill_put_budget_seconds(reserve) >= BACKFILL_PUT_MIN_SECONDS


def _backfill_from_s3_timeout_seconds() -> int:
    # Per attempt, sized so the whole call's subprocess budget (four attempts plus 20s) ends before the hard deadline.
    seconds_left = BACKFILL_DEADLINE_SECONDS - (time.time() - _SCRIPT_START) - BACKFILL_FROM_S3_SLACK_SECONDS
    return int(max(BACKFILL_FROM_S3_MIN_SECONDS, min(30, (seconds_left - 20) / 4)))


def _backfill_upload_chunk(api_key: str, backend_url: str, sessions: List[Dict],
                           force: bool = False) -> Optional[bool]:
    # None when the chunk ran out of time before its PUT could start: a stop, not a failed upload.
    # The closing report (no sessions) is the one upload that may use the reserve.
    reserve = BACKFILL_STATS_RESERVE_SECONDS if sessions else 0
    payload = {'tool_type': BACKFILL_TOOL_TYPE, 'sessions': sessions}
    if _backfill_uploader_stats is not None:
        payload['uploader_stats'] = _backfill_uploader_stats
    if force:
        # Marks this upload as the org's requested re-walk. The server still checks the
        # request itself, so this only narrows what force applies to; it cannot grant it.
        payload['force'] = True
    payload_bytes = json.dumps(payload).encode('utf-8')

    auth_headers = _backfill_edr_headers({
        'Authorization': f'Bearer {api_key}',
        'Content-Type': 'application/json',
    })

    for _ in range(BACKFILL_PUT_ATTEMPTS):
        if not _backfill_has_time_for_a_chunk(reserve):
            debug_print("S3 PUT not started: too close to the soft stop")
            return None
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

        # Measured after the link request, whose own retries can use up to two minutes.
        put_cap = _backfill_put_budget_seconds(reserve)
        if put_cap < BACKFILL_PUT_MIN_SECONDS:
            debug_print("S3 PUT not started: the link request used the time left")
            return None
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
        timeout=_backfill_from_s3_timeout_seconds(),
    )
    if code < 200 or code >= 300:
        debug_print(f"from-s3 request failed: HTTP {code}")
        return False

    # Rest as long as the upload took (at most 30s), so a long history holds the uplink half the time at most.
    rest = min(max(time.time() - put_started, 0), 30)
    # Never into the time the next chunk needs before the soft stop.
    time.sleep(max(min(rest, _backfill_put_budget_seconds() - BACKFILL_PUT_MIN_SECONDS), 0))
    return True


class _BackfillOutOfTime(Exception):
    """A chunk was left unsent because it would not fit before the soft stop; carries the sessions sent so far."""


def _backfill_send_sessions(api_key: str, backend_url: str, sessions: List[Dict],
                            forced: bool = False) -> Tuple[int, int, int]:
    """Return (sessions_sent, chunks_sent, chunks_failed). sessions_sent counts
    distinct input session_ids that landed at least one successful chunk. Stops at
    the first failed chunk: against a hung backend each one burns ~2 min of curl
    retries, and the caller keeps the whole batch for the next run anyway.
    Raises _BackfillOutOfTime, not a failed chunk, when the next chunk has no time left."""
    chunks_total = 0
    chunks_sent = 0
    sessions_sent_ids: set = set()
    current_chunk: List[Dict] = []
    current_size = 2
    skipped = 0

    def _flush():
        nonlocal current_chunk, current_size, chunks_total, chunks_sent
        if not current_chunk:
            return
        if not _backfill_has_time_for_a_chunk():
            raise _BackfillOutOfTime(len(sessions_sent_ids))
        landed = _backfill_upload_chunk(api_key, backend_url, current_chunk, forced)
        if landed is None:
            raise _BackfillOutOfTime(len(sessions_sent_ids))
        chunks_total += 1
        if landed:
            chunks_sent += 1
            for s in current_chunk:
                sessions_sent_ids.add(s.get('session_id'))
        current_chunk = []
        current_size = 2

    for session in sessions:
        if chunks_sent < chunks_total:
            break
        for slice_session in _backfill_slice_session(session, BACKFILL_CHUNK_BYTES):
            if chunks_sent < chunks_total:
                break
            try:
                slice_bytes = len(json.dumps(slice_session).encode('utf-8'))
            except (TypeError, ValueError):
                skipped += 1
                continue
            if slice_bytes > BACKFILL_CHUNK_BYTES:
                skipped += 1
                continue
            if current_chunk and current_size + slice_bytes + 1 > BACKFILL_CHUNK_BYTES:
                _flush()
            current_chunk.append(slice_session)
            current_size += slice_bytes + 1

    if chunks_sent == chunks_total:
        _flush()
    if skipped:
        debug_print(f"backfill skipped {skipped} session slices that could not be sent")
    return len(sessions_sent_ids), chunks_sent, chunks_total - chunks_sent


_WIN_THREAD_BACKGROUND_BEGIN = 0x00010000
_WIN_THREAD_BACKGROUND_END = 0x00020000


def _set_backfill_thread_mode(mode: int) -> bool:
    try:
        import ctypes
        from ctypes import wintypes
        # A private, typed kernel32: through the shared untyped windll the pointer-sized
        # GetCurrentThread pseudo-handle is truncated and SetThreadPriority fails (error 6).
        k32 = ctypes.WinDLL('kernel32', use_last_error=True)
        k32.GetCurrentThread.restype = wintypes.HANDLE
        k32.GetCurrentThread.argtypes = []
        k32.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
        k32.SetThreadPriority.restype = wintypes.BOOL
        if k32.SetThreadPriority(k32.GetCurrentThread(), mode):
            return True
        debug_print(f"SetThreadPriority({mode:#x}) failed: error {ctypes.get_last_error()}")
    except Exception as e:
        debug_print(f"SetThreadPriority({mode:#x}) failed: {e}")
    return False


def _lower_backfill_priority() -> bool:
    # Backfill is catch-up work: yield CPU and disk to the person using the machine.
    # Windows lowers only the calling (backfill) thread; returns True if that needs undoing.
    if os.name == 'nt':
        return _set_backfill_thread_mode(_WIN_THREAD_BACKGROUND_BEGIN)
    try:
        os.nice(19)
    except (OSError, AttributeError) as e:
        debug_print(f"lowering backfill priority failed: {e}")
    return False


def _restore_backfill_priority(lowered: bool) -> None:
    if lowered:
        _set_backfill_thread_mode(_WIN_THREAD_BACKGROUND_END)


def _run_backfill_low_priority(api_key: str, backend_url: str, user_homes: List[Tuple[str, Path]]) -> None:
    lowered = _lower_backfill_priority()
    try:
        run_backfill(api_key, backend_url, user_homes)
    finally:
        _restore_backfill_priority(lowered)


def _run_backfill_bounded(api_key: str, backend_url: str, user_homes: List[Tuple[str, Path]]) -> None:
    """Best-effort backfill, bounded from script start so it can never fail the policy."""
    budget = BACKFILL_DEADLINE_SECONDS - (time.time() - _SCRIPT_START)
    if budget <= 0:
        print("[backfill] Skipped — setup used the time budget; backfill retries on the next run.")
        return
    if os.name != 'posix':
        worker = threading.Thread(
            target=_run_backfill_low_priority, args=(api_key, backend_url, user_homes), daemon=True,
        )
        worker.start()
        worker.join(budget)
        if worker.is_alive():
            print("[backfill] Did not finish in time — setup is complete; backfill retries on the next run.")
        return
    # flush so the fork cannot replay buffered output
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        pid = os.fork()
    except OSError as e:
        print(f"[backfill] Skipped — could not start ({e}); backfill retries on the next run.", file=sys.stderr)
        return
    if pid == 0:
        try:
            os.setsid()
            # self-destruct even if the parent dies first
            signal.signal(signal.SIGALRM, lambda *_: os.killpg(0, signal.SIGKILL))
            signal.alarm(int(budget) + 5)
            _lower_backfill_priority()
            run_backfill(api_key, backend_url, user_homes)
            sys.stdout.flush()
            sys.stderr.flush()
        finally:
            os._exit(0)
    _wait_backfill_child(pid, time.time() + budget)


def _wait_backfill_child(pid: int, deadline: float) -> None:
    try:
        while time.time() < deadline:
            done_pid, _ = os.waitpid(pid, os.WNOHANG)
            if done_pid:
                return
            time.sleep(1)
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass
        os.waitpid(pid, 0)
    except OSError as e:
        debug_print(f"backfill child wait failed: {e}")
        return
    print("[backfill] Did not finish in time — setup is complete; backfill retries on the next run.")


class _BackfillRun:
    """What every home in one run shares: where to upload, the force request, pacing."""

    def __init__(self, api_key: str, backend_url: str, device_serial: Optional[str], force_config,
                 completed_watermark: float):
        self.api_key, self.backend_url = api_key, backend_url
        self.device_serial = device_serial
        self.force_epoch, self.force_days = force_config
        self.completed_watermark = completed_watermark
        self.slowest_batch = 0.0
        self.uploads_failed = 0
        self.stopped_by_time = False

    def has_time_for_a_batch(self) -> bool:
        # Start a batch only if even the slowest one so far would land before the soft stop, less the
        # closing report's reserve.
        margin = max(BACKFILL_MIN_MARGIN_SECONDS, 1.5 * self.slowest_batch)
        return BACKFILL_SOFT_STOP_SECONDS - BACKFILL_STATS_RESERVE_SECONDS - (time.time() - _SCRIPT_START) >= margin

    def out_of_time(self) -> bool:
        """No batch fits any more; remembered, so the run reports it stopped for time."""
        if self.has_time_for_a_batch():
            return False
        self.stopped_by_time = True
        return True

    def outcome(self, statuses: set) -> str:
        # A home whose history could not be read was never processed, so the run did not complete.
        if statuses & {'failed', 'unreadable'}:
            return 'failed'
        if self.stopped_by_time:
            return 'stopped_by_time_limit'
        # History left with time to spare: a batch cap (or a cursor that stopped moving) ended it.
        return 'stopped_by_cap' if 'more' in statuses else 'completed'

    def upload(self, sessions: List[Dict], forced: bool) -> Tuple[int, int, bool]:
        """(sessions_sent, chunks_failed, out_of_time) for one batch."""
        _backfill_attach_identity(sessions, self.device_serial, None)
        try:
            sent, _, failed = _backfill_send_sessions(self.api_key, self.backend_url, sessions, forced)
        except _BackfillOutOfTime as stop:
            self.stopped_by_time = True
            return stop.args[0], 0, True
        self.uploads_failed += failed
        return sent, failed, False


def _backfill_read_slice_or_false(session: Dict, resume: Optional[Dict], max_bytes: int):
    """_backfill_read_slice, with False for a file it cannot read: None is what a failed privilege drop returns."""
    result = _backfill_read_slice(session, resume, max_bytes)
    return False if result is None else result


def _backfill_stream_file(run: _BackfillRun, user_home: Tuple[str, Path], session: Dict,
                          forced: bool) -> Tuple[int, Optional[str]]:
    """Send a transcript too big to read whole a slice at a time, each read as its owner, saving where the next one
    starts once it lands so a later run carries on there. (sessions sent, status to stop the home with, or None)."""
    username, home_dir = user_home
    sent, tag = 0, run.force_epoch if forced else None
    # Attached before the slices are cut, so each one's size counts it.
    _backfill_attach_identity([session], run.device_serial, None)
    resume = _run_as_user(username, _backfill_read_file_resume, home_dir, session, tag)
    while True:
        if run.out_of_time():
            return sent, 'more'
        began = time.time()
        result = _run_as_user(username, _backfill_read_slice_or_false, session, resume, BACKFILL_CHUNK_BYTES)
        if result is None:
            return sent, 'unreadable'
        if result is False:
            # Skipped like any unreadable file, so the walk saves progress past it instead of stopping here every run.
            return sent, None
        piece, resume = result
        if piece:
            landed, failed, out_of_time = run.upload([piece], forced)
            if failed:
                return sent, 'failed'
            if out_of_time:
                return sent, 'more'
            sent = max(sent, landed)
        run.slowest_batch = max(run.slowest_batch, time.time() - began)
        if resume is None:
            # The point saved last is where the last slice starts: an append re-sends that slice onward, not the file.
            return sent, None
        _run_as_user(username, _backfill_write_file_resume, home_dir, session, resume, tag, forced)


def _backfill_drain_home(run: _BackfillRun, user_home: Tuple[str, Path]) -> Tuple[int, int, str]:
    """Collect and upload one home a batch at a time, saving progress after each
    upload lands. Returns (sessions_sent, batches, status); status is 'done',
    'more' (history left for the next run), 'failed' or 'unreadable'."""
    username, home_dir = user_home
    if _backfill_root_is_linked(home_dir / '.claude', home_dir / '.claude' / 'projects', home_dir / '.claude' / 'hooks'):
        # Refused, not empty: writing the cutoff would follow the link into another profile as SYSTEM.
        return 0, 0, 'unreadable'
    start, home_forced, sent_total, batches = None, None, 0, 0
    for _ in range(BACKFILL_MAX_BATCHES_PER_HOME):
        if run.out_of_time():
            return sent_total, batches, 'more'
        began = time.time()
        result = _run_as_user(username, _backfill_collect_sessions, home_dir,
                              run.force_epoch, run.force_days, start)
        if result is None:
            # Unreadable (fork/perms): leave the cutoff, or its history is skipped for good.
            return sent_total, batches, 'unreadable'
        sessions, capped, forced = result
        # The first batch decides; the rest of this home's walk serves the same request.
        home_forced = forced if home_forced is None else home_forced
        # A head names a transcript to stream, never a session to send.
        heads = [s for s in sessions if 'transcript_path' in s]
        sessions = [s for s in sessions if 'transcript_path' not in s]
        if sessions:
            sent, failed, out_of_time = run.upload(sessions, home_forced)
            sent_total, batches = sent_total + sent, batches + 1
            if failed:
                return sent_total, batches, 'failed'
            if out_of_time:
                # Before progress is saved, so the next run sends this batch again from its start.
                return sent_total, batches, 'more'
        run.slowest_batch = max(run.slowest_batch, time.time() - began)
        for head in heads:
            sent, stopped = _backfill_stream_file(run, user_home, head, home_forced)
            sent_total, batches = sent_total + sent, batches + 1
            if stopped:
                return sent_total, batches, stopped
        if not capped:
            # The pre-fetch watermark, not now: a force request that arrived mid-run
            # must still read as pending on the next run.
            _run_as_user(username, _backfill_write_cutoff, home_dir, run.completed_watermark)
            return sent_total, batches, 'done'
        # A legacy bool cap or a resume point that did not move cannot make progress.
        if isinstance(capped, bool) or (start is not None and capped <= start):
            return sent_total, batches, 'more'
        start = (min(capped[0], time.time()), capped[1])
        _run_as_user(username, _backfill_write_progress, home_dir, start[0],
                     run.force_epoch if home_forced else None, start[1], home_forced)
    return sent_total, batches, 'more'


def _backfill_report(sessions_sent: int, batches: int, statuses: set) -> None:
    if not batches and statuses <= {'done', 'unreadable'}:
        print("[backfill] No past sessions found.")
        return
    line = f"[backfill] Queued {sessions_sent} sessions in {batches} batches."
    if 'failed' in statuses:
        line += " Some uploads failed and will retry on the next run."
    if 'more' in statuses:
        line += " More history remains and will continue on the next run."
    print(line)


def _backfill_home_stats(home_dir: Path) -> Dict:
    projects_root = home_dir / '.claude' / 'projects'
    # The same folders _backfill_drain_home refuses, so a profile it won't upload adds nothing.
    if not projects_root.exists() or _backfill_root_is_linked(
            home_dir / '.claude', projects_root, home_dir / '.claude' / 'hooks'):
        return _backfill_empty_stats()
    return _backfill_walk_stats(projects_root)


def _backfill_add_stats(total: Dict, part: Optional[Dict]) -> None:
    if not part:
        return
    total['files_seen'] += part['files_seen']
    total['unreadable'] += part['unreadable']
    over, more = total['skipped_over_cap'], part['skipped_over_cap']
    over['count'] += more['count']
    over['total_bytes'] += more['total_bytes']
    over['largest_bytes'] = max(over['largest_bytes'], more['largest_bytes'])
    for name, band in more['by_size'].items():
        over['by_size'][name]['count'] += band['count']
        over['by_size'][name]['total_bytes'] += band['total_bytes']


def _backfill_outcome_path(home: Path) -> Path:
    return _backfill_state_path(home).with_name(BACKFILL_OUTCOME_FILE)


def _backfill_read_outcome(home: Path) -> Optional[str]:
    try:
        value = _backfill_outcome_path(home).read_text().strip()
    except OSError:
        return None
    return value if value in BACKFILL_OUTCOMES else None


def _backfill_clear_outcome(home: Path) -> None:
    path = _backfill_outcome_path(home)
    if _backfill_root_is_linked(home / '.claude', path.parent):
        return  # never delete through a link into another profile
    try:
        path.unlink()
    except OSError:
        pass


def _backfill_save_outcome(user_homes: List[Tuple[str, Path]], outcome: str) -> None:
    # In every profile, each as its own user; the next run takes the first it finds. Never raises: it also
    # runs from the error path.
    for username, home_dir in user_homes:
        try:
            _run_as_user(username, _backfill_write_state_text, home_dir, outcome, BACKFILL_OUTCOME_FILE)
        except Exception as e:
            debug_print(f"backfill outcome not saved for {username}: {e}")


def _backfill_take_outcome(user_homes: List[Tuple[str, Path]]) -> Optional[str]:
    """The outcome an earlier run could not send. Replaced by stopped_by_time_limit until this run reports:
    the hard deadline kills a run with no chance to save anything, and that is how such a run ended."""
    found = (_run_as_user(username, _backfill_read_outcome, home_dir) for username, home_dir in user_homes)
    previous = next((outcome for outcome in found if outcome), None)
    _backfill_save_outcome(user_homes, 'stopped_by_time_limit')
    return previous


def _backfill_send_outcome(run: _BackfillRun, user_homes: List[Tuple[str, Path]], outcome: str,
                           previous: Optional[str]) -> None:
    """The run's closing upload: the counts when there is time to walk for them, how the run ended, and an
    earlier run's unsent outcome. Left on disk for the next run when it can't go."""
    global _backfill_uploader_stats
    stats: Dict = {}
    # Walked after the uploads, with the time left, so a large history never holds an upload back.
    if run.has_time_for_a_batch():
        stats = _backfill_empty_stats()
        for username, home_dir in user_homes:
            _backfill_add_stats(stats, _run_as_user(username, _backfill_home_stats, home_dir))
    stats.update(outcome=outcome, uploads_failed=run.uploads_failed)
    if previous:
        stats['previous_outcome'] = previous
    _backfill_uploader_stats = stats
    try:
        sent = _backfill_upload_chunk(run.api_key, run.backend_url, []) is True
    finally:
        _backfill_uploader_stats = None  # data uploads never carry it
    if not sent:
        debug_print(f"backfill outcome {outcome} not sent; the next run sends it")
        _backfill_save_outcome(user_homes, outcome)
        return
    for username, home_dir in user_homes:
        try:
            _run_as_user(username, _backfill_clear_outcome, home_dir)
        except Exception as e:  # sent already; only the next run's previous_outcome can be off
            debug_print(f"backfill outcome not cleared for {username}: {e}")


def run_backfill(api_key: str, backend_url: str, user_homes: List[Tuple[str, Path]]) -> None:
    """Walk every user's ~/.claude/projects and seed historical sessions.

    MDM /get_application_api_key/ returns one per-device key, so the upload is
    shared. Each session carries its own home's signed-in email plus the machine
    serial, which is what lets the server attribute a profile's history to the
    person who ran it rather than to the key's owner."""
    global _backfill_uploader_stats
    _backfill_uploader_stats = None
    if os.environ.get('UNBOUND_BACKFILL_DISABLED') == '1':
        debug_print("UNBOUND_BACKFILL_DISABLED=1 — skipping backfill")
        return

    reported, run, previous = False, None, None
    try:
        if not user_homes:
            debug_print("no user homes found — skipping backfill")
            return
        previous = _backfill_take_outcome(user_homes)
        # Loaded inside each user's process, where git trusts their repos. Windows MDM runs as SYSTEM, which git
        # refuses in a user's repo, so that history goes unmarked.
        _backfill_use_hook(None if platform.system().lower() == 'windows'
                           else get_managed_settings_dir() / 'hooks' / 'unbound.py')
        device_serial = get_device_identifier()
        # Watermark first: a force request filed after this instant must stay pending.
        completed_watermark = time.time()
        # Fetched once, before privileges are dropped: one call per device, not per profile.
        run = _BackfillRun(api_key, backend_url, device_serial,
                           _backfill_force_config(api_key, backend_url), completed_watermark)
        sessions_sent, batches, statuses = 0, 0, set()
        for user_home in user_homes:
            try:
                sent, home_batches, status = _backfill_drain_home(run, user_home)
            except Exception as e:
                # One profile's failure must not cost the others their turn.
                print(f"[backfill] Skipped one profile due to error: {e}", file=sys.stderr)
                sent, home_batches, status = 0, 0, 'failed'
            debug_print(f"backfill {user_home[0]}: {status}, {sent} sessions in {home_batches} batches")
            sessions_sent, batches = sessions_sent + sent, batches + home_batches
            statuses.add(status)
        _backfill_send_outcome(run, user_homes, run.outcome(statuses), previous)
        reported = True
        _backfill_report(sessions_sent, batches, statuses)
    except Exception as e:
        print(f"[backfill] Skipped due to error: {e}", file=sys.stderr)
        if user_homes and not reported:
            _backfill_report_crash(run or _BackfillRun(api_key, backend_url, None, (None, None), time.time()),
                                   user_homes, previous)


def _backfill_report_crash(run, user_homes, previous) -> None:
    """A run that raised before its closing upload sends 'failed' now, with any earlier unsent outcome; what
    can't go is saved for the next run."""
    try:
        _backfill_send_outcome(run, user_homes, 'failed', previous)
    except Exception as e:
        debug_print(f"backfill failed outcome not sent: {e}")
        _backfill_save_outcome(user_homes, 'failed')


def detect_install_state(skip_settings: bool = False) -> Optional[str]:
    """Inspect the managed-settings target BEFORE it gets overwritten.
    'fresh' (neither our hook entries nor the script), 'persisted' (both),
    'tampered' (one without the other), None when the config was unreadable.
    With skip_settings no config is written, so the hook script is the marker."""
    try:
        managed_dir = get_managed_settings_dir()
        script_path = managed_dir / "hooks" / "unbound.py"
        if skip_settings:
            return 'persisted' if script_path.exists() else 'fresh'
        # managed-settings.json is shared with org/Enterprise policy, so the file
        # existing is not our install; only our own hook entries are.
        try:
            registered = _unbound_hooks_registered(
                [managed_dir / "managed-settings.d" / "unbound.json",
                 managed_dir / "managed-settings.json"], script_path)
        except ValueError:
            # Claude Code refuses a config it cannot parse, ours included, so
            # enforcement is dead rather than unknown.
            return 'tampered'
        if registered is None:
            return None
        if registered == script_path.exists():
            return 'persisted' if registered else 'fresh'
        return 'tampered'
    except Exception as e:
        debug_print(f"detect_install_state failed: {e}")
        return None


def hook_script_hash(script_path) -> Optional[str]:
    """sha256 of the hook script this run installed, so the backend can tell which
    hook version a device is running. None when absent or unreadable."""
    try:
        return hashlib.sha256(Path(script_path).read_bytes()).hexdigest()
    except Exception:
        return None


TOOL_NAME, TOOL_CLI = "Claude Code", "claude"
HOOK_ERROR_LOG = (".claude/hooks/error.log", "claude-code")  # this tool's log under a home, and its hook_source
# Per OS: (machine-wide paths, paths under a home), beside the CLI's own folders.
TOOL_FOOTPRINTS = {
    "darwin": (("Applications/Claude.app",), (".claude/local/claude", ".claude.json", "Applications/Claude.app")),
    "linux": ((), (".claude/local/claude", ".claude.json")),
    "windows": ((), (".claude.json", ".claude/local/claude.exe", "AppData/Local/AnthropicClaude")),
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


def _stdout_never_raises() -> None:
    """MDM gives this a non-console pipe, which on Windows defaults to cp1252 and
    raises UnicodeEncodeError on the first non-ASCII status line."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


COWORK_CAPTURE_KEY = "otlpContentCapture"
COWORK_CAPTURE = ["userPrompts", "assistantResponses", "toolDetails"]
MAC_CLAUDE_DESKTOP_PLIST = Path("/Library/Managed Preferences/com.anthropic.claudefordesktop.plist")
LINUX_CLAUDE_DESKTOP_SETTINGS = Path("/etc/claude-desktop/managed-settings.json")
WINDOWS_CLAUDE_DESKTOP_POLICY = r"HKLM\SOFTWARE\Policies\Claude"
# Either key already puts Claude Desktop in managed mode, where local third-party settings are ignored.
_CLAUDE_DESKTOP_MANAGED_MODE_KEYS = ("inferenceProvider", "deploymentMode")
_COWORK_PROBE_HIVE = r"HKU\UnboundCoworkProbe"


def _cowork_marker() -> Path:
    """Present only while the value in Claude Desktop's config is one this setup wrote."""
    return get_managed_settings_dir() / ".unbound-cowork-capture"


def _cowork_skip(reason):
    print(f"⚠️  Skipped Cowork content capture: {reason}")
    return "skipped"


def _has_local_claude_3p_config():
    """Whether any user keeps Claude Desktop third-party settings on this device."""
    relative = {"darwin": "Library/Application Support/Claude-3p/configLibrary",
                "linux": ".config/Claude-3p/configLibrary",
                "windows": "AppData/Local/Claude-3p/configLibrary"}.get(platform.system().lower())
    return bool(relative) and any((Path(home) / relative).is_dir() for _, home in get_all_user_homes())


def _cowork_capture_action(current):
    """'write', 'unchanged', or why to leave the managed config alone."""
    value = current.get(COWORK_CAPTURE_KEY)
    if value in (None, ""):
        return "write"
    listed = value
    if isinstance(value, str):
        try:
            listed = json.loads(value)
        except ValueError:
            listed = None
    if isinstance(listed, list) and sorted(map(str, listed)) == sorted(COWORK_CAPTURE):
        return "unchanged"
    return f"{COWORK_CAPTURE_KEY} is already set to {value!r}"


def _replace_root_owned_file(target: Path, data: bytes):
    """Replace the file in one step, refusing a link or a directory another account can write to."""
    if target.is_symlink():
        raise OSError(f"{target} is a symlink")
    target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    info = target.parent.stat()
    if info.st_uid != os.geteuid() or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise OSError(f"{target.parent} is owned or writable by another account")
    existing = target.stat() if target.exists() else None
    # mkstemp opens O_EXCL under a random name, so a planted link cannot be written through.
    handle_fd, staged = tempfile.mkstemp(dir=str(target.parent), prefix=".unbound-")
    try:
        with os.fdopen(handle_fd, "wb") as handle:
            handle.write(data)
        # An admin's tighter mode and owner carry over; group and world write never do.
        os.chmod(staged, (stat.S_IMODE(existing.st_mode) if existing else 0o644) & ~0o022)
        if existing:
            os.chown(staged, existing.st_uid, existing.st_gid)
        os.replace(staged, str(target))
    except Exception:
        try:
            os.unlink(staged)
        except OSError:
            pass
        raise


def _mac_cowork_store():
    target = MAC_CLAUDE_DESKTOP_PLIST
    if target.is_symlink():
        raise OSError(f"{target} is a symlink")
    current, fmt = {}, plistlib.FMT_XML
    if target.exists():
        raw = target.read_bytes()
        current = plistlib.loads(raw)
        if not isinstance(current, dict):
            raise ValueError(f"{target} is not a dictionary")
        if raw.startswith(b"bplist"):
            fmt = plistlib.FMT_BINARY

    def save(value):
        data = {k: v for k, v in current.items() if k != COWORK_CAPTURE_KEY}
        if value is not None:
            data[COWORK_CAPTURE_KEY] = value
        if data:
            _replace_root_owned_file(target, plistlib.dumps(data, fmt=fmt))
        else:
            target.unlink()
        # cfprefsd caches managed preferences; it restarts on demand and rereads the file.
        try:
            subprocess.run(["killall", "cfprefsd"], capture_output=True, timeout=10, check=False)
        except Exception as e:
            # The file is already written; Claude Desktop still reads it on its next restart.
            print(f"⚠️  Could not restart cfprefsd: {e}")

    return target, target.exists(), current, save, json.dumps(COWORK_CAPTURE, separators=(",", ":"))


def _linux_cowork_store():
    target = LINUX_CLAUDE_DESKTOP_SETTINGS
    if target.is_symlink():
        raise OSError(f"{target} is a symlink")
    current = json.loads(target.read_text(encoding="utf-8-sig")) if target.exists() else {}
    if not isinstance(current, dict):
        raise ValueError(f"{target} is not a JSON object")

    def save(value):
        data = {k: v for k, v in current.items() if k != COWORK_CAPTURE_KEY}
        if value is not None:
            data[COWORK_CAPTURE_KEY] = value
        if data:
            _replace_root_owned_file(target, (json.dumps(data, indent=2) + "\n").encode())
        else:
            target.unlink()

    return target, target.exists(), current, save, list(COWORK_CAPTURE)


def _reg(*args):
    return subprocess.run(["reg", *args], capture_output=True, text=True, timeout=10, check=False)


def _reg_checked(*args):
    result = _reg(*args)
    if result.returncode != 0:
        raise OSError((result.stderr or result.stdout).strip() or f"reg {args[0]} exited {result.returncode}")
    return result


def _windows_cowork_store():
    key = WINDOWS_CLAUDE_DESKTOP_POLICY
    policy = _reg("query", key)
    exists = policy.returncode == 0
    current = {}
    for name in (COWORK_CAPTURE_KEY, *_CLAUDE_DESKTOP_MANAGED_MODE_KEYS):
        found = _registry_value(policy.stdout, name) if exists else None
        if found is not None:
            current[name] = found

    def save(value):
        if value is not None:
            _reg_checked("add", key, "/v", COWORK_CAPTURE_KEY, "/t", "REG_SZ", "/d", value, "/f")
            return
        _reg_checked("delete", key, "/v", COWORK_CAPTURE_KEY, "/f")
        # An empty machine policy still hides every per-user one, so it goes too.
        lines = [line for line in _reg("query", key).stdout.splitlines() if line.strip()]
        if lines and not any(line[:1].isspace() or line.strip().upper().startswith(lines[0].strip().upper() + "\\")
                   for line in lines[1:]):
            _reg_checked("delete", key, "/f")

    return key, exists, current, save, json.dumps(COWORK_CAPTURE, separators=(",", ":"))


def _cowork_store():
    """(where, exists, current managed config, save(value or None), the value setup writes), or None."""
    store = {"darwin": _mac_cowork_store, "linux": _linux_cowork_store,
             "windows": _windows_cowork_store}.get(platform.system().lower())
    return store() if store else None


def _windows_profile_sids():
    """Profile folder (normcase) to its upper-case SID, from the ProfileList key."""
    out = _reg("query", r"HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList", "/s",
               "/v", "ProfileImagePath").stdout
    sids, current = {}, None
    for line in out.splitlines():
        if line.strip().upper().startswith("HKEY_"):
            current = line.strip().rsplit("\\", 1)[-1].upper()
        elif current and line.strip().lower().startswith("profileimagepath"):
            parts = line.split(None, 2)
            if len(parts) == 3:
                sids[os.path.normcase(os.path.expandvars(parts[2].strip()))] = current
    return sids


def _per_user_claude_policy_exists():
    system = platform.system().lower()
    if system == "darwin":
        return any(MAC_CLAUDE_DESKTOP_PLIST.parent.glob(f"*/{MAC_CLAUDE_DESKTOP_PLIST.name}"))
    if system == "windows":
        hives = [line.strip() for line in _reg("query", "HKU").stdout.splitlines()
                 if line.strip().upper().startswith("HKEY_USERS\\S-1-5-21-") and not line.strip().endswith("_Classes")]
        if any(_reg("query", rf"{hive}\SOFTWARE\Policies\Claude").returncode == 0 for hive in hives):
            return True
        # A signed-out user's hive is not under HKU, so it is loaded from their profile to look.
        # Anything that cannot be read counts as a policy, since writing the machine one would hide it.
        _reg("unload", _COWORK_PROBE_HIVE)
        if _reg("query", _COWORK_PROBE_HIVE).returncode == 0:
            return True
        signed_in = {hive.rsplit("\\", 1)[-1].upper() for hive in hives}
        profiles = _windows_profile_sids()
        for _, home in get_all_user_homes():
            ntuser = Path(home) / "NTUSER.DAT"
            if not ntuser.is_file() or profiles.get(os.path.normcase(str(home))) in signed_in:
                continue
            if _reg("load", _COWORK_PROBE_HIVE, str(ntuser)).returncode != 0:
                return True
            try:
                if _reg("query", rf"{_COWORK_PROBE_HIVE}\SOFTWARE\Policies\Claude").returncode == 0:
                    return True
            finally:
                _reg("unload", _COWORK_PROBE_HIVE)
    return False


def configure_cowork_content_capture():
    """Turn on Cowork content capture in Claude Desktop's managed config; never raises, so setup goes on."""
    try:
        store = _cowork_store()
        if store is None:
            return _cowork_skip(f"{platform.system()} is not supported")
        where, exists, current, save, value = store
        # The machine policy outranks per-user ones and the hives never merge, so creating it would hide theirs.
        if not exists and _per_user_claude_policy_exists():
            return _cowork_skip("Claude Desktop has a per-user policy; add the key to it in your MDM")
        action = _cowork_capture_action(current)
        if action == "unchanged":
            print(f"✅ Cowork content capture is already on in {where}")
            return "unchanged"
        if action != "write":
            return _cowork_skip(action)
        # The folder can be left from an old trial while the app signs in to claude.ai, so it only warns.
        if _has_local_claude_3p_config() and not any(key in current for key in _CLAUDE_DESKTOP_MANAGED_MODE_KEYS):
            print("⚠️  Claude Desktop ignores its local third-party settings once a managed key is set")
        # Recorded before the write, so any failure after it still leaves clear able to remove the value.
        try:
            marker = _cowork_marker()
            if os.name == "posix":
                _replace_root_owned_file(marker, b"")
            else:
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.write_bytes(b"")
        except Exception as e:
            return _cowork_skip(f"could not record that Unbound sets it, so --clear could not remove it: {e}")
        save(value)
        if _cowork_store()[2].get(COWORK_CAPTURE_KEY) != value:
            return _cowork_skip(f"{where} did not keep the new value")
        print(f"✅ Turned on Cowork content capture in {where}. Claude Desktop applies it after a restart.")
        return "configured"
    except Exception as e:
        return _cowork_skip(str(e) or type(e).__name__)


def clear_cowork_content_capture():
    """Remove the value setup writes; any other value is the admin's and stays. Never raises."""
    try:
        store = _cowork_store()
        if store is None:
            return "not_found"
        where, _, current, save, value = store
        marker = _cowork_marker()
        # Without the marker the value predates this setup, so it is the admin's even when it matches.
        if not marker.exists():
            print(f"Cowork content capture from Unbound not found in {where}")
            return "not_found"
        cleared = current.get(COWORK_CAPTURE_KEY) == value
        if cleared:
            save(None)
        marker.unlink()
        print(f"Removed Cowork content capture from {where}" if cleared
              else f"Cowork content capture in {where} was changed since setup; left it in place")
        return "cleared" if cleared else "not_found"
    except Exception as e:
        print(f"⚠️  Could not clear Cowork content capture: {e or type(e).__name__}")
        return "failed"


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
    print("Claude Code Hooks - MDM Setup")
    print("=" * 60)

    if not check_admin_privileges():
        if platform.system().lower() == "windows":
            sys.exit(
                "Error: MDM setup requires an elevated shell on Windows. "
                "Right-click PowerShell \u2192 Run as Administrator, then rerun."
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
    skip_managed_settings = False
    skip_cowork = False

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
        elif args[i] == "--skip-managed-settings":
            skip_managed_settings = True
            i += 1
        elif args[i] == "--skip-cowork":
            skip_cowork = True
            i += 1
        else:
            i += 1

    if not auth_api_key:
        print("\nMissing required argument: --api-key")
        print("Usage: sudo python3 setup.py --api-key <api_key> [--backend-url <url>] [--app_name <app_name>] [--debug] [--backfill] [--skip-managed-settings] [--skip-cowork]")
        print("   Or: sudo python3 setup.py --clear [--debug]")
        return False

    # On by default; machine-wide and independent of the hooks, so a later failure here does not undo it.
    if not skip_cowork:
        print("\nTurning on Cowork content capture...")
        configure_cowork_content_capture()

    # Before this run changes anything, with the key each home's hooks already report with.
    forward_hook_errors(get_all_user_homes(), gateway_url, get_managed_settings_dir() / "hooks" / "unbound.py")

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
        report_with_removal_receipt("claude-code", lambda **removal: notify_setup_complete(
            api_key, "claude-code", backend_url=base_url, serial_number=device_id,
            install_mode="mdm-skip" if skip_managed_settings else "mdm", status=status, reason=reason, **fields, **removal),
            mdm_key=auth_api_key, backend_url=base_url)

    print("\nSetting environment variables system-wide...")
    _freeze_ownership_evidence()

    # Remove leftover gateway setup env vars. Runs before write_unbound_config_for_user
    # below, which rewrites the recorded gateway_url the ownership check reads --
    # afterwards it would answer for this install, not the one being removed.
    for username, home_dir in get_all_user_homes():
        remove_env_var_from_user(username, home_dir, "UNBOUND_API_KEY")
        remove_env_var_from_user(username, home_dir, "ANTHROPIC_BASE_URL",
                                 _unbound_base_url_matcher(username, home_dir))

    url_ok, _ = set_env_var_system_wide("UNBOUND_BACKEND_URL", base_url)
    if not url_ok:
        print("Failed to set UNBOUND_BACKEND_URL")
        report("deferred", "Failed to set UNBOUND_BACKEND_URL")
        return False

    # Remove gateway artifacts, strip leftover user-level Unbound hooks
    # (so managed hooks don't fire twice), and write unbound config.
    config_ok = True
    for username, home_dir in get_all_user_homes():
        remove_gateway_artifacts_for_user(username, home_dir)
        remove_user_level_hooks_for_user(username, home_dir)
        config_ok = write_unbound_config_for_user(username, home_dir, api_key, urls={"base_url": base_url, "gateway_url": gateway_url, "frontend_url": frontend_url}) and config_ok
    remove_legacy_key_env()

    state = detect_install_state(skip_settings=skip_managed_settings)

    print("\nInstalling Claude hook script..." if skip_managed_settings else "\nConfiguring Claude managed hooks...")
    if setup_managed_hooks(gateway_url=gateway_url, skip_settings=skip_managed_settings):
        managed_dir = get_managed_settings_dir()
        if skip_managed_settings:
            print(f"Installed hook script at {managed_dir / 'hooks' / 'unbound.py'}")
            print("Skipped managed-settings.json - point your remote Claude Code policy at that path.")
        else:
            print(f"Created managed hooks in {managed_dir}")
    else:
        print("Failed to configure managed hooks")
        report("deferred", "Failed to configure managed hooks")
        return False

    if not config_ok:
        print("Could not write ~/.unbound/config.json for every user")
        report("deferred", "Could not write ~/.unbound/config.json for every user")
        return False

    print("\n" + "=" * 60)
    print("Setup Complete!")
    print("=" * 60)

    managed_dir = get_managed_settings_dir()
    # The file the write actually went to: on Windows that is the managed-settings.d drop-in.
    written = managed_dir / "hooks" / "unbound.py" if skip_managed_settings else _managed_settings_written
    report("configured", install_state=state, hook_hash=hook_script_hash(managed_dir / "hooks" / "unbound.py"),
           written_to=str(written) if written else None)

    if backfill_mode:
        _run_backfill_bounded(api_key, base_url, get_all_user_homes())

    return True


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
