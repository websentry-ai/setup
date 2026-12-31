#!/usr/bin/env python3

import os
import signal
import select
import random
import stat
import shutil
import sys
import platform
import subprocess
import hashlib
import getpass
import uuid
import json
import plistlib
import re
from datetime import datetime, timedelta, timezone
import tempfile
import time
from pathlib import Path
from typing import Tuple, List, Optional, Dict
try:
    import pwd
except ImportError:
    pwd = None

DEBUG = False
SCRIPT_URL = "https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main/antigravity/hooks/unbound.py"
DEFAULT_GATEWAY_URL = "https://api.getunbound.ai"
MDM_RETRY_JITTER_SECONDS = 30  # spreads a fleet-wide MDM push so retries do not re-synchronise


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
    """Drop to the user with their own groups, as Antigravity runs: a file shared through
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
    params = f"serial_number={device_id}&app_type=antigravity"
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
    staging_dir = Path(tempfile.mkdtemp(prefix="unbound-antigravity-"))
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


# Our named entry in each user's ~/.gemini/config/hooks.json; every other entry belongs to the user.
HOOK_NAME = "unbound"

# Seconds. PreToolUse waits out Slack approvals (the hook's APPROVAL_TIMEOUT is 4h).
PRE_TOOL_TIMEOUT = 15000
OTHER_TIMEOUT = 60


def hook_script_path(home_dir: Path) -> Path:
    return home_dir / ".gemini" / "antigravity-hooks" / "unbound.py"


def hooks_json_path(home_dir: Path) -> Path:
    return home_dir / ".gemini" / "config" / "hooks.json"


def hook_command(script_path: Path) -> str:
    """The bare script on macOS/Linux; on Windows the py launcher with the path quoted for spaces."""
    if platform.system().lower() == "windows":
        launcher = "py -3" if shutil.which("py") else "python"
        return f'{launcher} "{script_path}"'
    return str(script_path)


def build_hook_entry(hook_command: str) -> Dict:
    """Our hooks.json entry. Tool events take matcher groups; the rest take a flat handler list."""
    def _handler(timeout: int) -> Dict:
        return {"type": "command", "command": hook_command, "timeout": timeout}

    return {
        "enabled": True,
        "PreToolUse": [{"matcher": "*", "hooks": [_handler(PRE_TOOL_TIMEOUT)]}],
        "PostToolUse": [{"matcher": "*", "hooks": [_handler(OTHER_TIMEOUT)]}],
        "PreInvocation": [_handler(OTHER_TIMEOUT)],
        "Stop": [_handler(OTHER_TIMEOUT)],
        "SessionStart": [_handler(OTHER_TIMEOUT)],
    }


def _entry_commands(entry) -> List[str]:
    """Every handler command in one hooks.json entry, across both event shapes."""
    commands = []
    if not isinstance(entry, dict):
        return commands
    for groups in entry.values():
        for group in groups if isinstance(groups, list) else []:
            if not isinstance(group, dict):
                continue
            handlers = group.get("hooks") if isinstance(group.get("hooks"), list) else [group]
            commands.extend(h["command"] for h in handlers if isinstance(h, dict) and isinstance(h.get("command"), str))
    return commands


def _runs_hook_binary(cmd: str) -> bool:
    return "/opt/unbound/" in cmd and "unbound-hook" in cmd


def _has_our_entry(doc, script_path: Path) -> bool:
    """Our entry runs this user's unbound.py or the /opt/unbound hook binary."""
    entry = doc.get(HOOK_NAME) if isinstance(doc, dict) else None
    return any(str(script_path) in cmd or _runs_hook_binary(cmd) for cmd in _entry_commands(entry))


def _read_hooks_json(path: Path):
    """The parsed hooks.json, {} when absent. Raises on unreadable or malformed JSON."""
    if not path.exists():
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def install_hooks_for_user(username: str, home_dir: Path, script_text: str) -> bool:
    """Install unbound.py and our hooks.json entry for one user, writing as the
    target user so a symlink in their home cannot redirect a root write."""
    script_path = hook_script_path(home_dir)
    config_path = hooks_json_path(home_dir)
    script_mode = 0o755 if platform.system().lower() in ("darwin", "linux") else 0o644

    def _install():
        try:
            doc = _read_hooks_json(config_path)
            if not isinstance(doc, dict):
                raise ValueError(f"{config_path} is not a JSON object")
            script_path.parent.mkdir(parents=True, exist_ok=True)
            _write_file(script_path, script_text, script_mode)
            doc[HOOK_NAME] = build_hook_entry(hook_command(script_path))
            config_path.parent.mkdir(parents=True, exist_ok=True)
            _write_file(config_path, json.dumps(doc, indent=2), 0o644)
            return True
        except Exception as e:
            debug_print(f"install for {username} failed: {e}")
            raise

    ok = bool(_run_as_user(username, _install))
    debug_print(f"{'Installed' if ok else 'Failed to install'} Antigravity hooks for {username}")
    return ok


def clear_hooks_for_user(username: str, home_dir: Path) -> str:
    """Remove our hooks.json entry and unbound.py for one user.
    Privilege-drops to the target user before any FS op.

    Returns "cleared", "not_found", or "failed".
    """
    script_path = hook_script_path(home_dir)
    config_path = hooks_json_path(home_dir)

    def _clear():
        cleared = False
        had_error = False
        try:
            doc = _read_hooks_json(config_path)
            if _has_our_entry(doc, script_path):
                del doc[HOOK_NAME]
                _write_file(config_path, json.dumps(doc, indent=2), 0o644)
                cleared = True
        except Exception as e:
            debug_print(f"Failed to update {config_path}: {e}")
            had_error = True
        try:
            if script_path.exists():
                script_path.unlink()
                debug_print(f"Removed {script_path}")
                cleared = True
        except Exception as e:
            debug_print(f"Failed to remove {script_path}: {e}")
            had_error = True
        # Remove the hook's own logs too: they exist only because of us, so a
        # clear/nuke takes them. Kept out of the status tally above so a user
        # with only stale logs still reports "not_found".
        for _log in ("agent-audit.log", "error.log"):
            try:
                (script_path.parent / _log).unlink()
                debug_print(f"Removed {script_path.parent / _log}")
            except FileNotFoundError:
                pass
            except Exception as e:
                debug_print(f"Failed to remove {script_path.parent / _log}: {e}")
        if cleared:
            return "cleared"
        if had_error:
            return "failed"
        return "not_found"

    result = _run_as_user(username, _clear)
    if result in ("cleared", "not_found", "failed"):
        return result
    return "failed"


def detect_install_state() -> Optional[str]:
    """Inspect each user's install BEFORE it gets overwritten. Per user, the pair is
    our hooks.json entry and unbound.py: 'fresh' (no user has either), 'persisted'
    (at least one user has both), 'tampered' (any user has one but not the other),
    or None on any error."""
    try:
        any_complete = False
        for _username, home_dir in get_all_user_homes():
            script_path = hook_script_path(home_dir)
            try:
                doc = _read_hooks_json(hooks_json_path(home_dir))
                entry_exists = _has_our_entry(doc, script_path)
                runs_binary = any(_runs_hook_binary(c) for c in _entry_commands(doc.get(HOOK_NAME)))
            except Exception:
                entry_exists = runs_binary = False
            # A binary install has no unbound.py: the entry runs the binary itself.
            script_exists = script_path.exists() or runs_binary
            if not entry_exists and not script_exists:
                continue
            if entry_exists and script_exists:
                any_complete = True
            else:
                return 'tampered'
        return 'persisted' if any_complete else 'fresh'
    except Exception as e:
        debug_print(f"detect_install_state failed: {e}")
        return None


def clear_setup(argv=None, mdm_key=None, mdm_backend=None) -> bool:
    print("=" * 60)
    print("Antigravity Hooks - Clearing MDM Setup")
    print("=" * 60)

    if not check_admin_privileges():
        print("This script requires administrator/root privileges")
        print("   Please re-run with sudo.")
        return False

    # Before anything is deleted: who removed it, for the backend and the next setup run.
    record_removal("antigravity", sys.argv if argv is None else argv, mdm_key=mdm_key,
                   mdm_backend=mdm_backend)

    user_homes = get_all_user_homes()
    if not user_homes:
        print("   No user home directories found")
    counts = {"cleared": 0, "not_found": 0, "failed": 0}
    for username, home_dir in user_homes:
        counts[clear_hooks_for_user(username, home_dir)] += 1
    if counts["cleared"]:
        print(f"Cleared Antigravity hooks for {counts['cleared']} user(s)")
    if counts["failed"]:
        print(f"Failed to clear Antigravity hooks for {counts['failed']} user(s)")

    print("\n" + "=" * 60)
    print("Clear Complete!")
    print("=" * 60)
    return not counts["failed"]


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


TOOL_NAME, TOOL_CLI = "Antigravity", "antigravity"
HOOK_ERROR_LOG = (".gemini/antigravity-hooks/error.log", "antigravity")  # this tool's log under a home, and its hook_source
# The Antigravity app, or its data folder under a home (~/.gemini/antigravity, which the app writes on first
# run; setup's own ~/.gemini/antigravity-hooks and the Gemini CLI's ~/.gemini don't count).
_ANTIGRAVITY_DATA = (".gemini/antigravity",)
# Per OS: (machine-wide paths, paths under a home), beside the CLI's own folders.
TOOL_FOOTPRINTS = {
    "darwin": (("Applications/Antigravity.app",), ("Applications/Antigravity.app",) + _ANTIGRAVITY_DATA),
    "linux": (("opt/Antigravity", "opt/antigravity", "usr/share/antigravity", "usr/bin/antigravity",
               "usr/local/bin/antigravity"),
              ("Applications/Antigravity*.AppImage", ".local/bin/antigravity") + _ANTIGRAVITY_DATA),
    "windows": (("Program Files/Antigravity",), ("AppData/Local/Programs/Antigravity",) + _ANTIGRAVITY_DATA),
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
    """Notify backend of this run's outcome for the tool: configured, skipped or deferred (WEB-6392). True on a 2xx; never fails the setup."""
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


def main():
    _stdout_never_raises()
    mdm_key, mdm_backend = take_mdm_key()  # before anything forks or runs: no child may inherit them
    global DEBUG

    # MDM deployments always run with debug logging enabled, for diagnostics across managed devices.
    DEBUG = True

    if "--backfill" in sys.argv:
        print("[backfill] Antigravity backfill is not supported.")

    if "--clear" in sys.argv:
        return clear_setup(mdm_key=mdm_key, mdm_backend=mdm_backend)

    print("=" * 60)
    print("Antigravity Hooks - MDM Setup")
    print("=" * 60)

    if not check_admin_privileges():
        if platform.system().lower() == "windows":
            sys.exit(
                "Error: MDM setup requires an elevated shell on Windows. "
                "Right-click PowerShell, Run as Administrator, then rerun."
            )
        print("This script requires administrator/root privileges")
        print("   Please re-run with sudo.")
        return False

    base_url = "https://backend.getunbound.ai"
    gateway_url = DEFAULT_GATEWAY_URL
    frontend_url = None
    app_name = None
    auth_api_key = None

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
        else:
            i += 1

    if not auth_api_key:
        print("\nMissing required argument: --api-key")
        print("Usage: sudo python3 setup.py --api-key <api_key> [--backend-url <url>] [--app_name <app_name>] [--debug]")
        print("   Or: sudo python3 setup.py --clear [--debug]")
        return False

    # Before this run changes anything, with the key each home's hooks already report with.
    homes = get_all_user_homes()
    forward_hook_errors(homes, gateway_url, hook_script_path(homes[0][1]) if homes else None)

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
        report_with_removal_receipt("antigravity", lambda **removal: notify_setup_complete(
            api_key, "antigravity", backend_url=base_url, serial_number=device_id,
            install_mode="mdm", status=status, reason=reason, **fields, **removal),
            mdm_key=auth_api_key, backend_url=base_url)

    print("\nDownloading hook script...")
    script_text = _fetch_hook_script(gateway_url)
    if script_text is None:
        print("Failed to download unbound.py")
        report("deferred", "Failed to download unbound.py")
        return False

    state = detect_install_state()

    print("\nInstalling Antigravity hooks for all users...")
    user_homes = get_all_user_homes()
    installed_count = 0
    config_ok = True
    for username, home_dir in user_homes:
        config_ok = write_unbound_config_for_user(username, home_dir, api_key, urls={"base_url": base_url, "gateway_url": gateway_url, "frontend_url": frontend_url}) and config_ok
        if install_hooks_for_user(username, home_dir, script_text):
            installed_count += 1

    success = bool(user_homes) and installed_count == len(user_homes) and config_ok
    if not user_homes:
        failure = "No user home directories found"
    elif installed_count < len(user_homes):
        failure = (f"Installed Antigravity hooks for {installed_count} of {len(user_homes)} user(s);"
                   f" {len(user_homes) - installed_count} failed")
    elif not config_ok:
        failure = "Could not write ~/.unbound/config.json for every user"
    else:
        failure = None
    print(failure or f"Installed Antigravity hooks for {installed_count} user(s)")

    print("\n" + "=" * 60)
    print("Setup Complete!" if success else "Setup Failed")
    print("=" * 60)

    if success:
        # Every user gets the same script bytes, so the first copy identifies the version.
        report("configured", install_state=state, hook_hash=hook_script_hash(hook_script_path(user_homes[0][1])),
               written_to="~/.gemini/config/hooks.json")
    elif user_homes and installed_count == 0:
        # A user can make every install fail: the report carries the state found, and the backend counts
        # a tamper on a deferred report without marking the tool connected or deployed. Same rule as Copilot.
        report("deferred", failure, install_state=state)
    else:
        report("deferred", failure)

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
