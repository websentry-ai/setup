
#!/usr/bin/env python3

import os
import re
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
import bisect
import importlib.util
import json
import plistlib
from datetime import datetime, timezone
import shlex
import tempfile


SCRIPT_URL = "https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main/claude-code/hooks/unbound.py"

DEFAULT_GATEWAY_URL = "https://api.getunbound.ai"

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
BACKFILL_MAX_AGE_DAYS = 30
BACKFILL_STATE_FILE = '.unbound_last_backfill'
# How a run that could not send its closing report ended, for the next run to send as previous_outcome.
BACKFILL_OUTCOME_FILE = '.unbound_backfill_outcome'
BACKFILL_OUTCOMES = ('completed', 'stopped_by_time_limit', 'stopped_by_cap', 'failed')
# An S3 PUT is given up on only after this long below this speed, then re-sent on a fresh link.
BACKFILL_PUT_STALL_SECONDS = 60
BACKFILL_PUT_STALL_BYTES_PER_SECOND = 1024
BACKFILL_PUT_ATTEMPTS = 3
BACKFILL_PUT_MAX_SECONDS = 300  # one chunk's PUT attempts share this, so retries cannot stack past a watchdog
BACKFILL_PUT_MIN_SECONDS = 45  # with less than this left of it, no further attempt starts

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


def _resolve_claude_config_dir(argv) -> Path:
    value = (os.environ.get("CLAUDE_CONFIG_DIR") or "").strip() or None
    if not value:
        for i, arg in enumerate(argv):
            # Both spellings: --config-dir VALUE and --config-dir=VALUE. Missing
            # the second would silently fall back to ~/.claude, which is the very
            # wrong-directory install this is meant to prevent.
            if arg.startswith("--config-dir="):
                value = arg.split("=", 1)[1].strip() or None
                break
            if arg == "--config-dir" and i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                value = argv[i + 1].strip() or None
                break
    if not value:
        return Path.home() / ".claude"
    # Verbatim, as Claude Code reads it: a literal "~" must not be expanded.
    return Path(os.path.abspath(value))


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
        print(f"❌ Failed to modify {file_path}: {e}")
        return False


def set_env_var_windows(var_name: str, value: str) -> bool:
    debug_print(f"Writing to user environment registry (Windows)")
    try:
        subprocess.run(["setx", var_name, value], check=True, capture_output=True)
        return True
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        print(f"❌ Failed to set {var_name} on Windows: {e}")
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


def _registry_value(output: str, var_name: str):
    """The value `reg query` printed for var_name, or None when its output held no line
    for it. None is "could not tell", not "not ours" -- the caller reports failure rather
    than silently leaving our own value behind."""
    for line in (output or "").splitlines():
        parts = line.split(None, 2)
        if len(parts) >= 2 and parts[0].lower() == var_name.lower():
            return parts[2].strip() if len(parts) == 3 else ""
    return None


UNBOUND_GATEWAY_URL = "https://api.getunbound.ai"
UNBOUND_KEY_HELPER_BODY = "echo $UNBOUND_API_KEY"
UNBOUND_KEY_HELPER_SETTING = "~/.claude/anthropic_key.sh"


def _recorded_gateway_url() -> str:
    """The gateway URL this install recorded for the current user, or "". Read from the
    user's own config as that user -- it says which endpoint we pointed them at, so it
    can authorise removing their own export and nothing else."""
    try:
        text = (Path.home() / ".unbound" / "config.json").read_text(encoding="utf-8")
        config = json.loads(text)
    except (OSError, ValueError):
        return ""
    # A config that is not an object has no gateway to report; .get would raise, and this
    # runs on the install path where anything raising aborts the setup.
    if not isinstance(config, dict):
        return ""
    recorded = config.get("gateway_url")
    return recorded.strip().rstrip("/") if isinstance(recorded, str) else ""


def _is_unbound_base_url(value) -> bool:
    """Whether ANTHROPIC_BASE_URL holds the gateway this setup writes. Anything else is
    the customer's own endpoint and is left alone.

    Our default gateway, or the one this install recorded for this user. A URL that is
    neither is the customer's and stays: guessing wrong removes an endpoint they
    configured, which is the failure this check exists to prevent."""
    if not isinstance(value, str):
        return False
    candidate = value.strip().rstrip("/")
    if candidate == UNBOUND_GATEWAY_URL:
        return True
    recorded = _recorded_gateway_url()
    return bool(recorded) and candidate == recorded


def _export_value(line: str, prefix: str) -> str:
    return line.strip()[len(prefix):].strip().strip('"').strip("'")


def _is_unbound_key_helper_setting(value, config_dir: Path = None) -> bool:
    """Whether settings.json's apiKeyHelper is the one the gateway setup writes. It
    writes the portable ~ form for the default dir and an absolute path for a relocated
    one, so both count — otherwise the helper survives here and drives Claude alongside
    the hooks we are about to install."""
    config_dir = config_dir or (Path.home() / ".claude")
    if not isinstance(value, str):
        return False
    default_helper = Path.home() / ".claude" / "anthropic_key.sh"
    active_helper = config_dir / "anthropic_key.sh"
    candidate = value.strip()
    # Judge the file the setting actually names, not the active dir's — a portable
    # ~ form left over from a default install points at ~/.claude either way.
    if candidate in (UNBOUND_KEY_HELPER_SETTING, str(default_helper)):
        target = default_helper
    elif candidate == str(active_helper):
        target = active_helper
    else:
        return False
    # The path is a name anyone could choose, so the script there decides. Nothing there
    # means our own removal already ran; a dangling helper is broken either way.
    return not target.exists() or _is_unbound_key_helper_file(target)


def _is_unbound_key_helper_file(path: Path) -> bool:
    """Whether an anthropic_key.sh is the one this setup writes. The compare is exact
    against the body the gateway writer emits, apart from surrounding whitespace, so a
    CRLF or a trailing newline still matches but a script with a shebang or an extra line
    is somebody else's."""
    try:
        return path.read_text(encoding="utf-8").strip() == UNBOUND_KEY_HELPER_BODY
    except (OSError, ValueError):
        return False


def remove_env_var_on_unix(var_name: str, only_if=None) -> str:
    """Remove an environment variable export line from the user's shell rc file.
    With only_if, removes just the exports whose value it accepts.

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
                if only_if is not None and not only_if(_export_value(line, export_prefix)):
                    new_lines.append(line)
                    continue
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


def remove_env_var_on_windows(var_name: str, only_if=None) -> str:
    """Remove a user environment variable on Windows.

    Returns "cleared", "not_found", or "failed".
    """
    try:
        query = subprocess.run(
            ["reg", "query", "HKCU\\Environment", "/V", var_name],
            capture_output=True, text=True,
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


def remove_env_var(var_name: str, only_if=None) -> Tuple[str, str]:
    """Remove an environment variable permanently across OS platforms.

    Returns (status, message) where status is "cleared", "not_found", "failed",
    or "unsupported".
    """
    system = platform.system().lower()
    if system == "windows":
        return remove_env_var_on_windows(var_name, only_if), ""
    elif system in ["darwin", "linux"]:
        return remove_env_var_on_unix(var_name, only_if), ""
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
        target_url = f"{frontend_url.rstrip('/')}/automations/api-key-callback?callback_url={encoded_callback}&app_type=claude-code"
        webbrowser.open(target_url)
        print("🌐 Opening browser...")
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
        print(f"❌ Failed to run callback server: {e}")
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
        print(f"⚠️  Could not write config: {e}")
        return False


def remove_gateway_artifacts(config_dir: Path = None) -> None:
    """Remove <config_dir>/anthropic_key.sh if present (leftover from gateway setup).
    Only the script our gateway wrote -- somebody else's helper of the same name is
    theirs to keep."""
    config_dir = config_dir or (Path.home() / ".claude")
    key_helper_path = config_dir / "anthropic_key.sh"
    if key_helper_path.exists() and _is_unbound_key_helper_file(key_helper_path):
        try:
            key_helper_path.unlink()
            debug_print(f"Removed {key_helper_path}")
        except Exception as e:
            debug_print(f"Failed to remove {key_helper_path}: {e}")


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
    """Replace the hardcoded default gateway URL inside a downloaded unbound.py
    so tenant deployments don't depend on the env var being set at runtime."""
    if not gateway_url or gateway_url == DEFAULT_GATEWAY_URL:
        return
    # Raises on failure: download_file must never swap in a half-rewritten hook.
    text = path.read_text(encoding="utf-8")
    new_text = text.replace(f'"{DEFAULT_GATEWAY_URL}"', json.dumps(gateway_url))
    if new_text != text:
        path.write_text(new_text, encoding="utf-8")


def setup_hooks(gateway_url: str = DEFAULT_GATEWAY_URL, config_dir: Path = None):
    config_dir = config_dir or (Path.home() / ".claude")
    hooks_dir = config_dir / "hooks"
    script_path = hooks_dir / "unbound.py"

    # print("\n📥 Downloading unbound.py script...")
    if not download_file(SCRIPT_URL, script_path, gateway_url):
        return False
    # print("✅ unbound.py downloaded")
    
    try:
        current_mode = script_path.stat().st_mode
        os.chmod(script_path, current_mode | 0o111)
        # print("✅ Made unbound.py executable")
    except Exception as e:
        # print(f"⚠️  Could not make script executable: {e}")
        pass
    
    return True


def _command_targets_hook(command: str, target: Path) -> bool:
    if not isinstance(command, str) or not command:
        # A non-string command is not ours; the checks below would raise on it.
        return False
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


def configure_claude_settings(config_dir: Path = None) -> bool:
    config_dir = config_dir or (Path.home() / ".claude")
    settings_path = config_dir / "settings.json"

    try:
        if settings_path.exists():
            with open(settings_path, 'r', encoding='utf-8') as f:
                settings = json.load(f)
        else:
            settings = {}
            settings_path.parent.mkdir(parents=True, exist_ok=True)
        
        # Our hook and the gateway's key helper cannot both drive Claude Code, so ours
        # goes before the hooks are added. Only ours: an org's own helper stays.
        if _is_unbound_key_helper_setting(settings.get("apiKeyHelper"), config_dir):
            del settings["apiKeyHelper"]
        
        script_path = config_dir / "hooks" / "unbound.py"

        # On Windows, invoke via the launcher and quote the path (handles spaces
        # like C:\Users\Jane Doe\ or C:\Program Files\). Use `py -3` if present,
        # falling back to `python`. Claude hooks honor a per-hook "shell" field;
        # set it to "powershell" on Windows so the quoted command parses right.
        is_windows = platform.system().lower() == "windows"
        if is_windows:
            launcher = "py -3" if shutil.which("py") else "python"
            hook_command = f'{launcher} "{script_path}"'
        else:
            hook_command = str(script_path)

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
        
        if "hooks" not in settings:
            settings["hooks"] = {}
        
        for event, new_config in hooks_config.items():
            if event in settings["hooks"]:
                existing_config = settings["hooks"][event]
                
                our_hook_exists = False
                for existing_item in existing_config:
                    if isinstance(existing_item, dict):
                        # .get's default only covers a missing key, so a
                        # scalar would be iterated and raise, aborting the
                        # merge and leaving our hook unregistered.
                        existing_hooks = existing_item.get("hooks")
                        hooks = [h for h in existing_hooks if isinstance(h, dict)] if isinstance(existing_hooks, list) else []
                        ours = [_command_targets_hook(h.get("command", ""), script_path) for h in hooks]
                        matcher = new_config[0].get("matcher")
                        if any(ours) and (all(ours) or matcher is None or existing_item.get("matcher") == matcher):
                            our_hook_exists = True
                            # An install from before a matcher widened keeps the old one; ours takes the new one.
                            if matcher is not None:
                                existing_item["matcher"] = matcher
                        elif any(ours):
                            # A group shared with the user's hooks keeps their matcher; ours moves to its own group.
                            existing_item["hooks"] = [h for h in existing_hooks if not (
                                isinstance(h, dict) and _command_targets_hook(h.get("command", ""), script_path))]
                
                if not our_hook_exists:
                    settings["hooks"][event].extend(new_config)
            else:
                settings["hooks"][event] = new_config
        
        with open(settings_path, 'w', encoding='utf-8') as f:
            json.dump(settings, f, indent=2)
        
        # print("✅ Claude settings configured successfully")
        return True
        
    except json.JSONDecodeError as e:
        print(f"❌ Failed to parse existing settings.json: {e}")
        print("   Please check your settings.json file for syntax errors")
        return False
    except Exception as e:
        print(f"❌ Failed to configure settings: {e}")
        return False


def remove_hooks_from_settings(config_dir: Path = None) -> str:
    """Remove the unbound hooks from settings.json.

    Returns "cleared", "not_found", or "failed".
    """
    config_dir = config_dir or (Path.home() / ".claude")
    settings_path = config_dir / "settings.json"
    script_path = config_dir / "hooks" / "unbound.py"

    if not settings_path.exists():
        return "not_found"

    def _is_unbound(cmd: str) -> bool:
        return _command_targets_hook(cmd, script_path)

    try:
        with open(settings_path, 'r', encoding='utf-8') as f:
            settings = json.load(f)

        if "hooks" not in settings:
            return "not_found"

        modified = False
        for event in list(settings["hooks"].keys()):
            event_config = settings["hooks"][event]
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
                settings["hooks"][event] = new_config
            else:
                del settings["hooks"][event]
                modified = True

        if not settings["hooks"]:
            del settings["hooks"]

        if modified:
            with open(settings_path, 'w', encoding='utf-8') as f:
                json.dump(settings, f, indent=2)
            return "cleared"
        return "not_found"
    except Exception as e:
        print(f"Failed to update settings.json: {e}")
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
        remove_env_var("UNBOUND_CLAUDE_API_KEY")
        # The env copy goes only once config.json holds the key, so a failed config write never strands the hooks.
        if _config_has_key():
            remove_env_var("UNBOUND_DEVICE_TOKEN")
    except Exception:
        pass


# Other Unbound tools' hook dirs; the shared UNBOUND_DEVICE_TOKEN stays while any of them holds a hook.
OTHER_HOOK_DIRS = (
    "~/.codex", "~/.cursor", "~/.copilot", "~/.augment",
    "/etc/codex", "%ProgramData%/OpenAI/Codex", "/Library/Application Support/Cursor", "/etc/cursor",
    "%ProgramData%/Cursor", "/etc/augment", "%ProgramData%/Augment",
)


def device_token_in_use() -> bool:
    dirs = (Path(os.path.expandvars(os.path.expanduser(d))) for d in OTHER_HOOK_DIRS)
    # A relative path is another OS's entry (/etc on Windows, an unexpanded %VAR% elsewhere).
    return any(p.is_absolute() and (p / "hooks" / "unbound.py").exists() for p in dirs)


def clear_setup(config_dir: Path = None) -> bool:
    """Undo all changes made by the setup script."""
    config_dir = config_dir or (Path.home() / ".claude")
    print("=" * 60)
    print("Claude Code Hooks - Clearing Setup")
    print("=" * 60)

    any_cleared = False
    any_failed = False

    status, _ = remove_env_var("UNBOUND_CLAUDE_API_KEY")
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

    _r = _clear_path(config_dir / "hooks" / "unbound.py", "Claude unbound.py hook")
    if _r == "cleared":
        any_cleared = True
    elif _r == "failed":
        any_failed = True

    for extra in (
        config_dir / "hooks" / "unbound-setup.py",
        config_dir / "hooks" / ".last_updated",
    ):
        _r = _clear_path(extra, str(extra))
        if _r == "cleared":
            any_cleared = True
        elif _r == "failed":
            any_failed = True

    settings_status = remove_hooks_from_settings(config_dir)
    if settings_status == "cleared":
        any_cleared = True
    elif settings_status == "failed":
        print("Failed to clear Unbound hooks in settings.json")
        any_failed = True

    # When the config dir was relocated, also strip enforcement left behind in the
    # default ~/.claude so clearing leaves nothing that fires if Claude later runs
    # without CLAUDE_CONFIG_DIR set.
    default_dir = Path.home() / ".claude"
    if config_dir.resolve() != default_dir.resolve():
        if _clear_path(default_dir / "hooks" / "unbound.py", "Claude unbound.py hook (~/.claude)") == "cleared":
            any_cleared = True
        if remove_hooks_from_settings(default_dir) == "cleared":
            any_cleared = True

    if any_cleared:
        print("Cleared")
    elif not any_failed:
        print("API_KEY not set, nothing to clear")

    print("\n" + "=" * 60)
    print("Clear Complete!")
    print("=" * 60)
    return not any_failed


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


def detect_install_state(config_dir: Path = None) -> str:
    """User-level install state (informational): 'persisted' if this tool's
    Unbound setup already exists on this device, else 'fresh'. User-level setups
    are never tamper-eligible, so 'tampered' is never reported."""
    config_dir = config_dir or (Path.home() / ".claude")
    try:
        return "persisted" if (config_dir / "hooks" / "unbound.py").exists() else "fresh"
    except Exception as e:
        debug_print(f"detect_install_state failed: {e}")
        return "fresh"


def get_managed_settings_dir() -> Path:
    """System-wide managed (MDM) settings directory for Claude Code. Mirrors the
    path the MDM setup writes to; keep this in sync with mdm/setup.py."""
    system = platform.system().lower()
    if system == "darwin":
        return Path("/Library/Application Support/ClaudeCode")
    elif system == "linux":
        return Path("/etc/claude-code")
    elif system == "windows":
        program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
        return Path(program_files) / "ClaudeCode"
    raise OSError(f"Unsupported operating system: {system}")


def _is_unbound_binary_hook_command(command) -> bool:
    """The managed hook runs the packaged binary from /opt/unbound. Require both
    tokens, like the MDM strip path, so a foreign command that merely mentions the
    binary name isn't mistaken for ours (which would wrongly skip the user hook)."""
    if not isinstance(command, str):
        return False
    return "/opt/unbound/" in command and "unbound-hook" in command


def _flat_managed_settings_has_unbound_hook(managed_dir: Path) -> bool:
    """The MDM install prefers a managed-settings.d/unbound.json drop-in but falls
    back to a flat managed-settings.json. The fallback is a managed Unbound hook
    just the same, so it must count as a conflict — otherwise the user-level setup
    adds a second hook and every event fires twice."""
    flat = managed_dir / "managed-settings.json"
    try:
        if not flat.exists():
            return False
        data = json.loads(flat.read_text(encoding="utf-8"))
    except Exception:
        return False
    # managed-settings.json is shared with other policy, so any malformed shape is
    # skipped rather than aborting the scan before a real managed hook is seen.
    hooks = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(hooks, dict):
        return False
    for groups in hooks.values():
        if not isinstance(groups, list):
            continue
        for group in groups:
            if not isinstance(group, dict):
                continue
            entries = group.get("hooks")
            if not isinstance(entries, list):
                continue
            for hook in entries:
                if isinstance(hook, dict) and _is_unbound_binary_hook_command(hook.get("command")):
                    return True
    return False


def check_enterprise_hooks_conflict() -> bool:
    """True if an Unbound MDM (managed) setup already exists for Claude Code on
    this device. User-level setup must not run alongside it — the managed config
    already enforces Unbound for every user, so a second user-level install would
    make every hook fire twice. Read-only; fails open (False) on any error."""
    try:
        managed_dir = get_managed_settings_dir()
        markers = [
            managed_dir / "hooks" / "unbound.py",
            managed_dir / "anthropic_key.sh",
            managed_dir / "managed-settings.d" / "unbound.json",
        ]
        if any(marker.exists() for marker in markers):
            return True
        return _flat_managed_settings_has_unbound_hook(managed_dir)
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
    parsing (per-exchange records, tool-use matching, usage deltas) happens
    server-side in webapp.services.coding_tools_backfill_service."""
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

    # Rest as long as the upload took (at most 30s), so a long history holds the uplink half the time at most.
    time.sleep(min(max(time.time() - put_started, 0), 30))
    return True


def _backfill_state_path(config_dir: Path) -> Path:
    return config_dir / 'hooks' / BACKFILL_STATE_FILE


def _backfill_read_cutoff(config_dir: Path) -> float:
    """mtime cutoff for transcript selection: the last successful backfill when
    cached (so cron reruns only seed sessions touched since), else 30 days ago."""
    default_cutoff = time.time() - (BACKFILL_MAX_AGE_DAYS * 86400)
    try:
        last = float(_backfill_state_path(config_dir).read_text().strip())
    except (OSError, ValueError):
        return default_cutoff
    # Ignore corrupt or future timestamps (clock skew).
    if last <= 0 or last > time.time():
        return default_cutoff
    return last


def _backfill_write_cutoff(config_dir: Path, ts: float) -> None:
    # Write via temp + atomic replace so an overlapping cron run never reads a
    # half-written timestamp.
    try:
        path = _backfill_state_path(config_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / f'{path.name}.{os.getpid()}.tmp'
        tmp.write_text(str(ts))
        os.replace(tmp, path)
    except OSError as e:
        debug_print(f"failed to persist backfill timestamp: {e}")


def _backfill_outcome_path(config_dir: Path) -> Path:
    return _backfill_state_path(config_dir).with_name(BACKFILL_OUTCOME_FILE)


def _backfill_read_outcome(config_dir: Path) -> Optional[str]:
    try:
        value = _backfill_outcome_path(config_dir).read_text().strip()
    except OSError:
        return None
    return value if value in BACKFILL_OUTCOMES else None


def _backfill_save_outcome(config_dir: Path, outcome: Optional[str]) -> None:
    # None clears it. Never raises: it also runs from the error path.
    path = _backfill_outcome_path(config_dir)
    try:
        if outcome is None:
            path.unlink()
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / f'{path.name}.{os.getpid()}.tmp'
        tmp.write_text(outcome)
        os.replace(tmp, path)
    except FileNotFoundError:
        pass
    except OSError as e:
        debug_print(f"failed to persist backfill outcome: {e}")


def _backfill_send_outcome(api_key: str, backend_url: str, config_dir: Path, outcome: str,
                           uploads_failed: int, previous: Optional[str]) -> None:
    """The run's closing upload: the walk's counts, how the run ended, and an earlier run's unsent outcome.
    Left on disk for the next run when it can't go."""
    global _backfill_uploader_stats
    counts = _backfill_uploader_stats
    stats = dict(counts, outcome=outcome, uploads_failed=uploads_failed)
    if previous:
        stats['previous_outcome'] = previous
    _backfill_uploader_stats = stats
    try:
        sent = _backfill_upload_chunk(api_key, backend_url, [])
    finally:
        _backfill_uploader_stats = counts  # data uploads carry the counts alone
    if not sent:
        debug_print(f"backfill outcome {outcome} not sent; the next run sends it")
    _backfill_save_outcome(config_dir, None if sent else outcome)


def _backfill_jsonl_files(root: Path, skip_dirs=()):
    """Every .jsonl under root, never entering or yielding a symlink or Windows junction."""
    for dirpath, dirnames, filenames in os.walk(root):
        base = Path(dirpath)
        dirnames[:] = [d for d in dirnames if d not in skip_dirs and not _is_reparse_point(base / d)]
        for name in filenames:
            if name.endswith('.jsonl') and not _is_reparse_point(base / name):
                yield base / name


# Size bands for transcripts over the cap, by upper bound, so a raised cap can be priced from real sizes.
BACKFILL_SKIP_BANDS = (('under_100mb', 100 * 1024 * 1024), ('under_250mb', 250 * 1024 * 1024),
                       ('under_500mb', 500 * 1024 * 1024), ('under_1gb', 1024 ** 3), ('1gb_or_more', None))


def _backfill_empty_stats() -> Dict:
    return {'files_seen': 0, 'unreadable': 0,
            'skipped_over_cap': {'count': 0, 'largest_bytes': 0, 'total_bytes': 0,
                                 'by_size': {name: {'count': 0, 'total_bytes': 0} for name, _ in BACKFILL_SKIP_BANDS}}}


# What this run could not send, carried on every upload so the server can report it per device.
_backfill_uploader_stats = _backfill_empty_stats()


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
    """Claude Desktop app support dir(s) for a home. Team/SSO desktop sessions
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


def _backfill_stream_slices(session: Dict):
    """Every slice of a transcript too big to read whole, read and yielded one at a time."""
    resume = None
    while True:
        result = _backfill_read_slice(session, resume, BACKFILL_CHUNK_BYTES)
        if result is None:
            return
        piece, resume = result
        if piece:
            yield piece
        if resume is None:
            return


def run_backfill(api_key: str, backend_url: str, config_dir: Path = None) -> None:
    """Walk config_dir/projects and seed historical sessions. Never raises."""
    global _backfill_uploader_stats
    if os.environ.get('UNBOUND_BACKFILL_DISABLED') == '1':
        debug_print("UNBOUND_BACKFILL_DISABLED=1 — skipping backfill")
        return

    try:
        # Catch-up work, and the last thing setup does: yield the CPU to the person using the machine.
        os.nice(19)
    except (OSError, AttributeError) as e:
        debug_print(f"lowering backfill priority failed: {e}")

    reported, previous = False, None
    try:
        # The signed-in email and the desktop session cache are keyed off the home
        # dir; only the transcripts and the cutoff follow the config dir.
        home = Path.home()
        if config_dir is None:
            config_dir = home / '.claude'
        previous = _backfill_read_outcome(config_dir)
        _backfill_use_hook(config_dir / 'hooks' / 'unbound.py')
        started_at = time.time()
        cutoff_mtime = _backfill_read_cutoff(config_dir)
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
        projects_root = config_dir / 'projects'
        transcripts: List[Path] = []
        capped = False
        _backfill_uploader_stats = _backfill_empty_stats()
        if projects_root.exists():
            _backfill_uploader_stats = _backfill_walk_stats(projects_root)
            transcripts = sorted(_backfill_iter_transcripts(projects_root, cutoff_mtime))
        serial, email = get_device_identifier(), _backfill_account_email(home)
        if transcripts:
            print(f"[backfill] Found {len(transcripts)} past transcripts. Uploading (this may take a few minutes)...")

        found = 0
        chunks_total = 0
        chunks_sent = 0
        sessions_sent_ids: set = set()
        current_chunk: List[Dict] = []
        current_size = 2  # outer `[]`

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

        for transcript_path in transcripts:
            if found >= BACKFILL_MAX_SESSIONS_PER_RUN:
                # Hit the per-run cap with files still unprocessed — don't advance
                # the cutoff, or those older files would be skipped permanently.
                capped = True
                debug_print(f"reached session cap {BACKFILL_MAX_SESSIONS_PER_RUN}; remaining skipped")
                break
            # Read as it is sent, so memory holds about one chunk however long the history is.
            session = _backfill_read_session(transcript_path)
            if not session:
                continue
            found += 1
            _backfill_attach_identity([session], serial, email)
            if 'transcript_path' in session:
                pieces = _backfill_stream_slices(session)
            else:
                pieces = _backfill_slice_session(session, BACKFILL_CHUNK_BYTES)
            for slice_session in pieces:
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
        # No run clock here, so a run is never stopped for time; the per-run session cap can stop it.
        outcome = 'failed' if failed else 'stopped_by_cap' if capped else 'completed'
        _backfill_send_outcome(api_key, backend_url, config_dir, outcome, failed, previous)
        reported = True
        if not found:
            _backfill_write_cutoff(config_dir, started_at)
            print("[backfill] No past sessions found.")
            return

        sessions_sent = len(sessions_sent_ids)
        if sessions_sent == 0:
            print(f"[backfill] No sessions queued (all {chunks_total} uploads failed).")
        elif failed:
            print(f"[backfill] Done — queued {sessions_sent} past sessions ({failed} chunks failed).")
        else:
            if not capped:
                _backfill_write_cutoff(config_dir, started_at)
            print(f"[backfill] Done — queued {sessions_sent} past sessions for processing.")
    except Exception as e:
        print(f"[backfill] Skipped due to error: {e}", file=sys.stderr)
        if not reported and config_dir is not None:
            # Sent now with any earlier unsent outcome; saved for the next run if it can't go.
            try:
                if _backfill_uploader_stats is None:
                    _backfill_uploader_stats = _backfill_empty_stats()
                _backfill_send_outcome(api_key, backend_url, config_dir, 'failed', 0, previous)
            except Exception as send_error:
                debug_print(f"backfill failed outcome not sent: {send_error}")
                _backfill_save_outcome(config_dir, 'failed')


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
MDM_WSL_NAME = "claude-code-hooks-setup.py"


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

    config_dir = _resolve_claude_config_dir(sys.argv)
    # Claude Code resolves CLAUDE_CONFIG_DIR against the current directory when it
    # is set but empty, instead of falling back to ~/.claude. Installing to the
    # default would then be invisible to it, so refuse to do that quietly.
    _raw_cfg = os.environ.get("CLAUDE_CONFIG_DIR")
    if _raw_cfg is not None and not _raw_cfg.strip():
        print("\n\u26a0\ufe0f  CLAUDE_CONFIG_DIR is set but empty. Claude Code reads that as a path "
              "relative to the current directory, not as ~/.claude, so it will not load hooks "
              "installed here. Unset the variable, or point it at a real directory.")
    # Claude Code picks its config dir from the environment alone. An install
    # aimed somewhere else by --config-dir is one it will never read, so say so
    # rather than reporting success over a set of hooks that cannot fire.
    _arg_dir_given = any(a == "--config-dir" or a.startswith("--config-dir=") for a in sys.argv)
    if _arg_dir_given and not (os.environ.get("CLAUDE_CONFIG_DIR") or "").strip():
        print(f"\n⚠️  --config-dir set to {config_dir} but CLAUDE_CONFIG_DIR is not set in the "
              "environment. Claude Code reads only the environment variable, so it will not load "
              "these hooks. Export CLAUDE_CONFIG_DIR to the same path.")

    if clear_mode:
        return clear_setup(config_dir)

    if check_enterprise_hooks_conflict():
        print("\n❌ Skipped — Claude Code is managed by your organization (MDM).")
        raise SystemExit(3)

    install_macos_certificates()

    print("=" * 60)
    print("Claude Code Setup for Unbound Gateway")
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
            print("❌ Missing required argument: --domain or --api-key")
            return False

        auth_url = normalize_url(domain)

        cb_response = run_callback_server(auth_url)
        if cb_response is None:
            print("❌ Failed to receive callback. Exiting.")
            return False

        try:
            api_key = (cb_response.get("query") or {}).get("api_key")
        except Exception:
            pass

        if not api_key:
            error_msg = (cb_response.get("query") or {}).get("error")
            if error_msg:
                safe_error = re.sub(r'[\x00-\x1f\x7f]', '', error_msg)[:200]
                print(f"❌ Setup failed: {safe_error}")
            else:
                print("❌ No API key received. Exiting.")
            return False

    debug_print("API key received from callback")

    # Remove gateway setup env vars and artifacts. ANTHROPIC_BASE_URL is only ours when
    # it holds our gateway; an org pointing Claude Code at their own endpoint keeps it.
    # Runs before write_unbound_config below, which rewrites the recorded gateway_url the
    # ownership check reads -- afterwards it would answer for this install, not the one
    # being removed.
    for var_name, only_if in (("UNBOUND_API_KEY", None),
                              ("ANTHROPIC_BASE_URL", _is_unbound_base_url)):
        try:
            remove_env_var(var_name, only_if)
        except Exception:
            pass
    remove_gateway_artifacts(config_dir)

    _install_state = detect_install_state(config_dir)
    _device_id = get_device_identifier()

    if not write_unbound_config(api_key, urls={"base_url": backend_url, "gateway_url": gateway_url, "frontend_url": normalize_url(domain) if domain else None}):
        print("\n❌ Could not write ~/.unbound/config.json")
        return False
    remove_legacy_key_env()

    debug_print("Setting up hooks...")
    if not setup_hooks(gateway_url=gateway_url, config_dir=config_dir):
        print("❌ Failed to setup hooks")
        return False
    debug_print("Hooks downloaded successfully")

    debug_print("Configuring Claude settings...")
    if not configure_claude_settings(config_dir=config_dir):
        print("❌ Failed to configure Claude settings")
        return False
    debug_print("Claude settings configured successfully")

    print("✅ API key verified and added")
    print("✅ Setup complete")
    print("=" * 60)

    notify_setup_complete(api_key, "claude-code", backend_url=backend_url, install_state=_install_state, serial_number=_device_id,
                          hook_hash=hook_script_hash(config_dir / "hooks" / "unbound.py"), install_mode="user")

    if backfill_mode:
        run_backfill(api_key, backend_url, config_dir)

    rc_path = get_shell_rc_file()
    if rc_path is not None:
        print(f"\nTo apply changes in your current terminal, run:\n  source {rc_path}\n\nOr open a new terminal.")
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