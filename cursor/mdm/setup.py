#!/usr/bin/env python3

import os
import random
import stat
import sys
import platform
import shutil
import shlex
import subprocess
import hashlib
import getpass
import uuid
import json
import plistlib
import re
import tempfile
import time
import signal
import select
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple
try:
    import pwd
except ImportError:
    pwd = None

# On Windows, when this script runs as a child of the MDM onboard wrapper its
# stdout is a non-console pipe defaulting to the legacy code page (cp1252),
# which can't encode the emoji we print — the first such print raises
# UnicodeEncodeError and crashes the step. Force UTF-8 so output never fails.
# mac/linux stdout is already UTF-8, so they are intentionally left untouched.
if platform.system().lower() == "windows":
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    del _stream

HOOKS_URL = "https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main/cursor/hooks.json"
SCRIPT_URL = "https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main/cursor/unbound.py"
DEFAULT_GATEWAY_URL = "https://api.getunbound.ai"
MDM_RETRY_JITTER_SECONDS = 30  # spreads a fleet-wide MDM push so retries do not re-synchronise


def normalize_url(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return value
    if not (value.startswith("http://") or value.startswith("https://")):
        value = f"https://{value}"
    return value.rstrip("/")
DEBUG = False


def debug_print(message: str) -> None:
    """Print message only if DEBUG mode is enabled."""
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


def get_enterprise_hooks_dir() -> Path:
    """Get the enterprise-managed hooks directory based on OS."""
    system = platform.system().lower()

    if system == "darwin":
        return Path("/Library/Application Support/Cursor")
    elif system == "linux":
        return Path("/etc/cursor")
    elif system == "windows":
        program_data = os.environ.get("ProgramData", r"C:\ProgramData")
        return Path(program_data) / "Cursor"
    else:
        raise OSError(f"Unsupported operating system: {system}")


def check_admin_privileges() -> bool:
    """Check if the script is running with admin/root privileges."""
    system = platform.system().lower()

    try:
        if system in ["darwin", "linux"]:
            # Check if running as root (UID 0)
            return os.geteuid() == 0
        elif system == "windows":
            # Check if running as admin
            import ctypes
            try:
                return bool(ctypes.windll.shell32.IsUserAnAdmin())
            except Exception:
                return False
        return False
    except Exception as e:
        debug_print(f"Failed to check privileges: {e}")
        return False


def get_mac_serial_number() -> str:
    """Get the Mac serial number using ioreg.

    ioreg's IOPlatformSerialNumber key is locale-stable; system_profiler's
    "Serial Number" label is localized and fails on non-English macOS.
    """
    try:
        result = subprocess.run(
            ["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
            capture_output=True,
            text=True,
            timeout=10
        )
        if result.returncode != 0:
            return None

        for line in result.stdout.split('\n'):
            if 'IOPlatformSerialNumber' in line:
                parts = line.split('=')
                if len(parts) >= 2:
                    return parts[1].strip().strip('"').strip()
        return None
    except Exception as e:
        debug_print(f"Failed to get serial number: {e}")
        return None


_PLACEHOLDER_SERIALS = {
    '', '0', '00000000', '000000000', '0000000000', '000000000000', 'none',
    'na', 'n/a', 'unknown', 'default', 'default string',
    'to be filled by o.e.m.', 'to be filled by oem', 'serialnumber',
    'system serial number', 'serial number', 'chassis serial number',
    'system manufacturer', 'not applicable', 'not specified',
    'not available', 'oem', 'o.e.m.', 'invalid', '123456789', 'xxxxxxxx',
    'xxxxxxxxxxxxxx',
}


def get_windows_device_identifier() -> str:
    """Windows BIOS serial only; None if unreadable or a placeholder value."""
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


def get_linux_device_identifier() -> str:
    """Get a stable device identifier on Linux.

    Tries dmidecode serial, then /etc/machine-id, then hostname.
    """
    try:
        result = subprocess.run(
            ["dmidecode", "-s", "system-serial-number"],
            capture_output=True,
            text=True,
            timeout=10,
            stderr=subprocess.DEVNULL,
        )
        _DMIDECODE_PLACEHOLDERS = {
            "", "0", "default string", "not applicable",
            "not specified", "system serial number",
            "to be filled by o.e.m.",
        }
        if result.returncode == 0:
            device_id = result.stdout.strip()
            if device_id and device_id.lower() not in _DMIDECODE_PLACEHOLDERS:
                return device_id
    except Exception:
        debug_print("dmidecode failed, trying machine-id")

    for path in ["/etc/machine-id", "/var/lib/dbus/machine-id"]:
        try:
            with open(path, "r", encoding="utf-8") as f:
                device_id = f.read().strip()
                if device_id:
                    return device_id
        except Exception:
            continue

    try:
        result = subprocess.run(["hostname"], capture_output=True, text=True, timeout=10)
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    except Exception:
        pass

    return None


def get_device_identifier() -> str:
    """Dispatch device identifier lookup based on platform."""
    system = platform.system().lower()
    if system == "darwin":
        return get_mac_serial_number()
    if system == "linux":
        return get_linux_device_identifier()
    if system == "windows":
        return get_windows_device_identifier()
    return None


def get_shell_rc_file() -> Path:
    system = platform.system().lower()
    shell = os.environ.get("SHELL", "").lower()

    if system == "darwin":
        return Path.home() / ".zprofile" if "zsh" in shell else Path.home() / ".bash_profile"
    elif system == "linux":
        return Path.home() / ".zshrc" if "zsh" in shell else Path.home() / ".bashrc"
    elif system == "windows":
        return None
    else:
        raise OSError(f"Unsupported operating system: {system}")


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


def append_to_file(file_path: Path, line: str, var_name: str = None) -> bool:
    try:
        file_path.touch(exist_ok=True)

        with open(file_path, "r", encoding="utf-8") as f:
            lines = f.readlines()

        if var_name:
            export_prefix = f"export {var_name}="
            lines = [l for l in lines if not l.strip().startswith(export_prefix)]

        if line + "\n" not in lines and line not in [l.rstrip() for l in lines]:
            lines.append(f"{line}\n")

            with open(file_path, "w", encoding="utf-8") as f:
                f.writelines(lines)
            return True

        if var_name:
            with open(file_path, "w", encoding="utf-8") as f:
                f.writelines(lines)
            return True

        return True
    except Exception as e:
        print(f"❌ Failed to modify {file_path}: {e}")
        return False


def _repair_user_ownership(username: str, paths: List[Path]) -> None:
    """Root-context best-effort: reclaim ownership of any of `paths` that exist
    as a real, user-home file/dir owned by another user, so the upcoming
    privilege-dropped write can touch it. A prior root-context run can leave
    ~/.unbound root-owned, which the dropped user then can't write (EACCES).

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
    """Write API key to user's ~/.unbound/config.json (shared with unbound-cli).
    On Unix, drops privileges to the target user before any FS op — prevents
    symlink-following privilege escalation."""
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

    result = _run_as_user(username, _write)
    if not result:
        debug_print(f"Failed to write config for {username}")
        return False
    return True


_NO_LINK_DIR = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


def _clear_dir_at(dir_fd: int, keep=frozenset()) -> None:
    """Remove everything in the open folder but the names in keep, relative to it and never through a link."""
    for name in os.listdir(dir_fd):
        if name in keep:
            continue
        if stat.S_ISDIR(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode):
            sub = os.open(name, _NO_LINK_DIR, dir_fd=dir_fd)
            try:
                _clear_dir_at(sub)
            finally:
                os.close(sub)
            os.rmdir(name, dir_fd=dir_fd)
        else:
            os.unlink(name, dir_fd=dir_fd)


def _delete_where_asked(path: Path) -> None:
    """Windows: delete the file or empty folder at path itself (a link there, not what it points at). It is
    opened for delete without following a link, its final path must be the path asked for, and the delete
    goes through that same handle: a link or junction swapped in on the way can't point SYSTEM elsewhere."""
    import ctypes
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

    class _Disposition(ctypes.Structure):
        _fields_ = [("DeleteFile", wintypes.BOOLEAN)]

    def plain(name):
        return "\\\\" + name[8:] if name.startswith("\\\\?\\UNC\\") else name[4:] if name.startswith("\\\\?\\") else name

    asked = os.path.abspath(str(path))
    handle = kernel32.CreateFileW(asked, 0x00010000 | 0x0080,  # DELETE | FILE_READ_ATTRIBUTES
                                  0x7, None, 3,  # share all, OPEN_EXISTING
                                  0x00200000 | 0x02000000, None)  # OPEN_REPARSE_POINT | BACKUP_SEMANTICS
    if handle in (None, wintypes.HANDLE(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        final, long_asked = ctypes.create_unicode_buffer(32768), ctypes.create_unicode_buffer(32768)
        got = kernel32.GetFinalPathNameByHandleW(handle, final, len(final), 0)
        wanted = kernel32.GetLongPathNameW(asked, long_asked, len(long_asked))
        if not (0 < got < len(final) and 0 < wanted < len(long_asked)
                and os.path.normcase(plain(final.value)) == os.path.normcase(plain(long_asked.value))):
            raise OSError(f"{path} is reached through a link or junction")
        disposition = _Disposition(True)
        if not kernel32.SetFileInformationByHandle(handle, 4, ctypes.byref(disposition), ctypes.sizeof(disposition)):
            raise ctypes.WinError(ctypes.get_last_error())  # FileDispositionInfo above
    finally:
        kernel32.CloseHandle(handle)


def _clear_dir_where_asked(folder: Path, keep=frozenset()) -> None:
    """Windows: remove everything in folder but the names in keep, each through _delete_where_asked. A
    real subfolder is emptied first; a link or junction is removed itself, never entered."""
    for name in os.listdir(folder):
        if name in keep:
            continue
        child = folder / name
        st = os.lstat(child)
        if stat.S_ISDIR(st.st_mode) and not getattr(st, "st_file_attributes", 0) & 0x400:
            _clear_dir_where_asked(child)
        _delete_where_asked(child)


def _remove_cursor_hooks(home_dir: Path) -> bool:
    """Remove ~/.cursor/hooks.json and ~/.cursor/hooks, all but the folder's error.log and the log's
    forwarded place (WEB-6392): errors the gateway has not taken, or a hook writes while setup runs, go out
    on a later run, and nothing twice. Root does this in a folder the user owns, so ~/.cursor and its hooks
    folder are opened without following a link and every removal is made relative to them: a link at either,
    or one swapped in, can't point root at another folder. True when anything was removed."""
    keep = {Path(HOOK_ERROR_LOG[0]).name, FORWARDED_STATE_NAME}
    if os.name == "nt":  # no dir_fd: each removal goes through a handle checked to be the one asked for
        removed = False
        if os.path.lexists(home_dir / ".cursor" / "hooks.json"):
            _delete_where_asked(home_dir / ".cursor" / "hooks.json")
            removed = True
        hooks_dir = home_dir / ".cursor" / "hooks"
        if os.path.lexists(hooks_dir):
            _clear_dir_where_asked(hooks_dir, keep)
            if not os.listdir(hooks_dir):
                _delete_where_asked(hooks_dir)
            removed = True
        return removed
    try:
        cursor_dir = os.open(str(home_dir / ".cursor"), _NO_LINK_DIR)
    except FileNotFoundError:
        return False
    removed = False
    try:
        try:
            os.unlink("hooks.json", dir_fd=cursor_dir)
            removed = True
        except FileNotFoundError:
            pass
        try:
            hooks = os.open("hooks", _NO_LINK_DIR, dir_fd=cursor_dir)
        except FileNotFoundError:
            return removed
        try:
            _clear_dir_at(hooks, keep)
            empty = not os.listdir(hooks)
        finally:
            os.close(hooks)
        if empty:
            os.rmdir("hooks", dir_fd=cursor_dir)
        return True
    finally:
        os.close(cursor_dir)


def remove_user_level_hooks(username: str, home_dir: Path) -> bool:
    """Remove user-level Cursor hooks (from normal setup) to prevent duplicate execution."""
    removed = False
    try:
        removed = _remove_cursor_hooks(home_dir)
    except Exception as e:
        debug_print(f"Failed to remove the user-level hooks in {home_dir / '.cursor'}: {e}")
    if removed:
        print(f"   Removed user-level hooks for {username} (replaced by enterprise hooks)")
    return removed


def remove_hook_logs_for_user(username: str, home_dir: Path) -> None:
    """Remove the hook's own logs and approval markers from a user's
    ~/.cursor/hooks. They exist only because of us, so a clear/nuke takes them.
    Privilege-drops to the user; unlink() drops the dir entry (a symlink, never
    its target)."""
    if home_dir is None:
        return  # Windows machine-wide placeholder — no per-user dir to clean
    hooks_dir = home_dir / ".cursor" / "hooks"

    def _clear():
        ours = [p.name for pattern in ("agent-audit.log", "agent-audit.log.lock", "agent-audit.log.*.tmp", ".approval_pending*") for p in hooks_dir.glob(pattern)]
        for _log in ("error.log", *ours):
            try:
                (hooks_dir / _log).unlink()
                debug_print(f"Removed {hooks_dir / _log}")
            except FileNotFoundError:
                pass
            except Exception as e:
                debug_print(f"Failed to remove {hooks_dir / _log}: {e}")

    _run_as_user(username, _clear)


def set_env_var_windows(var_name: str, value: str) -> bool:
    # MDM setup runs elevated and provisions every user on the device, so
    # write machine-wide (HKLM) with /M — matches every other MDM script.
    try:
        subprocess.run(["setx", var_name, value, "/M"], check=True, capture_output=True)
        return True
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        print(f"❌ Failed to set {var_name} on Windows: {e}")
        return False


def remove_env_var_on_windows(var_name: str) -> str:
    """Remove the machine-wide (HKLM) environment variable on Windows.

    Returns "cleared", "not_found", or "failed".
    """
    reg_path = "HKLM\\SYSTEM\\CurrentControlSet\\Control\\Session Manager\\Environment"
    try:
        query = subprocess.run(
            ["reg", "query", reg_path, "/V", var_name],
            capture_output=True,
        )
        if query.returncode != 0:
            return "not_found"
        subprocess.run(
            ["reg", "delete", reg_path, "/F", "/V", var_name],
            check=True,
            capture_output=True,
        )
        debug_print(f"Removed {var_name} from Windows registry (HKLM)")
        return "cleared"
    except subprocess.CalledProcessError:
        return "failed"
    except FileNotFoundError:
        print("'reg' command not found. Please remove the variable manually.")
        return "failed"


def get_all_user_homes() -> List[Tuple[str, Path]]:
    """Get all real user home directories on the system (excluding system accounts)."""
    user_homes = []
    system = platform.system().lower()

    try:
        if system == "windows":
            system_drive = os.environ.get("SystemDrive", "C:")
            users_dir = Path(system_drive + r"\Users")
            if users_dir.exists():
                for user_dir in users_dir.iterdir():
                    if user_dir.is_dir() and user_dir.name not in [
                        "Public", "Default User", "Administrator",
                        "All Users",
                    ]:
                        user_homes.append((user_dir.name, user_dir))
                        debug_print(f"Found user: {user_dir.name} -> {user_dir}")
            return user_homes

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

        return user_homes
    except Exception as e:
        debug_print(f"Error enumerating users: {e}")
        return []


def set_env_var_system_wide_unix(var_name: str, value: str) -> Tuple[bool, bool]:
    """Set environment variable for all users on macOS/Linux via per-user shell rc files.
    Returns: (success, changed)"""
    try:
        system = platform.system().lower()
        user_homes = get_all_user_homes()

        if not user_homes:
            print("⚠️  No user home directories found")
            return False, False

        success_count = 0
        changed_count = 0
        export_line = f'export {var_name}="{value}"'

        for username, home_dir in user_homes:
            debug_print(f"Setting env var for user: {username}")

            if system == "linux":
                rc_files = [home_dir / ".zshrc", home_dir / ".bashrc"]
            else:
                rc_files = [home_dir / ".zprofile", home_dir / ".bash_profile"]
            debug_print(f"Writing to shell files: {[str(f) for f in rc_files]}")

            def _do_user_writes(_rc_files=rc_files):
                _success = False
                _changed = False
                for rc_file in _rc_files:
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

            result = _run_as_user(username, _do_user_writes)
            if result is None:
                debug_print(f"Could not set env var for {username}")
                continue
            user_success, user_changed = result

            if user_success:
                success_count += 1
            if user_changed:
                changed_count += 1

        if success_count > 0:
            print(f"   Set for {success_count} user(s)")
            return True, changed_count > 0
        else:
            print("⚠️  Failed to set environment variable for any users")
            return False, False

    except Exception as e:
        print(f"❌ Failed to set system-wide environment variable: {e}")
        return False, False


def remove_env_var_from_user(username: str, home_dir: Path, var_name: str) -> str:
    """Remove environment variable from a user's shell rc files.
    Privilege-drops to the user before any FS op.

    Returns "cleared", "not_found", or "failed".
    """
    system = platform.system().lower()
    if system == "linux":
        rc_files = [home_dir / ".zshrc", home_dir / ".bashrc"]
    else:
        rc_files = [home_dir / ".zprofile", home_dir / ".bash_profile"]
    export_prefix = f"export {var_name}="

    def _remove():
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

    result = _run_as_user(username, _remove)
    if result in ("cleared", "not_found", "failed"):
        return result
    return "failed"


def set_env_var_unix(var_name: str, value: str) -> Tuple[bool, bool]:
    if os.geteuid() == 0:
        return set_env_var_system_wide_unix(var_name, value)

    # Non-root fallback: write to current user's rc file only.
    rc_file = get_shell_rc_file()
    if rc_file is None:
        return False, False

    exists_already = check_env_var_exists(rc_file, var_name, value)
    export_line = f'export {var_name}="{value}"'
    success = append_to_file(rc_file, export_line, var_name)
    return success, success and not exists_already


def set_env_var(var_name: str, value: str) -> Tuple[bool, bool, str]:
    system = platform.system().lower()

    if system == "windows":
        success = set_env_var_windows(var_name, value)
        if success:
            debug_print(f"Environment variable {var_name} set on Windows")
        msg = "Set for new terminals" if success else "Failed"
        return (success, True, msg)
    elif system in ["darwin", "linux"]:
        success, changed = set_env_var_unix(var_name, value)
        if success:
            debug_print(f"Environment variable {var_name} set system-wide for all users")
            return True, changed, "Set system-wide for all users"
        return False, False, "Failed"
    else:
        return False, False, f"Unsupported OS: {system}"


def rewrite_hook_commands_for_windows(hooks_json_path: Path, script_path: Path) -> None:
    """Cursor's hook runner on Windows doesn't reliably execute bare `.py`
    paths (no shebang, depends on file associations). Replace every hook
    command with an explicit `py -3 "<abs path>"` invocation so Cursor hooks
    fire even on machines where .py isn't associated with the Python launcher.
    Mirrors the claude-code/codex hooks pattern in this repo.
    """
    try:
        with open(hooks_json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        debug_print(f"Failed to parse hooks.json for Windows rewrite: {e}")
        return
    # -I: the hooks folder is under ProgramData, where any user can add files; isolated
    # mode keeps the script's folder (and PYTHON* env vars) off sys.path.
    launcher = "py -3 -I" if shutil.which("py") else "python -I"
    new_command = f'{launcher} "{script_path}"'
    hooks = data.get("hooks", {}) if isinstance(data, dict) else {}
    for event_hooks in hooks.values() if isinstance(hooks, dict) else []:
        if not isinstance(event_hooks, list):
            continue
        for entry in event_hooks:
            if isinstance(entry, dict) and "command" in entry:
                entry["command"] = new_command
    with open(hooks_json_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def compare_hooks_json(hooks_json_path: Path, new_content: str) -> bool:
    if not hooks_json_path.exists():
        return True
    try:
        with open(hooks_json_path, 'r', encoding='utf-8') as f:
            existing_content = f.read()
        existing = json.loads(existing_content)
        new = json.loads(new_content)
        return existing != new
    except Exception:
        return True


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
        print(f"❌ Failed to download {url}: {e}")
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


GROK_HOOKS_BEGIN = "# >>> unbound cursor hooks (written by Unbound setup; edits here are replaced)"
GROK_HOOKS_END = "# <<< unbound cursor hooks"


def get_grok_managed_config() -> Optional[Path]:
    """Grok's root-owned admin config, or None where there is none (Windows).

    The Grok CLI is the Cursor CLI on its grok channel. It never reads Cursor's enterprise
    hooks.json, but always runs Cursor-format entries listed here, and users can't disable them."""
    if platform.system().lower() in ("darwin", "linux"):
        return Path("/etc/grok/managed_config.toml")
    return None


def _load_toml(text: str) -> Optional[dict]:
    """The parsed file, or None when it isn't valid TOML or this Python has no parser."""
    try:
        try:
            import tomllib
        except ImportError:  # before Python 3.11; pip carries the same parser, on macOS's own Python too
            from pip._vendor import tomli as tomllib
        return tomllib.loads(text)
    except (ImportError, ValueError):
        return None


def _holds_our_grok_hooks(text: str) -> bool:
    """True when our markers or commands are there: another tool can drop the marker comments. Same check as in the MDM shell scripts."""
    return bool(re.search(r"(?im)^# (>>>|<<<) unbound cursor hooks"
                          r"|^([^#\n]*[{,])?\s*command\s*=.*(cursor/hooks/unbound\.py|unbound-hook\S*\s+hook\s+cursor\b)", text))


def _strip_grok_hooks_block(text: str) -> str:
    """The text without our block. Untouched unless each marker is there exactly once, in order."""
    lines = text.splitlines(keepends=True)
    marks = [line.strip() for line in lines]
    if marks.count(GROK_HOOKS_BEGIN) != 1 or marks.count(GROK_HOOKS_END) != 1:  # don't guess which lines are ours
        return text
    start, end = marks.index(GROK_HOOKS_BEGIN), marks.index(GROK_HOOKS_END)
    if end < start:
        return text
    return "".join(lines[:start] + lines[end + 1:])


def _require_unchanged(path: Path, old: Optional[str]) -> None:
    """Raise if the file no longer holds what we read, so an admin's edit made meanwhile is kept."""
    if (path.read_text(encoding="utf-8", errors="surrogateescape") if path.exists() else None) != old:
        raise ValueError("it changed while we were updating it")


def _replace_text(path: Path, text: str, mode: int, old: Optional[str]) -> None:
    """Swap in new text through a temp file, so a failed write leaves the old file whole."""
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix="." + path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape") as f:
            f.write(text)
        os.chmod(tmp, mode)
        _require_unchanged(path, old)
        os.replace(tmp, path)
    except BaseException:
        if os.path.lexists(tmp):
            os.unlink(tmp)
        raise


def render_grok_hooks_block(hooks: dict, command_for) -> str:
    """Cursor's own entries as Grok admin-tier TOML, one per hooks.json entry, same events and timeouts.
    Commands are absolute: an admin-tier entry runs from its config file's folder."""
    lines = [GROK_HOOKS_BEGIN]
    gate_timeout = next((e.get("timeout") for e in hooks.get("preToolUse", [])), None)
    for event, entries in hooks.items():
        for entry in entries:
            lines.append(f"[[hooks.{event}]]")
            lines.append(f"command = {json.dumps(command_for(event), ensure_ascii=False)}")
            # Seconds in both, long enough to wait for an approval. Grok gates reads in beforeReadFile.
            timeout = entry.get("timeout") or (gate_timeout if event == "beforeReadFile" else None)
            if isinstance(timeout, int):
                lines.append(f"timeout = {timeout}")
    lines.append(GROK_HOOKS_END)
    return "\n".join(lines) + "\n"


def _require_admin_only(path: Path) -> None:
    """Grok reads its admin config as each user, so our hooks go only where all can read and root alone can write.
    We refuse rather than change that on an admin's own file or folder."""
    if os.name == "nt":
        return
    st, readable = path.stat(), 0o005 if path.is_dir() else 0o004
    if st.st_mode & 0o022 or st.st_mode & readable != readable or st.st_uid != os.geteuid():
        raise ValueError(f"{path} must be readable by all and writable only by root")


def write_grok_managed_hooks(hooks: dict, command_for, path: Optional[Path] = None) -> Tuple[bool, str]:
    """Put our block in Grok's managed config, keeping anything else the file holds.
    A file we can't add to cleanly is left as it is. Returns (ok, why it failed)."""
    path = path or get_grok_managed_config()
    if path is None:
        return True, ""
    try:
        if path.is_symlink() or path.parent.is_symlink():
            raise ValueError("it or its folder is a link")
        path.parent.mkdir(parents=True, exist_ok=True)
        if not any(path.parent.iterdir()):
            os.chmod(path.parent, 0o755)  # whatever the umask it was made with
        _require_admin_only(path.parent)
        old = path.read_text(encoding="utf-8") if path.exists() else None
        rest = _strip_grok_hooks_block(old or "").rstrip()
        if _holds_our_grok_hooks(rest):
            raise ValueError("it holds hooks of ours outside one marked block")
        new = (rest + "\n\n" if rest else "") + render_grok_hooks_block(hooks, command_for)
        if rest:
            _require_admin_only(path)
            if _load_toml(new) is None:
                raise ValueError("the file would not parse as TOML with our block added, or this Python has no TOML parser")
        _replace_text(path, new, 0o644, old)
        print(f"✅ Grok CLI hooks written to {path}")
        return True, ""
    except Exception as e:
        print(f"⚠️  Could not write Grok CLI hooks to {path}: {e}")
        # Only our own messages go out whole: others can quote the file, or name our random temp file, and the
        # backend folds only identical repeats.
        why = e if type(e) is ValueError else getattr(e, "strerror", None) or type(e).__name__
        return False, f"grok managed_config.toml write failed: {why}"


def remove_grok_managed_hooks(path: Optional[Path] = None) -> bool:
    """Take our block out of Grok's managed config; delete the file if nothing else is left."""
    path = path or get_grok_managed_config()
    if path is None or not path.exists():
        return True
    try:
        old = path.read_text(encoding="utf-8", errors="surrogateescape")
        if not _holds_our_grok_hooks(old):
            return True
        if path.is_symlink() or path.parent.is_symlink():
            raise ValueError("it or its folder is a link")
        rest = _strip_grok_hooks_block(old).rstrip()
        if _holds_our_grok_hooks(rest):
            raise ValueError("it holds hooks of ours outside one marked block")
        if rest:
            _replace_text(path, rest + "\n", path.stat().st_mode & 0o777, old)
        else:
            _require_unchanged(path, old)
            path.unlink()
        print(f"Cleared Grok CLI hooks from {path}")
        return True
    except Exception as e:
        print(f"Failed to clear Grok CLI hooks from {path}: {e}")
        return False


# Every policy check, and the event that sends the turn. A download without them is not our hooks.json.
REQUIRED_HOOK_EVENTS = ("preToolUse", "beforeShellExecution", "beforeMCPExecution", "beforeReadFile", "beforeSubmitPrompt", "stop")
# These wait in the hook for a Slack approval, so a timeout below its APPROVAL_TIMEOUT would let the call through.
APPROVAL_HOOK_EVENTS, APPROVAL_WAIT_SECONDS = ("preToolUse", "beforeShellExecution", "beforeMCPExecution"), 4 * 60 * 60


def setup_hooks(gateway_url: str = DEFAULT_GATEWAY_URL) -> Tuple[bool, bool, str]:
    """Returns (ok, hooks_changed, why it failed)."""
    failed = "Failed to setup hooks"
    enterprise_dir = get_enterprise_hooks_dir()
    hooks_dir = enterprise_dir / "hooks"
    hooks_json = enterprise_dir / "hooks.json"
    script_path = hooks_dir / "unbound.py"
    temp_hooks_json = enterprise_dir / "hooks.json.tmp"

    debug_print(f"Enterprise hooks directory: {enterprise_dir}")
    debug_print(f"Hooks JSON path: {hooks_json}")
    debug_print(f"Script path: {script_path}")

    # Lock before downloading: the hook runs as every Cursor user, so only root may write here.
    # Warn rather than abort, so a chmod failure never leaves the hook uninstalled.
    try:
        hooks_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(enterprise_dir, 0o755)  # a strict umask would make it root's alone
        os.chmod(hooks_dir, 0o755)
        debug_print(f"Set hooks directory permissions to 755")
        print("✅ Set hooks directory permissions")
    except Exception as e:
        print(f"⚠️  Could not set directory permissions: {e}")

    print("\n📥 Downloading hooks configuration...")
    if not download_file(HOOKS_URL, temp_hooks_json):
        return False, False, failed

    try:  # a bad download must not replace a working file
        cursor_hooks = json.loads(temp_hooks_json.read_text(encoding="utf-8"))["hooks"]
        if (not all(cursor_hooks.get(event) for event in REQUIRED_HOOK_EVENTS)
                or not all("unbound.py" in entry["command"] for entries in cursor_hooks.values() for entry in entries)
                or not all(re.fullmatch(r"\w+", event) for event in cursor_hooks)):
            raise ValueError("it doesn't register our script for every event we need")
        if any(type(entry.get("timeout")) is not int or entry["timeout"] < APPROVAL_WAIT_SECONDS
               for event in APPROVAL_HOOK_EVENTS for entry in cursor_hooks[event]):
            raise ValueError("a policy check would time out before a Slack approval can arrive")
    except Exception as e:
        print(f"⚠️  Could not install hooks.json: {e}")
        return False, False, failed

    # Windows: rewrite bare `.py` commands to an explicit Python launcher call.
    if platform.system().lower() == "windows":
        rewrite_hook_commands_for_windows(temp_hooks_json, script_path)

    hooks_changed = False
    try:
        with open(temp_hooks_json, 'r', encoding='utf-8') as f:
            new_hooks_content = f.read()
        hooks_changed = compare_hooks_json(hooks_json, new_hooks_content)
        hooks_json.parent.mkdir(parents=True, exist_ok=True)
        temp_hooks_json.replace(hooks_json)
    except Exception as e:
        debug_print(f"Failed to handle hooks.json: {e}")
        return False, False, failed
    print("✅ hooks.json downloaded")
    # The rename above swaps in a new root-owned file, so no old owner or symlink survives here.
    # Always reset its mode: it picks the command every Cursor user runs.
    try:
        os.chmod(hooks_json, 0o644)
    except Exception as e:
        print(f"⚠️  Could not set hooks.json permissions: {e}")

    print("📥 Downloading unbound.py script...")
    if not download_file(SCRIPT_URL, script_path, gateway_url):
        return False, hooks_changed, failed
    print("✅ unbound.py downloaded")

    try:
        # download_file renames in a new root-owned file, so no old owner or symlink survives here.
        # Explicit 0755: the copied old mode may be group-writable, and a fresh curl file follows the umask.
        os.chmod(script_path, 0o755)
        print("✅ Made unbound.py executable")
    except Exception as e:
        print(f"⚠️  Could not make script executable: {e}")

    # Same hook for the Grok CLI; like hooks.json, a failed write defers setup so a re-run retries.
    # The event as an argument (the script ignores it) keeps each command distinct: Grok skips an entry whose
    # command another hook already runs.
    grok_ok, grok_error = write_grok_managed_hooks(
        cursor_hooks, lambda event: f"{shlex.quote(str(script_path))} {shlex.quote(event)}")
    if not grok_ok:
        if hooks_changed:  # Cursor's hooks are in place; a later run sees hooks.json unchanged and wouldn't restart
            restart_cursor()
        return False, hooks_changed, grok_error

    return True, hooks_changed, ""


def find_cursor_exe() -> Optional[str]:
    """Machine-wide Cursor.exe, or None. A bare name would make the shell pop an error dialog."""
    # Machine-wide only: this script runs elevated, and a per-user AppData path, a PATH
    # lookup or shutil.which (which prepends the CWD on Windows) would let any local user
    # plant a binary we then launch as SYSTEM. Cursor installed per-user is simply not
    # restarted here; the caller prints the manual line instead.
    system_drive = os.environ.get("SystemDrive", "C:")
    for base in ("Program Files", "Program Files (x86)"):
        candidate = Path(system_drive + "\\" + base) / "cursor" / "Cursor.exe"
        if candidate.is_file():
            return str(candidate)
    return None


def restart_cursor() -> bool:
    """Attempt to restart Cursor IDE."""
    system = platform.system().lower()

    try:
        if system == "darwin":
            print("\n🔄 Restarting Cursor IDE...")
            result = subprocess.run(["osascript", "-e", 'tell application "Cursor" to quit'],
                                    capture_output=True, timeout=5)
            if result.returncode != 0:
                subprocess.run(["killall", "Cursor"], capture_output=True, timeout=5)
            time.sleep(2)
            result = subprocess.run(["open", "-a", "Cursor"],
                                    capture_output=True, timeout=5)
            if result.returncode == 0:
                print("✅ Cursor restarted")
                return True
            else:
                print("Restart Cursor")
                return False

        elif system == "linux":
            print("\n🔄 Restarting Cursor IDE...")
            subprocess.run(["pkill", "-9", "cursor"], capture_output=True, timeout=5)
            time.sleep(1)
            proc = subprocess.Popen(["cursor"],
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
            time.sleep(0.5)
            if proc.poll() is None:
                print("✅ Cursor restarted")
                return True
            else:
                print("Restart Cursor")
                return False

        elif system == "windows":
            exe = find_cursor_exe()
            if exe is None:
                print("Restart Cursor")
                return False
            print("\n🔄 Restarting Cursor IDE...")
            subprocess.run(["taskkill", "/F", "/IM", "Cursor.exe"],
                           capture_output=True, timeout=5)
            time.sleep(1)
            proc = subprocess.Popen([exe],
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
            time.sleep(0.5)
            if proc.poll() is None:
                print("✅ Cursor restarted")
                return True
            else:
                print("Restart Cursor")
                return False

        return False

    except subprocess.TimeoutExpired:
        return False
    except Exception as e:
        print("Restart Cursor")
        return False


def _remove_env_var_for_all_users(var_name: str, keep=lambda home_dir: False) -> bool:
    """Removes var_name for every user except those keep() names; False when any removal failed."""
    if platform.system().lower() == "windows":
        # One machine-wide value: it stays if any user still needs it.
        # A planted hook file only keeps a value every user can already read; unbound-hook clear drops it regardless.
        if keep(None) or any(keep(home_dir) for _, home_dir in get_all_user_homes()):
            return True
        return remove_env_var_on_windows(var_name) in ("cleared", "not_found")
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
        _remove_env_var_for_all_users("UNBOUND_CURSOR_API_KEY")
        # Env copy goes only once config.json holds the key; the Default profile gets one too, so later Windows profiles inherit it.
        _remove_env_var_for_all_users("UNBOUND_DEVICE_TOKEN", keep=lambda home_dir: home_dir is not None and not _config_has_key(home_dir))
    except Exception:
        pass


# Other Unbound tools' hook dirs; the shared UNBOUND_DEVICE_TOKEN stays while any of them holds a hook.
OTHER_HOOK_DIRS = (
    "~/.claude", "~/.codex", "~/.copilot", "~/.augment",
    "/Library/Application Support/ClaudeCode", "/etc/claude-code", "%ProgramFiles%/ClaudeCode",
    "/etc/codex", "%ProgramData%/OpenAI/Codex", "/etc/augment", "%ProgramData%/Augment",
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
    """Remove hooks and environment variables set by the setup script."""
    print("=" * 60)
    print("Unbound Cursor Hooks - Clearing Setup")
    print("=" * 60)

    # Check admin privileges
    if not check_admin_privileges():
        print("❌ This script requires administrator/root privileges")
        print("   Please re-run with sudo.")
        return False

    # Before anything is deleted: who removed it, for the backend and the next setup run.
    record_removal("cursor", sys.argv if argv is None else argv, mdm_key=mdm_key,
                   mdm_backend=mdm_backend)

    teardown_failed = False
    # Remove enterprise hooks files (NOT the entire Cursor directory)
    print("\nClearing enterprise hooks...")
    enterprise_dir = get_enterprise_hooks_dir()
    hooks_json = enterprise_dir / "hooks.json"
    hooks_dir = enterprise_dir / "hooks"

    # The Grok block runs the script, so the script stays if the block can't be cleared.
    grok_cleared = remove_grok_managed_hooks()
    if not grok_cleared:
        teardown_failed = True

    # Remove hooks.json
    if hooks_json.exists():
        try:
            hooks_json.unlink()
            print("Cleared enterprise hooks.json")
        except Exception as e:
            teardown_failed = True
            print(f"Failed to clear hooks.json: {e}")

    # Remove hooks directory
    if hooks_dir.exists() and grok_cleared:
        try:
            import shutil
            shutil.rmtree(hooks_dir)
            print("Cleared enterprise hooks directory")
        except Exception as e:
            teardown_failed = True
            print(f"Failed to clear hooks directory: {e}")

    # Remove environment variable from all users
    print("\nClearing environment variables...")
    system = platform.system().lower()
    if system == "windows":
        status = remove_env_var_on_windows("UNBOUND_CURSOR_API_KEY")
        if status == "cleared":
            print("Cleared")
        elif status == "not_found":
            print("API_KEY not set, nothing to clear")
        else:
            teardown_failed = True
            print("Failed to clear API_KEY")
    else:
        user_homes = get_all_user_homes()

        if not user_homes:
            print("   No user home directories found")
        else:
            cleared = 0
            not_found = 0
            failed = 0
            for username, home_dir in user_homes:
                status = remove_env_var_from_user(username, home_dir, "UNBOUND_CURSOR_API_KEY")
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

    # Per-user hook logs live in ~/.cursor/hooks on every platform; remove them
    # regardless of how env vars were cleared above (the Windows branch is
    # machine-wide and has no per-user loop).
    for username, home_dir in (get_all_user_homes() or []):
        remove_hook_logs_for_user(username, home_dir)

    if not _remove_env_var_for_all_users("UNBOUND_DEVICE_TOKEN", keep=device_token_in_use):
        teardown_failed = True
        print("Failed to clear UNBOUND_DEVICE_TOKEN")

    print("\n" + "=" * 60)
    print("Clear Complete!")
    print("=" * 60)

    # Restart Cursor
    restart_cursor()

    print("=" * 60)
    print("\nNote: Restart your terminal or log out/in for env var changes to take effect")
    print("=" * 60)
    return not teardown_failed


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


def fetch_api_key_from_mdm(base_url: str, app_name: str, auth_api_key: str, serial_number: str) -> str:
    """Fetch API key from MDM endpoint."""
    params = f"serial_number={serial_number}&app_type=cursor"
    if app_name:
        params = f"app_name={app_name}&{params}"
    url = f"{base_url.rstrip('/')}/api/v1/automations/mdm/get_application_api_key/?{params}"

    debug_print(f"Fetching API key from: {url}")

    try:
        time.sleep(random.uniform(0, MDM_RETRY_JITTER_SECONDS))
        answer, _ = _nscurl_first(url, "GET", {"Authorization": f"Bearer {auth_api_key}"}, None, 30)
        result = subprocess.CompletedProcess(
            [], 0, f"{answer[1].decode('utf-8')}\n{answer[0]}") if answer else subprocess.run(
            ["curl", "-fsSL", "-w", "\n%{http_code}", "--max-time", "30", "--retry", "7", "--retry-max-time", "180", "--retry-connrefused", "-H", f"Authorization: Bearer {auth_api_key}", url],
            capture_output=True,
            text=True,
            timeout=300
        )

        output_lines = result.stdout.strip().split('\n')
        if len(output_lines) < 2:
            print("❌ Invalid response from server")
            return None

        http_code = output_lines[-1]
        response_body = '\n'.join(output_lines[:-1])

        debug_print(f"HTTP status: {http_code}")
        debug_print(f"Response length: {len(response_body)}")

        if http_code != "200":
            print(f"❌ API request failed with status {http_code}")
            return None

        try:
            data = json.loads(response_body)
            api_key = data.get("api_key")
            if not api_key:
                print("❌ No api_key in response")
                return None
            user_email = data.get("email")
            first_name = data.get("first_name")
            last_name = data.get("last_name")
            print(f"User email: {user_email}")
            print(f"Name: {first_name} {last_name}")
            return api_key
        except json.JSONDecodeError:
            print("❌ Invalid JSON response from server")
            return None

    except subprocess.TimeoutExpired:
        print("❌ Request timed out")
        return None
    except Exception as e:
        debug_print(f"Request failed: {e}")
        print("❌ Failed to fetch API key")
        return None


def _is_unbound_hook_command(cmd, script_path) -> bool:
    """Ours when the command RUNS our hook or the /opt/unbound binary, not merely
    mentions one: a decoy like '/bin/true # <our path>' is not ours."""
    if not cmd or not isinstance(cmd, str):
        return False
    if "/opt/unbound/" in cmd and "unbound-hook" in cmd:
        return True
    try:
        # posix=False on Windows: shlex still groups a quoted argument, so a path
        # containing spaces stays one token; only the quotes it leaves are stripped.
        tokens = shlex.split(cmd, posix=(os.name != "nt"))
    except ValueError:
        return False
    tokens = [t for t in (t.strip().strip('"').strip("'") for t in tokens) if t]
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
    program = os.path.normcase(os.path.normpath(tokens[0]))
    # hooks.json ships the relative form; the Windows rewrite makes it absolute.
    return program in (os.path.normcase(os.path.normpath(str(script_path))),
                       os.path.normcase(os.path.normpath("./hooks/unbound.py")))


def _unbound_hooks_registered(hooks_path, script_path) -> Optional[bool]:
    """True when hooks.json registers OUR hook on any event. Any event, not the
    enforcing one alone: the install writes them together, and under-matching reports
    'fresh', which the backend counts as a removal, so demanding one named event would
    accuse every device whose cursor ships a different event set. False when it does
    not, None when it could not be read. Unparseable raises, because cursor refuses
    such a file too."""
    if not hooks_path.exists():
        return False
    try:
        with open(hooks_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except OSError as e:
        debug_print(f"Could not read {hooks_path}: {e}")
        return None
    events = data.get("hooks") if isinstance(data, dict) else None
    for entries in events.values() if isinstance(events, dict) else ():
        for item in entries if isinstance(entries, list) else []:
            if isinstance(item, dict) and _is_unbound_hook_command(
                    item.get("command", ""), script_path):
                return True
    return False


def detect_install_state() -> Optional[str]:
    """Inspect the enterprise hooks.json target BEFORE it gets overwritten.
    'fresh' (neither our hook entries nor the script), 'persisted' (both),
    'tampered' (one without the other), None when hooks.json was unreadable."""
    try:
        enterprise_dir = get_enterprise_hooks_dir()
        script_path = enterprise_dir / "hooks" / "unbound.py"
        # An enterprise hooks.json can be the org's own, so the file existing is
        # not our install; only our own hook entries are.
        try:
            registered = _unbound_hooks_registered(
                enterprise_dir / "hooks.json", script_path)
        except ValueError:
            # Cursor refuses a hooks.json it cannot parse, ours included, so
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


TOOL_NAME, TOOL_CLI = "Cursor", "cursor-agent"
HOOK_ERROR_LOG = (".cursor/hooks/error.log", "cursor")  # this tool's log under a home, and its hook_source
# Per OS: (machine-wide paths, paths under a home), beside the CLI's own folders.
TOOL_FOOTPRINTS = {
    # Cursor ships as Grok Build.app since the rebrand; older installs keep the
    # original bundle, so both names count as installed.
    # The Grok CLI runs the same hook, and xAI's installer (x.ai/cli/install.sh) puts it in ~/.grok/bin.
    "darwin": (("Applications/Cursor.app", "Applications/Grok Build.app"),
               ("Applications/Cursor.app", "Applications/Grok Build.app", ".grok/bin/grok")),
    # Linux keeps the cursor directories and adds grok-build as the launcher.
    "linux": (("opt/Cursor", "opt/cursor", "usr/share/cursor", "usr/bin/cursor", "usr/local/bin/cursor",
               "usr/bin/grok-build", "usr/local/bin/grok-build"),
              ("Applications/Cursor*.AppImage", "Applications/cursor*.AppImage", ".local/bin/cursor",
               ".local/bin/grok-build", ".grok/bin/grok")),
    "windows": (("Program Files/Cursor",), ("AppData/Local/Programs/cursor",)),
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


def main():
    _stdout_never_raises()
    mdm_key, mdm_backend = take_mdm_key()  # before anything forks or runs: no child may inherit them
    global DEBUG

    # Check for --clear flag first
    clear_mode = "--clear" in sys.argv

    debug_mode = "--debug" in sys.argv
    if debug_mode:
        DEBUG = True
        debug_print("Debug mode enabled")

    if "--backfill" in sys.argv:
        print("[backfill] Cursor backfill is not supported — no historical transcript data is available on disk.")

    # If clear mode, run cleanup and exit
    if clear_mode:
        return clear_setup(mdm_key=mdm_key, mdm_backend=mdm_backend)

    print("=" * 60)
    print("Unbound Cursor Hooks - MDM Setup")
    print("=" * 60)

    system = platform.system().lower()

    if not check_admin_privileges():
        if system == "windows":
            sys.exit(
                "Error: MDM setup requires an elevated shell on Windows. "
                "Right-click PowerShell \u2192 Run as Administrator, then rerun."
            )
        print("❌ This script requires administrator/root privileges")
        print("   Please re-run with sudo.")
        return False

    # Parse arguments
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
        elif args[i] == "--debug":
            i += 1
        else:
            i += 1

    if not auth_api_key:
        print("\n❌ Missing required argument: --api-key")
        print("Usage: sudo python3 setup.py --api-key <api_key> [--backend-url <url>] [--app_name <app_name>] [--debug]")
        print("   Or: sudo python3 setup.py --clear [--debug]")
        return False

    # Before this run changes anything, with the key each home's hooks already report with.
    forward_hook_errors(get_all_user_homes(), gateway_url, get_enterprise_hooks_dir() / "hooks" / "unbound.py")

    # Get device identifier
    print("\n🔍 Getting device serial number...")
    serial_number = get_device_identifier()
    if not serial_number:
        print("❌ Failed to get device serial number")
        return False
    debug_print(f"Serial number: {serial_number}")
    print("✅ Serial number retrieved")

    # Fetch API key from MDM endpoint
    print("\n🔑 Fetching API key from MDM...")
    cursor_api_key = fetch_api_key_from_mdm(base_url, app_name, auth_api_key, serial_number)
    if not cursor_api_key:
        return False
    print("✅ API key received")

    tool_present = tool_installed(get_all_user_homes())  # before this run writes anything

    def report(status, reason=None, **fields):
        """This tool's setup/complete for the run, whatever happened (WEB-6392). Configured on a device
        without the tool reads skipped: its config is written all the same."""
        if status == "configured" and not tool_present:
            status, reason = "skipped", f"{TOOL_NAME} is not installed"
        report_with_removal_receipt("cursor", lambda **removal: notify_setup_complete(
            cursor_api_key, "cursor", backend_url=base_url, serial_number=serial_number,
            install_mode="mdm", status=status, reason=reason, **fields, **removal),
            mdm_key=auth_api_key, backend_url=base_url)

    url_ok, _, url_message = set_env_var("UNBOUND_BACKEND_URL", base_url)
    if not url_ok:
        print(f"❌ Failed to set UNBOUND_BACKEND_URL: {url_message}")
        report("deferred", f"Failed to set UNBOUND_BACKEND_URL: {url_message}")
        return False

    # Write API key to ~/.unbound/config.json for each user and remove user-level hooks
    print("\n📝 Writing config for all users...")
    user_homes = get_all_user_homes()
    config_count = 0
    for username, home_dir in user_homes:
        if write_unbound_config_for_user(username, home_dir, cursor_api_key, urls={"base_url": base_url, "gateway_url": gateway_url, "frontend_url": frontend_url}):
            config_count += 1
            remove_user_level_hooks(username, home_dir)
        else:
            print(f"⚠️  Skipping hook removal for {username}: config write failed")
    if config_count > 0:
        print(f"✅ Config written for {config_count} user(s)")
    remove_legacy_key_env()

    state = detect_install_state()

    # Setup hooks
    debug_print("Setting up hooks...")
    hooks_success, hooks_changed, hooks_error = setup_hooks(gateway_url=gateway_url)
    if not hooks_success:
        print(f"\n❌ {hooks_error}")
        report("deferred", hooks_error)
        return False
    debug_print("Hooks setup complete")

    if config_count < len(user_homes):
        print("Could not write ~/.unbound/config.json for every user")
        report("deferred", "Could not write ~/.unbound/config.json for every user")
        return False

    print("\n" + "=" * 60)
    print("Setup Complete!")
    print("=" * 60)

    report("configured", install_state=state, hook_hash=hook_script_hash(get_enterprise_hooks_dir() / "hooks" / "unbound.py"),
           written_to=str(get_enterprise_hooks_dir() / "hooks.json"))

    if hooks_changed:
        debug_print("Restart needed: hooks changed")
        restart_cursor()
    else:
        debug_print("No changes detected, skipping restart")

    print("=" * 60)
    print("\n")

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
