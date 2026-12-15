#!/usr/bin/env python3
"""Machine-wide install of the Unbound Chrome extension and the native host it reads the device token through."""

import json
import ntpath
import os
import platform
import plistlib
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import List, Optional, Tuple
try:
    import pwd
except ImportError:
    pwd = None

EXTENSION_ID = "dhmncefokekbnfblnlcdappkednipdlc"
UPDATE_URL = "https://clients2.google.com/service/update2/crx"
FORCELIST_ENTRY = f"{EXTENSION_ID};{UPDATE_URL}"
FORCELIST = "ExtensionInstallForcelist"
# Without it, this machine's list replaces a Chrome Enterprise Core cloud list instead of joining it.
MERGE_LIST = "PolicyListMultipleSourceMergeList"
HOST_NAME = "com.unbound.host"
DEFAULT_GATEWAY_URL = "https://api.getunbound.ai"
CHROME_APP = "Google Chrome"

MAC_POLICY = Path("/Library/Managed Preferences/com.google.Chrome.plist")
LINUX_POLICY = Path("/etc/opt/chrome/policies/managed/unbound-browser-extension.json")
WINDOWS_POLICY_KEY = r"SOFTWARE\Policies\Google\Chrome"
WINDOWS_HOST_KEY = r"SOFTWARE\Google\Chrome\NativeMessagingHosts" + "\\" + HOST_NAME

DEBUG = False

# Chrome runs this as the signed-in user and talks to it over stdin/stdout.
HOST_SOURCE = '''import json
import struct
import sys
from pathlib import Path

DEFAULT_GATEWAY_URL = "https://api.getunbound.ai"


def read_message():
    header = sys.stdin.buffer.read(4)
    if len(header) < 4:
        return None
    (length,) = struct.unpack("=I", header)
    return json.loads(sys.stdin.buffer.read(length).decode("utf-8"))


def send_message(message):
    data = json.dumps(message).encode("utf-8")
    sys.stdout.buffer.write(struct.pack("=I", len(data)) + data)
    sys.stdout.buffer.flush()


def read_key():
    try:
        config = json.loads((Path.home() / ".unbound" / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return {"ok": False, "error": "config unreadable: " + type(e).__name__}
    if not isinstance(config, dict):
        return {"ok": False, "error": "config unreadable: not an object"}
    key = config.get("device_token") or config.get("api_key")
    if not isinstance(key, str) or not key:
        return {"ok": False, "error": "no api_key in config"}
    return {"ok": True, "api_key": key, "gateway_url": config.get("gateway_url") or DEFAULT_GATEWAY_URL}


def main():
    if read_message() is None:
        return
    send_message(read_key())


if __name__ == "__main__":
    main()
'''


def debug_print(message: str) -> None:
    if DEBUG:
        print(f"[DEBUG] {message}")


def _stdout_never_raises() -> None:
    """MDM gives this a non-console pipe, which on Windows defaults to cp1252."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def normalize_url(value: str) -> str:
    value = (value or "").strip()
    if value and not value.startswith(("http://", "https://")):
        value = f"https://{value}"
    return value.rstrip("/")


def check_admin_privileges() -> bool:
    try:
        if platform.system().lower() == "windows":
            import ctypes
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        return os.geteuid() == 0
    except Exception:
        return False


def _is_ours(value) -> bool:
    return isinstance(value, str) and value.split(";")[0].strip() == EXTENSION_ID


def _as_list(value) -> list:
    return list(value) if isinstance(value, list) else []


def apply_policy(policies: dict, add: bool, drop_merge: bool = False) -> dict:
    """A copy of `policies` with our force-install entry added or removed. Other entries stay as they are.
    The merge entry goes on clear only with drop_merge, i.e. when this setup is the one that added it."""
    out = dict(policies)
    forced = _as_list(out.get(FORCELIST))
    if add:
        if not any(_is_ours(v) for v in forced):
            forced.append(FORCELIST_ENTRY)
    else:
        forced = [v for v in forced if not _is_ours(v)]
    merge = _as_list(out.get(MERGE_LIST))
    if add and FORCELIST not in merge:
        merge.append(FORCELIST)
    if not add and drop_merge:
        merge = [v for v in merge if v != FORCELIST]
    for name, values in ((FORCELIST, forced), (MERGE_LIST, merge)):
        if values:
            out[name] = values
        else:
            out.pop(name, None)
    return out


def _system() -> str:
    return platform.system().lower()


def _program_files() -> Path:
    # ProgramW6432 first: a 32-bit Python's ProgramFiles is the (x86) folder.
    return Path(os.environ.get("ProgramW6432") or os.environ.get("ProgramFiles", r"C:\Program Files"))


def host_dir(system: str) -> Path:
    if system == "darwin":
        return Path("/Library/Application Support/Unbound/BrowserExtension")
    if system == "linux":
        return Path("/opt/unbound/browser-extension")
    return _program_files() / "Unbound" / "BrowserExtension"


def manifest_path(system: str) -> Path:
    if system == "darwin":
        return Path("/Library/Google/Chrome/NativeMessagingHosts") / f"{HOST_NAME}.json"
    if system == "linux":
        return Path("/etc/opt/chrome/native-messaging-hosts") / f"{HOST_NAME}.json"
    return host_dir(system) / f"{HOST_NAME}.json"


def _admin_owned(path: str, system: str) -> bool:
    """The file and every folder above it, link or target, belong to root and only root or admins can write them."""
    admin_groups = (0, 80) if system == "darwin" else (0,)
    try:
        for p in {Path(path), Path(os.path.realpath(path))}:
            for q in (p, *p.parents):
                st = os.stat(q)
                if st.st_uid != 0 or st.st_mode & 0o002 or (st.st_mode & 0o020 and st.st_gid not in admin_groups):
                    return False
    except OSError:
        return False
    return True


def host_python(system: str) -> str:
    """The interpreter running this setup, which the host then runs on as every user."""
    python = sys.executable or ""
    if system == "windows":
        # pythonw has no stdin/stdout, and the host talks to Chrome over both.
        console = Path(python).with_name("python.exe")
        exe = str(console) if Path(python).name.lower() == "pythonw.exe" and console.is_file() else python
        # Only Program Files is admin-only by default; a Python elsewhere could be edited and run as everyone.
        roots = [os.environ.get(k) for k in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)")]
        exe_norm = ntpath.normcase(ntpath.normpath(exe))
        trusted = any(r and exe_norm.startswith(ntpath.normcase(ntpath.normpath(r)) + "\\") for r in roots)
        return exe if trusted else ""
    # A shebang can't hold a space, and a Python its user can edit (Homebrew, pyenv) would run as everyone.
    # Apple's Python reports its Xcode or CommandLineTools path; the /usr/bin shim survives an xcode-select switch.
    ok = python.startswith("/") and " " not in python and "/Developer/" not in python and _admin_owned(python, system)
    return python if ok else "/usr/bin/python3"


def host_files(system: str, python: str, binary: str = "") -> List[Tuple[Path, bytes, int]]:
    """(path, content, mode) for every file the host needs. With `binary`, Chrome runs that and no script is written."""
    folder = host_dir(system)
    script = folder / "unbound_host.py"
    if binary:
        files, target = [], Path(binary)
    elif system == "windows":
        launcher = folder / "unbound_host.bat"
        # The @ keeps cmd from echoing into Chrome's stream. Without a trusted Python, each user's own py runs it.
        py = f'py -3 "{script}" %*'
        bat = f'@if exist "{python}" ("{python}" "{script}" %*) else ({py})\r\n' if python else f"@{py}\r\n"
        files = [(script, HOST_SOURCE.encode("utf-8"), 0o644), (launcher, bat.encode("utf-8"), 0o644)]
        target = launcher
    else:
        files = [(script, f"#!{python}\n{HOST_SOURCE}".encode("utf-8"), 0o755)]
        target = script
    manifest = {
        "name": HOST_NAME,
        "description": "Unbound native messaging host",
        "path": str(target),
        "type": "stdio",
        "allowed_origins": [f"chrome-extension://{EXTENSION_ID}/"],
    }
    files.append((manifest_path(system), (json.dumps(manifest, indent=2) + "\n").encode("utf-8"), 0o644))
    return files


def _write_file(path: Path, data: bytes, mode: int) -> bool:
    """True when the file changed. Swapped in whole, so Chrome never starts a half-written host."""
    try:
        if path.read_bytes() == data:
            return False
    except OSError:
        pass
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        # A link planted at the temp name is removed, never followed: unlink, then O_EXCL creates afresh.
        if os.path.lexists(tmp):
            os.unlink(tmp)
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
    return True


def _windows_registry():
    import winreg
    return winreg, winreg.KEY_WOW64_64KEY


def _register_windows_host(add: bool) -> bool:
    """HKLM's default value for the host names its manifest. True when something changed."""
    winreg, view = _windows_registry()
    if not add:
        try:
            winreg.DeleteKeyEx(winreg.HKEY_LOCAL_MACHINE, WINDOWS_HOST_KEY, view, 0)
            return True
        except OSError:
            return False
    target = str(manifest_path("windows"))
    with winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, WINDOWS_HOST_KEY, 0,
                            winreg.KEY_READ | winreg.KEY_SET_VALUE | view) as key:
        try:
            if winreg.QueryValueEx(key, "")[0] == target:
                return False
        except OSError:
            pass
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, target)
    return True


def _lock_windows_host_dir(directory: Path) -> None:
    """Only SYSTEM and Administrators may write the host folder; users may read and run it. The reset drops any
    entry a user added to a folder made beforehand; /L acts on a link itself, never on where it points."""
    directory.mkdir(parents=True, exist_ok=True)
    for path in (directory.parent, directory):
        if _is_windows_link(path):
            raise OSError(f"{path} is a link")
    for args in (["/reset"], ["/inheritance:r", "/grant:r", "*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F",
                  "*S-1-5-32-545:(OI)(CI)RX"], ["/setowner", "*S-1-5-32-544"]):
        subprocess.run(["icacls", str(directory), *args, "/L"], capture_output=True, timeout=30, check=True)


def install_host(system: str, binary: str = "") -> bool:
    changed = False
    files = host_files(system, host_python(system), binary)
    # Chrome runs the binary as every user. _admin_owned covers the binary, its symlink target and every
    # folder above both, so a root-owned binary in a folder a user can write is refused too.
    if binary and not _admin_owned(binary, system):
        raise OSError(f"{binary} is not owned by root, or users can write to it")
    if system != "windows":
        # Chrome runs the host as every user, so a folder a user can write would let them swap it.
        for folder in {p.parent for p, _, _ in files}:
            folder.mkdir(mode=0o755, parents=True, exist_ok=True)
            if not _admin_owned(str(folder), system):
                raise OSError(f"{folder} is not owned by root, or users can write to it")
    else:
        _lock_windows_host_dir(host_dir(system))
    for path, data, mode in files:
        changed = _write_file(path, data, mode) or changed
    if system == "windows":
        changed = _register_windows_host(True) or changed
    return changed


def _merge_marker(system: str) -> Path:
    """Present only when this setup added the merge entry, so clear never drops one an admin set."""
    return host_dir(system) / "merge-list-added"


def remove_host(system: str) -> bool:
    changed = False
    for path in [p for p, _, _ in host_files(system, host_python(system))] + [_merge_marker(system)]:
        try:
            path.unlink()
            changed = True
        except FileNotFoundError:
            pass
    if system == "windows":
        changed = _register_windows_host(False) or changed
    try:
        host_dir(system).rmdir()
    except OSError:
        pass
    return changed


def _read_windows_policy() -> dict:
    winreg, view = _windows_registry()
    policies = {}
    for name in (FORCELIST, MERGE_LIST):
        try:
            with winreg.OpenKeyEx(winreg.HKEY_LOCAL_MACHINE, WINDOWS_POLICY_KEY + "\\" + name, 0,
                                  winreg.KEY_READ | view) as key:
                values, i = [], 0
                while True:
                    try:
                        value_name, data, _ = winreg.EnumValue(key, i)
                    except OSError:
                        break
                    values.append((int(value_name) if value_name.isdigit() else 0, data))
                    i += 1
            policies[name] = [data for _, data in sorted(values, key=lambda v: v[0])]
        except OSError:
            pass
    return policies


def _write_windows_policy(old: dict, new: dict) -> None:
    """Each list policy is a key of values named 1, 2, 3...; rewrite the ones that changed."""
    winreg, view = _windows_registry()
    for name in (FORCELIST, MERGE_LIST):
        if old.get(name) == new.get(name):
            continue
        path = WINDOWS_POLICY_KEY + "\\" + name
        with winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, path, 0,
                                winreg.KEY_READ | winreg.KEY_SET_VALUE | view) as key:
            while True:
                try:
                    winreg.DeleteValue(key, winreg.EnumValue(key, 0)[0])
                except OSError:
                    break
            for i, value in enumerate(new.get(name) or [], start=1):
                winreg.SetValueEx(key, str(i), 0, winreg.REG_SZ, value)
        if not new.get(name):
            try:
                winreg.DeleteKeyEx(winreg.HKEY_LOCAL_MACHINE, path, view, 0)
            except OSError:
                pass


def _read_policy_file(path: Path, system: str) -> dict:
    """{} when the file is missing. Raises on a file we can't parse, so it is never overwritten."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}
    data = plistlib.loads(raw) if system == "darwin" else json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a dictionary")
    return data


def _linux_policy_files() -> dict:
    """{path: policies} for every file Chrome reads in the managed folder, ours included."""
    files = {LINUX_POLICY: _read_policy_file(LINUX_POLICY, "linux")}
    folder = LINUX_POLICY.parent
    for path in folder.iterdir() if folder.is_dir() else []:
        if path != LINUX_POLICY and path.is_file():
            try:
                files[path] = _read_policy_file(path, "linux")
            except ValueError:
                pass  # Chrome skips a file it can't parse, and so do we
    return files


def _set_linux_policy(add: bool, merge_file: Optional[str]) -> Tuple[bool, Optional[Path]]:
    """(changed, file the merge entry was added to). For a key set in several files Chrome uses the one
    that sorts last, so our entry goes into that file; on clear it leaves every file."""
    files = _linux_policy_files()
    winner = {name: path for path in sorted(files) for name in (FORCELIST, MERGE_LIST) if name in files[path]}
    effective = {name: files[path][name] for name, path in winner.items()}
    updated = {}
    if add:
        new = apply_policy(effective, True)
        for name in (FORCELIST, MERGE_LIST):
            if new[name] != effective.get(name):
                path = winner.get(name, LINUX_POLICY)
                updated[path] = {**updated.get(path, files[path]), name: new[name]}
    else:
        for path, policies in files.items():
            # The merge entry leaves only the one file setup put it in; an admin's copy elsewhere stays.
            new = apply_policy(policies, False, drop_merge=str(path) == merge_file)
            if new != policies:
                updated[path] = new
    for path, policies in updated.items():
        if policies or path != LINUX_POLICY:
            _write_file(path, (json.dumps(policies, indent=2) + "\n").encode("utf-8"), 0o644)
        else:
            path.unlink()
    added = add and FORCELIST not in _as_list(effective.get(MERGE_LIST))
    return bool(updated), winner.get(MERGE_LIST, LINUX_POLICY) if added else None


def set_policy(system: str, add: bool) -> bool:
    """Adds or removes the force-install entry. True when the policy changed."""
    marker = _merge_marker(system)
    if system == "linux":
        # On Linux the marker names the managed file the merge entry went into.
        merge_file = (marker.read_text(encoding="utf-8").strip() or str(LINUX_POLICY)) if marker.exists() else None
        changed, merge_path = _set_linux_policy(add, merge_file)
        if merge_path:
            _write_file(marker, str(merge_path).encode("utf-8"), 0o644)
        return changed
    old = _read_windows_policy() if system == "windows" else _read_policy_file(MAC_POLICY, system)
    new = apply_policy(old, add, marker.exists())
    changed, added_merge = new != old, add and FORCELIST not in _as_list(old.get(MERGE_LIST))
    if changed and system == "windows":
        _write_windows_policy(old, new)
    elif changed:
        if new:
            _write_file(MAC_POLICY, plistlib.dumps(new), 0o644)
        else:
            MAC_POLICY.unlink()
        # cfprefsd caches managed preferences; restarting it makes the new file visible right away.
        subprocess.run(["killall", "cfprefsd"], capture_output=True, timeout=10)
    if added_merge:
        _write_file(marker, b"", 0o644)
    return changed


def _run_as_user(username, fn, *args):
    """fn(*args) in a child that dropped to `username`, so no root write follows a link the user planted."""
    try:
        info = pwd.getpwnam(username)
    except KeyError:
        return None
    r_fd, w_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(r_fd)
        try:
            os.setgroups([])
            os.setgid(info.pw_gid)
            os.setuid(info.pw_uid)
            os.environ["HOME"] = info.pw_dir
            os.write(w_fd, b"1" if fn(*args) else b"")
        finally:
            os._exit(0)
    os.close(w_fd)
    with os.fdopen(r_fd, "rb") as f:
        result = f.read()
    os.waitpid(pid, 0)
    return result == b"1"


def get_all_user_homes() -> List[Tuple[str, Path]]:
    system = _system()
    homes = []
    try:
        if system == "windows":
            users = Path(os.environ.get("SystemDrive", "C:") + "\\Users")
            for home in users.iterdir() if users.exists() else []:
                if home.is_dir() and home.name not in ("Public", "Default", "Default User", "All Users"):
                    homes.append((home.name, home))
            return homes
        # Any real login account: Chrome can run for one whose home is outside /Users or /home too.
        min_uid = 500 if system == "darwin" else 1000
        for user in pwd.getpwall():
            home = Path(user.pw_dir)
            if (user.pw_uid >= min_uid and user.pw_uid != 65534 and home != Path("/") and home.is_dir()
                    and user.pw_name not in ("Shared", "Guest", "nobody")):
                homes.append((user.pw_name, home))
    except Exception as e:
        debug_print(f"Could not list users: {e}")
    return homes


def _repair_user_ownership(username: str, home: Path) -> None:
    """Gives back to the user a ~/.unbound an earlier root run left root-owned, so the dropped write can reach it.
    Each step opens relative to the folder fd before it with O_NOFOLLOW, so a link at any step stops the walk."""
    try:
        info = pwd.getpwnam(username)
    except KeyError:
        return
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fds = []
    try:
        fds.append(os.open(str(home), flags | os.O_DIRECTORY))
        for name in (".unbound", "config.json"):
            fds.append(os.open(name, flags, dir_fd=fds[-1]))
            st = os.fstat(fds[-1])
            # A hard-linked file could be a root file linked in, so only a single-link file is handed over.
            if (stat.S_ISDIR(st.st_mode) or (stat.S_ISREG(st.st_mode) and st.st_nlink == 1)) and st.st_uid != info.pw_uid:
                os.fchown(fds[-1], info.pw_uid, info.pw_gid)
            if not stat.S_ISDIR(st.st_mode):
                break
    except OSError as e:
        debug_print(f"Stopped giving {home}/.unbound back to {username}: {e}")
    finally:
        for fd in fds:
            os.close(fd)


def _is_windows_link(path: Path) -> bool:
    try:
        return bool(getattr(os.lstat(path), "st_file_attributes", 0) & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT
    except FileNotFoundError:
        return False


def _kernel32():
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.GetFinalPathNameByHandleW.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
    k.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    k.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                              wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    k.CreateFileW.restype = wintypes.HANDLE
    k.CloseHandle.argtypes = (wintypes.HANDLE,)
    return k


def _handle_is(handle, path: str) -> bool:
    """Windows: the open handle is `path` itself, not something a junction or link points at."""
    import ctypes
    final = ctypes.create_unicode_buffer(32768)
    got = _kernel32().GetFinalPathNameByHandleW(handle, final, len(final), 0)
    name = final.value[4:] if final.value.startswith("\\\\?\\") else final.value
    return 0 < got < len(final) and os.path.normcase(name) == os.path.normcase(path)


def _opened_where_asked(fd: int, path: str) -> bool:
    import msvcrt
    return _handle_is(msvcrt.get_osfhandle(fd), path)


def _pin_windows_dir(path: str):
    """Windows: holds `path` open so it can't be renamed or swapped for a junction; raises if it isn't that folder."""
    import ctypes
    k = _kernel32()
    # Shares read and write but not delete, so nobody can rename or replace the folder until it is closed.
    h = k.CreateFileW(path, 0x80, 0x1 | 0x2, None, 3, 0x02000000, None)  # OPEN_EXISTING, BACKUP_SEMANTICS
    if h is None or h == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    if not _handle_is(h, path):
        k.CloseHandle(h)
        raise OSError(f"{path} is reached through a link")
    return h


def _write_config(home: Path, api_key: str, gateway_url: Optional[str]) -> bool:
    """Merges the device token into ~/.unbound/config.json, keeping what other tools wrote there."""
    config_dir = home / ".unbound"
    config_file = config_dir / "config.json"
    windows = _system() == "windows"
    pin = None
    try:
        # Windows writes as admin into a folder the user owns: a junction there could aim the write anywhere.
        if windows and (_is_windows_link(config_dir) or _is_windows_link(config_file)):
            raise OSError("~/.unbound or its config.json is a link")
        config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Only the home is resolved: an admin may have moved C:\Users, but the user owns what is inside it.
        expected_dir = os.path.join(os.path.realpath(home), ".unbound")
        if windows:
            # Pinned before the create, so O_CREAT can't make a file in a folder a junction swapped in.
            pin = _pin_windows_dir(expected_dir)
        # One handle for the read and the write, checked before either, so no swapped-in link is read or written.
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(str(config_file), flags, 0o600), "r+", encoding="utf-8") as f:
            expected = os.path.join(expected_dir, "config.json")
            if windows and not _opened_where_asked(f.fileno(), expected):
                raise OSError(f"{config_file} is reached through a link")
            # A second name on the file could be a protected file the user hard-linked in.
            if windows and os.fstat(f.fileno()).st_nlink > 1:
                raise OSError(f"{config_file} has other hard links")
            text = f.read()
            # Other tools' settings live here, so a file that isn't a JSON object is left alone, not replaced.
            config = json.loads(text) if text.strip() else {}
            if not isinstance(config, dict):
                raise ValueError(f"{config_file} is not a JSON object")
            config["device_token"] = api_key
            # No hook or CLI reads api_key any more, so a leftover one is dropped whoever wrote it.
            config.pop("api_key", None)
            if gateway_url:
                config["gateway_url"] = gateway_url
            f.seek(0)
            f.truncate()
            f.write(json.dumps(config, indent=2))
        return True
    except Exception as e:
        debug_print(f"Could not write {config_file}: {e}")
        return False
    finally:
        if pin is not None:
            _kernel32().CloseHandle(pin)


def write_config_for_all_users(api_key: str, gateway_url: Optional[str]) -> Tuple[int, int]:
    """(written, users)."""
    homes = get_all_user_homes()
    written = 0
    for username, home in homes:
        if _system() == "windows":
            ok = _write_config(home, api_key, gateway_url)
        else:
            _repair_user_ownership(username, home)
            ok = _run_as_user(username, _write_config, home, api_key, gateway_url)
        written += 1 if ok else 0
    return written, len(homes)


def _console_user() -> Optional[str]:
    try:
        uid = os.stat("/dev/console").st_uid
        return pwd.getpwuid(uid).pw_name if uid != 0 else None
    except (OSError, KeyError):
        return None


def _chrome_running(user: Optional[str]) -> bool:
    cmd = ["pgrep", "-x", CHROME_APP] + (["-u", user] if user else [])
    return subprocess.run(cmd, capture_output=True, timeout=10).returncode == 0


def _open_in_user_session(uid: int, user: str, cmd: List[str]) -> None:
    """Runs cmd as a one-shot job in the user's GUI session; an app started from root cannot reach their keychain."""
    label = "ai.getunbound.reopen-chrome"
    job = f"gui/{uid}/{label}"
    with tempfile.TemporaryDirectory() as tmp:
        plist = Path(tmp) / f"{label}.plist"
        plist.write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": cmd, "RunAtLoad": True}))
        subprocess.run(["launchctl", "bootout", job], capture_output=True, timeout=30)
        subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(plist)], capture_output=True, timeout=30)
    for _ in range(20):
        if _chrome_running(user):
            break
        time.sleep(0.5)
    subprocess.run(["launchctl", "bootout", job], capture_output=True, timeout=30)


def restart_chrome() -> bool:
    """Quits Chrome and opens it again with its tabs, so it installs the extension now. Never fails the setup."""
    later = "Chrome installs the extension the next time it restarts."
    if _system() != "darwin":
        print(later)
        return False
    try:
        prefix, user = [], None
        if os.geteuid() == 0:
            user = _console_user()
            if not user:
                print(later)
                return False
            prefix = ["launchctl", "asuser", str(pwd.getpwnam(user).pw_uid), "sudo", "-u", user]
        if not _chrome_running(user):
            return True
        debug_print("Restarting Chrome")
        subprocess.run(prefix + ["osascript", "-e", f'quit app "{CHROME_APP}"'], capture_output=True, timeout=30)
        for _ in range(20):
            if not _chrome_running(user):
                break
            time.sleep(0.5)
        else:
            print(later)
            return False
        reopen = ["/usr/bin/open", "-a", CHROME_APP, "--args", "--restore-last-session"]
        if user:
            _open_in_user_session(pwd.getpwnam(user).pw_uid, user, reopen)
        else:
            subprocess.run(reopen, capture_output=True, timeout=30)
        debug_print("Chrome restarted")
        return True
    except Exception as e:
        debug_print(f"Chrome restart failed: {e}")
        print(later)
        return False


def clear_setup() -> bool:
    if not check_admin_privileges():
        print("❌ This script requires administrator/root privileges")
        return False
    system = _system()
    ok, removed = True, False
    for label, step in (("Chrome policy", lambda: set_policy(system, False)),
                        ("native host", lambda: remove_host(system))):
        try:
            done = step()
            debug_print(f"Removed {label}" if done else f"{label}: nothing to remove")
            removed = removed or done
        except Exception as e:
            print(f"❌ Could not remove {label}: {e}")
            ok = False
    # Silent when nothing was installed, so a clear on a device without the extension prints nothing.
    if ok and removed:
        print("✅ Unbound extension removed")
    return ok


def _arg(args: List[str], name: str) -> Optional[str]:
    for i, arg in enumerate(args):
        if arg == name and i + 1 < len(args):
            return args[i + 1]
        if arg.startswith(name + "="):
            return arg.split("=", 1)[1]
    return None


def main():
    _stdout_never_raises()
    global DEBUG
    args = sys.argv[1:]
    DEBUG = "--debug" in args
    if "--clear" in args:
        return clear_setup()

    system = _system()
    if system not in ("darwin", "linux", "windows"):
        print(f"❌ Unsupported operating system: {system}")
        return False
    if not check_admin_privileges():
        print("❌ This script requires administrator/root privileges")
        print("   Please re-run with sudo, or from an elevated prompt on Windows.")
        return False

    # --api-key matches every installer here; UNBOUND_API_KEY keeps the token out of argv, ps and shell history.
    api_key = _arg(args, "--api-key") or os.environ.get("UNBOUND_API_KEY")
    if api_key:
        gateway = _arg(args, "--gateway-url")
        written, users = write_config_for_all_users(api_key, normalize_url(gateway) if gateway else None)
        if written < users:
            print(f"⚠️  Wrote ~/.unbound/config.json for {written} of {users} user(s)")
        else:
            debug_print(f"Device token written for {written} user(s)")

    try:
        install_host(system)
        debug_print(f"Native host installed: {manifest_path(system)}")
    except Exception as e:
        print(f"❌ Could not install the native host: {e}")
        return False

    try:
        changed = set_policy(system, True)
        debug_print("Chrome policy set")
    except Exception as e:
        print(f"❌ Could not set the Chrome policy: {e}")
        return False

    print("✅ Unbound extension installed")
    if changed:
        restart_chrome()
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
