#!/usr/bin/env python3
"""Machine-wide install of the Unbound Chrome extension and the native host it reads the device token through."""

import json
import os
import platform
import plistlib
import subprocess
import sys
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


def apply_policy(policies: dict, add: bool) -> dict:
    """A copy of `policies` with our force-install entry added or removed. Other entries stay as they are."""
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
    if not forced:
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


def host_python(system: str) -> str:
    """The interpreter running this setup, which the host then runs on."""
    python = sys.executable or ""
    if system == "windows":
        # pythonw has no stdin/stdout, and the host talks to Chrome over both.
        console = Path(python).with_name("python.exe")
        return str(console) if Path(python).name.lower() == "pythonw.exe" and console.is_file() else python
    # A shebang can't hold a space, and launchd's PATH has only /usr/bin for env to find.
    return python if python.startswith("/") and " " not in python else "/usr/bin/python3"


def host_files(system: str, python: str) -> List[Tuple[Path, bytes, int]]:
    """(path, content, mode) for every file the host needs."""
    folder = host_dir(system)
    script = folder / "unbound_host.py"
    if system == "windows":
        launcher = folder / "unbound_host.bat"
        # The @ keeps cmd from echoing the line into the stream Chrome reads.
        files = [(script, HOST_SOURCE.encode("utf-8"), 0o644),
                 (launcher, f'@"{python}" "{script}" %*\r\n'.encode("utf-8"), 0o644)]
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
        tmp.write_bytes(data)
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


def install_host(system: str) -> bool:
    changed = False
    for path, data, mode in host_files(system, host_python(system)):
        changed = _write_file(path, data, mode) or changed
    if system == "windows":
        changed = _register_windows_host(True) or changed
    return changed


def remove_host(system: str) -> bool:
    changed = False
    for path, _, _ in host_files(system, host_python(system)):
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


def set_policy(system: str, add: bool) -> bool:
    """Adds or removes the force-install entry. True when the policy changed."""
    if system == "windows":
        old = _read_windows_policy()
        new = apply_policy(old, add)
        if new != old:
            _write_windows_policy(old, new)
        return new != old
    path = MAC_POLICY if system == "darwin" else LINUX_POLICY
    old = _read_policy_file(path, system)
    new = apply_policy(old, add)
    if new == old:
        return False
    if new:
        data = plistlib.dumps(new) if system == "darwin" else (json.dumps(new, indent=2) + "\n").encode("utf-8")
        _write_file(path, data, 0o644)
    else:
        path.unlink()
    if system == "darwin":
        # cfprefsd caches managed preferences; restarting it makes the new file visible right away.
        subprocess.run(["killall", "cfprefsd"], capture_output=True, timeout=10)
    return True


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
                if home.is_dir() and home.name not in ("Public", "Default", "Default User", "All Users", "Administrator"):
                    homes.append((home.name, home))
            return homes
        root, min_uid = (Path("/Users"), 500) if system == "darwin" else (Path("/home"), 1000)
        for user in pwd.getpwall():
            home = Path(user.pw_dir)
            if user.pw_uid >= min_uid and root in home.parents and home.is_dir() and user.pw_name not in ("Shared", "Guest"):
                homes.append((user.pw_name, home))
    except Exception as e:
        debug_print(f"Could not list users: {e}")
    return homes


def _write_config(home: Path, api_key: str, gateway_url: Optional[str]) -> bool:
    """Merges the device token into ~/.unbound/config.json, keeping what other tools wrote there."""
    config_dir = home / ".unbound"
    config_file = config_dir / "config.json"
    try:
        config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            config = json.loads(config_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            config = {}
        if not isinstance(config, dict):
            config = {}
        config["device_token"] = api_key
        config["api_key"] = api_key  # read by older CLIs and hooks
        if gateway_url:
            config["gateway_url"] = gateway_url
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(str(config_file), flags, 0o600), "w", encoding="utf-8") as f:
            f.write(json.dumps(config, indent=2))
        return True
    except Exception as e:
        debug_print(f"Could not write {config_file}: {e}")
        return False


def write_config_for_all_users(api_key: str, gateway_url: Optional[str]) -> Tuple[int, int]:
    """(written, users)."""
    homes = get_all_user_homes()
    written = 0
    for username, home in homes:
        if _system() == "windows":
            ok = _write_config(home, api_key, gateway_url)
        else:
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
        print("\nRestarting Chrome...")
        subprocess.run(prefix + ["osascript", "-e", f'quit app "{CHROME_APP}"'], capture_output=True, timeout=30)
        for _ in range(20):
            if not _chrome_running(user):
                break
            time.sleep(0.5)
        else:
            print(later)
            return False
        subprocess.run(prefix + ["open", "-a", CHROME_APP, "--args", "--restore-last-session"],
                       capture_output=True, timeout=30)
        print("✅ Chrome restarted")
        return True
    except Exception as e:
        debug_print(f"Chrome restart failed: {e}")
        print(later)
        return False


def clear_setup() -> bool:
    print("=" * 60)
    print("Unbound Browser Extension - Clearing Setup")
    print("=" * 60)
    if not check_admin_privileges():
        print("❌ This script requires administrator/root privileges")
        return False
    system = _system()
    ok = True
    for label, step in (("Chrome policy", lambda: set_policy(system, False)),
                        ("native host", lambda: remove_host(system))):
        try:
            print(f"✅ Removed {label}" if step() else f"{label}: nothing to remove")
        except Exception as e:
            print(f"❌ Could not remove {label}: {e}")
            ok = False
    print("\nChrome removes the extension when it next reads its policy.")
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

    print("=" * 60)
    print("Unbound Browser Extension - Setup")
    print("=" * 60)
    system = _system()
    if system not in ("darwin", "linux", "windows"):
        print(f"❌ Unsupported operating system: {system}")
        return False
    if not check_admin_privileges():
        print("❌ This script requires administrator/root privileges")
        print("   Please re-run with sudo, or from an elevated prompt on Windows.")
        return False

    api_key = _arg(args, "--api-key")
    if api_key:
        gateway = _arg(args, "--gateway-url")
        written, users = write_config_for_all_users(api_key, normalize_url(gateway) if gateway else None)
        if written < users:
            print(f"⚠️  Wrote ~/.unbound/config.json for {written} of {users} user(s)")
        else:
            print(f"✅ Device token written for {written} user(s)")

    try:
        install_host(system)
        print(f"✅ Native host installed: {manifest_path(system)}")
    except Exception as e:
        print(f"❌ Could not install the native host: {e}")
        return False

    try:
        changed = set_policy(system, True)
        print("✅ Chrome force-installs the Unbound extension")
    except Exception as e:
        print(f"❌ Could not set the Chrome policy: {e}")
        return False

    print("\n" + "=" * 60)
    print("Setup Complete!")
    print("=" * 60)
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
