#!/usr/bin/env python3

import os
import random
import shlex
import stat
import shutil
import sys
import platform
import subprocess
import hashlib
import json
import tempfile
import time
import urllib.parse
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


def curl_with_auth(auth_headers: List[str], curl_args: List[str], *,
                   input=None, text: bool = False, timeout: int = 30):
    """Run curl with secret auth header(s) kept OFF the argv.

    On an MDM/multi-user host the curl argv is world-readable via
    /proc/<pid>/cmdline and `ps`, so passing `Authorization: Bearer <key>` /
    `X-API-KEY: <key>` as `-H "<header>"` would leak the secret — including the
    PRIVILEGED admin key used by fetch_api_key_from_mdm. Write the auth header
    line(s) to a 0600 temp file and pass `-H @<tmpfile>` instead; the temp file
    is deleted in a finally. `curl_args` is everything except the auth header
    (flags + URL). Returns the CompletedProcess, or None if the header file
    could not be written."""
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
        return subprocess.run(cmd, input=input, capture_output=True, text=text, timeout=timeout)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _run_as_user(username, fn, *args, **kwargs):
    """Fork and execute fn(*args, **kwargs) as the unprivileged user `username`.
    Returns whatever fn returns on success, or None on failure.

    Security-critical primitive: any MDM op that writes inside a user's
    home dir must go through this. Running file ops as root against
    attacker-controlled paths invites symlink-following privilege
    escalation. After privilege drop, symlinks targeting root-only paths
    fail naturally with EACCES.

    On Windows (no fork), executes fn directly as SYSTEM, so each fn first
    calls _refuse_windows_links on the paths it touches.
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
            # JSON, not pickle: root parses these bytes from a process running as the user.
            os.write(w_fd, json.dumps(result).encode("utf-8"))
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
        # so a multi-GB result made this read quadratic and pinned a core past the timeout.
        chunks = []
        while True:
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
            _, status = os.waitpid(pid, 0)
        except OSError:
            return None
        if os.WEXITSTATUS(status) != 0:
            return None
        try:
            return json.loads(data) if data else None
        except Exception:
            return None


def _refuse_windows_links(home_dir: Path, *paths: Path) -> None:
    """On Windows, raise if any part of a path below home_dir is a symlink or junction."""
    # Check-then-use: a link swapped in after this stays possible until per-user MDM writes run as the user's token.
    if platform.system().lower() != "windows":
        return
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    for path in paths:
        current = home_dir
        for part in path.relative_to(home_dir).parts:
            current = current / part
            try:
                st = os.lstat(current)
            except FileNotFoundError:
                break
            if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & reparse:
                raise OSError(f"refusing to follow a link at {current}")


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


def fetch_api_key_from_mdm(base_url: str, app_name: str, auth_api_key: str, device_id: str) -> Optional[str]:
    # URL-encode params: device_id (a serial number) and app_name can contain
    # '&', ' ', '=', etc., which would otherwise inject/truncate query params.
    query = [("serial_number", device_id), ("app_type", "antigravity")]
    if app_name:
        query.insert(0, ("app_name", app_name))
    params = urllib.parse.urlencode(query)
    url = f"{base_url.rstrip('/')}/api/v1/automations/mdm/get_application_api_key/?{params}"

    debug_print(f"Fetching API key from: {url}")

    try:
        time.sleep(random.uniform(0, MDM_RETRY_JITTER_SECONDS))
        # The privileged admin key goes off-argv via a 0600 temp header file.
        result = curl_with_auth(
            [f"Authorization: Bearer {auth_api_key}"],
            ["-fsSL", "-w", "\n%{http_code}",
             "--max-time", "30", "--retry", "7", "--retry-max-time", "180", "--retry-connrefused",
             url],
            text=True,
            timeout=300,
        )
        if result is None:
            print("Failed to fetch API key")
            return None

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
    the user.

    Directories are opened with O_DIRECTORY (so a non-dir can never satisfy the
    dir branch) and reclaimed ONLY when root- or self-owned (st_uid in {0, uid})
    — that is the only case this function exists for (a prior root-context run
    left ~/.unbound root-owned). A directory owned by some OTHER non-root user is
    NOT reclaimed: handing another user's dir to this user would be an
    over-reach. No-op on Windows / without pwd; only fires on the abnormal
    uid-mismatch case; never raises."""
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
    o_directory = getattr(os, "O_DIRECTORY", 0)
    base_flags = os.O_RDONLY | o_nofollow | getattr(os, "O_NONBLOCK", 0)
    for path in paths:
        # Open the entry through its parent, itself opened O_NOFOLLOW, so a symlinked
        # parent (~/.unbound -> /root/.unbound) can't route the chown outside the home.
        try:
            parent_fd = os.open(str(path.parent), base_flags | o_directory)
        except OSError:
            continue
        try:
            # Try the directory open first (O_DIRECTORY succeeds only for real dirs,
            # symlink-guarded by O_NOFOLLOW). On ENOTDIR fall back to the file open
            # with the unchanged file-branch flags.
            try:
                fd = os.open(path.name, base_flags | o_directory, dir_fd=parent_fd)
            except OSError:
                try:
                    fd = os.open(path.name, base_flags, dir_fd=parent_fd)
                except OSError:
                    continue  # missing, a symlink (O_NOFOLLOW -> ELOOP), or no access
        finally:
            os.close(parent_fd)
        try:
            st = os.fstat(fd)
            if stat.S_ISDIR(st.st_mode):
                # Only reclaim the root-leftover (or already-self-owned) case;
                # never grab a dir owned by another non-root user.
                if st.st_uid != uid and st.st_uid in (0, uid):
                    os.fchown(fd, uid, gid)
            elif stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
                if st.st_uid != uid:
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
        _refuse_windows_links(home_dir, config_file)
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
        config['api_key'] = api_key  # read by older CLIs and hooks
        if urls:
            config.update({k: v for k, v in urls.items() if v})
        # Swapped in, never truncated in place: a link or hard link at config.json can't redirect the SYSTEM write.
        _write_file(config_file, json.dumps(config, indent=2), 0o600)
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

# Files the hook keeps beside itself; they exist only because of us, so --clear takes them.
HOOK_STATE_FILES = ("agent-audit.log", "error.log", ".policy_cache.json", ".last_error_report", ".approval_pending")

MAX_HOOKS_JSON_BYTES = 1 << 20


def hook_script_path(home_dir: Path) -> Path:
    return home_dir / ".gemini" / "antigravity-hooks" / "unbound.py"


def hooks_json_path(home_dir: Path) -> Path:
    return home_dir / ".gemini" / "config" / "hooks.json"


def hook_command(script_path: Path) -> str:
    """The script, shell-quoted on macOS/Linux; on Windows the py launcher with the path quoted for spaces."""
    if platform.system().lower() == "windows":
        launcher = "py -3" if shutil.which("py") else "python"
        return f'{launcher} "{script_path}"'
    return shlex.quote(str(script_path))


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


def _has_our_entry(doc, script_path: Path) -> bool:
    entry = doc.get(HOOK_NAME) if isinstance(doc, dict) else None
    return any(str(script_path) in cmd for cmd in _entry_commands(entry))


def _read_hooks_json(path: Path):
    """The parsed hooks.json, {} when absent. Raises on unreadable or malformed JSON."""
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        # Root reads this in detect_install_state, so a FIFO, device or oversized file must not hang it.
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_HOOKS_JSON_BYTES:
            raise ValueError(f"{path} is not a regular file under {MAX_HOOKS_JSON_BYTES} bytes")
        # utf-8-sig: Antigravity loads a hooks.json that Windows editors saved with a BOM.
        return json.loads(f.read().decode("utf-8-sig"))


def _write_hooks_json(path: Path, doc: Dict) -> None:
    # Swapped in, never written through: on Windows this runs as SYSTEM, so a symlinked hooks.json must not redirect it.
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
    _write_file(path, json.dumps(doc, indent=2), mode)


def install_hooks_for_user(username: str, home_dir: Path, script_text: str) -> bool:
    """Install unbound.py and our hooks.json entry for one user, writing as that user
    so a symlink in their home cannot redirect a root write. Other entries are kept."""
    # Same path as the user-level installer, as Copilot's MDM does: Antigravity has no managed hooks location.
    script_path = hook_script_path(home_dir)
    config_path = hooks_json_path(home_dir)
    command = hook_command(script_path)
    script_mode = 0o755 if platform.system().lower() in ("darwin", "linux") else 0o644

    def _install():
        try:
            _refuse_windows_links(home_dir, script_path, config_path)
            doc = _read_hooks_json(config_path)
            if not isinstance(doc, dict):
                raise ValueError(f"{config_path} is not a JSON object")
            if _entry_commands(doc.get(HOOK_NAME)) and not _has_our_entry(doc, script_path):
                raise ValueError(f"{config_path} has an '{HOOK_NAME}' entry that runs another script")
            script_path.parent.mkdir(parents=True, exist_ok=True)
            _write_file(script_path, script_text, script_mode)
            doc[HOOK_NAME] = build_hook_entry(command)
            config_path.parent.mkdir(parents=True, exist_ok=True)
            _write_hooks_json(config_path, doc)
            return True
        except Exception as e:
            debug_print(f"install for {username} failed: {e}")
            raise

    ok = bool(_run_as_user(username, _install))
    debug_print(f"{'Installed' if ok else 'Failed to install'} Antigravity hooks for {username}")
    return ok


def clear_hooks_for_user(username: str, home_dir: Path) -> str:
    """Remove our hooks.json entry, unbound.py and the hook's own files for one user,
    as that user. Returns "cleared", "not_found", or "failed"."""
    script_path = hook_script_path(home_dir)
    config_path = hooks_json_path(home_dir)

    def _clear():
        cleared = False
        had_error = False
        try:
            _refuse_windows_links(home_dir, script_path, config_path)
        except OSError as e:
            debug_print(f"Skipping clear for {username}: {e}")
            return "failed"
        try:
            doc = _read_hooks_json(config_path)
            if _has_our_entry(doc, script_path):
                del doc[HOOK_NAME]
                _write_hooks_json(config_path, doc)
                cleared = True
        except Exception as e:
            debug_print(f"Failed to update {config_path}: {e}")
            had_error = True
        try:
            script_path.unlink()
            cleared = True
        except FileNotFoundError:
            pass
        except Exception as e:
            debug_print(f"Failed to remove {script_path}: {e}")
            had_error = True
        # Kept out of the status tally so a user with only stale logs still reports "not_found".
        for name in HOOK_STATE_FILES:
            try:
                (script_path.parent / name).unlink()
            except FileNotFoundError:
                pass
            except Exception as e:
                debug_print(f"Failed to remove {script_path.parent / name}: {e}")
        if had_error:
            return "failed"
        return "cleared" if cleared else "not_found"

    result = _run_as_user(username, _clear)
    if result in ("cleared", "not_found", "failed"):
        return result
    return "failed"


def _install_pair(home_dir: Path) -> List[bool]:
    """[our hooks.json entry exists, unbound.py exists] for one user; run as that user."""
    script_path = hook_script_path(home_dir)
    try:
        entry_exists = _has_our_entry(_read_hooks_json(hooks_json_path(home_dir)), script_path)
    except Exception:
        entry_exists = False
    return [entry_exists, script_path.exists()]


def detect_install_state() -> Optional[str]:
    """Read each user's install BEFORE it gets overwritten. Per user, the pair is our
    hooks.json entry and unbound.py: 'fresh' (no user has either), 'persisted' (some
    user has both), 'tampered' (any user has one without the other), None on error."""
    try:
        any_complete = False
        for username, home_dir in get_all_user_homes():
            pair = _run_as_user(username, _install_pair, home_dir)
            if not pair:
                return None
            entry_exists, script_exists = pair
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


def clear_setup() -> bool:
    print("=" * 60)
    print("Antigravity Hooks - Clearing MDM Setup")
    print("=" * 60)

    if not check_admin_privileges():
        print("This script requires administrator/root privileges")
        print("   Please re-run with sudo.")
        return False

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
    hook version a device is running. None when absent or unreadable."""
    try:
        return hashlib.sha256(Path(script_path).read_bytes()).hexdigest()
    except Exception:
        return None


def notify_setup_complete(api_key: str, tool_type: str, backend_url: str = "https://backend.getunbound.ai", install_state: Optional[str] = None, serial_number: Optional[str] = None,
                          hook_hash: Optional[str] = None, install_mode: Optional[str] = None):
    """Notify backend that tool setup completed. Never fails the setup."""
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
        data = json.dumps(body)
        # X-API-KEY off-argv via 0600 temp header file; body off-argv via stdin.
        curl_with_auth(
            [f"X-API-KEY: {api_key}"],
            ["-fsSL", "-X", "POST",
             "-H", "Content-Type: application/json",
             "--data-binary", "@-", url],
            input=data.encode(),
            timeout=10,
        )
        debug_print("Setup completion notification sent")
    except Exception as e:
        debug_print(f"Could not notify backend: {e}")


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
    global DEBUG

    # MDM deployments always run with debug logging enabled, for diagnostics across managed devices.
    DEBUG = True

    if "--backfill" in sys.argv:
        print("[backfill] Antigravity backfill is not supported.")

    if "--clear" in sys.argv:
        return clear_setup()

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
            # On argv like every MDM installer, because mdm/onboard.py passes it this way.
            auth_api_key = args[i + 1]
            i += 2
        else:
            i += 1

    if not auth_api_key:
        print("\nMissing required argument: --api-key")
        print("Usage: sudo python3 setup.py --api-key <api_key> [--backend-url <url>] [--app_name <app_name>] [--debug]")
        print("   Or: sudo python3 setup.py --clear [--debug]")
        return False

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

    print("\nDownloading hook script...")
    script_text = _fetch_hook_script(gateway_url)
    if script_text is None:
        print("Failed to download unbound.py")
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
        print("No user home directories found")
    elif success:
        print(f"Installed Antigravity hooks for {installed_count} user(s)")
    else:
        print(f"Installed Antigravity hooks for {installed_count} of {len(user_homes)} user(s); {len(user_homes) - installed_count} failed")

    print("\n" + "=" * 60)
    print("Setup Complete!" if success else "Setup Failed")
    print("=" * 60)

    if success:
        # Every user gets the same script bytes, so the first copy identifies the version.
        notify_setup_complete(api_key, "antigravity", backend_url=base_url, install_state=state, serial_number=device_id,
                              hook_hash=_run_as_user(user_homes[0][0], hook_script_hash, hook_script_path(user_homes[0][1])),
                              install_mode="mdm")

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
