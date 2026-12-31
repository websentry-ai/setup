
#!/usr/bin/env python3

import base64
import os
import plistlib
import re
import stat
import shutil
import sys
import time
import platform
import subprocess
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Tuple, Optional, Dict, List
import threading
import hmac
import secrets
import http.server
import socketserver
import socket
import hashlib
import json
import shlex
import tempfile


SCRIPT_URL = "https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main/codex/hooks/unbound.py"
DEFAULT_GATEWAY_URL = "https://api.getunbound.ai"

BACKFILL_CHUNK_BYTES = 14 * 1024 * 1024
BACKFILL_TOOL_TYPE = "codex"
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
ROLLOUT_FILENAME_RE = re.compile(
    r'^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-'
    r'([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$'
)

DEBUG = False


def debug_print(message: str) -> None:
    """Print message only if DEBUG mode is enabled."""
    if DEBUG:
        print(f"[DEBUG] {message}")


def install_macos_certificates():
    """Run Python certificate installation command on macOS."""
    if platform.system().lower() != "darwin":
        return
    py_version = f"{sys.version_info.major}.{sys.version_info.minor}"
    cert_path = f"/Applications/Python {py_version}/Install Certificates.command"
    if os.path.exists(cert_path):
        subprocess.run([cert_path], capture_output=True)


def normalize_url(domain: str) -> str:
    domain = domain.strip()

    if domain.startswith("http://") or domain.startswith("https://"):
        url = domain
    else:
        url = f"https://{domain}"

    return url.rstrip('/')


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

        if var_name and line not in [l.rstrip() for l in lines]:
            lines.append(f"{line}\n")
            with open(file_path, "w", encoding="utf-8") as f:
                f.writelines(lines)
            return True

        return True
    except Exception as e:
        print(f"Failed to modify {file_path}: {e}")
        return False


def set_env_var_windows(var_name: str, value: str) -> bool:
    debug_print(f"Writing to user environment registry (Windows)")
    try:
        subprocess.run(["setx", var_name, value], check=True, capture_output=True)
        return True
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        print(f"Failed to set {var_name} on Windows: {e}")
        return False


def set_env_var_unix(var_name: str, value: str) -> bool:
    rc_file = get_shell_rc_file()
    if rc_file is None:
        return False

    debug_print(f"Writing to shell file: {rc_file}")
    export_line = f'export {var_name}="{value}"'
    return append_to_file(rc_file, export_line, var_name)


def set_env_var(var_name: str, value: str) -> Tuple[bool, str]:
    system = platform.system().lower()

    if system == "windows":
        success = set_env_var_windows(var_name, value)
        return (True, "Set for new terminals") if success else (False, "Failed")
    elif system in ["darwin", "linux"]:
        success = set_env_var_unix(var_name, value)
        if success:
            shell_name = "zsh" if "zsh" in os.environ.get("SHELL", "") else "bash"
            return True, f"Run 'source ~/.{shell_name}rc' or restart terminal"
        return False, "Failed"
    else:
        return False, f"Unsupported OS: {system}"


def remove_env_var_on_unix(var_name: str) -> str:
    """Remove an environment variable export line from the user's shell rc file.

    Returns "cleared", "not_found", or "failed".
    """
    rc_file = get_shell_rc_file()
    if rc_file is None:
        return "failed"
    try:
        if not rc_file.exists():
            return "not_found"
        with open(rc_file, "r", encoding="utf-8") as f:
            lines = f.readlines()
        new_lines = []
        removed = False
        export_prefix = f"export {var_name}="
        for line in lines:
            if line.strip().startswith(export_prefix):
                removed = True
                debug_print(f"Removing {var_name} from {rc_file}")
                continue
            new_lines.append(line)
        if removed:
            with open(rc_file, "w", encoding="utf-8") as f:
                f.writelines(new_lines)
            return "cleared"
        return "not_found"
    except Exception as e:
        print(f"Failed to modify {rc_file}: {e}")
        return "failed"


def remove_env_var_on_windows(var_name: str) -> str:
    """Remove a user environment variable on Windows.

    Returns "cleared", "not_found", or "failed".
    """
    try:
        query = subprocess.run(
            ["reg", "query", "HKCU\\Environment", "/V", var_name],
            capture_output=True,
        )
        if query.returncode != 0:
            return "not_found"
        subprocess.run(
            ["reg", "delete", "HKCU\\Environment", "/F", "/V", var_name],
            check=True,
            capture_output=True,
        )
        debug_print(f"Removed {var_name} from Windows registry")
        return "cleared"
    except subprocess.CalledProcessError:
        return "failed"
    except FileNotFoundError:
        print("'reg' command not found. Please remove the variable manually.")
        return "failed"


def remove_env_var(var_name: str) -> Tuple[str, str]:
    """Remove an environment variable permanently across OS platforms.

    Returns (status, message) where status is "cleared", "not_found", "failed",
    or "unsupported".
    """
    system = platform.system().lower()
    if system == "windows":
        return remove_env_var_on_windows(var_name), ""
    elif system in ["darwin", "linux"]:
        return remove_env_var_on_unix(var_name), ""
    else:
        return "unsupported", f"Unsupported OS: {system}"


def run_callback_server(frontend_url: str) -> Optional[Dict[str, any]]:
    result: Dict[str, any] = {"method": None, "path": None, "query": None, "headers": None, "body": None}
    done_evt = threading.Event()
    # The state also rides in the browser launch argv, so it stops blind port probes, not a local user reading ps.
    state = secrets.token_urlsafe(32)

    class CallbackHandler(http.server.BaseHTTPRequestHandler):
        def _finish(self, code: int = 200, message: bytes = b"Logged in successfully! You can close this tab.") -> None:
            try:
                self.send_response(code)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(message)))
                self.end_headers()
                self.wfile.write(message)
            except Exception:
                pass

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            query = dict(urllib.parse.parse_qsl(parsed.query))
            if parsed.path != "/callback" or not hmac.compare_digest(query.get("state", "").encode(), state.encode()):
                self._finish(code=400, message=b"Invalid callback.")
                return
            result["method"] = "GET"
            result["path"] = self.path
            result["query"] = query
            result["headers"] = {k: v for k, v in self.headers.items()}
            result["body"] = None
            if "error" in query:
                self._finish(code=400, message=f"Setup failed: {query['error'][:200]}\nPlease try again or contact support.".encode())
            else:
                self._finish()
            done_evt.set()

        def log_message(self, format: str, *args) -> None:
            return

    class _CallbackServer(socketserver.TCPServer):
        allow_reuse_address = True

    try:
        httpd = _CallbackServer(("127.0.0.1", 0), CallbackHandler)
        port = httpd.server_address[1]
        callback_url = f"http://127.0.0.1:{port}/callback?state={state}"

        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()

        encoded_callback = urllib.parse.quote(callback_url, safe="")
        target_url = f"{frontend_url.rstrip('/')}/automations/api-key-callback?callback_url={encoded_callback}&app_type=codex"
        webbrowser.open(target_url)
        print("Opening browser...")
        print("If browser doesn't open automatically, open this link:")
        print(target_url)
        print("Waiting for authentication...")

        try:
            if not done_evt.wait(timeout=300):
                print("Timed out waiting for authentication (5 minutes). Please re-run setup.")
                return None
        finally:
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:
                pass

        return result
    except Exception as e:
        print(f"Failed to run callback server: {e}")
        return None


def write_unbound_config(api_key: str, urls: dict = None) -> bool:
    """Write API key to ~/.unbound/config.json (shared with unbound-cli)."""
    config_dir = Path.home() / ".unbound"
    config_file = config_dir / "config.json"
    try:
        if platform.system().lower() == "windows":
            config_dir.mkdir(parents=True, exist_ok=True)
        else:
            config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(config_dir, 0o700)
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
        fd = os.open(str(config_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(json.dumps(config, indent=2))
        return True
    except Exception as e:
        print(f"Could not write config: {e}")
        return False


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


def remove_gateway_artifacts() -> None:
    """Remove OPENAI_API_KEY env var and openai_base_url from ~/.codex/config.toml (leftover from gateway setup)."""
    # Remove OPENAI_API_KEY env var
    try:
        remove_env_var("OPENAI_API_KEY")
        debug_print("Removed OPENAI_API_KEY env var")
    except Exception as e:
        debug_print(f"Failed to remove OPENAI_API_KEY: {e}")

    # Remove openai_base_url from config.toml
    config_path = Path.home() / ".codex" / "config.toml"
    if config_path.exists():
        try:
            with open(config_path, 'r', encoding='utf-8') as f:
                lines = f.readlines()
            new_lines = [l for l in lines if not l.strip().startswith('openai_base_url')]
            if len(new_lines) != len(lines):
                with open(config_path, 'w', encoding='utf-8') as f:
                    f.writelines(new_lines)
                debug_print(f"Removed openai_base_url from {config_path}")
        except Exception as e:
            debug_print(f"Failed to update {config_path}: {e}")


def rewrite_gateway_url_in_file(path: Path, gateway_url: str) -> None:
    """Replace the hardcoded default gateway URL inside a downloaded unbound.py."""
    if not gateway_url or gateway_url == DEFAULT_GATEWAY_URL:
        return
    # Raises on failure: download_file must never swap in a half-rewritten hook.
    text = path.read_text(encoding="utf-8")
    new_text = text.replace(f'"{DEFAULT_GATEWAY_URL}"', json.dumps(gateway_url))
    if new_text != text:
        path.write_text(new_text, encoding="utf-8")


def setup_hooks(gateway_url: str = DEFAULT_GATEWAY_URL):
    hooks_dir = Path.home() / ".codex" / "hooks"
    script_path = hooks_dir / "unbound.py"

    if not download_file(SCRIPT_URL, script_path, gateway_url):
        return False

    try:
        current_mode = script_path.stat().st_mode
        os.chmod(script_path, current_mode | 0o111)
    except Exception:
        pass

    return True


def _command_targets_hook(command: str, target: Path) -> bool:
    if not isinstance(command, str) or not command:
        # A non-string command is not ours; the checks below would raise on it.
        return False
    try:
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


def configure_codex_hooks() -> bool:
    hooks_path = Path.home() / ".codex" / "hooks.json"

    try:
        if hooks_path.exists():
            with open(hooks_path, 'r', encoding='utf-8') as f:
                config = json.load(f)
        else:
            config = {}
            hooks_path.parent.mkdir(parents=True, exist_ok=True)

        script_path = Path.home() / ".codex" / "hooks" / "unbound.py"
        is_windows = platform.system().lower() == "windows"

        # On Windows, invoke via `py -3` (falling back to `python`) and quote
        # the path so spaces in C:\Users\<name>\ paths don't break parsing.
        if is_windows:
            launcher = "py -3" if shutil.which("py") else "python"
            hook_command = f'{launcher} "{script_path}"'
        else:
            hook_command = str(script_path)

        hooks_config = {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": hook_command,
                            "timeout": 15000
                        }
                    ]
                }
            ],
            "PostToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": hook_command,
                            "timeout": 60
                        }
                    ]
                }
            ],
            "UserPromptSubmit": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": hook_command,
                            "timeout": 60
                        }
                    ]
                }
            ],
            "Stop": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": hook_command,
                            "timeout": 60
                        }
                    ]
                }
            ],
            "SessionStart": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": hook_command,
                            "timeout": 60
                        }
                    ]
                }
            ]
        }

        if "hooks" not in config:
            config["hooks"] = {}

        for event, new_config in hooks_config.items():
            if event in config["hooks"]:
                existing_config = config["hooks"][event]

                our_hook_exists = False
                for existing_item in existing_config:
                    if isinstance(existing_item, dict):
                        # .get's default only covers a missing key, so a
                        # scalar would be iterated and raise, aborting the
                        # merge and leaving our hook unregistered.
                        existing_hooks = existing_item.get("hooks")
                        for hook in existing_hooks if isinstance(existing_hooks, list) else []:
                            if not isinstance(hook, dict):
                                continue
                            existing_cmd = hook.get("command", "")
                            if _command_targets_hook(existing_cmd, script_path):
                                our_hook_exists = True
                                break

                if not our_hook_exists:
                    config["hooks"][event].extend(new_config)
            else:
                config["hooks"][event] = new_config

        with open(hooks_path, 'w', encoding='utf-8') as f:
            json.dump(config, f, indent=2)

        return True

    except json.JSONDecodeError as e:
        print(f"Failed to parse existing hooks.json: {e}")
        print("   Please check your hooks.json file for syntax errors")
        return False
    except Exception as e:
        print(f"Failed to configure hooks: {e}")
        return False


def remove_hooks_from_config() -> str:
    """Remove the unbound hooks from hooks.json.

    Returns "cleared", "not_found", or "failed".
    """
    hooks_path = Path.home() / ".codex" / "hooks.json"
    script_path = Path.home() / ".codex" / "hooks" / "unbound.py"

    if not hooks_path.exists():
        return "not_found"

    def _is_unbound(cmd: str) -> bool:
        return _command_targets_hook(cmd, script_path)

    try:
        with open(hooks_path, 'r', encoding='utf-8') as f:
            config = json.load(f)

        if "hooks" not in config:
            return "not_found"

        modified = False
        for event in list(config["hooks"].keys()):
            event_config = config["hooks"][event]
            if not isinstance(event_config, list):
                # Nothing of ours can be registered in a non-list; skip it rather than raise.
                continue
            new_config = []
            for item in event_config:
                # Empty `hooks` reads as [] (item dropped); a truthy non-list is kept, not iterated.
                if isinstance(item, dict) and isinstance(item.get("hooks") or [], list):
                    hooks = item.get("hooks") or []
                    new_hooks = [h for h in hooks
                                 if not isinstance(h, dict)
                                 or not _is_unbound(h.get("command", ""))]
                    if new_hooks != hooks:
                        modified = True
                        debug_print(f"Removed unbound hook from {event}")
                    if new_hooks:
                        item["hooks"] = new_hooks
                        new_config.append(item)
                else:
                    new_config.append(item)
            if new_config:
                config["hooks"][event] = new_config
            else:
                del config["hooks"][event]
                modified = True

        if not config["hooks"]:
            del config["hooks"]

        if modified:
            with open(hooks_path, 'w', encoding='utf-8') as f:
                json.dump(config, f, indent=2)
            return "cleared"
        return "not_found"
    except Exception as e:
        print(f"Failed to update hooks.json: {e}")
        return "failed"


# A FIFO would hang provisioning and an oversized file would exhaust memory, so the read
# is capped and restricted to a regular file.
_HOOKS_JSON_MAX_BYTES = 4 * 1024 * 1024


def _hooks_still_registered(hooks_path):
    """True when hooks.json still registers a command, False when none does, None when that
    cannot be determined. The feature flag is one switch over every hook a user has, so
    clearing it while somebody else's entry remains turns their tooling off; None keeps the
    flag and marks the uninstall incomplete rather than guessing either way. Call this only
    after our own entries have been stripped."""
    try:
        fd = os.open(str(hooks_path),
                     os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    except FileNotFoundError:
        return False
    except OSError:
        return None  # includes a symlink refused by O_NOFOLLOW
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _HOOKS_JSON_MAX_BYTES:
            os.close(fd)
            return None
    except OSError:
        os.close(fd)
        return None
    try:
        handle = os.fdopen(fd, 'r', encoding='utf-8')
    except OSError:
        os.close(fd)
        return None
    try:
        with handle as f:
            config = json.load(f)
    except (OSError, ValueError):
        return None
    events = config.get('hooks')
    if not isinstance(events, dict):
        return False
    for entries in events.values():
        for item in entries if isinstance(entries, list) else []:
            if isinstance(item, dict) and item.get('hooks'):
                return True
    return False


def disable_codex_hooks_feature_status() -> str:
    """Remove the hooks feature flag, in either spelling, from ~/.codex/config.toml.

    Returns "cleared", "not_found", or "failed".
    """
    config_path = Path.home() / ".codex" / "config.toml"
    if not config_path.exists():
        return "not_found"
    registered = _hooks_still_registered(Path.home() / ".codex" / "hooks.json")
    if registered is None:
        print("could not read hooks.json; hooks feature flag left set")
        return "failed"
    if registered:
        debug_print("hooks feature flag kept: other hooks are still registered")
        return "not_found"
    try:
        with open(config_path, 'r', encoding='utf-8') as f:
            lines = f.readlines()
        new_lines = _strip_hooks_flags(lines)
        if len(new_lines) == len(lines):
            return "not_found"
        # The strip drops only our anchored flag line and _config_lines already skips multi-line
        # values, so the result is valid TOML. _write_is_safe needs tomllib (3.11+) and otherwise
        # refuses any multi-line config — which left the flag unremovable — so gate it on tomllib.
        if tomllib is not None and not _write_is_safe(''.join(new_lines), False):
            return "failed"
        with open(config_path, 'w', encoding='utf-8') as f:
            f.writelines(new_lines)
        debug_print("Removed hooks feature flag from config.toml")
        return "cleared"
    except Exception as e:
        print(f"Failed to remove hooks feature flag: {e}")
        return "failed"



def _clear_path(path: Path, label: str) -> str:
    if not path.exists():
        return "not_found"
    try:
        path.unlink()
        debug_print(f"Removed {path}")
        return "cleared"
    except Exception as e:
        print(f"Failed to clear {label}: {e}")
        return "failed"


def _config_has_key(home_dir: Optional[Path] = None) -> bool:
    try:
        cfg = json.loads(((home_dir or Path.home()) / ".unbound" / "config.json").read_text(encoding="utf-8"))
        return bool(cfg.get("device_token"))
    except Exception:
        return False


# Temporary: removes the per-tool key env var older installs wrote. Delete once fleets have re-run setup.
def remove_legacy_key_env() -> None:
    try:
        remove_env_var("UNBOUND_CODEX_API_KEY")
        # The env copy goes only once config.json holds the key, so a failed config write never strands the hooks.
        if _config_has_key():
            remove_env_var("UNBOUND_DEVICE_TOKEN")
    except Exception:
        pass


# Other Unbound tools' hook dirs; the shared UNBOUND_DEVICE_TOKEN stays while any of them holds a hook.
OTHER_HOOK_DIRS = (
    "~/.claude", "~/.cursor", "~/.copilot", "~/.augment",
    "/Library/Application Support/ClaudeCode", "/etc/claude-code", "%ProgramFiles%/ClaudeCode",
    "/Library/Application Support/Cursor", "/etc/cursor", "%ProgramData%/Cursor",
    "/etc/augment", "%ProgramData%/Augment",
)


def device_token_in_use() -> bool:
    dirs = (Path(os.path.expandvars(os.path.expanduser(d))) for d in OTHER_HOOK_DIRS)
    # A relative path is another OS's entry (/etc on Windows, an unexpanded %VAR% elsewhere).
    return any(p.is_absolute() and (p / "hooks" / "unbound.py").exists() for p in dirs)


def clear_setup() -> bool:
    """Undo all changes made by the setup script."""
    print("=" * 60)
    print("Codex Hooks - Clearing Setup")
    print("=" * 60)

    any_cleared = False
    any_failed = False

    status, _ = remove_env_var("UNBOUND_CODEX_API_KEY")
    if status == "cleared":
        any_cleared = True
    elif status not in ("cleared", "not_found"):
        print("Failed to clear API_KEY")
        any_failed = True
    if not device_token_in_use():
        status, _ = remove_env_var("UNBOUND_DEVICE_TOKEN")
        if status == "cleared":
            any_cleared = True
        elif status != "not_found":
            print("Failed to clear UNBOUND_DEVICE_TOKEN")
            any_failed = True

    _r = _clear_path(Path.home() / ".codex" / "hooks" / "unbound.py", "Codex unbound.py hook")
    if _r == "cleared":
        any_cleared = True
    elif _r == "failed":
        any_failed = True

    for extra in (
        Path.home() / ".codex" / "hooks" / "unbound-setup.py",
        Path.home() / ".codex" / "hooks" / ".last_updated",
    ):
        _r = _clear_path(extra, str(extra))
        if _r == "cleared":
            any_cleared = True
        elif _r == "failed":
            any_failed = True

    hooks_status = remove_hooks_from_config()
    if hooks_status == "cleared":
        any_cleared = True
    elif hooks_status == "failed":
        print("Failed to clear Unbound hooks in hooks.json")
        any_failed = True

    feature_status = disable_codex_hooks_feature_status()
    if feature_status == "cleared":
        any_cleared = True
    elif feature_status == "failed":
        print("Failed to clear hooks feature flag")
        any_failed = True

    if any_cleared:
        print("Cleared")
    elif not any_failed:
        print("API_KEY not set, nothing to clear")

    print("\n" + "=" * 60)
    print("Clear Complete!")
    print("=" * 60)
    return not any_failed


_HOOKS_FLAG_RE = re.compile(r'^(codex_hooks|hooks)\s*=')


# TOML spells this header several ways and allows a trailing comment. Missing one both
# strips the wrong lines and appends a second [features], which TOML rejects outright.
_FEATURES_HEADER_RE = re.compile(r'^\[\s*(?:features|"features"|\'features\')\s*\]\s*(#.*)?$')

# features as an inline table cannot take an appended header without redefining it.
_FEATURES_INLINE_RE = re.compile(r'^features\s*=\s*\{(.*?)\}\s*(#.*)?$')


def _is_features_header(stripped) -> bool:
    return bool(_FEATURES_HEADER_RE.match(stripped))


def _features_hooks_flags(lines):
    """The hooks feature flag lines present inside [features], in either spelling. Scoped to
    that table: a hooks key in some other table is not this flag and must not be read as one."""
    found, in_features = [], False
    for stripped in _config_lines(lines):
        if stripped is None:
            continue
        if stripped.startswith('['):
            in_features = _is_features_header(stripped)
            continue
        if in_features and _HOOKS_FLAG_RE.match(stripped):
            found.append(stripped)
    return found


try:
    import tomllib
except ImportError:  # system python older than 3.11
    tomllib = None


def _write_is_safe(text, want_enabled) -> bool:
    """Whether text is a config Codex can load with the flag in the intended state. Every
    edit is checked against this before it reaches disk, so a line-scan mistake is discarded
    rather than written."""
    if tomllib is None:
        # No parser to check the result with, so only edit files without the constructs the
        # line scan can misread. A config left alone beats a config written blind.
        if '"""' in text or "'''" in text:
            return False
        depth = 0
        for line in text.splitlines():
            _, extra = _scan_code(line)
            depth += extra
            if depth:
                return False  # a multi-line array
        return True
    try:
        features = tomllib.loads(text).get('features')
    except Exception:
        return False
    if features is None:
        features = {}
    if not isinstance(features, dict) or 'codex_hooks' in features:
        return False
    return features.get('hooks') is True if want_enabled else 'hooks' not in features


def _find_delim(text, delim, start=0) -> int:
    """Index of the closing delimiter, skipping backslash escapes. A backslash consumes the
    character after it, so an escaped quote can never be read as part of a terminator.
    Multi-line literal strings take no escapes, so only the basic form needs the walk."""
    if delim != '"""':
        return text.find(delim, start)
    i, n = start, len(text)
    while i < n:
        if text[i] == '\\':
            i += 2
            continue
        if text.startswith(delim, i):
            return i
        i += 1
    return -1


def _inline_with_flag(stripped):
    """An inline features table rewritten to carry hooks = true, or None when its values are
    too complex to split on commas. Refusing there keeps a user from opting out of enforcement
    by writing the table inline, without risking their values."""
    match = _FEATURES_INLINE_RE.match(stripped)
    if not match:
        return None
    inner = match.group(1)
    if any(ch in inner for ch in '"\'{}[]'):
        return None
    entries = [part.strip() for part in inner.split(',')]
    entries = [part for part in entries if part and not _HOOKS_FLAG_RE.match(part)]
    entries.append('hooks = true')
    comment = match.group(2)
    return 'features = { ' + ', '.join(entries) + ' }' + ('  ' + comment if comment else '') + '\n'


def _scan_code(text):
    """(unclosed multi-line delimiter, net bracket depth change) for the code on one line.
    Brackets and quotes inside comments or strings are not counted, and the same-line close
    of a triple-quoted value skips escapes so it cannot end on an escaped quote."""
    i, n, depth = 0, len(text), 0
    while i < n:
        ch = text[i]
        if ch == '#':
            break
        if text.startswith('"""', i) or text.startswith("'''", i):
            delim = text[i:i + 3]
            end = _find_delim(text, delim, i + 3)
            if end == -1:
                return delim, depth
            i = end + 3
            continue
        if ch == '"':
            i += 1
            while i < n:
                if text[i] == '\\':
                    i += 2
                    continue
                if text[i] == '"':
                    i += 1
                    break
                i += 1
            continue
        if ch == "'":
            end = text.find("'", i + 1)
            if end == -1:
                break
            i = end + 1
            continue
        if ch == '[':
            depth += 1
        elif ch == ']':
            depth -= 1
        i += 1
    return None, depth


def _config_lines(lines):
    """Yield each line stripped, or None for anything that is not a statement of its own:
    the interior of a multi-line string and the continuation lines of a multi-line array.
    Either one can hold text that looks like a table header or like our flag."""
    delim, depth = None, 0
    for line in lines:
        if delim is not None:
            yield None
            end = _find_delim(line, delim)
            if end == -1:
                continue
            delim, extra = _scan_code(line[end + 3:])
            depth += extra
            continue
        if depth > 0:
            yield None
            delim, extra = _scan_code(line)
            depth += extra
            continue
        yield line.strip()
        delim, extra = _scan_code(line)
        depth += extra


def _strip_hooks_flags(lines):
    """Drop the hooks feature flag from [features], in either spelling. Matching is anchored
    and scoped to that table so [hooks.state] and its entries are left alone."""
    out, in_features = [], False
    for line, stripped in zip(lines, _config_lines(lines)):
        if stripped is None:
            out.append(line)
            continue
        if stripped.startswith('['):
            in_features = _is_features_header(stripped)
            out.append(line)
            continue
        if in_features and _HOOKS_FLAG_RE.match(stripped):
            continue
        out.append(line)
    return out


def enable_codex_hooks_feature() -> bool:
    """Enable the hooks feature flag in ~/.codex/config.toml.

    Codex renamed this flag from codex_hooks to hooks and warns on every start while the old
    spelling is present, so an existing one is replaced rather than left beside the new one."""
    config_path = Path.home() / ".codex" / "config.toml"
    try:
        config_path.parent.mkdir(parents=True, exist_ok=True)

        lines = []
        if config_path.exists():
            with open(config_path, 'r', encoding='utf-8') as f:
                lines = f.readlines()

        # Covers the inline spelling too, so a daily re-run does not rewrite a config that is
        # already correct.
        if tomllib is not None and _write_is_safe(''.join(lines), True):
            debug_print("hooks feature flag already enabled")
            return True

        # Already correct only when [features] holds exactly the current spelling. A hooks key
        # in another table is an unrelated setting and must not be read as this flag.
        if _features_hooks_flags(lines) == ['hooks = true']:
            debug_print("hooks feature flag already enabled")
            return True

        lines = _strip_hooks_flags(lines)
        features_idx = None
        for i, stripped in enumerate(_config_lines(lines)):
            if stripped is not None and _is_features_header(stripped):
                features_idx = i
                break

        if features_idx is not None:
            lines.insert(features_idx + 1, 'hooks = true\n')
        else:
            merged = False
            for i, stripped in enumerate(_config_lines(lines)):
                if stripped is None:
                    continue
                if stripped.startswith('['):
                    break  # an inline features table is a top-level key, not a nested one
                rewritten = _inline_with_flag(stripped)
                if rewritten:
                    lines[i] = rewritten
                    merged = True
                    break
                if _FEATURES_INLINE_RE.match(stripped):
                    print("features is an inline table in config.toml; add hooks = true to it manually")
                    return False
            if not merged:
                if lines and not lines[-1].endswith('\n'):
                    lines.append('\n')
                lines.append('\n[features]\nhooks = true\n')

        if not _write_is_safe(''.join(lines), True):
            print("could not enable hooks in config.toml without breaking it; left unchanged")
            return False
        with open(config_path, 'w', encoding='utf-8') as f:
            f.writelines(lines)

        debug_print("Enabled hooks feature flag in config.toml")
        return True
    except Exception as e:
        debug_print(f"Failed to enable hooks feature: {e}")
        return False


def disable_codex_hooks_feature() -> None:
    """Remove the hooks feature flag, in either spelling, from ~/.codex/config.toml.
    Preserves the [features] section and any other flags within it."""
    config_path = Path.home() / ".codex" / "config.toml"
    if not config_path.exists():
        return
    if _hooks_still_registered(Path.home() / ".codex" / "hooks.json") is not False:
        debug_print("hooks feature flag kept: other hooks are still registered or unreadable")
        return
    try:
        with open(config_path, 'r', encoding='utf-8') as f:
            lines = f.readlines()

        new_lines = _strip_hooks_flags(lines)
        # Parser check is best-effort — skipped without tomllib so an older Python still clears it.
        if len(new_lines) != len(lines) and (tomllib is None or _write_is_safe(''.join(new_lines), False)):
            with open(config_path, 'w', encoding='utf-8') as f:
                f.writelines(new_lines)
            debug_print("Removed hooks feature flag from config.toml")
    except Exception as e:
        debug_print(f"Failed to remove hooks feature flag: {e}")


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


def detect_install_state() -> str:
    """User-level install state (informational): 'persisted' if this tool's
    Unbound setup already exists on this device, else 'fresh'. User-level setups
    are never tamper-eligible, so 'tampered' is never reported."""
    try:
        return "persisted" if (Path.home() / ".codex" / "hooks" / "unbound.py").exists() else "fresh"
    except Exception as e:
        debug_print(f"detect_install_state failed: {e}")
        return "fresh"


def get_managed_settings_dir() -> Path:
    """Codex's system config folder. A hooks.json here is a managed hook: codex runs it for every user
    without asking them to trust it."""
    system = platform.system().lower()
    if system in ("darwin", "linux"):
        return Path("/etc/codex")
    elif system == "windows":
        return Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "OpenAI" / "Codex"
    raise OSError(f"Unsupported operating system: {system}")


_MANAGED_HOOKS_ONLY_RE = re.compile(r'^[ \t]*["\']?allow_managed_hooks_only["\']?[ \t]*=[ \t]*true\b', re.MULTILINE)


def _json_strings(value) -> List[str]:
    if isinstance(value, str):
        return [value]
    items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else []
    return [s for item in items for s in _json_strings(item)]


def managed_hooks_only() -> Optional[str]:
    """Where codex is set to run only managed hooks, so a user-level hook never runs; else None."""
    if platform.system().lower() == "windows":
        system_dir = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "OpenAI" / "Codex"
    else:
        system_dir = Path("/etc/codex")
    codex_home = Path(os.environ.get("CODEX_HOME", "").strip() or Path.home() / ".codex")
    for path in (system_dir / "requirements.toml", codex_home / "cloud-config-bundle-cache.json",
                 Path("/Library/Managed Preferences/com.openai.codex.plist")):
        try:
            if path.suffix == ".plist":
                with open(path, "rb") as f:
                    texts = [base64.b64decode(plistlib.load(f).get("requirements_toml_base64", "")).decode("utf-8")]
            elif path.suffix == ".json":
                texts = _json_strings(json.loads(path.read_text(encoding="utf-8")))  # TOML lives in JSON strings
            else:
                texts = [path.read_text(encoding="utf-8", errors="replace")]
            if any(_MANAGED_HOOKS_ONLY_RE.search(t.lstrip("\ufeff")) for t in texts):
                return str(path)
        except Exception:
            continue
    return None


def check_enterprise_hooks_conflict() -> bool:
    """True if an Unbound MDM (managed) setup already exists for Codex on this
    device. User-level setup must not run alongside it — the managed config
    already enforces Unbound for every user, so a second user-level install would
    make every hook fire twice. Read-only; fails open (False) on any error."""
    try:
        managed_dir = get_managed_settings_dir()
        if (managed_dir / "hooks" / "unbound.py").exists():
            return True
        hooks_json = managed_dir / "hooks.json"
        # The binary's managed install has no script, only our command in hooks.json.
        text = hooks_json.read_text(encoding="utf-8", errors="replace") if hooks_json.is_file() else ""
        return "/opt/unbound/" in text and "unbound-hook" in text
    except Exception as e:
        print(f"Warning: could not check for an MDM install ({e!r}); continuing with user-level setup.")
        return False


def hook_script_hash(script_path) -> Optional[str]:
    """sha256 of the hook script this run installed, so the backend can tell which
    hook version a device is running. None when absent or unreadable."""
    try:
        return hashlib.sha256(Path(script_path).read_bytes()).hexdigest()
    except Exception:
        return None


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
    return _saved_nscurl_switch(Path.home())[1]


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


def notify_setup_complete(api_key: str, tool_type: str, backend_url: str = "https://backend.getunbound.ai", install_state: Optional[str] = None, serial_number: Optional[str] = None,
                          hook_hash: Optional[str] = None, install_mode: Optional[str] = None):
    """Notify backend that tool setup completed. Never fails the setup."""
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
        data = json.dumps(body)
        answer, seconds = _nscurl_first(url, "POST", {"X-API-KEY": api_key, "Content-Type": "application/json"},
                                        data.encode(), 10, once=True)
        answer or subprocess.run(
            ["curl", "-fsSL", "-X", "POST",
             "-H", f"X-API-KEY: {api_key}",
             "-H", "Content-Type: application/json",
             "--data-binary", "@-", url],
            input=data.encode(),
            capture_output=True,
            timeout=seconds,
        )
        debug_print("Setup completion notification sent")
    except Exception as e:
        debug_print(f"Could not notify backend: {e}")


def _backfill_session_id_from_filename(transcript_path: Path) -> Optional[str]:
    # Only `rollout-<isots>-<uuid>.jsonl` — never a generic stem fallback.
    m = ROLLOUT_FILENAME_RE.match(transcript_path.stem)
    return m.group(1) if m else None


def _backfill_collect_session(transcript_path: Path) -> Optional[Dict]:
    """Read a transcript and return {session_id, entries} for server-side parsing.
    The client only JSON-decodes lines and resolves a session id (preferring
    the session_meta payload, falling back to the rollout filename UUID). All
    semantic parsing happens server-side in
    webapp.services.coding_tools_backfill_service."""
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
                if not session_id:
                    sid = entry.get('sessionId') or entry.get('session_id')
                    payload = entry.get('payload')
                    if not sid and isinstance(payload, dict):
                        sid = payload.get('id') or payload.get('session_id')
                    if sid:
                        session_id = sid
    except (OSError, UnicodeDecodeError):
        return None
    except Exception:
        return None

    # session_meta absent → recover from rollout-<ts>-<uuid>.jsonl filename only;
    # never fall back to a generic stem.
    if not session_id:
        session_id = _backfill_session_id_from_filename(transcript_path)

    if not session_id or not entries:
        return None
    return {'session_id': session_id, 'entries': entries}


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


def _backfill_upload_chunk(api_key: str, backend_url: str, sessions: List[Dict],
                           force: bool = False) -> bool:
    payload = {'tool_type': BACKFILL_TOOL_TYPE, 'sessions': sessions}
    if force:
        # Marks this upload as the org's requested re-walk. The server still checks the
        # request itself, so this only narrows what force applies to; it cannot grant it.
        payload['force'] = True
    payload_bytes = json.dumps(payload).encode('utf-8')

    auth_headers = _backfill_edr_headers({
        'Authorization': f'Bearer {api_key}',
        'Content-Type': 'application/json',
    })

    chunk_started = time.time()

    def put_seconds_left() -> int:
        return int(BACKFILL_PUT_MAX_SECONDS - (time.time() - chunk_started))

    for _ in range(BACKFILL_PUT_ATTEMPTS):
        if put_seconds_left() < BACKFILL_PUT_MIN_SECONDS:
            debug_print("S3 PUT not retried: the chunk's time is used up")
            return False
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
            return False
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


def _backfill_state_path(home: Path) -> Path:
    return home / '.codex' / 'hooks' / BACKFILL_STATE_FILE


def _backfill_read_cutoff(home: Path) -> float:
    """mtime cutoff for transcript selection: the last successful backfill when
    cached (so cron reruns only seed sessions touched since), else 30 days ago."""
    default_cutoff = time.time() - (BACKFILL_MAX_AGE_DAYS * 86400)
    try:
        last = float(_backfill_state_path(home).read_text().strip())
    except (OSError, ValueError):
        return default_cutoff
    # Ignore corrupt or future timestamps (clock skew).
    if last <= 0 or last > time.time():
        return default_cutoff
    return last


def _backfill_write_cutoff(home: Path, ts: float) -> None:
    # Write via temp + atomic replace so an overlapping cron run never reads a
    # half-written timestamp.
    try:
        path = _backfill_state_path(home)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / f'{path.name}.{os.getpid()}.tmp'
        tmp.write_text(str(ts))
        os.replace(tmp, path)
    except OSError as e:
        debug_print(f"failed to persist backfill timestamp: {e}")


def _backfill_iter_transcripts(root: Path, cutoff_mtime: float):
    # Skip hidden, symlinked, oversized (50MB cap), or files older than cutoff.
    for p in root.rglob('rollout-*.jsonl'):
        if p.name.startswith('.'):
            continue
        if not p.is_file() or p.is_symlink():
            continue
        try:
            st = p.stat()
            if st.st_size > BACKFILL_MAX_FILE_BYTES:
                continue
            if st.st_mtime < cutoff_mtime:
                continue
        except OSError:
            continue
        yield p


def _backfill_is_user_message_payload(payload) -> bool:
    # Mirror server-side parse_codex_session's user-message-start gate:
    # response_item with payload.type='message' role='user', non-empty joined
    # text, and not a Codex prelude (AGENTS.md / environment_context wrapper).
    if not isinstance(payload, dict):
        return False
    if payload.get('type') != 'message' or payload.get('role') != 'user':
        return False
    text_parts = []
    for c in payload.get('content') or []:
        if isinstance(c, dict):
            text = c.get('text') or c.get('content') or ''
            if isinstance(text, str) and text:
                text_parts.append(text)
    joined = '\n\n'.join(text_parts)
    if not joined:
        return False
    stripped = joined.lstrip()
    if stripped.startswith('# AGENTS.md') or stripped.startswith('<environment_context>'):
        return False
    return True


def _backfill_exchange_boundaries(entries: List[Dict]) -> List[int]:
    boundaries = []
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        if entry.get('type') != 'response_item':
            continue
        if _backfill_is_user_message_payload(entry.get('payload')):
            boundaries.append(i)
    return boundaries


def _backfill_slice_session(session: Dict, max_chunk_bytes: int):
    """Yield session payloads ≤ max_chunk_bytes. Sessions that already fit are
    yielded as-is. Oversized sessions are split at server-side exchange
    boundaries; each slice carries record_index_base = cumulative exchange
    count of all earlier slices so the server's per-record UUID5 seed stays
    globally stable per (org, tool, session, record_index)."""
    session_id = session.get('session_id')
    entries = session.get('entries') or []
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
            return

        yield {
            'session_id': session_id,
            'record_index_base': record_index_base,
            'entries': entries[start_idx:last_fit_end],
        }
        record_index_base += last_fit_base_count
        start_idx = last_fit_end


def run_backfill(api_key: str, backend_url: str) -> None:
    """Walk ~/.codex/sessions and seed historical sessions. Never raises."""
    if os.environ.get('UNBOUND_BACKFILL_DISABLED') == '1':
        debug_print("UNBOUND_BACKFILL_DISABLED=1 — skipping backfill")
        return

    try:
        home = Path.home()
        started_at = time.time()
        cutoff_mtime = _backfill_read_cutoff(home)
        force_epoch, force_days = _backfill_force_config(api_key, backend_url)
        forced = force_epoch is not None and force_epoch > cutoff_mtime
        if forced:
            # The organization's window when it set one, otherwise this installer's own
            # default. Widen only: a window narrower than what this device had already
            # reached would skip the band in between, and the successful run then advances
            # the cutoff past it, so that history is never visited again.
            window = started_at - ((force_days or BACKFILL_MAX_AGE_DAYS) * 86400)
            cutoff_mtime = min(cutoff_mtime, window)
            print("[backfill] Re-reading full history at your organization's request.")
        sessions_root = home / '.codex' / 'sessions'
        sessions: List[Dict] = []
        capped = False
        if sessions_root.exists():
            for transcript_path in sorted(_backfill_iter_transcripts(sessions_root, cutoff_mtime)):
                if len(sessions) >= BACKFILL_MAX_SESSIONS_PER_RUN:
                    # Hit the per-run cap with files still unprocessed — don't advance
                    # the cutoff, or those older files would be skipped permanently.
                    capped = True
                    debug_print(f"reached session cap {BACKFILL_MAX_SESSIONS_PER_RUN}; remaining skipped")
                    break
                session = _backfill_collect_session(transcript_path)
                if session:
                    sessions.append(session)
        if not sessions:
            _backfill_write_cutoff(home, started_at)
            print("[backfill] No past sessions found.")
            return

        print(f"[backfill] Found {len(sessions)} past sessions. Uploading (this may take a few minutes)...")

        chunks_total = 0
        chunks_sent = 0
        sessions_sent_ids: set = set()
        current_chunk: List[Dict] = []
        current_size = 2

        def _flush():
            nonlocal current_chunk, current_size, chunks_total, chunks_sent
            if not current_chunk:
                return
            chunks_total += 1
            if _backfill_upload_chunk(api_key, backend_url, current_chunk, forced):
                chunks_sent += 1
                for s in current_chunk:
                    sessions_sent_ids.add(s.get('session_id'))
            current_chunk = []
            current_size = 2

        for session in sessions:
            for slice_session in _backfill_slice_session(session, BACKFILL_CHUNK_BYTES):
                try:
                    slice_bytes = len(json.dumps(slice_session).encode('utf-8'))
                except (TypeError, ValueError):
                    continue
                if slice_bytes > BACKFILL_CHUNK_BYTES:
                    continue
                if current_chunk and current_size + slice_bytes + 1 > BACKFILL_CHUNK_BYTES:
                    _flush()
                current_chunk.append(slice_session)
                current_size += slice_bytes + 1

        _flush()

        failed = chunks_total - chunks_sent
        sessions_sent = len(sessions_sent_ids)
        if sessions_sent == 0:
            print(f"[backfill] No sessions queued (all {chunks_total} uploads failed).")
        elif failed:
            print(f"[backfill] Done — queued {sessions_sent} past sessions ({failed} chunks failed).")
        else:
            if not capped:
                _backfill_write_cutoff(home, started_at)
            print(f"[backfill] Done — queued {sessions_sent} past sessions for processing.")
    except Exception as e:
        print(f"[backfill] Skipped due to error: {e}", file=sys.stderr)


def _wsl_distros():
    """This Windows user's WSL distros, from the registry: wsl.exe blocks on an install prompt when WSL is absent."""
    import winreg
    names = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Lxss") as root:
            for i in range(winreg.QueryInfoKey(root)[0]):
                try:
                    with winreg.OpenKey(root, winreg.EnumKey(root, i)) as sub:
                        names.append(winreg.QueryValueEx(sub, "DistributionName")[0])
                except OSError:
                    continue
    except OSError:
        pass
    # WSL itself rejects any other distro name (E_INVALIDARG), so this drops only corrupt entries.
    return [n for n in names if isinstance(n, str) and n and all(c.isalnum() or c in "._-" for c in n)
            and not n.lower().startswith(("docker-desktop", "rancher-desktop", "podman-"))]


# The name mdm/onboard.py stages this installer under for its WSL logon task.
MDM_WSL_NAME = "codex-hooks-setup.py"


def setup_wsl(argv) -> bool:
    """Windows and its WSL distros are one machine: run this same setup on the other side too.
    False when the other side failed, so the MDM logon task retries a clear."""
    key = next((a.split("=", 1)[1] for a in argv if a.startswith("--api-key=")), None) or (
        argv[argv.index("--api-key") + 1] if "--api-key" in argv[:-1] else None)
    in_wsl = platform.system() == "Linux" and "microsoft" in platform.release().lower()
    if not (platform.system() == "Windows" or in_wsl):
        return True
    # --config-dir is a path on this side only; the key goes in on stdin so ps on the other side can't read it.
    drop = ("--config-dir", "--api-key")
    args = [a for i, a in enumerate(argv) if a.split("=")[0] not in drop and (i == 0 or argv[i - 1] not in drop)]
    # The run forwarded from the other side carries this flag and never fans back out.
    if globals().get("_UNBOUND_FORWARDED"):
        return True
    if in_wsl:
        # Drives mount under /mnt unless wsl.conf moves them; wslpath reports where C: actually landed.
        try:
            c = subprocess.check_output(["/usr/bin/wslpath", "-u", "C:\\"], timeout=10).decode().strip().rstrip("/")
        except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
            c = ""
        mnt = os.path.dirname(c or "/mnt/c")
    # MDM's logon task sets this tool up in WSL with the device key; a user-level run must not swap in its own.
    # The task itself runs the staged file, so that one still fans out. ProgramW6432 first: a 32-bit Python's
    # ProgramFiles is the (x86) folder, and onboard always stages under the 64-bit one.
    pf = os.environ.get("ProgramW6432") or os.environ.get("ProgramFiles", r"C:\Program Files")
    if in_wsl:
        # Windows' own ProgramW6432, since Program Files can sit on another drive or path.
        try:
            pf = subprocess.check_output([os.path.join(mnt, "c", "Windows", "System32", "cmd.exe"), "/d", "/c",
                                          "echo %ProgramW6432%"], cwd=os.path.join(mnt, "c"), timeout=10).decode().strip()
        except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
            pass
        pf = pf if len(pf) > 3 and pf[1:3] == ":\\" else r"C:\Program Files"
        pf = os.path.join(mnt, pf[0].lower(), *pf[3:].split("\\"))
    staged = os.path.join(pf, "Unbound WSL", MDM_WSL_NAME)
    here = globals().get("__file__", "<stdin>")
    same = os.path.normcase(os.path.realpath(here)) == os.path.normcase(os.path.realpath(staged))
    # Best effort, like any user-level check: the user owns these files, and the next logon restores MDM's setup.
    if os.path.isfile(staged) and not same:
        if in_wsl:
            print("Skipped: MDM manages this tool on Windows and in WSL")
            raise SystemExit(3)
        print("WSL: managed by MDM")
        return True
    # --domain alone is a direct run: the CLI always logs in first and passes --api-key.
    if not (key or "--clear" in argv):
        return True
    # A run fed on stdin has no file to forward, even with a file named <stdin> in cwd.
    if here == "<stdin>":
        return True
    # A pipe or <(curl ...) is read to its end before this runs, so there is no script left to forward.
    if not os.path.isfile(here):
        print(f"{'Windows' if in_wsl else 'WSL'}: skipped, run the installer from a saved file to set this side up too")
        return True
    try:
        source = b"_UNBOUND_FORWARDED = True\n" + Path(here).read_bytes()
        if key:
            source = f"import sys; sys.argv[1:1] = {['--api-key', key]!r}\n".encode() + source
    except OSError:
        return False
    if in_wsl:
        # Interop runs it as this distro's Windows user; -X utf8 keeps status lines printable on a pipe.
        # -I on both sides: a script read from stdin would otherwise import modules from the caller's cwd.
        # The all-users launcher, else PATH folders that resolve onto a Windows drive, so /mnt/c/../home can't reach Linux ones.
        # A Windows-drive folder the user put on PATH (direnv, a venv) already runs code as them, so it is trusted like PATH.
        dirs = [os.path.realpath(p) for p in os.environ.get("PATH", "").split(os.pathsep) if p.startswith("/")]
        win_path = os.pathsep.join(p for p in dirs if len(os.path.relpath(p, mnt).split("/")[0]) == 1 and p != mnt)
        py = next((p for p in (os.path.join(mnt, "c", "Windows", "py.exe"),) if os.path.isfile(p)), None) or shutil.which("py.exe", path=win_path)
        if not py:
            print("Windows: skipped, py.exe not found")
        targets = [("Windows", [py, "-3", "-I", "-X", "utf8", "-", *args])] if py else []
    else:
        # Absolute path: a bare name lets CreateProcess pick up a wsl.exe from the current directory.
        root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        wsl = next((p for p in (root / "Sysnative" / "wsl.exe", root / "System32" / "wsl.exe") if p.is_file()), None)
        targets = [(f"WSL {d}", [str(wsl), "-d", d, "--exec", "python3", "-I", "-", *args]) for d in (_wsl_distros() if wsl else [])]
    ok = True
    for name, cmd in targets:
        try:
            r = subprocess.run(cmd, input=source,
                               capture_output=True, timeout=900, env={**os.environ, "WSL_UTF8": "1"},
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            out = (r.stdout + r.stderr).decode("utf-8", "replace")
            status = {0: "done", 3: "managed by MDM"}.get(r.returncode) or (
                "skipped, python3 not installed" if "execvpe(python3)" in out
                else f"failed (exit {r.returncode}): {(out.strip().splitlines() or [''])[-1]}")
        except (OSError, subprocess.TimeoutExpired) as e:
            status = f"failed ({type(e).__name__})"
        ok = ok and not status.startswith("failed")
        print(f"{name}: {status}")
    return ok


def main():
    global DEBUG
    setup_wsl(sys.argv[1:])

    # Parse arguments
    clear_mode = "--clear" in sys.argv
    debug_mode = "--debug" in sys.argv
    backfill_mode = "--backfill" in sys.argv

    if debug_mode:
        DEBUG = True
        debug_print("Debug mode enabled")

    if clear_mode:
        return clear_setup()

    if check_enterprise_hooks_conflict():
        print("\n❌ Skipped — Codex is managed by your organization (MDM).")
        raise SystemExit(3)

    source = managed_hooks_only()
    if source:
        print(f"\nCodex only runs managed hooks on this device (allow_managed_hooks_only in {source}), so a user-level hook never runs.")
        if platform.system().lower() == "windows":
            print("Fix: ask your IT admin to deploy Unbound as a managed Codex hook.")
        else:
            print("Fix: run `sudo unbound setup codex-subscription`, or ask your IT admin to deploy Unbound through MDM.")
        return False

    install_macos_certificates()

    print("=" * 60)
    print("Codex Setup for Unbound Gateway")
    print("=" * 60)

    domain = None
    for i, arg in enumerate(sys.argv):
        if arg == "--domain" and i + 1 < len(sys.argv):
            domain = sys.argv[i + 1]
            break

    backend_url = "https://backend.getunbound.ai"
    for i, arg in enumerate(sys.argv):
        if arg == "--backend-url" and i + 1 < len(sys.argv):
            backend_url = normalize_url(sys.argv[i + 1])
            break

    gateway_url = DEFAULT_GATEWAY_URL
    for i, arg in enumerate(sys.argv):
        if arg == "--gateway-url" and i + 1 < len(sys.argv):
            gateway_url = normalize_url(sys.argv[i + 1])
            break

    api_key_arg = None
    for i, arg in enumerate(sys.argv):
        if arg == "--api-key" and i + 1 < len(sys.argv):
            api_key_arg = sys.argv[i + 1]
            break

    api_key = api_key_arg
    if not api_key:
        if not domain:
            print("Missing required argument: --domain or --api-key")
            return False

        auth_url = normalize_url(domain)

        cb_response = run_callback_server(auth_url)
        if cb_response is None:
            print("Failed to receive callback. Exiting.")
            return False

        try:
            api_key = (cb_response.get("query") or {}).get("api_key")
        except Exception:
            pass

        if not api_key:
            error_msg = (cb_response.get("query") or {}).get("error")
            if error_msg:
                safe_error = re.sub(r'[\x00-\x1f\x7f]', '', error_msg)[:200]
                print(f"Setup failed: {safe_error}")
            else:
                print("No API key received. Exiting.")
            return False

    debug_print("API key received from callback")

    _install_state = detect_install_state()
    _device_id = get_device_identifier()

    # Remove gateway setup env vars and artifacts
    remove_gateway_artifacts()


    if not write_unbound_config(api_key, urls={"base_url": backend_url, "gateway_url": gateway_url, "frontend_url": normalize_url(domain) if domain else None}):
        print("\n❌ Could not write ~/.unbound/config.json")
        return False

    debug_print("Setting up hooks...")
    if not setup_hooks(gateway_url=gateway_url):
        print("Failed to setup hooks")
        return False
    debug_print("Hooks downloaded successfully")

    debug_print("Configuring Codex hooks...")
    if not configure_codex_hooks():
        print("Failed to configure Codex hooks")
        return False
    debug_print("Codex hooks configured successfully")

    debug_print("Enabling hooks feature flag...")
    if not enable_codex_hooks_feature():
        print("Failed to enable hooks feature flag")
        return False
    # After the new hook is in place: an older codex hook reads only the per-tool var.
    remove_legacy_key_env()

    print("API key verified and added")
    print("Setup complete")
    print("=" * 60)

    notify_setup_complete(api_key, "codex", backend_url=backend_url, install_state=_install_state, serial_number=_device_id,
                          hook_hash=hook_script_hash(Path.home() / ".codex" / "hooks" / "unbound.py"), install_mode="user")

    if backfill_mode:
        run_backfill(api_key, backend_url)

    rc_path = get_shell_rc_file()
    if rc_path is not None:
        print(f"\nTo apply changes in your current terminal, run:\n  source {rc_path}\n\nOr open a new terminal.")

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
