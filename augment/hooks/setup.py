
#!/usr/bin/env python3

import os
import re
import shutil
import sys
import platform
import subprocess
import time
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
import plistlib
import tempfile


SCRIPT_URL = "https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main/augment/hooks/unbound.py"

DEFAULT_GATEWAY_URL = "https://api.getunbound.ai"

DEBUG = False


# --- Augment settings blocks ------------------------------------------------
#
# These two constants are the single source of truth for what we write into a
# user's ~/.augment/settings.json (the MDM script reuses them with a different
# <CMD>). They are kept as builder functions so the per-hook command can be
# swapped for the MDM path / Windows launcher without duplicating the schema.

# Block-level metadata (sibling to `hooks`, not the hook entry) we opt into; Auggie
# excludes all of it by default. userContext=context.userEmail, MCPMetadata=accurate MCP names.
_HOOK_METADATA = {
    "PreToolUse": {"includeUserContext": True, "includeMCPMetadata": True},
    "PostToolUse": {"includeUserContext": True, "includeMCPMetadata": True},
    "Stop": {"includeConversationData": True, "includeUserContext": True},
    "SessionStart": {"includeUserContext": True},
}


def build_hooks_block(hook_command: str, extra: Optional[Dict] = None) -> Dict:
    """The Augment `hooks` block. Augment has no UserPromptSubmit event, so it is
    absent. Timeouts are in milliseconds. `extra` (e.g. {"shell": "powershell"})
    is merged into every hook entry for the Windows launcher. Each block gets the
    block-level metadata flags in _HOOK_METADATA (see the note above)."""
    def _hook(timeout: int) -> Dict:
        entry = {"type": "command", "command": hook_command, "timeout": timeout}
        if extra:
            entry = {**entry, **extra}
        return entry

    return {
        "PreToolUse": [{"matcher": ".*", "hooks": [_hook(15000)], "metadata": dict(_HOOK_METADATA["PreToolUse"])}],
        "PostToolUse": [{"matcher": ".*", "hooks": [_hook(10000)], "metadata": dict(_HOOK_METADATA["PostToolUse"])}],
        "Stop": [{"hooks": [_hook(10000)], "metadata": dict(_HOOK_METADATA["Stop"])}],
        "SessionStart": [{"hooks": [_hook(60000)], "metadata": dict(_HOOK_METADATA["SessionStart"])}],
        "SessionEnd": [{"hooks": [_hook(10000)]}],
    }


# Conservative seed set of native toolPermissions ask-user rules (Option 1).
# Augment's hook output can only DENY today, so WARN-class policy outcomes are
# delegated to Augment's native toolPermissions interactive prompt
# ([A]llow / [D]eny, defaults to deny in --print). These rules pause on the
# highest-risk shell invocations and on any MCP tool call so an operator
# confirms before they run. Kept intentionally small and clearly commented;
# the gateway remains the authoritative policy surface.
#
# shellInputRegex matches: rm -rf, piping a remote fetch into a shell
# (curl|wget ... | sh/bash), sudo, world-writable chmod, force-push, and reads
# of common credential files.
_HIGH_RISK_SHELL_REGEX = (
    r"(rm\s+-rf|"
    r"(curl|wget)\b[^\n]*\|\s*(sudo\s+)?(ba)?sh|"
    r"\bsudo\b|"
    r"chmod\s+(-[A-Za-z]*\s+)*777|"
    r"git\s+push\b[^\n]*(--force|-f)\b|"
    r"cat\b[^\n]*(/etc/shadow|\.aws/credentials|\.ssh/id_|\.netrc|\.env))"
)


def build_tool_permissions_block() -> List[Dict]:
    """Seeded ask-user rules. Each rule is matched on (toolName, shellInputRegex)
    for idempotent merge so re-running setup never duplicates them and foreign
    rules are preserved."""
    return [
        {
            "toolName": "launch-process",
            "shellInputRegex": _HIGH_RISK_SHELL_REGEX,
            "eventType": "tool-call",
            "permission": {"type": "ask-user"},
        },
        {
            # Augment 1.x names its shell tool bash; the hook delegates WARN to this rule as for launch-process.
            "toolName": "bash",
            "shellInputRegex": _HIGH_RISK_SHELL_REGEX,
            "eventType": "tool-call",
            "permission": {"type": "ask-user"},
        },
        {
            # DEFER (schema TBC): the "mcp:.*" toolName pattern is unverified
            # against a live Augment instance — confirm before relying on it.
            # Gateway deny remains authoritative regardless.
            "toolName": "mcp:.*",
            "eventType": "tool-call",
            "permission": {"type": "ask-user"},
        },
    ]


def _tool_permission_identity(rule: Dict) -> Tuple:
    """Identity tuple used to dedupe / match our rules on merge and clear."""
    if not isinstance(rule, dict):
        return (None, None)
    return (rule.get("toolName"), rule.get("shellInputRegex"))


_OUR_TOOL_PERMISSION_IDENTITIES = {
    _tool_permission_identity(r) for r in build_tool_permissions_block()
}


def debug_print(message: str) -> None:
    """Print message only if DEBUG mode is enabled."""
    if DEBUG:
        print(f"[DEBUG] {message}")


def curl_with_auth(auth_headers: List[str], curl_args: List[str], *,
                   input=None, timeout: int = 10):
    """Run curl with secret auth header(s) kept OFF the argv.

    The curl argv is world-readable via /proc/<pid>/cmdline and `ps`, so passing
    `X-API-KEY: <key>` / `Authorization: Bearer <key>` as `-H "<header>"` would
    leak the secret on a shared host. Write the auth header line(s) to a 0600
    temp file and pass `-H @<tmpfile>` instead; delete it in a finally.
    `curl_args` is everything except the auth header (flags + URL). Returns the
    CompletedProcess, or None if the header file could not be written."""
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
        return subprocess.run(cmd, input=input, capture_output=True, timeout=timeout)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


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
        target_url = f"{frontend_url.rstrip('/')}/automations/api-key-callback?callback_url={encoded_callback}&app_type=augment_code"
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


def setup_hooks(gateway_url: str = DEFAULT_GATEWAY_URL):
    hooks_dir = Path.home() / ".augment" / "hooks"
    script_path = hooks_dir / "unbound.py"

    if not download_file(SCRIPT_URL, script_path, gateway_url):
        return False

    try:
        current_mode = script_path.stat().st_mode
        os.chmod(script_path, current_mode | 0o111)
    except Exception as e:
        pass

    return True


def _hook_command_matches(existing_cmd: str, hook_command: str, script_path: Path, is_windows: bool) -> bool:
    """An existing hook entry is ours if its command matches exactly, or (on
    Windows, where it's wrapped in a `py -3 "..."` launcher) references our
    script path."""
    if not isinstance(existing_cmd, str):
        # A non-string command is not ours, and the Windows branch below does a
        # membership test that raises on an int or a bool.
        return False
    return existing_cmd == hook_command or (is_windows and bool(existing_cmd) and str(script_path) in existing_cmd)


def configure_augment_settings() -> bool:
    settings_path = Path.home() / ".augment" / "settings.json"

    try:
        if settings_path.exists():
            with open(settings_path, 'r', encoding='utf-8') as f:
                settings = json.load(f)
        else:
            settings = {}
            settings_path.parent.mkdir(parents=True, exist_ok=True)

        if not isinstance(settings, dict):
            settings = {}

        script_path = Path.home() / ".augment" / "hooks" / "unbound.py"

        # On Windows, invoke via the launcher and quote the path (handles spaces
        # like C:\Users\Jane Doe\ or C:\Program Files\). Use `py -3` if present,
        # falling back to `python`. Set "shell": "powershell" so the quoted
        # command parses right.
        is_windows = platform.system().lower() == "windows"
        if is_windows:
            launcher = "py -3" if shutil.which("py") else "python"
            hook_command = f'{launcher} "{script_path}"'
            extra = {"shell": "powershell"}
        else:
            hook_command = str(script_path)
            extra = None

        hooks_config = build_hooks_block(hook_command, extra=extra)

        if "hooks" not in settings or not isinstance(settings.get("hooks"), dict):
            settings["hooks"] = {}

        for event, new_config in hooks_config.items():
            if event in settings["hooks"] and isinstance(settings["hooks"][event], list):
                existing_config = settings["hooks"][event]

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
                            if _hook_command_matches(hook.get("command", ""), hook_command, script_path, is_windows):
                                our_hook_exists = True
                                break

                if not our_hook_exists:
                    settings["hooks"][event].extend(new_config)
            elif event not in settings["hooks"]:
                settings["hooks"][event] = new_config
            # A foreign non-list hooks[event] is left untouched — never clobber an
            # org's own Augment config in the shared settings file.

        # Set the _HOOK_METADATA flags on our own blocks, even when the hook
        # already exists, so already-installed devices pick them up on re-run.
        for event, flags in _HOOK_METADATA.items():
            blocks = settings["hooks"].get(event)
            if not isinstance(blocks, list):
                continue
            for item in blocks:
                if not isinstance(item, dict):
                    continue
                item_hooks = item.get("hooks")
                if not isinstance(item_hooks, list):
                    # .get's default only covers a missing key, so a scalar
                    # would be iterated here and raise before the isinstance
                    # filter below ever runs.
                    continue
                if any(_hook_command_matches(hook.get("command", ""), hook_command, script_path, is_windows)
                       for hook in item_hooks if isinstance(hook, dict)):
                    metadata = item.get("metadata")
                    if not isinstance(metadata, dict):
                        metadata = {}
                        item["metadata"] = metadata
                    metadata.update(flags)

        # Merge toolPermissions, preserving any foreign rules. Match on our rule
        # identity (toolName + shellInputRegex) so re-running never duplicates.
        existing_perms = settings.get("toolPermissions")
        if not isinstance(existing_perms, list):
            existing_perms = []
        existing_identities = {_tool_permission_identity(r) for r in existing_perms if isinstance(r, dict)}
        for rule in build_tool_permissions_block():
            if _tool_permission_identity(rule) not in existing_identities:
                existing_perms.append(rule)
                existing_identities.add(_tool_permission_identity(rule))
        settings["toolPermissions"] = existing_perms

        with open(settings_path, 'w', encoding='utf-8') as f:
            json.dump(settings, f, indent=2)

        return True

    except json.JSONDecodeError as e:
        print(f"❌ Failed to parse existing settings.json: {e}")
        print("   Please check your settings.json file for syntax errors")
        return False
    except Exception as e:
        print(f"❌ Failed to configure settings: {e}")
        return False


def remove_hooks_from_settings() -> str:
    """Remove our hook entries AND our toolPermissions rules from
    ~/.augment/settings.json, preserving foreign hooks and foreign rules.

    Returns "cleared", "not_found", or "failed".
    """
    settings_path = Path.home() / ".augment" / "settings.json"
    script_path = Path.home() / ".augment" / "hooks" / "unbound.py"
    hook_command = str(script_path)
    is_windows = platform.system().lower() == "windows"

    if not settings_path.exists():
        return "not_found"

    def _is_unbound(cmd: str) -> bool:
        return _hook_command_matches(cmd, hook_command, script_path, is_windows)

    try:
        with open(settings_path, 'r', encoding='utf-8') as f:
            settings = json.load(f)
        if not isinstance(settings, dict):
            return "not_found"

        modified = False

        hooks_block = settings.get("hooks")
        if isinstance(hooks_block, dict):
            for event in list(hooks_block.keys()):
                event_config = hooks_block[event]
                if not isinstance(event_config, list):
                    continue
                new_config = []
                for item in event_config:
                    # Empty `hooks` reads as [] (item dropped); a truthy non-list is kept, not iterated.
                    if isinstance(item, dict) and isinstance(item.get("hooks") or [], list):
                        hooks = item.get("hooks") or []
                        new_hooks = [h for h in hooks
                                     if not isinstance(h, dict)
                                     or not _is_unbound(h.get("command", ""))]
                        removed_ours = new_hooks != hooks
                        if removed_ours:
                            modified = True
                            debug_print(f"Removed unbound hook from {event}")
                        if new_hooks:
                            item["hooks"] = new_hooks
                            # Symmetry with install: drop our flags when the hook
                            # leaves a surviving shared block.
                            if removed_ours:
                                meta = item.get("metadata")
                                if isinstance(meta, dict):
                                    for k in _HOOK_METADATA.get(event, {}):
                                        meta.pop(k, None)
                                    if not meta:
                                        item.pop("metadata", None)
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

        # Strip our toolPermissions rules, preserving foreign ones.
        perms = settings.get("toolPermissions")
        if isinstance(perms, list):
            new_perms = [
                r for r in perms
                if not (isinstance(r, dict) and _tool_permission_identity(r) in _OUR_TOOL_PERMISSION_IDENTITIES)
            ]
            if len(new_perms) != len(perms):
                modified = True
                debug_print("Removed unbound toolPermissions rules")
            if new_perms:
                settings["toolPermissions"] = new_perms
            else:
                del settings["toolPermissions"]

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
        remove_env_var("UNBOUND_AUGMENT_API_KEY")
        # The env copy goes only once config.json holds the key, so a failed config write never strands the hooks.
        if _config_has_key():
            remove_env_var("UNBOUND_DEVICE_TOKEN")
    except Exception:
        pass


# Other Unbound tools' hook dirs; the shared UNBOUND_DEVICE_TOKEN stays while any of them holds a hook.
OTHER_HOOK_DIRS = (
    "~/.claude", "~/.codex", "~/.cursor", "~/.copilot",
    "/Library/Application Support/ClaudeCode", "/etc/claude-code", "%ProgramFiles%/ClaudeCode",
    "/etc/codex", "%ProgramData%/OpenAI/Codex", "/Library/Application Support/Cursor", "/etc/cursor",
    "%ProgramData%/Cursor",
)


def device_token_in_use() -> bool:
    dirs = (Path(os.path.expandvars(os.path.expanduser(d))) for d in OTHER_HOOK_DIRS)
    # A relative path is another OS's entry (/etc on Windows, an unexpanded %VAR% elsewhere).
    return any(p.is_absolute() and (p / "hooks" / "unbound.py").exists() for p in dirs)


def clear_setup() -> bool:
    """Undo all changes made by the setup script."""
    print("=" * 60)
    print("Augment Code Hooks - Clearing Setup")
    print("=" * 60)

    any_cleared = False
    any_failed = False

    status, _ = remove_env_var("UNBOUND_AUGMENT_API_KEY")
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

    _r = _clear_path(Path.home() / ".augment" / "hooks" / "unbound.py", "Augment unbound.py hook")
    if _r == "cleared":
        any_cleared = True
    elif _r == "failed":
        any_failed = True

    for extra in (
        Path.home() / ".augment" / "hooks" / "unbound-setup.py",
        Path.home() / ".augment" / "hooks" / ".last_updated",
    ):
        _r = _clear_path(extra, str(extra))
        if _r == "cleared":
            any_cleared = True
        elif _r == "failed":
            any_failed = True

    settings_status = remove_hooks_from_settings()
    if settings_status == "cleared":
        any_cleared = True
    elif settings_status == "failed":
        print("Failed to clear Unbound hooks in settings.json")
        any_failed = True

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


def detect_install_state() -> str:
    """User-level install state (informational): 'persisted' if this tool's
    Unbound setup already exists on this device, else 'fresh'. User-level setups
    are never tamper-eligible, so 'tampered' is never reported."""
    try:
        return "persisted" if (Path.home() / ".augment" / "hooks" / "unbound.py").exists() else "fresh"
    except Exception as e:
        debug_print(f"detect_install_state failed: {e}")
        return "fresh"


def get_managed_settings_dir() -> Path:
    """System-wide managed (MDM) settings directory for Augment. Mirrors the path
    the MDM setup writes to; keep this in sync with mdm/setup.py."""
    system = platform.system().lower()
    if system in ("darwin", "linux"):
        return Path("/etc/augment")
    elif system == "windows":
        program_data = os.environ.get("ProgramData", r"C:\ProgramData")
        return Path(program_data) / "Augment"
    raise OSError(f"Unsupported operating system: {system}")


def _managed_settings_has_our_hook(managed_dir: Path) -> bool:
    """True if /etc/augment/settings.json contains a hook command pointing at OUR
    managed script (managed_dir/hooks/unbound.py). Distinguishes an Unbound MDM
    install from the org's OWN Augment managed config (a foreign settings.json
    without our marker). Raises on read/parse failure so the caller fails closed."""
    settings_path = managed_dir / "settings.json"
    if not settings_path.exists():
        return False
    our_script = str(managed_dir / "hooks" / "unbound.py")
    # Our managed hook command always embeds the managed script path (bare or
    # launcher-wrapped). A substring check over the serialized hooks block is
    # marker-specific and immune to the exact command form. Let exceptions
    # (read/JSON errors) propagate so check_enterprise_hooks_conflict fails closed.
    with open(settings_path, "r", encoding="utf-8") as f:
        settings = json.load(f)
    hooks_block = settings.get("hooks") if isinstance(settings, dict) else None
    if not isinstance(hooks_block, dict):
        return False
    return our_script in json.dumps(hooks_block)


def check_enterprise_hooks_conflict() -> bool:
    """True if an Unbound MDM (managed) setup already exists for Augment on this
    device. User-level setup must not run alongside it — the managed config
    already enforces Unbound for every user, so a second user-level install would
    make every hook fire twice. Read-only.

    Detects OUR marker specifically: the managed hook script
    /etc/augment/hooks/unbound.py exists, OR our hook command appears in
    /etc/augment/settings.json's hooks. A FOREIGN /etc/augment/settings.json (the
    org's own Augment managed config, without our marker) is NOT a conflict — the
    user-level install must proceed there.

    Fails CLOSED: on a stat/read/parse exception we cannot prove the box is
    unmanaged, so we assume managed (return True). On a shared host a false
    'unmanaged' would let managed + user hooks both fire (double-deny /
    double-audit); the per-user main() then raises SystemExit(3) and skips, which
    is the safe outcome."""
    try:
        managed_dir = get_managed_settings_dir()
        if (managed_dir / "hooks" / "unbound.py").exists():
            return True
        return _managed_settings_has_our_hook(managed_dir)
    except Exception as e:
        print(f"Warning: could not check for an MDM install ({e!r}); assuming managed and skipping user-level setup.")
        return True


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
        # X-API-KEY off-argv via 0600 temp header file; body off-argv via stdin.
        answer or curl_with_auth(
            [f"X-API-KEY: {api_key}"],
            ["-fsSL", "-X", "POST",
             "-H", "Content-Type: application/json",
             "--data-binary", "@-", url],
            input=data.encode(),
            timeout=seconds,
        )
        debug_print("Setup completion notification sent")
    except Exception as e:
        debug_print(f"Could not notify backend: {e}")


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
MDM_WSL_NAME = "augment-hooks-setup.py"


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

    if debug_mode:
        DEBUG = True
        debug_print("Debug mode enabled")

    if "--backfill" in sys.argv:
        print("[backfill] Augment backfill is not supported.")

    if clear_mode:
        return clear_setup()

    if check_enterprise_hooks_conflict():
        print("\n❌ Skipped — Augment is managed by your organization (MDM).")
        raise SystemExit(3)

    install_macos_certificates()

    print("=" * 60)
    print("Augment Code Setup for Unbound Gateway")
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

    _install_state = detect_install_state()
    _device_id = get_device_identifier()

    if not write_unbound_config(api_key, urls={"base_url": backend_url, "gateway_url": gateway_url, "frontend_url": normalize_url(domain) if domain else None}):
        print("\n❌ Could not write ~/.unbound/config.json")
        return False
    remove_legacy_key_env()

    debug_print("Setting up hooks...")
    if not setup_hooks(gateway_url=gateway_url):
        print("❌ Failed to setup hooks")
        return False
    debug_print("Hooks downloaded successfully")

    debug_print("Configuring Augment settings...")
    if not configure_augment_settings():
        print("❌ Failed to configure Augment settings")
        return False
    debug_print("Augment settings configured successfully")

    print("✅ API key verified and added")
    print("✅ Setup complete")
    print("=" * 60)

    notify_setup_complete(api_key, "augment_code", backend_url=backend_url, install_state=_install_state, serial_number=_device_id,
                          hook_hash=hook_script_hash(Path.home() / ".augment" / "hooks" / "unbound.py"), install_mode="user")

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
