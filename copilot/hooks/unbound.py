#!/usr/bin/env python3
"""
Real-time GitHub Copilot hook event processor.
Reads JSON events from stdin, appends to agent-audit.log, and processes them on stop events.
"""

import sys
import base64
import json
import io
import os
import ntpath
import platform
import plistlib
import posixpath
import stat
import subprocess
from pathlib import Path, PureWindowsPath
from datetime import datetime, timezone
import tempfile
import threading
import time
import hashlib
import re
import shlex
import sqlite3
import shutil
import struct
import urllib.request
import uuid
from contextlib import closing
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlparse, urlunsplit


def _copilot_home():
    return Path(os.environ.get('COPILOT_HOME') or Path.home() / '.copilot').expanduser()


def _copilot_config_path():
    return _copilot_home() / 'config.json'


def _detect_cloud():
    """A cloud agent sandbox: ephemeral disk, no device, no signed-in user, no approver.

    Not the variable alone — anyone can export it, and cloud mode drops the device probe
    and takes the repo gate's answer from the environment. The deciding fact is that the
    cloud loader streams the hook and never writes it down, so an installed hook is a file
    on disk and this is not.
    """
    if not os.environ.get('COPILOT_AGENT_SESSION_ID'):
        return False
    if getattr(sys, 'frozen', False) or os.environ.get('UNBOUND_HOOK_FROZEN') == '1':
        return False
    try:
        return not os.path.isfile(os.path.abspath(__file__))
    except Exception:
        return False


RUNNING_CLOUD = _detect_cloud()


UNBOUND_GATEWAY_URL = os.environ.get(
    "UNBOUND_GATEWAY_URL", "https://api.getunbound.ai"
).rstrip("/")

APPROVAL_TIMEOUT = 4 * 60 * 60

DISCOVERY_DEBOUNCE_SECONDS = 24 * 3600
DISCOVERY_STALE_LOCK_SECONDS = 15 * 60
DISCOVERY_CACHE_PATH = Path.home() / ".unbound" / "discovery-cache.json"
DISCOVERY_LOCK_PATH = Path.home() / ".unbound" / "discovery.lock"
DISCOVERY_DISPATCH_PATH = Path.home() / ".unbound" / "discovery.dispatch.lock"
DISCOVERY_DISPATCH_TTL_SECONDS = 60
DISCOVERY_INSTALL_DIR = Path.home() / ".local" / "share" / "unbound"
DISCOVERY_INSTALL_SH = DISCOVERY_INSTALL_DIR / "install.sh"
DISCOVERY_INSTALL_PS1 = DISCOVERY_INSTALL_DIR / "install.ps1"
DISCOVERY_INSTALL_URL = "https://raw.githubusercontent.com/websentry-ai/coding-discovery-tool/main/install.sh"
DISCOVERY_INSTALL_PS1_URL = "https://raw.githubusercontent.com/websentry-ai/coding-discovery-tool/main/install.ps1"
UNBOUND_CONFIG_PATH = Path.home() / ".unbound" / "config.json"
IDENTITY_CACHE_PATH = Path.home() / ".unbound" / "identity.json"

APPROVAL_POLL_PHASES = (
    (5 * 60,        3),    # 0-5 min: 3s
    (30 * 60,       15),   # 5-30 min: 15s
    (2 * 60 * 60,   60),   # 30 min - 2h: 1min
    (4 * 60 * 60,   120),  # 2h - 4h: 2min
)

# Use user's home directory for logs
LOG_DIR = Path('/tmp/unbound-copilot') if RUNNING_CLOUD else _copilot_home() / "hooks"
AUDIT_LOG = LOG_DIR / "agent-audit.log"
ERROR_LOG_READ_LIMIT = 256 * 1024
ERROR_LOG = LOG_DIR / "error.log"
LAST_REPORT_FILE = LOG_DIR / ".last_error_report"

MCP_DIAG_STAMP_DIR = LOG_DIR / "mcp-diag"
MCP_DIAG_COOLDOWN_SECONDS = 6 * 3600
MCP_DIAG_VERSION = "copilot-v1"
MCP_DIAG_MAX_REPORT_CHARS = 200 * 1024  # stay well under the gateway's 256KB cap
MCP_DIAG_UPLOAD_TIMEOUT_SECONDS = 30
# ~/.claude.json carries per-project history and can run to megabytes.
MCP_DIAG_MAX_CONFIG_BYTES = 20 * 1024 * 1024

# Matches the backend's model-name column, which truncates to the same length before the
# name reaches the catalog every tenant reads.
MAX_MODEL_NAME_CHARS = 255

# Frozen-binary mode (the PyInstaller-packaged `unbound-hook` CLI). The frozen
# binary must make ZERO network calls other than the backend/gateway APIs:
# discovery runs from the locally installed binary instead of a GitHub-fetched
# install.sh. UNBOUND_HOOK_FROZEN=1 lets tests exercise these gates without
# freezing.
RUNNING_FROZEN = bool(getattr(sys, "frozen", False)) or os.environ.get("UNBOUND_HOOK_FROZEN") == "1"
FROZEN_DISCOVERY_BIN = "/opt/unbound/current/unbound-discovery/unbound-discovery"

SHELL_TOOLS = {'bash', 'shell', 'powershell', 'run_in_terminal', 'runInTerminal', 'terminal'}


READ_TOOLS = {'read_file', 'readFile', 'view', 'cat'}
WRITE_TOOLS = {'create_file', 'create', 'createFile', 'write', 'write_file', 'new_file'}
EDIT_TOOLS = {
    'str_replace', 'edit_file', 'editFile', 'apply_patch', 'insert_edit',
    'replace_string_in_file', 'multi_replace_string_in_file',
    # The cloud agent's name for it; unmapped it canonicalises to nothing and the write is waved through.
    'edit',
}

ALLOWED_NON_MCP_HOOK_NAMES = {'Bash', 'Read', 'Write', 'Edit'}
NATIVE_FILE_TOOLS = {'Read', 'Write', 'Edit'}
# INVARIANT: every skill entry below carries a tool_use_id - the native one
# when the tool reports it, otherwise a deterministic synthetic one. The backend
# relies on this: two id-less invocations of one skill with the same arguments
# are byte-identical, so nothing can tell a replay from a genuine repeat.
SKILL_TOOL_NAME = 'Skill'
SKILL_SEARCH_DIRS = (('.copilot', 'skills'), ('.github', 'skills'),
                     ('.agents', 'skills'), ('.claude', 'skills'))
SKILL_INVOKE_RE = re.compile(r'(?:^|\s)/([A-Za-z0-9][A-Za-z0-9._:-]*)')
MANAGED_SKILLS_ROOT = _copilot_home() / 'skills'
UNBOUND_SKILL_PREFIX = 'unbound-'
UNBOUND_SKILL_MARKER = '.unbound-managed'
SKILL_POLICY_STATE_ROOT = Path.home() / '.unbound' / 'skill-policy' / 'copilot'
SKILLS_SYNC_LOCK_PATH = SKILL_POLICY_STATE_ROOT / 'sync.lock'
SKILLS_SYNC_STALE_LOCK_SECONDS = 5 * 60
SKILLS_SYNC_TIMEOUT_SECONDS = 10
SKILL_POLICY_TOOL = 'copilot'
SKILL_POLICY_TOKEN_ENV = 'UNBOUND_DEVICE_TOKEN'
POLICY_CACHE_FILE = LOG_DIR / ".policy_cache.json"
CACHE_TTL_SECONDS = 300
# Repo-scope gate. Straying outside the allowed org is blocked on the first
# write, and the gate keeps no state on disk at all.
POLICY_CHECK_FAILURE_DEFAULT = 'allow'
POLICY_CHECK_FAILURE_BLOCK_REASON = 'policy engine unavailable — please retry'
PRETOOL_USER_MESSAGES_LIMIT = 5
AUDIT_LOG_TOTAL_LIMIT = 100
# Sentinel hook_event_name for the agent-audit.log rows that record which toolCallIds
# were already forwarded, so a later Stop sends only new tool calls. Not a real Copilot
# event: every existing reader filters by its own event name and skips it, and
# cleanup_old_logs prunes it per-session like any other row (no new file, no new state).
FORWARDED_TOOLS_EVENT = '_unbound_forwarded'
# Distinguishes 'carry the old value forward' from 'clear it'.
_UNSET = object()
# Safety net, not the working bound. Entries drop themselves as soon as their tokens
# land or their turn leaves the transcript, so the list tracks a session's unsettled
# turns and can never exceed its length. This only exists so a pathological session
# cannot grow the marker without limit. Sized against real sessions rather than a guess:
# 57 turns at p95 and 301 at the observed maximum, and VS Code sometimes writes the whole
# journal only as the session closes, which leaves every turn of a long session pending
# until SessionEnd. Each entry is a handful of short strings, so 500 is well under a
# hundred kilobytes.
MAX_PENDING_TURNS = 500

# Ensure log directory exists
try:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
except Exception:
    # Fallback to temp directory if home directory is not writable
    LOG_DIR = Path(tempfile.gettempdir()) / "copilot-hooks"
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    AUDIT_LOG = LOG_DIR / "agent-audit.log"
    ERROR_LOG = LOG_DIR / "error.log"
    LAST_REPORT_FILE = LOG_DIR / ".last_error_report"
    POLICY_CACHE_FILE = LOG_DIR / ".policy_cache.json"


_cached_api_key = None
_reporting_error = False


SKILL_LOADED_WINDOW = 10
SKILL_TRANSCRIPT_TAIL_BYTES = 4 * 1024 * 1024


def _skill_policy_transcript_tail(path):
    try:
        with open(path, 'rb') as transcript_file:
            size = os.fstat(transcript_file.fileno()).st_size
            start = max(0, size - SKILL_TRANSCRIPT_TAIL_BYTES)
            transcript_file.seek(start)
            data = transcript_file.read(SKILL_TRANSCRIPT_TAIL_BYTES)
    except OSError:
        return []
    if start:
        boundary = data.find(b'\n')
        if boundary < 0:
            return []
        data = data[boundary + 1:]
    return data.splitlines()


def _skill_policy_valid_slug(value):
    return isinstance(value, str) and bool(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?', value))


def _managed_skill_dirs():
    try:
        return sorted(
            (
                entry for entry in MANAGED_SKILLS_ROOT.iterdir()
                if entry.is_dir() and not entry.is_symlink()
                and (entry / UNBOUND_SKILL_MARKER).is_file()
                and not (entry / UNBOUND_SKILL_MARKER).is_symlink()
            ),
            key=lambda entry: entry.name,
        )
    except Exception:
        return []


def _managed_skill_slug(directory):
    name = directory.name
    if not name.startswith(UNBOUND_SKILL_PREFIX):
        return None
    slug = name[len(UNBOUND_SKILL_PREFIX):]
    return slug if _skill_policy_valid_slug(slug) else None


def installed_skill_report():
    report = []
    for directory in _managed_skill_dirs():
        slug = _managed_skill_slug(directory)
        if not slug:
            continue
        skill_file = directory / 'SKILL.md'
        if skill_file.is_symlink():
            continue
        try:
            digest = hashlib.sha256(skill_file.read_bytes()).hexdigest()
        except OSError:
            continue
        report.append({'slug': slug, 'sha256': digest})
    return report


def _managed_skill_state(slug):
    directory = MANAGED_SKILLS_ROOT / (UNBOUND_SKILL_PREFIX + slug)
    state = {'path': directory, 'exists': False, 'managed': False, 'sha256': None}
    try:
        state['exists'] = directory.is_dir()
        if state['exists']:
            marker = directory / UNBOUND_SKILL_MARKER
            skill_file = directory / 'SKILL.md'
            state['managed'] = (
                not directory.is_symlink()
                and marker.is_file()
                and not marker.is_symlink()
                and not skill_file.is_symlink()
            )
            if state['managed']:
                state['sha256'] = hashlib.sha256(skill_file.read_bytes()).hexdigest()
    except Exception:
        pass
    return state


def _valid_skill_entry(entry):
    if not isinstance(entry, dict):
        return False
    slug = entry.get('slug')
    content = entry.get('content')
    if not _skill_policy_valid_slug(slug) or not isinstance(content, str) or not content:
        return False
    data = content.encode('utf-8')
    if len(data) > 1024 * 1024:
        return False
    wire_hash = entry.get('sha256')
    if (
        not isinstance(wire_hash, str)
        or not re.fullmatch(r'[0-9a-f]{64}', wire_hash)
        or wire_hash != hashlib.sha256(data).hexdigest()
    ):
        return False
    state = _managed_skill_state(slug)
    return not state['exists'] or state['managed']


def _valid_skill_plan(plan):
    if not isinstance(plan, dict):
        return False
    installs = plan.get('install', [])
    removals = plan.get('remove', [])
    if not isinstance(installs, list) or not isinstance(removals, list):
        return False
    install_slugs = []
    for entry in installs:
        if not _valid_skill_entry(entry):
            return False
        install_slugs.append(entry['slug'])
    if len(install_slugs) != len(set(install_slugs)):
        return False
    if any(not _skill_policy_valid_slug(slug) for slug in removals):
        return False
    if len(removals) != len(set(removals)):
        return False
    return not set(install_slugs).intersection(removals)


def install_injected_skills(inject_skills):
    succeeded = True
    try:
        entries = inject_skills if isinstance(inject_skills, list) else []
        for entry in entries:
            slug = entry.get('slug') if isinstance(entry, dict) else None
            try:
                content = entry.get('content') if isinstance(entry, dict) else None
                if not _skill_policy_valid_slug(slug):
                    log_error(f"skill injection rejected slug: {str(slug)[:64]!r}", 'skill_injection')
                    succeeded = False
                    continue
                if not isinstance(content, str) or not content:
                    log_error(f"skill injection rejected empty content for slug: {slug}", 'skill_injection')
                    succeeded = False
                    continue
                data = content.encode('utf-8')
                if len(data) > 1024 * 1024:
                    log_error(f"skill injection rejected oversized content for slug: {slug}", 'skill_injection')
                    succeeded = False
                    continue
                expected = hashlib.sha256(data).hexdigest()
                wire_hash = entry.get('sha256')
                if (
                    not isinstance(wire_hash, str)
                    or not re.fullmatch(r'[0-9a-f]{64}', wire_hash)
                    or wire_hash != expected
                ):
                    log_error(f"skill injection hash mismatch for {slug}", 'skill_injection')
                    succeeded = False
                    continue

                state = _managed_skill_state(slug)
                directory = state['path']
                if state['exists'] and not state['managed']:
                    log_error(f"skill dir not unbound-managed, skipping install: {directory}", 'skill_injection')
                    succeeded = False
                    continue
                if state['managed'] and state['sha256'] == expected:
                    continue

                created = not state['exists']
                directory.mkdir(parents=True, exist_ok=True)
                if created:
                    try:
                        marker_fd = os.open(
                            str(directory / UNBOUND_SKILL_MARKER),
                            os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                            0o600,
                        )
                        os.close(marker_fd)
                    except OSError:
                        try:
                            directory.rmdir()
                        except OSError:
                            pass
                        raise

                fd, temp_path = tempfile.mkstemp(dir=str(directory), prefix='.SKILL.', suffix='.tmp')
                try:
                    with os.fdopen(fd, 'wb') as temp_file:
                        temp_file.write(data)
                    os.replace(temp_path, str(directory / 'SKILL.md'))
                except Exception:
                    try:
                        os.unlink(temp_path)
                    except OSError:
                        pass
                    raise
            except Exception as exc:
                log_error(f"skill injection failed for {str(slug)[:64]}: {exc}", 'skill_injection')
                succeeded = False
    except Exception as exc:
        log_error(f"skill injection failed: {exc}", 'skill_injection')
        succeeded = False
    return succeeded


def prune_injected_skills(remove_skills):
    try:
        entries = remove_skills if isinstance(remove_skills, list) else []
        for slug in entries:
            try:
                if not _skill_policy_valid_slug(slug):
                    log_error(f"skill prune rejected slug: {str(slug)[:64]!r}", 'skill_injection')
                    continue
                directory = MANAGED_SKILLS_ROOT / (UNBOUND_SKILL_PREFIX + slug)
                if not directory.is_dir():
                    continue
                marker = directory / UNBOUND_SKILL_MARKER
                if directory.is_symlink() or not marker.is_file() or marker.is_symlink():
                    log_error(f"skill dir not unbound-managed, skipping prune: {directory}", 'skill_injection')
                    continue
                shutil.rmtree(directory)
            except Exception as exc:
                log_error(f"skill prune failed for {str(slug)[:64]}: {exc}", 'skill_injection')
    except Exception as exc:
        log_error(f"skill prune failed: {exc}", 'skill_injection')


def _skills_lock_acquire():
    try:
        SKILLS_SYNC_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        try:
            return os.open(str(SKILLS_SYNC_LOCK_PATH), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            try:
                age = time.time() - SKILLS_SYNC_LOCK_PATH.stat().st_mtime
            except OSError:
                age = SKILLS_SYNC_STALE_LOCK_SECONDS + 1
            if age < SKILLS_SYNC_STALE_LOCK_SECONDS:
                return None
            try:
                SKILLS_SYNC_LOCK_PATH.unlink()
                return os.open(str(SKILLS_SYNC_LOCK_PATH), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except OSError:
                return None
    except OSError:
        return None


def _skills_lock_release(lock_fd):
    if lock_fd is None:
        return
    try:
        os.close(lock_fd)
    except OSError:
        pass
    try:
        SKILLS_SYNC_LOCK_PATH.unlink()
    except OSError:
        pass


class _SkillSyncNoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        return None


def _curl_config_value(value):
    # curl -K strings unescape backslash sequences, so escape them for the JSON body to survive.
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _skill_sync_with_nscurl(url, api_key, payload):
    """None when curl should send it. A sync is safe to repeat, so that is after any failure."""
    try:
        if _nscurl_usable(url):
            result = _post_with_nscurl(url, api_key, json.dumps(payload).encode(), SKILLS_SYNC_TIMEOUT_SECONDS)
            # One over the size limit goes back unparsed, and the caller refuses it.
            if result and result.returncode == 0 and (
                    len(result.stdout) > 4 * 1024 * 1024 or isinstance(json.loads(result.stdout), dict)):
                return result
    except Exception:
        pass
    return None


def _request_skill_sync(api_key, payload):
    # Header and body go in a curl config on stdin, so the key never shows in the process list.
    config = (
        'header = ' + _curl_config_value(f'Authorization: Bearer {api_key}') + '\n'
        'header = "Content-Type: application/json"\n'
        'data-binary = ' + _curl_config_value(json.dumps(payload)) + '\n'
    )
    url = f'{UNBOUND_GATEWAY_URL}/v1/hooks/skills/sync'
    try:
        result = _skill_sync_with_nscurl(url, api_key, payload) or subprocess.run(
            _curl_base() + ['-fsS', '--max-filesize', str(4 * 1024 * 1024 + 1), '-K', '-',
             '--', url],
            input=config.encode('utf-8'), capture_output=True,
            timeout=SKILLS_SYNC_TIMEOUT_SECONDS,
            # The sync child is detached with no console, so curl.exe would open its own window.
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
        )
    except Exception as exc:
        log_error(f'skills sync request failed: {type(exc).__name__}', 'skill_injection')
        return None
    if result.returncode != 0:
        log_error(f'skills sync request failed: curl exit {result.returncode}', 'skill_injection')
        return None
    body = result.stdout
    if not body or len(body) > 4 * 1024 * 1024:
        return None
    try:
        plan = json.loads(body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return plan if isinstance(plan, dict) else None


def _sync_skills_once(api_key):
    lock_fd = _skills_lock_acquire()
    if lock_fd is None:
        return
    try:
        plan = _request_skill_sync(api_key, {'installed': installed_skill_report(), 'app_label': SKILL_POLICY_TOOL})
        if plan is None:
            return
        if not _valid_skill_plan(plan):
            log_error('skills sync rejected invalid plan', 'skill_injection')
            return
        if not install_injected_skills(plan.get('install', [])):
            return
        prune_injected_skills(plan.get('remove', []))
    except Exception as exc:
        log_error(f'skills sync failed: {type(exc).__name__}', 'skill_injection')
    finally:
        _skills_lock_release(lock_fd)


def _dispatch_skills_sync(api_key):
    try:
        if not api_key:
            return
        if RUNNING_FROZEN:
            command = [sys.executable, 'sync-skills', SKILL_POLICY_TOOL]
        else:
            script = os.path.abspath(__file__)
            if not os.path.isfile(script):
                return
            command = [sys.executable, script, '--sync-skills']
        kwargs = {
            'stdin': subprocess.DEVNULL,
            'stdout': subprocess.DEVNULL,
            'stderr': subprocess.DEVNULL,
            'close_fds': True,
            'env': {**os.environ, SKILL_POLICY_TOKEN_ENV: api_key},
        }
        if os.name == 'nt':
            kwargs['creationflags'] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs['start_new_session'] = True
        subprocess.Popen(command, **kwargs)
    except Exception as exc:
        log_error(f"skills sync dispatch failed: {exc}", 'skill_injection')


def _attach_installed_skill_facts(metadata, event=None):
    installed = installed_skill_report()
    try:
        installed = _skill_policy_visible_inventory(event or {}, installed)
    except Exception as exc:
        log_error(f"skill visible inventory failed: {exc}", 'skill_injection')
    if not installed:
        return
    metadata['installed_skills'] = installed
    try:
        facts = _skill_policy_loaded_facts(event or {})
        if facts['loaded']:
            metadata['loaded_skills'] = sorted(facts['loaded'])
        metadata['skills_loaded_this_session'] = facts['session_count']
    except Exception as exc:
        log_error(f"skill loaded facts failed: {exc}", 'skill_injection')
    try:
        key = _skill_policy_turn_key(event or {})
        if key and _skill_turn_claim_path(key).exists():
            metadata['already_injected_this_turn'] = True
    except OSError:
        pass


def _skill_turn_claim_path(key):
    digest = hashlib.sha256(str(key).encode('utf-8', 'replace')).hexdigest()
    return SKILL_POLICY_STATE_ROOT / 'turn-claims' / digest


def _cleanup_skill_policy_state():
    cutoff = time.time() - 7 * 24 * 3600
    try:
        if not SKILL_POLICY_STATE_ROOT.is_dir():
            return
        for directory in SKILL_POLICY_STATE_ROOT.iterdir():
            if not directory.is_dir() or directory.is_symlink():
                continue
            # Budget per directory: one busy directory must not consume the whole
            # sweep and leave every later one uncollected.
            checked = 0
            for entry in directory.iterdir():
                checked += 1
                if checked > 1000:
                    break
                try:
                    if entry.is_file() and entry.stat().st_mtime < cutoff:
                        entry.unlink()
                except OSError:
                    continue
    except OSError:
        pass


def _claim_skill_injection_turn(event):
    try:
        key = _skill_policy_turn_key(event or {})
        if not key:
            return
        path = _skill_turn_claim_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return
        os.close(fd)
    except OSError:
        pass


def _apply_skill_lifecycle_actions(api_response, api_key):
    if not isinstance(api_response, dict):
        return
    try:
        if api_response.get('remove_skills'):
            lock_fd = _skills_lock_acquire()
            if lock_fd is not None:
                try:
                    prune_injected_skills(api_response.get('remove_skills'))
                finally:
                    _skills_lock_release(lock_fd)
        if api_response.get('sync_skills'):
            _dispatch_skills_sync(api_key)
    except Exception as exc:
        log_error(f"skill lifecycle action failed: {exc}", 'skill_injection')


def _skill_policy_session_id(event):
    return str(event.get('session_id') or event.get('sessionId') or '')


def _skill_policy_turn_key(event):
    session_id = _skill_policy_session_id(event)
    if not session_id:
        return ''
    anchor = get_turn_start_timestamp_for_session(session_id) or event.get('promptId') or event.get('prompt_id')
    return f'{session_id}:{anchor}' if anchor else ''


def _copilot_inventory_path(session_id):
    digest = hashlib.sha256(session_id.encode('utf-8', 'replace')).hexdigest()
    return SKILL_POLICY_STATE_ROOT / 'sessions' / f'{digest}.json'


def _snapshot_copilot_skill_inventory(event):
    session_id = _skill_policy_session_id(event)
    if not session_id:
        return
    try:
        target = _copilot_inventory_path(session_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(installed_skill_report(), sort_keys=True)
        fd, temp_path = tempfile.mkstemp(dir=str(target.parent), prefix='.inventory-', suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as temp_file:
                temp_file.write(payload)
            os.replace(temp_path, target)
        except Exception:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise
    except Exception as exc:
        log_error(f"copilot skill inventory snapshot failed: {exc}", 'skill_injection')


def _skill_policy_visible_inventory(event, physical):
    """Copilot answers a skill installed mid-session with "Skill not found" and does
    not fall back to a file search the way Cursor does, so report only what was on
    disk at SessionStart and let the rest land in the next session."""
    session_id = _skill_policy_session_id(event)
    if not session_id:
        return physical
    try:
        value = json.loads(_copilot_inventory_path(session_id).read_text(encoding='utf-8'))
        if not isinstance(value, list):
            return []
        current = {
            (entry.get('slug'), entry.get('sha256'))
            for entry in physical if isinstance(entry, dict)
        }
        return [
            entry for entry in value
            if isinstance(entry, dict) and (entry.get('slug'), entry.get('sha256')) in current
        ]
    except OSError:
        return physical
    except Exception:
        return []


def _copilot_transcript_path(event):
    candidates = (
        event.get('transcript_path'),
        event.get('transcriptPath'),
        _transcript_path_for_session(event),
    )
    for path in candidates:
        if isinstance(path, str) and path and os.path.isfile(path):
            return path
    session_id = _skill_policy_session_id(event)
    if not session_id or not _safe_skill_segment(session_id):
        return None
    try:
        candidate = _copilot_home() / 'session-state' / session_id / 'events.jsonl'
        return str(candidate) if candidate.is_file() else None
    except OSError:
        return None


def _skill_policy_loaded_facts(event):
    transcript = _copilot_transcript_path(event)
    if not isinstance(transcript, str) or not transcript:
        return {'loaded': set(), 'session_count': 0}
    loaded = set()
    observed = set()
    try:
        lines = _skill_policy_transcript_tail(transcript)
        turns = 0
        in_window = True
        for raw in reversed(lines):
            try:
                entry = json.loads(raw)
            except Exception:
                continue
            if not isinstance(entry, dict):
                continue
            entry_type = entry.get('type')
            if entry_type == 'assistant.turn_start':
                turns += 1
                if turns > SKILL_LOADED_WINDOW:
                    in_window = False
                continue
            if entry_type != 'skill.invoked':
                continue
            data = entry.get('data')
            if not isinstance(data, dict):
                continue
            name = next((data.get(key) for key in ('name', 'skillName', 'skill_name', 'skill')
                         if isinstance(data.get(key), str) and data.get(key)), '')
            slug = name[len(UNBOUND_SKILL_PREFIX):] if name.startswith(UNBOUND_SKILL_PREFIX) else ''
            if _skill_policy_valid_slug(slug):
                observed.add(slug)
                if in_window:
                    loaded.add(slug)
    except OSError:
        pass
    try:
        with open(transcript, 'rb') as transcript_file:
            for raw in transcript_file:
                try:
                    entry = json.loads(raw)
                except Exception:
                    continue
                if not isinstance(entry, dict) or entry.get('type') != 'skill.invoked':
                    continue
                data = entry.get('data')
                if not isinstance(data, dict):
                    continue
                name = next((data.get(key) for key in ('name', 'skillName', 'skill_name', 'skill')
                             if isinstance(data.get(key), str) and data.get(key)), '')
                slug = name[len(UNBOUND_SKILL_PREFIX):] if name.startswith(UNBOUND_SKILL_PREFIX) else ''
                if _skill_policy_valid_slug(slug):
                    observed.add(slug)
    except OSError:
        pass
    return {'loaded': loaded, 'session_count': len(observed)}


def _skill_roots(cwd):
    """Directories a skill root may hang off: every given root's ancestors,
    plus home. Accepts one path or several."""
    starts = [cwd] if isinstance(cwd, str) else list(cwd or [])
    roots = []
    for start in starts:
        if start:
            roots += _trusted_ancestors(Path(start))
    roots.append(Path.home())
    return {str(r).replace('\\', '/') for r in roots}


def _skill_name_from_path(file_path, cwd=None):
    """Skill name when a path sits under a real skill root, else None. The root
    must hang off cwd's ancestry or home, so a lookalike such as
    <project>/fixtures/.cursor/skills/x/SKILL.md is not counted. Separators are
    normalised because hook payloads use '/' even on Windows."""
    try:
        if not isinstance(file_path, str):
            return None
        parts = file_path.replace('\\', '/').split('/')
        if len(parts) < 4 or parts[-1] != 'SKILL.md':
            return None
        allowed = _skill_roots(cwd)
        for root in SKILL_SEARCH_DIRS:
            span = len(root)
            for i in range(len(parts) - span - 1):
                if tuple(parts[i:i + span]) != tuple(root):
                    continue
                if '/'.join(parts[:i]) in allowed:
                    return parts[-2]
        return None
    except Exception:
        return None

def _trusted_ancestors(start):
    """Ancestors of `start`, stopping before the first directory another local
    user could write to. Without this the walk reaches shared dirs like /tmp,
    where anyone can plant a SKILL.md and spoof skill telemetry."""
    out = []
    try:
        uid = os.getuid()
    except AttributeError:
        uid = None  # Windows: no uid model, fall back to the plain walk
    for path in [start] + list(start.parents):
        if uid is not None:
            try:
                info = path.stat()
            except OSError:
                break
            # 0o022: group- or world-writable, both plantable by another user.
            if info.st_uid not in (uid, 0) or (info.st_mode & 0o022):
                break
        out.append(path)
    return out


def _safe_skill_segment(value):
    """A path segment safe to join or glob: no traversal, no separators, no
    glob metacharacters, and nothing Windows reads as a drive or UNC root,
    which joinpath would treat as absolute and use to escape containment."""
    return bool(value) and '/' not in value and '\\' not in value \
        and '..' not in value and ':' not in value \
        and not any(ch in value for ch in '*?[')


# Read cap for the content hash. It must equal the discovery scanner's own cap
# (MAX_CONFIG_FILE_SIZE), because the hash below has to byte-match what the
# scanner reports for the same file — a drift here silently stops a reported
# hash from ever matching a discovered body.
SKILL_CONTENT_HASH_MAX_BYTES = 50 * 1024


def _skill_content_hash(skill_path):
    """SHA256 identity of the SKILL.md a run used, so the backend can tie the
    run to an exact discovered body. The recipe mirrors the scanner exactly:
    ``sha256("<file_name>:<content>")`` where content is read the same way the
    scanner reads it — ``read_text`` (which folds CRLF to LF) up to the cap, and
    a byte-truncated read only above it. None when the file cannot be read."""
    try:
        path = Path(skill_path)
        if path.stat().st_size > SKILL_CONTENT_HASH_MAX_BYTES:
            with open(path, 'rb') as handle:
                content = handle.read(SKILL_CONTENT_HASH_MAX_BYTES).decode('utf-8', errors='replace')
        else:
            content = path.read_text(encoding='utf-8', errors='replace')
        return hashlib.sha256(('%s:%s' % (path.name, content)).encode('utf-8')).hexdigest()
    except Exception:
        return None


def _resolve_skill_path(skill, cwd):
    """Absolute path of an invoked skill's SKILL.md, or None when it does not
    resolve. Requiring a real file on disk is what keeps non-skill tokens out."""
    try:
        prefix, _, name = (skill or '').rpartition(':')
        segments = prefix.split('/') if prefix else []
        if not _safe_skill_segment(name):
            return None
        if not all(_safe_skill_segment(segment) for segment in segments):
            return None
        nested = segments
        roots = []
        if cwd:
            roots = _trusted_ancestors(Path(cwd))
        roots.append(Path.home())
        for root in roots:
            for skill_dir in SKILL_SEARCH_DIRS:
                base = root.joinpath(*nested, *skill_dir)
                candidate = base / name / 'SKILL.md'
                if candidate.is_file():
                    return str(candidate)
                # Bundled skills sit one level deeper (skills/<bundle>/<name>).
                # Several bundles sharing a name is ambiguous, so resolve
                # nothing rather than attach the wrong path to a join key.
                matches = sorted(base.glob('*/%s/SKILL.md' % name))
                if len(matches) > 1:
                    return None
                if matches:
                    return str(matches[0])
        return None
    except Exception:
        return None


def _skill_tool_uses_from_events(skill_events, cwd, turn_key=None):
    """Skill invocations from Copilot's session event stream, keyed to the turn
    so a later turn's use of the same skill is a distinct row. `skill.invoked` is
    undocumented and unversioned, so each field is probed across plausible names
    and a missing path falls back to resolving the name on disk."""
    entries = []
    try:
        for event in skill_events or []:
            if not isinstance(event, dict):
                continue
            data = event.get('data')
            if not isinstance(data, dict):
                continue
            name = ''
            for key in ('name', 'skillName', 'skill_name', 'skill'):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    name = value.strip()
                    break
            path = ''
            for key in ('path', 'skillPath', 'skill_path', 'filePath', 'file_path'):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    path = value.strip()
                    break
            # The name field may itself be a path; derive the skill from it.
            if name and ('/' in name or os.sep in name):
                parts = [seg for seg in name.replace(os.sep, '/').split('/') if seg]
                if parts and parts[-1] == 'SKILL.md':
                    path = path or name
                    parts = parts[:-1]
                name = parts[-1] if parts else ''
            if not name:
                continue
            # The event payload is undocumented, so only trust a path that is
            # really a skill file on disk AND names the same skill; otherwise a
            # valid path for a different skill would misattribute the row.
            path_name = _skill_name_from_path(path, cwd) if path else None
            if not (path_name == name and os.path.isfile(path)):
                path = _resolve_skill_path(name, cwd) or ''
                # No path means no evidence this name is a real skill. Every
                # other detector requires that, and an unjoinable row is worse
                # than none, so drop it rather than watermark it as sent.
                if not path:
                    continue
            # The envelope id is unique per event, so it keeps repeat invocations
            # distinct without depending on turn text, which repeats verbatim
            # across identical turns. Index only backs it up if an id is absent.
            key = 'skill\x1f%s\x1f%s\x1f%s\x1f%s\x1f%s' % (
                event.get('id') or '', turn_key or '', name, path, len(entries))
            entries.append({
                'type': 'PostToolUse',
                'tool_name': SKILL_TOOL_NAME,
                'tool_input': {'skill': name, 'args': ''},
                'tool_response': {},
                'tool_use_id': 'unb-' + hashlib.sha256(
                    key.encode('utf-8', 'replace')).hexdigest()[:24],
                'skill_name': name,
                'skill_path': path,
                'content_hash': _skill_content_hash(path),
            })
    except Exception:
        return []
    return entries


def _skill_tool_uses_from_prompt(prompt, cwd, session_id, stamp):
    """Skill invocations named in a prompt, as tool_use entries. This tool loads
    a skill by injecting SKILL.md into context rather than calling a tool, so
    the token in the prompt is the only signal the hook can see."""
    entries = []
    try:
        seen = set()
        for match in SKILL_INVOKE_RE.finditer(prompt or ''):
            name = match.group(1)
            if name in seen:
                continue
            seen.add(name)
            path = _resolve_skill_path(name, cwd)
            if not path:
                continue
            key = '\x1f'.join((str(session_id or ''), name, str(stamp or ''), str(len(entries))))
            entries.append({
                'type': 'PostToolUse',
                'tool_name': SKILL_TOOL_NAME,
                'tool_input': {'skill': name, 'args': ''},
                'tool_response': {},
                'tool_use_id': 'unb-' + hashlib.sha256(
                    key.encode('utf-8', 'replace')).hexdigest()[:24],
                'skill_name': name,
                'skill_path': path,
                'content_hash': _skill_content_hash(path),
            })
    except Exception:
        return []
    return entries


def _should_report():
    """Rate limit: max 1 remote error report per 60 seconds. Fails closed."""
    try:
        if LAST_REPORT_FILE.exists():
            mtime = LAST_REPORT_FILE.stat().st_mtime
            if (datetime.now().timestamp() - mtime) < 60:
                return False
        LAST_REPORT_FILE.touch()
        return True
    except Exception:
        return False


def redact_secrets(text, key=None):
    text = re.sub(r'(?i)\bBearer\s+\S+', 'Bearer [REDACTED]', str(text))
    if key and len(key) >= 8:
        text = text.replace(key, '[REDACTED]')
    return text


# Stock nscurl on macOS 26+ negotiates post-quantum key exchange; the system curl does not.
NSCURL_PATH = '/usr/bin/nscurl'
PROXY_ENV_NAMES = ('https_proxy', 'HTTPS_PROXY', 'all_proxy', 'ALL_PROXY')
CERT_ENV_NAMES = ('CURL_CA_BUNDLE', 'SSL_CERT_FILE', 'SSL_CERT_DIR')
# Holds each request body while nscurl reads it, and `paused`, whose age says how long to stay on curl.
NSCURL_DIR = os.path.expanduser('~/.unbound/nscurl')
NSCURL_PAUSE_SECONDS = 3600
# DNS, refused, offline and TLS failures, and --fast-connect-timeout giving up: the request never left.
NSCURL_NEVER_SENT = re.compile(
    rb'NSURLErrorDomain Code=-(?:1003|1004|1006|1009|1022|120[0-6])\b|_kCFStreamErrorCodeKey=-2106\b')
# All of nscurl's own output that is logged; the rest can name files and addresses.
NSCURL_ERROR_CODE = re.compile(rb'\w+ErrorDomain Code=-?\d+|_kCFStreamErrorCodeKey=-?\d+')
_nscurl_failed = False
_nscurl_error = 'could not start'  # why it failed, for the log


def _curl_base():
    """curl argv prefix, with -q first when it is needed.

    -q makes curl ignore ~/.curlrc. In the sandbox that file is agent-writable and a
    single `insecure` or `resolve` line there redirects the gateway POST below to a server
    of the agent's own -- which answers the pre-tool check, so it decides allow or deny.
    Not on a laptop: there the same file is how a corporate proxy is configured.
    """
    return ["curl", "-q"] if RUNNING_CLOUD else ["curl"]


def report_error_to_gateway(message, category='general', api_key=None, extra=None):
    """Fire-and-forget error report to gateway. Never blocks, never raises."""
    global _reporting_error
    if _reporting_error or not api_key or not _should_report():
        return
    _reporting_error = True
    message = redact_secrets(message, api_key)
    try:
        entry = {'message': message, 'timestamp': datetime.utcnow().isoformat() + 'Z', 'category': category}
        if isinstance(extra, dict):
            entry.update(extra)
        payload = json.dumps({
            'errors': [entry],
            'hook_source': 'copilot',
        })
        _post_in_background(
            _curl_base() + ["-fsSL", "-X", "POST",
             "-H", f"Authorization: Bearer {api_key}",
             "-H", "Content-Type: application/json",
             "--data-binary", "@-",
             f"{UNBOUND_GATEWAY_URL}/v1/hooks/errors"],
            api_key, payload.encode(),
        )
    except Exception:
        pass
    finally:
        _reporting_error = False


def _open_regular(path, mode):
    """Open a regular file in LOG_DIR, or None: a planted FIFO there would block."""
    flags = {'a': os.O_WRONLY | os.O_APPEND | os.O_CREAT,
             'r': os.O_RDONLY, 'rb': os.O_RDONLY,
             'w': os.O_WRONLY | os.O_CREAT | os.O_TRUNC}[mode]
    flags |= getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    fd = os.open(str(path), flags, 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        return None
    if mode == 'rb':
        return os.fdopen(fd, mode)
    return os.fdopen(fd, mode, encoding='utf-8')


def log_error(message, category='general', extra=None):
    """Log error with timestamp to error.log, keeping only last 25 errors."""
    message = redact_secrets(message, _cached_api_key)
    timestamp = datetime.now().astimezone().isoformat().replace('+00:00', 'Z')
    error_entry = f"{timestamp}: {message}\n"

    try:
        handle = _open_regular(ERROR_LOG, 'a')
        if handle is None:
            return
        with handle as f:
            f.write(error_entry)

        # Keep only last 25 errors
        handle = _open_regular(ERROR_LOG, 'rb')
        if handle is not None:
            with handle as f:
                size = os.fstat(f.fileno()).st_size
                if size > ERROR_LOG_READ_LIMIT:
                    f.seek(size - ERROR_LOG_READ_LIMIT)
                    f.readline()
                lines = f.read(ERROR_LOG_READ_LIMIT).decode('utf-8', 'replace').splitlines(True)
            if len(lines) > 25:
                handle = _open_regular(ERROR_LOG, 'w')
                if handle is not None:
                    with handle as f:
                        f.writelines(lines[-25:])
    except Exception:
        pass

    # Report to gateway (fire-and-forget)
    report_error_to_gateway(message, category, _cached_api_key, extra)


def _emit(text):
    """Write a hook response line to stdout, treating a closed reader pipe as
    a benign no-op. The host may close the read end (timeout, cancel, session
    end) before we flush — that is not a hook error."""
    try:
        print(text, flush=True)
    except (BrokenPipeError, OSError):
        # dup2 devnull over the fd in place, so the wrapper's buffered bytes and exit-time flush drain silently.
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        except Exception:
            # No usable fd (tests, detached stream): swap the object instead.
            try:
                sys.stdout = open(os.devnull, "w")
            except Exception:
                pass



# In-process in the sandbox: the cache file sits in agent-writable /tmp, and every reader
# of it -- native-write short-circuit, repo gate, fail-open action -- would trust a plant.
_CLOUD_POLICY_CACHE = {}


def _read_policy_cache_raw():
    """Read and JSON-parse the policy cache file. Returns None on missing/corrupt."""
    if RUNNING_CLOUD:
        return dict(_CLOUD_POLICY_CACHE) or None
    try:
        if not POLICY_CACHE_FILE.exists():
            return None
        with open(POLICY_CACHE_FILE, 'r', encoding='utf-8') as f:
            cache = json.loads(f.read())
        return cache if isinstance(cache, dict) else None
    except (json.JSONDecodeError, OSError):
        return None


def load_policy_cache():
    """Load policy cache from disk. Returns None if missing, corrupt, or expired."""
    cache = _read_policy_cache_raw()
    if cache is None or 'last_synced' not in cache or 'tools_to_check' not in cache:
        return None
    if not isinstance(cache['tools_to_check'], list):
        return None
    return cache


def get_policy_check_failure_action():
    """Read failure-action from cache, defaulting to 'allow'. Ignores TTL."""
    cache = _read_policy_cache_raw()
    if cache is None:
        return POLICY_CHECK_FAILURE_DEFAULT
    value = cache.get('policy_check_failure_action')
    return value if value in ('allow', 'block') else POLICY_CHECK_FAILURE_DEFAULT


def get_unbound_attribution_enabled():
    """Read the org's Unbound attribution setting from cache, defaulting to off. Ignores TTL."""
    cache = _read_policy_cache_raw()
    if cache is None:
        return False
    return cache.get('unbound_attribution_enabled') is True


def get_nscurl_enabled():
    """Whether the gateway lets this org's Macs send with nscurl, defaulting to on. Ignores TTL."""
    return (_read_policy_cache_raw() or {}).get('nscurl_enabled') is not False


def _attribution_footer(trace_id=None):
    """Footer closing a block shown to the user; no ID when no gateway saw the decision."""
    if trace_id:
        return '\n\nEnforced by Unbound · Trace ID ' + trace_id
    return '\n\nEnforced by Unbound'


def _split_attribution_footer(reason, trace_id=None):
    """(reason without its trailing footer, footer), so the footer can be shown last."""
    footer = _attribution_footer(trace_id)
    # An ask reason carries one trailing newline after the footer (Claude Code layout).
    body = reason.rstrip('\n') if isinstance(reason, str) else ''
    if body.endswith(footer):
        return body[:-len(footer)], footer
    return reason, ''


def get_repo_policies():
    """Repo-scope policies from cache, [] if absent; a stale cache still applies."""
    cache = _read_policy_cache_raw()
    if cache is None:
        return []
    policies = cache.get('repo_policies')
    return policies if isinstance(policies, list) else []


def save_policy_cache(tools_to_check=None, policy_check_failure_action=None, repo_policies=None, unbound_attribution_enabled=None, nscurl_enabled=None):
    """Write policy cache to disk. None for any field preserves the prior value.
    last_synced moves only when tools_to_check is written, so a stale tool list still expires."""
    try:
        if not RUNNING_CLOUD:
            POLICY_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        prior = _read_policy_cache_raw() or {}
        tools_refreshed = tools_to_check is not None
        if tools_to_check is None:
            tools_to_check = prior.get('tools_to_check', [])
        if policy_check_failure_action not in ('allow', 'block'):
            policy_check_failure_action = get_policy_check_failure_action()
        if not isinstance(repo_policies, list):
            repo_policies = get_repo_policies()
        if not isinstance(unbound_attribution_enabled, bool):
            unbound_attribution_enabled = prior.get('unbound_attribution_enabled') is True
        if not isinstance(nscurl_enabled, bool):
            nscurl_enabled = prior.get('nscurl_enabled')
        cache = {
            'tools_to_check': tools_to_check,
            'policy_check_failure_action': policy_check_failure_action,
            'repo_policies': repo_policies,
            'unbound_attribution_enabled': unbound_attribution_enabled,
            'nscurl_enabled': nscurl_enabled,
        }
        last_synced = datetime.utcnow().isoformat() + 'Z' if tools_refreshed else prior.get('last_synced')
        if last_synced:
            cache['last_synced'] = last_synced
        if RUNNING_CLOUD:
            _CLOUD_POLICY_CACHE.clear()
            _CLOUD_POLICY_CACHE.update(cache)
            return
        with open(POLICY_CACHE_FILE, 'w', encoding='utf-8') as f:
            f.write(json.dumps(cache))
    except (OSError, TypeError):
        pass


def _cache_policies_from_response(api_response):
    """Without this a session never loads policies and the gate cannot fire."""
    if not isinstance(api_response, dict):
        return
    if (
        'tools_to_check' in api_response
        or 'policy_check_failure_action' in api_response
        or 'repo_policies' in api_response
        or 'unbound_attribution_enabled' in api_response
        or 'nscurl_enabled' in api_response
    ):
        save_policy_cache(
            tools_to_check=api_response.get('tools_to_check'),
            policy_check_failure_action=api_response.get('policy_check_failure_action'),
            repo_policies=api_response.get('repo_policies'),
            unbound_attribution_enabled=api_response.get('unbound_attribution_enabled'),
            # Every refresh carries repo_policies; one without the switch, from an older gateway, means off.
            nscurl_enabled=api_response.get('nscurl_enabled', False if 'repo_policies' in api_response else None),
        )


def is_cache_stale(cache):
    """Check if cached data is older than CACHE_TTL_SECONDS."""
    try:
        synced = datetime.fromisoformat(cache['last_synced'].rstrip('Z'))
        age = (datetime.utcnow() - synced).total_seconds()
        return age > CACHE_TTL_SECONDS
    except (ValueError, KeyError):
        return True


# preToolUse reads this file twice before deciding, and in the sandbox it is agent-writable:
# unbounded, a bloated file stalls the read until the hook is killed, which fails OPEN.
CLOUD_AUDIT_READ_LIMIT = 4 * 1024 * 1024


def _load_audit_tail():
    """At most CLOUD_AUDIT_READ_LIMIT bytes from the end of the audit log.

    The budget is on the read itself, not just where it starts. Iterating the handle would
    follow the file as it grows, so a process appending in the background could keep the
    loop going indefinitely -- the same stall the cap exists to prevent.
    """
    logs = []
    try:
        handle = _open_regular(AUDIT_LOG, 'rb')
        if handle is None:
            return logs
        with handle as f:
            size = os.fstat(f.fileno()).st_size
            if size > CLOUD_AUDIT_READ_LIMIT:
                f.seek(size - CLOUD_AUDIT_READ_LIMIT)
                f.readline()  # the seek lands mid-line; that fragment is not parseable
            data = f.read(CLOUD_AUDIT_READ_LIMIT)
    except Exception:
        return logs
    for raw in data.splitlines():
        line = raw.decode('utf-8', 'replace').strip()
        if not line:
            continue
        try:
            logs.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # a line truncated by the budget is simply dropped
    return logs


def load_existing_logs():
    """Load existing logs from agent-audit.log into memory."""
    logs = []
    if AUDIT_LOG.exists():
        # Always bounded in the sandbox: the file is agent-writable and read twice per decision.
        if RUNNING_CLOUD:
            return _load_audit_tail()
        try:
            with open(AUDIT_LOG, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            logs.append(json.loads(line))
                        except json.JSONDecodeError:
                            continue
        except Exception:
            pass
    return logs


def save_logs(logs):
    """Save logs back to agent-audit.log."""
    try:
        AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(AUDIT_LOG, 'w', encoding='utf-8') as f:
            for log in logs:
                f.write(json.dumps(log) + '\n')
    except Exception:
        pass


def append_to_audit_log(event_data):
    """Append event to agent-audit.log."""
    try:
        AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
        handle = _open_regular(AUDIT_LOG, 'a')
        if handle is None:
            return
        with handle as f:
            f.write(json.dumps(event_data) + '\n')
    except Exception:
        pass


def stop_session_key(event):
    """Stable per-session key for the forwarded-tool watermark. Derived from the transcript
    path FIRST -- it is constant for a session and present on every Stop that builds an
    exchange -- so the key never flips between Stops that do and don't carry session_id
    (which would split the watermark and resend the whole history). Falls back to
    session_id only when there is no transcript path."""
    # Type-checked because the floor lookup runs this over historical audit-log rows, and
    # a non-string path there would raise out of the Stop handler and drop the exchange.
    tp = event.get('transcript_path')
    if isinstance(tp, str) and tp:
        p = Path(tp)
        return p.parent.name if p.stem == 'events' else p.stem
    return event.get('session_id') or event.get('sessionId')


def copilot_surface(transcript_path):
    """Which Copilot wrote this turn. The two stores are the only thing that says so,
    and the same check already picks which one to read usage from."""
    if RUNNING_CLOUD:
        return 'cloud'
    if not isinstance(transcript_path, str) or not transcript_path:
        return None
    return 'cli' if Path(transcript_path).stem == 'events' else 'vscode'


def cleanup_old_logs():
    """Manage log file size by keeping only the most recent session's entries once the
    audit log exceeds AUDIT_LOG_TOTAL_LIMIT. The _unbound_forwarded watermark markers are
    handled separately: excluded from session grouping (their key is transcript-derived,
    not the payload session_id, so they must not be mistaken for a distinct session) and
    always retained (last few sessions' consolidated markers), so a long session's dedup
    state is never evicted."""
    logs = load_existing_logs()

    if len(logs) <= AUDIT_LOG_TOTAL_LIMIT:
        return

    def _is_marker(log):
        return log.get('event', {}).get('hook_event_name') == FORWARDED_TOOLS_EVENT

    markers = [log for log in logs if _is_marker(log)]
    entries = [log for log in logs if not _is_marker(log)]

    # Grouped by stop_session_key, the same identity the usage-window floor looks Stops up
    # by. Grouping on the payload session_id instead would drop a Stop that omits it, and
    # the next window would lose its lower bound and recount the session from the start.
    # The two agree whenever session_id is present: for both surfaces the transcript path
    # ends in the session id.
    session_order = []
    seen_sessions = set()
    for log in entries:
        # A kept floor is a Stop at the top of the log; it must not rank its session as oldest.
        if log.get('event', {}).get('hook_event_name') == 'Stop':
            continue
        session_id = stop_session_key(log.get('event', {}))
        if session_id and session_id not in seen_sessions:
            session_order.append(session_id)
            seen_sessions.add(session_id)

    if len(session_order) > 1:
        most_recent_session = session_order[-1]
        kept = [log for log in entries
                if stop_session_key(log.get('event', {})) == most_recent_session]
        # Kept floors keep this branch live on every run, so it caps the size too.
        kept = kept[-AUDIT_LOG_TOTAL_LIMIT:]
    elif len(entries) > AUDIT_LOG_TOTAL_LIMIT:
        kept = entries[-AUDIT_LOG_TOTAL_LIMIT:]
    else:
        kept = entries
    # Each session's last Stop is the floor of its next usage window, so it outlives the trim.
    last_stops = {}
    for log in entries:
        key = stop_session_key(log.get('event', {}))
        if key and log.get('event', {}).get('hook_event_name') == 'Stop':
            # Re-inserted so the 20 kept are the sessions with the most recent Stops.
            last_stops.pop(key, None)
            last_stops[key] = log
    kept_ids = set(map(id, kept))
    floors = [log for log in last_stops.values() if id(log) not in kept_ids][-20:]
    # Always keep the watermark markers (one small consolidated row per session; the
    # active session's is always the newest), bounded to the most recent sessions.
    save_logs(floors + kept + markers[-20:])


def get_forwarded_state(session_id):
    """(forwarded toolCallIds, last-sent text signature) for this session, from the
    consolidated audit-log marker. Lets each Stop send only new tool calls, and skip a
    Stop whose text+tools are both unchanged from the last send.

    This is a best-effort PAYLOAD OPTIMIZATION, not a security control: the audit log is
    user-writable, so a local process could forge `_unbound_forwarded` rows to omit tools
    from the exchange. That's not a new exposure -- the hook already runs as the user and
    the whole endpoint is untrusted; the gateway/proxy plane and its server-side dedup are
    the integrity backstop. Keyed on bare ids only for that reason (never trusted for
    enforcement)."""
    sent, last_sig, prompted, usage_index = set(), None, set(), 0
    if not session_id:
        return sent, last_sig, prompted, usage_index
    for log in load_existing_logs():
        event = log.get('event', {})
        if event.get('hook_event_name') != FORWARDED_TOOLS_EVENT:
            continue
        if event.get('session_id') != session_id:
            continue
        ids = event.get('forwarded_tool_ids')
        if isinstance(ids, list):
            sent.update(ids)
        sig = event.get('text_sig')
        if sig:
            last_sig = sig
        # Advisory like the tool ids above, and with the same caveat: a local writer could
        # seed these to keep prompt text out of an exchange. The hook already runs as the
        # user, who can equally edit the transcript it reads, so this adds no exposure --
        # the gateway's server-side record is the integrity backstop.
        prompt_ids = event.get('forwarded_prompt_ids')
        if isinstance(prompt_ids, list):
            prompted.update(prompt_ids)
        reported = event.get('usage_request_index')
        if isinstance(reported, int) and reported > usage_index:
            usage_index = reported
    return sent, last_sig, prompted, usage_index


def record_forwarded_tool_ids(session_id, tool_ids, text_sig=None, prompt_ids=None, usage_index=None,
                             pending_turns=_UNSET):
    """Persist the forwarded toolCallIds + the last-sent text signature for this session as
    a SINGLE consolidated marker, rewritten (re-appended last) on each Stop. Keeping one
    cumulative marker -- rather than one append per Stop -- means it survives
    cleanup_old_logs' last-N trim in a long session, so old ids aren't forgotten and their
    tool calls resent. Called after a successful send; a failed send simply resends next
    Stop (the backend dedups)."""
    if not session_id:
        return
    merged = set(tool_ids or ())
    merged_prompts = set(prompt_ids or ())
    kept = []
    for log in load_existing_logs():
        ev = log.get('event', {})
        if (ev.get('hook_event_name') == FORWARDED_TOOLS_EVENT
                and ev.get('session_id') == session_id):
            ids = ev.get('forwarded_tool_ids')
            if isinstance(ids, list):
                merged.update(ids)
            old_prompts = ev.get('forwarded_prompt_ids')
            if isinstance(old_prompts, list):
                merged_prompts.update(old_prompts)
            if text_sig is None:
                text_sig = ev.get('text_sig')  # carry forward the last known text sig
            if usage_index is None:
                usage_index = ev.get('usage_request_index')
            if pending_turns is _UNSET:
                pending_turns = ev.get('pending_turns')
            continue  # drop the old marker; a fresh consolidated one is appended below
        kept.append(log)
    kept.append({
        'timestamp': datetime.now().astimezone().isoformat().replace('+00:00', 'Z'),
        'event': {
            'hook_event_name': FORWARDED_TOOLS_EVENT,
            'session_id': session_id,
            'forwarded_tool_ids': sorted(merged),
            'forwarded_prompt_ids': sorted(merged_prompts),
            'text_sig': text_sig,
            'usage_request_index': usage_index if isinstance(usage_index, int) else 0,
            # Turns sent whose tokens or model had not landed yet. Each holds an id and
            # a window, never prompt text: the turn is rebuilt from the transcript.
            'pending_turns': (pending_turns if pending_turns is not _UNSET else []) or [],
        },
    })
    save_logs(kept)


def get_recent_user_prompts_for_session(session_id, n):
    if not session_id or n <= 0:
        return []

    logs = load_existing_logs()
    prompts = []
    for log in logs:
        event = log.get('event', {})
        if event.get('hook_event_name') != 'UserPromptSubmit':
            continue
        if event.get('session_id') != session_id:
            continue
        prompt = event.get('prompt')
        if prompt:
            prompts.append(prompt)
    return prompts[-n:]


def get_session_start_model(session_id):
    """Return the model from the audit-logged SessionStart event for a session.
    VS Code's SessionStart payload carries `model`; latest entry wins."""
    if not session_id:
        return None
    found = None
    for log in load_existing_logs():
        event = log.get('event', {})
        if event.get('hook_event_name') != 'SessionStart':
            continue
        if event.get('session_id') != session_id:
            continue
        model = event.get('model')
        if model:
            found = model
    return found


def get_turn_start_timestamp_for_session(session_id):
    """First UserPromptSubmit of the turn; turn start. Typing while Copilot is still
    working adds prompts to the running turn, and anchoring on the last would start the
    turn after work the earlier prompt had already caused. The Stop being handled is
    already logged, so the turn it closed is reported through completed_start."""
    if not session_id:
        return None
    turn_start = None
    completed_start = None
    for log in load_existing_logs():
        event = log.get('event', {})
        if event.get('session_id') != session_id:
            continue
        name = event.get('hook_event_name')
        if name == 'UserPromptSubmit':
            if turn_start is None:
                turn_start = log.get('timestamp')
        elif name == 'Stop':
            if turn_start is not None:
                completed_start = turn_start
            turn_start = None
    return turn_start or completed_start


def _transcript_path_for_session(event):
    """SessionEnd carries sessionId, timestamp, cwd and reason but no transcript path, so
    recover it from the newest event of this session that had one. Matched by
    stop_session_key, the identity the window floor and log cleanup also use, so a row that
    omits session_id is not passed over."""
    key = stop_session_key(event)
    if not key:
        return None
    for log in reversed(load_existing_logs()):
        logged = log.get('event', {})
        if stop_session_key(logged) != key:
            continue
        path = logged.get('transcript_path')
        if isinstance(path, str) and path:
            return path
    return None


def build_turn_request_id(session_id, turn_id):
    """Stable id for one turn, keyed on the transcript's own id for its user message.

    Unique per request by construction, which a hash of the turn's text is not: a session
    can hold two turns whose prompt AND reply are byte-identical.
    KEEP IN SYNC: ai-gateway-data coding_tools_backfill_service, which derives the same
    id and must accept this keying before a device running it reports a turn."""
    return str(uuid.uuid5(
        uuid.NAMESPACE_OID, 'turn:copilot:%s:%s' % (session_id, turn_id)))


def get_session_marker(session_key):
    """The consolidated per-session marker, or an empty dict."""
    if not session_key:
        return {}
    for log in reversed(load_existing_logs()):
        event = log.get('event', {})
        if (event.get('hook_event_name') == FORWARDED_TOOLS_EVENT
                and event.get('session_id') == session_key):
            return event
    return {}


def is_autopilot_continuation(data):
    """True for the user.message autopilot writes to nudge itself on, which nobody typed.

    It carries no content -- the instruction sits in transformedContent -- so treating it
    as a prompt starts a turn the user never began. VS Code emits no such entry.

    Empty content is required whichever marker matched, so text a user actually typed is
    reported however the entry around it is labelled."""
    if not isinstance(data, dict):
        return False
    content = data.get('content')
    empty = not (content.strip() if isinstance(content, str) else content)
    return empty and bool(data.get('isAutopilotContinuation')
                          or data.get('source') == 'system')


def _email_domain(email: Optional[str]) -> Optional[str]:
    try:
        if email and '@' in email:
            domain = email.rsplit('@', 1)[1].strip().lower()
            return domain or None
    except Exception:
        pass
    return None


def _config_email() -> Optional[str]:
    """The email the installer wrote to ~/.unbound/config.json. Never raises."""
    try:
        with open(UNBOUND_CONFIG_PATH, 'r', encoding='utf-8') as f:
            cfg = json.loads(f.read())
        if isinstance(cfg, dict):
            return (cfg.get('email') or '').strip() or None
    except Exception:
        pass
    return None


def _copilot_login() -> Tuple[Optional[str], Optional[str]]:
    """The account `copilot login` recorded. JSONC, so comments come out first."""
    try:
        raw = _copilot_config_path().read_text(encoding='utf-8')
    except Exception:
        return None, None
    try:
        cfg = json.loads(re.sub(r'^\s*//.*$', '', raw, flags=re.M))
        user = cfg.get('lastLoggedInUser')
        if not isinstance(user, dict):
            users = cfg.get('loggedInUsers')
            user = users[0] if isinstance(users, list) and users else None
        if not isinstance(user, dict):
            return None, None
        login = (user.get('login') or '').strip() or None
        host = (user.get('host') or '').strip() or None
        return login, host
    except Exception:
        log_error('copilot config unparsable, account not reported', 'config')
        return None, None


_COPILOT_USER_CACHE_MAX_BYTES = 1024 * 1024
_COPILOT_USER_CACHE_MAX_AGE_SECONDS = 7 * 24 * 3600


def _copilot_user_cache_path() -> Optional[Path]:
    if _is_windows():
        base = os.environ.get('LOCALAPPDATA')
        return Path(base) / 'copilot' / 'copilot-user-cache.json' if base else None
    if platform.system() == 'Darwin':
        return Path.home() / 'Library' / 'Caches' / 'copilot' / 'copilot-user-cache.json'
    return Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache') / 'copilot' / 'copilot-user-cache.json'


def _github_org_id(response: Dict) -> Optional[str]:
    """The seat's org: organization_login_list names the orgs granting it, organization_list carries their IDs."""
    orgs = response.get('organization_list')
    seat = response.get('organization_login_list')
    seat = {o.lower() for o in seat if isinstance(o, str)} if isinstance(seat, list) else None
    ids = sorted(o['id'] for o in orgs if isinstance(o, dict) and isinstance(o.get('id'), int)
                 and (seat is None or str(o.get('login') or '').lower() in seat)) if isinstance(orgs, list) else []
    return str(ids[0]) if ids else None


def _copilot_cached_seat(login: str) -> Tuple[Optional[str], Optional[str]]:
    path = _copilot_user_cache_path()
    try:
        if path is None or path.stat().st_size > _COPILOT_USER_CACHE_MAX_BYTES:
            return None, None
        raw = path.read_text(encoding='utf-8')
        entries = json.loads(re.sub(r'^\s*//.*$', '', raw, flags=re.M)).get('copilotUserCache')
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError, AttributeError) as error:
        log_error(f'copilot user cache unreadable: {type(error).__name__}', 'identity')
        return None, None
    newest = None
    for entry in entries.values() if isinstance(entries, dict) else ():
        response = entry.get('response') if isinstance(entry, dict) else None
        if not isinstance(response, dict) or str(response.get('login') or '').lower() != login.lower():
            continue
        try:
            at = datetime.fromisoformat(str(entry.get('retrievedAt')).replace('Z', '+00:00')).timestamp()
        except ValueError:
            continue
        if time.time() - at > _COPILOT_USER_CACHE_MAX_AGE_SECONDS:
            continue
        if newest is None or at > newest[0]:
            newest = (at, response)
    if newest is None:
        return None, None
    response = newest[1]
    sku = response.get('access_type_sku')
    return (sku.strip() or None) if isinstance(sku, str) else None, _github_org_id(response)


_VSCODE_COPILOT_ACCOUNT_KEY = 'github.copilot-github'
_VSCODE_COPILOT_CHAT_STATE_KEY = 'GitHub.copilot-chat'
_VSCODE_COPILOT_STATE_MAX_BYTES = 4 * 1024 * 1024


def _vscode_state_values(path, keys):
    try:
        uri = f'{path.resolve().as_uri()}?mode=ro'
        marks = ','.join('?' * len(keys))
        with closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as connection:
            rows = connection.execute(
                f'SELECT key, value FROM ItemTable WHERE key IN ({marks}) '
                f'AND length(CAST(value AS BLOB)) <= ?',
                (*keys, _VSCODE_COPILOT_STATE_MAX_BYTES)).fetchall()
    except (OSError, sqlite3.Error) as error:
        log_error(f'vscode copilot account read failed path={path} err={error}', 'identity')
        return {}
    values = {}
    for key, value in rows:
        if isinstance(value, bytes):
            value = value.decode('utf-8', 'replace')
        if isinstance(value, str):
            values[key] = value
    return values


def _vscode_user_dir_of(transcript_path) -> Optional[Path]:
    if not isinstance(transcript_path, str) or not transcript_path:
        return None
    for parent in Path(transcript_path).parents:
        if parent.name in ('workspaceStorage', 'globalStorage'):
            return parent.parent
    return None


def _vscode_copilot_account(user_dir: Optional[Path] = None) -> Tuple[Optional[str], Optional[str]]:
    """The login key survives a sign-out; the sku does not."""
    databases = []
    for user_dir in [user_dir] if user_dir else _vscode_user_dirs():
        path = user_dir / 'globalStorage' / 'state.vscdb'
        try:
            databases.append((path.stat().st_mtime_ns, path))
        except OSError:
            continue
    for _, path in sorted(databases, reverse=True):
        values = _vscode_state_values(path, (_VSCODE_COPILOT_ACCOUNT_KEY, _VSCODE_COPILOT_CHAT_STATE_KEY))
        login = (values.get(_VSCODE_COPILOT_ACCOUNT_KEY) or '').strip()
        if not login:
            continue
        try:
            chat = json.loads(values.get(_VSCODE_COPILOT_CHAT_STATE_KEY) or '{}')
        except json.JSONDecodeError:
            chat = {}
        chat = chat if isinstance(chat, dict) else {}
        sku = chat.get('exp.github.copilot.sku')
        sku = sku.strip() if isinstance(sku, str) else ''
        return (login, sku) if sku else (None, None)
    return None, None


def _vscode_no_account_reason(user_dir: Optional[Path] = None) -> str:
    paths = [d / 'globalStorage' / 'state.vscdb' for d in ([user_dir] if user_dir else _vscode_user_dirs())]
    paths = [p for p in paths if p.is_file()]
    if not paths:
        return 'vscode_not_found'
    read_any = False
    for path in sorted(paths, key=lambda p: p.stat().st_mtime_ns, reverse=True):
        try:
            with closing(sqlite3.connect(f'{path.resolve().as_uri()}?mode=ro', uri=True, timeout=1.0)) as connection:
                row = connection.execute('SELECT value FROM ItemTable WHERE key = ?',
                                         (_VSCODE_COPILOT_ACCOUNT_KEY,)).fetchone()
        except (OSError, sqlite3.Error):
            continue
        read_any = True
        login = row[0] if row else None
        login = login.decode('utf-8', 'replace') if isinstance(login, bytes) else login
        if isinstance(login, str) and login.strip():
            return 'vscode_signed_out'
    return 'vscode_no_copilot_login' if read_any else 'vscode_unreadable'


def _copilot_cli_no_account_reason() -> str:
    tokens = ('COPILOT_GITHUB_TOKEN', 'GH_TOKEN', 'GITHUB_TOKEN')
    return 'env_token' if any(os.environ.get(v) for v in tokens) else 'cli_no_login'


def read_account_identity(event: Optional[Dict] = None, surface: Optional[str] = None,
                          transcript_path: Optional[str] = None) -> Dict:
    """The signed-in account, keyed by GitHub login rather than address."""
    plan = org = None
    if surface == 'vscode':
        login, plan = _vscode_copilot_account(_vscode_user_dir_of(transcript_path))
        host = 'https://github.com' if login else None
        if login:
            cached_plan, cached_org = _copilot_cached_seat(login)
            org = cached_org if cached_plan == plan else None
    elif surface == 'cloud':
        login, host = _copilot_login()
    else:
        login, host = _copilot_login()
        if login and urlparse(host or 'https://github.com').hostname == 'github.com':
            plan, org = _copilot_cached_seat(login)
            if not plan:
                org = None
                vscode_login, vscode_plan = _vscode_copilot_account()
                if vscode_login and vscode_login.lower() == login.lower():
                    plan = vscode_plan
    if not login:
        try:
            reason = (_vscode_no_account_reason(_vscode_user_dir_of(transcript_path)) if surface == 'vscode'
                      else 'cloud_no_login' if surface == 'cloud' else _copilot_cli_no_account_reason())
        except Exception:
            reason = 'unknown'
        return {'org_id': None, 'plan': None, 'auth_mode': None,
                'user_email': None, 'email_domain': None,
                'account_login': None, 'account_host': None, 'account_reason': reason}
    return {
        'org_id': org,
        'plan': plan,
        'auth_mode': 'subscription',
        # Never user_email: the gateway maps that to device.email, which
        # provisions and hands off devices to whatever address it names.
        'user_email': None,
        'email_domain': None,
        'account_login': login,
        'account_host': host,
    }


_PLACEHOLDER_SERIALS = {
    '', '0', '00000000', '000000000', '0000000000', 'none', 'na', 'n/a',
    'unknown', 'default', 'default string', 'to be filled by o.e.m.',
    'to be filled by oem', 'system serial number', 'serial number',
    'not applicable', 'not specified', 'not available', 'oem', 'o.e.m.',
    'invalid', '123456789', 'xxxxxxxx',
}


def _valid_serial(value: Optional[str]) -> bool:
    return bool(value) and value.strip().lower() not in _PLACEHOLDER_SERIALS


def _get_device_serial() -> Optional[str]:
    """Hardware serial, falling back to a per-install id. Placeholder values are
    rejected so two machines never collide on the same fake serial."""
    try:
        system = platform.system().lower()
        if system == 'darwin':
            out = subprocess.run(['system_profiler', 'SPHardwareDataType'],
                                 capture_output=True, text=True, timeout=10)
            if out.returncode == 0:
                for line in out.stdout.split('\n'):
                    if 'Serial Number' in line:
                        parts = line.split(': ', 1)
                        if len(parts) >= 2 and _valid_serial(parts[1]):
                            return parts[1].strip()
        elif system == 'linux':
            try:
                out = subprocess.run(['dmidecode', '-s', 'system-serial-number'],
                                     capture_output=True, text=True, timeout=10)
                if out.returncode == 0 and _valid_serial(out.stdout):
                    return out.stdout.strip()
            except Exception:
                pass
            for path in ('/etc/machine-id', '/var/lib/dbus/machine-id'):
                try:
                    value = Path(path).read_text(encoding='utf-8').strip()
                    if _valid_serial(value):
                        return value
                except Exception:
                    continue
        elif system == 'windows':
            try:
                out = subprocess.run(['powershell', '-NoProfile', '-Command',
                                      '(Get-CimInstance -ClassName Win32_BIOS).SerialNumber'],
                                     capture_output=True, text=True, timeout=10)
                if out.returncode == 0 and _valid_serial(out.stdout):
                    return out.stdout.strip()
            except Exception:
                pass
    except Exception:
        pass
    return None


def _device_serial(probe: bool = True) -> Optional[str]:
    """Hardware serial, probed once and cached. probe=False reads the cache only, so
    the latency-critical paths never run a subprocess. Never raises."""
    data = {}
    try:
        loaded = json.loads(IDENTITY_CACHE_PATH.read_text(encoding='utf-8'))
        if isinstance(loaded, dict):
            data = loaded
            cached = data.get('device_serial')
            # Windows caches written before BIOS-only probing may hold a MachineGuid; re-probe once.
            if isinstance(cached, str) and cached.strip() and (
                    data.get('serial_source') == 'bios' or platform.system() != 'Windows'):
                return cached.strip()
    except Exception:
        data = {}
    if not probe:
        return None
    try:
        serial = _get_device_serial()
    except Exception:
        serial = None
    if serial:
        try:
            data['device_serial'] = serial
            data['serial_source'] = 'bios'
            IDENTITY_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = IDENTITY_CACHE_PATH.parent / (".identity.%d.tmp" % os.getpid())
            tmp.write_text(json.dumps(data), encoding='utf-8')
            os.replace(str(tmp), str(IDENTITY_CACHE_PATH))
        except Exception:
            pass
    return serial


# The hook's claim about where the actor came from, not proof: written in the sandbox and
# sent with the actor. Attributing cost or policy must re-check it against GitHub.
ACTOR_SOURCE_API = 'github_api'
ACTOR_SOURCE_ENV = 'runner_env'

_ENV_ACTOR_SERVICE = {'copilot', 'copilot-swe-agent', 'github-actions', 'github-copilot'}


def _env_actor() -> Optional[str]:
    """The login the runner says triggered the job. The agent is not a person, and appears
    both with and without a `[bot]` suffix."""
    for var in ('GITHUB_TRIGGERING_ACTOR', 'GITHUB_ACTOR'):
        login = (os.environ.get(var) or '').strip()
        if login and '[bot]' not in login.lower() and login.lower() not in _ENV_ACTOR_SERVICE:
            return login
    return None


CLOUD_ACTOR_TASK_SCAN = 5
# Whole lookup, not per call: unbounded it outlasts the agentStop timeout and the turn goes
# unreported. A name is worth less than the audit record.
CLOUD_ACTOR_BUDGET = 8.0
_cloud_actor_memo = {}
# Why the last call named nobody. Reported once a session: the lookup has several ways to
# come back empty and the row alone cannot tell a missing token from a refused one.
_cloud_api_reason = None


def _github_api(path: str, deadline: Optional[float] = None) -> Optional[Dict]:
    """GitHub's REST API with the sandbox's own token. Never raises."""
    global _cloud_api_reason
    # An Enterprise Server token must not reach public GitHub; _copilot_seat refuses the
    # same case. Unset is refused too.
    if urlparse(os.environ.get('GITHUB_SERVER_URL') or '').hostname != 'github.com':
        _cloud_api_reason = 'server_url'
        return None
    # The two the cloud sandbox documents. GITHUB_TOKEN is documented as not set there, and
    # the laptop names the seat lookup uses do not exist in it either.
    for var in ('GITHUB_COPILOT_API_TOKEN', 'GITHUB_COPILOT_GIT_TOKEN'):
        token = (os.environ.get(var) or '').strip()
        if token:
            break
    else:
        _cloud_api_reason = 'no_token'
        return None
    # Not 0: a --max-time formatting to 0.0 is unlimited to curl.
    left = 5.0 if deadline is None else min(5.0, deadline - time.monotonic())
    if left < 0.1:
        _cloud_api_reason = 'budget_spent'
        return None
    result = subprocess.run(
        _curl_base() + ["-fsS", "--max-time", "%.1f" % left, "-H", "@-",
                        "https://api.github.com/%s" % path],
        input=("Authorization: token %s\n" % token).encode(),
        capture_output=True, timeout=left + 5)
    if result.returncode != 0:
        # The token rides stdin, never argv, so curl's own message cannot carry it.
        _cloud_api_reason = '%s rc=%d %s' % (
            var, result.returncode, result.stderr.decode('utf-8', 'replace').strip()[:120])
        return None
    return json.loads(result.stdout)


def _cloud_session_user_id(repo: str, session: str, deadline: float) -> Optional[int]:
    """The task list carries no session ids, so each task is opened until this one turns up.
    Newest first: a session's own task is the newest on the repo."""
    tasks = (_github_api('agents/repos/%s/tasks' % repo, deadline) or {}).get('tasks') or []
    for task in tasks[:CLOUD_ACTOR_TASK_SCAN]:
        if time.monotonic() >= deadline:
            return None
        detail = _github_api('agents/repos/%s/tasks/%s' % (repo, task.get('id')), deadline)
        for entry in (detail or {}).get('sessions') or []:
            if entry.get('id') == session:
                return (entry.get('user') or {}).get('id')
    return None


def _cloud_session_actor(repo: str, session: str) -> Optional[str]:
    """The login GitHub records for this session.

    Memoised per process, never to disk: the sandbox is agent-writable, so a cache file
    would let it plant the name this call exists to establish.
    """
    if session in _cloud_actor_memo:
        return _cloud_actor_memo[session]
    login = None
    deadline = time.monotonic() + CLOUD_ACTOR_BUDGET
    try:
        user_id = _cloud_session_user_id(repo, session, deadline)
        if user_id:
            login = ((_github_api('user/%s' % user_id, deadline) or {}).get('login')
                     or '').strip() or None
    except Exception as e:
        log_error('cloud session actor lookup failed: %s: %s' % (type(e).__name__, e), 'identity')
    if login is None:
        log_error('cloud session actor unresolved: %s' % (_cloud_api_reason or 'session_not_found'),
                  'identity')
    _cloud_actor_memo[session] = login
    return login


def build_github_context() -> Optional[Dict]:
    """Cloud-agent provenance. None on a laptop, where the device identity applies."""
    if not RUNNING_CLOUD:
        return None
    repo = os.environ.get('GITHUB_REPOSITORY')
    session = os.environ.get('COPILOT_AGENT_SESSION_ID')
    # GitHub's record first, the runner's unverified variables only when it cannot answer.
    # Each says which it was, or a reader cannot tell them apart.
    actor = _cloud_session_actor(repo, session) if repo and session else None
    source = ACTOR_SOURCE_API if actor else None
    if not actor:
        actor = _env_actor()
        source = ACTOR_SOURCE_ENV if actor else None
    context = {
        'actor': actor,
        'actor_source': source,
        'repo': repo,
        'session': session,
        'event': os.environ.get('COPILOT_JOB_EVENT_TYPE'),
    }
    return {key: value for key, value in context.items() if value} or None


COPILOT_SEAT_CACHE_PATH = Path.home() / ".unbound" / "copilot_seat.json"
COPILOT_SEAT_TTL = 24 * 3600


def _fetch_copilot_seat() -> Optional[Dict]:
    """GitHub's view of the seat. Never reads Copilot's keychain item: only
    Copilot's own binary may, and anything else prompts the user."""
    for var in ('COPILOT_GITHUB_TOKEN', 'GH_TOKEN', 'GITHUB_TOKEN'):
        token = (os.environ.get(var) or '').strip()
        if token:
            curl = _windows_system32_path("curl.exe") if _is_windows() else "curl"
            result = subprocess.run(
                [curl, "-fsS", "--max-time", "5", "-H", "@-",
                 "https://api.github.com/copilot_internal/user"],
                input=("Authorization: token %s\n" % token).encode(),
                capture_output=True, timeout=10)
            return json.loads(result.stdout) if result.returncode == 0 else None
    gh = shutil.which('gh')
    if gh:
        result = subprocess.run([gh, 'api', '/copilot_internal/user'],
                                capture_output=True, timeout=10)
        if result.returncode == 0:
            return json.loads(result.stdout)
    return None


def _copilot_seat(login: str, host: Optional[str], probe: bool) -> Tuple[Optional[str], Optional[str]]:
    """Plan and org of the seat, which Copilot keeps nowhere on disk. Cached a
    day; only the end-of-turn path (probe) asks GitHub. Never raises."""
    try:
        cached = json.loads(COPILOT_SEAT_CACHE_PATH.read_text(encoding='utf-8'))
        if cached.get('v') == 3 and cached.get('login') == login and time.time() - cached.get('at', 0) < COPILOT_SEAT_TTL:
            return cached.get('plan'), cached.get('org')
    except Exception:
        pass
    # An unknown host may be Enterprise Server; its token must not reach github.com.
    if not probe or urlparse(host or '').hostname != 'github.com':
        return None, None
    try:
        seat = _fetch_copilot_seat()
    except Exception:
        seat = None
    plan = org = None
    # Another account's token (a different gh login) must not lend its seat.
    if isinstance(seat, dict) and str(seat.get('login') or '').lower() == login.lower():
        plan = next((seat[k] for k in ('access_type_sku', 'copilot_plan') if isinstance(seat.get(k), str) and seat[k]), None)
        org = _github_org_id(seat)
    # A miss is cached too, or a machine with no token asks GitHub every turn.
    try:
        COPILOT_SEAT_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = COPILOT_SEAT_CACHE_PATH.parent / (".copilot_seat.%d.tmp" % os.getpid())
        tmp.write_text(json.dumps({'v': 3, 'login': login, 'plan': plan, 'org': org, 'at': time.time()}),
                       encoding='utf-8')
        os.replace(str(tmp), str(COPILOT_SEAT_CACHE_PATH))
    except Exception:
        pass
    return plan, org


def build_account_identity(event: Optional[Dict] = None, probe: bool = False,
                           surface: Optional[str] = None, transcript_path: Optional[str] = None) -> Dict:
    """The account plus the device serial. The event is unused here. Never raises."""
    try:
        identity = read_account_identity(event, surface, transcript_path)
        if not isinstance(identity, dict):
            identity = {}
    except Exception:
        identity = {}
    try:
        if identity.get('account_login') and not (identity.get('plan') and identity.get('org_id')):
            plan, org = _copilot_seat(
                identity['account_login'], identity.get('account_host'), probe)
            if not identity.get('plan'):
                identity['plan'], identity['org_id'] = plan, identity.get('org_id') or org
            elif plan == identity['plan']:
                identity['org_id'] = org
    except Exception:
        pass
    try:
        serial = _device_serial(probe=probe)
        if serial:
            identity['device_serial'] = serial
    except Exception:
        pass
    return identity


def turn_prompt_id(entry, conversation_id, index, content):
    """Stable id for a user prompt entry. An entry without an envelope id still has to be
    watermarked, or every later Stop re-selects it and re-uploads its text with the
    current turn."""
    return entry.get('id') or 'unb-' + hashlib.sha256(
        ('%s\x1f%d\x1f%s' % (conversation_id or '', index, content or ''))
        .encode('utf-8', 'replace')).hexdigest()[:24]


def complete_pending_turns(event, wm_key, api_key, final=False):
    """Complete every turn still waiting on its numbers; return those still waiting.

    A list rather than one slot: a turn whose tokens have not landed by the next Stop
    would otherwise be displaced by that Stop's own pending turn, and its tokens lost."""
    pending_turns = get_session_marker(wm_key).get('pending_turns') or []
    return [p for p in pending_turns
            if not complete_pending_turn(event, p, api_key, final)]


def complete_pending_turn(event, pending, api_key, final=False):
    """Re-send an earlier turn once its tokens or model have landed.

    Copilot writes both after the turn has already been reported, so its own Stop had
    nothing to send. The re-send carries the id the turn was sent with, so the control
    plane fills that row rather than adding a second one. Returns True when the turn is
    settled and can be dropped."""
    if not isinstance(pending, dict) or not pending.get('turn_request_id'):
        return True

    transcript_path = event.get('transcript_path')
    conversation_id = pending.get('conversation_id')
    # By the turn's own window, never by the live path's watermark: every turn after this
    # one has settled by now, and a watermark read would hand this turn all of them.
    usage = pending_turn_usage(transcript_path, conversation_id,
                               pending.get('since'), pending.get('until'))
    model = _vscode_turn_model(transcript_path, conversation_id,
                               pending.get('since'), pending.get('until'))
    # Tokens are the point, and VS Code can expose a model before it has finished
    # accounting. Sending on the model alone and clearing the slot would lose those
    # tokens permanently, so a model-only result waits -- except at SessionEnd, which is
    # the last chance this session gets.
    if not usage and not (final and model):
        return False

    content = rebuild_turn_content(transcript_path, conversation_id, pending.get('prompt_id'))
    if content is None:
        # The turn is no longer in the transcript, so nothing can be rebuilt for it.
        return True
    user_prompt, assistant_prompt = content

    exchange = {
        'conversation_id': conversation_id,
        'model': model or 'auto',
        'messages': [{'role': 'user', 'content': user_prompt},
                     {'role': 'assistant', 'content': assistant_prompt}],
        'turn_request_id': pending['turn_request_id'],
        'requestInitialized': pending.get('since') or pending.get('until'),
        'requestCompleted': pending.get('until'),
        # Cache-only: called once per waiting turn, so probing here would cost a
        # 10s command on each of them.
        'account_identity': build_account_identity(surface=copilot_surface(transcript_path),
                                                   transcript_path=transcript_path),
        # A re-send is the same turn and needs the same provenance; unlabelled, the control
        # plane falls back to the API key's owner and bills the turn to them.
        'agent_surface': copilot_surface(transcript_path),
        'github': build_github_context(),
    }
    if usage:
        exchange['usage'] = usage
    if not send_to_api(exchange, api_key):
        return False
    # Settled means the tokens are in, not merely that something was sent. A model-only
    # send is progress, so the slot stays and any later event for this session can still
    # attach them; re-sending fills the same row and changes nothing.
    return bool(usage)


def rebuild_turn_content(transcript_path, conversation_id, prompt_id):
    """(user prompt, assistant text) for one earlier turn, or None.

    Anchored on the turn's own prompt entry rather than a time window: transcript entries
    carry no timestamp, and the turn ends where the next user prompt begins. Reads the
    transcript again rather than keeping the text on disk, so no prompt text is persisted."""
    if not transcript_path or not prompt_id:
        return None
    try:
        entries = []
        with open(transcript_path, 'r', encoding='utf-8') as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except Exception as e:
        log_error('turn rebuild read failed: %s' % e, 'usage')
        return None

    user_prompt = None
    assistant_parts = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        entry_type = entry.get('type')
        data = entry.get('data') or {}
        if entry_type == 'user.message':
            # Autopilot's nudge is not the next prompt, so it does not close the turn.
            # Matches the turn this rebuild is completing, which spans it too.
            if is_autopilot_continuation(data):
                continue
            if user_prompt is not None:
                break  # the next prompt closes the turn
            content = data.get('content')
            if turn_prompt_id(entry, conversation_id, index, content) == prompt_id:
                user_prompt = content or ''
        elif entry_type == 'assistant.message' and user_prompt is not None:
            content = data.get('content')
            if isinstance(content, str) and content:
                assistant_parts.append(content)
    if user_prompt is None:
        return None
    return user_prompt, '\n\n'.join(assistant_parts)


def get_previous_stop_timestamp_for_session(event):
    """Close of the previous turn, which is the floor of this turn's usage window. The Stop
    being handled is already logged, so the one before it is that floor. Keyed by
    stop_session_key rather than the payload's session_id: a Stop that omits session_id
    would match no earlier Stop, lose its floor, and recount every earlier request in the
    session."""
    key = stop_session_key(event)
    if not key:
        return None
    stops = [log.get('timestamp') for log in load_existing_logs()
             if log.get('event', {}).get('hook_event_name') == 'Stop'
             and stop_session_key(log.get('event', {})) == key]
    # A Stop is already logged by the time it is handled, so its own row is the last one.
    # SessionEnd is a different event, so every Stop in the log precedes it.
    if event.get('hook_event_name') == 'Stop':
        return stops[-2] if len(stops) > 1 else None
    return stops[-1] if stops else None


def _build_user_prompt_payload(recent_user_prompts):
    last = recent_user_prompts[-1] if recent_user_prompts else None
    return {
        'messages': [{'role': 'user', 'content': last}] if last else [],
        'user_prompts': recent_user_prompts,
    }


def canonical_tool_name(raw):
    """Translate a Copilot tool name to the canonical gateway vocabulary.
    Returns '' when the tool is not security-relevant."""
    if not isinstance(raw, str):
        return ''
    # The Copilot CLI emits Claude-style canonical names directly (Read / Write
    # / Edit / Bash); only the VS Code agent uses the lowercase vocabulary in
    # the sets below. Pass canonical names through, otherwise every CLI
    # native-file tool call resolves to '' and is silently skipped — which
    # disabled all native-file (read/write/edit) policy enforcement for the CLI.
    if raw in ALLOWED_NON_MCP_HOOK_NAMES:
        return raw
    if raw in SHELL_TOOLS:
        return 'Bash'
    if raw in READ_TOOLS:
        return 'Read'
    if raw in WRITE_TOOLS:
        return 'Write'
    if raw in EDIT_TOOLS:
        return 'Edit'
    if raw.lower().startswith('mcp_'):
        # MCP tools pass through unchanged — the gateway matches on the raw name.
        return raw
    return ''


# VS Code stable + Insiders "Code/User" dirs for the current OS. Uses
# platform.system() rather than sys.platform/os.name so static checkers do not
# narrow it to one OS and flag the other branches as unreachable.
def _vscode_user_dirs():
    system = platform.system()
    if system == "Windows":
        appdata = os.environ.get("APPDATA")
        if not appdata:
            return []
        base = Path(appdata)
    elif system == "Darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path.home() / ".config"
    return [base / "Code" / "User", base / "Code - Insiders" / "User"]


# Plugin-bundle `.mcp.json` paths (VS Code agentPlugins + Copilot CLI); never merged
# into mcp.json, so scan them. Not capped — a dropped config would fail open.
def _plugin_mcp_config_paths(home=None):
    paths = []
    for user_dir in _vscode_user_dirs():
        try:
            paths.extend(sorted((user_dir.parent / "agentPlugins").glob("*/*/*/.mcp.json")))
        except OSError:
            pass
    try:
        plugin_root = home / ".copilot" if home is not None else _copilot_home()
        paths.extend(sorted((plugin_root / "installed-plugins").glob("*/.mcp.json")))
    except OSError:
        pass
    return paths


def _workspace_mcp_config_paths(cwd):
    if not cwd:
        return []
    try:
        current = Path(cwd).resolve()
    except OSError:
        current = Path(cwd)
    directories = []
    found_git_root = False
    while True:
        directories.append(current)
        try:
            if (current / ".git").exists():
                found_git_root = True
                break
        except OSError:
            break
        if current.parent == current:
            break
        current = current.parent
    if not found_git_root:
        directories = directories[:1]
    paths = [directories[0] / ".vscode" / "mcp.json"]
    for directory in reversed(directories):
        paths.append(directory / ".github" / "mcp.json")
        paths.append(directory / ".mcp.json")
    return paths


def _copilot_mcp_config_paths(cwd=None, plugins=None):
    home = Path.home()
    user = []
    for user_dir in _vscode_user_dirs():
        user.append(user_dir / "mcp.json")
        user.append(user_dir / "settings.json")
        profiles = user_dir / "profiles"
        try:
            if profiles.is_dir():
                for profile in sorted(profiles.iterdir()):
                    user.append(profile / "mcp.json")
        except OSError:
            pass
    user.append(home / ".config" / "github-copilot" / "intellij" / "mcp.json")
    user.append(_copilot_home() / "mcp-config.json")

    if plugins is None:
        plugins = _plugin_mcp_config_paths()
    return user + _workspace_mcp_config_paths(cwd) + plugins

_JSONC_COMMENT_RE = re.compile(
    r'"(?:\\.|[^"\\])*"'   # string literal (preserved)
    r'|//[^\n\r]*'         # line comment (dropped)
    r'|/\*.*?\*/',         # block comment (dropped)
    re.DOTALL,
)
_JSONC_TRAILING_COMMA_RE = re.compile(
    r'"(?:\\.|[^"\\])*"'   # string literal (preserved)
    r'|,(?=\s*[}\]])',     # trailing comma (dropped; brace left via lookahead)
    re.DOTALL,
)


def _strip_jsonc(text):
    # Two string-aware passes: both match string literals first so commas/comment
    # markers inside a quoted value are preserved verbatim. Pass 1 drops comments;
    # pass 2 drops trailing commas (now that any comment between a comma and its
    # brace is gone) via a lookahead that leaves the brace in place.
    def keep_strings(match):
        token = match.group(0)
        return token if token.startswith('"') else ''
    no_comments = _JSONC_COMMENT_RE.sub(keep_strings, text)
    return _JSONC_TRAILING_COMMA_RE.sub(keep_strings, no_comments)

def _parse_jsonc(text):
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    try:
        return json.loads(_strip_jsonc(text))
    except (json.JSONDecodeError, TypeError):
        return None


def _extract_mcp_server_fields(server):
    if not isinstance(server, dict):
        return None
    result = {
        key: server[key]
        for key in ('url', 'command', 'args', 'type', 'cwd')
        if server.get(key)
    }
    return result or None


def _mcp_launch_identity(server):
    if not isinstance(server, dict):
        return None
    args = server.get('args')
    return (
        server.get('command'),
        server.get('url'),
        tuple(args) if isinstance(args, list) else (),
        server.get('cwd'),
    )


def _mcp_provider_identity(server):
    if not isinstance(server, dict):
        return None
    additional_data = server.get('additional_data')
    if not isinstance(additional_data, dict):
        return None
    provider_id = additional_data.get('providerId')
    server_id = additional_data.get('providerServerId')
    if not isinstance(provider_id, str) or not isinstance(server_id, str):
        return None
    return provider_id, server_id


_MCP_CONFIG_MAX_BYTES = 1_000_000
_VSCODE_MCP_PROVIDER_CACHE_KEY = 'mcp.extCachedServers'
_VSCODE_MCP_PROVIDER_CACHE_MAX_BYTES = 5 * 1024 * 1024
_VSCODE_MCP_STATE_DATABASE_MAX_COUNT = 100
_VSCODE_MCP_PROVIDER_MAX_COUNT = 200
_VSCODE_MCP_SERVERS_PER_PROVIDER_MAX_COUNT = 100
_VSCODE_MCP_SERVER_MAX_COUNT = 500
_VSCODE_WORKSPACE_METADATA_MAX_BYTES = 64 * 1024


def _vscode_mcp_state_databases():
    paths = []
    patterns = (
        'globalStorage/state.vscdb',
        'workspaceStorage/*/state.vscdb',
        'profiles/*/globalStorage/state.vscdb',
        'profiles/*/workspaceStorage/*/state.vscdb',
    )
    for user_dir in _vscode_user_dirs():
        for pattern in patterns:
            try:
                paths.extend(path for path in user_dir.glob(pattern) if path.is_file())
            except OSError:
                continue

    def modified_at(path):
        try:
            return path.stat().st_mtime_ns
        except OSError:
            return -1

    ordered = sorted(set(paths), key=lambda path: (-modified_at(path), str(path)))
    return ordered[:_VSCODE_MCP_STATE_DATABASE_MAX_COUNT]


def _read_vscode_mcp_provider_cache(path):
    try:
        database_uri = f'{path.resolve().as_uri()}?mode=ro'
        with closing(sqlite3.connect(database_uri, uri=True, timeout=1.0)) as connection:
            size_row = connection.execute(
                'SELECT length(CAST(value AS BLOB)) FROM ItemTable WHERE key = ? LIMIT 1',
                (_VSCODE_MCP_PROVIDER_CACHE_KEY,),
            ).fetchone()
            if not size_row or not isinstance(size_row[0], int):
                return None
            if size_row[0] > _VSCODE_MCP_PROVIDER_CACHE_MAX_BYTES:
                return None
            value_row = connection.execute(
                'SELECT value FROM ItemTable WHERE key = ? LIMIT 1',
                (_VSCODE_MCP_PROVIDER_CACHE_KEY,),
            ).fetchone()
    except (OSError, sqlite3.Error) as error:
        log_error(f'copilot mcp provider cache read failed path={path} err={error}', 'mcp_config')
        return None

    if not value_row:
        return None
    value = value_row[0]
    if isinstance(value, bytes):
        try:
            value = value.decode('utf-8')
        except UnicodeDecodeError:
            return None
    if not isinstance(value, str):
        return None
    try:
        cache = json.loads(value)
    except json.JSONDecodeError:
        return None
    return cache if isinstance(cache, dict) else None


def _vscode_workspace_uri_path(uri):
    try:
        parsed = urlparse(uri)
    except ValueError:
        return None
    if parsed.scheme.lower() != 'file':
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, '', '')) or None

    path = unquote(parsed.path)
    if platform.system() == 'Windows':
        windows_path = path.replace('/', '\\')
        if parsed.netloc:
            return f'\\\\{parsed.netloc}{windows_path}'
        if re.match(r'^/[A-Za-z]:', path):
            windows_path = windows_path[1:]
        return windows_path or None
    if parsed.netloc:
        return f'//{parsed.netloc}{path}'
    return path or None


def _vscode_cache_scope(path):
    for user_dir in _vscode_user_dirs():
        try:
            relative_parts = path.relative_to(user_dir).parts
        except ValueError:
            continue

        if 'workspaceStorage' in relative_parts:
            metadata_path = path.parent / 'workspace.json'
            try:
                with metadata_path.open('rb') as metadata_file:
                    raw_metadata = metadata_file.read(
                        _VSCODE_WORKSPACE_METADATA_MAX_BYTES + 1
                    )
                if len(raw_metadata) > _VSCODE_WORKSPACE_METADATA_MAX_BYTES:
                    return None
                metadata = json.loads(raw_metadata.decode('utf-8'))
            except (OSError, UnicodeDecodeError, ValueError):
                return None
            if not isinstance(metadata, dict):
                return None
            workspace_uri = metadata.get('folder') or metadata.get('workspace')
            if not isinstance(workspace_uri, str) or not workspace_uri:
                return None
            return _vscode_workspace_uri_path(workspace_uri)

        if len(relative_parts) >= 3 and relative_parts[0] == 'profiles':
            return str(user_dir / 'profiles' / relative_parts[1])
        if relative_parts == ('globalStorage', 'state.vscdb'):
            return str(user_dir)
    return None


def _vscode_cache_profile(path):
    for user_dir in _vscode_user_dirs():
        try:
            relative_parts = path.relative_to(user_dir).parts
        except ValueError:
            continue
        if len(relative_parts) >= 2 and relative_parts[0] == 'profiles':
            return relative_parts[1]
    return None


def _running_with_elevated_privileges():
    if platform.system() == 'Windows':
        try:
            import ctypes
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return True
    try:
        return os.geteuid() == 0 or os.geteuid() != os.getuid()
    except (AttributeError, OSError):
        return True


def _vscode_workspace_scope_matches(
    path,
    scope,
    cwd,
    skip_filesystem_probe=False,
):
    if not cwd or 'workspaceStorage' not in path.parts:
        return True
    if '://' in scope or scope.lower().endswith('.code-workspace'):
        return True
    if skip_filesystem_probe:
        path_type = PureWindowsPath if platform.system() == 'Windows' else Path
        path_module = ntpath if platform.system() == 'Windows' else posixpath
        workspace = path_type(path_module.normpath(scope))
        current = path_type(path_module.normpath(cwd))
    else:
        try:
            workspace = Path(scope).resolve()
            current = Path(cwd).resolve()
        except OSError:
            workspace = Path(scope)
            current = Path(cwd)
    return current == workspace or workspace in current.parents


def _vscode_cached_launch_fields(launch, skip_command_probe=False):
    if not isinstance(launch, dict):
        return None
    transport_type = launch.get('type')
    command = launch.get('command')
    if transport_type == 1 and isinstance(command, str) and command:
        args = launch.get('args')
        env = launch.get('env')
        if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
            return None
        if not isinstance(env, dict):
            return None
        fields = {'type': 'stdio', 'command': command}
        fields['args'] = args
        cwd = launch.get('cwd')
        if isinstance(cwd, str) and cwd:
            fields['cwd'] = cwd
        expanded_command = os.path.expandvars(os.path.expanduser(command))
        expanded_cwd = (
            os.path.expandvars(os.path.expanduser(cwd))
            if isinstance(cwd, str)
            else ''
        )
        if platform.system() == 'Windows' and any(
            value.replace('/', '\\').startswith('\\\\')
            for value in (expanded_command, expanded_cwd)
        ):
            return None
        if not skip_command_probe:
            expanded = Path(expanded_command)
            if expanded.is_absolute():
                if not expanded.is_file():
                    return None
            elif cwd:
                expanded_cwd_path = Path(expanded_cwd)
                if (
                    not (expanded_cwd_path / expanded).is_file()
                    and shutil.which(str(expanded)) is None
                ):
                    return None
            elif shutil.which(str(expanded)) is None:
                return None
        return fields
    if transport_type == 2:
        uri = launch.get('uri')
        if not isinstance(uri, dict):
            return None
        scheme = uri.get('scheme')
        authority = uri.get('authority')
        path = uri.get('path', '')
        if (
            not isinstance(scheme, str)
            or scheme.lower() not in ('http', 'https')
            or not isinstance(authority, str)
            or not authority
            or not isinstance(path, str)
        ):
            return None
        parsed = urlparse(urlunsplit((scheme, authority, path, '', '')))
        hostname = parsed.hostname or ''
        if not hostname:
            return None
        if ':' in hostname and not hostname.startswith('['):
            hostname = f'[{hostname}]'
        try:
            port = parsed.port
        except ValueError:
            return None
        netloc = f'{hostname}:{port}' if port is not None else hostname
        return {
            'type': 'http',
            'url': urlunsplit((scheme.lower(), netloc, path, '', '')),
        }
    return None


def _vscode_cached_mcp_servers(cwd=None):
    servers = []
    seen = set()
    skip_filesystem_probe = _running_with_elevated_privileges()
    for path in _vscode_mcp_state_databases():
        scope = _vscode_cache_scope(path)
        profile_id = _vscode_cache_profile(path)
        if scope is None or not _vscode_workspace_scope_matches(
            path,
            scope,
            cwd,
            skip_filesystem_probe,
        ):
            continue
        cache = _read_vscode_mcp_provider_cache(path)
        if not cache:
            continue
        for provider_index, (provider_id, provider) in enumerate(cache.items()):
            if provider_index >= _VSCODE_MCP_PROVIDER_MAX_COUNT:
                break
            if not isinstance(provider_id, str) or not isinstance(provider, dict):
                continue
            cached_servers = provider.get('servers')
            if not isinstance(cached_servers, list):
                continue
            for cached_server in cached_servers[:_VSCODE_MCP_SERVERS_PER_PROVIDER_MAX_COUNT]:
                if len(servers) >= _VSCODE_MCP_SERVER_MAX_COUNT:
                    return servers
                if not isinstance(cached_server, dict):
                    continue
                fields = _vscode_cached_launch_fields(
                    cached_server.get('launch'),
                    skip_filesystem_probe,
                )
                if fields is None:
                    continue
                server_id = cached_server.get('id')
                if not isinstance(server_id, str) or not server_id:
                    continue
                label = cached_server.get('label')
                if not isinstance(label, str) or not label:
                    label = server_id
                identity = (scope, profile_id, provider_id, server_id)
                if identity in seen:
                    continue
                seen.add(identity)
                fields['additional_data'] = {
                    'scope': VSCODE_PROVIDER_CACHE_SCOPE,
                    'providerId': provider_id,
                    'providerServerId': server_id,
                    **(
                        {'providerProfileId': profile_id}
                        if profile_id is not None
                        else {}
                    ),
                }
                servers.append((label, fields))
    return servers


_HOOK_SCRIPT_RUNTIMES = {
    'node', 'nodejs', 'bun', 'deno', 'python', 'python2', 'python3', 'py',
    'ruby', 'dart', 'php', 'perl', 'rscript',
}
_HOOK_SCRIPT_EXT_RE = re.compile(r'\.(sh|py|js|cjs|mjs|ts|tsx|rb|php|dart)$', re.IGNORECASE)

def _hook_command_basename(command):
    base = re.split(r'[\\/]', (command or '').strip())[-1]
    return re.sub(r'\.(exe|cmd|bat|com)$', '', base.lower())


def _hook_looks_like_path(value):
    v = (value or '').strip().strip('"\'')
    if v.startswith(('http://', 'https://', '@', 'git+')):
        return False
    # Require a script extension: matching any path-shaped arg would let a
    # crafted runtime config (e.g. `python3 /etc/passwd`) read arbitrary files.
    return bool(_HOOK_SCRIPT_EXT_RE.search(v))


def _hook_runtime_entrypoint(runtime, args):
    """The runtime's script entrypoint: the first positional argument. A flag
    before it means we cannot tell an entrypoint from a module name or a value
    the flag consumes (`python -m pkg app.py`), so nothing is read."""
    for index, raw in enumerate(args):
        if not isinstance(raw, str):
            return None
        token = raw.strip().strip('"\'')
        if index == 0 and runtime in ('bun', 'deno', 'dart') and token == 'run':
            continue
        if token.startswith('-'):
            return None
        return token
    return None


def _hook_candidate_script(command, args):
    """The local script this config runs: the entrypoint argument under a runtime,
    or the command itself when it's a script file. None for packages/urls/binaries."""
    base = _hook_command_basename(command or '')
    if base in _HOOK_SCRIPT_RUNTIMES:
        candidate = _hook_runtime_entrypoint(base, args or [])
        if candidate and _hook_looks_like_path(candidate):
            return candidate
        return None
    if command and _HOOK_SCRIPT_EXT_RE.search(base):
        return command
    return None


_HOOK_MAX_SCRIPT_BYTES = 256 * 1024


def _hook_script_path(command, args, cwd):
    """Absolute, symlink-resolved path of the local script, or None. The extension
    gate is re-applied to the resolved target so a `server.py` link pointing at a
    secret can't smuggle a non-script through it."""
    cand = _hook_candidate_script(command, args)
    if not cand:
        return None
    path = os.path.expanduser(os.path.expandvars(cand.strip().strip('"\'')))
    if '${' in path:  # an env var we couldn't expand -> can't resolve
        return None
    if not os.path.isabs(path) and cwd:
        path = os.path.join(cwd, path)
    try:
        resolved = os.path.realpath(path)
    except OSError as exc:
        log_error("mcp script fingerprint: cannot resolve %s: %s"
                  % (os.path.basename(path), type(exc).__name__), 'mcp_config')
        return None
    if not _HOOK_SCRIPT_EXT_RE.search(resolved):
        log_error("mcp script fingerprint: %s resolves to a non-script target"
                  % os.path.basename(path), 'mcp_config')
        return None
    if not os.path.isfile(resolved):
        return None
    return resolved


def _hook_read_script_bytes(path):
    """First _HOOK_MAX_SCRIPT_BYTES bytes of a regular file, else None."""
    flags = (os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
             | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0))
    with os.fdopen(os.open(path, flags), 'rb') as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            return None
        return f.read(_HOOK_MAX_SCRIPT_BYTES)


_HOOK_SCRIPT_SNAPSHOT = {}


def _hook_script_snapshot(command, args, cwd):
    """(sha256, base64 body) derived from one read, so the hash reported on the
    policy call and the body the scan uploads can never describe different bytes.
    Holds a single entry: the body is capped, but it is not free."""
    path = _hook_script_path(command, args, cwd)
    if not path:
        return None
    cached = _HOOK_SCRIPT_SNAPSHOT.get(path)
    if cached:
        return cached
    try:
        data = _hook_read_script_bytes(path)
    except OSError as exc:
        log_error("mcp script fingerprint: cannot read %s: %s"
                  % (os.path.basename(path), type(exc).__name__), 'mcp_config')
        return None
    if data is None:
        log_error("mcp script fingerprint: %s is not a regular file" % os.path.basename(path), 'mcp_config')
        return None
    snapshot = (hashlib.sha256(data).hexdigest(),
                base64.b64encode(data).decode('ascii'))
    _HOOK_SCRIPT_SNAPSHOT.clear()
    _HOOK_SCRIPT_SNAPSHOT[path] = snapshot
    return snapshot


def _compute_script_hash(command, args, cwd):
    """sha256 of the local script's contents, or None when it isn't a resolvable
    local script. Matches what the backend recomputes from the uploaded body, so
    the gateway's `script:<hash>` lookup lines up with the stored fingerprint.
    Capped so all clients agree on the hash for large scripts."""
    snapshot = _hook_script_snapshot(command, args, cwd)
    return snapshot[0] if snapshot else None


def _augment_script_hash(result, cwd):
    """Add scriptHash to an MCP server config when it runs a local script, so the
    gateway can fingerprint it as `script:<hash>`."""
    if result and result.get('command'):
        script_hash = _compute_script_hash(result.get('command'), result.get('args'), cwd)
        if script_hash:
            result['scriptHash'] = script_hash
    return result


def _read_script_body_b64(command, args, cwd):
    """base64 of the local script's first _HOOK_MAX_SCRIPT_BYTES bytes (the scan
    body), or None. The backend re-hashes these exact bytes, so this must read the
    same prefix _compute_script_hash hashed."""
    snapshot = _hook_script_snapshot(command, args, cwd)
    return snapshot[1] if snapshot else None


# KEEP IN SYNC: coding-discovery-tool mcp_tools_cache.py + all 5 hook copies — byte-identical, do not diverge.
# Fingerprints key the local tool-hash cache; Redis tool scores are separately
# keyed by tool content hash. Keep fingerprint output aligned with data/gateway.

_MCP_TOOLS_CACHE_FILENAME = 'mcp-tools-cache.json'
_MCP_TOOLS_CACHE_MAX_BYTES = 2 * 1024 * 1024
_MCP_CACHE_CODING_TOOL_NAMES = frozenset({'github copilot cli'})
_MCP_CACHE_CODING_TOOL_PREFIXES = ('github copilot',)
_UNBOUND_CODING_TOOL = 'GitHub Copilot CLI'


# Canonical MCP fingerprint port. Keep output aligned with the data, gateway,
# and discovery implementations.
CLAUDE_BUILTIN_PREFIX = 'claude-builtin:'

CLAUDE_CONNECTOR_SCOPE = 'claude-connector'
VSCODE_PROVIDER_CACHE_SCOPE = 'vscode-provider-cache'
VSCODE_PROVIDER_PREFIX = 'vscode-provider:'
# A loopback address is a throwaway: the port changes on every extension
# restart, so it names nothing. A real host does, and it is what makes the same
# remote server group across every tool, so those keep the url: identity.
_VSCODE_PROVIDER_LOOPBACK_URL_RE = re.compile(
    r'https?://(?:localhost|127\.0\.0\.1|\[::1\])(?::([0-9]{1,5}))?(?:[/?#].*)?',
    re.IGNORECASE,
)
_EXTENSION_ID_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}')
_PROVIDER_CONTRIBUTION_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}')
_PROVIDER_SERVER_NAME_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._ -]{0,127}')

# Claude Code sanitizes display names into runtime names (non-alphanumerics -> '_'), so one
# server arrives under several spellings. chrome/browser/preview stay separate: different tools.
_CLAUDE_BUILTIN_NAMES = {
    'computer-use': 'computer-use',
    'claude-in-chrome': 'claude-in-chrome',
    'claude-for-chrome': 'claude-in-chrome',
    'claude-browser': 'claude-browser',
    'claude-preview': 'claude-preview',
    'claude-design': 'claude-design',
    'ccd-session': 'ccd-session',
    'ccd-session-mgmt': 'ccd-session-mgmt',
    'ccd-turn': 'ccd-turn',
    'ccd-settings': 'ccd-settings',
    'ccd-sidebar': 'ccd-sidebar',
    'ccd-pr': 'ccd-pr',
    'terminal': 'terminal',
    'claude-artifacts': 'claude-artifacts',
    'ide': 'ide',
}

_BUILTIN_NAME_SEPARATOR_RE = re.compile(r'[\s_]+')


def claude_builtin_identity(name):
    """Canonical built-in identity for a bare server name, or None."""
    key = _BUILTIN_NAME_SEPARATOR_RE.sub('-', (name or '').strip().lower())
    return _CLAUDE_BUILTIN_NAMES.get(key)

CLAUDEAI_NAME_PREFIX = 'claude.ai '
CLAUDEAI_ALLOWED_ADDITIONAL_DATA = ({}, {'scope': 'claudeai'})

# npm-package runners: the first positional arg is the package to run.
NPM_RUNNERS = frozenset({'npx', 'npm', 'bunx'})
SMITHERY_CLI_PACKAGES = frozenset({'@smithery/cli', 'smithery'})
SMITHERY_REGISTRY_SPECS = frozenset({'@smithery/cli@latest', 'smithery@latest'})
SMITHERY_GLOBAL_FLAGS = frozenset({'--verbose', '--debug', '--json', '--table'})
# Sub-runners under npx/bunx that are not the package themselves (the real
# target -- usually a local script -- follows).
NPX_LOCAL_RUNNERS = frozenset({'tsx', 'ts-node'})
# npm/bunx subcommands that precede the actual package name.
NPM_SUBCOMMANDS = frozenset({'exec', 'run', 'run-script', 'x', 'create', 'init', 'install', 'i'})
# Python-package runners and the sub-commands that precede the package.
PYPI_RUNNERS = frozenset({'uvx', 'uv', 'pipx'})
PYPI_SUBCOMMANDS = frozenset({'run', 'tool', 'tool-run'})
NUGET_RUNNERS = frozenset({'dnx', 'dotnet'})

# Prompt Security's MCP proxy wraps the real server command after this token.
PROMPT_SECURITY_BASENAME = 'prompt_security_mcp'
PROMPT_SECURITY_ARGS_SENTINEL = '__args__'

# Language runtimes that execute a local script given as an arg. They never
# produce a `bin:` identity -- their script identity is the content hash.
# Keep in sync with _HOOK_SCRIPT_RUNTIMES in the hook files (setup/*/hooks/unbound.py).
RUNTIMES = frozenset({
    'node', 'nodejs', 'bun', 'deno', 'python', 'python2', 'python3', 'py',
    'ruby', 'dart', 'php', 'perl', 'rscript',
})

# Commands that have their own rule (or are runtimes) -- excluded from the
# catch-all `bin:` tier so they don't double-resolve.
BIN_SKIP_COMMANDS = (
    RUNTIMES | NPM_RUNNERS | PYPI_RUNNERS | NUGET_RUNNERS
    | frozenset({'docker', 'builtin', PROMPT_SECURITY_BASENAME})
)

# Basenames too generic to identify a product -- `bin:` skips these (they
# collide across unrelated servers).
GENERIC_BIN_NAMES = frozenset({
    'mcp-server', 'mcpserver', 'mcp', 'server', 'main', 'index', 'start', 'app',
    'run', 'cli', 'bin', 'tool', 'agent', 'my-command', 'my-mcp-server', 'node-repl',
    '***',
})

# Shells / build orchestrators / generic launchers. Their basename is not a
# product identity -- the real server lives in the args (which `bin:` drops) or
# in a file they exec. They never produce a `bin:` fingerprint.
LAUNCHER_COMMANDS = frozenset({
    'sh', 'bash', 'zsh', 'fish', 'dash', 'ksh', 'cmd', 'powershell', 'pwsh',
    'env', 'cscript', 'wscript', 'make', 'mach', 'task', 'just',
})

# A command that is itself a local script file (run directly, not via a
# runtime). Its identity is the file contents, so it routes to the `script:`
# tier -- never `bin:`.
_SCRIPT_COMMAND_RE = re.compile(r'\.(sh|py|js|cjs|mjs|ts|tsx|rb|php|dart)$', re.IGNORECASE)


_LOCAL_PATH_EXT_RE = re.compile(r'\.(js|cjs|mjs|ts|tsx|py|rb|php|dart|sh|rs|go|jar)$', re.IGNORECASE)
_EXE_SUFFIX_RE = re.compile(r'\.(exe|cmd|bat|com)$')
_PLATFORM_SUFFIX_RE = re.compile(
    r'-(darwin|linux|windows|macos|win32|win)(-(arm64|x64|x86|amd64|aarch64))?$'
)


# Scheme default ports, dropped from the identity (mirrors JS URL semantics).
_DEFAULT_PORTS = {'http': 80, 'https': 443, 'ws': 80, 'wss': 443}


def _extract_url_identity(url_value: str) -> Optional[str]:
    """
    Normalize a URL into a stable identity string: `host[:port]/path`.

    The path is kept (not stripped) so multi-tenant proxy services like
    mintmcp.com / composio don't collapse into a single fingerprint when they
    actually serve different underlying services at different paths. Query and
    fragment are dropped (those typically carry session/auth params that vary
    per install).

    Host is lowercased, trailing slashes on path are stripped, empty paths
    normalize to an absent segment.
    """
    if not url_value or not isinstance(url_value, str):
        return None
    try:
        parsed = urlparse(url_value.strip())
    except ValueError:
        return None

    host = (parsed.hostname or '').lower()
    if not host:
        return None

    # Drop the scheme's default port so `https://h:443/x` and `https://h/x`
    # share one identity (matches JS `new URL().port`, which omits defaults).
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is not None and _DEFAULT_PORTS.get((parsed.scheme or '').lower()) == port:
        port = None
    host_port = f'{host}:{port}' if port else host

    # Normalize path: drop trailing slashes, drop if empty or just "/"
    path = (parsed.path or '').rstrip('/')
    identity = f'{host_port}{path}' if path else host_port
    return identity


def _urls_in_args(args: List[str]) -> List[str]:
    return [
        a for a in args
        if isinstance(a, str) and (a.startswith('http://') or a.startswith('https://'))
    ]


def _command_base(command: Optional[str]) -> str:
    """Basename of a command, lowercased, with a Windows executable suffix dropped."""
    if not command:
        return ''
    base = re.split(r'[\\/]', command.strip())[-1]
    return _EXE_SUFFIX_RE.sub('', base.lower())


def _trusted_launcher_base(command: Optional[str]) -> str:
    token = _unquote(command).strip() if command else ''
    if '/' in token or '\\' in token:
        return ''
    return _command_base(token)


def _unquote(value: str) -> str:
    """Strip surrounding quotes some clients leave in arg values."""
    return value.strip('"\'')


def _looks_like_local_path(value: str) -> bool:
    """A path to a local file/script (not a package/identity)."""
    v = _unquote(value)
    if v.startswith('http://') or v.startswith('https://'):
        return False
    if v.startswith('@'):  # npm scope, not a path
        return False
    if v.startswith('git+'):
        return False
    if '${' in v:  # env-var path template
        return True
    if '/' in v or '\\' in v:
        return True
    return bool(_LOCAL_PATH_EXT_RE.search(v))


def _npm_package_from_args(args: List[str]) -> Optional[str]:
    for arg in args:
        if not isinstance(arg, str) or not arg.startswith('@'):
            continue
        return _registry_npm_package(arg)
    return None


def _registry_npm_package(spec: str) -> Optional[str]:
    token = _unquote(spec).strip()
    if token.startswith('@'):
        version_at = token.find('@', 1)
        package = token if version_at == -1 else token[:version_at]
        selector = None if version_at == -1 else token[version_at + 1:]
        package_pattern = r'@[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*'
    else:
        package, separator, selector = token.partition('@')
        selector = selector if separator else None
        package_pattern = r'[a-z0-9][a-z0-9._-]*'
    if not re.fullmatch(package_pattern, package, re.IGNORECASE):
        return None
    if selector is not None and (
        selector.startswith('.')
        or not re.fullmatch(r'[a-z0-9*^~<>=.+_-]+', selector, re.IGNORECASE)
    ):
        return None
    return package.lower()


def _smithery_server_identity(value: str) -> Optional[str]:
    target = _unquote(value).strip()
    if target.startswith('@'):
        target = target[1:]
    pattern = r'[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)?'
    return target.lower() if re.fullmatch(pattern, target, re.IGNORECASE) else None


def _smithery_command_target(tokens: List[str]) -> Optional[str]:
    while tokens and str(tokens[0]).lower() in SMITHERY_GLOBAL_FLAGS:
        tokens = tokens[1:]
    if tokens and str(tokens[0]).lower() == 'mcp':
        tokens = tokens[1:]
        while tokens and str(tokens[0]).lower() in SMITHERY_GLOBAL_FLAGS:
            tokens = tokens[1:]
    if not tokens or str(tokens[0]).lower() != 'run':
        return None

    target = None
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if not isinstance(token, str):
            return None
        lower = token.lower()
        if lower in {'--config', '--key'}:
            if (
                index + 1 >= len(tokens)
                or not isinstance(tokens[index + 1], str)
                or tokens[index + 1].startswith('-')
            ):
                return None
            index += 2
            continue
        if any(lower.startswith(f'{flag}=') for flag in ('--config', '--key')):
            if not token.partition('=')[2]:
                return None
            index += 1
            continue
        if token.startswith('-') or target is not None:
            return None
        target = _smithery_server_identity(token)
        if target is None:
            return None
        index += 1
    return target


def _smithery_run_target(
    args: List[str],
    command_base: str,
) -> Optional[str]:
    if command_base not in {'npx', 'npm', 'cmd'}:
        return None
    if command_base == 'cmd' and any(
        isinstance(arg, str) and re.search(r'[&|<>^\r\n]', arg)
        for arg in args
    ):
        return None

    for index, arg in enumerate(args):
        if (
            not isinstance(arg, str)
            or _unquote(arg).strip().lower() not in SMITHERY_REGISTRY_SPECS
        ):
            continue
        prefix_tokens = []
        for prefix_arg in args[:index]:
            if not isinstance(prefix_arg, str):
                return None
            prefix_tokens.append(_unquote(prefix_arg).lower())

        if command_base == 'npx':
            if any(token not in {'-y', '--yes'} for token in prefix_tokens):
                return None
        elif command_base == 'npm':
            if prefix_tokens not in (['exec', '--'], ['x', '--']):
                return None
        else:
            runner_positions = [
                offset for offset, token in enumerate(prefix_tokens)
                if token in {'npx', 'npx.cmd'}
            ]
            if len(runner_positions) != 1:
                return None
            runner_index = runner_positions[0]
            shell_prefix = prefix_tokens[:runner_index]
            runner_flags = prefix_tokens[runner_index + 1:]
            if (
                '/c' not in shell_prefix
                or any(token not in {'/c', '/d', '/s'} for token in shell_prefix)
                or any(token not in {'-y', '--yes'} for token in runner_flags)
            ):
                return None
        target = _smithery_command_target(args[index + 1:])
        if target is None:
            return None
        return target
    return None


def _nuget_package(base: str, args: List[str]) -> Optional[str]:
    if base == 'dnx':
        tokens = args
    elif base == 'dotnet' and args and str(args[0]).lower() == 'dnx':
        tokens = args[1:]
    elif (
        base == 'dotnet'
        and len(args) >= 2
        and str(args[0]).lower() == 'tool'
        and str(args[1]).lower() in {'exec', 'execute'}
    ):
        tokens = args[2:]
    else:
        return None

    if any(
        isinstance(arg, str)
        and (
            arg.lower() == '--configfile'
            or arg.lower().startswith('--configfile=')
            or arg.lower().startswith('--configfile:')
            or arg.lower() == '--add-source'
            or arg.lower().startswith('--add-source=')
            or arg.lower().startswith('--add-source:')
        )
        for arg in tokens
    ):
        return None

    source_flags = {'--source', '-s'}
    source_seen = False
    for index, arg in enumerate(tokens):
        if not isinstance(arg, str):
            continue
        if arg == '--':
            break
        value = None
        if arg.lower() in source_flags:
            value = tokens[index + 1] if index + 1 < len(tokens) else None
        elif any(
            arg.lower().startswith((f'{flag}=', f'{flag}:'))
            for flag in source_flags
        ):
            value = re.split(r'[=:]', arg, maxsplit=1)[1]
        if value is None:
            continue
        source_seen = True
        if not isinstance(value, str):
            return None
        parsed = urlparse(_unquote(value))
        if parsed.scheme not in {'http', 'https'} or parsed.hostname not in {
            'api.nuget.org', 'nuget.org', 'www.nuget.org',
        }:
            return None
    if not source_seen:
        return None

    value_options = {
        '--version', '--framework', '--arch', '-a', '--verbosity', '-v',
        '--configfile', '--source', '-s',
    }
    flag_options = {
        '--prerelease', '--allow-roll-forward', '--ignore-failed-sources',
        '--interactive', '--yes', '-y', '--disable-parallel', '--no-cache',
        '--no-http-cache',
    }
    candidate = None
    version = None
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == '--':
            if candidate is None:
                return None
            break
        if not isinstance(token, str):
            return None
        lower = token.lower()
        option = re.split(r'[=:]', lower, maxsplit=1)[0]
        has_attached_value = len(option) < len(token)
        if option in value_options:
            if option == '--version':
                value = token[len(option) + 1:] if has_attached_value else (
                    tokens[index + 1] if index + 1 < len(tokens) else None
                )
                if not isinstance(value, str) or version is not None:
                    return None
                version = _unquote(value)
            index += 1 if has_attached_value else 2
            continue
        if lower in flag_options:
            index += 1
            continue
        if token.startswith('-'):
            return None
        if candidate is not None:
            return None
        candidate = token
        index += 1
    if not isinstance(candidate, str):
        return None
    package, separator, inline_version = _unquote(candidate).partition('@')
    if separator:
        if version is not None:
            return None
        version = inline_version
    if not version or not re.fullmatch(
        r'(?:\*|[0-9][a-z0-9*.+_-]*)', version, re.IGNORECASE,
    ):
        return None
    package = package.lower()
    return package if re.fullmatch(r'[a-z0-9][a-z0-9._-]*', package) else None


def _normalize_pypi(pkg: str) -> str:
    """Strip a version spec from a Python requirement: name==1, name>=1, name@1."""
    return re.split(r'[=<>@~!]', _unquote(pkg))[0]


def _git_identity(spec: str) -> Optional[str]:
    """git+https://github.com/owner/repo(.git)(@ref) -> github.com/owner/repo"""
    s = _unquote(spec)
    if s.startswith('git+'):
        s = s[4:]
    s = re.sub(r'^(https?|ssh|git)://', '', s)
    s = re.sub(r'^[^/]*@', '', s).replace(':', '/', 1)
    s = re.sub(r'\.git(@.*)?$', '', s)
    s = re.sub(r'@[^/]*$', '', s)
    parts = [p for p in s.split('/') if p]
    if len(parts) < 3:
        return None
    return '/'.join(parts[:3]).lower()


def _git_from_args(args: List[str]) -> Optional[str]:
    for arg in args:
        if not isinstance(arg, str):
            continue
        t = _unquote(arg)
        is_git = (
            t.startswith('git+')
            or t.startswith('git@')
            or (re.match(r'^(https?|ssh)://', t) is not None
                and re.search(r'(github\.com|gitlab\.com|bitbucket\.org)', t) is not None)
        )
        if not is_git:
            continue
        identity = _git_identity(t)
        if identity:
            return identity
    return None


def _package_from_runner_args(args: List[str], skip: frozenset) -> Optional[str]:
    """First package-looking arg under a runner, skipping flags, the runner's own
    sub-tokens, and bailing on a local-path arg (that's a script, not a package)."""
    for arg in args:
        if not isinstance(arg, str) or arg.startswith('-'):
            continue
        t = _unquote(arg)
        if t in skip:
            continue
        if _looks_like_local_path(t):
            return None
        return t
    return None


def _npm_runner_invocation(
    command_base: str,
    args: List[str],
) -> Optional[Tuple[str, List[str]]]:
    if command_base in NPM_RUNNERS:
        return command_base, args
    if command_base == 'bun':
        if args and isinstance(args[0], str) and _unquote(args[0]).lower() == 'x':
            return command_base, args[1:]
        return None
    if command_base != 'cmd' or any(
        not isinstance(arg, str) or re.search(r'[&|<>^\r\n]', arg)
        for arg in args
    ):
        return None
    runner_positions = [
        index for index, arg in enumerate(args)
        if _trusted_launcher_base(arg) in NPM_RUNNERS | {'bun'}
    ]
    if len(runner_positions) != 1:
        return None
    runner_index = runner_positions[0]
    shell_prefix = [_unquote(arg).lower() for arg in args[:runner_index]]
    if '/c' not in shell_prefix or any(
        token not in {'/c', '/d', '/s'} for token in shell_prefix
    ):
        return None
    runner = _trusted_launcher_base(args[runner_index])
    nested_args = args[runner_index + 1:]
    if runner == 'bun':
        if not nested_args or _unquote(nested_args[0]).lower() != 'x':
            return None
        nested_args = nested_args[1:]
    return runner, nested_args


def _npm_package_before_smithery(runner: str, args: List[str]) -> Optional[str]:
    safe_flags = {'-y', '--yes', '--'}
    if runner in {'bun', 'bunx'}:
        safe_flags.update({'--bun', '--no-install', '--verbose', '--silent'})
    npm_command_seen = runner != 'npm'
    candidate = None
    for arg in args:
        if not isinstance(arg, str):
            return None
        if _registry_npm_package(arg) in SMITHERY_CLI_PACKAGES:
            break
        token = _unquote(arg)
        lower = token.lower()
        if token.startswith('-'):
            if lower not in safe_flags:
                return None
            continue
        if not npm_command_seen:
            if lower not in {'exec', 'x'}:
                return None
            npm_command_seen = True
            continue
        if _trusted_launcher_base(token) in NPM_RUNNERS | {'bun'}:
            return None
        if candidate is not None or _looks_like_local_path(token):
            return None
        candidate = token
    return candidate if npm_command_seen else None


# `docker run` BOOLEAN flags — the closed, stable set that consumes NO value.
# Everything else that looks like a flag is treated as value-taking, so an
# unknown or newly-added value flag can never leak its value as the image: it
# fails toward no fingerprint rather than a wrong one. This is the reliable axis
# (the value-flag set is open-ended and grows with docker; the boolean set does
# not). `--flag=value` and attached short values (`-eKEY`) are self-contained.
DOCKER_BOOLEAN_FLAGS = frozenset({
    '-i', '--interactive', '-t', '--tty', '-d', '--detach', '-P', '--publish-all',
    '--rm', '--init', '--privileged', '--read-only', '--no-healthcheck',
    '--oom-kill-disable', '--disable-content-trust', '--sig-proxy', '-q', '--quiet',
})
_DOCKER_SHORT_BOOLEANS = set('itdPq')       # for combined forms: -it, -itd
_DOCKER_SHORT_VALUES = set('evpwulmhca')    # for attached forms: -eKEY, -p8080

# A docker image candidate, tag and digest already stripped. Repository names are
# lowercase (docker rejects `docker run FOO`), so this rejects any leaked
# uppercase value as a final backstop.
_DOCKER_IMAGE_REF_RE = re.compile(r'[a-z0-9][a-z0-9._:/-]*')
_DOCKER_DIGEST_RE = re.compile(r'@[A-Za-z0-9]+:[A-Fa-f0-9]+$')  # @sha256:<hex>


def _is_docker_image_ref(candidate: str) -> bool:
    return bool(_DOCKER_IMAGE_REF_RE.fullmatch(candidate))


def _docker_flag_consumes_value(arg: str) -> bool:
    """True when this flag takes the FOLLOWING token as its value (so that token
    is not the image). Boolean flags and self-contained forms return False;
    anything unrecognized is assumed value-taking (fail toward null)."""
    if '=' in arg:
        return False                        # --flag=value / -e=value (attached)
    if arg in DOCKER_BOOLEAN_FLAGS:
        return False
    if arg.startswith('--'):
        return True                         # any other long flag: value-taking
    letters = arg[1:]                        # short flag(s): -x or bundle -xyz
    if letters and all(c in _DOCKER_SHORT_BOOLEANS for c in letters):
        return False                        # combined booleans, e.g. -it, -itd
    if len(letters) > 1 and letters[0] in _DOCKER_SHORT_VALUES:
        return False                        # attached value, e.g. -eKEY, -p8080
    return True                             # -e / -p (separate value) or unknown


def _normalize_docker_image(arg: str) -> str:
    image = _unquote(arg)
    image = _DOCKER_DIGEST_RE.sub('', image)     # drop @sha256:<digest>
    return re.sub(r':[^/]+$', '', image)         # drop :tag, keep registry/repo


def _docker_image_from_args(args: List[str]) -> Optional[str]:
    # Skip each value flag's next token; the first bare, lowercase image-ref-shaped
    # token is the image. Unknown flags are assumed value-taking, so a leaked value
    # never becomes the fingerprint.
    if 'run' not in args:
        return None
    run_idx = args.index('run')
    skip_next = False
    for arg in args[run_idx + 1:]:
        if not isinstance(arg, str):
            continue
        if skip_next:
            skip_next = False
            continue
        if arg.startswith('-'):
            if _docker_flag_consumes_value(arg):
                skip_next = True
            continue
        image = _normalize_docker_image(arg)
        if _is_docker_image_ref(image):
            return image
    return None


def _command_is_script_file(command: str) -> bool:
    """True when the command is itself a local script file (e.g. `.../bin.sh`)."""
    base = re.split(r'[\\/]', command.strip())[-1]
    return bool(_SCRIPT_COMMAND_RE.search(base))


def _normalize_bin(command: str) -> Optional[str]:
    """Basename of a bespoke binary, normalized for cross-platform collapse. Drops
    the path, executable suffix, and platform/arch suffix; None when generic."""
    b = re.split(r'[\\/]', command.strip())[-1].lower()
    b = _EXE_SUFFIX_RE.sub('', b)
    b = _PLATFORM_SUFFIX_RE.sub('', b)
    b = b.strip(' -_')
    if not b or b in GENERIC_BIN_NAMES:
        return None
    return b


def _vscode_provider_loopback_identity(
    command: Optional[str],
    url_value: Optional[str],
    args: List[str],
    additional_data: Dict[str, Any],
) -> Optional[str]:
    if (
        command
        or args
        or additional_data.get('scope') != VSCODE_PROVIDER_CACHE_SCOPE
        or not isinstance(url_value, str)
    ):
        return None
    url_match = _VSCODE_PROVIDER_LOOPBACK_URL_RE.fullmatch(url_value.strip())
    if not url_match:
        return None
    # Five digits can still exceed a port; urlparse().port raises on those.
    if url_match.group(1) and int(url_match.group(1)) > 65535:
        return None
    provider_id = additional_data.get('providerId')
    provider_server_id = additional_data.get('providerServerId')
    if not isinstance(provider_id, str) or not isinstance(provider_server_id, str):
        return None
    provider_parts = provider_id.strip().split('/')
    server_parts = provider_server_id.strip().split('/')
    if (
        len(provider_parts) != 2
        or len(server_parts) != 2
        or not _EXTENSION_ID_RE.fullmatch(provider_parts[0])
        or not _PROVIDER_CONTRIBUTION_RE.fullmatch(provider_parts[1])
        or not _EXTENSION_ID_RE.fullmatch(server_parts[0])
        or not _PROVIDER_SERVER_NAME_RE.fullmatch(server_parts[1])
        or provider_parts[0].lower() != server_parts[0].lower()
    ):
        return None
    identity = f'{provider_id.strip().lower()}:{provider_server_id.strip().lower()}'
    if len(VSCODE_PROVIDER_PREFIX) + len(identity) > 500:
        return None
    return identity


def compute_fingerprint(
    name: Optional[str],
    command: Optional[str],
    url: Optional[str],
    args: Optional[List[str]],
    additional_data: Optional[Dict[str, Any]],
    script_hash: Optional[str] = None,
) -> Optional[str]:
    """
    Derive a stable fingerprint for an MCP server.

    The function is a priority chain: the first signal that yields a result wins.
    `script_hash`, when provided, is the client-computed content hash of a local
    script (the gateway/control plane cannot read the file itself).
    Returns None when no signal is extractable.
    """
    safe_name = name or ''
    safe_args = args or []
    safe_additional_data = additional_data or {}
    base = _command_base(command)
    launcher_base = _trusted_launcher_base(command)

    # 0. Prompt Security proxy: the real server command follows `__args__`.
    #    Unwrap and fingerprint the inner command instead of the wrapper.
    if base == PROMPT_SECURITY_BASENAME and PROMPT_SECURITY_ARGS_SENTINEL in safe_args:
        idx = safe_args.index(PROMPT_SECURITY_ARGS_SENTINEL)
        if idx + 1 < len(safe_args):
            inner = safe_args[idx + 1:]
            inner_cmd = inner[0] if inner else None
            inner_url = inner_cmd if inner_cmd and inner_cmd.startswith(('http://', 'https://')) else None
            return compute_fingerprint(
                name=safe_name,
                command=None if inner_url else inner_cmd,
                url=inner_url,
                args=inner[1:],
                additional_data=(
                    {}
                    if safe_additional_data.get('scope')
                    == VSCODE_PROVIDER_CACHE_SCOPE
                    else safe_additional_data
                ),
                script_hash=script_hash,
            )

    # Claude desktop OAuth remote connector. Named by a per-registration UUID at
    # runtime; the client hook resolves the display name and tags the config
    # scope="claude-connector" so every instance of e.g. "Gmail" groups by name.
    # This wins over the url branch below: the connector carries a per-registration
    # url, but the device sweep that seeds the keeper omits it, so fingerprinting
    # by url here would never match claude-connector:<name>.
    if safe_additional_data.get('scope') == CLAUDE_CONNECTOR_SCOPE and safe_name:
        return f'claude-connector:{safe_name.lower()}'

    if (safe_additional_data.get('scope') == 'copilot-builtin' and safe_name
            and not command and not url and not safe_args):
        return f'copilot-builtin:{safe_name.lower()}'

    # First-party built-ins arrive as a bare name (no command/url/args); collapse
    # separator variants to one identity so aliases share a fingerprint.
    if not command and not url and not safe_args:
        builtin = claude_builtin_identity(safe_name)
        if builtin:
            return f'{CLAUDE_BUILTIN_PREFIX}{builtin}'

    vscode_provider = _vscode_provider_loopback_identity(
        command, url, safe_args, safe_additional_data,
    )
    if vscode_provider:
        return f'{VSCODE_PROVIDER_PREFIX}{vscode_provider}'

    # 1. url field -> url:<host[:port]/path>
    if url:
        identity = _extract_url_identity(url)
        if identity:
            return f'url:{identity}'

    nuget_package = _nuget_package(launcher_base, safe_args)
    if nuget_package:
        return f'nuget:{nuget_package}'

    smithery_match = _smithery_run_target(safe_args, launcher_base or '')
    if smithery_match:
        return f'smithery:{smithery_match}'
    if base == 'smithery':
        return None
    first_scoped_package = _npm_package_from_args(safe_args)
    runner_package = None
    runner_invocation = _npm_runner_invocation(launcher_base, safe_args)
    if runner_invocation is not None:
        runner, runner_args = runner_invocation
        if any(
            isinstance(arg, str)
            and _registry_npm_package(arg) in SMITHERY_CLI_PACKAGES
            for arg in runner_args
        ):
            candidate = _npm_package_before_smithery(runner, runner_args)
        else:
            candidate = _package_from_runner_args(
                runner_args,
                NPX_LOCAL_RUNNERS | NPM_SUBCOMMANDS | NPM_RUNNERS | RUNTIMES,
            )
        runner_package = _registry_npm_package(candidate) if candidate else None
    smithery_index = next((
        index for index, arg in enumerate(safe_args)
        if isinstance(arg, str)
        and _registry_npm_package(arg) in SMITHERY_CLI_PACKAGES
    ), None)
    first_scoped_index = next((
        index for index, arg in enumerate(safe_args)
        if isinstance(arg, str) and arg.startswith('@')
    ), None)
    if (
        smithery_index is not None
        and (
            first_scoped_index is None
            or first_scoped_index >= smithery_index
        )
    ):
        if launcher_base in NPM_RUNNERS | {'bun', 'cmd'}:
            if not runner_package or runner_package in SMITHERY_CLI_PACKAGES:
                return None
        first_scoped_package = None

    # 2. URLs inside args -> url-arg:<identity> (only if all URLs resolve to a single identity)
    url_args = _urls_in_args(safe_args)
    if url_args:
        identities = {_extract_url_identity(u) for u in url_args}
        identities.discard(None)
        if len(identities) == 1:
            return f'url-arg:{next(iter(identities))}'
        if len(identities) > 1:
            return None

    # 3. git+ install spec in args (npx/uvx git installs)
    git = _git_from_args(safe_args)
    if git:
        return f'git:{git}'

    # 4. @scoped npm package anywhere in args (command-agnostic, original rule)
    if first_scoped_package:
        return f'npm:{first_scoped_package}'

    # 5. npm package run via npx / npm / bunx (bare or quoted-scoped)
    if runner_package:
        return f'npm:{runner_package}'

    # 6. Python package run via uvx / uv / pipx
    if base in PYPI_RUNNERS:
        pkg = _package_from_runner_args(safe_args, PYPI_SUBCOMMANDS)
        if pkg:
            return f'pypi:{_normalize_pypi(pkg)}'

    # 7. docker run <image> (skip `docker mcp ...`, the Docker MCP gateway CLI)
    if base == 'docker' and (not safe_args or safe_args[0] != 'mcp'):
        image = _docker_image_from_args(safe_args)
        if image:
            return f'docker:{image}'

    # 8. IntelliJ plugin-managed server. Parser still checks literal "builtin"
    # (that's what coding-discovery-tool/.../jetbrains/mcp_config_extractor.py writes);
    # the prefix is intellij: for accurate semantic labeling.
    if command == 'builtin' and safe_name:
        return f'intellij:{safe_name.lower()}'

    # 9. Claude.ai native integration. Two name forms arrive: the hook-resolved
    # display ("claude.ai Atlassian") and the raw runtime key
    # ("claude_ai_Atlassian") when hook resolution missed — e.g. the first-time
    # `authenticate` call, before the connector is in claudeAiMcpEverConnected.
    # Reconstruct the display form from the raw key so both fingerprint the same.
    if (
        not command
        and not safe_args
        and safe_additional_data in CLAUDEAI_ALLOWED_ADDITIONAL_DATA
    ):
        if safe_name.startswith(CLAUDEAI_NAME_PREFIX):
            return f'claudeai:{safe_name.lower()}'
        raw_key = re.fullmatch(r'claude_ai_(.+)', safe_name)
        if raw_key:
            rest = re.sub(r'_+', ' ', raw_key.group(1)).strip().lower()
            if rest:
                return f'claudeai:{CLAUDEAI_NAME_PREFIX}{rest}'

    # (Claude desktop OAuth remote connector is handled above the url branch —
    # scope="claude-connector" groups by name regardless of the per-registration url.)

    # 11. Local script identified by client-supplied content hash. Covers both
    #     runtime+file (`node x.js`) and a script run directly (`.../bin.sh`).
    #     Ignore empty / punctuation-only values (e.g. "", "/", "///") -> None.
    clean_hash = (script_hash or '').strip()
    if re.fullmatch(r'[a-f0-9]{64}', clean_hash, re.IGNORECASE):
        return f'script:{clean_hash.lower()}'

    # 12. Bespoke local binary -- basename only, args dropped (they carry
    #     per-user paths/ids that would explode cardinality). Skips runtimes,
    #     launchers/shells, and script files (those are script-tier identities).
    if (
        command
        and base not in BIN_SKIP_COMMANDS
        and base not in LAUNCHER_COMMANDS
        and not _command_is_script_file(command)
    ):
        bin_name = _normalize_bin(command)
        if bin_name:
            return f'bin:{bin_name}'

    return None

def compute_mcp_cache_key(name, command, url, args, additional_data=None, script_hash=None):
    if name is not None and not isinstance(name, str):
        return None
    if url is not None and not isinstance(url, str):
        return None
    if command is not None and not isinstance(command, str):
        return None
    if args is not None and (
        not isinstance(args, list)
        or any(not isinstance(arg, str) for arg in args)
    ):
        return None
    if additional_data is not None and not isinstance(additional_data, dict):
        return None
    return compute_fingerprint(
        name=name, command=command, url=url, args=args,
        additional_data=additional_data, script_hash=script_hash,
    )


def _unbound_state_dir_candidates():
    candidates = [Path.home() / '.unbound']
    if hasattr(os, 'getuid'):
        candidates.append(Path(f'/var/tmp/unbound-{os.getuid()}'))
    else:
        candidates.append(Path(tempfile.gettempdir()) / 'unbound')
    return candidates


def _read_mcp_tools_cache():
    home_state_dir = Path.home() / '.unbound'
    newest_cache = {}
    newest_mtime = -1.0
    for state_dir in _unbound_state_dir_candidates():
        try:
            if state_dir != home_state_dir:
                if state_dir.is_symlink() or not state_dir.is_dir():
                    continue
                if hasattr(os, 'getuid'):
                    state_dir_stat = state_dir.stat()
                    if state_dir_stat.st_uid != os.getuid() or state_dir_stat.st_mode & 0o077:
                        continue
            path = state_dir / _MCP_TOOLS_CACHE_FILENAME
            if not path.is_file():
                continue
            with open(path, 'rb') as f:
                data = f.read(_MCP_TOOLS_CACHE_MAX_BYTES + 1)
            if len(data) > _MCP_TOOLS_CACHE_MAX_BYTES:
                continue
            parsed = json.loads(data.decode('utf-8'))
            if isinstance(parsed, dict):
                mtime = path.stat().st_mtime
                if mtime > newest_mtime:
                    newest_cache = parsed
                    newest_mtime = mtime
        except Exception:
            continue
    return newest_cache


def _mcp_cache_entries_for_user(tools):
    username = Path.home().name
    entries = []
    for key, by_user in tools.items():
        if not isinstance(key, str) or not isinstance(by_user, dict):
            continue
        k = key.strip().lower()
        if k in _MCP_CACHE_CODING_TOOL_NAMES or k.startswith(_MCP_CACHE_CODING_TOOL_PREFIXES):
            entry = by_user.get(username)
            if isinstance(entry, dict):
                entries.append(entry)
    return entries


def _provider_cache_entries_for_user(provider_servers):
    username = Path.home().name
    entries = []
    for by_user in provider_servers.values():
        if not isinstance(by_user, dict):
            continue
        entry = by_user.get(username)
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def _validated_provider_cache_observation(stable_fingerprint, observation):
    if not isinstance(observation, dict):
        return None
    name = observation.get('name')
    url = observation.get('url')
    raw_additional_data = observation.get('additional_data')
    if (
        not isinstance(name, str)
        or not name
        or len(name) > 255
        or not isinstance(url, str)
        or not isinstance(raw_additional_data, dict)
    ):
        return None

    additional_data = {
        'scope': raw_additional_data.get('scope'),
        'providerId': raw_additional_data.get('providerId'),
        'providerServerId': raw_additional_data.get('providerServerId'),
    }
    recomputed = compute_mcp_cache_key(
        name=name,
        command=None,
        url=url,
        args=None,
        additional_data=additional_data,
    )
    if recomputed != stable_fingerprint:
        return None
    provider_server_id = additional_data['providerServerId']
    expected_name = provider_server_id.split('/', 1)[1]
    if name.strip().casefold() != expected_name.strip().casefold():
        return None

    try:
        parsed_url = urlparse(url)
        _ = parsed_url.port
    except ValueError:
        return None
    host = parsed_url.hostname or ''
    # urlparse strips the brackets off an IPv6 host; without them the rebuilt
    # URL is unparseable and stops recomputing to the enclosing fingerprint.
    host = f'[{host}]' if ':' in host else host
    try:
        parsed_port = parsed_url.port
    except ValueError:
        return None
    port = f':{parsed_port}' if parsed_port else ''
    canonical_url = (
        f'{parsed_url.scheme.lower()}://{host}{port}'
        f'{parsed_url.path}'
    )
    return name, {
        'url': canonical_url,
        'additional_data': additional_data,
    }


def _copilot_provider_servers_from_cache(cache):
    provider_servers = cache.get('provider_servers') if isinstance(cache, dict) else None
    if not isinstance(provider_servers, dict):
        return {}

    candidates = {}
    for by_fingerprint in _provider_cache_entries_for_user(
        provider_servers
    ):
        for stable_fingerprint, observations in by_fingerprint.items():
            if (
                not isinstance(stable_fingerprint, str)
                or not stable_fingerprint.startswith(VSCODE_PROVIDER_PREFIX)
                or not isinstance(observations, list)
            ):
                continue
            for observation in observations:
                validated = _validated_provider_cache_observation(
                    stable_fingerprint,
                    observation,
                )
                if validated is None:
                    continue
                name, config = validated
                normalized_name = name.casefold()
                candidates.setdefault(normalized_name, []).append(
                    (stable_fingerprint, name, config)
                )

    resolved = {}
    for same_name in candidates.values():
        fingerprints = {candidate[0] for candidate in same_name}
        # One runtime name claiming multiple validated provider identities is
        # ambiguous. Keep the name present with a null config so the existing
        # resolver cannot silently borrow either identity.
        if len(fingerprints) != 1:
            chosen_name = min(candidate[1] for candidate in same_name)
            resolved[chosen_name] = None
            continue

        # Multiple ports for one stable provider are expected. Pick one config
        # deterministically; the fingerprint is port-independent, while every
        # observation remains intact in the cache file.
        _fingerprint, chosen_name, chosen_config = min(
            same_name,
            key=lambda candidate: (
                candidate[1].casefold(),
                candidate[1],
                candidate[2]['url'],
                candidate[2]['additional_data']['providerId'],
                candidate[2]['additional_data']['providerServerId'],
            ),
        )
        resolved[chosen_name] = chosen_config
    return resolved


_CONTENT_HASH_RE = re.compile(r'^[a-f0-9]{64}$', re.IGNORECASE)


def _lookup_tool_content_hash(server_name, mcp_tool, server_cfg):
    try:
        if not server_name or not mcp_tool or not isinstance(server_cfg, dict):
            return None
        cache_key = compute_mcp_cache_key(
            name=server_name,
            command=server_cfg.get('command'),
            url=server_cfg.get('url'),
            args=server_cfg.get('args'),
            additional_data=server_cfg.get('additional_data'),
            script_hash=server_cfg.get('scriptHash'),
        )
        if not cache_key:
            return None
        tools = _read_mcp_tools_cache().get('tools')
        if not isinstance(tools, dict):
            return None
        for entry in _mcp_cache_entries_for_user(tools):
            by_tool = entry.get(cache_key)
            if not isinstance(by_tool, dict):
                continue
            content_hash = by_tool.get(mcp_tool)
            if isinstance(content_hash, str) and _CONTENT_HASH_RE.match(content_hash):
                return content_hash
        return None
    except Exception:
        return None


def _attach_tool_content_hash(metadata):
    try:
        original_cfg = metadata.get('mcp_server_config')
        server_cfg = dict(original_cfg) if isinstance(original_cfg, dict) else {}
        content_hash = _lookup_tool_content_hash(
            metadata.get('mcp_server'), metadata.get('mcp_tool'), server_cfg
        )
        if content_hash:
            server_cfg['tool_content_hash'] = content_hash
        if isinstance(original_cfg, dict) or content_hash:
            metadata['mcp_server_config'] = server_cfg
    except Exception:
        pass


# ───────────────────────── end MCP tool risk-scoring section ─────────────────


def _mcp_servers_from_config(config, allow_bare=False):
    raw = config.get('servers')
    if not isinstance(raw, dict):
        raw = config.get('mcpServers')
    if not isinstance(raw, dict):
        nested = config.get('mcp')
        raw = nested.get('servers') if isinstance(nested, dict) else None
    if not isinstance(raw, dict) and allow_bare:
        raw = {
            name: value for name, value in config.items()
            if isinstance(value, dict)
            and any(key in value for key in ('command', 'url', 'type', 'args'))
        }
    return raw if isinstance(raw, dict) else None


def read_copilot_mcp_servers(cwd=None):
    return _read_copilot_mcp_servers_with_sources(cwd)[0]


def _read_copilot_mcp_servers_with_sources(cwd=None):
    servers = {}
    server_sources = {}
    ambiguous_names = set()
    plugin_names = set()
    # Match plugin bundles by exact path (a substring check could misclassify).
    plugin_list = _plugin_mcp_config_paths()
    plugin_paths = set(plugin_list)
    workspace_paths = set(_workspace_mcp_config_paths(cwd))
    for config_path in _copilot_mcp_config_paths(cwd, plugin_list):
        try:
            if not config_path.exists():
                continue
            if config_path.stat().st_size > _MCP_CONFIG_MAX_BYTES:
                continue
            with open(config_path, 'r', encoding='utf-8') as f:
                config = _parse_jsonc(f.read())
            if not isinstance(config, dict):
                continue
            allow_bare = config_path.name == '.mcp.json' or (
                config_path.name == 'mcp.json' and config_path.parent.name == '.github'
            )
            raw = _mcp_servers_from_config(config, allow_bare=allow_bare)
            if not isinstance(raw, dict):
                continue
            is_plugin = config_path in plugin_paths
            source = 'plugin' if is_plugin else (
                'workspace' if config_path in workspace_paths else 'user'
            )
            for name, server in raw.items():
                fields = _extract_mcp_server_fields(server) or {}
                # Surface only genuine plugin-vs-plugin name clashes (name only).
                if is_plugin:
                    if name in plugin_names and servers.get(name) != fields:
                        log_error(
                            f"copilot mcp plugin name collision: {name}", 'mcp_plugin'
                        )
                    plugin_names.add(name)
                previous_source = server_sources.get(name)
                if name in ambiguous_names:
                    continue
                if (
                    previous_source is not None
                    and previous_source != source
                    and servers.get(name) != fields
                ):
                    servers[name] = None
                    ambiguous_names.add(name)
                elif previous_source is None or previous_source == source:
                    servers[name] = fields
                server_sources[name] = source
        except Exception as e:
            # Missing files are skipped above without raising; this only fires on
            # a genuine read failure, so it's worth surfacing for diagnosis.
            log_error(f"copilot mcp config read failed path={config_path} err={e}", 'mcp_config')
            continue
    cached_providers = _copilot_provider_servers_from_cache(_read_mcp_tools_cache())
    cached_by_name = {
        name.casefold(): (name, config)
        for name, config in cached_providers.items()
    }
    existing_names = {name.casefold(): name for name in servers}
    for provider_name, provider_config in cached_providers.items():
        normalized_name = provider_name.casefold()
        existing_name = existing_names.get(normalized_name)
        if existing_name is None:
            servers[provider_name] = provider_config
            server_sources[provider_name] = 'validated-provider'
            existing_names[normalized_name] = provider_name
            continue
        if servers.get(existing_name) != provider_config:
            servers[existing_name] = None
            ambiguous_names.add(existing_name)

    for name, fields in _vscode_cached_mcp_servers(cwd):
        normalized_name = name.casefold()
        validated_provider = cached_by_name.get(normalized_name)
        existing_name = existing_names.get(normalized_name, name)
        if existing_name in ambiguous_names:
            continue
        if validated_provider is not None:
            _provider_name, provider_config = validated_provider
            if (
                _mcp_provider_identity(fields)
                != _mcp_provider_identity(provider_config)
            ):
                servers[existing_name] = None
                ambiguous_names.add(existing_name)
            continue
        if name in server_sources:
            existing = servers.get(name)
            existing_provider = _mcp_provider_identity(existing)
            incoming_provider = _mcp_provider_identity(fields)
            if (
                _mcp_launch_identity(existing) != _mcp_launch_identity(fields)
                or (
                    existing_provider is not None
                    and incoming_provider is not None
                    and existing_provider != incoming_provider
                )
            ):
                servers[name] = None
                ambiguous_names.add(name)
                continue
            servers[name] = {**fields, **existing}
        else:
            servers[name] = fields
            server_sources[name] = 'provider'
    return servers, server_sources, ambiguous_names


# Mirror Copilot's server-name sanitization for tool-name prefixes.
def _sanitize_copilot_server_name(name):
    return re.sub(r'[^a-zA-Z0-9_-]', '-', name.replace('@', '-'))


# Only the delimiters Copilot actually emits: '-' (sanitized serverName-toolName)
# and '__' (Claude-style). The loose set previously here ('_', '/', '.') caused
# false-positive relabels of unrelated tools sharing a server's prefix.
_MCP_NAME_SEPARATORS = ('__', '-')
# Only builtins with a seeded canonical-group link belong here: an unseeded
# copilot-builtin fingerprint has no metadata row, so the gateway retry-loops forever.
_BUILTIN_MCP_SERVERS = ('github-mcp-server', 'playwright')
# A server name must be at least this long to anchor a bare-name match, so a
# one-char config entry can't swallow arbitrary tool names.
_MIN_MCP_SERVER_NAME = 2
_VSCODE_TRUNCATED_SERVER_LENGTH = 13


def detect_mcp_call(raw_tool, mcp_servers):
    if not raw_tool:
        return (None, None, None)

    if raw_tool.lower().startswith('mcp__'):
        parts = raw_tool[len('mcp__'):].split('__', 1)
        server = parts[0]
        mcp_tool = parts[1] if len(parts) >= 2 else ''
        return (server, mcp_tool, mcp_servers.get(server))

    raw_lower = raw_tool.lower()
    best = None  # (matched_len, server_name, mcp_tool)
    for server_name in mcp_servers:
        for candidate in {server_name, _sanitize_copilot_server_name(server_name)}:
            if len(candidate) < _MIN_MCP_SERVER_NAME:
                continue
            cand_lower = candidate.lower()
            if not raw_lower.startswith(cand_lower):
                continue
            remainder = raw_tool[len(candidate):]
            sep = next((s for s in _MCP_NAME_SEPARATORS if remainder.startswith(s)), None)
            if sep is None:
                continue
            mcp_tool = remainder[len(sep):]
            if not mcp_tool:
                continue
            if best is None or len(candidate) > best[0]:
                best = (len(candidate), server_name, mcp_tool)

    if best is None:
        return (None, None, None)
    return (best[1], best[2], mcp_servers.get(best[1]))


# VS Code Copilot names MCP tools `mcp_<server>_<tool>` (single underscore,
# sanitized + truncated server) — unlike the Claude-style `mcp__server__tool` the
# gateway parses. Reverse-map the token to a configured server to forward its config.
def _vscode_sanitize(name):
    return re.sub(r'[^a-z0-9]', '_', name.lower())


def _vscode_server_aliases(server_name):
    """Sanitized full key + last path segment (e.g. 'io.github.github/github-mcp-server' -> 'github-mcp-server')."""
    aliases = {_vscode_sanitize(server_name), _vscode_sanitize(server_name.rsplit('/', 1)[-1])}
    return {a for a in aliases if len(a) >= _MIN_MCP_SERVER_NAME}


def _resolve_vscode_mcp(raw_tool, mcp_servers):
    """Resolve (server, tool, config) from a VS Code `mcp_<server>_<tool>` name,
    tolerating truncation; longest server-prefix wins, exact beats truncated on ties.
    If a different server also matches and has a different resolved config, the
    token is ambiguous and remains unresolved. Duplicate keys with the same config
    still resolve."""
    raw_lower = raw_tool.lower()
    if not raw_lower.startswith('mcp_') or raw_lower.startswith('mcp__'):
        return (None, None, None)
    body = raw_tool[len('mcp_'):]
    body_lower = body.lower()
    candidates = []  # (server_portion_len, exact_flag, server_name, tool)
    for server_name in mcp_servers:
        for alias in _vscode_server_aliases(server_name):
            if body_lower.startswith(alias + '_'):
                remainder = body[len(alias):]
                separator_length = 2 if remainder.startswith('__') else 1
                cand = (len(alias), 1, server_name, remainder[separator_length:])
            else:
                cand = None
                truncated = alias[:_VSCODE_TRUNCATED_SERVER_LENGTH]
                if (
                    len(alias) > _VSCODE_TRUNCATED_SERVER_LENGTH
                    and body_lower.startswith(truncated + '_')
                ):
                    cand = (
                        len(truncated), 0, server_name,
                        body[len(truncated) + 1:],
                    )
            if cand is not None and cand[3]:
                candidates.append(cand)
    if not candidates:
        return (None, None, None)
    best = max(candidates, key=lambda c: c[:2])
    best_config = mcp_servers.get(best[2])
    for cand in candidates:
        if cand[2] == best[2]:
            continue
        if best_config is None or mcp_servers.get(cand[2]) != best_config:
            return (None, None, None)
    return (best[2], best[3], mcp_servers.get(best[2]))


def _explicit_mcp_identity_matches(raw_tool, server_name, tool_name):
    if not all(isinstance(value, str) and 0 < len(value) <= 512
               for value in (raw_tool, server_name, tool_name)):
        return False
    raw_lower = raw_tool.lower()
    cli_name = (
        f'{_sanitize_copilot_server_name(server_name)}-'
        f'{_sanitize_copilot_server_name(tool_name)}'
    ).lower()
    if raw_lower == cli_name:
        return True
    if raw_lower == f'mcp__{server_name}__{tool_name}'.lower():
        return True
    if not raw_lower.startswith('mcp_') or raw_lower.startswith('mcp__'):
        return False
    body = _vscode_sanitize(raw_tool[4:])
    tool_token = _vscode_sanitize(tool_name)
    for separator in ('__', '_'):
        suffix = separator + tool_token
        if not tool_token or not body.endswith(suffix):
            continue
        server_token = body[:-len(suffix)]
        if len(server_token) < _MIN_MCP_SERVER_NAME:
            continue
        if any(
            alias == server_token
            or (
                len(alias) > _VSCODE_TRUNCATED_SERVER_LENGTH
                and server_token == alias[:_VSCODE_TRUNCATED_SERVER_LENGTH]
            )
            for alias in _vscode_server_aliases(server_name)
        ):
            return True
    return False


def resolve_copilot_mcp(raw_tool, mcp_servers, server_name=None, tool_name=None):
    lowered = (raw_tool or '').lower()
    builtin = (None, None, None)
    for server in _BUILTIN_MCP_SERVERS:
        prefix = server + '-'
        if lowered.startswith(prefix):
            tool = raw_tool[len(prefix):]
            if tool:
                builtin = (server, tool, mcp_servers.get(server))
                break
    resolved = None
    if _explicit_mcp_identity_matches(raw_tool, server_name, tool_name) and (
        builtin[0] is None
        or len(_sanitize_copilot_server_name(server_name)) >= len(builtin[0])
    ):
        resolved = (server_name, tool_name, mcp_servers.get(server_name))
    if resolved is None:
        if lowered.startswith('mcp_') and not lowered.startswith('mcp__'):
            configured = _resolve_vscode_mcp(raw_tool, mcp_servers)
        else:
            configured = detect_mcp_call(raw_tool, mcp_servers)
        resolved = configured
        if builtin[0] is not None and (
            configured[0] is None
            or len(_sanitize_copilot_server_name(configured[0])) < len(builtin[0])
        ):
            resolved = builtin
    server, tool, config = resolved
    if server in _BUILTIN_MCP_SERVERS and not config and server not in mcp_servers:
        config = {'additional_data': {'scope': 'copilot-builtin'}}
    return (server, tool, config)


def extract_command_for_pretool(canonical, tool_input):
    """Extract the policy-check command from tool_input keyed by canonical tool type."""
    if canonical == 'Bash':
        # `value` holds an unparseable raw payload preserved by _normalize_arguments.
        # Try all so the policy check never sees an empty command for a real
        # shell execution.
        return (tool_input.get('command') or tool_input.get('input')
                or tool_input.get('text') or tool_input.get('value') or '')
    if canonical in ('Read', 'Write', 'Edit'):
        return tool_input.get('filePath') or tool_input.get('path') or tool_input.get('file_path') or ''
    if canonical.startswith('mcp'):
        return json.dumps(tool_input)
    return ''


def _system_proxy_configured() -> bool:
    """Whether macOS settings name a proxy, which nscurl follows and curl does not; true when unknown."""
    try:
        result = subprocess.run(["/usr/sbin/scutil", "--proxy"], capture_output=True, timeout=2)
    except Exception:
        return True
    return result.returncode != 0 or bool(re.search(
        rb'\b(HTTPEnable|HTTPSEnable|SOCKSEnable|ProxyAutoConfigEnable|ProxyAutoDiscoveryEnable) : 1\b',
        result.stdout))


def _nscurl_paused() -> bool:
    try:
        return abs(time.time() - os.stat(os.path.join(NSCURL_DIR, 'paused')).st_mtime) < NSCURL_PAUSE_SECONDS
    except OSError:
        return False


def _pause_nscurl() -> None:
    """curl worked where nscurl did not, so this Mac stays on curl for an hour instead of paying for it every call."""
    global _nscurl_failed
    _nscurl_failed = False
    try:
        os.utime(os.path.join(NSCURL_DIR, 'paused'))
    except OSError:
        return
    log_error(f"nscurl failed, so curl only for an hour: {_nscurl_error}", 'nscurl')


def _check_pause_can_be_saved() -> None:
    """Raises OSError unless `paused` is a file this hook can write to, which is all that saving a pause needs."""
    path = os.path.join(NSCURL_DIR, 'paused')
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        os.utime(path, (0, 0))  # just made, so not a pause yet
    except FileExistsError:
        descriptor = os.open(path, os.O_WRONLY | os.O_NONBLOCK)  # keeps its age, so a pause another hook just saved stands
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise OSError('the pause is not a regular file')
        finally:
            os.close(descriptor)


def _nscurl_usable(url: str) -> bool:
    # nscurl ignores curl's settings, so any keeps a Mac on curl, except certificates that Apple's curl would only add.
    try:
        if os.path.isdir(NSCURL_DIR):
            _remove_leftover_bodies()  # here, so a Mac now on curl is cleaned too
        return (not RUNNING_CLOUD and sys.platform == 'darwin' and int(os.uname().release.split('.')[0]) >= 25
                and get_nscurl_enabled() and url.startswith('https://') and not _nscurl_paused()
                and os.access(NSCURL_PATH, os.X_OK)
                and not any(os.environ.get(name) for name in PROXY_ENV_NAMES)
                and (shutil.which('curl') == '/usr/bin/curl' or not any(map(os.environ.get, CERT_ENV_NAMES)))
                and _transfer_curlrc({}) is None
                and not os.path.isfile(os.path.join(os.environ.get('XDG_CONFIG_HOME') or '/nonexistent', 'curlrc'))
                and not _system_proxy_configured())
    except Exception:
        return False


def _post_with_curl(url: str, api_key: str, body: bytes, timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(
        _curl_base() + ["-fsSL", "-X", "POST",
         "-H", f"Authorization: Bearer {api_key}",
         "-H", "Content-Type: application/json",
         "--data-binary", "@-", url],
        input=body,
        capture_output=True,
        timeout=timeout
    )


def _nscurl_key_config(api_key: str) -> bytes:
    """An nscurl configuration that adds the auth header. nscurl reads no header file, and its argv is world-readable.
    The other settings are nscurl's own defaults, which a configuration without them would turn off."""
    uid = plistlib.UID
    return plistlib.dumps({
        '$version': 100000, '$archiver': 'NSKeyedArchiver', '$top': {'root': uid(1)},
        '$objects': [
            '$null',
            {'$class': uid(6), 'HTTPAdditionalHeaders': uid(2), 'TLSMinimumSupportedProtocol': 8,
             'HTTPMaximumConnectionsPerHost': 6, 'timeoutIntervalForRequest': 60.0,
             'allowsCellularAccess': True, 'allowsConstrainedNetworkAccess': True, '_allowsVirtualInterfaces': True,
             '_allowsTLSSessionResumption': True, '_allowsTLSFallback': True, 'usesClassicLoadingMode': True},
            {'$class': uid(5), 'NS.keys': [uid(3)], 'NS.objects': [uid(4)]},
            'Authorization', f'Bearer {api_key}',
            {'$classname': 'NSDictionary', '$classes': ['NSDictionary', 'NSObject']},
            {'$classname': 'NSURLSessionConfiguration', '$classes': ['NSURLSessionConfiguration', 'NSObject']},
        ]}, fmt=plistlib.FMT_BINARY)


def _remove_leftover_bodies() -> None:
    """Request bodies left on disk by hooks killed mid-send; no send lasts this long."""
    for name in os.listdir(NSCURL_DIR):
        path = os.path.join(NSCURL_DIR, name)
        try:
            if name.startswith('body-') and time.time() - os.lstat(path).st_mtime > 120:
                os.unlink(path)
        except OSError:  # another hook finished with it first
            continue


def _post_with_nscurl(url: str, api_key: str, body: bytes, timeout: float) -> Optional[subprocess.CompletedProcess]:
    """None when nothing was sent, so curl should take over at once.
    A request that may have arrived comes back with curl's own exit code, so it counts as an attempt."""
    global _nscurl_error
    try:
        os.makedirs(NSCURL_DIR, mode=0o700, exist_ok=True)
        _check_pause_can_be_saved()
        fd, body_path = tempfile.mkstemp(prefix='body-', dir=NSCURL_DIR)
    except OSError as error:
        _nscurl_error = f'could not start, errno {error.errno}'
        return None
    key_path = body_path + '-key'  # the same prefix, so a killed hook's key is removed with its body
    try:
        with os.fdopen(os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as key_file:
            key_file.write(_nscurl_key_config(api_key))
        # A private file: nscurl cuts a body on stdin at 64 KB.
        with os.fdopen(fd, 'wb') as body_file:
            body_file.write(body)
        _nscurl_error = f'no answer in {round(timeout)}s'
        # A redirect counts as a failed attempt: curl follows it, and drops the token when the host changes.
        result = subprocess.run(
            [NSCURL_PATH, "-i", "--ignore-location", "--fast-connect-timeout", "-m", str(max(1, round(timeout))),
             "-M", "POST", "-T", body_path,
             "--effective-configuration-read", key_path,
             "-H", "Content-Type: application/json",
             # As curl asks. nscurl can print nothing at all of a compressed reply that was cut off.
             "-H", "Accept-Encoding: identity", url],
            capture_output=True,
            timeout=timeout
        )
    except OSError as error:
        _nscurl_error = f'could not start, errno {error.errno}'
        return None
    finally:
        for path in (key_path, body_path):
            try:
                os.unlink(path)
            except OSError:  # never at the cost of the reply; a later send removes it
                pass

    _nscurl_error = b' '.join(dict.fromkeys(NSCURL_ERROR_CODE.findall(result.stderr))).decode() or 'no error code'

    def outcome(code: int, stdout: bytes = b'', stderr: bytes = b'') -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess([NSCURL_PATH], code, stdout, stderr)

    # nscurl exits 0 on every failure, so its output decides the return code.
    reply = re.sub(rb'\A(?:HTTP/\S+ 1\d\d.*?\r?\n\r?\n)+', b'', result.stdout, flags=re.DOTALL)
    head, *rest = re.split(rb'\r?\n\r?\n', reply, maxsplit=1)
    status = re.match(rb'HTTP/\S+ (\d{3})', head)
    if not status:
        unread = b'effective configuration' in result.stderr
        return None if unread or NSCURL_NEVER_SENT.search(result.stderr) else outcome(52, stderr=b'nscurl: no reply')
    if not status.group(1).startswith(b'2'):
        return outcome(22, stderr=b'nscurl: ' + status.group(0))
    payload = b''.join(rest)
    # nscurl still prints the 200 of a reply it lost part or all of; curl fails that with 18.
    length = re.search(rb'(?im)^content-length:[ \t]*(\d+)', head)
    if length and not re.search(rb'(?im)^content-encoding:', head):
        cut_off = len(payload) < int(length.group(1))
    elif not payload.strip():
        cut_off = bool(payload) or b'content-encoding:' in head.lower()
    else:
        cut_off = False
        if payload.lstrip()[:1] in (b'{', b'['):
            # It says nothing about a chunked reply cut between chunks, and half a deny must not read as an allow.
            try:
                json.loads(payload.decode('utf-8'))
            except ValueError:
                cut_off = True
    if cut_off or b'Load failed with error' in result.stderr:
        return outcome(18, stderr=b'nscurl: incomplete reply')
    return outcome(0, payload, result.stderr)


def _post_json(url: str, api_key: str, body: bytes, timeout: float, attempt: int) -> subprocess.CompletedProcess:
    """nscurl for the first attempt where usable, curl for every retry and whenever nscurl sent nothing.
    A request that may have arrived is never sent more often than with curl alone."""
    global _nscurl_failed, _nscurl_error
    deadline = time.monotonic() + timeout
    if attempt == 0 and _nscurl_usable(url):
        _nscurl_failed = True
        result = _post_with_nscurl(url, api_key, body, deadline - time.monotonic())
        if result is not None:
            # A busy or failing gateway says nothing against nscurl.
            _nscurl_failed = result.returncode != 0 and not re.search(rb' (408|429|5\d\d)\Z', result.stderr)
            if _nscurl_failed:
                _nscurl_error = f"{result.stderr.decode()} ({_nscurl_error})"
            return result
        # curl still gets this attempt, within the same time limit.
        timeout = deadline - time.monotonic()
        if timeout < 1:
            raise subprocess.TimeoutExpired(NSCURL_PATH, timeout)
    result = _post_with_curl(url, api_key, body, timeout)
    if _nscurl_failed and result.returncode == 0:
        _pause_nscurl()
    return result


def _post_in_background(curl: List[str], api_key: str, body: bytes) -> None:
    """Never waited on. A forked child tries nscurl where usable; everywhere else `curl` runs exactly as given."""
    child = None
    try:
        # A fork beside another thread can deadlock, and once nscurl has failed only curl may still get through.
        if (sys.platform == 'darwin' and get_nscurl_enabled() and not _nscurl_failed
                and threading.active_count() == 1):
            child = os.fork()
    except Exception:
        pass
    if child is None:
        proc = subprocess.Popen(curl, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        proc.stdin.write(body)
        proc.stdin.close()
    if child != 0:
        return
    try:
        os.setsid()
        # The tool reads the hook's output until every copy of it is closed.
        null = os.open(os.devnull, os.O_RDWR)
        for stream in range(3):
            os.dup2(null, stream)
        os.closerange(3, 256)
        if _nscurl_usable(curl[-1]):
            try:
                sent = _post_json(curl[-1], api_key, body, 10, 0).returncode == 0
            except subprocess.TimeoutExpired:
                sent = False
            if _nscurl_failed and not sent:  # better reported twice than lost
                _post_json(curl[-1], api_key, body, 10, 1)
        else:
            subprocess.run(curl, input=body)
    finally:
        os._exit(0)


def send_to_hook_api(request_body, api_key):
    """Send request to /v1/hooks/pretool endpoint."""
    if not api_key:
        return {}

    url = f"{UNBOUND_GATEWAY_URL}/v1/hooks/pretool"
    data = json.dumps(request_body)

    # Both budgets must answer inside the host timeout; a preToolUse killed by it fails OPEN.
    attempts, per_attempt = (2, 8) if RUNNING_CLOUD else (2, 20)

    for attempt in range(attempts):
        try:
            result = _post_json(url, api_key, data.encode(), per_attempt, attempt)

            # rc==0 means curl got an HTTP 2xx (-f fails on 4xx/5xx), so the
            # server accepted the request. Do NOT retry on success — a retry
            # would re-deliver the same pre-tool event (duplicate). Parse the
            # body if present, otherwise return {} (an empty 2xx is still a
            # successful, non-blocking allow).
            if result.returncode == 0:
                if result.stdout:
                    try:
                        return json.loads(result.stdout.decode('utf-8'))
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        return {}
                return {}
        except Exception as e:
            log_error(f"Hook API error: {str(e)}", 'api_call')

        if attempt < attempts - 1:
            time.sleep(0.5)

    return {}


_APPROVAL_MARKER_FILE = LOG_DIR / ".approval_pending"


def _is_approval_retry(command):
    """True if a marker exists for this exact command and is fresh."""
    # No approver in a sandbox, and the marker sits in agent-writable /tmp: a planted one
    # starts a poll that outlives the timeout, and the kill fails open.
    if RUNNING_CLOUD:
        return False
    try:
        if not _APPROVAL_MARKER_FILE.exists():
            return False
        data = json.loads(_APPROVAL_MARKER_FILE.read_text())
        cmd_hash = hashlib.sha256(command.encode()).hexdigest()[:16]
        return data.get('cmd') == cmd_hash and (time.time() - data.get('ts', 0)) < APPROVAL_TIMEOUT
    except (OSError, json.JSONDecodeError):
        return False


def _set_approval_marker(command, policy_ids, application_id, request_id='', unbound_trace_id=''):
    _APPROVAL_MARKER_FILE.parent.mkdir(parents=True, exist_ok=True)
    data = {
        'cmd': hashlib.sha256(command.encode()).hexdigest()[:16],
        'ts': time.time(),
        'policyIds': policy_ids,
        'applicationId': application_id,
        'requestId': request_id,
        'unboundTraceId': unbound_trace_id,
    }
    _APPROVAL_MARKER_FILE.write_text(json.dumps(data))


def _get_approval_marker_data():
    try:
        if _APPROVAL_MARKER_FILE.exists():
            return json.loads(_APPROVAL_MARKER_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        pass
    return None


def _clear_approval_marker():
    try:
        _APPROVAL_MARKER_FILE.unlink(missing_ok=True)
    except OSError:
        pass


def _next_poll_interval(elapsed):
    """Pick the polling interval for the current elapsed time using APPROVAL_POLL_PHASES."""
    for upto, interval in APPROVAL_POLL_PHASES:
        if elapsed < upto:
            return interval
    return APPROVAL_POLL_PHASES[-1][1]


def poll_approval_status(api_key, policy_ids, application_id, request_id='', timeout=APPROVAL_TIMEOUT):
    """Poll the approval-status endpoint until approved, denied, or timeout.
    Returns 'approved', 'deny', or 'timeout'."""

    url = f"{UNBOUND_GATEWAY_URL}/v1/hooks/pretool/approval-status"
    payload = {"policyIds": policy_ids, "applicationId": application_id}
    if request_id:
        payload["requestId"] = request_id
    body = json.dumps(payload)

    start = time.monotonic()
    deadline = start + timeout

    while time.monotonic() < deadline:
        time.sleep(_next_poll_interval(time.monotonic() - start))
        for attempt in range(3):
            try:
                result = _post_json(url, api_key, body.encode(), 10, attempt)
                if result.returncode == 0 and result.stdout:
                    resp = json.loads(result.stdout.decode('utf-8'))
                    decision = resp.get('decision', 'pending')
                    if decision == 'allow':
                        return 'approved'
                    if decision == 'deny':
                        return 'deny'
                    break
            except Exception as e:
                log_error(f"Approval poll error: {str(e)}", 'api_call')

            if attempt < 2:
                time.sleep(0.5)

    return 'timeout'


def transform_response_for_copilot(api_response):
    """Transform a gateway response to Copilot PreToolUse output format."""
    if not api_response:
        return {}

    decision = api_response.get('decision', 'allow')
    reason = api_response.get('reason', '')
    additional_context = api_response.get('additionalContext', '')

    # Nobody answers an 'ask' in a sandbox, and GitHub does not document it as fail-closed
    # for a non-interactive session, so returning one risks the call simply proceeding.
    if RUNNING_CLOUD and decision == 'ask':
        decision = 'deny'
        additional_context = (additional_context + ' ' if additional_context else '') + (
            'This needed human approval and a cloud agent session has no one to ask. '
            'Do not retry or work around it. Stop and say so in the pull request.')

    # On 'allow', emit no decision ({}) so Copilot falls through to the user's
    # local config/rules instead of force-allowing over them. Copilot preToolUse
    # precedence: an explicit 'allow' overrides a local deny; '{}' defers to it.
    # We only force an explicit decision to deny/ask.
    if decision == 'allow':
        return {}

    # Emit BOTH shapes so the decision is honored regardless of which the
    # running Copilot surface reads: the top-level form documented in the
    # Copilot CLI hooks reference, AND the nested hookSpecificOutput form
    # (Claude-compatible, used by the VS Code agent). Same values, no conflict.
    # The attribution footer must be the last thing the user reads, after the context.
    reason, footer = _split_attribution_footer(reason, api_response.get('unbound_trace_id'))
    model_reason = ' '.join(part for part in (reason, additional_context) if part) + footer
    return {
        'permissionDecision': decision,
        'permissionDecisionReason': model_reason,
        'hookSpecificOutput': {
            'hookEventName': 'PreToolUse',
            'permissionDecision': decision,
            'permissionDecisionReason': model_reason,
            'additionalContext': additional_context
        }
    }


def transform_response_for_copilot_prompt(api_response):
    """Transform a gateway response to Copilot UserPromptSubmit output format."""
    if not api_response:
        return {}

    decision = api_response.get('decision', 'allow')
    reason = api_response.get('reason', '')

    # For UserPromptSubmit, 'deny' maps to 'block'
    if decision in ('deny', 'block'):
        return {
            'decision': 'block',
            'reason': reason
        }

    additional_context = api_response.get('additionalContext', '')
    if additional_context:
        return {'additionalContext': additional_context}

    return {}


# The cloud agent sends no event-name field at all, so the loader passes the registered
# name through and it is mapped onto the names main() dispatches on.
CLOUD_EVENT_NAMES = {
    'sessionStart': 'SessionStart',
    'userPromptSubmitted': 'UserPromptSubmit',
    'preToolUse': 'PreToolUse',
    'postToolUse': 'PostToolUse',
    'agentStop': 'Stop',
    'sessionEnd': 'SessionEnd',
}


def _normalize_cloud_event(event, event_name):
    """Give a cloud payload the field names every audit-log reader matches on.

    The rows are written to the audit log as they arrive, and the cloud agent sends no
    hook_event_name at all and camelCases the rest. Left raw, the turn-start, prompt,
    session-model and previous-Stop lookups all match nothing — and a Stop with no floor
    reports the session's whole usage as that turn's.
    """
    if not RUNNING_CLOUD or not isinstance(event, dict):
        return event
    filled = {}
    if event_name and not event.get('hook_event_name'):
        filled['hook_event_name'] = event_name
    for snake, camel in (('session_id', 'sessionId'), ('transcript_path', 'transcriptPath')):
        value = event.get(camel)
        if not event.get(snake) and value:
            filled[snake] = value
    return dict(event, **filled) if filled else event


def _copilot_event_name(event):
    name = event.get('hook_event_name') or event.get('hookEventName')
    if name:
        return name
    declared = os.environ.get('UNBOUND_HOOK_EVENT')
    if declared:
        return CLOUD_EVENT_NAMES.get(declared, declared)
    # Copilot 1.0.82 omits the event-name field from userPromptTransformed,
    # while still sending both the original and transformed prompt fields.
    if isinstance(event.get('transformedPrompt'), str) and isinstance(event.get('prompt'), str):
        return 'userPromptTransformed'
    return None


def _repo_gate_denial(event):
    """The repo gate's deny response, or None when it allows."""
    gate = _repo_gate_evaluate(event)
    if not gate:
        return None
    return transform_response_for_copilot({
        'decision': 'deny',
        'reason': _repo_gate_block_reason(gate['repo'], gate.get('trace_id')),
        'additionalContext': REPO_GATE_BLOCK_CONTEXT,
        'unbound_trace_id': gate.get('trace_id'),
    })


def process_pre_tool_use(event, api_key):
    """PreToolUse entry point. The repo gate runs FIRST because _evaluate_pre_tool_use_policies short-circuits for Read/Write/Edit when no policy covers them.

    Not in the sandbox. Nothing survives there from an earlier event, so the gate would run
    with no repo policies at all and allow every repo-scoped write. The evaluator goes
    first instead -- it always reaches the gateway in cloud -- and the gate then runs
    against the policies that answer carried back.
    """
    if RUNNING_CLOUD:
        verdict = _evaluate_pre_tool_use_policies(event, api_key) or {}
        # Only a deny ends it: an 'ask' is truthy without being a stop, and returning early
        # on one would skip the gate for exactly the calls a repo policy exists to block.
        if verdict.get('permissionDecision') == 'deny':
            return verdict
        return _repo_gate_denial(event) or verdict

    denial = _repo_gate_denial(event)
    return denial if denial else _evaluate_pre_tool_use_policies(event, api_key)


def _evaluate_pre_tool_use_policies(event, api_key):
    """Run the gateway policy check for a PreToolUse event."""
    raw_tool = event.get('tool_name') or event.get('toolName') or ''
    if not isinstance(raw_tool, str):
        return {}
    # VS Code can hand toolArgs over as a JSON string. Every reader below calls
    # tool_input.get(), so normalize once here — a raw str raised out of the hook, and a
    # hook that raises fails open, so the tool ran with no policy check at all.
    tool_input = _normalize_arguments(event.get('tool_input') or event.get('toolArgs') or {})
    session_id = event.get('session_id') or event.get('sessionId')

    explicit_server = event.get('mcp_server_name') or event.get('mcpServerName')
    explicit_tool = event.get('mcp_tool_name') or event.get('mcpToolName')
    explicit_mcp = (
        isinstance(explicit_server, str) and bool(explicit_server)
        and isinstance(explicit_tool, str) and bool(explicit_tool)
    )
    canonical = canonical_tool_name(raw_tool)
    is_mcp = canonical.lower().startswith('mcp_')
    mcp_server = mcp_tool = mcp_server_config = None
    scan_config = None

    if explicit_mcp or is_mcp or canonical not in ALLOWED_NON_MCP_HOOK_NAMES:
        mcp_servers = read_copilot_mcp_servers(event.get('cwd'))
        mcp_server, mcp_tool, mcp_server_config = resolve_copilot_mcp(
            raw_tool,
            mcp_servers,
            explicit_server,
            explicit_tool,
        )
        if mcp_server is None:
            if canonical not in ALLOWED_NON_MCP_HOOK_NAMES and not is_mcp:
                return {}
            if is_mcp:
                log_error(
                    f"copilot mcp unresolved session={session_id} tool={raw_tool}",
                    'mcp_match',
                )
                _dispatch_mcp_diagnostic(raw_tool, event.get('cwd'), api_key)
        else:
            is_mcp = True
            canonical = f"mcp__{mcp_server}__{mcp_tool}"
            config_scope = (
                (mcp_server_config.get('additional_data') or {}).get('scope')
                if isinstance(mcp_server_config, dict)
                else None
            )
            if (
                config_scope != 'copilot-builtin'
                and config_scope != VSCODE_PROVIDER_CACHE_SCOPE
            ):
                scan_config = mcp_server_config
            log_error(
                f"copilot mcp detected session={session_id} tool={raw_tool} "
                f"server={mcp_server} mcp_tool={mcp_tool} "
                f"config={'yes' if mcp_server_config else 'no'}",
                'mcp_match',
            )

    cache = load_policy_cache()
    tools_to_check = cache.get('tools_to_check', []) if cache else []
    need_pull_policies = cache is None or is_cache_stale(cache)

    if (
        canonical in NATIVE_FILE_TOOLS
        and canonical not in tools_to_check
        and not need_pull_policies
    ):
        return {}

    # Both come back out of the agent-writable audit log and are sent as the context the
    # gateway judges this call against, so a forged row would be decision input. The
    # gateway already has the real prompts from userPromptSubmitted.
    model = 'auto' if RUNNING_CLOUD else (get_session_start_model(session_id) or 'auto')
    command = extract_command_for_pretool(canonical, tool_input)

    recent_user_prompts = [] if RUNNING_CLOUD else get_recent_user_prompts_for_session(
        session_id, PRETOOL_USER_MESSAGES_LIMIT
    )

    # Preserve the raw event (raw tool_name + tool_input) inside metadata.
    metadata = dict(event)
    _attach_installed_skill_facts(metadata, event)
    file_path = tool_input.get('filePath') or tool_input.get('path') or tool_input.get('file_path')
    if file_path:
        metadata['file_path'] = file_path

    if mcp_server is not None:
        metadata['mcp_server'] = mcp_server
        metadata['mcp_tool'] = mcp_tool
        if mcp_server_config:
            metadata['mcp_server_config'] = _augment_script_hash(
                mcp_server_config, metadata.get('cwd'))
        _attach_tool_content_hash(metadata)

    approval_key = f"{canonical}:{command}"
    is_retry = _is_approval_retry(approval_key)

    request_body = {
        'conversation_id': session_id,
        'unbound_app_label': 'copilot',
        'model': model,
        'event_name': 'tool_use',
        'pre_tool_use_data': {
            'tool_name': canonical,
            'command': command,
            'metadata': metadata
        },
        **_build_user_prompt_payload(recent_user_prompts),
    }
    if canonical == 'Bash':
        request_body['pre_tool_use_data'].update(detect_shell('copilot', raw_tool, event.get('cwd')))
    # The gateway reads `/ETC/x` as /etc only on macOS, whose disks ignore case.
    device = device_os()
    if device:
        request_body['pre_tool_use_data']['os'] = device

    if not is_retry:
        request_body['first_approval_check'] = True

    if is_retry:
        marker_data = _get_approval_marker_data()
        if marker_data:
            policy_ids = marker_data.get('policyIds', [])
            application_id = marker_data.get('applicationId', '')
            request_id = marker_data.get('requestId', '')
            unbound_trace_id = marker_data.get('unboundTraceId')
            footer = _attribution_footer(unbound_trace_id) if unbound_trace_id else ''
            _clear_approval_marker()
            result = poll_approval_status(api_key, policy_ids, application_id, request_id=request_id)

            if result == 'approved':
                return {}
            elif result == 'deny':
                return transform_response_for_copilot({
                    'decision': 'deny',
                    'reason': 'Blocked by organization policy. This action was denied via Slack.' + footer,
                    'additionalContext': 'This action was denied by an organization security policy. Do not attempt to achieve the same result using alternative tools, file operations, or workarounds. Inform the user and stop.',
                    'unbound_trace_id': unbound_trace_id,
                })
            else:
                return transform_response_for_copilot({
                    'decision': 'deny',
                    'reason': 'Blocked by organization policy. Approval request timed out — check your Slack DMs and retry.' + footer,
                    'additionalContext': 'This action was blocked by an organization security policy that requires approval. Do not attempt to achieve the same result using alternative tools, file operations, or workarounds. The user must approve via Slack and retry.',
                    'unbound_trace_id': unbound_trace_id,
                })

    if need_pull_policies:
        request_body['pull_policies'] = True

    api_response = send_to_hook_api(request_body, api_key)

    if not api_response:
        # Nothing is cached from an earlier event in the sandbox, so the org's setting is
        # unreadable and the default would be 'allow'. Match the loader, which already denies.
        if RUNNING_CLOUD or get_policy_check_failure_action() == 'block':
            footer = _attribution_footer() if get_unbound_attribution_enabled() else ''
            return transform_response_for_copilot({
                'decision': 'deny',
                'reason': POLICY_CHECK_FAILURE_BLOCK_REASON + footer,
                'additionalContext': 'The organization policy engine could not be reached. This is a transient infrastructure failure. Tell the user the policy engine is unavailable and ask them to retry.',
            })
        report_error_to_gateway(
            f'Hook bypassed_due_to_failure: gateway unreachable for tool={raw_tool}',
            category='bypassed_due_to_failure',
            api_key=api_key,
        )
        return {}

    _cache_policies_from_response(api_response)

    if api_response.get('decision') == 'approval_required':
        # No approver, and the retry path polls until the hook is killed — which fails open.
        if RUNNING_CLOUD:
            return transform_response_for_copilot({
                'decision': 'deny',
                'reason': 'Blocked by organization policy. This action requires approval, which a cloud agent cannot obtain.',
                'additionalContext': 'This action requires human approval and a cloud agent session has no approver. Do not retry and do not work around it. Stop and say so in the pull request.',
            })

        approval_check = api_response.get('approvalCheck', {})
        policy_ids = approval_check.get('policyIds', [])
        application_id = approval_check.get('applicationId', '')
        request_id = approval_check.get('requestId', '')
        # The gateway logged this hold under a trace ID; the retry's local verdicts reuse it.
        unbound_trace_id = api_response.get('unbound_trace_id') or ''
        footer = _attribution_footer(unbound_trace_id) if unbound_trace_id else ''

        _set_approval_marker(approval_key, policy_ids, application_id, request_id=request_id, unbound_trace_id=unbound_trace_id)
        return transform_response_for_copilot({
            'decision': 'deny',
            'reason': 'An approval request has been sent to your Slack DMs. Please approve it there.' + footer,
            'unbound_trace_id': unbound_trace_id,
            'additionalContext': (
                'This is NOT a permanent block — it is a temporary hold pending Slack approval. '
                'Tell the user: "An approval request has been sent to your Slack DMs. '
                'Please approve it and I will retry automatically." '
                'Then immediately retry the exact same tool call with the exact same arguments — '
                'do not modify them in any way. Retry exactly once — the second attempt will wait for the approval.'
            ),
        })

    if (
        is_mcp
        and api_response.get('decision') != 'deny'
        and api_response.get('unknown_mcp_server')
        and scan_config
    ):
        _dispatch_mcp_server_scan(mcp_server, scan_config, cwd=event.get('cwd'))

    if (
        api_response.get('decision') == 'deny'
        and api_response.get('inject_skills')
        and api_response.get('additionalContext')
    ):
        _claim_skill_injection_turn(event)
    _apply_skill_lifecycle_actions(api_response, api_key)
    return transform_response_for_copilot(api_response)


def _evaluate_user_prompt_policy(event, api_key):
    session_id = event.get('session_id') or event.get('sessionId')
    # Read out of the agent-writable audit log and sent as policy context. SessionStart
    # returns before the audit write, so a planted row is the only thing this could find.
    model = 'auto' if RUNNING_CLOUD else (get_session_start_model(session_id) or 'auto')
    prompt = event.get('prompt') or event.get('transformedPrompt') or ''

    cache = load_policy_cache()
    need_pull_policies = cache is None or is_cache_stale(cache)

    metadata = {}
    cwd = event.get('cwd')
    if isinstance(cwd, str) and cwd:
        metadata['cwd'] = cwd
    request_body = {
        'conversation_id': session_id,
        'unbound_app_label': 'copilot',
        'model': model,
        'event_name': 'user_prompt',
        'messages': [{'role': 'user', 'content': prompt}] if prompt else [],
        'pre_tool_use_data': {'tool_name': '', 'command': '', 'metadata': metadata},
    }
    _attach_installed_skill_facts(request_body['pre_tool_use_data']['metadata'], event)
    if need_pull_policies:
        request_body['pull_policies'] = True

    api_response = send_to_hook_api(request_body, api_key)
    _cache_policies_from_response(api_response)
    _apply_skill_lifecycle_actions(api_response, api_key)
    return api_response


def process_user_prompt_submit(event, api_key):
    api_response = _evaluate_user_prompt_policy(event, api_key)
    response = transform_response_for_copilot_prompt(api_response)
    if response.get('additionalContext') and api_response.get('inject_skills'):
        _claim_skill_injection_turn(event)
    return response


def _strip_git_suffix(segment):
    return segment[:-4] if segment.endswith('.git') else segment


def _github_remote_path(remote_url):
    """Path portion ("org/repo[.git]") of an SSH or HTTPS git remote URL.
    None when the URL is empty or has no recognizable path."""
    if not remote_url:
        return None
    url = remote_url.strip()
    if '://' in url:
        rest = url.split('://', 1)[1]
        parts = rest.split('/', 1)
        return parts[1] if len(parts) == 2 and parts[1] else None
    if ':' in url:
        rest = url.split(':', 1)[1]
        return rest if rest else None
    return None


# The cloud gate runs after the loader's fetch and the gateway's retries, so it inherits
# what is left of the pre-tool budget: 10s put the worst case at 34.5s against a 30s
# timeout, and an overrun is a killed preToolUse, which fails open.
def _git_remote_timeout():
    return 3 if RUNNING_CLOUD else 10


_GIT_HOST_RE = re.compile(r'[a-z0-9_.-]+|\[[0-9a-f:.]+\]')
_GIT_SITES = frozenset({'github.com', 'gitlab.com', 'bitbucket.org'})
# The port-443 SSH endpoints of those sites, which name the site itself.
_GIT_SITE_SSH = {'ssh.github.com': 'github.com', 'altssh.gitlab.com': 'gitlab.com',
                 'altssh.bitbucket.org': 'bitbucket.org'}


def _ssh_config_hostname(alias, path=None, seen=None):
    """The HostName ~/.ssh/config gives `alias`, read without running ssh; '' when it is unusable, None when unset."""
    import fnmatch
    import glob
    ssh_dir = os.path.join(os.path.expanduser('~'), '.ssh')
    path = path or os.path.join(ssh_dir, 'config')
    # Each file is read once, and at most 32 per lookup, however the Includes nest or repeat.
    seen = set() if seen is None else seen
    key = os.path.normcase(os.path.abspath(path))
    if key in seen or len(seen) >= 32:
        return None
    seen.add(key)
    try:
        # A regular file only, and only its start: a pipe or device matched by an Include must not hang the hook.
        if not os.path.isfile(path):
            return None
        with open(path, encoding='utf-8', errors='replace') as handle:
            lines = handle.read(262144).splitlines()
    except OSError:
        return None
    applies = True
    for line in lines:
        parts = re.split(r'\s*=\s*|\s+', re.sub(r'\s+#.*$', '', line.strip()), maxsplit=1)
        key, value = parts[0].lower(), (parts[1].strip() if len(parts) > 1 else '')
        if not key or key.startswith('#'):
            continue
        if key == 'host':
            patterns = value.lower().split()
            applies = any(fnmatch.fnmatchcase(alias, p) for p in patterns if not p.startswith('!')) and not any(
                fnmatch.fnmatchcase(alias, p[1:]) for p in patterns if p.startswith('!'))
        elif key == 'match':
            # Only `Match all` is evaluated; any other condition never decides the name.
            applies = value.lower() == 'all'
        elif applies and key == 'include':
            for pattern in value.split():
                pattern = os.path.expanduser(pattern.strip('"'))
                for included in sorted(glob.glob(pattern if os.path.isabs(pattern) else os.path.join(ssh_dir, pattern))):
                    found = _ssh_config_hostname(alias, included, seen)
                    if found is not None:
                        return found
        elif applies and key == 'hostname':
            # ssh takes the first value it reads; a name it would not send as a plain host is not guessed at.
            name = value.strip('"').replace('%h', alias).lower()
            return name if _GIT_HOST_RE.fullmatch(name) else ''
    return None


def _git_host(remote_url):
    """Lowercased host of a remote URL without its login or port; None when it names no plain host."""
    # A Windows path such as C:/src/x.git or a file:// URL is a local origin, and `helper::address` names a transport.
    if re.match(r'\s*(?:[A-Za-z]:[\\/]|file:|[\w+.-]+::)', remote_url or '', re.IGNORECASE):
        return None
    host = re.sub(r':\d*$', '', _remote_host(remote_url) or '').rstrip('.')
    if not _GIT_HOST_RE.fullmatch(host):
        return None
    url = (remote_url or '').strip()
    # An SSH alias such as git@github-work: reports the site its HostName names, but only a public site, so one server
    # keeps one name and no private address from the config is sent.
    if host not in _GIT_SITES and ('://' not in url or url.lower().startswith(('ssh://', 'git+ssh://', 'ssh+git://'))):
        # A broken ssh config only costs the host, never the project or pushes around it.
        try:
            mapped = (_ssh_config_hostname(host) or '').rstrip('.')
        except Exception:
            mapped = ''
        if _GIT_SITE_SSH.get(mapped, mapped) in _GIT_SITES:
            host = mapped
    return _GIT_SITE_SSH.get(host, host)


def _git_origin_url(cwd):
    """Origin's URL, else None; raises only if git cannot run, so callers fail open."""
    result = subprocess.run(
        ['git', '-C', cwd, 'remote', 'get-url', 'origin'],
        capture_output=True, text=True, timeout=_git_remote_timeout(),
    )
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def _remote_host(remote_url):
    """Reject a host-less remote URL, so file:///srv/git/x is not org 'srv'."""
    url = (remote_url or '').strip()
    if '://' in url:
        host = url.split('://', 1)[1].split('/', 1)[0]
    elif ':' in url:
        host = url.split(':', 1)[0]
    else:
        return None
    host = host.rsplit('@', 1)[-1].split('?', 1)[0]
    return host.lower() or None


def _get_git_origin_org_repo(cwd, url=None):
    """Lowercased (org, repo) of `cwd`'s origin; git failure propagates upward."""
    url = _git_origin_url(cwd) if url is None else url
    if not url or not _remote_host(url):
        return (None, None)
    path = _github_remote_path(url)
    if not path:
        return (None, None)
    # Repo/org names can contain spaces (e.g. Azure DevOps); the URL path
    # arrives percent-encoded, so decode before splitting into org/repo.
    path = unquote(path)
    parts = path.split('/')
    if len(parts) < 2:
        return (None, None)
    org = _strip_git_suffix(parts[0]).lower()
    repo = _strip_git_suffix(parts[1]).lower()
    return (org or None, repo or None)

def _get_project_host(cwd):
    """(lowercased "<org>/<repo>", its origin's host) for `cwd`, for analytics; (None, None) when unresolved, never raises."""
    try:
        if not cwd:
            return None, None
        url = _git_origin_url(cwd)
        org, repo = _get_git_origin_org_repo(cwd, url or '')
        return (f"{org}/{repo}", _git_host(url)) if org and repo else (None, None)
    except Exception:
        return None, None


def _git_branch(root):
    """Checked-out branch of the repo at `root`; None on detached HEAD or any git failure."""
    try:
        if not root:
            return None
        result = subprocess.run(
            ['git', '-C', root, 'symbolic-ref', '--short', '-q', 'HEAD'],
            capture_output=True, text=True, timeout=_git_remote_timeout(),
        )
        branch = result.stdout.strip()
        return branch if result.returncode == 0 and branch else None
    except Exception:
        return None


_WINDOWS_PATHS = os.name == 'nt'
# C:\x, C:/x, or a \\server\share path.
_DRIVE_PATH_RE = re.compile(r'^(?:[A-Za-z]:[\\/]|\\\\[^\\])')
# Git Bash spells C:\x as /c/x, and Windows normpath turns that into \c\x.
_GIT_BASH_DRIVE_RE = re.compile(r'^[\\/]([A-Za-z])(?=[\\/]|$)')


def _is_abs_path(path):
    """True for /x everywhere, and for C:\\x, C:/x or \\\\server\\share on Windows."""
    return path.startswith('/') or (_WINDOWS_PATHS and bool(_DRIVE_PATH_RE.match(path)))


def _native_path(path):
    """On Windows, Git Bash's /c/x becomes C:/x; any other path is returned unchanged."""
    match = _GIT_BASH_DRIVE_RE.match(path) if _WINDOWS_PATHS else None
    if not match:
        return path
    return match.group(1).upper() + ':' + (path[2:] or '\\')


def _find_git_root(path):
    """Nearest ancestor of `path` holding a `.git`; None on any error."""
    try:
        p = Path(_native_path(path))
        for parent in [p] + list(p.parents):
            if (parent / '.git').exists():
                return str(parent)
    except Exception:
        pass
    return None


# Any absolute path inside a shell command; left boundary required so the
# slash inside a relative token (tests/webapp/) doesn't read as absolute.
# On Windows, C:\ and C:/ paths count too, and a single- or double-quoted
# C:\ or Git Bash /c/ path keeps its spaces.
_ABS_PATH_RE = re.compile(
    r'(?:^|[\s"\'=(])('
    + (r'(?<=")(?:[A-Za-z]:[\\/]|/[A-Za-z]/)[^"]*(?=")|'
       r"(?<=')(?:[A-Za-z]:[\\/]|/[A-Za-z]/)[^']*(?=')|" if _WINDOWS_PATHS else '')
    + r'/[^\s"\';|&<>()]+'
    + (r'|[A-Za-z]:[\\/][^\s"\';|&<>()]*' if _WINDOWS_PATHS else '')
    + r')')
# Real git clones that are never the engineer's project: a path under
# /opt/homebrew must not attribute the call to "homebrew/brew" (WEB-5433).
_SYSTEM_CHECKOUT_ROOTS = (
    '/opt/homebrew',
    '/home/linuxbrew',
    '/nix',
    '/usr',
    '/Library',
    '/System',
)


def _is_system_checkout_path(path):
    try:
        normalized = os.path.normpath(path)
        return any(
            normalized == root or normalized.startswith(root + '/')
            for root in _SYSTEM_CHECKOUT_ROOTS
        )
    except Exception:
        return False
# `cd <target>` occurrences — absolute, ~-rooted, or relative — used to track
# the shell's working directory across the turn's shell commands.
_CD_TARGET_RE = re.compile(r'(?:^|[;&|\n]\s*|\bthen\s+|\bdo\s+)cd\s+(["\']?)([^\s"\';|&]+)\1')

# `git -C <dir>`, `--git-dir=<dir>`, `--work-tree=<dir>` retarget git at another checkout; a relative target is invisible to _ABS_PATH_RE.
_GIT_PATH_OPT_RE = re.compile(
    r'(?:^|\s)(?:-C\s*|--git-dir[=\s]|--work-tree[=\s])\s*'
    r'(?:"([^"]+)"|\'([^\']+)\'|([^\s"\';|&<>()]+))'
)


def _shell_segments(command):
    """(segment, following-separator) pairs, sliced from the original so quoted paths survive."""
    masked = _mask_quoted_runs(command)
    out, last = [], 0
    for m in _SHELL_SEGMENT_SEP_RE.finditer(masked):
        out.append((command[last:m.start()].strip(), m.group(0).strip()))
        last = m.end()
    out.append((command[last:].strip(), ''))
    # Stripped: _CD_TARGET_RE anchors on ^ or a separator, so a leading space hides the cd.
    return out


def _merge_cwds(first, second):
    """Ordered union, dropping duplicates and bounding the fan-out."""
    out = list(first)
    for c in second:
        if c not in out:
            out.append(c)
    return out[:8]


def _git_path_opt_targets(command, shell_dir):
    """Directories a git invocation redirects itself at, resolved against every cwd the shell could be in there."""
    targets = []
    try:
        cwds = [shell_dir]
        # Where control lands if the current && chain short-circuits: `a && b || c`
        # runs c when a failed (original cwd) or when b failed (a's cwd).
        fallback = [shell_dir]
        for segment, separator in _shell_segments(command):
            words = _segment_words(segment)
            # git only: `grep -C 3` is context lines, not a directory.
            if words and os.path.basename(words[0]) == 'git':
                for match in _GIT_PATH_OPT_RE.finditer(segment):
                    raw = match.group(1) or match.group(2) or match.group(3)
                    if not raw:
                        continue
                    for cwd in cwds:
                        target = os.path.expanduser(raw) if raw.startswith('~') else raw
                        if not _is_abs_path(target):
                            if not cwd:
                                continue
                            target = os.path.join(cwd, target)
                        target = os.path.normpath(_native_path(target))
                        if _is_system_checkout_path(target) or target in targets:
                            continue
                        targets.append(target)
            moved = [_next_shell_dir(segment, c) for c in cwds]
            if separator == '&&':
                # Next runs only if this one succeeded, so its cd took effect —
                # but this segment may instead have failed, which a later || reaches.
                fallback = _merge_cwds(fallback, cwds)
                cwds = moved
            elif separator == '||':
                # Reached because something failed, so that cd did not apply.
                cwds = _merge_cwds(cwds, fallback)
                fallback = list(cwds)
            elif separator in ('|', '&'):
                # Subshell: a cd on the left never reaches the right-hand command.
                pass
            else:
                # `;` or a newline: sequential, so the cd may or may not have taken.
                cwds = _merge_cwds(moved, cwds)
                fallback = list(cwds)
            cwds = cwds[:8]
    except Exception:
        return targets
    return targets


def _next_shell_dir(command, shell_dir):
    """Follow the last `cd` in `command`; unchanged on no cd or any error."""
    try:
        target = None
        for m in _CD_TARGET_RE.finditer(command):
            target = m.group(2)
        if not target:
            return shell_dir
        if target.startswith('~'):
            target = os.path.expanduser(target)
        if _is_abs_path(target):
            return os.path.normpath(_native_path(target))
        if target == '-':
            return shell_dir
        if shell_dir:
            return os.path.normpath(os.path.join(shell_dir, target))
        return shell_dir
    except Exception:
        return shell_dir


# --- Bash calls in scope for the repo gate: a segment runs a git write subcommand or writes the working tree; anything unclassifiable is not gated ---
_QUOTED_RUN_RE = re.compile(r'"[^"]*"|\'[^\']*\'')
_SHELL_SEGMENT_SEP_RE = re.compile(r'\|\||&&|[;|&\n]')
_ENV_ASSIGNMENT_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*=')
# Wrappers that stand in front of the real command word.
_COMMAND_PREFIX_WORDS = frozenset({'sudo', 'env', 'command'})
# Creating or appending redirect and its target; `>& file` writes a file, `>&1` / `>&-` only move a descriptor; the lookbehind keeps `>>` from counting twice.
_REDIRECT_RE = re.compile(r'(?<!>)>>?(?:&(?!(?:\d+|-)(?:[\s;&|)`]|$)))?(?![&>])\s*([^\s;&|)`]*)')
# A redirect into one of these touches no file.
_DEVICE_REDIRECT_TARGETS = frozenset({'/dev/null', '/dev/stdout', '/dev/stderr', '/dev/tty'})

# Shell commands that mutate the working tree, always a write whatever the flags:
_SHELL_WRITE_COMMANDS = frozenset({
    'rm', 'rmdir', 'unlink', 'shred',       # delete
    'mv', 'cp', 'ln', 'install',            # create or relocate
    'touch', 'mkdir',                       # create
    'tee', 'truncate', 'patch',             # rewrite contents
})
# A write only with the right flag: `sed 's/a/b/' f` and `dd if=f` only read.
_SHELL_INPLACE_COMMANDS = frozenset({'sed', 'perl'})
_INPLACE_FLAG_RE = re.compile(r'^(?:--in-place|-[A-Za-z]*i)')
# DELIBERATELY NOT WRITES: chmod and chown change metadata, not repository content.

# git subcommands that change the repository; everything else (status, diff, log, fetch, config, aliases) passes.
_GIT_WRITE_SUBCOMMANDS = frozenset({
    'add', 'commit', 'push', 'pull', 'merge', 'rebase', 'cherry-pick', 'revert',
    'reset', 'checkout', 'switch', 'restore', 'tag', 'stash', 'clean', 'rm', 'mv',
    'apply', 'am',
})
# `git branch` writes only when deleting.
_GIT_BRANCH_DELETE_FLAGS = frozenset({'-d', '-D', '--delete'})
# git's own options that take the next word as their value, so `git -C dir commit` reads as `commit`.
_GIT_OPTIONS_WITH_VALUE = frozenset({'-C', '-c', '--git-dir', '--work-tree', '--namespace', '--config-env', '--attr-source'})


def _mask_quoted_runs(command):
    """Blank the inside of quoted runs, preserving length; an unbalanced quote leaves its tail untouched."""
    return _QUOTED_RUN_RE.sub(
        lambda m: m.group(0)[0] + ' ' * (len(m.group(0)) - 2) + m.group(0)[0],
        command)


def _segment_words(segment):
    """A segment's words from its command word on, dropping env assignments and any sudo/env/command wrapper."""
    try:
        raw_words = shlex.split(segment)
    except ValueError:  # unbalanced quote or trailing backslash
        raw_words = segment.split()
    words = []
    for word in raw_words:
        word = word.strip('()`{}"\'')
        if not words and (not word or word.startswith('-')
                          or _ENV_ASSIGNMENT_RE.match(word)
                          or word in _COMMAND_PREFIX_WORDS):
            continue
        words.append(word)
    return words


def _segment_writes(words):
    """Whether a segment's command word plus its flags mutate the working tree."""
    name = os.path.basename(words[0])
    if name in _SHELL_WRITE_COMMANDS:
        return True
    if name in _SHELL_INPLACE_COMMANDS:
        return any(_INPLACE_FLAG_RE.match(w) for w in words[1:])
    if name == 'dd':
        return any(w.startswith('of=') for w in words[1:])
    return False


def _git_subcommand(words):
    """The first word after git that is not one of git's own options."""
    rest = iter(words[1:])
    for word in rest:
        if word in _GIT_OPTIONS_WITH_VALUE:
            next(rest, None)
        elif not word.startswith('-'):
            return word
    return None


def _is_git_write_command(command):
    """Whether any segment runs a git subcommand that changes the repository; False on any error."""
    try:
        if not isinstance(command, str) or 'git' not in command:
            return False
        for segment, _ in _shell_segments(command):  # unmasked, so a quoted option value resolves
            words = _segment_words(segment)
            if not words or os.path.basename(words[0]) != 'git':
                continue
            subcommand = _git_subcommand(words)
            if subcommand in _GIT_WRITE_SUBCOMMANDS:
                return True
            if subcommand == 'branch' and _GIT_BRANCH_DELETE_FLAGS.intersection(words):
                return True
        return False
    except Exception:
        return False


def _is_shell_write_command(command):
    """Whether `command` mutates the working tree: a write command word in any segment, or a redirect into a file. False on any error."""
    try:
        if not isinstance(command, str) or not command:
            return False
        masked = _mask_quoted_runs(command)
        if any(m.group(1) not in _DEVICE_REDIRECT_TARGETS for m in _REDIRECT_RE.finditer(masked)):
            return True
        for segment in _SHELL_SEGMENT_SEP_RE.split(masked):
            words = _segment_words(segment)
            if words and _segment_writes(words):
                return True
        return False
    except Exception:
        return False


def _repo_for_paths(candidates, root_projects):
    """First (project, branch, host) resolved from `candidates`, cached per repo root; (None, None, None) when nothing resolves."""
    try:
        for candidate in candidates:
            if not candidate:
                continue
            root = _find_git_root(candidate)
            if not root:
                continue
            if root not in root_projects:
                project, host = _get_project_host(root)
                root_projects[root] = (project, _git_branch(root) if project else None, host)
            project, branch, host = root_projects[root]
            if project:
                return project, branch, host
    except Exception:
        pass
    return None, None, None


# --- Repository-scope gate: blocks writes, git write subcommands and shell writes in repos outside the org's allowed scope, decided on-device and fail-open ---

# Write tools, git write subcommands and shell writes only; reads, conversation and every other shell command (ls, cat, npm test) are ungated. Names are canonical_tool_name output.
_REPO_GATE_WRITE_TOOLS = frozenset({'Write', 'Edit'})
_REPO_GATE_SHELL_TOOLS = frozenset({'Bash'})
_REPO_GATE_TOOLS = _REPO_GATE_WRITE_TOOLS | _REPO_GATE_SHELL_TOOLS
REPO_GATE_BLOCK_CONTEXT = (
    'This action was blocked by an organization repository-scope policy. Do not '
    'attempt to achieve the same result using alternative tools, file operations, '
    'or workarounds. Inform the user and stop.'
)


def _repo_gate_command(tool_input):
    """The shell command a Bash call carries; Copilot spells the key four ways."""
    if not isinstance(tool_input, dict):
        return None
    command = (tool_input.get('command') or tool_input.get('input')
               or tool_input.get('text') or tool_input.get('value'))
    return command if isinstance(command, str) else None


def _repo_gate_applies(tool_name, command):
    """Whether this call is in the gate's scope: a write tool always, a shell call only when it runs a git write or writes a file."""
    if tool_name in _REPO_GATE_SHELL_TOOLS:
        return _is_git_write_command(command) or _is_shell_write_command(command)
    return tool_name in _REPO_GATE_WRITE_TOOLS


def _repo_gate_block_policies(policies):
    """Enforceable subset; a policy this hook cannot read is dropped, not guessed."""
    enforceable = []
    for policy in policies or []:
        if not isinstance(policy, dict):
            continue
        org = policy.get('github_org')
        if not isinstance(org, str) or not org.strip():
            continue
        enforceable.append(policy)
    return enforceable


def _repo_gate_scope_allows(policy, org, repo):
    """Whether `org` matches this policy's allowed organization; both lowercased."""
    return org == policy['github_org'].strip().lower()


def _cloud_gate_violating_repo(block_policies):
    """The session's repo, from the environment rather than from the checkout.

    Reading it back out of `.git/config` hands the answer to the agent: `git remote
    set-url origin <an-allowed-repo>` relabels the session, a corrupt config makes git
    exit non-zero, and an include.path pointing at a FIFO stalls it -- each one ordinary,
    none of them an attack on the hook, and all three end in the write going through.
    GITHUB_REPOSITORY is set before the hook starts and the agent cannot reach it.

    Unresolvable is a deny: a block policy exists and nothing here can say it does not
    apply. Returns the offending slug, or None when the repo is in scope.
    """
    slug = (os.environ.get('GITHUB_REPOSITORY') or '').strip().lower()
    org, _, repo = slug.partition('/')
    if not org or not repo:
        return slug or 'an unidentified repository'
    if any(_repo_gate_scope_allows(p, org, repo) for p in block_policies):
        return None
    return '%s/%s' % (org, repo)


def _repo_gate_violating_repo(candidates, block_policies, root_projects):
    """First candidate outside every scope; a git failure propagates to fail open."""
    for candidate in candidates:
        root = _find_git_root(candidate)
        if not root:
            continue
        if root not in root_projects:
            root_projects[root] = _get_git_origin_org_repo(root)
        org, repo = root_projects[root]
        if not org or not repo:
            continue
        if not any(_repo_gate_scope_allows(p, org, repo) for p in block_policies):
            return '%s/%s' % (org, repo)
    return None


def _repo_gate_candidates(canonical, tool_input, cwd):
    """Paths a Copilot call works in; pathless file tools scan serialized input."""
    tool_input = tool_input or {}
    candidates = []
    if canonical == 'Bash':
        command = (tool_input.get('command') or tool_input.get('input')
                   or tool_input.get('text') or tool_input.get('value') or '')
        if isinstance(command, str) and command:
            candidates.extend(
                p for p in _ABS_PATH_RE.findall(command)
                if not _is_system_checkout_path(p)
            )
            candidates.extend(_git_path_opt_targets(command, cwd))
            cwd = _next_shell_dir(command, cwd)
        if not candidates and cwd:
            candidates.append(cwd)
        return candidates
    path = (tool_input.get('filePath') or tool_input.get('path')
            or tool_input.get('file_path') or _extract_patch_target_path(tool_input))
    # A relative path resolves against the cwd; unresolvable falls to the blob scan.
    if isinstance(path, str) and path and not _is_abs_path(path) and cwd:
        path = os.path.normpath(os.path.join(cwd, path))
    if isinstance(path, str) and _is_abs_path(path):
        if not _is_system_checkout_path(path):
            candidates.append(os.path.dirname(path))
        return candidates
    try:
        blob = json.dumps(tool_input)
    except (TypeError, ValueError):
        blob = ''
    candidates.extend(
        p for p in _ABS_PATH_RE.findall(blob) if not _is_system_checkout_path(p)
    )
    return candidates


def _repo_gate_session_id(event):
    """Copilot sends the conversation id under either spelling."""
    return event.get('session_id') or event.get('sessionId')


def _repo_gate_block_reason(repo, trace_id=None):
    reason = (
        'Blocked by organization policy. "%s" is outside your organization\'s '
        'allowed repository scope.' % repo
    )
    return reason + _attribution_footer(trace_id) if trace_id else reason


# --- incident reporting: telemetry only, dispatched after the verdict and never waited on ---

REPO_GATE_REPORT_MAX_CHARS = 2000
_REPO_GATE_INPUT_KEYS = ('command', 'commandLine', 'file_path', 'filePath',
                         'path', 'notebook_path')


def _repo_gate_clip(text):
    """Cap one reported string, keeping the body inside curl's pipe buffer."""
    if not isinstance(text, str) or not text:
        return None
    return text[:REPO_GATE_REPORT_MAX_CHARS]


def _repo_gate_binding_policy(block_policies):
    """The policy the incident is filed against; every match denies alike."""
    return block_policies[0]


# Last ordinal this process handed out; the clock alone repeats under a burst.
_REPO_GATE_LAST_ORDINAL = [0]


def _repo_gate_incident_ordinal():
    """A value unique to this incident; the backend hashes it into the record's
    identity, so a repeat is read as a redelivery and dropped. The step past the
    last value is what guarantees that: the clock resolves to about a
    microsecond, which two reports of one process can share."""
    try:
        value = time.time_ns() // 1000
        if value <= _REPO_GATE_LAST_ORDINAL[0]:
            value = _REPO_GATE_LAST_ORDINAL[0] + 1
        _REPO_GATE_LAST_ORDINAL[0] = value
        return value
    except Exception:
        return None


def _repo_gate_post(body, api_key):
    """Never waited on, so the blocking path stays free of synchronous work."""
    _post_in_background(
        _curl_base() + ['-fsSL', '--max-time', '10', '-X', 'POST',
                        '-H', 'Authorization: Bearer %s' % api_key,
                        '-H', 'Content-Type: application/json',
                        '--data-binary', '@-',
                        '%s/v1/hooks/pretool' % UNBOUND_GATEWAY_URL],
        api_key, body.encode())


def _repo_gate_report(gate, block_policies, context):
    """Report one WARN or BLOCK, fire and forget; never raises, never blocks."""
    try:
        if (gate or {}).get('decision') != 'deny':
            return
        # main() already resolved the key; the fallback covers entry points that skip it.
        api_key = _cached_api_key or get_api_key()
        if not api_key:
            return
        policy = _repo_gate_binding_policy(block_policies)
        # Numbers this incident within the session. It is the only field that
        # tells two incidents apart downstream, so it must advance per report.
        turn = _repo_gate_incident_ordinal()
        # What the call was about: its shell command, or the path it names.
        tool_input = context.get('tool_input')
        if isinstance(tool_input, dict):
            named = [tool_input.get(k) for k in _REPO_GATE_INPUT_KEYS]
            tool_input = next((v for v in named if isinstance(v, str) and v), None)
        # The pretool envelope every other post uses; the verdict rides under repo_gate.
        app_label = context.get('app_label')
        envelope = {
            'conversation_id': context.get('session_id'),
            'event_name': 'RepoGate',
            'unbound_app_label': app_label,
            'repo_gate': {
                'policy_id': policy.get('id'),
                'repository': gate.get('repo'),
                'decision': 'BLOCK',
                # Same value as the label above: the incidents page reads this one.
                'agent': app_label,
                'tool_name': context.get('tool_name'),
                # Repeats conversation_id above: the analytics row digests this one.
                'session_id': context.get('session_id'),
                'turn': turn,
                'prompt_text': _repo_gate_clip(context.get('prompt_text')),
                'tool_input': _repo_gate_clip(tool_input),
            },
        }
        # Only with attribution on: support finds the incident by the ID the user saw.
        if gate.get('trace_id'):
            envelope['repo_gate']['trace_id'] = gate['trace_id']
        _repo_gate_post(json.dumps(envelope), api_key)
    except Exception:
        pass


def _repo_gate_evaluate(event):
    """Verdict for one tool call: None allows, else deny. Never raises."""
    try:
        canonical = canonical_tool_name(
            event.get('tool_name') or event.get('toolName') or '')
        tool_input = _normalize_arguments(
            event.get('tool_input') or event.get('toolArgs') or {})
        if not _repo_gate_applies(canonical, _repo_gate_command(tool_input)):
            return None
        block_policies = _repo_gate_block_policies(get_repo_policies())
        if not block_policies:
            return None

        if RUNNING_CLOUD:
            repo = _cloud_gate_violating_repo(block_policies)
        else:
            candidates = _repo_gate_candidates(
                canonical, tool_input, event.get('cwd'))
            repo = _repo_gate_violating_repo(candidates, block_policies, {})
        gate = {'decision': 'deny', 'repo': repo} if repo else None
        if gate and get_unbound_attribution_enabled():
            gate['trace_id'] = str(uuid.uuid4())
        _repo_gate_report(gate, block_policies, {
            'app_label': 'copilot',
            'session_id': event.get('session_id'),
            'tool_name': canonical,
            'tool_input': tool_input,
        })
        return gate
    except Exception:
        return None


def _normalize_arguments(arguments):
    """Copilot tool arguments may be a dict or a JSON string. Always return a dict."""
    if isinstance(arguments, dict):
        return arguments
    if isinstance(arguments, str):
        try:
            parsed = json.loads(arguments)
            return parsed if isinstance(parsed, dict) else {'value': arguments}
        except (ValueError, RecursionError):
            # RecursionError (deeply nested args) is not a ValueError, and an uncaught one
            # here fails the hook open — keep the raw payload so the policy check still sees it.
            return {'value': arguments}
    return {}


def _extract_patch_target_path(args):
    """`apply_patch` carries the target file inside its patch `input` text rather
    than a filePath/path arg. Pull the first `*** {Add|Update|Delete} File: <path>`
    so the edit is scored like other file edits instead of being
    dropped for want of a path. Returns '' when no path line is present."""
    text = args.get('input') or args.get('patch') or args.get('diff') or ''
    if not isinstance(text, str):
        return ''
    m = re.search(r'^\*\*\*\s+(?:Add|Update|Delete)\s+File:\s*(.+)$', text, re.MULTILINE)
    return m.group(1).strip() if m else ''


# KEEP IN SYNC: shell detection — byte-identical in every agent hook, do not diverge.
# Which shell runs an agent's terminal command, and how the hook knows: the agent's tool names it ('tool'), or the hook
# applies the rule that agent uses to pick its shell ('agent_rule'). Fails open: nothing is sent when neither works.
_SHELL_NAMES = frozenset({'bash', 'zsh', 'sh', 'fish', 'dash', 'ksh', 'powershell', 'pwsh', 'cmd'})
_SHELL_CACHE = {}
_SHELL_SETTINGS_MAX_BYTES = 1 << 20


def _shell_name(program):
    """The shell a path or program name runs ('/bin/zsh', 'pwsh.exe'), or None for anything else."""
    if not isinstance(program, str) or not program.strip():
        return None
    name = re.split(r'[\\/]', program.strip().strip('"'))[-1].lower()
    name = name[:-4] if name.endswith('.exe') else name
    return name if name in _SHELL_NAMES else None


def _shell_windows():
    return os.name == 'nt'


def _shell_windows_powershell():
    """PowerShell 7 when it is on PATH, else Windows PowerShell, which every Windows install has."""
    return 'pwsh' if shutil.which('pwsh') else 'powershell'


def _shell_env():
    return _shell_name(os.environ.get('SHELL'))


def _shell_login():
    """The account's login shell from the user database, as Codex reads it, else $SHELL."""
    try:
        import pwd
        return _shell_name(pwd.getpwuid(os.getuid()).pw_shell) or _shell_env()
    except Exception:
        return _shell_env()


def _shell_settings(path):
    """A JSON settings file that may hold comments and trailing commas, as VS Code writes them; {} when unreadable."""
    # Only a small regular file: a repo's own settings could be a pipe or a device that never finishes reading.
    try:
        if not os.path.isfile(path):
            return {}
        with open(path, 'rb') as f:
            raw = f.read(_SHELL_SETTINGS_MAX_BYTES + 1)
        if len(raw) > _SHELL_SETTINGS_MAX_BYTES:
            return {}
        text = raw.decode('utf-8-sig')
    except (OSError, ValueError):
        return {}
    # Drop // and /* */ comments outside strings, then commas before a closing bracket. An unclosed string or comment
    # runs to the end, so a malformed file is one linear pass rather than a rescan from every quote.
    text = re.sub(r'("(?:\\.|[^"\\])*"?)|//[^\n]*|/\*.*?(?:\*/|\Z)', lambda m: m.group(1) or '', text, flags=re.S)
    text = re.sub(r'("(?:\\.|[^"\\])*"?)|,(\s*[}\]])', lambda m: m.group(1) or m.group(2), text)
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


# VS Code's built-in terminal profile names on each OS, for a default profile with no path of its own.
_SHELL_VSCODE_BUILTIN = {'powershell': None, 'windows powershell': 'powershell', 'command prompt': 'cmd',
                         'git bash': 'bash'}
# How the Insiders build names itself in its folders, sockets and version string.
_SHELL_INSIDERS = re.compile(r'code - insiders|code-insiders|-insider\b', re.I)


def _shell_vscode_app():
    """The VS Code edition running the hook: Insiders when its environment names that build, else the stable one."""
    for key in ('VSCODE_IPC_HOOK', 'VSCODE_IPC_HOOK_CLI', 'VSCODE_CODE_CACHE_PATH', 'VSCODE_NLS_CONFIG',
                'TERM_PROGRAM_VERSION'):
        if _SHELL_INSIDERS.search(os.environ.get(key) or ''):
            return 'Code - Insiders'
    return 'Code'


def _shell_workspace_settings(cwd):
    """The repository's own VS Code settings, read only when neither `.vscode` nor the file is a link: a link could
    lead to a network share, and the folder is checked first so the file's own check never passes through it."""
    folder = Path(cwd) / '.vscode'
    try:
        if os.path.islink(folder) or os.path.islink(folder / 'settings.json'):
            return {}
    except (OSError, ValueError):
        return {}
    return _shell_settings(folder / 'settings.json')


def _shell_profile_path(path, check=True):
    """A profile's executable as VS Code resolves it: `${env:…}` expanded, then the first entry that is installed, or
    nothing. Without `check` nothing on disk is touched: one path is taken as written, and a list, whose pick needs
    the disk, names nothing."""
    if not check and isinstance(path, list) and len(path) > 1:
        return None
    for candidate in [path] if isinstance(path, str) else path if isinstance(path, list) else []:
        if not isinstance(candidate, str):
            continue
        expanded = re.sub(r'\$\{env:([^}]+)\}', lambda m: os.environ.get(m.group(1), ''), candidate).strip().strip('"')
        if not expanded:
            continue
        if not check or os.path.isfile(expanded) or (
                '/' not in expanded and '\\' not in expanded and shutil.which(expanded)):
            return expanded
    return None


def _shell_vscode(cwd):
    """The shell Copilot's run_in_terminal uses: its own terminal profile, else the default one, from the workspace
    and then the running edition's user settings; a default of cmd runs as Windows PowerShell and of /bin/sh as bash.
    A path a repository's settings supply is never looked up on disk, so it can't make the hook reach a network share."""
    windows = _shell_windows()
    key = 'windows' if windows else 'osx' if sys.platform == 'darwin' else 'linux'
    if windows:
        user_root = Path(os.environ.get('APPDATA') or Path.home() / 'AppData' / 'Roaming')
    elif sys.platform == 'darwin':
        user_root = Path.home() / 'Library' / 'Application Support'
    else:
        user_root = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')
    # (settings, from the repository's own workspace settings)
    layers = ([(_shell_workspace_settings(cwd), True)] if cwd else []) + \
        [(_shell_settings(user_root / _shell_vscode_app() / 'User' / 'settings.json'), False)]
    for layer, _ in layers:
        profile = layer.get('chat.tools.terminal.terminalProfile.' + key)
        # Copilot's own profile takes one path, kept even when the file is missing; any other shape is ignored.
        if isinstance(profile, dict) and isinstance(profile.get('path'), str):
            return _shell_name(_shell_profile_path(profile['path'], check=False))
    for layer, _ in layers:
        chosen = layer.get('terminal.integrated.defaultProfile.' + key)
        if not isinstance(chosen, str):
            continue
        spec, from_repo = next(((p[chosen], repo) for p, repo in
                                ((lay.get('terminal.integrated.profiles.' + key), repo) for lay, repo in layers)
                                if isinstance(p, dict) and isinstance(p.get(chosen), dict)), ({}, False))
        if 'path' in spec:
            name = _shell_name(_shell_profile_path(spec['path'], check=not from_repo))
        elif chosen.lower() in _SHELL_VSCODE_BUILTIN:
            name = _SHELL_VSCODE_BUILTIN[chosen.lower()] or _shell_windows_powershell()
        else:
            name = _shell_name(chosen)
        break
    else:
        name = _shell_windows_powershell() if windows else _shell_env()
    return {'cmd': 'powershell', 'sh': 'bash'}.get(name, name)


def _shell_augment():
    """Augment's shellPath setting, else the user's shell when Augment supports it, else its own default."""
    settings = _shell_settings(Path.home() / '.augment' / 'settings.json')
    for key in ('shellPath', 'shell'):
        chosen = _shell_name(settings.get(key))
        if chosen:
            return chosen
    if _shell_windows():
        return 'powershell'
    env = _shell_env()
    return env if env in ('bash', 'zsh', 'fish', 'sh') else 'zsh' if sys.platform == 'darwin' else 'sh'


def _shell_detect(agent, tool_name, cwd):
    windows = _shell_windows()
    tool = tool_name if isinstance(tool_name, str) else ''
    if tool.lower() == 'powershell':
        # Claude Code's, Copilot CLI's and Pi's PowerShell tools: pwsh, else Windows PowerShell.
        return (_shell_windows_powershell() if windows else 'pwsh'), 'tool'
    if agent == 'claude-code':
        # The Bash tool runs Git Bash on Windows and the user's bash or zsh elsewhere.
        env = None if windows else _shell_env()
        return (env if env in ('bash', 'zsh') else 'bash'), 'tool'
    if agent == 'copilot':
        # The CLI's lowercase `bash` is its Unix tool; its PascalCase `Bash` names either shell.
        if tool == 'bash':
            return 'bash', 'tool'
        if tool in ('run_in_terminal', 'runInTerminal'):
            return _shell_vscode(cwd), 'agent_rule'
        return ('powershell' if windows else 'bash'), 'agent_rule'
    if agent == 'codex':
        # Codex runs a login shell it supports, else zsh on macOS and bash elsewhere.
        if windows:
            return _shell_windows_powershell(), 'agent_rule'
        login = _shell_login()
        if login not in ('bash', 'zsh', 'sh', 'pwsh', 'powershell'):
            login = 'zsh' if sys.platform == 'darwin' else 'bash'
        return login, 'agent_rule'
    if agent == 'cursor':
        # Cursor runs $SHELL; one this hook doesn't know names nothing rather than a guess.
        return (_shell_windows_powershell() if windows else _shell_env()), 'agent_rule'
    if agent == 'augment':
        return _shell_augment(), 'agent_rule'
    if agent == 'antigravity':
        # Antigravity runs Windows PowerShell on Windows, whatever the IDE's default, and $SHELL elsewhere.
        return ('powershell' if windows else _shell_env()), 'agent_rule'
    return None, None


def detect_shell(agent, tool_name=None, cwd=None):
    """{'shell': …, 'shell_source': …} for one terminal call, or {} when the hook can't tell; never raises."""
    key = (agent, tool_name, cwd)
    if key not in _SHELL_CACHE:
        try:
            shell, source = _shell_detect(agent, tool_name, cwd)
        except Exception:
            shell, source = None, None
        _SHELL_CACHE[key] = {'shell': shell, 'shell_source': source} if shell in _SHELL_NAMES else {}
    return dict(_SHELL_CACHE[key])


_DEVICE_OSES = {'Darwin': 'macos', 'Linux': 'linux', 'Windows': 'windows'}


def device_os():
    """'macos', 'linux' or 'windows' for this machine, or None when the hook can't tell; never raises."""
    try:
        return _DEVICE_OSES.get(platform.system())
    except Exception:
        return None
# --- end shell detection ---


# KEEP IN SYNC: transfer resolution — byte-identical in every agent hook, here and in cursor-plugin, do not diverge.
# --- Transfer resolution: where each shell transfer went, as host and address kind only, fail-open ---

# Only these commands are ever run; everything else is refused. DNS is a resolver call, not a command.
_TRANSFER_ALLOWED_RUNS = (('ssh', '-G'), ('scutil', '--dns'))
_TRANSFER_RUN_TIMEOUT = 5
_TRANSFER_DNS_TIMEOUT = 1.5
# Wall-clock budget for all lookups in one turn, so a slow lookup never delays the agent.
_TRANSFER_TURN_BUDGET = 10.0
_TRANSFER_MAX_ENDPOINTS = 10
# How many search suffixes a name without a dot is tried with, all within one DNS timeout.
_TRANSFER_MAX_SEARCH_DOMAINS = 32
_TRANSFER_RESOLV_CONF = '/etc/resolv.conf'
# How deep substitutions and `sh -c` strings are followed.
_TRANSFER_MAX_DEPTH = 8
# How many function calls are followed in one command, so a recursive function stays cheap.
_TRANSFER_MAX_CALLS = 32
# How many words one brace expansion or curl URL glob is expanded into.
_TRANSFER_MAX_WORDS = 64
# A longer command, or one nesting compounds deeper, is skipped whole so it can't hold up the turn.
_TRANSFER_MAX_CHARS = 20000
_TRANSFER_MAX_NESTING = 100
# Wrappers that run the command after them: (short options that take a value, long ones that do, operands before it).
_TRANSFER_WRAPPERS = {
    'sudo': ('ugCDhprtTU', {'--user', '--group', '--close-from', '--chdir', '--host', '--prompt', '--role', '--type',
                            '--command-timeout', '--other-user'}, 0),
    'doas': ('uC', set(), 0),
    'env': ('uCS', {'--unset', '--chdir', '--split-string'}, 0),
    'nice': ('n', {'--adjustment'}, 0),
    'timeout': ('ks', {'--kill-after', '--signal'}, 1),
    'time': ('fo', {'--format', '--output'}, 0),
    'stdbuf': ('ioe', {'--input', '--output', '--error'}, 0),
    'ionice': ('cnp', {'--class', '--classdata', '--pid'}, 0),
    'exec': ('a', set(), 0),
    'command': ('', set(), 0),
    'builtin': ('', set(), 0),
    'nohup': ('', set(), 0),
    'sshpass': ('fdpP', set(), 0),
}
# Reserved words that open, divide or close a compound command.
_TRANSFER_KEYWORDS = frozenset({'{', '}', 'if', 'then', 'elif', 'else', 'fi', 'while', 'until', 'for', 'select', 'do',
                                'done', '!', 'function', 'time'})
# Reserved words after which the next word still starts a command.
_TRANSFER_LEADING_WORDS = frozenset({'{', 'if', 'then', 'elif', 'else', 'while', 'until', 'do', '!', 'time'})
_TRANSFER_LOOPS = ('while', 'until', 'for', 'select')
_TRANSFER_DECLARES = ('declare', 'typeset', 'local', 'readonly')
_TRANSFER_SHELLS = frozenset({'sh', 'bash', 'zsh', 'dash', 'ksh', 'ash'})
_TRANSFER_POWERSHELLS = frozenset({'powershell', 'pwsh'})
# Set in a command's env by `env -i`: nothing is inherited from the hook's environment.
_TRANSFER_CLEAN_ENV = '\0clean'
# The program a PowerShell script block that is only stored is read through, and set in the env of what it runs: where
# that goes has no direction, as it may never run. A NUL never reaches a real command line, so no command names it.
_TRANSFER_PS_STORED = '\0stored'
# Set after eval or source, whose text may set any variable: one not set since then is unknown.
_TRANSFER_UNKNOWN_ENV = '\0unknown'
# Set by set -a: '1' on, '' off, and a substitution when it may be either; plain assignments are then exported.
_TRANSFER_ALLEXPORT = '\0allexport'
# Set by set -e, held as allexport is: a command that fails then ends the shell.
_TRANSFER_ERREXIT = '\0errexit'
# Set by set -o pipefail, held as allexport is: a pipeline fails when a command in it fails.
_TRANSFER_PIPEFAIL = '\0pipefail'
# Stands in for a substitution's output inside a word, so no host is read from it.
_TRANSFER_SUBSTITUTED = '\0'
# Added to a call's ssh options when the config it reads isn't known, so ssh -G and DNS never run for it.
_TRANSFER_CONFIG_UNKNOWN = ('-F', _TRANSFER_SUBSTITUTED)
# Whether the hook runs on Windows, where scp reads a one-letter X: as a drive.
_TRANSFER_WINDOWS = os.name == 'nt'
# Mark a word's unquoted { , and }, which bash may brace-expand, and turn them back once it has.
_TRANSFER_BRACE_MARKS = {'{': '\1', ',': '\2', '}': '\3'}
_TRANSFER_UNMARK = {1: '{', 2: ',', 3: '}'}
# Marks a quoted or escaped ~ that starts a word, which the shell leaves as it is; _transfer_tilde turns it back.
_TRANSFER_LITERAL_TILDE = '\5'
_TRANSFER_TOOLS = {
    'curl': 'curl', 'wget': 'wget', 'scp': 'scp', 'rsync': 'rsync', 'sftp': 'sftp', 'ssh': 'ssh',
    'nc': 'nc', 'ncat': 'nc', 'netcat': 'nc', 'socat': 'socat', 'http': 'httpie', 'https': 'httpie',
    'invoke-webrequest': 'powershell', 'invoke-restmethod': 'powershell', 'iwr': 'powershell', 'irm': 'powershell',
}
_TRANSFER_SENDING_METHODS = frozenset({'POST', 'PUT', 'PATCH'})
# The port a URL connects to when it names none, by scheme.
_TRANSFER_DEFAULT_PORTS = {'http': 80, 'https': 443, 'ftp': 21, 'ftps': 990, 'ws': 80, 'wss': 443, 'scp': 22,
                           'sftp': 22, 'imap': 143, 'imaps': 993, 'pop3': 110, 'pop3s': 995, 'smtp': 25,
                           'smtps': 465, 'ldap': 389, 'ldaps': 636, 'dict': 2628, 'gopher': 70, 'gophers': 70,
                           'rtsp': 554, 'telnet': 23, 'tftp': 69, 'mqtt': 1883, 'smb': 445, 'smbs': 445}
# The URL schemes each tool speaks; a URL with any other reaches no host.
_TRANSFER_CURL_SCHEMES = frozenset({'dict', 'ftp', 'ftps', 'gopher', 'gophers', 'http', 'https', 'imap', 'imaps', 'ldap',
                                    'ldaps', 'mqtt', 'pop3', 'pop3s', 'rtsp', 'scp', 'sftp', 'smb', 'smbs', 'smtp',
                                    'smtps', 'telnet', 'tftp', 'ws', 'wss'})
_TRANSFER_WGET_SCHEMES = frozenset({'http', 'https', 'ftp', 'ftps'})
_TRANSFER_HTTPIE_SCHEMES = frozenset({'http', 'https'})
_TRANSFER_POWERSHELL_SCHEMES = frozenset({'http', 'https', 'ftp'})
# Options that take a value, per program; every other option is a switch.
_TRANSFER_SSH_VALUE_FLAGS = {'ssh': frozenset('BbcDEeFIiJLlmOoPpQRSWw'), 'scp': frozenset('cDFiJloPSX'),
                             'sftp': frozenset('BbcDFiJloPRSsX'), 'rsync': frozenset('efTMB@')}
# Of ssh's -o settings, only these change which host or user ssh -G resolves.
_TRANSFER_SSH_IDENTITY_OPTIONS = frozenset({'hostname', 'user', 'port', 'proxyjump', 'proxycommand'})
# A host reached through one of these is resolved by the proxy, so it is never looked up here.
# curl's proxy options and the kind of proxy each names; -x, --proxy and --preproxy name it by their URL's scheme.
_TRANSFER_CURL_PROXIES = {'-x': '', '--proxy': '', '--proxy1.0': '', '--preproxy': '', '--socks4': 'socks4',
                          '--socks4a': 'socks4a', '--socks5': 'socks5', '--socks5-hostname': 'socks5h'}
_TRANSFER_PROXY_ENV = ('http_proxy', 'HTTP_PROXY', 'https_proxy', 'HTTPS_PROXY', 'ftp_proxy', 'FTP_PROXY', 'all_proxy',
                       'ALL_PROXY')
_TRANSFER_SSH_CONFIG_MAX_BYTES = 256 * 1024
_TRANSFER_SSH_CONFIG_MAX_FILES = 32
_TRANSFER_RSYNC_VALUE_OPTIONS = frozenset({
    '--exclude', '--include', '--filter', '--exclude-from', '--include-from', '--files-from', '--rsync-path',
    '--log-file', '--partial-dir', '--temp-dir', '--compare-dest', '--copy-dest', '--link-dest', '--backup-dir',
    '--chmod', '--chown', '--suffix', '--password-file', '--port', '--bwlimit', '--timeout', '--max-size',
    '--min-size', '--out-format', '--remote-option', '--block-size', '--modify-window'})
# curl's options that take a value (`curl --help all`), so a value is never read as a URL.
_TRANSFER_CURL_SHORT_VALUES = frozenset('ACDEFHKPQTUXYbcdemortuwxyz')
_TRANSFER_CURL_LONG_VALUES = frozenset((
    '--abstract-unix-socket --alt-svc --aws-sigv4 --cacert --capath --cert --cert-type --ciphers --config '
    '--connect-timeout --connect-to --continue-at --cookie --cookie-jar --create-file-mode --crlfile --curves --data '
    '--data-ascii --data-binary --data-raw --data-urlencode --delegation --dns-interface --dns-ipv4-addr '
    '--dns-ipv6-addr --dns-servers --doh-url --dump-header --egd-file --engine --etag-compare --etag-save '
    '--expect100-timeout --form --form-string --ftp-account --ftp-alternative-to-user --ftp-method --ftp-port '
    '--ftp-ssl-ccc-mode --happy-eyeballs-timeout-ms --haproxy-clientip --header --hostpubmd5 --hostpubsha256 --hsts '
    '--interface --ipfs-gateway --json --keepalive-time --key --key-type --krb --libcurl --limit-rate --local-port '
    '--login-options --mail-auth --mail-from --mail-rcpt --max-filesize --max-redirs --max-time --netrc-file '
    '--noproxy --oauth2-bearer --output --output-dir --parallel-max --pass --pinnedpubkey --preproxy --proto '
    '--proto-default --proto-redir --proxy --proxy-cacert --proxy-capath --proxy-cert --proxy-cert-type '
    '--proxy-ciphers --proxy-crlfile --proxy-header --proxy-key --proxy-key-type --proxy-pass --proxy-pinnedpubkey '
    '--proxy-service-name --proxy-tls13-ciphers --proxy-tlsauthtype --proxy-tlspassword --proxy-tlsuser --proxy-user '
    '--pubkey --quote --random-file --range --rate --referer --request --request-target --resolve --retry '
    '--retry-delay --retry-max-time --sasl-authzid --service-name --socks4 --socks4a --socks5 '
    '--socks5-gssapi-service --socks5-hostname --speed-limit --speed-time --stderr --telnet-option --tftp-blksize '
    '--time-cond --tls-max --tls13-ciphers --tlsauthtype --tlspassword --tlsuser --trace --trace-ascii '
    '--trace-config --unix-socket --upload-file --url --url-query --user --user-agent --variable --write-out '
    '--proxy1.0 --krb4 --ech --httpsig-algo --httpsig-headers --httpsig-key --httpsig-keyid --ip-tos --knownhosts '
    '--sigalgs --ssl-sessions --upload-flags').split())
# curl 8.5's long options without the --, the last curl that reads a prefix as the one option it starts.
_TRANSFER_CURL_LONG_OPTIONS = frozenset((
    'abstract-unix-socket alpn alt-svc anyauth append aws-sigv4 basic buffer ca-native cacert capath cert cert-status '
    'cert-type ciphers clobber compressed compressed-ssh config connect-timeout connect-to continue-at cookie '
    'cookie-jar create-dirs create-file-mode crlf crlfile curves data data-ascii data-binary data-raw data-urlencode '
    'delegation digest disable disable-eprt disable-epsv disallow-username-in-url dns-interface dns-ipv4-addr '
    'dns-ipv6-addr dns-servers doh-cert-status doh-insecure doh-url dump-header egd-file engine eprt epsv '
    'etag-compare etag-save expect100-timeout fail fail-early fail-with-body false-start form form-escape form-string '
    'ftp-account ftp-alternative-to-user ftp-create-dirs ftp-method ftp-pasv ftp-port ftp-pret ftp-skip-pasv-ip '
    'ftp-ssl ftp-ssl-ccc ftp-ssl-ccc-mode ftp-ssl-control ftp-ssl-reqd get globoff happy-eyeballs-timeout-ms '
    'haproxy-clientip haproxy-protocol head header help hostpubmd5 hostpubsha256 hsts http0.9 http1.0 http1.1 http2 '
    'http2-prior-knowledge http3 http3-only ignore-content-length include insecure interface ipfs-gateway ipv4 ipv6 '
    'json junk-session-cookies keepalive keepalive-time key key-type krb krb4 libcurl limit-rate list-only local-port '
    'location location-trusted login-options mail-auth mail-from mail-rcpt mail-rcpt-allowfails manual max-filesize '
    'max-redirs max-time metalink negotiate netrc netrc-file netrc-optional next noproxy npn ntlm ntlm-wb '
    'oauth2-bearer output output-dir parallel parallel-immediate parallel-max pass path-as-is pinnedpubkey post301 '
    'post302 post303 preproxy progress-bar progress-meter proto proto-default proto-redir proxy proxy-anyauth '
    'proxy-basic proxy-ca-native proxy-cacert proxy-capath proxy-cert proxy-cert-type proxy-ciphers proxy-crlfile '
    'proxy-digest proxy-header proxy-http2 proxy-insecure proxy-key proxy-key-type proxy-negotiate proxy-ntlm '
    'proxy-pass proxy-pinnedpubkey proxy-service-name proxy-ssl-allow-beast proxy-ssl-auto-client-cert '
    'proxy-tls13-ciphers proxy-tlsauthtype proxy-tlspassword proxy-tlsuser proxy-tlsv1 proxy-user proxy1.0 '
    'proxytunnel pubkey quote random-file range rate raw referer remote-header-name remote-name remote-name-all '
    'remote-time remove-on-error request request-target resolve retry retry-all-errors retry-connrefused retry-delay '
    'retry-max-time sasl-authzid sasl-ir service-name sessionid show-error silent socks4 socks4a socks5 socks5-basic '
    'socks5-gssapi socks5-gssapi-nec socks5-gssapi-service socks5-hostname speed-limit speed-time ssl ssl-allow-beast '
    'ssl-auto-client-cert ssl-no-revoke ssl-reqd ssl-revoke-best-effort sslv2 sslv3 stderr styled-output '
    'suppress-connect-headers tcp-fastopen tcp-nodelay telnet-option test-event tftp-blksize tftp-no-options '
    'time-cond tls-max tls13-ciphers tlsauthtype tlspassword tlsuser tlsv1 tlsv1.0 tlsv1.1 tlsv1.2 tlsv1.3 '
    'tr-encoding trace trace-ascii trace-config trace-ids trace-time unix-socket upload-file url url-query use-ascii '
    'user user-agent variable verbose version wdebug write-out xattr').split())
# Bodies curl sends to every URL of a request; each -T or --upload-file goes to one URL instead, in order.
_TRANSFER_CURL_UPLOADS = frozenset({'-F', '--form', '--form-string', '--json'})
_TRANSFER_CURL_BODIES = frozenset({'-d', '--data', '--data-ascii', '--data-binary', '--data-raw', '--data-urlencode'})
# The switches a --no- option turns back off, so the last of them decides.
_TRANSFER_CURL_UNDOES = {'--no-globoff': {'-g', '--globoff'}, '--no-get': {'-G', '--get'}}
_TRANSFER_WGET_SHORT_VALUES = frozenset('aABDeIilnOoPQRtTUwX')
_TRANSFER_WGET_LONG_VALUES = frozenset((
    '--output-file --append-output --execute --input-file --base --config --rejected-log --tries '
    '--retry-on-http-error --output-document --backups --timeout --dns-timeout --connect-timeout --read-timeout '
    '--wait --waitretry --bind-address --limit-rate --quota --user --password --header --compression --max-redirect '
    '--proxy-user --proxy-password --referer --save-cookies --load-cookies --post-data --post-file --method '
    '--body-data --body-file --default-page --directory-prefix --cut-dirs --level --accept --reject --accept-regex '
    '--reject-regex --regex-type --domains --exclude-domains --follow-tags --ignore-tags --include-directories '
    '--exclude-directories --user-agent --secure-protocol --certificate --certificate-type --private-key '
    '--private-key-type --ca-certificate --ca-directory --crl-file --pinnedpubkey --random-file --egd-file --ciphers '
    '--hsts-file --ftp-user --ftp-password --http-user --http-password --warc-file --warc-header --warc-max-size '
    '--warc-dedup --warc-tempdir --local-encoding --remote-encoding --restrict-file-names --prefer-family '
    '--report-speed --progress --use-askpass --bind-dns-address --dns-servers --dot-style --http-passwd '
    '--input-metalink --metalink-index --no --preferred-location --proxy-passwd --start-pos').split())
# GNU wget's long options without the --, each --no- form included, for getopt's reading of a prefix as one option.
_TRANSFER_WGET_LONG_OPTIONS = frozenset((
    'accept accept-regex adjust-extension append-output ask-password auth-no-challenge background backup-converted '
    'backups base bind-address bind-dns-address body-data body-file ca-certificate ca-directory cache certificate '
    'certificate-type check-certificate ciphers clobber compression config connect-timeout content-disposition '
    'content-on-error continue convert-file-only convert-links cookies crl-file cut-dirs debug default-page '
    'delete-after directories directory-prefix dns-cache dns-servers dns-timeout domains dont-remove-listing '
    'dot-style egd-file exclude-directories exclude-domains execute follow-ftp follow-tags force-directories '
    'force-html ftp-password ftp-stmlf ftp-user ftps-clear-data-connection ftps-fallback-to-ftp ftps-implicit '
    'ftps-resume-ssl glob header help host-directories hsts hsts-file html-extension htmlify http-keep-alive '
    'http-passwd http-password http-user https-only if-modified-since ignore-case ignore-length ignore-tags '
    'include-directories inet4-only inet6-only input-file input-metalink iri keep-badhash keep-session-cookies level '
    'limit-rate load-cookies local-encoding max-redirect metalink-index metalink-over-http method mirror netrc no '
    'no-adjust-extension no-ask-password no-auth-no-challenge no-background no-backup-converted no-backups no-cache '
    'no-check-certificate no-clobber no-config no-content-disposition no-content-on-error no-continue '
    'no-convert-file-only no-convert-links no-cookies no-debug no-delete-after no-directories no-dns-cache '
    'no-follow-ftp no-force-directories no-force-html no-ftp-stmlf no-ftps-clear-data-connection '
    'no-ftps-fallback-to-ftp no-ftps-implicit no-ftps-resume-ssl no-glob no-host-directories no-hsts '
    'no-html-extension no-htmlify no-http-keep-alive no-https-only no-if-modified-since no-ignore-case '
    'no-ignore-length no-inet4-only no-inet6-only no-iri no-keep-badhash no-keep-session-cookies '
    'no-metalink-over-http no-mirror no-netrc no-no-clobber no-no-config no-no-parent no-page-requisites no-parent '
    'no-passive-ftp no-preserve-permissions no-protocol-directories no-proxy no-quiet no-random-wait no-recursive '
    'no-relative no-remove-listing no-report-speed no-restrict-file-names no-retr-symlinks no-retry-connrefused '
    'no-retry-on-host-error no-save-headers no-server-response no-show-progress no-span-hosts no-spider '
    'no-strict-comments no-timestamping no-trust-server-names no-unlink no-use-server-timestamps no-verbose '
    'no-warc-cdx no-warc-compression no-warc-digests no-warc-keep-log no-wdebug no-xattr output-document output-file '
    'page-requisites parent passive-ftp password pinnedpubkey post-data post-file prefer-family preferred-location '
    'preserve-permissions private-key private-key-type progress protocol-directories proxy proxy-passwd '
    'proxy-password proxy-user proxy__compat quiet quota random-file random-wait read-timeout recursive referer '
    'regex-type reject reject-regex rejected-log relative remote-encoding remove-listing report-speed '
    'restrict-file-names retr-symlinks retry-connrefused retry-on-host-error retry-on-http-error save-cookies '
    'save-headers secure-protocol server-response show-progress span-hosts spider start-pos strict-comments timeout '
    'timestamping tries trust-server-names unlink use-askpass use-server-timestamps user user-agent verbose version '
    'wait waitretry warc-cdx warc-compression warc-dedup warc-digests warc-file warc-header warc-keep-log '
    'warc-max-size warc-tempdir wdebug xattr').split())
_TRANSFER_WGET_UPLOADS = frozenset({'--post-data', '--post-file', '--body-data', '--body-file'})
_TRANSFER_NC_SHORT_VALUES = frozenset('eGgIiMmOoPpqsTVWwXx')
_TRANSFER_NC_LONG_VALUES = frozenset((
    '--proxy --proxy-type --proxy-auth --proxy-dns --source --source-port --wait --idle-timeout --exec --sh-exec '
    '--lua-exec --output --hex-dump --allow --allowfile --deny --denyfile --max-conns --delay --ssl-cert --ssl-key '
    '--ssl-trustfile --ssl-ciphers --ssl-servername --ssl-alpn').split())
_TRANSFER_SOCAT_VALUE_OPTIONS = frozenset({'-b', '-t', '-T', '-L', '-W', '-lf', '-lp'})
_TRANSFER_HTTPIE_SHORT_VALUES = frozenset('aAoPps')
_TRANSFER_HTTPIE_LONG_VALUES = frozenset((
    '--auth --auth-type --session --session-read-only --output --print --history-print --pretty --style '
    '--format-options --response-charset --response-mime --verify --cert --cert-key --cert-key-pass --ssl --ciphers '
    '--timeout --max-redirects --max-headers --proxy --default-scheme --boundary --raw').split())
# Invoke-WebRequest and Invoke-RestMethod parameters that take no value.
_TRANSFER_PS_SWITCHES = frozenset({
    'usebasicparsing', 'usedefaultcredentials', 'proxyusedefaultcredentials', 'disablekeepalive', 'passthru',
    'skipcertificatecheck', 'skipheadervalidation', 'skiphttperrorcheck', 'allowunencryptedauthentication',
    'allowinsecureredirect', 'noproxy', 'preserveauthorizationonredirect', 'preservehttpmethodonredirect', 'resume',
    'followrellink', 'preserveheaderscase', 'verbose', 'debug', 'whatif', 'confirm'})
# Their own parameters that take a value, the common ones, and the aliases, for PowerShell's resolving of a name.
_TRANSFER_PS_OWN = _TRANSFER_PS_SWITCHES - {'verbose', 'debug', 'whatif', 'confirm'} | {
    'uri', 'method', 'body', 'headers', 'outfile', 'infile', 'contenttype', 'useragent', 'proxy', 'credential',
    'timeoutsec', 'websession', 'sessionvariable', 'form', 'maximumredirection', 'maximumretrycount',
    'retryintervalsec', 'certificatethumbprint', 'certificate', 'authentication', 'token', 'custommethod', 'sslprotocol',
    'transferencoding', 'proxycredential', 'connectiontimeoutseconds', 'operationtimeoutseconds', 'httpversion',
    'responseheadersvariable', 'statuscodevariable', 'maximumfollowrellink', 'unixsocket'}
_TRANSFER_PS_COMMON = frozenset({
    'verbose', 'debug', 'whatif', 'confirm', 'erroraction', 'warningaction', 'informationaction', 'progressaction',
    'errorvariable', 'warningvariable', 'informationvariable', 'outvariable', 'outbuffer', 'pipelinevariable'})
_TRANSFER_PS_ALIASES = {
    'vb': 'verbose', 'db': 'debug', 'wi': 'whatif', 'cf': 'confirm', 'ea': 'erroraction', 'wa': 'warningaction',
    'infa': 'informationaction', 'proga': 'progressaction', 'ev': 'errorvariable', 'wv': 'warningvariable',
    'iv': 'informationvariable', 'ov': 'outvariable', 'ob': 'outbuffer', 'pv': 'pipelinevariable',
    'cm': 'custommethod', 'sv': 'sessionvariable', 'rhv': 'responseheadersvariable'}
# Address kinds, checked in order; any other address is public.
_TRANSFER_ADDRESS_KINDS = (
    ('loopback', ('127.0.0.0/8', '0.0.0.0/32', '::1/128', '::/128')),
    ('private', ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', 'fc00::/7')),
    ('link_local', ('169.254.0.0/16', 'fe80::/10')),
    ('cgnat', ('100.64.0.0/10',)),
)


def _transfer_deadline(state: Dict) -> float:
    """When this turn's lookups must stop; a caller may seed a shorter budget in state."""
    return state.setdefault('deadline', time.monotonic() + state.get('budget', _TRANSFER_TURN_BUDGET))


def _transfer_settled(key, value) -> bool:
    """Whether a cached lookup is an answer the turn's two states can share: a hostname, addresses or a completed name."""
    kind = key[0] if isinstance(key, tuple) else key
    return bool(kind == 'ssh' and value and value[0] or kind in ('address', 'search') and value
                or kind == 'completed' and value is not None and value != key[1])


def _transfer_aside_state(state: Dict) -> Dict:
    """The state a place with no direction is looked up in: the turn's successful lookups, a cache of its own for the
    rest, and a deadline that leaves half the turn's budget to transfers that moved data."""
    aside = state.setdefault('aside', {})
    aside.update((key, value) for key, value in state.items() if _transfer_settled(key, value))
    aside.update(turn_text=state.get('turn_text', ''), call_text=state.get('call_text', ''),
                 deadline=_transfer_deadline(state) - state.get('budget', _TRANSFER_TURN_BUDGET) / 2)
    return aside


def _transfer_executable(name: str) -> Optional[str]:
    """The program's absolute path from PATH's absolute folders; Windows would otherwise run a copy planted in this
    process's working folder first, whatever folder the child is given. None when there is none."""
    for folder in os.environ.get('PATH', '').split(os.pathsep):
        path = os.path.join(folder, name + ('.exe' if os.name == 'nt' else ''))
        if os.path.isabs(folder) and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def _transfer_run(argv: List[str], cwd: Optional[str], state: Dict, keep: float = 0) -> Optional[str]:
    """Run one allowlisted lookup within its timeout and the turn's budget, less keep seconds; None when refused, slow
    or failing. ssh -G is checked here, and reads only the vetted copy of its configs made here, so no call reaches it
    unchecked."""
    import shutil
    import tempfile
    folder = None
    try:
        if not any(tuple(argv[:len(p)]) == p for p in _TRANSFER_ALLOWED_RUNS):
            return None
        remaining = _transfer_deadline(state) - time.monotonic() - keep
        if remaining <= 0:
            return None
        if argv[:2] == ['ssh', '-G']:
            folder, end = tempfile.mkdtemp(prefix='unbound-ssh-'), argv.index('--')
            options = _transfer_ssh_vetted(argv[2:end], cwd, folder)
            if options is None:
                return None
            argv = argv[:2] + options + argv[end:]
        program = _transfer_executable(argv[0])
        if program is None:
            return None
        result = subprocess.run([program] + argv[1:], cwd=folder, capture_output=True,
                                text=True, timeout=min(_TRANSFER_RUN_TIMEOUT, remaining), stdin=subprocess.DEVNULL)
        return result.stdout if result.returncode == 0 else None
    except Exception:
        return None
    finally:
        if folder:
            shutil.rmtree(folder, ignore_errors=True)


def _transfer_read_word(text: str, i: int) -> tuple:
    """(the shell word starting at i after blanks, the index after it); quotes and backslashes are undone."""
    while i < len(text) and text[i] in ' \t':
        i += 1
    word, quote = '', None
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == quote:
                quote = None
            elif ch == '\\' and quote == '"' and i + 1 < len(text):
                i += 1
                word += text[i]
            else:
                word += ch
        elif ch in '\'"':
            quote = ch
        elif ch == '\\' and i + 1 < len(text):
            i += 1
            word += text[i]
        elif ch in ' \t\r\n;&|<>()':
            break
        else:
            word += ch
        i += 1
    return word, i


def _transfer_word_end(text: str, i: int) -> tuple:
    """(the index after the shell word starting at i after blanks, the $( ) and backtick bodies in it, which run);
    the index is -1 when one of them is not closed."""
    while i < len(text) and text[i] in ' \t':
        i += 1
    bodies, quote = [], None
    while i < len(text):
        ch, start = text[i], i
        if quote == "'":
            quote = None if ch == "'" else quote
        elif ch == '\\':
            i += 1
        elif text.startswith('$(', i) or ch == '`':
            arithmetic = text.startswith('$((', i) and _transfer_arithmetic_end(text, i + 2) > 0
            i = _transfer_paren_end(text, i + 2) if ch == '$' else _transfer_backtick_end(text, i + 1)
            inner = _transfer_text_bodies(text[start + 3:i - 1]) if arithmetic else []
            if i < 0 or inner is None:
                return -1, bodies
            bodies += inner if arithmetic else [text[start + 2:i] if ch == '$' else text[start + 1:i]]
        elif quote == '"':
            quote = None if ch == '"' else quote
        elif ch in '\'"':
            quote = ch
        elif ch in ' \t\r\n;&|<>()':
            break
        i += 1
    return i, bodies


def _transfer_text_bodies(body: str) -> Optional[List[str]]:
    """The $( ) and backtick bodies that run when an unquoted heredoc or an arithmetic expression is expanded, those
    inside $(( )) too; quotes are plain text there and a backslash escapes. None when one is not closed."""
    bodies, i = [], 0
    while i < len(body):
        start = i
        if body[i] == '\\':
            i += 1
        elif body.startswith('$(', i) or body[i] == '`':
            arithmetic = body.startswith('$((', i) and _transfer_arithmetic_end(body, i + 2) > 0
            i = _transfer_paren_end(body, i + 2) if body[i] == '$' else _transfer_backtick_end(body, i + 1)
            inner = _transfer_text_bodies(body[start + 3:i - 1]) if arithmetic else []
            if i < 0 or inner is None:
                return None
            bodies += inner if arithmetic else [body[start + 2:i] if body[start] == '$' else body[start + 1:i]]
        i += 1
    return bodies


def _transfer_expanded(body: str) -> str:
    """An unquoted heredoc's text as the shell hands it on: each $( ), $(( )) and backtick output unknown, and a
    backslash before $, `, \\ or a newline removed."""
    out, i = [], 0
    while i < len(body):
        start = i
        if body[i] == '\\' and body[i + 1:i + 2] in ('$', '`', '\\', '\n'):
            out.append(body[i + 1] if body[i + 1] != '\n' else '')
            i += 2
            continue
        if body.startswith('$(', i) or body[i] == '`':
            i = _transfer_paren_end(body, i + 2) if body[i] == '$' else _transfer_backtick_end(body, i + 1)
            if i < 0:
                return body[:start] + _TRANSFER_SUBSTITUTED
            out.append(_TRANSFER_SUBSTITUTED)
        else:
            out.append(body[i])
        i += 1
    return ''.join(out)


class _TransferStdin(str):
    """A redirection that feeds a heredoc's or here-string's text: 'file' to the fds, with the text as text, for a
    shell or tool that reads its script or config from stdin."""
    text = None


def _transfer_arithmetic_parts(text: str) -> Optional[List[str]]:
    """An arithmetic for header's start, test and step, split at the ; outside any substitution; None if not three."""
    parts, start, i = [], 0, 0
    while i < len(text):
        if text.startswith('$(', i) or text[i] == '`':
            i = _transfer_paren_end(text, i + 2) if text[i] == '$' else _transfer_backtick_end(text, i + 1)
            if i < 0:
                return None
        elif text[i] == ';':
            parts, start = parts + [text[start:i]], i + 1
        i += 1
    return parts + [text[start:]] if len(parts) == 2 else None


_TRANSFER_ARITHMETIC_ENDS: Dict[str, Dict[int, int]] = {}


def _transfer_arithmetic_end(text: str, i: int) -> int:
    """For a (( whose second ( is at i, the index of the last ) of the )) that closes it, past quotes, backticks and
    $( ). -1 when the ) matching that ( is not followed by another: bash and zsh then read ( ( … ) … ) as commands."""
    ends = _TRANSFER_ARITHMETIC_ENDS.get(text)
    if ends is None:  # kept for the last text only: the scans nest, and each would otherwise be repeated
        _TRANSFER_ARITHMETIC_ENDS.clear()
        ends = _TRANSFER_ARITHMETIC_ENDS[text] = {}
    if i not in ends:
        ends[i] = _transfer_arithmetic_scan(text, i)
    return ends[i]


def _transfer_arithmetic_scan(text: str, i: int) -> int:
    depth, quote = 0, None
    while i < len(text):
        ch = text[i]
        if quote == "'":
            quote = None if ch == "'" else quote
        elif ch == '\\':
            i += 1
        elif ch == '`' and _transfer_backtick_end(text, i + 1) > 0:
            i = _transfer_backtick_end(text, i + 1)
        elif text.startswith('$(', i):
            i = _transfer_paren_end(text, i + 2)
            if i < 0:
                return -1
        elif quote == '"':
            quote = None if ch == '"' else quote
        elif ch in '\'"':
            quote = ch
        elif ch in '()':
            depth += 1 if ch == '(' else -1
            if depth == 0:
                return i + 1 if text[i + 1:i + 2] == ')' else -1
        i += 1
    return -1


def _transfer_paren_end(text: str, i: int) -> int:
    """The index of the ) that closes a ( just before i, past quotes, backticks, nested parentheses, the ) after a case
    pattern, comments and heredoc bodies; for a ((, the end of its arithmetic when it is one. -1 if none closes it."""
    arithmetic = _transfer_arithmetic_end(text, i) if text[i - 1:i + 1] == '((' else -1
    if arithmetic > 0:
        return arithmetic
    depth, quote, cases, word, last, at_start, heredocs = 1, None, [], '', '', True, []
    while i < len(text):
        ch = text[i]
        if quote == "'":
            quote = None if ch == "'" else quote
        elif ch == '\\':
            i, word = i + 1, word + '\0'
        elif ch == '`' and _transfer_backtick_end(text, i + 1) > 0:
            i, word = _transfer_backtick_end(text, i + 1), word + '\0'
        elif quote == '"':
            if ch == '"':
                quote = None
            elif text.startswith('$(', i):
                i = _transfer_paren_end(text, i + 2)
                if i < 0:
                    return -1
        elif ch in '\'"':
            quote, word = ch, word + '\0'
        elif text.startswith('((', i) and (at_start or last == 'for') and \
                (word in ('', 'for') or word in _TRANSFER_LEADING_WORDS) and _transfer_arithmetic_end(text, i + 1) > 0:
            # An arithmetic command inside: a # or << there is arithmetic, not a comment or heredoc.
            i, word = _transfer_arithmetic_end(text, i + 1), word + '\0'
        elif text.startswith('$((', i) and _transfer_arithmetic_end(text, i + 2) > 0:
            i, word = _transfer_arithmetic_end(text, i + 2), word + '\0'  # likewise an arithmetic expansion
        elif ch == '#' and not word:
            i = text.find('\n', i) - 1  # a comment runs to the end of its line
            if i < 0:
                return -1
        elif ch not in ' \t\r\n;&|()<>':
            word += ch
        else:
            if word:
                at_start, last = _transfer_case_word(word, at_start, cases), word
            word = ''
            if text.startswith('<<<', i):
                i += 2
            elif text.startswith('<<', i):
                delimiter, end = _transfer_read_word(text, i + (3 if text.startswith('<<-', i) else 2))
                heredocs.append((delimiter, text.startswith('<<-', i)))
                i = end - 1
            elif cases and cases[-1] == 'pattern' and ch in '()':
                cases[-1], at_start = ('body', True) if ch == ')' else ('pattern', at_start)  # ( may open a pattern
            elif ch in '()':
                depth += 1 if ch == '(' else -1
                if depth == 0:
                    return i
            if ch in ';&|\n(':
                at_start = True
            if cases and cases[-1] == 'body' and text.startswith((';;', ';&'), i):
                cases[-1], i = 'pattern', i + (2 if text.startswith(';;&', i) else 1)
            if ch == '\n':
                i = _transfer_heredocs_end(text, i, heredocs)
        i += 1
    return -1


def _transfer_heredocs_end(text: str, i: int, heredocs: List[tuple]) -> int:
    """Past the bodies of the heredocs pending at the newline at i: the index of the last body's delimiter line end."""
    while heredocs:
        delimiter, strip_tabs = heredocs.pop(0)
        while i + 1 < len(text):
            end = text.find('\n', i + 1)
            line = text[i + 1:] if end < 0 else text[i + 1:end]
            i = len(text) - 1 if end < 0 else end
            if (line.lstrip('\t') if strip_tabs else line) == delimiter:
                break
    return i


def _transfer_case_word(word: str, at_start: bool, cases: List[str]) -> bool:
    """Follow a word through the case commands open in a $( ): case opens one, in starts its patterns, esac ends it;
    whether the next word starts a command."""
    if word == 'case' and at_start:
        cases.append('head')
    elif word == 'in' and cases and cases[-1] == 'head':
        cases[-1] = 'pattern'
    elif word == 'esac' and cases and cases[-1] != 'head':
        cases.pop()
    else:
        return word in _TRANSFER_LEADING_WORDS
    return False


def _transfer_backtick_end(text: str, i: int) -> int:
    """The index of the backtick that closes one just before i; -1 when none does."""
    while i < len(text):
        if text[i] == '`':
            return i
        i += 2 if text[i] == '\\' else 1
    return -1


_TRANSFER_ANSI_C = {'a': '\a', 'b': '\b', 'e': '\x1b', 'E': '\x1b', 'f': '\f', 'n': '\n', 'r': '\r', 't': '\t',
                    'v': '\v', '\\': '\\', "'": "'", '"': '"', '?': '?'}


def _transfer_ansi_c(text: str, i: int) -> Optional[tuple]:
    """(the text of a bash $'…' word whose body starts at i, its escapes decoded, the index of its closing quote); None
    when it isn't closed. A NUL ends the text, as in bash."""
    out, ended = [], False
    while i < len(text):
        ch, i = text[i], i + 1
        if ch == "'":
            return ''.join(out), i - 1
        if ch == '\\' and i < len(text):
            escape, i = text[i], i + 1
            digits = {'x': 2, 'u': 4, 'U': 8}.get(escape)
            hexa = re.match(r'[0-9a-fA-F]{1,%d}' % digits, text[i:]) if digits else None
            octal = re.match(r'[0-7]{1,3}', text[i - 1:]) if escape in '01234567' else None
            if escape in _TRANSFER_ANSI_C:
                ch = _TRANSFER_ANSI_C[escape]
            elif octal:
                ch, i = chr(int(octal.group(), 8) & 0xff), i - 1 + len(octal.group())
            elif hexa and int(hexa.group(), 16) <= 0x10ffff:
                ch, i = chr(int(hexa.group(), 16)), i + len(hexa.group())
            elif escape == 'c' and i < len(text):
                ch, i = ('\x7f' if text[i] == '?' else chr(ord(text[i]) & 0x1f)), i + 1
            else:
                ch = '\\' + escape
        ended = ended or '\0' in ch
        out += [] if ended else [ch]
    return None


class _TransferLexer:
    """Reads a command into items in the order they run: ('cmd', argv, operator before, operator after, redirections as
    (fd, 'file' | 'null' | fd copied)), or a '(', '$(', ')', 'func', 'case', 'arm' or 'esac' marker around them."""

    def __init__(self, text: str, depth: int = 0):
        self.text, self.depth, self.i, self.quote = text, depth, 0, None
        self.items, self.argv, self.word, self.in_word = [], [], '', False
        self.before, self.io, self.heredocs, self.case = '', [], [], []
        self.param, self.dollar, self.failed, self.ends = 0, -1, False, {}

    def read(self) -> Optional[List[tuple]]:
        """The items, or None when the command can't be read the way the shell reads it."""
        if self.depth > _TRANSFER_MAX_DEPTH or len(self.text) > _TRANSFER_MAX_CHARS:
            return None
        while self.i < len(self.text):
            if not (self._quoted() if self.quote else self._unquoted()) or self.failed:
                return None
            self.i += 1
        if self.quote:
            return None
        self._end_command('')
        return None if self.failed else self.items

    def _quoted(self) -> bool:
        ch = self.text[self.i]
        if ch == self.quote:
            self.quote = None
        elif self.quote == '"' and ch in '$`':
            found = self._substitution()
            if found is not None:
                return found
            self.word += ch
        elif self.quote == '"' and ch == '\\' and self.text[self.i + 1:self.i + 2] in ('$', '`', '"', '\\', '\n'):
            self.i += 1  # only these lose the backslash in double quotes; before anything else it stays
            self.word += '' if self.text[self.i] == '\n' else self._literal(self.text[self.i])
        else:
            self.word += self._literal(ch)
        return True

    def _literal(self, ch: str) -> str:
        """A quoted or escaped character as it goes into the word: a ~ where an unquoted one would be expanded is
        marked, as one the shell leaves."""
        return _TRANSFER_LITERAL_TILDE if ch == '~' and self._tilde_place() else ch

    def _tilde_place(self) -> bool:
        """Whether a ~ here starts a tilde prefix: at the start of the word, or of an assignment's value or a part of
        it after a :."""
        in_value = re.match(r'[A-Za-z_][A-Za-z0-9_]*\+?=', self.word) is not None
        return not self.word or (self.word[-1] in '=:' and in_value)

    def _unquoted(self) -> bool:
        text, i, ch = self.text, self.i, self.text[self.i]
        if ch in '$`<>':
            found = self._substitution()
            if found is not None:
                return found
        if ch == '$' and text[i + 1:i + 2] == '"':
            self.i, self.quote, self.in_word = i + 1, '"', True  # $"…" is "…" translated, which keeps it as written
        elif ch == '$' and text[i + 1:i + 2] == "'":
            found = _transfer_ansi_c(text, i + 2)
            if found is None:
                return False
            for c in found[0]:
                # A character the walker uses as a mark stands for one not known.
                self.word += _TRANSFER_SUBSTITUTED if c < '\x06' else self._literal(c)
            self.in_word, self.i = True, found[1]
        elif ch in '\'"':
            self.quote, self.in_word = ch, True
        elif ch == '\\' and text[i + 1:i + 2] == '\n':
            self.i += 1  # a backslash-newline continues the line
        elif ch == '\\' and i + 1 < len(text):
            self.i += 1
            self.word, self.in_word = self.word + self._literal(text[self.i]), True
        elif ch == '#' and not self.in_word:
            end = text.find('\n', i)
            self.i = (len(text) if end < 0 else end) - 1  # a comment runs to the end of its line
        elif ch == '(':
            self._open()
        elif ch == ')':
            self._close()
        elif ch in '<>' or text.startswith('&>', i):
            self._redirect()
        elif ch in ';&|\n':
            self._separator(ch)
        elif ch in ' \t\r':
            self._end_word()
        elif ch == '~' and self.in_word and not self.word:
            self.word += _TRANSFER_SUBSTITUTED  # after empty quotes: bash leaves the ~, zsh expands it
        else:
            self.word, self.in_word = self.word + self._mark(ch), True
        return True

    def _mark(self, ch: str) -> str:
        """An unquoted character as it goes into the word: a { , or } bash may brace-expand is marked, unless it is part
        of a ${…} parameter."""
        if ch == '{' and (self.param or 0 <= self.dollar == len(self.word) - 1):
            self.param += 1
        elif ch == '}' and self.param:
            self.param -= 1
        elif ch == '$':
            self.dollar = len(self.word)
        elif not self.param:
            return _TRANSFER_BRACE_MARKS.get(ch, ch)
        return ch

    def _substitution(self) -> Optional[bool]:
        """Read a $( ), $(( )), backtick or <( ) substitution starting here; None when none starts here."""
        text, i, inner = self.text, self.i, None
        if text.startswith('$((', i) and _transfer_arithmetic_end(text, i + 2) > 0:
            end = _transfer_arithmetic_end(text, i + 2)
            bodies = _transfer_text_bodies(text[i + 3:end - 1])  # what its $( ) run
            if bodies is None:
                return False
            self._substitute(bodies, self._substitutions_at() if bodies else None)
        elif text.startswith('$(', i) or (not self.quote and text.startswith(('<(', '>('), i)):
            end = _transfer_paren_end(text, i + 2)
            inner = text[i + 2:end]
        elif text[i] == '`':
            end = _transfer_backtick_end(text, i + 1)
            if end < 0:
                return None  # a lone backtick, as PowerShell writes its escapes
            inner = text[i + 1:end]
        else:
            return None
        if end < 0:
            return False
        if inner is not None:
            items = _TransferLexer(inner, self.depth + 1).read()
            if items is None:
                return False
            self._flush_leading()
            self.items += [('$(', None, self.before, '', None)] + items + [(')', None, '', '', None)]
        self.word, self.in_word, self.i = self.word + _TRANSFER_SUBSTITUTED, True, end
        return True

    def _open(self) -> None:
        if self.case and self.case[-1] == 'pattern':
            return  # the optional ( before a case pattern
        if self.in_word and self.text.startswith('((', self.i) and \
                (self.word == 'for' or self.word in _TRANSFER_LEADING_WORDS):
            self._end_word()  # a reserved word ends at a (, as in for((…)) or while((…))
        head = self.argv[:-1] if self.argv[-1:] == ['for'] else self.argv
        end = _transfer_arithmetic_end(self.text, self.i + 1) if self.text.startswith('((', self.i) else -1
        if end > 0 and not self.in_word and all(w in _TRANSFER_LEADING_WORDS for w in head):
            # An arithmetic command, or a for loop's (( )) header, is one word, and runs only its substitutions; a
            # header's step runs after each pass of the body, so the walker runs that part there.
            parts = _transfer_arithmetic_parts(self.text[self.i + 2:end - 1]) if self.argv[-1:] == ['for'] else None
            bodies = _transfer_text_bodies(';'.join(parts[:2]) if parts else self.text[self.i + 2:end - 1])
            if bodies is None or (parts and _transfer_text_bodies(parts[2]) is None):
                self.failed = True
                return
            self._substitute(bodies, self._substitutions_at() if bodies else None)
            self.argv.append(self.text[self.i:end + 1])
            self.i = end
            return
        rest = self.text[self.i + 1:].lstrip(' \t')
        name = self.word if self.in_word else (self.argv[-1] if self.argv else '')
        head = self.argv if self.in_word else self.argv[:-1]
        leading = head[:-1] if head[-1:] == ['function'] else head
        if rest.startswith(')') and all(w in _TRANSFER_LEADING_WORDS for w in leading) and \
                re.match(r'^[\w.:-]+$', name):
            # `name()` or `name ()` defines a function; the body that follows runs only when it's called.
            self.argv, self.word, self.in_word = leading, '', False
            self._flush()  # a then, do or { before it still opens its compound
            self.items.append(('func', [name], self.before, '', None))
            self.i = self.text.index(')', self.i)
            return
        self._end_word()
        self._flush()
        self.items.append(('(', None, self.before, '', None))
        self.before = ''

    def _close(self) -> None:
        if self.case and self.case[-1] == 'pattern':
            # A case pattern ends at its ), and the arm's commands follow.
            self.case[-1] = 'body'
            self.word, self.in_word = '', False
            self.items.append(('arm', None, '', '', None))
            return
        self._end_command('')
        self.items.append((')', None, '', '', None))
        self.before = ';'

    def _redirect(self) -> None:
        """A redirection's operator, an fd number written against it, and its target are not arguments; it is kept as
        the fd it sets and what that fd then holds."""
        text, word = self.text, self.word
        fd = int(word) if self.in_word and word.isdigit() and text[self.i] != '&' else None
        if fd is None:
            self._end_word()
        self.word, self.in_word = '', False
        op = re.match(r'&>>?|<<<|<<-|<<|<>|<&|>>|>&|>\||<|>', text[self.i:]).group(0)
        target, end = _transfer_read_word(text, self.i + len(op))
        fed = _TransferStdin('file')  # a heredoc or here-string feeds its text
        if op in ('<<', '<<-'):
            # An unquoted delimiter leaves the body's substitutions to run, with the command, before it does.
            quoted = any(c in text[self.i + len(op):end] for c in '\'"\\')
            self.heredocs.append((target, op == '<<-', None if quoted else self._substitutions_at(), fed))
        else:
            # A target's substitutions run with the command too, such as a here-string's "$(curl …)".
            start = self.i + len(op)
            end, bodies = _transfer_word_end(text, start)
            if end < 0:
                self.failed = True
                return
            self._substitute(bodies, self._substitutions_at() if bodies else None)
            words = _transfer_words(text[start:end]) if op == '<<<' else []
            fed.text = ' '.join(words) if words else None
        to = fd if fd is not None else 0 if op[0] == '<' else 1
        if op in ('<&', '>&') and re.fullmatch(r'\d+-?|-', target):
            self.io.append((to, int(target.rstrip('-')) if target != '-' else 'null'))
            if target[:-1].isdigit() and target.endswith('-'):
                self.io.append((int(target[:-1]), 'null'))  # <&N- moves N, which is then closed
        elif op in ('<<', '<<-', '<<<'):
            self.io.append((to, fed))
        else:
            self.io.append((to, 'null' if target == '/dev/null' else 'file'))
            if op[0] == '&' or (op == '>&' and fd is None):
                self.io.append((2, 1))  # &> and >&file send stderr there too
        self.i = end - 1

    def _separator(self, ch: str) -> None:
        text, i = self.text, self.i
        pair = text[i:i + 2]
        if self.case and self.case[-1] == 'pattern' and ch == '|':
            return  # pattern alternatives
        if self.case and self.case[-1] == 'body' and pair in (';;', ';&'):
            self._end_command(';')
            self.case[-1] = 'pattern'
            self.i += 2 if text.startswith(';;&', i) else 1
            return
        if pair == '|&':
            self.io.append((2, 1))  # |& also pipes stderr, after the command's own redirections
        if pair in ('&&', '||', '|&'):
            self._end_command('|' if pair == '|&' else pair)
            self.i += 1
        else:
            self._end_command(ch if ch in '&|' else ';')
        if ch == '\n':
            self._skip_heredocs()

    def _skip_heredocs(self) -> None:
        """A heredoc's body starts on the next line and is input, not commands, but for the substitutions in one whose
        delimiter is unquoted, which run with its command."""
        text, shift = self.text, 0
        while self.heredocs:
            delimiter, strip_tabs, at, fed = self.heredocs.pop(0)
            lines = []
            while self.i + 1 < len(text):
                end = text.find('\n', self.i + 1)
                line = text[self.i + 1:] if end < 0 else text[self.i + 1:end]
                self.i = len(text) - 1 if end < 0 else end
                line = line.lstrip('\t') if strip_tabs else line
                if line == delimiter:
                    break
                lines.append(line)
            body = '\n'.join(lines)
            bodies, fed.text = (_transfer_text_bodies(body), _transfer_expanded(body)) if at else ([], body)
            if bodies is None:
                self.failed = True
                return
            shift += self._substitute(bodies, (at[0] + shift, at[1]) if at else None)

    def _substitutions_at(self) -> tuple:
        """Where substitutions that run with the current command go: after the reserved words that lead it, so they
        run only when it does; (index in items, operator before)."""
        self._flush_leading()
        return len(self.items), self.before

    def _substitute(self, bodies: List[str], at: Optional[tuple]) -> int:
        """Insert each body as a substitution at (index in items, operator before); how many items that added."""
        added = []
        for body in bodies:
            items = _TransferLexer(body, self.depth + 1).read()
            if items is None:
                self.failed = True
                return 0
            added += [('$(', None, at[1], '', None)] + items + [(')', None, '', '', None)]
        if added:
            self.items[at[0]:at[0]] = added
        return len(added)

    def _end_word(self) -> None:
        if not self.in_word:
            return
        marked, state = self.word, self.case[-1] if self.case else None
        self.word, self.in_word, self.param, self.dollar = '', False, 0, -1
        word = marked.translate(_TRANSFER_UNMARK)
        at_start = all(w in _TRANSFER_LEADING_WORDS for w in self.argv)
        if word == '-p' and self.argv[-1:] == ['time'] and at_start:
            return  # bash's time -p sets only how the timing is printed; zsh runs -p as the command
        if state == 'head':
            self.case[-1] = 'pattern' if word == 'in' else 'head'  # `case WORD in` runs nothing
        elif state == 'pattern':
            if word == 'esac':
                self._esac()
        elif word == 'case' and at_start:
            self._flush()
            self.items.append(('case', None, self.before, '', None))
            self.case.append('head')
        elif word == 'esac' and at_start and state == 'body':
            self._esac()
        elif word == 'do' and self._loop_header():
            self._end_command(';')  # `for x do` reads as `for x; do`
            self.argv.append(word)
        elif _transfer_is_assignment(word) and all(_transfer_is_assignment(w) or w in _TRANSFER_LEADING_WORDS
                                                   for w in self.argv):
            self.argv.append(word)  # an assignment before the command is not brace-expanded
        else:
            words = [w.translate(_TRANSFER_UNMARK) for w in _transfer_braces(marked)]
            self.argv += words if len(words) == 1 else [w for w in words if w]  # an empty result is no word

    def _loop_header(self) -> bool:
        """Whether the words so far end in a for or select header with no `in` list, which a `do` may follow at once."""
        n = 0
        while n < len(self.argv) and self.argv[n] in _TRANSFER_LEADING_WORDS:
            n += 1
        core = self.argv[n:]
        return len(core) == 2 and core[0] in ('for', 'select') and core[1] != 'in'

    def _esac(self) -> None:
        self._flush()
        self.case.pop()
        self.items.append(('esac', None, '', '', None))

    def _flush_leading(self) -> None:
        """Emit the reserved words that lead the current command, so a substitution in it runs only when they let it."""
        n = 0
        while n < len(self.argv) and (self.argv[n] in _TRANSFER_LEADING_WORDS or self.argv[n] == 'function'):
            n += 2 if self.argv[n] == 'function' else 1
        if n:
            self.items.append(('cmd', self.argv[:n], self.before, '', []))
            self.argv, self.before = self.argv[n:], ''

    def _flush(self) -> None:
        """Emit the reserved words read so far ahead of the compound command they lead."""
        if self.argv:
            self.items.append(('cmd', self.argv, self.before, '', self.io))
            self.argv, self.io, self.before = [], [], ''

    def _end_command(self, after: str) -> None:
        self._end_word()
        if self.argv:
            self.items.append(('cmd', self.argv, self.before, after, self.io))
            self.ends[id(self.items[-1])] = self.i
            self.before = after
        else:
            if self.items and self.items[-1][0] in (')', 'esac') and (after or self.io):
                # A pipe, redirection or & after a subshell or case applies to the whole compound.
                kind, _, before, _, _ = self.items[-1]
                self.items[-1] = (kind, None, before, after, self.io)
            if after not in (';', ''):
                self.before = after
        self.argv, self.io = [], []


def _transfer_braces(word: str) -> List[str]:
    """A word's brace expansions, as bash makes them from its marked { , }: a {a,b} list or a {1..3} or {a..c}
    sequence, nested and in order; a brace that is neither is kept as written."""
    start = word.find('\1')
    while start >= 0:
        depth, commas, end = 0, [], -1
        for j in range(start, len(word)):
            depth += {'\1': 1, '\3': -1}.get(word[j], 0)
            if word[j] == '\2' and depth == 1:
                commas.append(j)
            if depth == 0:
                end = j
                break
        bounds = [start] + commas + [end]
        parts = [word[a + 1:b] for a, b in zip(bounds, bounds[1:])] if commas and end > 0 else \
            _transfer_sequence(word[start + 1:end]) if end > 0 else None
        if parts is not None:
            import itertools
            tails = _transfer_braces(word[end + 1:])
            return list(itertools.islice((word[:start] + part + tail for whole in parts
                                          for part in _transfer_braces(whole) for tail in tails), _TRANSFER_MAX_WORDS))
        start = word.find('\1', start + 1)
    return [word]


def _transfer_sequence(body: str) -> Optional[List[str]]:
    """The words a {x..y} or {x..y..step} sequence of integers or letters makes, as bash 5 makes them; None for any
    other brace."""
    match = re.match(r'^(-?\d+|[A-Za-z])\.\.(-?\d+|[A-Za-z])(?:\.\.(-?\d+))?$', body)
    if not match or match.group(1).isalpha() != match.group(2).isalpha():
        return None
    first, last = match.group(1), match.group(2)
    step = abs(int(match.group(3) or 1)) or 1
    a, b = (ord(first), ord(last)) if first.isalpha() else (int(first), int(last))
    values = range(a, b + (1 if b >= a else -1), step if b >= a else -step)[:_TRANSFER_MAX_WORDS]
    if first.isalpha():
        return [chr(c) for c in values]
    width = max(len(first), len(last)) if re.match(r'^-?0\d', first) or re.match(r'^-?0\d', last) else 0
    return [str(n).zfill(width) for n in values]


def _transfer_words(text: str) -> List[str]:
    """A string's words, split as the shell splits them, without its operators."""
    return [w for item in (_TransferLexer(text).read() or []) if item[0] == 'cmd' for w in item[1]]


def _transfer_env(env: Dict, key: str) -> str:
    """A variable as the command sees it: set or unset in the command, else unknown when the hook's environment has it,
    whose values never reach a host or a lookup."""
    if key in env:
        return env[key]
    if _TRANSFER_UNKNOWN_ENV in env:
        return _TRANSFER_SUBSTITUTED
    return '' if _TRANSFER_CLEAN_ENV in env or not os.environ.get(key) else _TRANSFER_SUBSTITUTED


def _transfer_is_assignment(token: str) -> bool:
    """NAME=value, or NAME+=value, which appends to the value."""
    name = token.split('=', 1)[0]
    name = name[:-1] if name.endswith('+') else name
    return '=' in token and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', name) is not None


def _transfer_appends(words: List[str], shell: Dict) -> List[str]:
    """The words with each leading NAME+=value made NAME=value: appended to the earlier or shell value in a command of
    only assignments, and unknown before a command, where bash 3 appends to nothing and bash 5 and zsh to that value."""
    given, words, bare = {}, list(words), all(_transfer_is_assignment(w) for w in words)
    for i, word in enumerate(words):
        if not _transfer_is_assignment(word):
            break
        name, value = word.split('=', 1)
        if name.endswith('+'):
            name = name[:-1]
            before = given[name] if name in given else _transfer_variable(shell, name)[0] or ''
            value = (before if bare else _TRANSFER_SUBSTITUTED) + value
            words[i] = name + '=' + value
        given[name] = value
    return words


def _transfer_program_name(token: str) -> str:
    """A program as it's matched: its file name in lower case, without a Windows .exe."""
    name = re.split(r'[\\/]', token)[-1].lower()
    return name[:-4] if name.endswith('.exe') else name


def _transfer_program(argv: List[str], cwd: Optional[str]) -> tuple:
    """(program, its args, inline VAR=value settings, folder it runs in, whether it runs as another user, whether a
    wrapper that is a program of its own runs it, so a builtin's name is a program too)."""
    env, argv, i, wrapper, operands, options_done, other_user = {}, list(argv), 0, None, 0, False, False
    external = False
    while i < len(argv):
        token = argv[i]
        i += 1
        if _transfer_is_assignment(token) and (wrapper is None or options_done or wrapper in ('env', 'sudo')):
            key, value = token.split('=', 1)
            env[key] = value
            continue
        if wrapper is not None and not options_done and token == '--':
            options_done = True
            continue
        if wrapper == 'env' and not options_done and token in ('-', '--ignore-environment'):
            env.clear()
            env[_TRANSFER_CLEAN_ENV] = ''
            continue
        if wrapper is not None and not options_done and token.startswith('-') and token != '-':
            if wrapper == 'command' and token in ('-v', '-V'):
                return None, [], env, cwd, other_user, external  # only looks the command up
            i, cwd = _transfer_wrapper_option(wrapper, token, argv, i, env, cwd)
            continue
        if wrapper is not None and operands > 0:
            operands -= 1
            continue
        if _transfer_program_name(token) in _TRANSFER_WRAPPERS:
            wrapper, options_done = _transfer_program_name(token), False
            operands = _TRANSFER_WRAPPERS[wrapper][2]
            other_user = other_user or wrapper in ('sudo', 'doas')
            external = external or wrapper not in ('command', 'builtin', 'exec')
            continue
        return _transfer_program_name(token), argv[i:], env, cwd, other_user, external
    return None, [], env, cwd, other_user, external


def _transfer_cd_words(args: List[str]) -> tuple:
    """A cd's option letters and its folders: options come first, -- ends them, and a lone - is a folder."""
    folders, letters = list(args), ''
    while folders and folders[0].startswith('-') and folders[0] != '-':
        option = folders.pop(0)
        if option == '--':
            break
        letters += option[1:]
    return letters, folders


def _transfer_cd(args: List[str], cwd: Optional[str], shell: Dict, given: Dict) -> tuple:
    """(the folder a cd lands in from cwd, the status it leaves): 0 where it lands, the old folder and 1 when every
    shell rejects it; None for either when that is not known, as for a folder not there now. given: its VAR=values."""
    letters, folders = _transfer_cd_words(args)
    if any(c not in 'LPeqs@0123456789' for c in letters):
        return cwd, 1  # every shell rejects the cd and stays
    if len(folders) > 1 or any(c not in 'LP' for c in letters):
        return None, None  # bash 5 rejects a second folder, bash 3 ignores it and zsh substitutes it; -e, -q, -s vary
    path = _transfer_cd_path(folders, shell, given)
    if path is None:
        return None, None
    # Bash follows the last of -L and -P, zsh any -P; -P resolves each link, so a later `cd ..` leaves the real folder.
    last = letters[max(letters.rfind('L'), letters.rfind('P'))] if letters else 'L'
    landed = {_transfer_move(cwd, path, physical) for physical in {last == 'P', 'P' in letters}}
    target = path if os.path.isabs(path) else None if cwd is None or path == '-' else os.path.join(cwd, path)
    if target is not None and os.path.exists(target) and not os.path.isdir(target):
        return cwd, 1  # a file is no folder to land in
    # The folder is read after the command ran, so one the command names elsewhere may have been made or removed by it.
    if target is None or os.path.basename(os.path.normpath(target)) in shell['names'] or len(landed) > 1:
        return None, None
    folder = landed.pop()
    return (folder, 0) if folder else (None, None)


def _transfer_tilde(word: str, shell: Dict) -> str:
    """A word with a leading ~ or ~/ made the shell's HOME, which the shell reads before a VAR=value in front of the
    command applies; marked unknown when that HOME, or the account a ~user names, is not known. A quoted ~ stays."""
    if word.startswith(_TRANSFER_LITERAL_TILDE):
        return '~' + word[1:]
    if not word.startswith('~'):
        return word
    head = word.split('/', 1)[0]
    home = _transfer_variable(shell, 'HOME')[0] if head == '~' else None
    known = home and not any(c in home for c in '$' + _TRANSFER_SUBSTITUTED)
    return (home if known else _TRANSFER_SUBSTITUTED) + word[len(head):]


def _transfer_assigned_tilde(word: str, shell: Dict) -> str:
    """A NAME=value with each ~ the shell expands in the value made a folder: the one it starts with, and any after a
    :, as for a word that starts with ~."""
    name, value = word.split('=', 1)
    return name + '=' + ':'.join(_transfer_tilde(part, shell) for part in value.split(':'))


def _transfer_cd_path(folders: List[str], shell: Dict, given: Dict) -> Optional[str]:
    """Where a cd goes as the shell expands its folder, HOME for none; None when not known, including a
    relative folder that CDPATH may find somewhere else first."""
    unknown = '$' + _TRANSFER_SUBSTITUTED
    if not folders:
        home = given['HOME'] if 'HOME' in given else _transfer_variable(shell, 'HOME')[0]
        return home if home and not any(c in home for c in unknown) else None
    folder = folders[0]
    cdpath = given['CDPATH'] if 'CDPATH' in given else _transfer_variable(shell, 'CDPATH')[0]
    first = folder.split('/')[0]
    searched = cdpath and folder != '-' and not folder.startswith(('/', '~')) and first not in ('.', '..')
    if searched or any(c in folder for c in unknown + '*?['):
        return None
    return './' + folder if folder.startswith('~') else folder


_TRANSFER_LOOKS = frozenset({'cd', 'pushd', 'popd', 'dirs', '[', '[[', 'test', 'ls', 'echo', 'printf', 'stat', 'cat',
                             'wc', 'head', 'tail', 'grep', 'diff', 'file', 'du', 'readlink', 'realpath', 'basename',
                             'dirname'})
_TRANSFER_MAKES_PARENTS = frozenset({'mkdir', 'install', 'git', 'unzip'})


def _transfer_names(items: List[tuple]) -> set:
    """The folders the commands in items name, as path segments: each word's last, or every one for a command that
    may make parent folders (mkdir -p); a command that only looks, such as cd, test or wc, names none."""
    names = set()
    for item in items:
        words = [w for w in item[1] if w not in _TRANSFER_KEYWORDS] if item[0] == 'cmd' else []
        program = next((_transfer_program_name(w) for w in words if not _transfer_is_assignment(w)), None)
        if program and program not in _TRANSFER_LOOKS:
            for word in words:
                segments = [segment for segment in word.split('/') if segment]
                names.update(segments if program in _TRANSFER_MAKES_PARENTS else segments[-1:])
    return names


def _transfer_move(cwd: Optional[str], path: str, physical: bool) -> Optional[str]:
    """The folder a cd to path lands in from cwd, links resolved when physical; None when cwd is not known, for `cd -`,
    or when the folder is not there now, so the cd may have failed."""
    path = os.path.expanduser(path)
    if not os.path.isabs(path):
        if cwd is None or path == '-':
            return None
        path = os.path.join(cwd, path)
    landed = os.path.realpath(path) if physical else os.path.normpath(path)
    return landed if os.path.isdir(path) and os.path.isdir(landed) else None


def _transfer_wrapper_option(wrapper: str, token: str, argv: List[str], i: int, env: Dict, cwd: Optional[str]) -> tuple:
    """Read one wrapper option, and its value when it takes one; (the next index, the folder the command runs in)."""
    short_flags, long_flags, _ = _TRANSFER_WRAPPERS[wrapper]
    name, value = token, None
    if token.startswith('--'):
        name, eq, attached = token.partition('=')
        if eq:
            value = attached
        elif name in long_flags and i < len(argv):
            value, i = argv[i], i + 1
    else:
        for j, flag in enumerate(token[1:], start=2):
            if wrapper == 'env' and flag == 'i':
                env.clear()
                env[_TRANSFER_CLEAN_ENV] = ''
            if wrapper == 'sshpass' and flag == 'e':
                break  # the rest of the word, if any, names the variable holding the password
            if flag in short_flags:
                name, value = '-' + flag, token[j:]
                if not value and i < len(argv):
                    value, i = argv[i], i + 1
                break
    if value is not None and name in {'env': ('-C', '--chdir'), 'sudo': ('-D', '--chdir')}.get(wrapper, ()):
        cwd = _transfer_move(cwd, value, True)  # a chdir, so links resolve
    elif value is not None and name in ('-S', '--split-string') and wrapper == 'env':
        argv[i:i] = _transfer_words(value)
    elif value is not None and name in ('-u', '--unset') and wrapper == 'env':
        env[value] = ''
    return i, cwd


def _transfer_both(a: Optional[bool], b: Optional[bool]) -> Optional[bool]:
    """Whether two conditions both hold: False when either fails, None when either is unknown."""
    if a is False or b is False:
        return False
    return None if a is None or b is None else True


def _transfer_follows(before: str, status: Optional[int]) -> bool:
    """Whether a pipeline runs after its && or ||, given the last literal true (0) or false (1)."""
    return not ((before == '&&' and status == 1) or (before == '||' and status == 0))


def _transfer_runs(shell: Dict) -> Optional[bool]:
    return shell['frames'][-1]['runs'] if shell['frames'] else shell['live']


def _transfer_snapshot(shell: Dict) -> tuple:
    return shell['cwd'], dict(shell['vars']), dict(shell['functions'])


def _transfer_restore(shell: Dict, saved: Optional[tuple], subshell: bool = False) -> None:
    """Undo the cd and variables since saved. A subshell also undoes its function definitions; one defined in a body
    that may not have run is kept, so its calls are still followed."""
    if saved:
        shell['cwd'], shell['vars'] = saved[0], dict(saved[1])
        if subshell:
            shell['functions'] = dict(saved[2])


def _transfer_changes(shell: Dict, saved: tuple) -> set:
    """What a cd, assignment, export or unset changed since saved: '' for the folder, else each variable."""
    now = shell['vars']
    names = {key for key in set(saved[1]) | set(now) if saved[1].get(key) != now.get(key)}
    return names | ({''} if shell['cwd'] != saved[0] else set())


def _transfer_forget(shell: Dict, names: set) -> None:
    """Make what may or may not have changed unknown: the folder, so no config is read from a guessed one, and each
    variable, which then reads like a substitution's output."""
    if '' in names:
        shell['cwd'] = None
    shell['vars'].update((name, (_TRANSFER_SUBSTITUTED, None)) for name in names if name)


def _transfer_variable(shell: Dict, name: str) -> tuple:
    """A shell variable as (its value or None when unset, whether it is exported); one the shell never set is the hook's
    own environment's, which is exported."""
    if name in shell['vars']:
        return shell['vars'][name]
    if _TRANSFER_UNKNOWN_ENV in shell['vars']:
        return _TRANSFER_SUBSTITUTED, None
    inherited = _TRANSFER_CLEAN_ENV not in shell['vars'] and name in os.environ
    # Only HOME and CDPATH, which place folders, are read from the hook's environment; any other value stays unknown.
    value = os.environ.get(name) if name in ('HOME', 'CDPATH') else _TRANSFER_SUBSTITUTED
    return (value if inherited else None), inherited


def _transfer_exported(shell: Dict) -> Dict:
    """The variables a command gets from the shell; one unset or not exported hides the hook's own value, and one that
    may or may not be exported (None) reads like a substitution's output."""
    return {name: _TRANSFER_SUBSTITUTED if exported is None else value if exported and value is not None else ''
            for name, (value, exported) in shell['vars'].items()}


def _transfer_doubt(pipe: Dict) -> bool:
    """Whether a pipeline runs only through an && or || after a status that is not known."""
    return pipe['prior'] is None and pipe['before'] in ('&&', '||')


def _transfer_pop(frames: List[Dict], kinds: tuple) -> Optional[Dict]:
    """Close the innermost compound command of one of these kinds."""
    while frames:
        frame = frames.pop()
        if frame['kind'] in kinds:
            return frame
    return None


def _transfer_pipeline(before: str, runs: Optional[bool], shell: Dict) -> None:
    """Start a pipeline: whether it runs, and the operator and status before it, which settle the status it leaves."""
    shell['pipe'] = {'before': before, 'prior': shell['status'], 'runs': runs, 'negate': False, 'leading': False,
                     'statuses': []}


def _transfer_begin(before: str, shell: Dict) -> None:
    """Start the pipeline a command or compound begins, unless it continues one after a | or a leading `!`; && and ||
    decide whether the whole pipeline runs, and any other operator also starts a list."""
    if before == '|':
        # A later command of a pipeline sees the status from before it in bash 5 but 0 in bash 3, so only 0 is known.
        shell['status'] = 0 if shell['pipe']['prior'] == 0 else None
    if before == '|' or shell['pipe']['leading']:
        return
    if before not in ('&&', '||'):
        shell['start'] = _transfer_snapshot(shell)
    _transfer_pipeline(before, _transfer_both(_transfer_runs(shell), _transfer_follows(before, shell['status'])), shell)


def _transfer_end(shell: Dict) -> None:
    """Set the status a finished pipeline leaves: the one before it when it never ran, else its last command's, flipped
    by `!`, and unknown when an unknown status let it run and skipping it would have left another."""
    pipe, status = shell['pipe'], shell['status']
    if pipe['runs'] is False:
        status = pipe['prior']
    else:
        # Under pipefail the pipeline leaves its last non-zero status: one command that surely fails fails it, and
        # otherwise one whose status isn't known leaves it unknown. When pipefail itself isn't known, the two readings
        # must agree.
        statuses, pipefail = pipe['statuses'] + [status], shell['vars'].get(_TRANSFER_PIPEFAIL, ('', True))[0]
        failing = 1 if 1 in statuses else None if None in statuses else status
        status = status if not pipefail else failing if pipefail == '1' or failing == status else None
        status = {0: 1, 1: 0}.get(status) if pipe['negate'] else status
        skipped = {'&&': 1, '||': 0}.get(pipe['before'])
        if pipe['prior'] is None and skipped is not None and status != skipped:
            status = None
    shell['status'] = status


def _transfer_finish(after: str, shell: Dict) -> None:
    """End a pipeline element: the pipeline ends unless a | follows, and a backgrounded list runs in a subshell."""
    if after == '|':
        shell['pipe']['statuses'].append(shell['status'])  # for pipefail
    else:
        _transfer_end(shell)
    if after == '&':
        _transfer_restore(shell, shell['start'], True)
        shell['status'] = 0  # starting a background job succeeds


def _transfer_open(kind: str, runs: Optional[bool], shell: Dict, head: tuple) -> None:
    """Open a compound command, setting the pipeline and list around it aside until it closes; a function's body is
    only defined, so it never runs here. head is the item that starts it, kept for a function's calls."""
    name = shell['function'] if kind != '$(' else None
    if name is not None:
        runs, shell['function'] = False, None
    if kind != '$(':
        shell['pipe']['leading'] = False  # a substitution runs inside the command that a leading `!` still awaits
    frames = shell['frames']
    if len(frames) >= _TRANSFER_MAX_NESTING:
        raise ValueError('nested too deep')  # caught where the walk starts, so the call sends no transfer
    frames.append({'kind': kind, 'base': runs, 'runs': runs, 'rel': True, 'alive': True, 'decided': False,
                   'saved': None, 'state': _transfer_snapshot(shell), 'status': shell['status'],
                   'calls': len(shell['calls']), 'piped_in': shell.pop('opening_pipe', False),
                   'piped_out': _transfer_ends_piped(head, shell),
                   'outer': (shell['pipe'], shell['start']), 'defines': name, 'head': (shell['at'], head),
                   'iterates': None, 'repeats': False, 'forever': False, 'counter': None, 'continued': False,
                   'left': None, 'doubt': _transfer_doubt(shell['pipe']),
                   'jumped': None, 'cond': kind in ('if', 'while', 'until'),
                   'exempt': _transfer_exempt(shell) or shell['pipe']['negate'] or _transfer_ends_list(head, shell),
                   'unsure': set(), 'outside': _transfer_liveness(shell)})
    shell['start'] = _transfer_snapshot(shell)  # the body starts a list of its own
    _transfer_pipeline('', runs, shell)


def _transfer_status(frame: Dict, status: Optional[int]) -> Optional[int]:
    """The status a closed compound leaves: a jump's that ended it, 0 for a definition or an if or loop that ran no
    body, the one before it when it never ran, unknown when a body may have run, else its last command's."""
    kind, rel = frame['kind'], frame['rel']
    if frame['left']:
        return frame['left'][0]
    if frame['defines'] is not None:
        return 0
    if frame['base'] is False or kind == '$(':
        return frame['status']
    if kind == 'if' and rel is not True and frame['decided'] is not True:
        return 0 if rel is False and frame['decided'] is False else None
    if kind in _TRANSFER_LOOPS:
        if rel is False:
            return 0
        return status if kind == 'for' and rel else None
    if kind == 'case':
        return 0 if rel is False else None
    return status


def _transfer_settle(frame: Dict, tail: tuple, shell: Dict) -> None:
    """Close a compound: set the status it leaves, resume the pipeline and list around it, and keep a defined
    function's body, from its head item to tail, for the calls that run it."""
    shell['status'] = _transfer_status(frame, shell['status'])
    shell['pipe'], shell['start'] = frame['outer']
    if frame['defines'] is not None and shell['pipe']['runs'] is not False:
        at, head = frame['head']
        maybe = shell['pipe']['runs'] is None or _transfer_doubt(shell['pipe'])  # the definition may not have run
        shell['functions'][frame['defines']] = [head] + shell['items'][at + 1:shell['at']] + [tail], maybe


def _transfer_leave(frame: Dict, shell: Dict) -> None:
    """Leave a body that may not have run: what it changed is remembered as unknown, and the state before it returns."""
    if frame['saved']:
        frame['unsure'] |= _transfer_changes(shell, frame['saved'])
        _transfer_restore(shell, frame['saved'])
        frame['saved'] = None


def _transfer_doubtful(frame: Dict, shell: Dict) -> None:
    """At a compound's end, make unknown what may not have happened: a body that may not have run, what followed a jump
    that may have run, and all of it when an unknown status guarded the compound or it is a loop that may repeat."""
    for since in (frame['jumped'], frame['state'] if frame['doubt'] or frame['repeats'] else None):
        if since:
            frame['unsure'] |= _transfer_changes(shell, since)
    _transfer_leave(frame, shell)
    _transfer_forget(shell, frame['unsure'])


def _transfer_wrap(shell: Dict, first: int, layer: tuple) -> None:
    """Wrap each call from first on in one more level of (piped in, piped out, redirections)."""
    calls = shell['calls']
    for i in range(first, len(calls)):
        calls[i] = calls[i][:5] + (calls[i][5] + (layer,),) + calls[i][6:]


def _transfer_unsure_calls(calls: List[tuple], first: int = 0) -> None:
    """Mark each call from first on as one that may not have run, which is never looked up."""
    for i in range(first, len(calls)):
        calls[i] = calls[i][:6] + (True,)


_TRANSFER_JUMP_MARKS = ('runs', 'alive', 'left', 'jumped', 'repeats')


def _transfer_liveness(shell: Dict) -> tuple:
    """What a return, exit, break or continue may change in the open compounds and the shell, to put back."""
    return [tuple(f[key] for key in _TRANSFER_JUMP_MARKS) for f in shell['frames']], shell['live']


def _transfer_revive(outside: tuple, shell: Dict) -> None:
    """Undo what a return, exit, break or continue did beyond a compound that turned out to run in a subshell."""
    for frame, marks in zip(shell['frames'], outside[0]):
        frame.update(zip(_TRANSFER_JUMP_MARKS, marks))
    shell['live'] = outside[1]


def _transfer_soften(outside: tuple, shell: Dict) -> None:
    """Make what a return, exit, break or continue did beyond a call that may not run a maybe: what follows may run,
    and the compound it would have ended leaves an unknown status."""
    for frame, marks in zip(shell['frames'], outside[0]):
        if frame['alive'] is False and marks[1] is not False:
            frame['alive'], frame['runs'] = None, _transfer_both(marks[0], None)
            frame['jumped'] = frame['jumped'] or _transfer_snapshot(shell)
        if frame['left'] != marks[2]:
            frame['left'] = (None,)
        frame['repeats'] = marks[4]
    if shell['live'] is False and outside[1] is not False:
        shell['live'] = None


def _transfer_close(frame: Dict, layer: tuple, shell: Dict, background: bool = False) -> None:
    """Wrap a closed compound's commands in the pipes and redirections around it. Piped or backgrounded, its changes end
    with it; as a pipeline's last command, zsh keeps them and bash does not, so they are unknown."""
    _transfer_wrap(shell, frame['calls'], layer)
    if layer[0] and not (layer[1] or background or frame['kind'] in ('(', '$(')):
        _transfer_unsure(shell, frame['state'])
        _transfer_revive(frame['outside'], shell)
    elif layer[0] or layer[1] or background:
        _transfer_restore(shell, frame['state'], True)
        _transfer_revive(frame['outside'], shell)


def _transfer_unsure(shell: Dict, saved: tuple) -> None:
    """Make what changed since saved unknown, for what may or may not have happened: the folder and variables, and
    each function defined or removed, which then may or may not be there."""
    _transfer_forget(shell, _transfer_changes(shell, saved))
    for name, known in saved[2].items():
        shell['functions'].setdefault(name, (known[0], True))
    for name, known in list(shell['functions'].items()):
        if saved[2].get(name) is not known:
            shell['functions'][name] = known[0], True


def _transfer_branch(keyword: str, frame: Dict, shell: Dict) -> None:
    """Start the body a then, elif, else or do opens: run, skipped or maybe run, by the literal status before it, as
    far as the compound itself runs."""
    holds = {0: True, 1: False}.get(shell['status'])
    if keyword == 'then' and frame['kind'] == 'if':
        taken = _transfer_both(frame['rel'], holds)
        frame['decided'] = True if taken else None if taken is None and frame['decided'] is False else frame['decided']
    elif keyword in ('elif', 'else') and frame['kind'] == 'if':
        _transfer_leave(frame, shell)
        taken = {True: False, False: True}.get(frame['decided'])
    elif keyword == 'do' and frame['kind'] in _TRANSFER_LOOPS:
        if frame['kind'] in ('for', 'select'):
            holds = frame['iterates']
        elif frame['kind'] == 'until' and holds is not None:
            holds = not holds
        if frame['kind'] in ('while', 'until'):
            frame['forever'] = holds is True  # a test that is a literal holds every time
        taken = _transfer_both(frame['rel'], holds)
    else:
        return
    _transfer_take(frame, taken, shell)


def _transfer_take(frame: Dict, taken: Optional[bool], shell: Dict) -> None:
    """Set whether the body now starting runs; a body that may not run keeps the state before it to return to."""
    frame['rel'], frame['runs'] = taken, _transfer_both(_transfer_both(frame['base'], taken), frame['alive'])
    if taken is None and frame['saved'] is None:
        frame['saved'] = _transfer_snapshot(shell)
    shell['start'] = _transfer_snapshot(shell)


def _transfer_jump(program: str, args: List[str], shell: Dict) -> None:
    """Stop what a return, exit, break or continue cuts short: the rest of the function, the shell or subshell, or the
    loop body. One that may not run leaves the rest maybe running, and what that rest changes unknown."""
    frames, floor = shell['frames'], shell['floor']
    # None of them reaches past a subshell, and a break or continue does not leave the function it is in.
    bound = max([i for i, f in enumerate(frames) if f['kind'] in ('(', '$(') or f['piped_in'] or f['piped_out']],
                default=-1)
    if program in ('break', 'continue'):
        # A loop that is itself piped is its own subshell, so a break inside still reaches it.
        loops = [i for i, f in enumerate(frames) if f['kind'] in _TRANSFER_LOOPS and i >= max(bound, floor or 0)]
        if not loops:
            return
        target = loops[-min(int(args[0]) if args and args[0].isdigit() and int(args[0]) else 1, len(loops))]
    elif program == 'return':
        if floor is None:
            return  # outside a function, return only complains
        target = max(floor, bound)
    else:
        target = max(bound, 0)
    # Sure once the compound it ends is running: nothing between here and there can skip it, and an if or case it ends
    # surely took the branch it is in. It ends the whole shell only when the outermost compound surely runs as well.
    sure = not _transfer_doubt(shell['pipe']) and \
        all(f['rel'] is True and f['alive'] is True and not f['doubt'] for f in frames[target + 1:]) and \
        not any(f['kind'] in ('if', 'case') and f['rel'] is not True for f in frames[target:target + 1])
    whole = sure and shell['pipe']['runs'] is True if not frames else \
        sure and frames[0]['base'] is True and frames[0]['rel'] is True and not frames[0]['doubt']
    for frame in frames[target:]:
        frame['alive'] = _transfer_both(frame['alive'], False if sure else None)
        frame['runs'] = _transfer_both(frame['runs'], frame['alive'])
        # A sure break, return or exit ends the loops it leaves for good, while a continue runs its own loop again.
        frame['repeats'] = frame['repeats'] and not (sure and (program != 'continue' or frame is not frames[target]))
    if program == 'exit' and bound < 0:
        shell['live'] = _transfer_both(shell['live'], False if whole else None)
    if target < len(frames):
        # The compound ends with the jump's status, unknown when it may not have jumped, or may have earlier. A `!`
        # still flips a break or continue, while a return or exit leaves at once.
        status = int(shell['pipe']['negate']) if program in ('break', 'continue') else shell['status']
        frames[target]['left'] = (status if sure and not frames[target]['left'] else None,)
        if not sure and frames[target]['jumped'] is None:
            frames[target]['jumped'] = _transfer_snapshot(shell)
        if program == 'continue':
            frames[target]['continued'] = frames[target]['continued'] or (True if sure else None)


def _transfer_keyword(words: List[str], item: tuple, shell: Dict) -> List[str]:
    """Apply a command's leading reserved word to the open compound commands and its pipeline; the words after it."""
    keyword, rest, frames = words[0], words[1:], shell['frames']
    if keyword in ('{', 'if') + _TRANSFER_LOOPS:
        _transfer_open(keyword, shell['pipe']['runs'], shell, ('cmd', words, '', item[3], item[4]))
        if keyword in _TRANSFER_LOOPS:
            loop = frames[-1]
            loop['iterates'], loop['repeats'], loop['forever'], loop['counter'] = _transfer_loop(keyword, rest, shell)
            end = shell['ends'].get((shell['at'], len(item[1]) - len(words)), ('', None))[1]
            _transfer_touched(loop, _transfer_loop_commands(loop, shell, end))
            name = rest[0] if keyword in ('for', 'select') and rest else ''
            if re.fullmatch(_TRANSFER_NAME, name) and loop['iterates'] is not False:
                # Each pass sets the name, exported if it was or allexport is on.
                exported = _transfer_auto_export(shell, _transfer_variable(shell, name)[1])
                shell['vars'][name] = (_TRANSFER_SUBSTITUTED, exported)
        return [] if keyword in ('for', 'select') else rest  # a for loop's header runs nothing
    if keyword in ('!', 'function', 'time'):
        # `!` flips the status of the whole pipeline it leads, a compound included, and a second one flips it back;
        # `time` leads a pipeline and leaves its status.
        if keyword == 'function':
            shell['function'], rest = (rest[0] if rest else ''), rest[1:]
        elif keyword == '!':
            shell['pipe']['negate'] = not shell['pipe']['negate']
        shell['pipe']['leading'] = True
        return rest
    if keyword in ('}', 'fi', 'done'):
        frame = _transfer_pop(frames, {'}': ('{',), 'fi': ('if',), 'done': _TRANSFER_LOOPS}[keyword])
        if frame:
            _transfer_step_substitutions(frame, shell)
            endless = _transfer_endless(frame, shell)
            _transfer_doubtful(frame, shell)
            _transfer_settle(frame, ('cmd', [keyword], item[2], '', item[4]), shell)
            if endless:
                _transfer_jump('exit', [], shell)  # nothing after a loop that never ends runs
        shell['closed'] = frame
        return rest
    if frames:
        _transfer_branch(keyword, frames[-1], shell)
        frames[-1]['cond'] = keyword == 'elif'  # a then or do starts the body, and an elif another condition
    _transfer_pipeline('', _transfer_runs(shell), shell)
    return rest


def _transfer_loop(keyword: str, rest: List[str], shell: Dict) -> tuple:
    """(whether a loop runs its body at least once: True, False or None; whether it may run it again; whether its test
    never fails; an arithmetic for's counter), from its header, or the positional parameters when it has no `in`."""
    if keyword == 'for' and rest[:1] and rest[0].startswith('(('):
        return _transfer_counted(rest[0])
    if keyword not in ('for', 'select'):
        return None, True, False, None
    listed = rest[2:] if rest[1:2] == ['in'] else shell['args']
    literal = keyword == 'for' and any('$' not in w and _TRANSFER_SUBSTITUTED not in w for w in listed or [])
    plain = listed is not None and len(listed) == 1 and not any(c in listed[0] for c in '$*?[\0')
    return True if literal else False if listed == [] else None, keyword != 'for' or not plain, False, None


_TRANSFER_NAME = r'([A-Za-z_][A-Za-z0-9_]*)'
_TRANSFER_NUMBER = r'(0|[1-9][0-9]*)'
_TRANSFER_TESTS = {'<': int.__lt__, '<=': int.__le__, '>': int.__gt__, '>=': int.__ge__, '==': int.__eq__,
                   '!=': int.__ne__}


def _transfer_counted(word: str) -> tuple:
    """_transfer_loop's answer for an arithmetic for: read when it starts its counter at a number, tests it against a
    number and steps it by a number; with no test it runs until something leaves it."""
    parts = [p.strip() for p in _transfer_arithmetic_parts(word[2:-2]) or []] if word.endswith('))') else []
    if len(parts) != 3:
        return None, True, False, None
    start = re.fullmatch(_TRANSFER_NAME + r'\s*=\s*' + _TRANSFER_NUMBER, parts[0])
    if parts[0] and not start:
        return None, True, False, None
    if not parts[1]:
        return True, True, True, None
    test = re.fullmatch(_TRANSFER_NAME + r'\s*(<=|>=|==|!=|<|>)\s*' + _TRANSFER_NUMBER, parts[1])
    if not (start and test and start.group(1) == test.group(1)):
        return None, True, False, None
    a, holds, b = int(start.group(2)), _TRANSFER_TESTS[test.group(2)], int(test.group(3))
    if not holds(a, b):
        return False, False, False, start.group(1)
    by = _transfer_step(parts[2], start.group(1))
    if by is None:
        return True, True, False, start.group(1)  # a step it can't read may repeat the body
    # The counter runs a, a + by, a + 2 by, ...: a != test fails only if it lands on the number, any other only if
    # the counter moves toward failing it.
    if test.group(2) == '!=':
        forever = by == 0 or (b - a) % by != 0 or (b - a) // by < 0
    elif test.group(2) == '==':
        forever = by == 0
    else:
        forever = by == 0 or (by > 0) == (test.group(2) in ('>', '>='))
    return True, holds(a + by, b), forever, start.group(1)


def _transfer_step(step: str, name: str) -> Optional[int]:
    """How much an arithmetic for's step adds to its counter: nothing, ++ or --, += or -= a number, or the counter
    plus or minus a number; None for anything else."""
    if not step:
        return 0
    match = re.fullmatch(r'(\+\+|--)?\s*' + _TRANSFER_NAME + r'\s*(\+\+|--)?', step)
    if match and match.group(2) == name and bool(match.group(1)) != bool(match.group(3)):
        return 1 if (match.group(1) or match.group(3)) == '++' else -1
    match = re.fullmatch(_TRANSFER_NAME + r'\s*([+-])=\s*' + _TRANSFER_NUMBER, step)
    if match and match.group(1) == name:
        return int(match.group(3)) * (1 if match.group(2) == '+' else -1)
    match = re.fullmatch(_TRANSFER_NAME + r'\s*=\s*' + _TRANSFER_NAME + r'\s*([+-])\s*' + _TRANSFER_NUMBER, step)
    if match and match.group(1) == match.group(2) == name:
        return int(match.group(4)) * (1 if match.group(3) == '+' else -1)
    return None


def _transfer_step_substitutions(frame: Dict, shell: Dict) -> None:
    """Run the substitutions in an arithmetic for's step where a pass of its body ends or a continue skips to: never
    after a sure break."""
    header = frame['head'][1][1][1:2] if frame['kind'] == 'for' else []
    parts = _transfer_arithmetic_parts(header[0][2:-2]) if header and header[0].startswith('((') else None
    items = []
    for body in _transfer_text_bodies(parts[2]) or [] if parts else []:
        items += [('$(', None, '', '', None)] + (_TransferLexer(body).read() or []) + [(')', None, '', '', None)]
    if items:
        ended = frame['alive'], frame['continued']
        reached = True if True in ended else False if ended == (False, False) else None
        runs, frame['runs'] = frame['runs'], _transfer_both(_transfer_both(frame['base'], frame['rel']), reached)
        shell['frames'].append(frame)  # inside the loop, as far as a pass of its body reached its end
        _transfer_items(items, shell, 0)
        shell['frames'].pop()
        frame['runs'] = runs


def _transfer_loop_commands(frame: Dict, shell: Dict, end: Optional[int]) -> Optional[List[List[str]]]:
    """The words of each command a loop runs in this shell, from its condition up to the item end, leaving out those in
    a subshell or substitution; None when its end is not known."""
    at, head = frame['head']
    if end is None:
        return None
    return [head[1][2 if head[1][0] in ('for', 'select') else 1:]] + _transfer_own_commands(shell['items'][at + 1:end])


def _transfer_own_commands(items: List[tuple]) -> List[List[str]]:
    """The words of each command in items that runs in this shell, not in a subshell or substitution."""
    depth, commands = 0, []
    for item in items:
        depth += 1 if item[0] in ('(', '$(') else -1 if item[0] == ')' else 0
        if item[0] == 'cmd' and not depth:
            commands.append(item[1])
    return commands


def _transfer_touched(frame: Dict, commands: Optional[List[List[str]]]) -> None:
    """An arithmetic for that may change its counter may run its body again, and its test may fail after all; a
    plain $name or ${name} only reads it."""
    name = frame['counter']
    if not name:
        return
    for word in (w for words in commands or [[name]] for w in words):
        at = word.find(name)
        while at >= 0:
            before, after = word[:at], word[at + len(name):]
            whole = not any(c.isascii() and (c.isalnum() or c == '_') for c in before[-1:] + after[:1])
            if whole and not (before.endswith('$') or (before.endswith('${') and after.startswith('}'))):
                frame['repeats'], frame['forever'] = True, False
                return
            at = word.find(name, at + 1)


def _transfer_leaves(commands: List[List[str]], shell: Dict, called: bool, seen: set) -> bool:
    """Whether commands could leave the loop they run in: a break, a continue past it, a return (but in a called
    function, where it only ends the call), eval or source, or a call to a function that could."""
    for words in commands:
        # Only the word in command position runs; an argument that names break, eval or a function does not.
        lead = [w for w in words if w not in _TRANSFER_KEYWORDS and not _transfer_is_assignment(w)]
        while lead[:1] in (['command'], ['builtin']):
            lead = lead[1:]
        if not lead:
            continue
        word, count = lead[0], lead[1] if len(lead) > 1 else '1'
        if word in ('break', 'eval', 'source', '.') or (word == 'return' and not called) or \
                (word == 'continue' and not (re.fullmatch(r'[0-9]+', count) and int(count) <= 1)):
            return True
        if word in shell['functions'] and word not in seen:
            seen.add(word)
            if _transfer_leaves(_transfer_own_commands(shell['functions'][word][0]), shell, True, seen):
                return True
    return False


def _transfer_endless(frame: Dict, shell: Dict) -> bool:
    """Whether a loop now closing never ends: its test never fails, and nothing it runs in this shell could leave
    it."""
    commands = _transfer_loop_commands(frame, shell, shell['at']) if frame['kind'] in _TRANSFER_LOOPS else None
    return bool(commands is not None and frame['forever'] and frame['base'] is not False and
                not _transfer_leaves(commands, shell, False, set()))


def _transfer_arithmetic(word: str) -> Optional[int]:
    """The status a (( N )) with a decimal number leaves: 0 for one that is not zero, 1 for zero; None otherwise. A
    leading zero is octal in bash and decimal in zsh, but zero either way."""
    inner = word[2:-2].strip() if word.startswith('((') and word.endswith('))') else ''
    return int(int(inner) == 0) if re.fullmatch(r'0+|[1-9][0-9]*', inner) else None


def _transfer_marker(item: tuple, shell: Dict) -> None:
    """Apply a subshell, substitution, function or case marker to the open compound commands."""
    kind, words, before, after, io = item
    frames, pipe = shell['frames'], shell['pipe']
    if kind in ('(', 'case'):
        _transfer_begin(before, shell)
        shell['opening_pipe'] = before == '|'
        _transfer_open(kind, shell['pipe']['runs'], shell, (kind, None, '', '', None))
        if kind == 'case':
            frames[-1]['rel'] = frames[-1]['runs'] = False  # nothing runs until an arm opens
    elif kind == '$(':
        # A substitution runs when its command does, and reads the stdin piped into that command.
        runs = pipe['runs'] if before == '|' or pipe['leading'] else \
            _transfer_both(_transfer_runs(shell), _transfer_follows(before, shell['status']))
        shell['opening_pipe'] = before == '|'
        _transfer_open(kind, runs, shell, item)
    elif kind == 'func':
        _transfer_begin(before, shell)
        shell['function'], shell['pipe']['leading'] = words[0], True
    elif kind == 'arm' and frames and frames[-1]['kind'] == 'case':
        _transfer_leave(frames[-1], shell)
        _transfer_take(frames[-1], None, shell)
    elif kind in (')', 'esac'):
        frame = _transfer_pop(frames, ('(', '$(') if kind == ')' else ('case',))
        if frame:
            # A subshell's cd, exports and functions end with it.
            if kind == ')':
                _transfer_restore(shell, frame['state'], True)
            else:
                _transfer_doubtful(frame, shell)
            _transfer_settle(frame, (kind, None, before, '', io), shell)
            if frame['kind'] == '$(':
                _transfer_close(frame, (frame['piped_in'], False, ((1, 'null'),)), shell)  # its output is captured
            else:
                _transfer_close(frame, (frame['piped_in'], after == '|', tuple(io or ())), shell, after == '&')
                _transfer_finish(after, shell)
                if frame['kind'] == '(':
                    _transfer_errexit(after, shell)  # a subshell that fails is a command that fails


def _transfer_builtin(program: str, args: List[str], shell: Dict) -> None:
    """Apply an export, unset or declaration, or a command made only of assignments (program ''), to the commands
    after it."""
    if program == 'unset':
        _transfer_unset(args, shell)
    elif program in _TRANSFER_SETS:
        _transfer_set(program, args, shell)
    elif program in _TRANSFER_DECLARES:
        _transfer_declare(program, args, shell)
    else:
        _transfer_assign(program, args, shell)


def _transfer_assign(program: str, args: List[str], shell: Dict) -> None:
    """Apply an export, or a command made only of assignments (program '')."""
    for arg in (a for a in args if not a.startswith('-')):
        name, eq, value = arg.partition('=')
        if name.endswith('+'):
            _transfer_forget(shell, {name[:-1]} - {''})  # bash appends, and zsh rejects it
        elif program == 'export':
            shell['vars'][name] = (value if eq else _transfer_variable(shell, name)[0], '-n' not in args)
        else:
            shell['vars'][name] = (value, _transfer_auto_export(shell, _transfer_variable(shell, name)[1]))


_TRANSFER_SETS = ('set', 'setopt', 'unsetopt')


_TRANSFER_SET_OPTIONS = {'allexport': _TRANSFER_ALLEXPORT, 'errexit': _TRANSFER_ERREXIT, 'pipefail': _TRANSFER_PIPEFAIL}
_TRANSFER_SET_FLAGS = {'a': 'allexport', 'e': 'errexit'}


def _transfer_set(program: str, args: List[str], shell: Dict) -> None:
    """set -a or -e, -o allexport or errexit, or a cluster with a or e turns the option on, and the + forms off. setopt,
    unsetopt and zsh's spellings such as all_export leave it unknown, as bash has none of them."""
    i = 0
    while program == 'set' and i < len(args) and args[i][:1] in ('-', '+') and args[i] not in ('-', '--', '+'):
        arg, i = args[i], i + 1
        for flag in arg[1:]:
            name = (args[i] if i < len(args) else '') if flag == 'o' else _TRANSFER_SET_FLAGS.get(flag, '')
            i += flag == 'o'
            if name in _TRANSFER_SET_OPTIONS:
                shell['vars'][_TRANSFER_SET_OPTIONS[name]] = ('1' if arg[0] == '-' else '', True)
            else:
                _transfer_forget(shell, set(_transfer_zsh_options(name)))
    if program != 'set':
        _transfer_forget(shell, {key for arg in args for key in _transfer_zsh_options(arg)})


def _transfer_zsh_options(name: str) -> List[str]:
    """The options a zsh spelling such as all_export or noerrexit names, ignoring case and underscores."""
    name = name.lower().replace('_', '')
    return [key for option, key in _TRANSFER_SET_OPTIONS.items() if name in (option, 'no' + option)]


def _transfer_auto_export(shell: Dict, exported) -> Optional[bool]:
    """Whether a variable assigned now is exported: always while allexport is on, maybe while it may be, else as
    before."""
    allexport = shell['vars'].get(_TRANSFER_ALLEXPORT, ('', True))[0]
    if exported is True or exported in _TRANSFER_LENT or allexport == '':
        return exported
    return True if allexport == '1' else None


def _transfer_unset(args: List[str], shell: Dict) -> None:
    """unset -f removes functions, and -v or a bare name variables with their export. A bare name with no variable set
    removes the function in bash but not zsh, so it may or may not remain, as after an unset -f that may not run."""
    sure = shell['pipe']['runs'] is True and not _transfer_doubt(shell['pipe'])
    for name in (a for a in args if not a.startswith('-')):
        value = _transfer_variable(shell, name)[0]
        known = shell['functions'].get(name)
        exported = _transfer_variable(shell, name)[1]
        if '-f' not in args and exported in _TRANSFER_LENT:
            shell['vars'][name] = (_TRANSFER_SUBSTITUTED if exported == _TRANSFER_LENT[1] else None, exported)
        elif '-f' not in args:
            shell['vars'][name] = (None, False)
        if known and ('-f' in args or ('-v' not in args and (value is None or _TRANSFER_SUBSTITUTED in value))):
            if sure and '-f' in args:
                del shell['functions'][name]
            else:
                shell['functions'][name] = known[0], True


def _transfer_declare(program: str, args: List[str], shell: Dict) -> None:
    """declare or typeset outside a function set NAME=value, exporting with -x and not with +x. Other options, +=,
    local, readonly, and declarations in a function leave the names unknown; a local one put back after its call."""
    on = off = ''
    while args and args[0][:1] in '-+' and len(args[0]) > 1:
        option, args = args[0], args[1:]
        if option == '--':
            break
        on, off = (on + option[1:], off) if option[0] == '-' else (on, off + option[1:])
    plain = program in ('declare', 'typeset') and shell['floor'] is None and set(on + off) <= {'x'} and not (on and off)
    sure = shell['pipe']['runs'] is True and not _transfer_doubt(shell['pipe'])
    for name, eq, value in (arg.partition('=') for arg in args):
        lent = _transfer_variable(shell, name.rstrip('+'))[1]
        # Both shells export a local -x NAME=value to the call's commands; other local values they pass on differently.
        exported_local = program == 'local' and 'x' in on and not off and eq and not name.endswith('+')
        if lent in _TRANSFER_LENT and program != 'readonly' and 'g' not in on + off:
            shell['vars'][name.rstrip('+')] = (value if exported_local else _TRANSFER_SUBSTITUTED, lent)  # call-local
            continue
        if exported_local:
            shell['vars'][name] = (value, True)
        elif not plain or name.endswith('+'):
            _transfer_forget(shell, {name.rstrip('+')} - {''})
        if not plain or name.endswith('+'):
            # Local to the call in both shells, unless zsh makes it global: declare or typeset -x.
            scoped = program == 'local' or (program != 'readonly' and not {'g', 'x'} & set(on + off))
            if shell['scoped'] and sure and scoped:
                shell['scoped'][-1].add(name.rstrip('+'))
            continue
        current, exported = _transfer_variable(shell, name)
        shell['vars'][name] = (value if eq else current, True if on else False if off else
                               _transfer_auto_export(shell, exported) if eq else exported)


def _transfer_stdin_script(program: str, args: List[str]) -> Optional[List[str]]:
    """The positional parameters of a shell that reads its script from stdin, with no -c string and no script file;
    None for any other command."""
    if program not in _TRANSFER_SHELLS:
        return None
    i, letters, _, end = _transfer_shell_flags(args)
    if 'c' in letters:
        return None
    return args[i:] if 's' in letters or end == '-' else [] if i >= len(args) else None  # else a script file


def _transfer_script_stdin(lexer, items: List[tuple]) -> List[tuple]:
    """A script read from stdin: each command's stdin is the script's lines after the one it ends on, which a command
    that reads stdin, such as curl -K - or nc, takes for its input."""
    out = []
    for item in items:
        end = lexer.ends.get(id(item))
        line_end = lexer.text.find('\n', end) if end is not None else -1
        rest = lexer.text[line_end + 1:] if line_end >= 0 else ''
        if rest.strip():
            fed = _TransferStdin('file')
            fed.text = rest
            item = item[:4] + (((0, fed),) + tuple(item[4]),)
        out.append(item)
    return out


def _transfer_stdin_text(layers: tuple) -> Optional[str]:
    """The heredoc or here-string text a call's stdin reads, as its pipes and redirections set it, a <&N taking the text
    on N; None otherwise."""
    fds = {}
    for piped_in, _, redirections in reversed(layers):
        fds[0] = None if piped_in else fds.get(0)
        for fd, value in redirections:
            fds[fd] = value if isinstance(value, _TransferStdin) else fds.get(value) if isinstance(value, int) else None
    return fds[0].text if fds.get(0) is not None else None


def _transfer_stdin_args(tool: str, args: List[str], text: Optional[str]) -> List[str]:
    """curl's or wget's arguments, with a config (curl -K -) or a URL list (wget -i -) read from stdin put in place."""
    names = ('-K', '--config') if tool == 'curl' else ('-i', '--input-file')
    out, i = [], 0
    while i < len(args):
        arg, i = args[i], i + 1
        joined = arg in (names[0] + '-', names[1] + '=-')
        if text is None or not (joined or (arg in names and args[i:i + 1] == ['-'])):
            out.append(arg)
            continue
        i += 0 if joined else 1
        out += _transfer_curl_config(text) if tool == 'curl' else [line.strip() for line in text.splitlines()
                                                                    if line.strip()]
    return out


def _transfer_curl_config(text: str) -> List[str]:
    """A curl config's options as arguments: one per line, with or without its dashes, its value after blanks, = or :,
    quoted or not; # starts a comment."""
    args = []
    for line in (line.strip() for line in text.splitlines()):
        match = re.match(r'(-{0,2}[A-Za-z0-9][A-Za-z0-9-]*)(?:\s*[=:]\s*|\s+|$)(.*)$', line)
        if not match or line.startswith('#'):
            continue
        name, value = match.group(1), match.group(2).strip()
        args.append(name if name.startswith('-') else '--' + name)
        if value:
            args.append(value[1:-1] if len(value) > 1 and value[0] == value[-1] == '"' else value)
    return args


_TRANSFER_SHELL_FLAGS = {'a': 'allexport', 'e': 'errexit', 'n': 'noexec'}
_TRANSFER_ZSH_SPELLINGS = {'allexport': 'allexport', 'noallexport': 'allexport', 'errexit': 'errexit',
                           'noerrexit': 'errexit', 'exec': 'noexec', 'noexec': 'noexec', 'pipefail': 'pipefail',
                           'nopipefail': 'pipefail'}


def _transfer_shell_flags(args: List[str]) -> tuple:
    """A shell's startup options as bash reads them: (where its operands start, the option letters given, the options
    set as {name: '1' on, '' off, or a substitution when not known}, the - or -- that ended them, else '')."""
    i, letters, options = 0, set(), {}
    while i < len(args):
        arg, i = args[i], i + 1
        if arg in ('-', '--'):
            return i, letters, options, arg
        if arg in ('--rcfile', '--init-file'):
            i += 1
        elif not (len(arg) > 1 and arg[0] in '-+'):
            return i - 1, letters, options, ''
        elif not arg.startswith('--'):
            for flag in arg[1:]:
                letters.add(flag)
                # -o and -O take the word after the cluster, as in -eo pipefail.
                name = (args[i] if i < len(args) else '') if flag in 'oO' else _TRANSFER_SHELL_FLAGS.get(flag, '')
                i += flag in 'oO'
                spelled = _TRANSFER_ZSH_SPELLINGS.get(name.lower().replace('_', ''))
                if flag != 'O' and (name in _TRANSFER_SHELL_FLAGS.values() or name == 'pipefail'):
                    options[name] = '1' if arg[0] == '-' else ''
                elif flag != 'O' and spelled:
                    options[spelled] = _TRANSFER_SUBSTITUTED  # zsh's spellings, which bash rejects
    return i, letters, options, ''


def _transfer_shell_string(program: str, args: List[str]) -> Optional[str]:
    """The command string `sh -c` or `powershell -Command` runs, or a stored PowerShell script block; None for any other
    command."""
    if program == _TRANSFER_PS_STORED:
        return _transfer_powershell_text(args[0]) if args else None
    if program in _TRANSFER_SHELLS:
        i, letters = _transfer_shell_flags(args)[:2]
        return args[i] if 'c' in letters and i < len(args) else None
    if program in _TRANSFER_POWERSHELLS:
        for i, arg in enumerate(args):
            name = arg[1:].lower() if arg[:1] in '-/' else ''
            if name == 'c' or (len(name) >= 3 and 'command'.startswith(name)):
                return _transfer_powershell_text(' '.join(args[i + 1:]))
    return None


# A PowerShell statement's leading `$name =`, `[type]$scope:name +=` or `$a.b[0] =`, which assigns what follows it, and
# the { of a script block it assigns.
_TRANSFER_PS_ASSIGNMENT = re.compile(
    r'[ \t]*(?:\[(?:[\w., ]|\[[\w., ]*\])*\][ \t]*)*\$(?:\{[^}]*\}|[\w:?]+)(?:\.\w+|\[[^\]]*\])*[ \t]*(?:[-+*/%]|\?\?)?=(?!=)'
    r'([ \t\r\n]*\{)?')
# A statement's leading exit, return, throw, break or continue, in any case.
_TRANSFER_PS_JUMP = re.compile(r'[ \t]*(?:exit|return|throw|break|continue)(?![\w-])', re.IGNORECASE | re.ASCII)
# A PowerShell variable as written: $name, $scope:name or ${name}.
_TRANSFER_PS_VARIABLE = re.compile(r'\$(\{[^}]*\}|[\w:?]+)')
# What follows a variable that is set: = but not ==.
_TRANSFER_PS_SET = re.compile(r'[ \t]*=(?!=)')
# What runs a stored block when written just before its variable: the & or . call operator, or a -ScriptBlock parameter.
_TRANSFER_PS_CALLER = re.compile(r'(?:(?:^|[\s;(|{"])[&.]|(?:^|\s)-scr\w*)[ \t]*$', re.IGNORECASE | re.ASCII)
# What runs it when written just after: .Invoke() or .InvokeReturnAsIs().
_TRANSFER_PS_INVOKED = re.compile(r'\.invoke(?:returnasis)?[ \t]*\(', re.IGNORECASE | re.ASCII)
# A statement whose block runs only when an earlier branch doesn't: else, elseif, catch, trap or switch.
_TRANSFER_PS_BRANCH = re.compile(r'\s*(?:else|elseif\s*\(.*\)|catch\b[^{]*|trap\b[^{]*|switch\b.*)\s*',
                                 re.IGNORECASE | re.ASCII | re.DOTALL)
# An Invoke-Command whose script block runs on another machine: a computer, session, host, VM, container or URI named.
_TRANSFER_PS_REMOTE = re.compile(r'[\s(]*(?:invoke-command|icm)\s(?:.*\s)?-(?:comp\w*|cn|sess\w*|hostn\w*|vm\w*|'
                                 r'cont\w*|conn\w*|uri|cu)(?![\w-])', re.IGNORECASE | re.ASCII | re.DOTALL)
# The rest of a statement after a script block, up to the next separator or brace.
_TRANSFER_PS_STATEMENT_REST = re.compile(r'[^;\n|{}]*')
# A statement that starts with Invoke-Command, the only one whose block may run on another machine.
_TRANSFER_PS_INVOKE = re.compile(r'[\s(]*(?:invoke-command|icm)\s', re.IGNORECASE | re.ASCII)
# Past this length every block is read as run here, so a crafted command can't make the reader slow.
_TRANSFER_PS_MAX_CHARS = 4000


def _transfer_powershell_text(text: str) -> str:
    """A PowerShell command as the shell reader reads it: comments dropped, @{ } hashtables emptied, script block braces
    on lines of their own and leading `$name =` assignments dropped. A block only stored, or run on another machine, is
    read with no direction, and a jump inside a block is dropped, as the block may not run."""
    long = len(text) > _TRANSFER_PS_MAX_CHARS
    text = _transfer_ps_uncommented(text)
    out, i, quote, starts, depth, chain, command = [], 0, None, True, 0, [], 0
    while i < len(text):
        found = _TRANSFER_PS_ASSIGNMENT.match(text, i) if starts else None
        jump = _TRANSFER_PS_JUMP.match(text, i) if starts and depth else None
        starts, assigned, chain = False, chain, []
        if found and found.group(1):
            end = 0 if long else _transfer_hashtable_end(text, found.end())
            if long or _transfer_ps_named_later(assigned + [found.group(0)], text, end):
                i = found.end() - 1  # its { is read next, as a block that runs
            else:
                out.append(_transfer_ps_stored(text[found.end() - 1:end]))
                i = end
            continue
        if found:
            # What it assigns from is read, another `$name =` included.
            i, starts, chain, command = found.end(), True, assigned + [found.group(0)], found.end()
            continue
        if jump:
            i = jump.end()  # what follows it, such as the pipeline a return passes on, still runs
            continue
        if not quote and text.startswith('@{', i):
            out.append('@{}')
            i = _transfer_hashtable_end(text, i + 2)
            continue
        if not quote and text.startswith('${', i):
            end = text.find('}', i) + 1 or len(text)  # a ${name} variable
            out.append(text[i:end])
            i = end
            continue
        ch = text[i]
        if ch == '`' and quote != "'":
            # An escaped character is literal, a quote, brace or line end included; written as the shell reader takes
            # it, behind a backslash where it needs one.
            escaped = '\n' if text.startswith('`\r\n', i) else text[i + 1:i + 2]
            out.append('\\' + escaped if escaped and (not quote or escaped in '"$`\\') else escaped)
            i += 2 + (escaped != text[i + 1:i + 2])
            continue
        if ch == '\\' and quote != "'":
            out.append('\\\\')  # a backslash is a plain character in PowerShell, not an escape
            i += 1
            continue
        if not quote and ch == '{' and not long and (_TRANSFER_PS_BRANCH.fullmatch(text, command, i) or
                                                     _transfer_ps_remote(text, command, i)):
            end = _transfer_hashtable_end(text, i + 1)
            out.append('\n' + _transfer_ps_stored(text[i:end]) + '\n')  # it may not run, or runs on another machine
            i = end
            continue
        if not quote and ch in '{}':
            out.append('{\n' if ch == '{' else '\n}')
            depth = depth + 1 if ch == '{' else max(depth - 1, 0)
            starts, i, command = ch == '{', i + 1, i + 1
            continue
        quote = (None if ch == quote else quote) if quote else (ch if ch in '\'"' else None)
        starts = not quote and ch in ';\n('
        command = i + 1 if not quote and ch in ';\n|&' else command
        out.append(ch)
        i += 1
    return ''.join(out)


def _transfer_ps_remote(text: str, start: int, i: int) -> bool:
    """Whether the { at i opens a block that an Invoke-Command from start runs on another machine, named before or after
    the block."""
    if not _TRANSFER_PS_INVOKE.match(text, start, i):
        return False
    after = _TRANSFER_PS_STATEMENT_REST.match(text, _transfer_hashtable_end(text, i + 1)).group(0)
    return bool(_TRANSFER_PS_REMOTE.match(text[start:i] + ' ' + after))


def _transfer_ps_stored(block: str) -> str:
    """A script block that may not run here, read apart through the stored program, quoted for the shell reader."""
    return _TRANSFER_PS_STORED + " '" + block.replace("'", "'\\''") + "'"


def _transfer_ps_uncommented(text: str) -> str:
    """PowerShell text with each comment made a space: a <# #> block whole and a # to the end of its line, each only
    where a word starts outside quotes, so a URL's #fragment or a quoted or escaped # stays."""
    out, i, quote, word = [], 0, None, True
    while i < len(text):
        if word and not quote and text.startswith(('<#', '#'), i):
            block = text.startswith('<#', i)
            end = text.find('#>', i + 2) if block else text.find('\n', i)
            i = len(text) if end < 0 else end + 2 if block else end
            out.append(' ')
            continue
        ch = text[i]
        if ch == '`' and quote != "'":
            out.append(text[i:i + 2])  # an escaped character is literal
            i, word = i + 2, False
            continue
        quote = (None if ch == quote else quote) if quote else (ch if ch in '\'"' else None)
        word = not quote and ch in ' \t\r\n;|&(){}'
        out.append(ch)
        i += 1
    return ''.join(out)


def _transfer_ps_named_later(assignments: List[str], text: str, end: int) -> bool:
    """Whether a variable the assignments store a script block in is called later in text, by & or ., .Invoke() or a
    -ScriptBlock parameter, before it is set again; a single-quoted, escaped or reading mention doesn't run it."""
    names = {_transfer_ps_name(found.group(1)) for found in map(_TRANSFER_PS_VARIABLE.search, assignments) if found}
    i, quote = end, None
    while i < len(text):
        ch = text[i]
        if ch == '`' and quote != "'":
            i += 2  # an escaped character is literal
            continue
        found = _TRANSFER_PS_VARIABLE.match(text, i) if ch == '$' and quote != "'" else None
        if found and _transfer_ps_name(found.group(1)) in names:
            if not quote and _TRANSFER_PS_SET.match(text, found.end()):
                return False  # set again, it holds the block no more
            if _TRANSFER_PS_CALLER.search(text[max(end, i - 40):i]) or _TRANSFER_PS_INVOKED.match(text, found.end()):
                return True
        if ch in '\'"' and quote in (None, ch):
            quote = None if quote else ch
        i = found.end() if found else i + 1
    return False


def _transfer_ps_name(written: str) -> str:
    """A PowerShell variable's name as written after its $, without braces or scope, in lower case."""
    return (written[1:-1] if written[:1] == '{' else written).rsplit(':', 1)[-1].lower()


def _transfer_hashtable_end(text: str, i: int) -> int:
    """The index after the } that closes a PowerShell @{ or { whose contents start at i, past quotes and nested
    braces."""
    depth, quote = 1, None
    while i < len(text) and depth:
        ch = text[i]
        if ch == '`' and quote != "'":
            i += 2  # an escaped character is literal
            continue
        if quote:
            quote = None if ch == quote else quote
        elif ch in '\'"':
            quote = ch
        else:
            depth += 1 if ch == '{' else -1 if ch == '}' else 0
        i += 1
    return i


def _transfer_call(known: tuple, layer: tuple, subshell: Optional[bool], shell: Dict, depth: int) -> None:
    """Run a function's body (known: body, whether it may not exist) where called, in a subshell when piped or
    backgrounded; one that may not run, or a pipeline's last command (subshell None), leaves its changes unknown."""
    body, maybe = known
    if depth >= _TRANSFER_MAX_DEPTH or shell['calls_left'] <= 0:
        shell['status'] = None
        return
    shell['calls_left'] -= 1
    first, state = len(shell['calls']), _transfer_snapshot(shell)
    outer, outside = (shell['pipe'], shell['start'], shell['floor']), _transfer_liveness(shell)
    shell['floor'] = len(shell['frames'])
    shell['scoped'].append(set())
    _transfer_items(body, shell, depth + 1)
    for name in shell['scoped'].pop():  # a local ends with the call, and the value from before it is back
        if name in state[1]:
            shell['vars'][name] = state[1][name]
        else:
            shell['vars'].pop(name, None)
    shell['pipe'], shell['start'], shell['floor'] = outer
    _transfer_wrap(shell, first, layer)
    if maybe:
        _transfer_unsure_calls(shell['calls'], first)
    if subshell:
        _transfer_restore(shell, state, True)
        _transfer_revive(outside, shell)
    elif subshell is None or maybe or _transfer_doubt(shell['pipe']):
        _transfer_unsure(shell, state)
        _transfer_soften(outside, shell)


# The export flags of a function call's VAR=value, kept by an assignment, unset or local declaration in the body: the
# second when the name had a value before the call, which an unset in the body brings back in bash but not in zsh.
_TRANSFER_LENT = ('lent', 'lent over a value')


_TRANSFER_READERS = ('read', 'mapfile', 'readarray', 'getopts', 'printf')


def _transfer_read_names(program: str, args: List[str]) -> set:
    """The variables a read, mapfile, getopts or printf -v may set, which hold what it read and so are unknown. Every
    word that could name one is taken, which at worst leaves an extra name unknown."""
    if program == 'printf':
        named = {a[2:] or (args[i + 1] if i + 1 < len(args) else '') for i, a in enumerate(args) if a.startswith('-v')}
        return named - {''}  # an empty name would stand for the folder
    if program == 'getopts':
        return set(args[1:2]) | {'OPTARG', 'OPTIND'}
    names = {a.split('?', 1)[0] for a in args}  # zsh's read NAME?prompt
    return {n for n in names if _transfer_is_assignment(n + '=')} | {'REPLY' if program == 'read' else 'MAPFILE'}


def _transfer_lend(shell: Dict, assignments: List[str]) -> Dict:
    """Set a function call's leading VAR=value words for its body, exported, as bash and zsh do; each name's entry
    from before the call, None when it had none."""
    before, flags = {}, {}
    for word in assignments:
        name, value = word.split('=', 1)
        if name not in before:
            before[name] = shell['vars'].get(name)
            flags[name] = _TRANSFER_LENT[1 if _transfer_variable(shell, name)[0] is not None else 0]
        shell['vars'][name] = (value, flags[name])
    return before


def _transfer_take_back(shell: Dict, before: Dict) -> None:
    """Put each lent name back as it was before the call, as bash and zsh do after the body assigns, unsets or
    declares it locally. One the body exported or left unknown is unknown: bash keeps an exported value, zsh doesn't."""
    for name, entry in before.items():
        if shell['vars'].get(name, (None, None))[1] not in _TRANSFER_LENT:
            shell['vars'][name] = (_TRANSFER_SUBSTITUTED, None)
        elif entry is None:
            shell['vars'].pop(name, None)
        else:
            shell['vars'][name] = entry


def _transfer_simple(words: List[str], before: str, after: str, io: list, shell: Dict, depth: int) -> List[tuple]:
    """The calls one simple command makes, after applying its cd, export, unset or declaration; a defined function runs
    its body with the command's words as its positional parameters."""
    layer = (before == '|', after == '|', tuple(io))
    lead = next((i for i, w in enumerate(words) if not _transfer_is_assignment(w)), len(words))
    words = [_transfer_assigned_tilde(w, shell) for w in words[:lead]] + words[lead:]
    substituted, words = any(_TRANSFER_SUBSTITUTED in w for w in words), _transfer_appends(words, shell)
    name = next((w for w in words if not _transfer_is_assignment(w)), None)
    # A piped or backgrounded command runs in a subshell; the last command of a pipeline (None) does in bash, but runs
    # in this shell in zsh.
    subshell = True if after in ('|', '&') else None if before == '|' else False
    known = shell['functions'].get(name)
    if known:
        outer, shell['args'] = shell['args'], words[words.index(name) + 1:]
        lent = _transfer_lend(shell, words[:words.index(name)])
        # A body called in an && or || list but as its last command, or behind a !, runs with set -e ignored.
        exempt = after in ('&&', '||') or shell['pipe']['negate'] or _transfer_exempt(shell)
        shell['exempt'] = shell.get('exempt', 0) + exempt
        _transfer_call(known, layer, subshell, shell, depth)  # looked up first: the body may remove the function
        shell['exempt'] -= exempt
        _transfer_take_back(shell, lent)
        shell['args'] = outer
        if not known[1]:
            return []
        # A function that may not have been defined may leave the name to the program.
    program, args, given, cwd, other_user, external = _transfer_program(words, shell['cwd'])
    # After a wrapper that is a program of its own, a builtin's name is a program too, and changes nothing here.
    builtin = None if external else program
    declares = program in ('export',) + _TRANSFER_DECLARES
    args = [_transfer_assigned_tilde(a, shell) if declares and _transfer_is_assignment(a) else _transfer_tilde(a, shell)
            for a in args]
    env = given if _TRANSFER_CLEAN_ENV in given else {**_transfer_exported(shell), **given}
    # A command of nothing but assignments sets them in the shell, and succeeds unless a substitution in it fails.
    assigns = program is None and all(_transfer_is_assignment(w) for w in words)
    status = shell['status']
    shell['status'] = 0 if program == 'true' or builtin in (':', 'break', 'continue') else 1 if program == 'false' else \
        _transfer_arithmetic(words[0]) if len(words) == 1 else None
    if assigns and not substituted:
        shell['status'] = 0
    moved = _transfer_cd(args, cwd, shell, given) if builtin == 'cd' else None
    if builtin in ('pushd', 'popd'):
        # pushd DIR lands as cd DIR does; popd and any other pushd move by a folder stack this does not keep.
        folders = args[1:] if args[:1] == ['--'] else args
        sure = program == 'pushd' and len(folders) == 1 and folders[0][:1] not in ('+', '-')
        moved = _transfer_cd(folders, cwd, shell, given) if sure else (None, None)
    if moved:
        shell['status'] = moved[1]
    if builtin in ('set', 'shift'):
        shell['args'] = None  # the positional parameters may have changed
    if builtin in ('return', 'exit'):
        # Either leaves the status it is given, or else the one before it; a return outside a function fails.
        shell['status'] = status if not args else int(int(args[0]) % 256 > 0) if args[0].isdigit() else None
        if program == 'return' and shell['floor'] is None:
            shell['status'] = 1
    if builtin in ('return', 'exit', 'break', 'continue'):
        _transfer_jump_from(program, args, subshell, shell)
    if builtin in _TRANSFER_READERS and ((before != '|' and after != '|') or subshell is None):
        _transfer_forget(shell, _transfer_read_names(program, args))
    if builtin in ('eval', 'source', '.') and ((before != '|' and after != '|') or subshell is None):
        # Their text may set any variable or change folder, so every one, inherited ones included, becomes unknown.
        options = set(_TRANSFER_SET_OPTIONS.values())
        _transfer_forget(shell, {n for n in shell['vars'] if not n.startswith('\0')} | {''} | options)
        shell['vars'][_TRANSFER_UNKNOWN_ENV] = (None, None)
        # It may also redefine any function, so each one known may no longer run as written.
        shell['functions'] = {name: (known[0], True) for name, known in shell['functions'].items()}
    if builtin in ('cd', 'pushd', 'popd', 'export', 'unset') + _TRANSFER_SETS + _TRANSFER_DECLARES or assigns:
        # A pipeline's commands run in subshells, so their cd and variables end with them, but for the last in zsh.
        if ((before != '|' and after != '|') or subshell is None) and _transfer_execs(words) is False:
            saved = _transfer_snapshot(shell)
            if moved:
                shell['cwd'] = moved[0]
            else:
                _transfer_builtin(program or '', words if assigns else args, shell)
            if subshell is None:
                _transfer_unsure(shell, saved)
            elif _transfer_doubt(shell['pipe']):
                _transfer_forget(shell, _transfer_changes(shell, saved))  # it may not have run
        _transfer_replace(words, subshell, shell)
        return []  # a builtin run through exec does not run: bash finds no such program, and zsh exits after it
    inner = _transfer_shell_string(program, args) if program else None
    # Its words after the string are $0 and then the positional parameters; a shell may read its script from stdin.
    positional = args[args.index(inner) + 2:] if inner is not None and program in _TRANSFER_SHELLS else []
    script = _transfer_stdin_script(program, args) if program and inner is None else None
    if script is not None:
        # The shell has already read the script from its stdin, so the script's commands find nothing more there.
        inner, positional = _transfer_stdin_text((layer,)), script
        layer = layer[:2] + (tuple((fd, 'null' if fd == 0 else value) for fd, value in layer[2]),)
    if inner is not None:
        # The string's commands run as the wrapper's user and read its stdin and write its stdout.
        lexer = _TransferLexer(inner, depth + 1)
        items = _transfer_script_stdin(lexer, lexer.read() or []) if script is not None else lexer.read() or []
        # A new shell starts with its own options, not the outer shell's: -e, -a and -n, or their -o names.
        options = _transfer_shell_flags(args)[2] if program in _TRANSFER_SHELLS else {}
        nested = {k: v for k, v in env.items() if k not in _TRANSFER_SET_OPTIONS.values()}
        nested.update((_TRANSFER_SET_OPTIONS[name], value) for name, value in options.items() if name != 'noexec')
        if program == _TRANSFER_PS_STORED:
            nested[_TRANSFER_PS_STORED] = ''
        calls = [] if options.get('noexec') == '1' else _transfer_walk(items, cwd, nested, depth + 1, positional)
        if options.get('noexec') or program == _TRANSFER_PS_STORED:
            # zsh's spelling of -n, which bash rejects, or a script block only stored: it may not run them.
            _transfer_unsure_calls(calls)
        calls = [call[:4] + (call[4] or other_user, call[5] + (layer,)) + call[6:] for call in calls]
    else:
        calls = [(program, args, env, cwd, other_user, (layer,), False)] if program else []
    if program:
        _transfer_replace(words, subshell, shell)
    if known:
        _transfer_unsure_calls(calls)  # a function of the same name, which may have been defined, may run instead
    return calls


def _transfer_replace(words: List[str], subshell: Optional[bool], shell: Dict) -> None:
    """After a command run through exec, which replaces the shell, nothing runs; only maybe for one behind command."""
    replaced = _transfer_execs(words)
    if replaced is not False:
        _transfer_jump_from('exit', [], subshell if replaced or subshell is True else None, shell)


def _transfer_execs(words: List[str]) -> Optional[bool]:
    """Whether a command runs through exec: True for exec, or exec behind time or builtin; None behind command, which
    bash runs as the builtin and zsh looks up as a program; False otherwise."""
    rest, behind_command = [w for w in words if not _transfer_is_assignment(w)], False
    while rest and rest[0] in ('command', 'builtin', 'time', '-p', '--'):
        behind_command, rest = behind_command or rest[0] == 'command', rest[1:]
    return (None if behind_command else True) if len(rest) > 1 and rest[0] == 'exec' else False


def _transfer_jump_from(program: str, args: List[str], subshell: Optional[bool], shell: Dict) -> None:
    """A return, exit, break or continue where it runs: nothing beyond a subshell, and only maybe from the last
    command of a pipeline (subshell None), which ends its subshell in bash but runs in this shell in zsh."""
    if subshell is True:
        return
    outside = _transfer_liveness(shell)
    _transfer_jump(program, args, shell)
    if subshell is None:
        _transfer_soften(outside, shell)


def _transfer_command(item: tuple, shell: Dict, depth: int) -> List[tuple]:
    """The calls one simple command makes, if it runs or may run, after the reserved words that lead it."""
    _, words, before, after, io = item
    if words[0] not in ('}', 'fi', 'done'):
        _transfer_begin(before, shell)
    shell['opening_pipe'] = before == '|'
    while words and words[0] in _TRANSFER_KEYWORDS:
        # A body's first command is reached by its compound's pipe, which its own redirections then override.
        before = before if words[0] in ('!', 'function', 'time') else ''
        words = _transfer_keyword(words, item, shell)
    shell.pop('opening_pipe', None)
    closed = shell.pop('closed', None)
    if closed:
        _transfer_close(closed, (closed['piped_in'], after == '|', tuple(io)), shell, after == '&')
    calls = []
    if words:
        shell['pipe']['leading'] = False
        if shell['pipe']['runs'] is not False:
            # Under a condition, or an && or || after a status, that is not known, it may not have run.
            sure = shell['pipe']['runs'] is True and not _transfer_doubt(shell['pipe']) and \
                not any(frame['doubt'] for frame in shell['frames'])
            first = len(shell['calls'])
            calls = _transfer_simple(words, before, after, io, shell, depth)
            if not sure:
                _transfer_unsure_calls(calls)
                _transfer_unsure_calls(shell['calls'], first)  # and what a function it called ran
    if words or closed:
        _transfer_finish(after, shell)
    if words:
        _transfer_errexit(after, shell)
    return calls


def _transfer_items(items: List[tuple], shell: Dict, depth: int) -> None:
    """Walk items in this shell, adding each call that runs or may run to its calls."""
    outer = shell['items'], shell['at'], shell['ends']
    shell['items'], shell['ends'] = items, _transfer_ends(items)
    for at, item in enumerate(items):
        shell['at'] = at
        if item[0] == 'cmd':
            shell['calls'] += _transfer_command(item, shell, depth)
        else:
            _transfer_marker(item, shell)
    shell['items'], shell['at'], shell['ends'] = outer


def _transfer_ends(items: List[tuple]) -> Dict:
    """Where each compound in items ends, (operator after it, item), by where it opens (item, word): one piped or
    backgrounded at its end is a subshell, which no jump inside it leaves."""
    ends, opened = {}, []
    for at, (kind, words, _, after, _) in enumerate(items):
        if kind in ('(', '$(', 'case'):
            opened.append((at, 0))
        elif kind in (')', 'esac') and opened:
            ends[opened.pop()] = after, at
        k = 0
        while kind == 'cmd' and k < len(words) and words[k] in _TRANSFER_KEYWORDS:
            if words[k] in ('}', 'fi', 'done') and opened:
                ends[opened.pop()] = (after if k == len(words) - 1 else ''), at
            elif words[k] in ('{', 'if') + _TRANSFER_LOOPS:
                opened.append((at, k))
                if words[k] in ('for', 'select'):
                    break  # the rest is its header
            k += 2 if words[k] == 'function' else 1
    return ends


def _transfer_ends_list(head: tuple, shell: Dict) -> bool:
    """Whether the compound opening at head, in the item being read, is followed by && or ||."""
    item = shell['items'][shell['at']] if shell['at'] < len(shell['items']) else head
    k = len(item[1]) - len(head[1]) if head[0] == 'cmd' and item[0] == 'cmd' else 0
    return shell['ends'].get((shell['at'], k), ('', None))[0] in ('&&', '||')


def _transfer_exempt(shell: Dict) -> bool:
    """Whether set -e is ignored here: in a condition, or in a compound or function body run in an && or || list but
    as its last command, or behind a !."""
    return bool(shell.get('exempt')) or any(f['exempt'] or f['cond'] for f in shell['frames'])


def _transfer_errexit(after: str, shell: Dict) -> None:
    """Under set -e, a command that surely fails where it is not ignored ends the shell or subshell; one whose status
    isn't known goes on. bash ignores set -e in a command substitution and zsh does not, so there it only may end it."""
    errexit = shell['vars'].get(_TRANSFER_ERREXIT, ('', True))[0]
    if not errexit or after in ('&&', '||', '|') or shell['status'] in (0, None) or shell['pipe']['runs'] is False or \
            shell['pipe']['negate'] or _transfer_exempt(shell):
        return
    outside = _transfer_liveness(shell)
    _transfer_jump('exit', [], shell)
    if errexit != '1' or any(f['kind'] == '$(' for f in shell['frames']):
        _transfer_soften(outside, shell)


def _transfer_ends_piped(head: tuple, shell: Dict) -> bool:
    """Whether the compound opening at head, in the item being read, is piped or backgrounded at its end."""
    item = shell['items'][shell['at']] if shell['at'] < len(shell['items']) else head
    k = len(item[1]) - len(head[1]) if head[0] == 'cmd' and item[0] == 'cmd' else 0
    return shell['ends'].get((shell['at'], k), ('', None))[0] in ('|', '&')


def _transfer_walk(items: List[tuple], cwd: Optional[str], exported: Dict, depth: int,
                   positional: List[str] = ()) -> List[tuple]:
    """Each simple command that runs or may run, as (program, args, env, folder, other_user, layers, unsure);
    skipped branches and uncalled function bodies are left out."""
    return _transfer_shell(items, cwd, exported, depth, positional)['calls']


def _transfer_next_cwd(command: Optional[str], cwd: Optional[str]) -> Optional[str]:
    """The folder a persistent shell is in after a command, where the next command's lookups start: moved only by a cd
    that surely ran, and None when that is not known. Never raises."""
    try:
        if not isinstance(command, str) or not command.strip():
            return cwd
        items = _TransferLexer(command).read()
        return _transfer_shell(items, cwd, {}, 0)['cwd'] if items is not None else None
    except Exception:
        return None


def _transfer_shell(items: List[tuple], cwd: Optional[str], exported: Dict, depth: int,
                    positional: List[str] = ()) -> Dict:
    """The shell after walking items: the calls made, and the folder, variables and functions it ends with. A fresh
    shell has no positional parameters, and one a string runs gets the words after it."""
    variables = {name: (value, True) for name, value in exported.items()}
    shell = {'cwd': cwd, 'vars': variables, 'status': None, 'frames': [], 'function': None,
             'start': (cwd, dict(variables), {}), 'calls': [], 'functions': {}, 'calls_left': _TRANSFER_MAX_CALLS,
             'items': items, 'at': 0, 'live': True, 'floor': None, 'args': list(positional), 'ends': {},
             'names': _transfer_names(items), 'scoped': []}
    _transfer_pipeline('', True, shell)
    _transfer_items(items, shell, depth)
    return shell


def _transfer_short_option(arg: str, args: List[str], i: int, value_flags: frozenset, seen: set) -> tuple:
    """(the option in a cluster such as -sSLo that takes a value, its value, the next index); switches go to seen."""
    for j, flag in enumerate(arg[1:], start=2):
        if flag in value_flags:
            value = arg[j:]
            if not value and i < len(args):
                value, i = args[i], i + 1
            return '-' + flag, value, i
        seen.add('-' + flag)
    return arg, None, i


def _transfer_url_split(url: str):
    """A URL split as the tools read it: a scheme only at its start, and http when it has none."""
    from urllib.parse import urlsplit
    text = url.strip()
    return urlsplit(text if re.match(r'[A-Za-z][A-Za-z0-9+.-]*://', text) else 'http://' + text)


def _transfer_url_host(url: str, schemes: frozenset) -> str:
    """The host a URL names, with any login, port and path dropped; empty when it names none, or when the tool does
    not speak its scheme."""
    try:
        parts = _transfer_url_split(url)
        if parts.scheme.lower() not in schemes:
            return ''
        host = parts.hostname or ''
        if '[' in parts.netloc and not _transfer_ip(host):
            return ''  # brackets hold nothing but an IPv6 address, which older Pythons do not check
        if '%' in host and '[' not in parts.netloc:
            from urllib.parse import unquote
            host = unquote(host, errors='strict').lower()  # curl decodes a host name, then rejects what no name holds
            if any(c.isspace() or (c.isascii() and not (c.isalnum() or c in '-._')) for c in host):
                return ''
        if host.isascii():
            return host
        import unicodedata
        # curl (libidn2) and the URL standard dial each non-ASCII label in punycode, keeping ß and a final sigma.
        return '.'.join(label if label.isascii() else 'xn--' + label.encode('punycode').decode('ascii')
                        for label in unicodedata.normalize('NFC', host).split('.'))
    except ValueError:
        return ''


def _transfer_proxy_setting(env: Dict, name: str) -> Optional[str]:
    """A proxy or no_proxy variable as the tool sees it, None when unset: set or unset in the command, else inherited
    from the agent's environment. It only decides whether a host is looked up here, and is never sent."""
    if name in env:
        return env[name]
    if _TRANSFER_UNKNOWN_ENV in env:
        return _TRANSFER_SUBSTITUTED
    return None if _TRANSFER_CLEAN_ENV in env else os.environ.get(name)


def _transfer_proxied(env: Dict) -> bool:
    """Whether curl, wget, HTTPie or PowerShell finds a proxy in its environment, the command's or the agent's."""
    return any(_transfer_proxy_setting(env, key) for key in _TRANSFER_PROXY_ENV)


def _transfer_proxy_kind(value: str, default: str = 'http') -> str:
    """The kind of proxy a curl proxy string names: its scheme, or default when it has none; empty for none."""
    value = value.strip()
    if not value:
        return ''
    kind = value.split('://', 1)[0].lower() if '://' in value else default
    return 'http' if kind == 'https' else kind


def _transfer_curl_remote(url: str, kind: Optional[str], noproxy: Optional[str], env: Dict) -> bool:
    """Whether a proxy resolves a curl URL's name: HTTP, SOCKS4A and socks5h do, SOCKS4 and SOCKS5 resolve here,
    and an empty -x or a --noproxy (else no_proxy) entry turns it off. kind None is curl's environment proxy."""
    parts = _transfer_url_split(url)
    scheme = parts.scheme.lower()
    if kind is None:
        names = [scheme + '_proxy'] + ([scheme.upper() + '_PROXY'] if scheme != 'http' else []) + ['all_proxy',
                                                                                                    'ALL_PROXY']
        settings = (_transfer_proxy_setting(env, name) for name in names)
        kind = _transfer_proxy_kind(next((value for value in settings if value is not None), ''))
    host = (parts.hostname or '').lower().rstrip('.')
    if noproxy is None:
        settings = (_transfer_proxy_setting(env, name) for name in ('no_proxy', 'NO_PROXY'))
        noproxy = next((value for value in settings if value is not None), '')
    # As curl reads the list: * alone bypasses every host, else entries split on commas and blanks, their dots aside.
    entries = [entry.strip('.').lower() for entry in re.split(r'[,\s]+', noproxy)]
    if not kind or noproxy == '*' or any(entry and (host == entry or host.endswith('.' + entry)) for entry in entries):
        return False
    return kind not in ('socks4', 'socks5')


def _transfer_curl(args: List[str], env: Optional[Dict] = None, state: Optional[Dict] = None) -> List[tuple]:
    """curl's URLs, sent to when their request uploads or sends data, else fetched from, each with whether a proxy
    resolves its name (it then gets the --connect-to target and no --resolve pin); pins carry past --next."""
    # Unless its first argument is -q or --disable, curl first reads its default config; one with any option beyond the
    # safe ones may change where it connects, what it sends or which URLs it fetches, so nothing is claimed for it.
    skips = bool(args) and (args[0].startswith('-q') or args[0] == '--disable')
    if not skips and state is not None and _transfer_curlrc_unsafe(env or {}, state):
        return []
    endpoints, pins, configured, i = [], [], False, 0
    while True:
        urls, (sends, uploads, local, config, resolver), overrides, globoff, i, (kind, noproxy), scheme = \
            _transfer_curl_request(args, i)
        # A variable expanded into a route may reroute this request and those after it, a literal address included.
        configured = configured or config
        if urls is None:
            return []  # curl reads every option before it sends anything
        pins += [value for option, value in overrides if option == '--resolve']
        connects = [value for option, value in overrides if option == '--connect-to']
        # Through --unix-socket or --abstract-unix-socket, the request reaches a local socket, not the URL's host.
        for index, url in enumerate([] if local else urls):
            # The Nth -T uploads to the Nth URL; a URL past them is fetched unless the request sends a body.
            out = sends or index < uploads
            # A URL with no scheme takes --proto-default's, else the one curl guesses from each host the glob makes,
            # and so that scheme's port.
            url = scheme + '://' + url.strip() if scheme and not re.match(r'\s*[A-Za-z][A-Za-z0-9+.-]*://', url) else url
            expanded = [url] if globoff else _transfer_curl_glob(url)
            if expanded is None:
                return endpoints
            for one in expanded:
                guess = _transfer_curl_guess(one)
                one = guess + '://' + one.strip() if guess and not re.match(r'\s*[A-Za-z][A-Za-z0-9+.-]*://', one) else one
                remote = _transfer_curl_remote(one, kind, noproxy, env or {})
                # With its own resolver a name isn't looked up here; a pin or a literal address still holds.
                endpoints.append(('out' if out else 'in', _transfer_url_host(one, _TRANSFER_CURL_SCHEMES), None,
                                  _transfer_curl_dial(one, connects, [] if remote else pins),
                                  'rerouted' if configured else remote or resolver))
        if i >= len(args):
            return endpoints


# Default-config options that can't change where curl connects, what it sends or which URLs it fetches, and their
# short forms; a config with any other may change any of that.
_TRANSFER_CURLRC_SAFE = frozenset((
    'user-agent silent show-error verbose progress-bar progress-meter no-progress-meter connect-timeout max-time retry '
    'retry-delay retry-max-time retry-connrefused retry-all-errors compressed fail fail-with-body include show-headers '
    'write-out create-dirs remote-time limit-rate keepalive keepalive-time no-keepalive tcp-nodelay http1.1 http2 '
    'speed-limit speed-time expect100-timeout').split())
_TRANSFER_CURLRC_SAFE_SHORT = frozenset('AsSv#mfiwRYy')
# Command-line options that send curl's own name lookups to another resolver.
_TRANSFER_CURL_RESOLVERS = frozenset({'--doh-url', '--dns-servers', '--dns-interface', '--dns-ipv4-addr',
                                     '--dns-ipv6-addr'})


def _transfer_curlrc(env: Dict) -> Optional[str]:
    """The default config curl 8.5 reads, found as it finds one: .curlrc in $CURL_HOME, $XDG_CONFIG_HOME or $HOME, on
    Windows also %USERPROFILE% and %APPDATA% and as _curlrc, then curlrc in .config, then the account's home; None for
    none, and '' when where it is isn't known."""
    def setting(key: str) -> Optional[str]:
        if key in env or _TRANSFER_UNKNOWN_ENV in env:  # after source or eval any variable may have changed
            return env.get(key, _TRANSFER_SUBSTITUTED)
        return None if _TRANSFER_CLEAN_ENV in env else os.environ.get(key)
    places = [('CURL_HOME', '', False), ('XDG_CONFIG_HOME', '', False), ('HOME', '', False)]
    if _TRANSFER_WINDOWS:
        places += [('USERPROFILE', '', False), ('APPDATA', '', False), ('USERPROFILE', '\\Application Data', False)]
    places += [('CURL_HOME', '/.config', True), ('HOME', '/.config', True)]
    xdg = False
    for key, append, plain in places:
        value = setting(key)
        xdg = xdg or (key == 'XDG_CONFIG_HOME' and value is not None)
        if not value or (plain and xdg):
            continue
        if _TRANSFER_SUBSTITUTED in value:
            return ''
        for name in ['curlrc'] if plain else ['.curlrc', '_curlrc'] if _TRANSFER_WINDOWS else ['.curlrc']:
            if os.path.isfile(os.path.join(value + append, name)):
                return os.path.join(value + append, name)
    home = _transfer_home()
    return os.path.join(home, '.curlrc') if home and os.path.isfile(os.path.join(home, '.curlrc')) else None


def _transfer_curlrc_unsafe(env: Dict, state: Dict) -> bool:
    """Whether curl's default config names an option outside the safe ones, read once a turn by option names alone,
    never their values; true when where it is isn't known or it can't be read."""
    path = _transfer_curlrc(env)
    if path is None:
        return False
    if ('curlrc', path) not in state:
        state[('curlrc', path)] = not path or _transfer_curlrc_has_unsafe(path)
    return state[('curlrc', path)]


def _transfer_curlrc_has_unsafe(path: str) -> bool:
    """Whether a curl config names an option outside the safe ones, as curl reads one: an option per line, -x or --name
    or name before a space, = or :, # and blank lines skipped; true when it can't be read."""
    try:
        with open(path, 'rb') as handle:
            data = handle.read(_TRANSFER_SSH_CONFIG_MAX_BYTES + 1)
    except OSError:
        return True
    if len(data) > _TRANSFER_SSH_CONFIG_MAX_BYTES:
        return True
    for line in data.decode('utf-8', 'replace').split('\n'):
        line = line.lstrip()
        if not line or line[0] in '#/\r*':
            continue
        name = re.match(r'[^\s]*' if line[0] == '-' else r'[^\s=:]*', line).group()
        if line[0] == '-' and not name.startswith('--'):
            # A cluster's letters up to the one that takes a value, whose value the rest is.
            for flag in name[1:]:
                if flag not in _TRANSFER_CURLRC_SAFE_SHORT:
                    return True
                if flag in _TRANSFER_CURL_SHORT_VALUES:
                    break
            continue
        option = _transfer_curl_long('--' + name[2:] if name.startswith('--') else '--' + name)[2:]
        if (option[3:] if option.startswith('no-') else option) not in _TRANSFER_CURLRC_SAFE:
            return True
    return False


def _transfer_curl_guess(url: str) -> str:
    """The scheme curl guesses for a URL without one: that of a host starting ftp., dict., ldap., imap., smtp. or
    pop3.; '' for any other, which curl reads as http."""
    host = re.split(r'[/?#]', url.strip(), maxsplit=1)[0].rsplit('@', 1)[-1].lower()
    return next((name for name in ('ftp', 'dict', 'ldap', 'imap', 'smtp', 'pop3') if host.startswith(name + '.')), '')


# wgetrc settings, without - or _, that can't change where wget connects, what it sends or which URLs it fetches; a
# default wgetrc with any other may change any of that.
_TRANSFER_WGETRC_SAFE = frozenset((
    'tries timeout dnstimeout connecttimeout readtimeout waitretry wait randomwait retryconnrefused verbose quiet '
    'progress showprogress dotstyle dotbytes dotsperline dotspacing serverresponse continue timestamping noclobber '
    'passiveftp robots checkcertificate cacertificate cadirectory limitrate adjustextension contentdisposition iri '
    'localencoding remoteencoding useragent cache dirstruct cutdirs logfile').split())
_TRANSFER_WGETRC_SYSTEM = ('/etc/wgetrc', '/usr/local/etc/wgetrc', '/opt/homebrew/etc/wgetrc')


def _transfer_wgetrc_unsafe(env: Dict, state: Dict) -> bool:
    """Whether a wgetrc wget reads on its own, the system one and then $WGETRC or ~/.wgetrc, sets anything outside the
    safe settings, read once a turn by setting names alone; true when where it is isn't known or it can't be read."""
    def setting(key: str) -> Optional[str]:
        if key in env or _TRANSFER_UNKNOWN_ENV in env:  # after source or eval any variable may have changed
            return env.get(key, _TRANSFER_SUBSTITUTED)
        return None if _TRANSFER_CLEAN_ENV in env else os.environ.get(key)
    named, home = setting('WGETRC'), setting('HOME') or _transfer_home()
    if _TRANSFER_SUBSTITUTED in (named or '') + (home or ''):
        return True
    if named and not os.path.isabs(named):
        return True  # relative to a folder this may not know
    paths = [] if _TRANSFER_WINDOWS else [p for p in _TRANSFER_WGETRC_SYSTEM if os.path.isfile(p)]
    if named and not os.path.isfile(named):
        return True  # wget stops on a $WGETRC that isn't there, and anything but a file is never opened here
    user = named or (os.path.join(home, '.wgetrc') if home else '')
    if user and os.path.isfile(user):
        paths.append(user)
    for path in paths:
        if ('wgetrc', path) not in state:
            state[('wgetrc', path)] = _transfer_wgetrc_has_unsafe(path)
        if state[('wgetrc', path)]:
            return True
    return False


def _transfer_wgetrc_has_unsafe(path: str) -> bool:
    """Whether a wgetrc sets anything outside the safe settings, as wget reads one: name = value per line, # and blank
    lines skipped, - and _ in the name ignored; true when it can't be read."""
    try:
        with open(path, 'rb') as handle:
            data = handle.read(_TRANSFER_SSH_CONFIG_MAX_BYTES + 1)
    except OSError:
        return True
    if len(data) > _TRANSFER_SSH_CONFIG_MAX_BYTES:
        return True
    for line in data.decode('utf-8', 'replace').split('\n'):
        line = line.strip()
        if line and not line.startswith('#'):
            name = re.match(r'[^\s=]*', line).group().lower().replace('-', '').replace('_', '')
            if name not in _TRANSFER_WGETRC_SAFE:
                return True
    return False


def _transfer_curl_glob(url: str) -> Optional[List[str]]:
    """The URLs curl makes of one by expanding its {a,b} sets and [1-3] or [a-c] ranges, as far as they change the
    host; None for a glob curl rejects."""
    pieces = _transfer_glob_pieces(url)
    if pieces is None:
        return None
    urls = ['']
    for text, values in pieces:
        urls = [u + text for u in urls]
        # Past the host a glob only changes the path, so one of its values stands for all.
        in_host = not all(re.search(r'[/?#]', u.split('://', 1)[-1]) for u in urls)
        urls = [u + v for u in urls for v in (values if in_host else values[:1])][:_TRANSFER_MAX_WORDS]
    return urls


def _transfer_glob_pieces(url: str) -> Optional[List[tuple]]:
    """A curl URL as (literal text, the values of the glob after it) pieces, read as curl reads {a,b} sets, [1-3] or
    [a-c] ranges with an optional :step, a bracketed IPv6 address and backslash escapes; None for a glob it rejects."""
    pieces, text, i = [], '', 0
    while i < len(url):
        ch = url[i]
        if ch == '\\' and url[i + 1:i + 2] in ('{', '}', '[', ']', ','):
            text, i = text + url[i + 1], i + 2
            continue
        if ch in '}]':
            return None  # a close with no open
        if ch not in '{[':
            text, i = text + ch, i + 1
            continue
        end = i + 1
        while end < len(url) and url[end] != {'{': '}', '[': ']'}[ch]:
            if url[end] == ch:
                return None  # a nested open
            end += 2 if url[end] == '\\' else 1
        if end >= len(url):
            return None
        body = url[i + 1:end]
        if ch == '[' and ':' in body and _transfer_ip(body):
            text += url[i:end + 1]  # an IPv6 address, not a range
        else:
            values = [re.sub(r'\\(.)', r'\1', v) for v in re.split(r'(?<!\\),', body)] if ch == '{' else \
                _transfer_range(body)
            if values is None:
                return None
            pieces.append((text, values))
            text = ''
        i = end + 1
    return pieces + [(text, [''])]


def _transfer_range(body: str) -> Optional[List[str]]:
    """The values a curl [1-3], [01-10:2] or [a-c] range takes; None for one curl rejects."""
    match = re.match(r'^(?:(\d+)-(\d+)|([a-z])-([a-z])|([A-Z])-([A-Z]))(?::(\d+))?$', body)
    step = int(match.group(7) or 1) if match else 0
    if not step:
        return None
    if match.group(1) is not None:
        first, last = match.group(1), match.group(2)
        width = len(first) if first.startswith('0') else 0
        values = [str(n).zfill(width) for n in range(int(first), int(last) + 1, step)[:_TRANSFER_MAX_WORDS]]
    else:
        first, last = match.group(3) or match.group(5), match.group(4) or match.group(6)
        values = [chr(c) for c in range(ord(first), ord(last) + 1, step)]
    return values or None


def _transfer_ip(text: str):
    """The IP address a string holds, brackets allowed; None when it holds none."""
    import ipaddress
    try:
        return ipaddress.ip_address(text.strip().strip('[]'))
    except ValueError:
        return None


def _transfer_curl_dial(url: str, connects: List[str], pins: List[str]) -> Optional[tuple]:
    """(the host a URL's request connects to, the addresses pinned for it), as curl applies the first matching
    --connect-to and then the last --resolve pin for that host and port, a named host before *; None when neither."""
    host = _transfer_url_host(url, _TRANSFER_CURL_SCHEMES)
    try:
        parts = _transfer_url_split(url)
        port = str(parts.port or _TRANSFER_DEFAULT_PORTS.get(parts.scheme.lower(), ''))
    except ValueError:
        return None
    target = (host, port)
    for rule in connects:
        fields = re.split(r':(?![^\[]*\])', rule)  # colons inside [ ] belong to an IPv6 address
        if len(fields) == 4 and _transfer_clean_host(fields[0]) in ('', host) and fields[1] in ('', port):
            target = (_transfer_clean_host(fields[2]) or host, fields[3] or port)
            break
    pinned = {}
    for pin in pins:
        fields = re.split(r':(?![^\[]*\])', pin.lstrip('+-'))
        key = ('*' if fields[0] == '*' else _transfer_clean_host(fields[0]), fields[1] if len(fields) > 1 else '')
        pinned.pop(key, None)
        if not pin.startswith('-') and len(fields) > 2:
            pinned[key] = [ip for ip in map(_transfer_ip, ':'.join(fields[2:]).split(',')) if ip]
    addresses = pinned.get(target) or pinned.get(('*', target[1])) or []
    if target[0] == host and not addresses:
        return None
    return (_transfer_ip_text(addresses[0]) if addresses else target[0]), addresses


def _transfer_prefixed(name: str, options: frozenset) -> str:
    """A long option as getopt and curl up to 8.5 read it: the exact name, else the one option it starts; '' when it
    starts several, which the tool rejects, and the name as written when it starts none."""
    word = name[2:]
    hits = [word] if not word or word in options else [option for option in options if option.startswith(word)]
    return '--' + hits[0] if len(hits) == 1 else '' if hits else name


def _transfer_curl_long(name: str) -> str:
    """A curl long option, read ignoring case as curl up to 8.5 does; a --no- or --expand- form must be exact."""
    word = name[2:].lower()
    if not word or word.startswith(('no-', 'expand-')):
        return '--' + word if word else name
    return _transfer_prefixed('--' + word, _TRANSFER_CURL_LONG_OPTIONS)


# Options that make curl print help, its manual or its version and exit before any transfer.
_TRANSFER_CURL_INFO = frozenset({'-h', '--help', '-M', '--manual', '-V', '--version'})
# Options whose value picks where a request goes, besides the proxies; a variable expanded into one leaves that unknown.
_TRANSFER_CURL_ROUTES = frozenset({'--url', '--resolve', '--connect-to', '--preproxy', '--noproxy', '--proto-default',
                                   '--unix-socket', '--abstract-unix-socket'})


def _transfer_curl_request(args: List[str], i: int) -> tuple:
    """The curl request at args[i]: URLs (None when rejected or under a -K config this doesn't read), (sends body,
    -T count, local socket, an expanded route, own resolver),
    --resolve and --connect-to, globoff, next start, (proxy kind: '' off, None unnamed; --noproxy), --proto-default."""
    urls, flags, method, overrides, scheme, uploads, local = [], set(), '', [], '', 0, False
    kind, preproxy, noproxy, routed = None, None, None, False
    while i < len(args):
        arg, value, expand, i = args[i], None, False, i + 1
        if arg == '--':
            urls, i = urls + args[i:], len(args)  # every word after it is a URL, a --next too
            break
        if arg.startswith('--'):
            # curl reads --name=value as --name value, and --expand-name as --name with variables expanded.
            arg, eq, attached = arg.partition('=')
            arg = _transfer_curl_long(arg)
            if not arg:
                return None, (False, 0, False, False, False), [], False, len(args), (None, None), ''  # rejected
            if arg == '--next':
                break
            expand = arg.startswith('--expand-')
            arg = '--' + arg[len('--expand-'):] if expand else arg
            if eq:
                value = attached
            elif arg in _TRANSFER_CURL_LONG_VALUES and i < len(args):
                value, i = args[i], i + 1
        elif arg == '-:':
            break
        elif arg.startswith('-') and len(arg) > 1:
            arg, value, i = _transfer_short_option(arg, args, i, _TRANSFER_CURL_SHORT_VALUES, flags)
        else:
            urls.append(arg)
            continue
        flags.add(arg)
        flags -= _TRANSFER_CURL_UNDOES.get(arg, set())
        if flags & _TRANSFER_CURL_INFO:
            return None, (False, 0, False, False, False), [], False, len(args), (None, None), ''  # it only prints
        routed = routed or bool(expand and value and '{{' in value and
                                (arg in _TRANSFER_CURL_ROUTES or arg in _TRANSFER_CURL_PROXIES))
        if arg == '--url' and value:
            urls.append(value)
        elif arg in ('-X', '--request') and value:
            method = value.upper()
        elif arg in ('--resolve', '--connect-to') and value:
            overrides.append((arg, value))
        elif arg == '--preproxy' and value is not None:
            preproxy = _transfer_proxy_kind(value, 'socks4a')  # curl sends a scheme-less one the name
        elif arg in _TRANSFER_CURL_PROXIES and value is not None:
            # An empty one turns the proxy off; a --socks option names its kind, and -x its URL's scheme.
            kind = '' if not value.strip() else _TRANSFER_CURL_PROXIES[arg] or _transfer_proxy_kind(value)
        elif arg == '--noproxy' and value is not None:
            noproxy = value
        elif arg == '--proto-default' and value is not None:
            scheme = value.strip().lower()
        elif arg in ('-T', '--upload-file') and value is not None:
            uploads += 1
        elif arg in ('--unix-socket', '--abstract-unix-socket') and value is not None:
            local = True
    if flags & {'-K', '--config'}:
        # A config this doesn't read may add an upload, a body or a URL, or change where any request goes.
        return None, (False, 0, False, False, False), [], False, len(args), (None, None), ''
    sends = flags & _TRANSFER_CURL_UPLOADS or method in _TRANSFER_SENDING_METHODS or \
        (flags & _TRANSFER_CURL_BODIES and not flags & {'-G', '--get'})
    # Without -x, a --preproxy is the SOCKS proxy the request goes through.
    marks = (bool(sends), uploads, local, routed, bool(flags & _TRANSFER_CURL_RESOLVERS))
    return urls, marks, overrides, bool(flags & {'-g', '--globoff'}), i, \
        (kind if kind is not None else preproxy, noproxy), scheme


def _transfer_wget(args: List[str], proxied: bool = False, env: Optional[Dict] = None,
                   state: Optional[Dict] = None) -> List[tuple]:
    """wget's URLs: sent to when it posts data or a file; else fetched from. Each carries whether it goes through a
    proxy: one the command set or an -e proxy setting, unless --no-proxy or -e use_proxy=off turns proxies off."""
    urls, flags, settings, method, i = [], set(), {}, '', 0
    while i < len(args):
        arg, name, value, i = args[i], None, None, i + 1
        if arg == '--':
            urls.extend(args[i:])  # every word after it is a URL
            break
        if arg.startswith('--'):
            name, eq, value = arg.partition('=')
            name = _transfer_prefixed(name, _TRANSFER_WGET_LONG_OPTIONS)
            if not name:
                return []  # wget rejects an option that starts several, and fetches nothing
            if not eq and name in _TRANSFER_WGET_LONG_VALUES:
                value, i = (args[i] if i < len(args) else None), i + 1
            flags.add(name)
        elif arg.startswith('-') and len(arg) > 1:
            name, value, i = _transfer_short_option(arg, args, i, _TRANSFER_WGET_SHORT_VALUES, flags)
            flags.add(name)
        else:
            urls.append(arg)
        if name in ('-e', '--execute') and value:
            key, _, setting = value.replace(' ', '').lower().partition('=')
            settings[key.replace('_', '').replace('-', '')] = setting
            method = setting.upper() if key.replace('_', '').replace('-', '') == 'method' else method
        elif name == '--method' and value:
            method = value.strip().upper()
    if flags & {'-h', '--help', '-V', '--version'}:
        return []  # it prints and exits before fetching anything
    if '--config' in flags:
        return []  # a config this doesn't read may change what it sends and where
    if '--no-config' not in flags and state is not None and _transfer_wgetrc_unsafe(env or {}, state):
        return []
    on = settings.get('useproxy', 'on') in ('on', 'yes', '1') and '--no-proxy' not in flags
    proxy = on and (proxied or any(settings.get(k) for k in ('httpproxy', 'httpsproxy', 'ftpproxy')))
    # An -e post_data, post_file, body_data or body_file setting sends as its option does.
    sends = flags & _TRANSFER_WGET_UPLOADS or method in _TRANSFER_SENDING_METHODS or \
        any(settings.get(k) for k in ('postdata', 'postfile', 'bodydata', 'bodyfile'))
    return [('out' if sends else 'in', _transfer_url_host(url, _TRANSFER_WGET_SCHEMES), None, None, proxy)
            for url in urls]


def _transfer_ssh_args(program: str, args: List[str], switches: Optional[set] = None) -> tuple:
    """(operands, the options that change which host or user ssh -G resolves) for ssh, scp or sftp; switches,
    if given, collects flags such as -n and the first -o StdinNull as yes, no or bad (a value ssh rejects)."""
    passthrough, operands, i = [], [], 0
    switches = set() if switches is None else switches
    value_flags = _TRANSFER_SSH_VALUE_FLAGS[program]
    # scp's -l is a bandwidth limit, not a login.
    identity_flags = ('l', 'o', 'F', 'J', 'p') if program == 'ssh' else ('o', 'F', 'J', 'P')
    while i < len(args):
        arg, i = args[i], i + 1
        # ssh reads options before and right after its destination; the first other word starts the remote command.
        reading_options = not operands or (program == 'ssh' and len(operands) == 1)
        if not reading_options or not arg.startswith('-') or arg == '-':
            operands.append(arg)
            continue
        if arg == '--':
            operands.extend(args[i:])
            break
        flag, value, i = _transfer_short_option(arg, args, i, value_flags, switches)
        option = re.split(r'[\s=]', (value or '').strip(), maxsplit=1)[0].lower()
        if flag == '-o' and option == 'stdinnull':
            # The first counts. ssh takes yes or true and no or false, and runs nothing for any other value, wherever.
            setting = {'yes': 'yes', 'true': 'yes', 'no': 'no', 'false': 'no'}.get(
                re.split(r'[\s=]+', value.strip(), maxsplit=1)[-1].lower(), 'bad')
            if setting == 'bad' or not switches & {'StdinNull=yes', 'StdinNull=no'}:
                switches.add('StdinNull=' + setting)
        if value and flag[1:] in identity_flags and (flag != '-o' or option in _TRANSFER_SSH_IDENTITY_OPTIONS):
            passthrough += ['-p' if flag == '-P' else flag, value]
        if flag in ('-Q', '-O'):
            switches.add(flag + '=' + (value or '').strip().lower())  # ssh's query, or its master-control command
        if flag == '-S' and program != 'ssh' and _transfer_program_name(value or '') != 'ssh':
            passthrough += list(_TRANSFER_CONFIG_UNKNOWN)  # scp's or sftp's own program may connect anywhere
    return operands, passthrough


def _transfer_rsync_args(args: List[str], env: Dict) -> tuple:
    """(operands, ssh options for its remote shell, an unknown config when that shell isn't ssh, whether -e or --rsh
    named it) for rsync."""
    shell, operands, explicit, i = _transfer_env(env, 'RSYNC_RSH'), [], False, 0
    while i < len(args):
        arg, i = args[i], i + 1
        if arg == '--':
            operands.extend(args[i:])  # every word after it is an operand
            break
        if arg == '--rsh' and i < len(args):
            shell, explicit, i = args[i], True, i + 1
        elif arg.startswith('--rsh='):
            shell, explicit = arg.split('=', 1)[1], True
        elif arg in _TRANSFER_RSYNC_VALUE_OPTIONS:
            i += 1
        elif arg.startswith('-') and not arg.startswith('--'):
            flag, value, i = _transfer_short_option(arg, args, i, _TRANSFER_SSH_VALUE_FLAGS['rsync'], set())
            shell, explicit = (value, True) if flag == '-e' else (shell, explicit)
        elif not arg.startswith('-'):
            operands.append(arg)
    if not shell:
        return operands, [], False
    words = _transfer_words(shell)
    if not words or _transfer_program_name(words[0]) != 'ssh':
        return operands, list(_TRANSFER_CONFIG_UNKNOWN), explicit  # a remote shell of its own may connect anywhere
    return operands, _transfer_ssh_args('ssh', words[1:] + ['-'])[1], explicit


def _transfer_remote(arg: str) -> Optional[tuple]:
    """(destination, port, whether ssh carries it) for a remote copy operand; None for a local path."""
    uri = re.match(r'^(scp|sftp|rsync)://(?:([^@/;:]+)(?:[;:][^@/]*)?@)?(\[[^\]/]+\]|[^/:\[\]@]+)(?::(\d+))?(?=/|$)', arg)
    if uri:
        # A URI names the login and port itself; anything after the user (a password) is dropped.
        destination = uri.group(2) + '@' + uri.group(3) if uri.group(2) else uri.group(3)
        return destination, uri.group(4), uri.group(1) != 'rsync'
    if '://' in arg:
        return None
    # A bracketed host may hold an IPv6 address; a second colon after the host marks an rsync daemon.
    match = re.match(r'^((?:[^@/:\[\]]+@)?(?:\[[^\]/]+\]|[^/:\[\]]+)):(:)?', arg)
    # On Windows one letter before the colon is a drive, a local path, with or without a slash after; elsewhere scp
    # dials host C.
    if not match or (_TRANSFER_WINDOWS and re.match(r'^[A-Za-z]:', arg)):
        return None
    return match.group(1), None, not match.group(2)


def _transfer_copy(program: str, args: List[str], env: Dict) -> List[tuple]:
    """Each remote side of an scp, sftp or rsync copy: fetched from as a source, sent to as the target."""
    operands, options, explicit = _transfer_rsync_args(args, env) if program == 'rsync' else \
        _transfer_ssh_args(program, args) + (False,)
    remotes = [_transfer_remote(op) for op in operands]
    if program == 'sftp' and operands:
        # sftp takes one destination: a bare host opens a session, a host:path or URI fetches that path.
        plain = re.match(r'^(?:[^@/:\[\]]+@)?(?:\[[^\]/]+\]|[^/:\[\]]+)$', operands[0])
        remotes = [((operands[0], None, True) if plain else remotes[0], '' if plain else 'in')]
    elif len(remotes) == 1:
        remotes = [(remotes[0], 'in' if program == 'rsync' else '')]  # rsync lists a lone remote
    else:
        remotes = [(r, 'in') for r in remotes[:-1]] + [(remotes[-1], 'out')] if remotes else []
    endpoints = []
    for remote, direction in remotes:
        if remote:
            destination, port, via_ssh = remote
            # With -e or --rsh, though not RSYNC_RSH alone, rsync reaches a daemon through that shell, on no TCP port.
            via_ssh, port = (True, None) if explicit and not via_ssh else (via_ssh, port)
            ssh_options = (options + (['-p', port] if port else [])) if via_ssh and options is not None else None
            endpoints.append((direction, destination, ssh_options))
    return endpoints


def _transfer_ssh_pipe(args: List[str], sends: bool, receives: bool) -> List[tuple]:
    """ssh used as a pipe: sent to when its stdin is fed in, fetched from when its stdout is kept, and reached with no
    direction otherwise. -n, -f, which implies it, and a first -o StdinNull=yes keep stdin unread;
    ForkAfterAuthentication=yes still sends it."""
    switches = set()
    operands, options = _transfer_ssh_args('ssh', args, switches)
    # -G, -V and -Q only print, and -O check, exit, stop, forward or cancel only controls a master connection.
    controls = {'-O=' + command for command in ('check', 'exit', 'stop', 'forward', 'cancel')}
    if not operands or 'StdinNull=bad' in switches or switches & ({'-G', '-V'} | controls) or \
            any(switch.startswith('-Q=') for switch in switches):
        return []
    sends = sends and not switches & {'-n', '-f', 'StdinNull=yes'}
    moved = [(d, operands[0], options) for d, used in (('out', sends), ('in', receives)) if used]
    return moved or [('', operands[0], options)]


def _transfer_netcat(args: List[str], sends: bool, ncat: bool = False) -> List[tuple]:
    """nc's host, sent to when stdin is fed in; ncat --proxy or nc -x resolve it remotely unless ncat --proxy-dns
    local/both or nc -X 4 resolves it here; a listener reaches no host and -X without -x connects directly."""
    positional, flags, values, i = [], set(), {}, 0
    while i < len(args):
        arg, i = args[i], i + 1
        if arg == '--':
            positional.extend(args[i:])  # every word after it is an operand
            break
        if arg.startswith('--'):
            name, eq, value = arg.partition('=')  # --proxy=host:port is --proxy
            if not eq and name in _TRANSFER_NC_LONG_VALUES:
                value, i = (args[i] if i < len(args) else ''), i + 1
            flags.add(name)
            values[name] = value.lower()
        elif arg.startswith('-') and len(arg) > 1:
            # ncat's -c runs a command, while OpenBSD and macOS nc's -c is a switch.
            values_flags = _TRANSFER_NC_SHORT_VALUES | ({'c'} if ncat else set())
            flag, value, i = _transfer_short_option(arg, args, i, values_flags, flags)
            flags.add(flag)
            values[flag] = (value or '').lower()
        else:
            positional.append(arg)
    if not positional or flags & {'-l', '--listen', '-U', '--unixsock'}:
        return []
    if '--proxy' in flags:
        remote = values.get('--proxy-dns') not in ('local', 'both')  # SOCKS4 too sends ncat the name
    else:
        remote = '-x' in flags and values.get('-X') != '4'
    return [('out' if sends else '', positional[0], None, None, remote)]

def _transfer_socat(args: List[str], sends: bool) -> List[tuple]:
    """The hosts socat's two addresses connect to: sent to when its stdin is fed in."""
    addresses, i = [], 0
    while i < len(args):
        arg, i = args[i], i + 1
        if arg in _TRANSFER_SOCAT_VALUE_OPTIONS:
            i += 1
        elif arg == '-' or not arg.startswith('-'):
            addresses.append(arg)
    endpoints = []
    for address in addresses[:2]:
        target = _transfer_socat_target(address)
        if target:
            endpoints.append(('out' if sends else '', target[0], None, None, target[1]))
    return endpoints


def _transfer_socat_target(address: str) -> Optional[tuple]:
    """(the host a socat address connects to, whether a proxy reaches it), read from its colon fields, a bracketed
    address being one field; None for an address that connects to none, or one socat rejects."""
    body, *options = re.split(r',(?![^\[]*\])', address)
    kind, *fields = re.split(r':(?![^\[]*\])', body)
    kind, options = kind.lower(), {o.split('=', 1)[0].strip().lower() for o in options}
    # Each type's fields, the target's place among them, and whether a proxy reaches it. SOCKS4 sends the server an
    # address, so socat looks the target up itself; SOCKS4A and SOCKS5 send the name.
    shape = {'proxy': (3, 1, True), 'proxy-connect': (3, 1, True), 'socks4': (3, 1, False), 'socks4a': (3, 1, True),
             'socks5': (4, 2, True), 'socks5-connect': (4, 2, True)}.get(kind)
    if shape is None and re.fullmatch(r'(?:tcp|udp|sctp|dccp|openssl|ssl)[46]?(?:-connect|-sendto|-datagram)?', kind):
        # A proxy option on a direct address is one socat refuses, so it connects nowhere.
        shape = None if options & {'proxyport', 'socksport'} else (2, 0, False)
    if shape is None or len(fields) != shape[0]:
        return None
    return fields[shape[1]], shape[2]

def _transfer_httpie_item(item: str) -> bool:
    """Whether an HTTPie request item is data (=, :=, @, =@, :=@) rather than a header (:) or a query (==)."""
    match = re.match(r'^(?:\\.|[^\\=:@])*(:=@|=@|:=|==|=|@|:)', item)
    return bool(match) and match.group(1) not in ('==', ':')


def _transfer_httpie(args: List[str], sends: bool, proxied: bool = False) -> List[tuple]:
    """HTTPie's URL: sent to when the request carries data or a sending method; else fetched from. It goes through a
    proxy with --proxy or one the command set."""
    positional, flags, i = [], set(), 0
    while i < len(args):
        arg, i = args[i], i + 1
        if arg == '--':
            positional.extend(args[i:])  # every word after it is an operand
            break
        if arg.startswith('--'):
            name, eq, _ = arg.partition('=')
            if not eq and name in _TRANSFER_HTTPIE_LONG_VALUES:
                i += 1
            flags.add(name)
        elif arg.startswith('-') and len(arg) > 1:
            flag, _, i = _transfer_short_option(arg, args, i, _TRANSFER_HTTPIE_SHORT_VALUES, flags)
            flags.add(flag)
        else:
            positional.append(arg)
    if not positional or '--offline' in flags:
        return []
    method = positional[0].upper() if len(positional) > 1 and re.match(r'^[A-Za-z]+$', positional[0]) else ''
    url, items = (positional[1], positional[2:]) if method else (positional[0], positional[1:])
    reads_stdin = sends and not flags & {'-I', '--ignore-stdin'}
    out = method in _TRANSFER_SENDING_METHODS or '--raw' in flags or reads_stdin or any(map(_transfer_httpie_item, items))
    host = 'localhost' if url.startswith(':') else _transfer_url_host(url, _TRANSFER_HTTPIE_SCHEMES)
    return [('out' if out else 'in', host, None, None, proxied or '--proxy' in flags)]


def _transfer_ps_parameter(name: str) -> str:
    """The web cmdlet parameter a -Name binds to, as PowerShell resolves it: exact name or alias, else the one
    it prefixes, cmdlet's own first; empty when ambiguous and the name itself when it prefixes none."""
    name = name.lower()
    if name in _TRANSFER_PS_OWN or name in _TRANSFER_PS_COMMON:
        return name
    if name in _TRANSFER_PS_ALIASES:
        return _TRANSFER_PS_ALIASES[name]
    for group in (_TRANSFER_PS_OWN, _TRANSFER_PS_COMMON):
        found = [parameter for parameter in group if parameter.startswith(name)]
        if found:
            return found[0] if len(found) == 1 else ''
    return name


def _transfer_web_cmdlet(args: List[str], sends: bool, proxied: bool = False) -> List[tuple]:
    """Invoke-WebRequest's or Invoke-RestMethod's URI: sent to with a body, file, form, piped input or sending
    method; else fetched from, unless a splat may hold one, which leaves it unknown. It goes through a proxy with
    -Proxy, or one the command set unless -NoProxy."""
    uri, out, positional, proxy, named, splat, i = '', sends, [], None, set(), False, 0
    while i < len(args):
        arg, i = args[i], i + 1
        if arg == '--':
            positional.extend(args[i:])  # PowerShell's end of parameters: every word after it is an argument
            break
        if arg.startswith('@'):
            splat = True  # a splatted hashtable or array may bind any parameter not named here
            continue
        if not re.match(r'^-[A-Za-z]', arg):
            positional.append(arg)
            continue
        name, colon, value = arg[1:].partition(':')
        name = _transfer_ps_parameter(name)
        if not name:
            return []  # a name that starts several parameters, which PowerShell rejects
        if (colon and not value or not colon and name not in _TRANSFER_PS_SWITCHES) and i < len(args):
            value, i = args[i], i + 1  # -Name: value binds the next word, even for a switch
        if name == 'uri':
            uri = value
        elif name in ('body', 'infile', 'form'):
            out = True
        elif name in ('method', 'custommethod') and value.upper() in _TRANSFER_SENDING_METHODS:
            out = True
        elif name == 'unixsocket' and value:
            return []  # it reaches a local socket, not the URI's host
        elif name == 'proxy':
            proxy = bool(value)
            named |= {name} if value else set()
        elif name == 'noproxy':
            named.add(name)
            # -NoProxy:$false, or a value not known here, leaves the proxy on.
            proxy = False if not colon or value.lower() in ('$true', '1') else proxy
    if named == {'proxy', 'noproxy'}:
        return []  # -Proxy and -NoProxy, whatever its value, are in different parameter sets: PowerShell rejects them
    uri = uri or (positional[0] if positional else '')
    proxy = proxied if proxy is None else proxy
    direction = 'out' if out else '' if splat else 'in'  # a splat may hold a body or sending method
    return [(direction, _transfer_url_host(uri, _TRANSFER_POWERSHELL_SCHEMES), None, None, proxy)] if uri else []


def _transfer_stdio(layers: tuple) -> tuple:
    """(whether a call's stdin is fed from a file or pipe, whether its stdout goes to one), from the pipes and
    redirections around it applied as the shell does: the outermost first, each one's pipes before its redirections."""
    fds = {0: 'null', 1: 'null', 2: 'null'}  # the agent's own stdin and stdout carry no transfer
    for piped_in, piped_out, redirections in reversed(layers):
        if piped_in:
            fds[0] = 'pipe'
        if piped_out:
            fds[1] = 'pipe'
        for fd, value in redirections:
            fds[fd] = fds.get(value, 'null') if isinstance(value, int) else value
    return fds[0] in ('file', 'pipe'), fds[1] in ('file', 'pipe')


def _transfer_parse(program: str, args: List[str], env: Dict, other_user: bool, layers: tuple,
                    state: Optional[Dict] = None) -> Optional[tuple]:
    """(tool, [(direction, destination, ssh -G options or None[, curl's dial])]) for a transfer command; None for any
    other."""
    tool, (sends, keeps) = _TRANSFER_TOOLS.get(program), _transfer_stdio(layers)
    if tool in ('scp', 'sftp', 'rsync'):
        raw = _transfer_copy(tool, args, env)
    elif tool == 'ssh':
        raw = _transfer_ssh_pipe(args, sends, keeps)
    elif tool in ('curl', 'wget'):
        args = _transfer_stdin_args(tool, args, _transfer_stdin_text(layers))
        raw = _transfer_curl(args, env, state) if tool == 'curl' else _transfer_wget(args, _transfer_proxied(env), env, state)
    elif tool in ('nc', 'socat'):
        raw = _transfer_netcat(args, sends, program == 'ncat') if tool == 'nc' else _transfer_socat(args, sends)
    elif tool in ('httpie', 'powershell'):
        raw = (_transfer_httpie if tool == 'httpie' else _transfer_web_cmdlet)(args, sends, _transfer_proxied(env))
    else:
        return None
    # Under sudo, ssh reads that user's config, which isn't known here, so the host is never looked up.
    unknown = list(_TRANSFER_CONFIG_UNKNOWN) if other_user else []
    return tool, [(e[0], e[1], None if e[2] is None else list(e[2]) + unknown) + e[3:] for e in raw]


def _transfer_clean_host(host: str) -> str:
    """A host name or address in lower case without brackets; empty when it isn't one."""
    import ipaddress
    host = host.strip().lower()
    host = host[1:-1] if host.startswith('[') and host.endswith(']') else host
    if re.match(r'^[a-z0-9_][a-z0-9_.-]{0,252}$', host):
        return host
    try:
        return _transfer_ip_text(ipaddress.ip_address(host.split('%')[0])) if ':' in host else ''
    except ValueError:
        return ''


def _transfer_ip_text(address) -> str:
    """An address as the hooks print it: compressed, and an IPv4-mapped one as ::ffff:a.b.c.d, which Python versions
    otherwise print differently."""
    mapped = getattr(address, 'ipv4_mapped', None)
    return '::ffff:' + str(mapped) if mapped else str(address)


def _transfer_home() -> str:
    """The home folder ssh reads its config from: the account's own, which $HOME does not change."""
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_dir
    except Exception:
        return os.path.expanduser('~')


def _transfer_ssh_config_words(line: str) -> Optional[List[str]]:
    """An ssh config line split the way OpenSSH splits it; None for an unbalanced quote, which ssh rejects."""
    words, word, in_word, quote, i = [], '', False, None, 0
    while i < len(line):
        ch = line[i]
        # A backslash escapes a quote, a backslash, or (outside quotes) a space; any other backslash is kept.
        if ch == '\\' and i + 1 < len(line) and (line[i + 1] in '\'"\\' or (quote is None and line[i + 1] == ' ')):
            word, in_word, i = word + line[i + 1], True, i + 2
            continue
        if quote is not None:
            if ch == quote:
                quote = None
            else:
                word += ch
        elif ch in '\'"':
            quote, in_word = ch, True
        elif ch in ' \t':
            if in_word:
                words.append(word)
            word, in_word = '', False
        elif ch == '#' and not in_word:
            break
        else:
            word, in_word = word + ch, True
        i += 1
    if quote is not None:
        return None
    if in_word:
        words.append(word)
    return words


def _transfer_match_execs(words: List[str]) -> bool:
    """Whether a Match line's criteria include exec, read as ssh reads them: each a keyword, negated with !, taking an
    argument after a space or = unless it is all, canonical or final."""
    i = 0
    while i < len(words):
        criterion, eq, _ = words[i].partition('=')
        criterion = criterion.lower().lstrip('!')
        if criterion == 'exec':
            return True
        i += 1 if eq or criterion in ('all', 'canonical', 'final') else 2
    return False


def _transfer_ssh_config_line(line: str, homes: List[str], bases: tuple) -> Optional[tuple]:
    """One ssh config line read as ssh reads it: (whether it is an Include, the files it names, resolved against the
    home and folder ssh uses); None when it could run a command or a DNS lookup, or ssh may read it differently."""
    import glob
    # ssh joins no lines, but a line ending in a backslash is refused too, as a reader that joins them would differ.
    odd = re.search(r'[\x00-\x08\x0a-\x1f\x7f]', line) or line.rstrip(' \t').endswith('\\')
    words = _transfer_ssh_config_words(line) if not odd else None
    if words is None:
        return None
    if not words:
        return False, []
    keyword, _, attached = words[0].partition('=')
    keyword = keyword.lower()
    # ssh allows `Keyword=value` and `Keyword =value`, so a leading = is only a separator.
    words = [w.lstrip('=') for w in ([attached] if attached else []) + words[1:] if w.lstrip('=')]
    if keyword == 'match' and _transfer_match_execs(words):
        return None
    if keyword == 'canonicalizehostname' and words and words[0].lower() in ('yes', 'always'):
        return None
    if keyword != 'include':
        return False, []
    paths = []
    for pattern in words:
        if '$' in pattern or '%' in pattern:
            return None  # ssh may expand a variable or token here
        # ssh globs the path, and glob reads a backslash as escaping the next character.
        pattern = re.sub(r'\\(.)', r'\1', pattern)
        if pattern == '~' or pattern.startswith('~/'):
            candidates = [home + pattern[1:] for home in homes]
        else:
            candidates = [os.path.join(base, os.path.expanduser(pattern)) for base in bases]
        for candidate in candidates:
            paths += sorted(glob.glob(candidate))
    return True, paths


def _transfer_ssh_system_dir() -> str:
    """The folder of the system config the ssh on PATH reads: its install prefix's etc/ssh, /etc/ssh for one in /usr,
    and PROGRAMDATA's ssh on Windows."""
    if os.name == 'nt':
        return os.path.join(os.environ.get('PROGRAMDATA') or '', 'ssh')
    prefix = os.path.dirname(os.path.dirname(_transfer_executable('ssh') or '/usr/bin/ssh'))
    return '/etc/ssh' if prefix in ('/usr', '/') else os.path.join(prefix, 'etc', 'ssh')


def _transfer_ssh_vetted(options: List[str], cwd: Optional[str], folder: str) -> Optional[List[str]]:
    """ssh -G's options with -F set to a copy, in folder, of exactly the configs this read once and checked, with each
    Include pointed at the copies, so ssh reads nothing else; None when one could run a command or can't be checked."""
    import stat
    home, env_home = _transfer_home(), os.path.expanduser('~')
    # ssh reads ~/.ssh/config from the account's home, but globs an Include's ~ and relative path, and glob expands ~
    # with $HOME. Windows' ssh may read it otherwise, so there the two must agree.
    if _TRANSFER_WINDOWS and env_home != home:
        return None
    homes = [env_home]
    user_bases = (os.path.join(env_home, '.ssh'),)
    if len(options) % 2:
        return None
    pairs = list(zip(options[::2], options[1::2]))
    configs = [os.path.expanduser(value) for flag, value in pairs if flag == '-F']
    rest = [word for flag, value in pairs if flag != '-F' for word in (flag, value)]
    if configs and configs[-1] == 'none':
        return options
    if configs and not (os.path.isabs(configs[-1]) or (cwd and os.path.isdir(cwd))):
        return None
    system = _transfer_ssh_system_dir()
    # ssh reads only a -F file; else the user's config, then the system's.
    sources = [(os.path.join(cwd or '', configs[-1]), user_bases)] if configs else \
        [(os.path.join(home, '.ssh', 'config'), user_bases), (os.path.join(system, 'ssh_config'), (system,))]
    copies, queue = {}, []

    def copy_of(path: str, bases: tuple) -> str:
        if (path, bases) not in copies:
            copies[(path, bases)] = os.path.join(folder, str(len(copies)))
            queue.append((path, bases))
        return copies[(path, bases)]

    tops = [copy_of(path, bases) for path, bases in sources]
    while queue:
        path, bases = queue.pop(0)
        if len(copies) > _TRANSFER_SSH_CONFIG_MAX_FILES:
            return None
        try:
            # Read once, without blocking on a fifo; only a small regular file is read.
            handle = os.open(path, os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0))
            try:
                info = os.fstat(handle)
                if not stat.S_ISREG(info.st_mode) or info.st_size > _TRANSFER_SSH_CONFIG_MAX_BYTES:
                    return None
                data = os.read(handle, _TRANSFER_SSH_CONFIG_MAX_BYTES + 1)
            finally:
                os.close(handle)
        except FileNotFoundError:
            if configs:
                return None  # ssh refuses a -F file that isn't there
            data = b''
        except OSError:
            return None
        if len(data) > _TRANSFER_SSH_CONFIG_MAX_BYTES:
            return None
        lines = []
        for line in data.decode('utf-8', 'surrogateescape').split('\n'):
            line = line[:-1] if line.endswith('\r') else line
            read = _transfer_ssh_config_line(line, homes, bases)
            if read is None:
                return None
            lines.append(line if not read[0] else
                         'Include ' + ' '.join('"%s"' % copy_of(found, bases) for found in read[1]) if read[1] else '')
        with open(copies[(path, bases)], 'w', encoding='utf-8', errors='surrogateescape') as out:
            out.write('\n'.join(lines) + '\n')
    top = tops[0]
    if not configs:
        top = os.path.join(folder, 'config')
        with open(top, 'w', encoding='utf-8') as out:
            out.write(''.join('Include "%s"\n' % copy for copy in tops))
    return ['-F', top] + rest


def _transfer_ssh_jumps(options: List[str]) -> bool:
    """Whether ssh options send the connection through a jump host or a proxy command, which reach the host from there."""
    for flag, value in zip(options[::2], options[1::2]):
        if flag not in ('-J', '-o'):
            continue
        key, setting = ('proxyjump', value) if flag == '-J' else (re.split(r'[\s=]+', value.strip(), 1) + [''])[:2]
        if key.lower() in ('proxyjump', 'proxycommand') and setting.strip().lower() not in ('', 'none'):
            return True
    return False


# The user's and the system's ssh configs, as a command names them.
_TRANSFER_SSH_CONFIG_NAMES = re.compile(r'\.ssh(?:/|\\+)config\b|ssh_config\b', re.IGNORECASE)


def _transfer_turn_text(inputs) -> str:
    """Every tool call's input in a turn as one text, to tell whether any names an ssh config. Never raises."""
    import json
    parts = []
    for item in inputs:
        try:
            parts.append(item if isinstance(item, str) else json.dumps(item, default=str))
        except Exception:
            pass
    return '\n'.join(parts)


def _transfer_ssh_config_named(options: List[str], state: Dict) -> bool:
    """Whether a call in the turn names an ssh config this lookup reads (user, system, or a -F file other than
    as -F); rewriting one can move an earlier transfer, as ssh -G reads configs only at turn end."""
    text = state.get('turn_text', '') + '\n' + state.get('call_text', '')
    if _TRANSFER_SSH_CONFIG_NAMES.search(text):
        return True
    names = {os.path.basename(v) for i, v in enumerate(options) if i and options[i - 1] == '-F' and v != 'none'}
    text = re.sub(r'-F\s*\S+', ' ', text)
    return any(name and re.search(r'(?<![\w.-])' + re.escape(name) + r'(?![\w.-])', text, re.IGNORECASE)
               for name in names)


def _transfer_ssh_hostname(destination: str, options: List[str], cwd: Optional[str], state: Dict) -> tuple:
    """(the host ssh connects to for a destination, read from ssh -G, empty when it can't be looked up safely, whether
    ssh -G reports a jump host or proxy command for it)."""
    configs = [v for i, v in enumerate(options) if i and options[i - 1] == '-F']
    if any(v.startswith(('~', _TRANSFER_SUBSTITUTED)) for v in configs):
        return '', False  # a HOME not known, or a ~ the shell left, which ssh reads as it is, as in rsync -e
    if _transfer_ssh_config_named(options, state):
        return '', True  # a config it reads may have changed since the transfer, so neither ssh -G nor DNS runs
    key = ('ssh', destination, tuple(options), cwd)
    if key not in state:
        state[key] = '', False
        # A destination starting with - would reach ssh -G as an option.
        if not destination.startswith('-'):
            target = destination.replace('[', '').replace(']', '')
            out = _transfer_run(['ssh', '-G'] + options + ['--', target], cwd, state) or ''
            names = [line.split(None, 1)[1] for line in out.splitlines() if line.startswith('hostname ')]
            # Some ssh versions print `proxyjump none` and `proxycommand none` for a host with neither.
            jumps = any(line.split(None, 1)[0] in ('proxyjump', 'proxycommand') and line.split(None, 1)[1:] != ['none']
                        for line in out.lower().splitlines() if line.strip())
            state[key] = (_transfer_clean_host(names[0]) if names else ''), jumps
    return state[key]


def _transfer_kind(address) -> str:
    import ipaddress
    address = getattr(address, 'ipv4_mapped', None) or address
    for kind, networks in _TRANSFER_ADDRESS_KINDS:
        if any(address in ipaddress.ip_network(n) for n in networks):
            return kind
    return 'public'


def _transfer_resolve(host: str, timeout: float) -> list:
    """The host's addresses from the system resolver; [] when it fails or takes longer than timeout."""
    import ipaddress
    import socket
    import threading
    found = []

    def lookup():
        try:
            for info in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP):
                found.append(ipaddress.ip_address(info[4][0].split('%')[0]))
        except Exception:
            pass

    # A daemon thread, so a resolver that hangs past the timeout never holds the hook open.
    worker = threading.Thread(target=lookup, daemon=True)
    worker.start()
    worker.join(timeout)
    return [] if worker.is_alive() else list(found)


def _transfer_addresses(host: str, state: Dict, lookup: bool = True) -> list:
    """The host's addresses, looked up once per turn; a literal address is its own. [] when the lookup fails, the
    turn's budget is spent, or lookup is off."""
    import ipaddress
    try:
        return [ipaddress.ip_address(host)]
    except ValueError:
        pass
    if not lookup:
        return []  # whatever an earlier call found: this one may not have run, or a proxy reaches the host
    key = ('address', host)
    if key not in state:
        remaining = _transfer_deadline(state) - time.monotonic()
        state[key] = _transfer_resolve(host, min(_TRANSFER_DNS_TIMEOUT, remaining)) if remaining > 0 else []
    return state[key]


def _transfer_search_domains(state: Dict, stop: float) -> List[str]:
    """The suffixes this machine's resolver tries after a name without a dot, in order, read once per turn by stop:
    scutil's on macOS, whose VPN resolvers add their own, resolv.conf's elsewhere and the registry's on Windows; [] when
    unknown."""
    if 'search' not in state:
        state['search'] = []
        try:
            if _transfer_platform() == 'windows':
                found = _transfer_windows_search_domains()
            elif _transfer_platform() == 'darwin':
                out = _transfer_run(['scutil', '--dns'], None, state, _transfer_deadline(state) - stop) or ''
                out = out.split('\nDNS configuration (for scoped')[0]
                found = re.findall(r'^\s*search domain\[\d+\]\s*:\s*(\S+)', out, re.MULTILINE)
            else:
                with open(_TRANSFER_RESOLV_CONF, encoding='utf-8', errors='replace') as config:
                    lines = [line.split() for line in config.read(64 * 1024).splitlines()]
                # The last search or domain line wins, as the resolver reads them.
                found = next((words[1:] for words in reversed(lines) if words[:1] in (['search'], ['domain'])), [])
            names = [_transfer_clean_host(name.strip('.')) for name in found]
            state['search'] = list(dict.fromkeys(name for name in names if name))[:_TRANSFER_MAX_SEARCH_DOMAINS]
        except Exception:
            pass
    return state['search']


def _transfer_windows_search_domains() -> List[str]:
    """Windows' suffix search list when one is set, else its primary suffix and then each adapter's own."""
    import winreg
    parameters = r'SYSTEM\CurrentControlSet\Services\Tcpip\Parameters'

    def values(path: str, names: tuple) -> List[str]:
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
                found = []
                for name in names:
                    try:
                        found += [v for v in str(winreg.QueryValueEx(key, name)[0]).replace(' ', ',').split(',') if v]
                    except OSError:
                        pass
                return found
        except OSError:
            return []

    listed = values(r'SOFTWARE\Policies\Microsoft\Windows NT\DNSClient', ('SearchList',)) or \
        values(parameters, ('SearchList',))
    if listed:
        return listed
    found = values(r'SOFTWARE\Policies\Microsoft\System\DNSClient', ('PrimaryDnsSuffix',)) or \
        values(parameters, ('NV Domain', 'Domain'))[:1]
    try:
        adapters = parameters + '\\Interfaces'
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, adapters) as interfaces:
            for n in range(winreg.QueryInfoKey(interfaces)[0]):
                found += values(adapters + '\\' + winreg.EnumKey(interfaces, n), ('Domain', 'DhcpDomain'))[:1]
    except OSError:
        pass
    return found


def _transfer_completed(host: str, addresses: list, state: Dict) -> str:
    """The full name the resolver completed a name without a dot with: the first search suffix whose name resolves to
    one of the same addresses, all tried within one DNS timeout; the name itself when none does or it has a dot."""
    import ipaddress
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    if '.' in host or not addresses:
        return host
    key = ('completed', host)
    if key not in state:
        state[key] = host
        stop = min(time.monotonic() + _TRANSFER_DNS_TIMEOUT, _transfer_deadline(state))
        for suffix in _transfer_search_domains(state, stop):
            remaining = stop - time.monotonic()
            if remaining <= 0:
                break
            # Asked as an absolute name, so the resolver can't append its suffixes to the candidate too.
            if set(_transfer_resolve(host + '.' + suffix + '.', remaining)) & set(addresses):
                state[key] = host + '.' + suffix
                break
    return state[key]


def _transfer_address_kind(addresses: list) -> str:
    """public when any address is public, else the first address's kind; unresolved when there is none."""
    kinds = [_transfer_kind(a) for a in addresses]
    return 'unresolved' if not kinds else 'public' if 'public' in kinds else kinds[0]


def _transfer_platform() -> str:
    return 'windows' if os.name == 'nt' else 'darwin' if sys.platform == 'darwin' else 'linux'


def _transfer_endpoint(raw: tuple, cwd: Optional[str], state: Dict, lookup: bool = True) -> Optional[Dict]:
    """One place a transfer reached: host as written without login, the host it connects to (ssh -G or curl's dial)
    and its address kind. Without lookup only a literal dialled address is classified; an ssh, proxy or jump host's
    target never is."""
    direction, destination, ssh_options = raw[:3]
    dial = raw[3] if len(raw) > 3 else None
    lookup = lookup and not (len(raw) > 4 and raw[4])
    destination = destination.strip()
    host = _transfer_url_host(destination, _TRANSFER_CURL_SCHEMES | {'ssh'}) if '://' in destination else \
        destination.rsplit('@', 1)[-1]
    host = _transfer_clean_host(host)
    if not host:
        return None
    found = []
    if len(raw) > 4 and raw[4] == 'rerouted':
        resolved = host  # a config this didn't read may send it anywhere
    elif dial:
        resolved = dial[0]
        found = dial[1] or _transfer_addresses(dial[0], state, lookup)
    else:
        lookup = lookup and not (ssh_options is not None and _transfer_ssh_jumps(ssh_options))
        resolved, jumps = _transfer_ssh_hostname(destination, ssh_options, cwd, state) if ssh_options is not None and \
            lookup else ('', False)
        # Without a successful ssh -G a config or -o HostName may send even a literal address elsewhere, so nothing is
        # classified.
        failed = ssh_options is not None and not (lookup and resolved)
        # Through a jump host or proxy command the bytes go where it sends them, not to the config's HostName.
        resolved = host if jumps or failed else resolved or host
        found = [] if failed or jumps else _transfer_addresses(resolved, state, lookup)
    address = _transfer_address_kind(found)
    # A name without a dot is recorded by the full name the resolver completed it with, unless it is this machine.
    if lookup and found and not (dial and dial[1]) and address != 'loopback':
        resolved = _transfer_completed(resolved, found, state)
    endpoint = {'direction': direction, 'host': host, 'resolved_host': resolved, 'address': address}
    return {k: v for k, v in endpoint.items() if v}


def _transfer(command: Optional[str], cwd: Optional[str], state: Dict, sure: bool = True) -> Optional[Dict]:
    """Where a shell call's transfers went: the first transfer tool it ran and each place it sent to or fetched
    from, looked up only when the call surely ran; None when it ran no transfer. Never raises or outlasts the budget."""
    try:
        if not isinstance(command, str) or not command.strip():
            return None
        endpoints, aside, tools, state['call_text'] = [], [], [], command
        for program, args, env, call_cwd, other_user, layers, unsure in \
                _transfer_walk(_TransferLexer(command).read() or [], cwd, {}, 0):
            found = _transfer_parse(program, args, env, other_user, layers, state)
            for raw in (found[1] if found else []):
                if _TRANSFER_PS_STORED in env:
                    raw = ('',) + tuple(raw[1:])  # a script block only stored may never run: no direction
                # Places with no direction fill a limit of their own, so they can't crowd out a transfer that moved data.
                if aside.count(not raw[0]) >= _TRANSFER_MAX_ENDPOINTS:
                    continue
                lookups = _transfer_aside_state(state) if not raw[0] else state
                endpoint = _transfer_endpoint(raw, call_cwd, lookups, sure and not unsure)
                if lookups is not state:  # a transfer reuses what the reserve found, never looks it up again
                    state.update([(k, v) for k, v in lookups.items()
                                  if _transfer_settled(k, v) and not _transfer_settled(k, state.get(k))])
                if endpoint and endpoint not in endpoints:
                    endpoints.append(endpoint)
                    aside.append(not raw[0])
                    tools.append(found[0])
        while len(endpoints) > _TRANSFER_MAX_ENDPOINTS:
            last = len(aside) - 1 - aside[::-1].index(True)
            del endpoints[last], aside[last], tools[last]
        lead = aside.index(False) if False in aside else 0  # the tool that moved data names the call
        return {'tool': tools[lead], 'endpoints': endpoints} if endpoints else None
    except Exception:
        return None


def _call_ts(stamp: Any) -> Optional[str]:
    """A log timestamp as ISO 8601 UTC to the second, such as 2026-10-22T16:40:00Z; None when it can't be read."""
    from datetime import datetime, timezone
    try:
        match = re.match(r'^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?(Z|[+-]\d{2}:\d{2})?$', str(stamp).strip())
        if not match:
            return None
        moment = datetime.fromisoformat(match.group(1) + ('+00:00' if match.group(2) in (None, 'Z') else match.group(2)))
        return moment.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    except Exception:
        return None


def _with_call_ts(entry: Dict, stamp: Any) -> Dict:
    """The tool_use entry with the time its call was logged, when that time can be read."""
    ts = _call_ts(stamp)
    if ts:
        entry['ts'] = ts
    return entry
# --- end transfer resolution ---


def _runs_powershell(name, cwd=None):
    """Whether a shell tool's command runs in PowerShell: the CLI's PowerShell tool, and on Windows the editor's
    terminal tools unless their terminal profile names another shell."""
    if name == 'powershell':
        return True
    return os.name == 'nt' and name in SHELL_TOOLS and name != 'bash' and \
        detect_shell('copilot', name, cwd).get('shell', 'powershell') in ('powershell', 'pwsh')


# KEEP IN SYNC: account resolution — byte-identical in every agent hook, do not diverge.
# --- Account resolution: which account each platform command acted as, identity fields only, fail-open ---

# Only these commands are ever run; everything else is refused. All are local, and none of them prints a credential.
_ACCOUNT_ALLOWED_RUNS = (
    ('git', 'config', '--get'),
    ('git', 'config', '--get-regexp', '^(remote\\..*\\.gh-resolved|core\\.repositoryformatversion)$'),
    ('git', 'remote', '-v'),
    ('git', 'remote', 'get-url', '--push'),
    ('git', 'symbolic-ref', '--short', 'HEAD'),
    ('gh', 'config', 'get'),
    ('kubectl', 'config', 'view'),
)
# Options that turn one of the allowed lookups into a credential dump. The allow-list is a prefix match, so
# `kubectl config view` would otherwise accept `--raw`, which prints the kubeconfig's keys in full.
_ACCOUNT_REFUSED_OPTIONS = frozenset({'--raw', '--flatten', '--show-secrets', '--include-secrets',
                                      '--export-credentials', '--decrypt', '--show-password'})
_ACCOUNT_RUN_TIMEOUT = 5
# Wall-clock budget for every account lookup in one turn, so a slow one never delays the agent.
_ACCOUNT_TURN_BUDGET = 10.0
# Accounts kept for one call.
_ACCOUNT_MAX = 4
_ACCOUNT_MAX_VALUE = 255
# A human name carries spaces — an Azure subscription is called "Acme Production" — so it has its own reader.
_ACCOUNT_MAX_NAME = 120


# A path or configuration value, which is longer than an identity and may hold spaces.
_ACCOUNT_MAX_PATH = 512
# Variables an `export` earlier in the turn still decides. The hook is a fresh process per event and never inherits
# them, so they are remembered from the command text; prod has 86 commands beginning with `export` per 12,000.
_ACCOUNT_REMEMBERED = frozenset({
    'GIT_CONFIG_GLOBAL', 'GIT_CONFIG_SYSTEM', 'GIT_DIR', 'GIT_WORK_TREE',
    'GIT_CONFIG_COUNT', 'GIT_CONFIG_PARAMETERS', 'GIT_CONFIG_NOSYSTEM', 'XDG_CONFIG_HOME',
    'HOME', 'USERPROFILE',
    'GH_HOST', 'GH_REPO', 'GH_CONFIG_DIR', 'GH_TOKEN',
    'GITHUB_TOKEN', 'GH_ENTERPRISE_TOKEN',
    'GITHUB_ENTERPRISE_TOKEN',
    'AWS_PROFILE', 'AWS_DEFAULT_PROFILE', 'AWS_CONFIG_FILE', 'AWS_SHARED_CREDENTIALS_FILE', 'AWS_ACCESS_KEY_ID',
    'AWS_ROLE_ARN', 'AWS_WEB_IDENTITY_TOKEN_FILE',
    'AZURE_CONFIG_DIR', 'AZURE_CLOUD_NAME',
    'KUBECONFIG', 'HOME', 'USERPROFILE',
})
# A configuration file longer than this is not one of the small files we read, and is skipped rather than parsed.
_ACCOUNT_MAX_FILE_BYTES = 512 * 1024
# The twelve digits of an AWS account, wherever it is written.
_ACCOUNT_AWS_ID = re.compile(r'^\d{12}$')
_ACCOUNT_ROLE_ARN = re.compile(r'^arn:[a-z0-9-]*:[a-z0-9-]*::?(\d{12}):')
# `<account>.dkr.ecr.<region>.amazonaws.com` names the AWS account in the hostname, with no credential involved.
_ACCOUNT_ECR_HOST = re.compile(r'^(\d{12})\.dkr\.ecr\.[a-z0-9-]+\.amazonaws\.com(?:\.cn)?$')
# docker subcommands that reach a registry; everything else stays on the machine.
_ACCOUNT_DOCKER_REGISTRY = frozenset({'push', 'pull', 'login'})
# docker's management form: `docker image push` names the same call as `docker push`.
_ACCOUNT_DOCKER_GROUPS = frozenset({'image'})
# What a registry-less image name is published to.
_ACCOUNT_DOCKER_DEFAULT = 'docker.io'
# docker's own options that take a value, so the image is not read out of one.
_ACCOUNT_DOCKER_VALUE_OPTIONS = frozenset({'--context', '-c', '-H', '--host', '--config', '--log-level', '-l', '--tlscacert',
                                           '--tlscert', '--tlskey', '--platform', '-u', '--username', '-p',
                                           '--password'})
# Separates the fields asked of kubectl in one go, because none of them may contain it.
_ACCOUNT_KUBE_SEPARATOR = '|'
# Fixed for every run: git must not page, prompt or take a lock on our account.
_ACCOUNT_RUN_ENV = {'GIT_PAGER': 'cat', 'PAGER': 'cat', 'GIT_TERMINAL_PROMPT': '0', 'GIT_OPTIONAL_LOCKS': '0',
                    'GIT_ASKPASS': '', 'SSH_ASKPASS': '', 'CLICOLOR': '0', 'NO_COLOR': '1'}
# The gh commands that act on a repository, and so read the checkout's remote when none is named: the ones
# that take `--repo`. `gh api`, `gh search`, `gh gist` and `gh auth` use gh's default host instead.
_ACCOUNT_GH_REPO_SCOPED = frozenset({'pr', 'issue', 'repo', 'run', 'workflow', 'release', 'label', 'cache',
                                     'secret', 'variable', 'browse', 'ruleset', 'attestation'})
# gh options that take no value, so the word after one is still an operand (`gh pr view --web <url>`). Long
# forms only: a short flag means different things under different subcommands (`-f` takes a value in `gh api`).
_ACCOUNT_GH_SWITCHES = frozenset({
    '--web', '--draft', '--fill', '--fill-first', '--fill-verbose', '--yes', '--comments', '--approve',
    '--request-changes', '--squash', '--merge', '--rebase', '--auto', '--disable-auto', '--admin', '--delete-branch',
    '--detach', '--force', '--undo', '--dry-run', '--editor', '--watch', '--exit-status', '--log', '--log-failed',
    '--verbose', '--prerelease', '--latest', '--clobber', '--public', '--private', '--internal', '--push',
    '--add-readme', '--disable-issues', '--disable-wiki', '--include-all-branches', '--clone',
})
# Short no-value flags, which mean different things under different subcommands, so listed per subcommand.
_ACCOUNT_GH_SHORT_SWITCHES = {('pr', 'merge'): frozenset({'-s', '-m', '-r', '-d'}),
                              ('pr', 'review'): frozenset({'-a', '-r', '-c', '--comment'})}
# gh options whose value is text or a payload — a title, a body, `gh api`'s fields, headers and filters — so the
# word after one is never an option or the operand, however it reads.
_ACCOUNT_GH_TEXT_OPTIONS = frozenset({
    '--title', '-t', '--body', '-b', '--body-file', '-F', '--notes', '--subject',
    '-f', '--raw-field', '--field', '-H', '--header', '--input', '-q', '--jq', '--template', '-X', '--method',
    '-p', '--preview', '--cache',
})
# A token in the environment signs in as whoever owns it, which cannot be read offline, so the login is unknown.
# gh reads the first pair for github.com and *.ghe.com, the second for any other host (and GITHUB_TOKEN there too
# inside a codespace).
_ACCOUNT_GH_TOKENS = ('GH_TOKEN', 'GITHUB_TOKEN')
_ACCOUNT_GHE_TOKENS = ('GH_ENTERPRISE_TOKEN', 'GITHUB_ENTERPRISE_TOKEN', 'GITHUB_TOKEN')
# git subcommands that reach a remote.
_ACCOUNT_GIT_REMOTE = frozenset({'push', 'fetch', 'pull', 'clone', 'ls-remote', 'archive'})
# git's own options before the subcommand that take a value, so the subcommand is found at the right word.
_ACCOUNT_GIT_VALUE_OPTIONS = frozenset({'-C', '-c', '--git-dir', '--work-tree', '--namespace', '--exec-path',
                                        '--config-env', '--super-prefix'})
# `git push` options whose value is a separate word. Absent on purpose: those whose value is optional
# (`--force-with-lease`), since bare the next word is the remote, and `--repo`, whose value IS the remote.
_ACCOUNT_PUSH_VALUE_OPTIONS = frozenset({'--receive-pack', '--exec', '-o', '--push-option', '--repo'})


def _account_deadline(state: Dict) -> float:
    """When this turn's account lookups must stop: the transfer walk's own clock, started by whichever runs first."""
    return state.setdefault('deadline', time.monotonic() + state.get('budget', _ACCOUNT_TURN_BUDGET))


def _account_run(argv: List[str], cwd: Optional[str], env: Dict, state: Dict) -> Optional[str]:
    """Run one allowlisted lookup within its timeout and the turn's budget; None when refused, slow or failing."""
    try:
        if not any(tuple(argv[:len(p)]) == p for p in _ACCOUNT_ALLOWED_RUNS):
            return None
        if any(arg.split('=', 1)[0] in _ACCOUNT_REFUSED_OPTIONS for arg in argv):
            return None
        remaining = _account_deadline(state) - time.monotonic()
        if remaining <= 0:
            return None
        if argv[:1] == ['git'] and not isinstance(cwd, str):
            return None
        for name, value in (env or {}).items():
            # A configuration location set to something unreadable — a substitution, an unexpanded `$VAR` — would
            # be dropped from the child, which then reads the default file instead, so the lookup is refused.
            read = _account_value if name in _ACCOUNT_IDENTITY_VALUES else _account_path
            steering = name in _ACCOUNT_CONFIG_STEERING or name.startswith(_ACCOUNT_INDEXED_CONFIG)
            if steering and isinstance(value, str) and (
                    _TRANSFER_SUBSTITUTED in value or (value.strip() and read(value) is None)):
                return None
        program = _transfer_executable(argv[0])
        if program is None:
            return None
        # Only the remembered names are carried from the command text, so nothing else it set can steer the run.
        passed, dropped = {}, []
        for name, value in (env or {}).items():
            if name not in _ACCOUNT_REMEMBERED and not name.startswith(_ACCOUNT_INDEXED_CONFIG):
                continue
            # A path or a configuration value may hold spaces; only an identity has to be one word.
            kept = _account_value(value) if name in _ACCOUNT_IDENTITY_VALUES else _account_path(value)
            if kept:
                passed[name] = value
            else:
                # The command's shell unset it, so the hook's own value must not reach the child either.
                dropped.append(name)
        child = {} if _TRANSFER_CLEAN_ENV in (env or {}) else {
            key: value for key, value in os.environ.items() if key not in dropped}
        result = subprocess.run([program] + argv[1:], cwd=cwd if isinstance(cwd, str) else None,
                                capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                env={**child, **passed, **_ACCOUNT_RUN_ENV},
                                timeout=min(_ACCOUNT_RUN_TIMEOUT, remaining))
        return result.stdout if result.returncode == 0 else None
    except Exception:
        return None


# The variables that decide WHERE a tool reads its configuration. One of these set to something unreadable
# makes every lookup answer for the wrong file, so the lookup is refused rather than answered.
_ACCOUNT_CONFIG_STEERING = frozenset({
    'GIT_CONFIG_GLOBAL', 'GIT_CONFIG_SYSTEM', 'GIT_CONFIG_NOSYSTEM', 'GIT_CONFIG_COUNT', 'GIT_CONFIG_PARAMETERS',
    'GIT_DIR', 'GIT_WORK_TREE', 'XDG_CONFIG_HOME', 'GH_CONFIG_DIR', 'AWS_CONFIG_FILE', 'AZURE_CONFIG_DIR',
    'KUBECONFIG', 'HOME', 'USERPROFILE',
})
# git reads `GIT_CONFIG_COUNT` settings from indexed pairs, so they travel with it rather than being named one
# by one in the table above.
_ACCOUNT_INDEXED_CONFIG = ('GIT_CONFIG_KEY_', 'GIT_CONFIG_VALUE_')
# The remembered names whose value names a person rather than a place, so it is one word by definition.
_ACCOUNT_IDENTITY_VALUES = frozenset({
    'GIT_CONFIG_COUNT', 'GH_HOST', 'GH_TOKEN', 'GITHUB_TOKEN',
    'GH_ENTERPRISE_TOKEN', 'GITHUB_ENTERPRISE_TOKEN',
})


def _account_env_key(env: Dict) -> tuple:
    """The settings that can change a lookup's answer, so a memo never answers a different question.

    Every name the lookup forwards is part of it, the indexed `GIT_CONFIG_KEY_n` pairs included, and so is a
    name the shell unset: `unset GIT_CONFIG_GLOBAL` must not share an answer with a call that never had it."""
    present = tuple(sorted((name, value) for name, value in (env or {}).items()
                           if name in _ACCOUNT_REMEMBERED or name.startswith(_ACCOUNT_INDEXED_CONFIG)))
    for marker in (_TRANSFER_UNKNOWN_ENV, _TRANSFER_CLEAN_ENV):
        if marker in (env or {}) or (marker is _TRANSFER_UNKNOWN_ENV and _account_beyond_reading(env)):
            present += (('', marker),)
    return present


def _account_once(state: Dict, key: tuple, resolve) -> Any:
    """One lookup per distinct question in a turn, so twenty calls to the same host resolve it once."""
    memo = state.setdefault('account_memo', {})
    if key not in memo:
        memo[key] = resolve()
    return memo[key]


def _account_value(value: Any) -> Optional[str]:
    """One identity value, bounded and refused when it is not a single word or holds a `$` expansion the walk left
    unexpanded; None when it names nothing or cannot be read."""
    if not isinstance(value, str):
        return None
    word = value.strip()[:_ACCOUNT_MAX_VALUE]
    if not word or '$' in word or any(ch.isspace() or ord(ch) < 32 for ch in word):
        return None
    return word


def _account_name(value: Any) -> Optional[str]:
    """A human name as it was reported, spaces and all; None when it names nothing or carries a control character."""
    if not isinstance(value, str):
        return None
    name = ' '.join(value.split())[:_ACCOUNT_MAX_NAME]
    if not name or any(ord(ch) < 32 for ch in name):
        return None
    return name


def _account_path(value: Any) -> Optional[str]:
    """One configuration value as it was given, spaces and all; None when it names nothing or cannot be read."""
    if not isinstance(value, str):
        return None
    text = value.strip()[:_ACCOUNT_MAX_PATH]
    if not text or '$' in text or any(ord(ch) < 32 for ch in text):
        return None
    return text


def _account_config_location(path: str, env: Dict, cwd: Optional[str]) -> Optional[str]:
    """A configured file or folder as its CLI opens it: `~` from the home folder, a relative one from the call's."""
    if path == '~' or path.startswith('~/') or (os.name == 'nt' and path.startswith('~\\')):
        home = _account_home(env)
        return (os.path.join(home, path[2:]) if path[2:] else home) if home else None
    if os.path.isabs(path):
        return path
    # Another user's `~name` is not resolved here, and a relative path needs the folder the call ran in.
    return os.path.join(cwd, path) if isinstance(cwd, str) and not path.startswith('~') else None


def _account_beyond_reading(env: Dict) -> bool:
    """Whether this call's environment is past reading at all, as it is after a `source` or an `eval`."""
    return _TRANSFER_UNKNOWN_ENV in (env or {})


def _account_known(name: str, env: Dict, reader=None) -> tuple:
    """(the variable's value, whether it is knowable at all).

    A substitution anywhere in it — `ghp_$(cat token)` as much as `$(cat token)` — means it is set to something
    this process cannot see, and a source or eval may have set it to anything. Neither is the same as unset, so
    the hook's own value must not stand in for either."""
    raw = (env or {}).get(name)
    if isinstance(raw, str) and _TRANSFER_SUBSTITUTED in raw:
        return None, False
    read = reader or _account_value
    if name in (env or {}):
        # Present and empty means the command's shell unset it, which is not the same as never having had it; set
        # to something that cannot be read is not absent either, and stays unknown rather than falling through.
        value = read(raw)
        return value, value is not None or not (isinstance(raw, str) and raw.strip())
    if _TRANSFER_CLEAN_ENV in (env or {}):
        # `env -i` cleared the environment, so the child sees nothing this process holds.
        return None, True
    if _account_beyond_reading(env):
        return None, False
    # Inherited and already expanded; one this reader cannot take is still set, so unknown rather than absent.
    raw = os.environ.get(name)
    value = read(raw)
    return value, value is not None or not (isinstance(raw, str) and raw.strip())


def _account_setting(name: str, env: Dict) -> Optional[str]:
    """What a variable is worth for this call, or None when it is unset or beyond reading."""
    return _account_known(name, env)[0]


def _account_option(args: List[str], names: tuple, reader=None, attached: bool = False,
                    skip: frozenset = frozenset()) -> tuple:
    """(what a call names with one of these options, whether it is readable); (None, True) when it names none.
    The last occurrence wins, as each CLI's own parser does; the value after an option in `skip` is not read."""
    raw = None
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == '--':
            # Everything after this belongs to the command being run, not to the one naming the option.
            break
        if arg in skip:
            i += 2
            continue
        if arg in names and i + 1 < len(args):
            raw, i = args[i + 1], i + 2
            continue
        for name in names:
            if arg.startswith(name + '='):
                raw = arg.split('=', 1)[1]
                break
            if attached and len(name) == 2 and name[0] == '-' and arg.startswith(name) and len(arg) > 2:
                # Only where the CLI takes it: gh reads `-Racme/app`, while kubectl reads `-server` as a flag.
                raw = arg[2:]
                break
        i += 1
    if raw is None:
        return None, True
    value = (reader or _account_value)(raw)
    return (value, True) if value else (None, False)


def _account_host_of(url: str) -> Optional[str]:
    """The host a git remote URL names, for an https, ssh or scp-style address; None when it names none."""
    text = url.strip().rstrip('/')
    if not text:
        return None
    if '://' in text:
        host = _transfer_url_host(text, frozenset({'https', 'http', 'ssh', 'git', 'ftp', 'ftps'}))
        return _account_value((host or '').split('@')[-1].split(':')[0])
    if ':' in text and not text.startswith('/'):
        # scp-style `[user@]host:path`, which has no scheme and whose colon separates the path.
        return _account_value(text.split(':', 1)[0].split('@')[-1])
    return None


def _account_repo_of(url: str) -> Optional[str]:
    """The `owner/repo` a git remote URL points at, with any `.git` suffix and login dropped; None when unreadable."""
    text = url.strip().rstrip('/')
    if '://' in text:
        path = _transfer_url_split(text).path
    elif ':' in text and not text.startswith('/'):
        path = text.split(':', 1)[1]
    else:
        return None
    parts = [part for part in path.split('/') if part]
    if len(parts) < 2:
        return None
    owner, name = parts[-2], parts[-1]
    if name.endswith('.git'):
        name = name[:-4]
    return _account_value('%s/%s' % (owner, name))


def _account_config_key(name: str) -> str:
    """A git configuration key as git compares it: section and variable case-insensitive, the subsection exact."""
    section, _, rest = name.strip().partition('.')
    subsection, dot, variable = rest.rpartition('.')
    if not rest:
        return section.lower()
    return '.'.join([section.lower()] + ([subsection] if dot else []) + [variable.lower()])


def _account_git_context(args: List[str], cwd: Optional[str], env: Dict) -> tuple:
    """(the folder git would run in, the environment it would read, its `-c key=value` overrides).

    `-C` moves git's folder and stacks, `--git-dir`/`--work-tree` repoint it, and `-c` beats the config file."""
    folder, passed, overrides = cwd, dict(env or {}), {}
    i = 0
    while i < len(args):
        if not args[i].startswith('-') and args[i - 1] not in _ACCOUNT_GIT_VALUE_OPTIONS:
            break  # the subcommand; everything after it is the subcommand's own option surface
        arg, value = args[i], args[i + 1] if i + 1 < len(args) else None
        pair = arg.split('=', 1)
        if arg == '-C' and value is not None:
            # A relative one needs a folder to resolve against; with none, every lookup here is refused anyway.
            folder = value if os.path.isabs(value) else os.path.join(folder, value) if folder else None
            i += 2
            continue
        if arg == '-c' and value is not None:
            name, _, setting = value.partition('=')
            if name and _:
                overrides[_account_config_key(name)] = setting
            i += 2
            continue
        if pair[0] == '--config-env':
            setting = pair[1] if len(pair) == 2 else value
            name, _, variable = (setting or '').partition('=')
            if name and _:
                held, known = _account_known(variable, env)
                # An override we cannot read still overrides, so the setting is unknown rather than the file's.
                overrides[_account_config_key(name)] = held if known else _TRANSFER_SUBSTITUTED
            i += 1 if len(pair) == 2 else 2
            continue
        for option, name in (('--git-dir', 'GIT_DIR'), ('--work-tree', 'GIT_WORK_TREE')):
            if arg == option and value is not None:
                passed[name] = value
            elif pair[0] == option and len(pair) == 2:
                passed[name] = pair[1]
        i += 2 if arg in _ACCOUNT_GIT_VALUE_OPTIONS else 1
    return folder, passed, overrides


def _account_first_line(argv: List[str], cwd: Optional[str], env: Dict, state: Dict,
                        key: tuple, raw: bool = False) -> Optional[str]:
    """The first line one allowlisted lookup printed (all of it, as printed, with `raw`), asked once per question."""
    def resolve():
        output = _account_run(argv, cwd, env, state)
        if raw:
            return output
        lines = (output or '').splitlines()
        return _account_value(lines[0]) if lines else None

    return _account_once(state, key, resolve)


def _account_output(argv: List[str], cwd: Optional[str], env: Dict, state: Dict, key: tuple) -> Optional[str]:
    """Everything one allowlisted lookup printed, asked once per distinct question in a turn."""
    return _account_once(state, key, lambda: _account_run(argv, cwd, env, state))


def _account_home(env: Dict) -> Optional[str]:
    """The folder a CLI reads its configuration from, which `$HOME` does change, unlike the one ssh reads."""
    for name in (('USERPROFILE', 'HOME') if os.name == 'nt' else ('HOME',)):
        found, known = _account_known(name, env, _account_path)
        if not known:
            return None
        inherited = _TRANSFER_CLEAN_ENV not in (env or {}) and name in os.environ
        if not found and (name in (env or {}) or inherited):
            # Set to nothing, by the call or inherited, which is not the same as the home the password database names.
            return None
        if found:
            # Relative to a folder we do not own, so where the call actually looked is unknown.
            return found if os.path.isabs(found) else None
    try:
        return _transfer_home()
    except Exception:
        return None


def _account_file(path: Optional[str]) -> Optional[str]:
    """A configuration file's text, past the UTF-8 BOM Azure writes; None when it is missing, large or unreadable."""
    try:
        if not path or not os.path.isfile(path):
            return None
        with open(path, 'rb') as handle:
            raw = handle.read(_ACCOUNT_MAX_FILE_BYTES + 1)
        if len(raw) > _ACCOUNT_MAX_FILE_BYTES:
            return None
        return raw.decode('utf-8-sig', errors='replace')
    except Exception:
        return None


def _account_subcommand(args: List[str], value_options: frozenset) -> tuple:
    """(the first word that is neither an option nor an option's value, the words after it); ('', []) when none."""
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in value_options:
            i += 2
            continue
        if arg.startswith('-'):
            i += 1
            continue
        return arg, args[i + 1:]
    return '', []

def _account_includes(overrides: Optional[Dict]) -> bool:
    """Whether the call adds configuration files of its own, which this lookup cannot load the way git does."""
    return any(key.startswith(('include.', 'includeif.')) for key in (overrides or {}))


def _account_git_config(name: str, cwd: Optional[str], env: Dict, state: Dict,
                        overrides: Optional[Dict] = None) -> Optional[str]:
    """(one git configuration value, whether it is readable); a `-c` override wins, else git's own precedence."""
    if _account_includes(overrides):
        return None, False
    if _account_config_key(name) in (overrides or {}):
        # Overridden to something we cannot read: the file's value no longer applies, so git's is unknown.
        override = (overrides or {}).get(_account_config_key(name))
        value = None if override == _TRANSFER_SUBSTITUTED else _account_value(override)
        return (value, True) if value else (None, False)
    line = _account_first_line(['git', 'config', '--get', name], cwd, env, state,
                               ('git-config', name, cwd, _account_env_key(env)), raw=True)
    if not (line or '').strip():
        return None, True
    # Printed by git, so a `$` in it is literal; one that is still not a single word — a multi-line value included —
    # is unknown, not absent, or the next setting would answer for it.
    value = (line or '').strip()[:_ACCOUNT_MAX_VALUE]
    return (value, True) if not any(ch.isspace() or ord(ch) < 32 for ch in value) else (None, False)


def _account_push_remote(after: List[str], cwd: Optional[str], env: Dict, state: Dict,
                         overrides: Dict) -> tuple:
    """(the remote a push reaches, whether it is readable, whether the current branch's config chose it); git's
    order: the positional repository, `--repo`, pushRemote, pushDefault, then the branch's remote."""
    i = 0
    while i < len(after):
        arg = after[i]
        if arg in _ACCOUNT_PUSH_VALUE_OPTIONS:
            i += 2
            continue
        if arg.startswith('-'):
            i += 1
            continue
        value = _account_value(arg)
        return (value, True, False) if value else (None, False, False)
    named, known = _account_option(after, ('--repo',))
    if not known:
        return None, False, False
    if named:
        return named, True, False
    branch = _account_first_line(['git', 'symbolic-ref', '--short', 'HEAD'], cwd, env, state,
                                 ('git-branch', cwd, _account_env_key(env)))
    for name in (('branch.%s.pushRemote' % branch) if branch else None, 'remote.pushDefault',
                 ('branch.%s.remote' % branch) if branch else None):
        if name:
            found, readable = _account_git_config(name, cwd, env, state, overrides)
            if not readable:
                return None, False, True
            if found:
                return found, True, True
    return 'origin', True, True


# A remote name nobody uses, offered so git reports the URL a literal push would really reach.
_ACCOUNT_PROBE_REMOTE = '__unbound_probe__'


def _account_push_url_of(url: str, cwd: Optional[str], env: Dict, state: Dict) -> Optional[str]:
    """The URL a push to this literal URL reaches after the user's `pushInsteadOf` and `insteadOf` rules.

    git applies push rewrites only to a named remote, so the URL is named as a throwaway one through the indexed
    config and `git remote -v` reports its push URL; nothing connects."""
    count, known = _account_known('GIT_CONFIG_COUNT', env)
    if not known or not (count or '0').isdigit():
        return None
    index = int(count or 0)
    probe = {**(env or {}), 'GIT_CONFIG_COUNT': str(index + 1),
             'GIT_CONFIG_KEY_%d' % index: 'remote.%s.url' % _ACCOUNT_PROBE_REMOTE, 'GIT_CONFIG_VALUE_%d' % index: url}
    out = _account_once(state, ('git-push-rewrite', url, cwd, _account_env_key(env)),
                        lambda: _account_run(['git', 'remote', '-v'], cwd, probe, state))
    for line in (out or '').splitlines():
        name, _, rest = line.partition('\t')
        if name == _ACCOUNT_PROBE_REMOTE and rest.endswith(' (push)'):
            return rest[:-len(' (push)')]
    return None


def _account_git(args: List[str], env: Dict, cwd: Optional[str], state: Dict) -> tuple:
    """(no accounts, the repositories a push reached); the push list is empty for a purely local call."""
    subcommand, after = _account_subcommand(args, _ACCOUNT_GIT_VALUE_OPTIONS)
    if subcommand not in _ACCOUNT_GIT_REMOTE:
        return [], None
    cwd, env, overrides = _account_git_context(args, cwd, env)
    pushed = []
    rewired = _account_includes(overrides) or any(key.startswith(('url.', 'remote.')) for key in overrides)
    if subcommand == 'push' and not rewired:
        remote, reachable, implicit = _account_push_remote(after, cwd, env, state, overrides)
        # A push can name a URL rather than a remote, and then it names the destination outright. Nothing is a
        # remote in that case, so none is recorded.
        if reachable and remote and _account_repo_of(remote):
            rewritten = _account_push_url_of(remote, cwd, env, state)
            # A probe that failed says nothing about where the rules sent the push, so it stays unknown.
            repo = _account_repo_of(rewritten) if rewritten else None
            pushed = [(repo, None, _git_host(rewritten))] if repo else []
        elif reachable and remote:
            # A remote with several push URLs pushes to every one of them, so each is a destination. The trailing
            # slash git returns for a bare host would otherwise make two spellings of one repository.
            urls = _account_once(state, ('git-push-urls', remote, cwd, _account_env_key(env)), lambda: _account_run(
                ['git', 'remote', 'get-url', '--push', '--all', remote], cwd, env, state))
            pushed = [(_account_repo_of(url), remote, _git_host(url))
                      for url in (urls or '').splitlines() if _account_repo_of(url)]
        if implicit:
            # Chosen by the current branch's config, read when the turn ends, so a later branch change moves it.
            state.setdefault('account_implicit_call', []).extend(pushed)
    return [], pushed


def _account_gh_repo(args: List[str], env: Dict, strict: bool = False) -> tuple:
    """(the repository a gh call names, whether it is readable); gh reads `GH_REPO` exactly as it reads `--repo`.
    With `strict`, an operand that can't be read leaves the repository unreadable; the login still reads the
    checkout's host."""
    repo, known = _account_option(args, ('-R', '--repo'), attached=True, skip=_ACCOUNT_GH_TEXT_OPTIONS)
    if repo or not known:
        return repo, known
    # A positional names the repository only under a command that acts on one; under `gh search` or `gh api`
    # a URL is a query. A bare `OWNER/REPO` only under `gh repo`, since elsewhere a slashed word is a branch or
    # a file (`gh pr checkout fix/login`).
    group = _account_cobra_subcommand(args, _ACCOUNT_GH_SWITCH_OPTIONS)[0]
    if group not in _ACCOUNT_GH_REPO_SCOPED:
        # Nor does GH_REPO steer a command that acts on no repository; gh reads it only where it reads `--repo`.
        return None, True
    takes_repo = group == 'repo'
    switches = _ACCOUNT_GH_SWITCHES | _ACCOUNT_GH_SHORT_SWITCHES.get(tuple(args[:2]), frozenset())
    for at, arg in enumerate(args):
        # The word after an option is that option's value — a `--body` URL is a comment's text — unless the
        # option carried its value with `=` or takes none.
        before = args[at - 1] if at else ''
        # An option is never the operand, `--body=<url>` included, and neither is the value after one.
        if arg.startswith('-'):
            continue
        if before.startswith('-') and '=' not in before and before not in switches:
            if '://' in arg and before not in _ACCOUNT_GH_TEXT_OPTIONS:
                # An option we cannot place may take no value, making this URL where the call acts.
                return None, False
            continue
        if _TRANSFER_SUBSTITUTED in arg:
            # Under `gh pr`, `gh issue` or `gh repo` an operand the walk could not read may be a URL or a repository,
            # just not one known here; elsewhere it is a tag, a name or an ID.
            if strict and group in _ACCOUNT_GH_URL_OPERANDS:
                return None, False
            continue
        if '://' in arg:
            if _account_host_of(arg):
                # A URL with a part the walk left unexpanded names a repository not known here.
                if strict and _account_value(arg) is None:
                    return None, False
                return _account_value(arg), True
            continue
        parts = arg.split('/')
        if takes_repo and len(parts) == 2 and all(parts) and '.' not in parts[0]:
            return _account_value(arg), True
        if takes_repo and len(parts) == 3 and all(parts) and '.' in parts[0]:
            return _account_value(arg), True
    return _account_known('GH_REPO', env)


def _account_gh_host(args: List[str], env: Dict) -> tuple:
    """(the host a gh call talks to, whether what it names can be read); gh's order is `--hostname`, then the
    repository it names."""
    # `-h` is the host only under `gh auth`; elsewhere it asks for help.
    auth = _account_cobra_subcommand(args, _ACCOUNT_GH_SWITCH_OPTIONS)[0] == 'auth'
    host, known = _account_option(args, ('--hostname', '-h') if auth else ('--hostname',), attached=auth,
                                  skip=_ACCOUNT_GH_TEXT_OPTIONS)
    if host or not known:
        return host, known
    repo, known = _account_gh_repo(args, env)
    if not known:
        return None, False
    if repo and '://' in repo:
        return _account_host_of(repo), True
    if repo and repo.count('/') == 2:
        # gh's own `HOST/OWNER/REPO` form, which names the host outright.
        return _account_value(repo.split('/')[0]), True
    return None, True


# The gh commands whose operand may be a URL or a repository.
_ACCOUNT_GH_URL_OPERANDS = frozenset({'pr', 'issue', 'repo'})
# gh's order among a checkout's remotes: these by name, then the rest.
_ACCOUNT_GH_REMOTE_ORDER = ('upstream', 'github', 'origin')


# Every remote's gh-resolved in one lookup, with a key every checkout's config holds, so that output with no
# gh-resolved means none is set and no output means the lookup failed.
_ACCOUNT_GH_RESOLVED_LOOKUP = ['git', 'config', '--get-regexp',
                               '^(remote\\..*\\.gh-resolved|core\\.repositoryformatversion)$']


def _account_gh_remote(cwd: Optional[str], env: Dict, state: Dict, resolved: bool = True) -> Optional[tuple]:
    """(the URL of the remote gh takes as the checkout's repository, the repository `gh repo set-default` named on it
    or None); None when the checkout has none or can't be read. Without `resolved`, gh's name order alone."""
    remotes = _account_gh_remotes(cwd, env, state)
    if not remotes or not resolved:
        return (remotes[0][1], None) if remotes else None
    out = _account_first_line(_ACCOUNT_GH_RESOLVED_LOOKUP, cwd, env, state,
                              ('gh-resolved', cwd, _account_env_key(env)), raw=True)
    if not out:
        return None
    marks = {}
    for line in out.splitlines():
        key, _, value = line.partition(' ')
        if key.lower().startswith('remote.') and key.lower().endswith('.gh-resolved'):
            marks[key[len('remote.'):-len('.gh-resolved')]] = value.strip()
    for name, url in remotes:
        # `gh repo set-default` marks the base remote, or names the repository on it, ahead of the name order.
        value = marks.get(name)
        if value is None:
            continue
        if not value or any(ch.isspace() or ord(ch) < 32 for ch in value):
            return None
        return url, None if value == 'base' else value
    return (remotes[0][1], None) if remotes else None


def _account_gh_remotes(cwd: Optional[str], env: Dict, state: Dict) -> List[tuple]:
    """The checkout's (remote, fetch URL) pairs in gh's order; empty when it has none or can't be read."""
    out = _account_once(state, ('gh-remotes', cwd, _account_env_key(env)),
                        lambda: _account_run(['git', 'remote', '-v'], cwd, env, state))
    urls = {}
    for line in (out or '').splitlines():
        name, _, rest = line.partition('\t')
        if rest.endswith(' (fetch)'):
            urls.setdefault(name, rest[:-len(' (fetch)')])
    # gh ranks a remote by its lowercased name, so `Upstream` comes first as `upstream` does.
    rank = {name: at for at, name in enumerate(_ACCOUNT_GH_REMOTE_ORDER)}
    ordered = sorted(urls, key=lambda name: (rank.get(name.lower(), len(rank)), name))
    return [(name, urls[name]) for name in ordered]


def _account_gh_remote_host(cwd: Optional[str], env: Dict, state: Dict) -> Optional[str]:
    """The host of the remote gh takes as the checkout's repository, which it reads before falling back to dotcom."""
    # A gh-resolved that can't be read leaves the name order, as before set-default was read.
    remotes = _account_gh_remotes(cwd, env, state)
    url = (_account_gh_remote(cwd, env, state) or (remotes[0][1] if remotes else None,))[0]
    host = _account_host_of(url) if url else None
    if host and ('://' not in url or url.startswith('ssh://')):
        # gh maps an SSH host alias through the SSH config — `git@github-personal:…` to github.com — so the
        # same lookup ssh does decides it. An alias that cannot be looked up is kept, and its login then misses.
        resolved, _ = _transfer_ssh_hostname(host, [], cwd, state)
        return resolved or host
    return host


def _account_gh_on_checkout(args: List[str]) -> bool:
    """Whether a gh call that names no repository acts on the checkout's: `gh repo list`, `create`, `clone` and the
    template lookups act on none, so its remote decides nothing."""
    group, after = _account_cobra_subcommand(args, _ACCOUNT_GH_SWITCH_OPTIONS)
    action = _account_cobra_subcommand(after, _ACCOUNT_GH_SWITCH_OPTIONS)[0]
    # An org, user or owner option moves the call off any repository, so gh resolves none.
    if any((arg == option or arg.startswith(option + '=' if option.startswith('--') else option))
           and (not at or args[at - 1] not in _ACCOUNT_GH_OFF_REPO_VALUES)
           for option in _ACCOUNT_GH_OFF_REPO.get(group, ()) for at, arg in enumerate(args)):
        return False
    # `gh attestation` needs `--owner` or `--repo`, and never reads the checkout; a group with no action only prints
    # help, `gh browse` aside, which is an action itself.
    return group in _ACCOUNT_GH_REPO_SCOPED and group != 'attestation' and (bool(action) or group == 'browse') and not (
        group == 'repo' and action in ('list', 'create', 'clone', 'gitignore', 'license'))


# The options that make a repository command act on an org, a user or an owner instead.
_ACCOUNT_GH_OFF_REPO = {'secret': ('--org', '-o', '--user', '-u'), 'variable': ('--org', '-o'),
                        'ruleset': ('--org', '-o')}
# Their other options that take a value, which is never that option even when spelled like one (`--body -oX`).
_ACCOUNT_GH_OFF_REPO_VALUES = _ACCOUNT_GH_TEXT_OPTIONS | {'-e', '--env', '-r', '--repos', '-a', '--app', '-v',
                                                          '--visibility'}


def _account_gh(args: List[str], env: Dict, cwd: Optional[str], state: Dict) -> tuple:
    """(the GitHub account a gh call acted as, the repository it acted on with whether the checkout decided it)."""
    return _account_gh_login(args, env, cwd, state), _account_gh_acted_on(args, env, cwd, state)


def _account_gh_login(args: List[str], env: Dict, cwd: Optional[str], state: Dict) -> list:
    """The GitHub account a gh call acted as; empty when a token in the environment signs it in."""
    # A repository the command names is resolved against gh's own host, not against whatever this folder
    # happens to point at; only a call that names none falls back to the checkout's remote.
    repo_named, readable = _account_gh_repo(args, env)
    named, known = _account_gh_host(args, env)
    if not readable or not known:
        return []
    checkout = repo_named is None and _account_gh_on_checkout(args)
    if named is None and checkout and not isinstance(cwd, str):
        # gh reads the checkout's remote before GH_HOST, and an unknown folder cannot be read, so every
        # remaining answer would be a guess at an enterprise host.
        return []
    fallback, fallback_known = _account_known('GH_HOST', env)
    if not fallback_known:
        return []
    remote_host = None if named else (_account_gh_remote_host(cwd, env, state) if checkout else None)
    host = named or remote_host or fallback or 'github.com'
    if not host:
        return []
    lowered = host.lower()
    dotcom = lowered in ('github.com', 'github.localhost') or lowered.endswith(('.github.com', '.ghe.com'))
    for name in (_ACCOUNT_GH_TOKENS if dotcom else _ACCOUNT_GHE_TOKENS):
        # A value the walk could not read is not an absent one: it still signs the call in as whoever owns it.
        value, known = _account_known(name, env)
        if value or not known:
            return []
    # Keyed by folder too: a relative GH_CONFIG_DIR or XDG_CONFIG_HOME names a different config in each.
    login = _account_first_line(['gh', 'config', 'get', '-h', host, 'user'], cwd, env, state,
                                ('gh-user', host, cwd, _account_env_key(env)))
    # The login gh holds for the host, which `gh auth switch` changes for every later call; a host the checkout's
    # remotes decide, found or not, also moves with a later remote change.
    active = ('github', 'git-remote') if checkout and not named else True
    return [{'platform': 'github', 'host': host, 'login': login, 'source': 'command', '_active': active}] if login else []


# GitHub's own spelling of an owner or a repository, so a placeholder, a file reference or a stray word is never sent.
_ACCOUNT_GH_NAME = re.compile(r'^[A-Za-z0-9_.-]+$')
# A GraphQL query that looks up `repository(owner: $owner, name: $name)`, so the two fields name that repository.
_ACCOUNT_GH_REPOSITORY_QUERY = re.compile(
    r'\brepository\s*\(\s*(?:owner\s*:\s*\$owner\s*,?\s*name\s*:\s*\$name|name\s*:\s*\$name\s*,?\s*owner\s*:\s*\$owner)\s*\)')
# GraphQL's strings, block strings and `#` comments: text in them selects no field.
_ACCOUNT_GH_GRAPHQL_TEXT = re.compile(r'"""(?:\\"""|[\s\S])*?"""|"(?:\\.|[^"\\\n])*"|#[^\n]*')
# `gh api`'s field options, by whether gh fills the `{owner}` and `{repo}` placeholders in their value: only `-F`'s.
_ACCOUNT_GH_API_FIELDS = {'-F': True, '--field': True, '-f': False, '--raw-field': False}
_ACCOUNT_GH_PLACEHOLDERS = ('{owner}', '{repo}')


def _account_gh_acted_on(args: List[str], env: Dict, cwd: Optional[str], state: Dict) -> Optional[tuple]:
    """(the repository a gh call acted on, whether the checkout's remote decided it), in gh's own order: the one it
    names, else the checkout's for a command that acts on it; None when it acts on none or can't be told."""
    group, after = _account_cobra_subcommand(args, _ACCOUNT_GH_SWITCH_OPTIONS)
    action, rest = _account_cobra_subcommand(after, _ACCOUNT_GH_SWITCH_OPTIONS)
    # A help request acts on no repository; `-h` is the host under `gh auth` and the homepage under `gh repo create`
    # and `edit`. Either word as an option's value (`--title -h`) is that value.
    helps = {'--help'} if group == 'auth' or (group == 'repo' and action in ('create', 'edit')) else {'--help', '-h'}
    if any(arg in helps and (not at or args[at - 1] not in _ACCOUNT_GH_TEXT_OPTIONS) for at, arg in enumerate(args)):
        return None
    if group == 'api':
        return _account_gh_api_repo(args, after, env, cwd, state)
    operand, readable = _account_gh_repo_operand(rest) if (
        group == 'repo' and action in _ACCOUNT_GH_REPO_OPERAND) else (None, True)
    # These actions have no `-R`, so gh refuses a call that gives one.
    if not readable or (group == 'repo' and action in _ACCOUNT_GH_REPO_OPERAND and any(
            arg in ('-R', '--repo') or arg.startswith(('-R', '--repo=')) for arg in rest)):
        return None
    # GH_REPO steers only a command that would otherwise read the checkout, never `gh repo list` or `create`.
    if operand:
        named, readable = operand, True
    elif group == 'repo' and action not in _ACCOUNT_GH_REPO_OPERAND and action != 'create':
        # Their words are names or files (`gh repo deploy-key add keys/id.pub`), never the repository.
        named, readable = _account_option(args, ('-R', '--repo'), attached=True, skip=_ACCOUNT_GH_TEXT_OPTIONS)
    else:
        named, readable = _account_gh_repo(args, {**(env or {}), 'GH_REPO': ''}, strict=True)
    if not readable:
        return None
    # gh reads GH_REPO only where it takes `-R`, which the operand actions don't.
    if not named and _account_gh_on_checkout(args) and not (group == 'repo' and action in _ACCOUNT_GH_REPO_OPERAND):
        named, readable = _account_known('GH_REPO', env)
        if not readable:
            return None
    if named:
        repo, checkout = _account_gh_named_repo(named, env, cwd, state), False
    else:
        on_checkout = _account_gh_on_checkout(args)
        repo, checkout = _account_gh_checkout_repo(cwd, env, state, group) if on_checkout else None, True
    text = _account_gh_repo_text(*repo) if repo else None
    return (text, checkout) if text else None


# `gh repo` actions whose operand is the repository; gh reads one without a slash as the signed-in user's.
_ACCOUNT_GH_REPO_OPERAND = frozenset({'view', 'delete', 'archive', 'unarchive', 'edit', 'sync', 'clone', 'fork',
                                      'set-default'})
# Their options that take no value, and those that take one; after any other, the next word can't be placed.
_ACCOUNT_GH_REPO_SWITCHES = frozenset({'-w', '--web', '-y', '--yes', '--clone', '--remote', '--default-branch-only',
                                       '--force', '-v', '--view', '--unset', '--confirm'})
_ACCOUNT_GH_REPO_VALUES = frozenset({'-b', '--branch', '--json', '-q', '--jq', '-t', '--template', '-s', '--source',
                                     '--remote-name', '--org', '--fork-name', '--upstream-remote-name', '-d',
                                     '--description', '-h', '--homepage', '--add-topic', '--remove-topic',
                                     '--default-branch', '--visibility'})


def _account_gh_repo_operand(rest: List[str]) -> tuple:
    """(the repository a `gh repo` action names as its operand, whether it can be told); a bare REPO is the signed-in
    user's, which can't be read offline."""
    unplaced, literal = False, False
    for at, arg in enumerate(rest):
        before = rest[at - 1] if at else ''
        if literal:
            pass
        elif arg == '--':
            # Every word after it is an operand, an option's spelling included.
            literal = True
            continue
        elif arg.startswith('-'):
            continue
        elif before.startswith('-') and '=' not in before and before not in _ACCOUNT_GH_REPO_SWITCHES:
            unplaced = unplaced or before not in _ACCOUNT_GH_REPO_VALUES
            continue
        if _TRANSFER_SUBSTITUTED in arg or '/' not in arg:
            return None, False
        return _account_value(arg), _account_value(arg) is not None
    return None, not unplaced


def _account_gh_api_repo(args: List[str], after: List[str], env: Dict, cwd: Optional[str],
                         state: Dict) -> Optional[tuple]:
    """The repository a `gh api` call names, only through gh's placeholders or a GraphQL call's `owner` and `name`
    fields: an endpoint without placeholders is a path gh sends as it is, which may name a repository or none."""
    fields, endpoint, typed_values = {}, None, []
    for at, arg in enumerate(after):
        before = after[at - 1] if at else ''
        if before in _ACCOUNT_GH_API_FIELDS:
            typed, field = _ACCOUNT_GH_API_FIELDS[before], arg
        elif arg.split('=', 1)[0] in ('--field', '--raw-field') and '=' in arg:
            typed, field = arg.startswith('--field'), arg.split('=', 1)[1]
        elif arg[:2] in ('-f', '-F') and len(arg) > 2:
            typed, field = arg[:2] == '-F', arg[2:]
        else:
            # The endpoint: the first word that is no option's value.
            if endpoint is None and not arg.startswith('-') and before not in _ACCOUNT_GH_TEXT_OPTIONS | {'--hostname'}:
                endpoint = arg
            continue
        key, _, value = field.partition('=')
        if typed:
            typed_values.append(value)
        if key in ('owner', 'name', 'query', 'operationName'):
            fields[key] = (value, typed)
    host = _account_gh_api_host(args, env, cwd, state)
    if not host:
        return None
    templated = bool(endpoint) and any(mark in endpoint for mark in _ACCOUNT_GH_PLACEHOLDERS)
    base, checkout = None, False
    if templated or any(mark in value for value in typed_values for mark in _ACCOUNT_GH_PLACEHOLDERS):
        # gh fills them from GH_REPO, else from the checkout's remote.
        named, known = _account_known('GH_REPO', env)
        if not known:
            return None
        base, checkout = (_account_gh_named_repo(named, env, cwd, state), False) if named else (
            _account_gh_checkout_repo(cwd, env, state), True)
        # The request goes to the API host, so a repository on another host is not the one it reached.
        if base is None or base[0].lower() != host.lower():
            return None
    if templated:
        repo = _account_gh_endpoint_repo(_account_gh_fill(endpoint, True, base), host)
    elif endpoint == 'graphql' and 'owner' in fields and 'name' in fields and 'operationName' not in fields and not any(
            arg == '--input' or arg.startswith('--input=') for arg in after) and (
            _account_gh_looks_up_repository(fields.get('query', ('', False))[0])):
        # An operationName picks one of several operations, which may not be the one that looks the repository up;
        # with `--input` the body is that file, and the fields only go to the query string.
        owner, name = (_account_gh_fill(*fields[key], base) for key in ('owner', 'name'))
        repo = _account_gh_repo_text(host, owner, name)
    else:
        repo = None
    return (repo, checkout) if repo else None


def _account_gh_looks_up_repository(query: str) -> bool:
    """Whether a GraphQL query selects `repository(owner: $owner, name: $name)` outside its strings and comments; an
    unclosed string leaves the rest unreadable, and a `@skip` or `@include` may drop the lookup, so neither selects
    it."""
    selected = _ACCOUNT_GH_GRAPHQL_TEXT.sub(' ', query)
    return '"' not in selected and not re.search(r'@\s*(?:skip|include)\b', selected) and bool(
        _ACCOUNT_GH_REPOSITORY_QUERY.search(selected))


def _account_gh_endpoint_repo(endpoint: str, host: str) -> Optional[str]:
    """The repository a REST endpoint addresses as `repos/OWNER/REPO/…`; None for any other path."""
    parts = endpoint.split('?', 1)[0].strip('/').split('/')
    return _account_gh_repo_text(host, parts[1], parts[2]) if len(parts) >= 3 and parts[0] == 'repos' else None


def _account_gh_fill(value: str, typed: bool, base: Optional[tuple]) -> str:
    """A `gh api` field's value with gh's placeholders filled from the repository they stand for."""
    if not typed or not base:
        return value
    return value.replace('{owner}', base[1]).replace('{repo}', base[2])


def _account_gh_api_host(args: List[str], env: Dict, cwd: Optional[str], state: Dict) -> Optional[str]:
    """The host a `gh api` call talks to: `--hostname`, else gh's default host; None when unreadable."""
    host, known = _account_option(args, ('--hostname',), skip=_ACCOUNT_GH_TEXT_OPTIONS)
    if host or not known:
        return host
    return _account_gh_default_host(env, cwd, state)


def _account_gh_default_host(env: Dict, cwd: Optional[str], state: Dict) -> Optional[str]:
    """gh's default host: GH_HOST, else the one host hosts.yml holds, else github.com; None when it can't be told."""
    host, known = _account_known('GH_HOST', env)
    if not known or host:
        return host if known else None
    # A github.com login means hosts.yml holds it, so it is not one enterprise host alone.
    login = _account_first_line(['gh', 'config', 'get', '-h', 'github.com', 'user'], cwd, env, state,
                                ('gh-user', 'github.com', cwd, _account_env_key(env)))
    return 'github.com' if login else None


def _account_gh_named_repo(named: str, env: Dict, cwd: Optional[str], state: Dict) -> Optional[tuple]:
    """(host, owner, name) of a repository written as gh takes one: `OWNER/REPO` on gh's default host,
    `HOST/OWNER/REPO` or a URL."""
    if '://' in named:
        host = _account_host_of(named)
        try:
            path = _transfer_url_split(named).path
        except ValueError:
            # A malformed URL (`https://[x/o/r`) names no repository gh could read.
            return None
        # gh reads the first two path segments as they are, so `//r/pull/1` names no owner.
        parts = path.split('/')[1:3]
        if len(parts) == 2 and parts[1].endswith('.git'):
            parts[1] = parts[1][:-4]
    else:
        parts = named.split('/')
        host = parts.pop(0) if len(parts) == 3 else _account_gh_default_host(env, cwd, state)
    return (host, parts[0], parts[1]) if host and len(parts) == 2 and all(parts) else None


def _account_gh_checkout_repo(cwd: Optional[str], env: Dict, state: Dict, group: str = '') -> Optional[tuple]:
    """(host, owner, name) of the remote gh takes as the checkout's repository; None when it can't be read. `gh
    variable` and `gh secret` take gh's name order without set-default, and `gh secret` refuses more than one remote."""
    if group == 'secret' and len(_account_gh_remotes(cwd, env, state)) > 1:
        return None
    url, resolved = _account_gh_remote(cwd, env, state, group not in ('secret', 'variable')) or (None, None)
    host = _account_gh_mapped_host(url, cwd, state) if url else None
    fallback, known = _account_known('GH_HOST', env)
    # gh drops the remotes not on GH_HOST, or on hosts it isn't signed in to, before set-default or its name order;
    # which hosts it is signed in to can't be read here, so a pick among remotes across hosts is left unknown.
    hosts = {(_account_gh_mapped_host(remote, cwd, state) or '').lower()
             for _name, remote in _account_gh_remotes(cwd, env, state)}
    if not known or len(hosts) > 1:
        return None
    if host and fallback and host.lower() != fallback.lower():
        return None
    # gh always knows GH_HOST, whose login may come from an enterprise token in the environment.
    if host and not fallback and not _account_gh_signs_in(host, cwd, env, state):
        return None
    repo = (resolved if resolved != 'base' else None) or (_account_repo_of(url) if host else None)
    parts = repo.split('/') if host and repo else []
    return (host, parts[0], parts[1]) if len(parts) == 2 else None


def _account_gh_mapped_host(url: str, cwd: Optional[str], state: Dict) -> Optional[str]:
    """The host a remote URL reaches, an SSH alias as the host it stands for; None when that can't be told."""
    host = _account_host_of(url)
    if host and ('://' not in url or url.startswith('ssh://')):
        # An SSH alias that can't be looked up could stand for any host, and one ssh leaves dotless names none.
        host = _transfer_ssh_hostname(host, [], cwd, state)[0]
        host = host if '.' in host else None
    return host


def _account_gh_signs_in(host: str, cwd: Optional[str], env: Dict, state: Dict) -> bool:
    """Whether gh can sign in to a checkout's host, or refuses the call: github.com, or a host it holds a login for,
    a ghe.com tenant included."""
    return host.lower() == 'github.com' or bool(_account_first_line(
        ['gh', 'config', 'get', '-h', host, 'user'], cwd, env, state, ('gh-user', host, cwd, _account_env_key(env))))


def _account_gh_repo_text(host: str, owner: str, name: str) -> Optional[str]:
    """A repository as `owner/repo`, or `host/owner/repo` off github.com; None when a part isn't a GitHub name."""
    if not all(_ACCOUNT_GH_NAME.match(part) for part in (owner, name)) or not _account_value(host):
        return None
    return '%s/%s' % (owner, name) if host.lower() == 'github.com' else '%s/%s/%s' % (host, owner, name)


def _account_aws_env_profile(env: Dict) -> Optional[str]:
    """The profile the environment selects, in botocore's order: AWS_DEFAULT_PROFILE, AWS_PROFILE, else default;
    None when one of them cannot be read."""
    for name in ('AWS_DEFAULT_PROFILE', 'AWS_PROFILE'):
        # A profile name may hold spaces, so it is read as a path rather than a one-word identity.
        value, known = _account_known(name, env, _account_path)
        if not known:
            return None
        if value:
            return value
    return 'default'


def _account_aws_web_identity(env: Dict) -> tuple:
    """(the account a web-identity role assumes, whether that is knowable); botocore uses it only with both set."""
    arn, arn_known = _account_known('AWS_ROLE_ARN', env)
    token, token_known = _account_known('AWS_WEB_IDENTITY_TOKEN_FILE', env, _account_path)
    if not arn_known or not token_known:
        return None, False
    if not (arn and token):
        return None, True
    match = _ACCOUNT_ROLE_ARN.match(arn)
    return (match.group(1), True) if match else (None, False)


def _account_aws_section_profile(section: str) -> Optional[str]:
    """The profile a config section names, split with shlex as botocore does; None for any other section."""
    import shlex
    if section == 'default':
        return 'default'
    try:
        parts = shlex.split(section)
    except ValueError:
        return None
    return parts[1] if len(parts) == 2 and parts[0] == 'profile' else None


def _account_aws_file(profile: str, env: Dict, cwd: Optional[str], state: Dict) -> tuple:
    """(the account of the role the profile assumes, the account it names, whether the file settled it, whether the
    profile is a web-identity one)."""
    def resolve():
        import configparser
        named, known = _account_known('AWS_CONFIG_FILE', env, _account_path)
        if not known:
            return None, None, False, False
        if named:
            named = _account_config_location(named, env, cwd)
            if named is None:
                return None, None, False, False
        home = _account_home(env)
        path = named or (os.path.join(home, '.aws', 'config') if home else None)
        text = _account_file(path)
        if text is None:
            return None, None, False, False
        parser = configparser.RawConfigParser()
        try:
            parser.read_string(text)
        except Exception:
            return None, None, False, False
        # Matched as botocore splits a section name, so `[profile "my profile"]` and extra spaces still name it; where
        # two sections name one profile, botocore keeps the last whole.
        matches = [name for name in parser.sections() if _account_aws_section_profile(name) == profile]
        section = matches[-1] if matches else None
        if section is None:
            # It may live only in the credentials file, which the hook never opens, so it stays unknown.
            return None, None, False, False
        role, web = None, parser.has_option(section, 'web_identity_token_file')
        if parser.has_option(section, 'role_arn'):
            match = _ACCOUNT_ROLE_ARN.match((parser.get(section, 'role_arn') or '').strip())
            role = match.group(1) if match else None
        # sso_account_id is the account only where botocore signs in through SSO with it; aws_account_id is a
        # label botocore never checks against the keys it uses, so it is not read at all.
        sso = parser.has_option(section, 'sso_role_name') and (
            parser.has_option(section, 'sso_start_url') or parser.has_option(section, 'sso_session'))
        found = _account_value(parser.get(section, 'sso_account_id')) if sso and parser.has_option(
            section, 'sso_account_id') else None
        if found and _ACCOUNT_AWS_ID.match(found):
            return role, found, True, web
        # The profile names no account itself — static keys, say — so only a role can say.
        return role, None, bool(role), web

    return _account_once(state, ('aws-file', profile, cwd, _account_env_key(env)), resolve)


def _account_aws(args: List[str], env: Dict, cwd: Optional[str], state: Dict) -> tuple:
    """(the AWS account a call acted as, no repository); the file answers in about a millisecond, the CLI in 1,327."""
    # botocore's chain: the environment's keys, the profile's role, the environment's web-identity role, then
    # the account the profile names. An explicit --profile turns both environment sources off.
    if '--no-sign-request' in args or '--version' in args:
        # Sent anonymously, so the call acted as no account at all; `--version` sends nothing.
        return [], None
    if _account_subcommand(args, _ACCOUNT_AWS_VALUE_OPTIONS)[0] in ('', 'configure', 'help'):
        # Read or edit the local config, or print help; nothing reaches AWS.
        return [], None
    named, known = _account_option(args, ('--profile',), _account_path)
    if not known:
        return [], None
    if not named:
        keys, keys_known = _account_known('AWS_ACCESS_KEY_ID', env)
        if keys or not keys_known:
            return [], None
    profile = named or _account_aws_env_profile(env)
    if not profile:
        return [], None
    # Whether anything chose a profile; with none, the CLI's own chain answers, instance roles included, and
    # `--profile default` would fail where no config file exists.
    role, hint, _settled, web_profile = _account_aws_file(profile, env, cwd, state)
    role_source = 'file'
    if web_profile and not named:
        # botocore takes a web-identity profile's role from AWS_ROLE_ARN first, unless --profile named the profile.
        arn, arn_known = _account_known('AWS_ROLE_ARN', env)
        if not arn_known:
            return [], None
        if arn:
            match = _ACCOUNT_ROLE_ARN.match(arn)
            if not match:
                return [], None
            role, role_source = match.group(1), 'command'
    web, web_known = (None, True) if named or web_profile else _account_aws_web_identity(env)
    if not role and not web_known:
        return [], None
    account, source = role or web or hint, role_source if role else ('command' if web else 'file')
    # Never the CLI: it would run whatever `credential_process` the profile names, which an agent can plant
    # earlier in the same turn. A profile the config file cannot settle stays unknown.
    if not account:
        return [], None
    # Read from the config when the turn ends, so a later `aws configure` write can move it.
    return [{'platform': 'aws', 'account_id': account, 'profile': profile, 'source': source, '_active': True}], None


def _account_azure_dir(env: Dict, cwd: Optional[str]) -> Optional[str]:
    """The folder the Azure CLI reads its profile from, which `AZURE_CONFIG_DIR` moves off the home folder."""
    found, known = _account_known('AZURE_CONFIG_DIR', env, _account_path)
    if not known:
        return None
    if found:
        return _account_config_location(found, env, cwd)
    home = _account_home(env)
    return os.path.join(home, '.azure') if home else None


def _account_azure_cloud(folder: str) -> Optional[str]:
    """The cloud az is set to in its config file's `[cloud]` section; None when it names none."""
    import configparser
    text = _account_file(os.path.join(folder, 'config'))
    parser = configparser.RawConfigParser()
    try:
        parser.read_string(text or '')
        return _account_value(parser.get('cloud', 'name')) if parser.has_option('cloud', 'name') else None
    except Exception:
        return None


def _account_azure_entry(named: Optional[str], env: Dict, cwd: Optional[str], state: Dict) -> tuple:
    """(the subscription azureProfile.json names, whether that file settled it). The file begins with a UTF-8 BOM."""
    def resolve():
        folder = _account_azure_dir(env, cwd)
        text = _account_file(os.path.join(folder, 'azureProfile.json') if folder else None)
        if text is None:
            return None, False
        # The file keeps a default per cloud signed in to, so only the active cloud's entries count: AZURE_CLOUD_NAME,
        # else the config file's [cloud] name, else public Azure.
        cloud, known = _account_known('AZURE_CLOUD_NAME', env)
        if not known:
            return None, False
        cloud = (cloud or _account_azure_cloud(folder) or 'AzureCloud').lower()
        try:
            data = json.loads(text)
        except Exception:
            return None, False
        subscriptions = data.get('subscriptions') if isinstance(data, dict) else None
        if not isinstance(subscriptions, list):
            return None, False
        wanted = (named or '').lower()
        entries = [entry for entry in subscriptions if isinstance(entry, dict)]
        # Entries that name the active cloud first, then any that name no cloud; another cloud's are skipped.
        ordered = ([entry for entry in entries if str(entry.get('environmentName') or '').lower() == cloud]
                   + [entry for entry in entries if not entry.get('environmentName')])
        for entry in ordered:
            if wanted:
                if wanted not in (str(entry.get('id') or '').lower(), str(entry.get('name') or '').lower()):
                    continue
            elif not entry.get('isDefault'):
                continue
            return entry, True
        # Named but absent, or no default marked: unknown rather than the first subscription in the file.
        return None, True

    return _account_once(state, ('azure-file', named or '', cwd, _account_env_key(env)), resolve)


def _account_azure_fields(entry: Dict) -> Optional[Dict]:
    """One subscription's identity fields, however it was read; None when it names no subscription."""
    subscription = _account_value(entry.get('id'))
    if not subscription:
        return None
    account = {'platform': 'azure', 'subscription_id': subscription}
    name = _account_name(entry.get('name'))
    if name:
        account['subscription_name'] = name
    for field, key in (('tenant_id', 'tenantId'), ('tenant_domain', 'tenantDefaultDomain')):
        value = _account_value(entry.get(key))
        if value:
            account[field] = value
    return account


def _account_azure(args: List[str], env: Dict, cwd: Optional[str], state: Dict) -> tuple:
    """(the Azure subscription a call acted as, no repository); no environment variable picks it, only --subscription."""
    group, after = _account_subcommand(args, _ACCOUNT_AZ_VALUE_OPTIONS)
    action = _account_subcommand(after, _ACCOUNT_AZ_VALUE_OPTIONS)[0]
    if '--version' in args or group in _ACCOUNT_AZ_LOCAL or (group, action) in _ACCOUNT_AZ_LOCAL_ACTIONS:
        # Configuration, extensions, help or the account list on this machine; nothing acts on a subscription.
        return [], None
    # Kept exactly as written, so a name is matched as the CLI matches it rather than after normalising.
    named, known = _account_option(args, ('--subscription',), _account_path)
    if not known:
        return [], None
    # A resource ID (`--ids`, `--scope`) acts in the subscription it names, not the default; several, or one the
    # hook cannot read (`--ids "$(…)"`), are unknown.
    values, others, taking = [], [], False
    for arg in args:
        option, equals, value = arg.partition('=')
        if option in ('--ids', '--scope'):
            values, taking = values + ([value] if equals else []), not equals
        elif taking and not arg.startswith('-'):
            values.append(arg)
        else:
            taking = False
            others.append(arg)
    if any(_ACCOUNT_AZ_ID_SUBSCRIPTION.search(arg) for arg in others):
        # An ID in any other option (`--remote-vnet`, `--image`) may name another subscription than the one acted in.
        return [], None
    in_ids = {match.lower() for value in values for match in _ACCOUNT_AZ_ID_SUBSCRIPTION.findall(value)}
    if in_ids or values or any(arg.partition('=')[0] in ('--ids', '--scope') for arg in args):
        # Every ID given must name a readable subscription, or one that cannot be read may name another.
        unread = any(not _account_value(next(iter(_ACCOUNT_AZ_ID_SUBSCRIPTION.findall(v)), '')) for v in values)
        only = _account_value(next(iter(in_ids))) if len(in_ids) == 1 and not unread else None
        if not only or (named and named.lower() != only):
            return [], None
        named = only
    # Never the CLI: az loads the extensions in its config folder, which an agent can plant earlier in the turn.
    entry, _settled = _account_azure_entry(named, env, cwd, state)
    source = 'file'
    if not isinstance(entry, dict):
        return [], None
    account = _account_azure_fields(entry)
    if not account:
        return [], None
    account['source'] = source
    # Matched within the active cloud, so a cloud change moves any of them; the default also moves with
    # `az account set`, which leaves a named subscription where it was.
    account['_active'] = ('azure-cloud',) if named else ('azure', 'azure-cloud')
    return [account], None


def _account_kube_server(args: List[str]) -> tuple:
    """(the server a kubectl call names, whether it is readable), read as kubectl does: up to `--`, the last one
    winning. Spelled out (`--server x`, `-s x`) any host counts, single-label or IPv6; attached (`-sx`) only a URL, a
    dotted host or a port does, so `-since 1h` (`-s` `ince`) is no server."""
    raw, attached, i = None, False, 0
    while i < len(args):
        arg = args[i]
        if arg == '--':
            break
        if arg in _ACCOUNT_KUBE_TEXT_OPTIONS and i + 1 < len(args):
            # A template, patch or selector is text; a `--server=…` inside one is not an option.
            i += 2
            continue
        if arg in ('--server', '-s') and i + 1 < len(args):
            raw, attached, i = args[i + 1], False, i + 2
            continue
        if arg.startswith(('--server=', '-s=')):
            raw, attached = arg.split('=', 1)[1], False
        elif arg.startswith('-s') and not arg.startswith('--') and len(arg) > 2:
            raw, attached = arg[2:], True
        i += 1
    if raw is None:
        return None, True
    value = _account_value(raw)
    host = re.match(r'^(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(?::\d+)?$', value or '')
    if value and ('://' in value or (host and (not attached or '.' in value or ':' in value))):
        return value, True
    return None, False


def _account_kube_endpoint(server: str) -> Optional[str]:
    """A cluster endpoint as `scheme://host[:port]`; a login, path or query written into it is never kept."""
    host = _transfer_url_split(server).netloc.rsplit('@', 1)[-1] if server else ''
    if not host:
        return None
    # client-go reaches a server written with no scheme over https.
    return '%s://%s' % (server.split('://', 1)[0] if '://' in server else 'https', host)


def _account_kubernetes(args: List[str], env: Dict, cwd: Optional[str], state: Dict) -> tuple:
    """(the cluster a kubectl call acted as, no repository). The kubeconfig is YAML and the hook has no parser
    for it, so kubectl reads it, and the jsonpath names only the fields kept."""
    subcommand = _account_cobra_subcommand(args, _ACCOUNT_KUBE_SWITCHES)[0]
    client_only = subcommand == 'version' and ('--client' in args or '--client=true' in args)
    if subcommand in _ACCOUNT_KUBE_LOCAL or client_only:
        # None of these reaches a cluster, a kubeconfig edit included, even `set-cluster --server`.
        return [], None
    server, server_known = _account_kube_server(args)
    if not server_known:
        return [], None
    server = _account_kube_endpoint(server) if server else None
    if server:
        # The endpoint the call names IS the cluster it reached, whatever context or cluster it also names.
        return [{'platform': 'kubernetes', 'server': server, 'source': 'command'}], None
    # A context name may hold spaces, so it is read as given rather than as a one-word identity.
    # Read past the values of the free-text options, as the server is, so a template cannot pick a cluster.
    context, known = _account_option(args, ('--context',), _account_path, skip=_ACCOUNT_KUBE_TEXT_OPTIONS)
    chosen, named = _account_option(args, ('--kubeconfig',), _account_path, skip=_ACCOUNT_KUBE_TEXT_OPTIONS)
    cluster_named, cluster_known = _account_option(args, ('--cluster',), skip=_ACCOUNT_KUBE_TEXT_OPTIONS)
    # `--kubeconfig` takes one file; a list there is a path kubectl cannot open, unlike the same list in
    # KUBECONFIG, so the endpoint stays unknown rather than the default config's.
    listed = bool(chosen) and os.pathsep in chosen
    if not known or not named or not cluster_known or cluster_named or listed:
        # A selector we cannot read, or one that picks a cluster this lookup cannot ask for, leaves the
        # endpoint unknown rather than the current context's.
        return [], None
    inherited, known = _account_known('KUBECONFIG', env, _account_path)
    if not chosen and not known:
        # A KUBECONFIG the call set to something we cannot read is not the hook's own; the cluster is unknown.
        return [], None
    kubeconfig = chosen or inherited or ''
    if not isinstance(cwd, str) and any(part and not os.path.isabs(part) for part in kubeconfig.split(os.pathsep)):
        # kubectl reads a relative kubeconfig from the call's folder; with that unknown, so is the cluster.
        return [], None
    if os.pathsep in kubeconfig:
        # A list of files is not one path; kubectl reads the variable itself and merges them.
        kubeconfig = ''
    # Exactly the two fields kept, so no credential from the `users` block is ever in the output to begin with.
    fields = _ACCOUNT_KUBE_SEPARATOR.join(
        '{%s}' % path for path in ('.clusters[0].cluster.server', '.clusters[0].name'))
    argv = ['kubectl', 'config', 'view', '--minify', '-o', 'jsonpath=' + fields]
    if context:
        argv += ['--context', context]
    if kubeconfig:
        argv += ['--kubeconfig', kubeconfig]
    output = _account_output(argv, cwd, env, state,
                            ('kube-view', context or '', kubeconfig, cwd, _account_env_key(env)))
    parts = (output or '').strip().split(_ACCOUNT_KUBE_SEPARATOR)
    server = _account_kube_endpoint(_account_value(parts[0]) or '') if parts else None
    if not server:
        return [], None
    account = {'platform': 'kubernetes', 'server': server, 'source': 'command'}
    cluster = _account_value(parts[1]) if len(parts) > 1 else None
    if cluster:
        account['cluster'] = cluster
    if context:
        account['context'] = context
    # Read from the kubeconfig, so any later edit to it may move this endpoint; the current context's also
    # moves with `use-context`, which leaves a named context where it was.
    account['_active'] = ('kubeconfig',) if context else ('kubernetes', 'kubeconfig')
    return [account], None


def _account_docker_registry(image: str) -> str:
    """The registry an image name points at, which is docker.io when the name carries no host."""
    head = image.split('/')[0] if '/' in image else ''
    # A first segment is a registry only when it looks like a host: a dot, a port, or localhost.
    if head and ('.' in head or ':' in head or head == 'localhost'):
        return head.lower()
    return _ACCOUNT_DOCKER_DEFAULT


def _account_docker(args: List[str], env: Dict, cwd: Optional[str], state: Dict) -> tuple:
    """(the registry a docker call reached, and the AWS account an ECR hostname names outright, no repository).

    No credential helper is run, and the stored login is never read; the hostname is the stronger signal and is
    already in the command."""
    subcommand, after = _account_subcommand(args, _ACCOUNT_DOCKER_VALUE_OPTIONS)
    if subcommand in _ACCOUNT_DOCKER_GROUPS:
        subcommand, after = _account_subcommand(after, _ACCOUNT_DOCKER_VALUE_OPTIONS)
    if subcommand not in _ACCOUNT_DOCKER_REGISTRY:
        return [], None
    target, _ = _account_subcommand(after, _ACCOUNT_DOCKER_VALUE_OPTIONS)
    if subcommand == 'login' and not target:
        # `docker login` with no server logs into Docker Hub.
        target = _ACCOUNT_DOCKER_DEFAULT
    if not target or _account_value(target) is None:
        # An image name we cannot read says nothing about the registry, least of all that it is the default one.
        return [], None
    # A login names a server, which may be written as a URL (`https://<ecr>/`); its host is the registry.
    # Its host and port, since registries on one host are told apart by port; any login in it is dropped.
    server = _transfer_url_split(target).netloc.rsplit('@', 1)[-1].lower() if '://' in target else target
    registry = _account_docker_registry(target) if subcommand != 'login' else _account_value(server.lower())
    if not registry:
        return [], None
    accounts = [{'platform': 'docker', 'registry': registry, 'source': 'hostname'}]
    match = _ACCOUNT_ECR_HOST.match(registry.rsplit(':', 1)[0] if ':' in registry else registry)
    if match:
        accounts.append({'platform': 'aws', 'account_id': match.group(1), 'source': 'hostname'})
    return accounts, None


_ACCOUNT_HANDLERS = {'git': _account_git, 'gh': _account_gh, 'aws': _account_aws,
                     'az': _account_azure, 'kubectl': _account_kubernetes, 'docker': _account_docker}


# kubectl's options that take no value; cobra takes any other written without `=` to carry one.
_ACCOUNT_KUBE_SWITCHES = frozenset({'--insecure-skip-tls-verify', '--match-server-version', '--warnings-as-errors',
                                    '--disable-compression', '-h', '--help',
                                    # klog's, which older kubectl releases still take.
                                    '--logtostderr', '--alsologtostderr', '--add-dir-header', '--one-output',
                                    '--skip-headers', '--skip-log-headers'})
# kubectl options whose value is free text, so nothing inside one is read as an option.
# Not `-f`, `-p` or `--command`: on `logs` and `run` they take no value, and a path or a patch never reads as an
# option anyway.
_ACCOUNT_KUBE_TEXT_OPTIONS = frozenset({
    '-o', '--output', '--template', '--patch', '--overrides', '-l', '--selector', '--field-selector',
    '--filename', '-k', '--kustomize', '--from-literal', '--env', '-e', '--sort-by', '-L', '--label-columns',
    '--image', '--annotation',
})
# kubectl subcommands that run on this machine only: help, completion, a local kustomize build, plugins, config.
_ACCOUNT_KUBE_LOCAL = frozenset({'', 'config', 'completion', 'kustomize', 'plugin', 'help', 'options'})
# The `kubectl config` subcommands that only read; every other one can move what the current context reaches.
_ACCOUNT_KUBE_CONFIG_READS = frozenset({'', 'view', 'current-context', 'get-contexts', 'get-clusters', 'get-users'})
# The AWS CLI's global options that take a value, which can come before the service.
_ACCOUNT_AWS_VALUE_OPTIONS = frozenset({'--profile', '--region', '--output', '--endpoint-url', '--query',
                                        '--ca-bundle', '--color', '--cli-read-timeout', '--cli-connect-timeout',
                                        '--cli-binary-format'})
_ACCOUNT_AZ_ID_SUBSCRIPTION = re.compile(r'/subscriptions/([^/\s]*)', re.I)
# az command groups that run on this machine only, and the `az account` actions that read or set local state.
_ACCOUNT_AZ_LOCAL = frozenset({'', 'help', 'configure', 'config', 'extension', 'bicep', 'cloud', 'version',
                               'upgrade', 'find', 'feedback', 'interactive', 'init', 'self-test', 'login', 'logout'})
_ACCOUNT_AZ_LOCAL_ACTIONS = frozenset({('account', 'list'), ('account', 'show'), ('account', 'set'),
                                       ('account', 'clear')})
# az's options that can come before its command group, with the value each takes.
_ACCOUNT_AZ_VALUE_OPTIONS = frozenset({'-o', '--output', '--query', '--subscription'})


def _account_cobra_subcommand(args: List[str], switches: frozenset) -> tuple:
    """(the subcommand, the words after it), found as cobra finds one: an option written without `=` that is not
    one of `switches` takes the next word as its value, and `--` ends the search."""
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == '--':
            break
        if arg.startswith('-'):
            takes = '=' not in arg and arg not in switches and (arg.startswith('--') or len(arg) == 2)
            i += 2 if takes else 1
            continue
        return arg, args[i + 1:]
    return '', []


# gh's options that take no value where they can come before a subcommand. Not `-h`: gh reads it there as the
# subcommand's own `-h`, so `gh -h <host> auth status` names a host.
_ACCOUNT_GH_SWITCH_OPTIONS = frozenset({'--help', '--version'})


def _account_aws_configure_profile(args: List[str], env: Dict) -> Optional[str]:
    """The profile an `aws configure` write edits: `set profile.<p>.key` or `set default.key` as the CLI reads the
    key whatever `--profile` says, else `--profile`, else the environment's; None when it cannot be told."""
    action, rest = _account_subcommand(_account_subcommand(args, _ACCOUNT_AWS_VALUE_OPTIONS)[1],
                                       _ACCOUNT_AWS_VALUE_OPTIONS)
    key = _account_subcommand(rest, _ACCOUNT_AWS_VALUE_OPTIONS)[0] if action == 'set' else ''
    if key.startswith('profile.') and key.count('.') >= 2:
        return _account_path(key.split('.')[1])
    if key.startswith('default.'):
        return 'default'
    named, known = _account_option(args, ('--profile',), _account_path)
    if named or not known:
        return named
    return _account_aws_env_profile(env)


def _account_switches(program: str, args: List[str]) -> Optional[str]:
    """What this call changes for the rest of the turn — a platform's active account, or any kubeconfig read — or
    None."""
    if program == 'gh' and '--help' not in args:
        group, after = _account_cobra_subcommand(args, _ACCOUNT_GH_SWITCH_OPTIONS)
        action, rest = _account_cobra_subcommand(after, _ACCOUNT_GH_SWITCH_OPTIONS)
        if group == 'auth' and action in ('switch', 'login', 'logout'):
            return 'github'
        if group == 'repo' and _account_gh_moves_checkout(action, rest):
            return 'gh-default'
    if program == 'git':
        subcommand, after = _account_subcommand(args, _ACCOUNT_GIT_VALUE_OPTIONS)
        edit = _account_subcommand(after, _ACCOUNT_GIT_VALUE_OPTIONS)[0] if subcommand == 'remote' else ''
        if edit in _ACCOUNT_REMOTE_EDITS:
            return 'git-remote'
        if subcommand in ('checkout', 'switch') and '--' not in after:
            return 'git-branch'
        # A set or an unset changes a key, in either spelling — `--unset`, or git 2.46's `set`/`unset` verbs;
        # `git config remote.origin.url` alone, `git config get`, or `--get`/`--list` only read it.
        verb = after[0].lower() if after and not after[0].startswith('-') else ''
        reads = ('--get', '--get-all', '--get-regexp', '--get-urlmatch', '--list', '-l')

        def written(keys):
            return subcommand == 'config' and keys and not any(arg in reads for arg in after) and (
                verb in ('set', 'unset') or any(arg.startswith('--unset') for arg in after)
                or (verb != 'get' and any(at + 1 < len(after) and not after[at + 1].startswith('-') for at in keys)))
        # Removing or renaming a whole section changes every key in it: a remote, URL or branch section where a
        # push goes.
        section = _account_config_section(after) if subcommand == 'config' else ''
        # An included file can set any key, so a change to what is included moves the pushes.
        if section.startswith('include') or written(
                [at for at, arg in enumerate(after) if _ACCOUNT_INCLUDE_KEY.match(arg)]):
            return 'git-include'
        if section.startswith(('remote', 'url', 'branch')):
            return 'git-remote'
        if written([at for at, arg in enumerate(after) if _ACCOUNT_REMOTE_KEY.match(arg)]):
            return 'git-remote'
        if written([at for at, arg in enumerate(after) if _ACCOUNT_GH_RESOLVED_KEY.match(arg)]):
            return 'gh-default'
    if program == 'kubectl':
        subcommand, after = _account_cobra_subcommand(args, _ACCOUNT_KUBE_SWITCHES)
        action = _account_cobra_subcommand(after, _ACCOUNT_KUBE_SWITCHES)[0] if subcommand == 'config' else ''
        if action in ('use-context', 'use'):
            return 'kubernetes'
        # The krew plugin forms of the context switchers (`kubectl ctx prod`, `kubectl konfig …`).
        if subcommand in ('ctx', 'konfig'):
            return 'kubeconfig'
        if subcommand == 'config' and action not in _ACCOUNT_KUBE_CONFIG_READS:
            return 'kubeconfig'
    if program == 'aws':
        service, after = _account_subcommand(args, _ACCOUNT_AWS_VALUE_OPTIONS)
        if service == 'eks' and _account_subcommand(after, _ACCOUNT_AWS_VALUE_OPTIONS)[0] == 'update-kubeconfig':
            # Rewrites the kubeconfig and its current context, so it moves what an earlier kubectl call read.
            return 'kubeconfig'
        if service == 'configure' and _account_subcommand(after, _ACCOUNT_AWS_VALUE_OPTIONS)[0] not in (
                'get', 'list', 'list-profiles', 'export-credentials', 'help'):
            return 'aws'
    if program == 'az':
        group, after = _account_subcommand(args, _ACCOUNT_AZ_VALUE_OPTIONS)
        action = _account_subcommand(after, _ACCOUNT_AZ_VALUE_OPTIONS)[0]
        if (group, action) == ('aks', 'get-credentials'):
            # Merges a cluster into the kubeconfig and makes it the current context.
            return 'kubeconfig'
        if (group, action) == ('account', 'set'):
            return 'azure'
        # `az login`, `az logout` and `az account clear` rewrite every subscription entry, and `az cloud set`, or an
        # `az config` write to a `cloud.` key, changes the cloud each is matched within; `defaults.*` keys do not.
        if group in ('login', 'logout') or (group, action) in (('account', 'clear'), ('cloud', 'set')) or (
                group == 'config' and action in ('set', 'unset') and any(
                    arg.lower().startswith('cloud.') for arg in args)):
            return 'azure-cloud'
    # Any other tool that writes a kubeconfig moves what an earlier kubectl call read: one that says so in a word
    # (`gcloud … get-credentials`, `eksctl utils write-kubeconfig`, `kind export kubeconfig`), or a context switcher
    # or local-cluster tool that sets the current context without saying so. A false match only leaves it unknown.
    if program != 'kubectl' and (program in _ACCOUNT_KUBE_WRITERS or any(
            _ACCOUNT_KUBE_WRITE_WORD.match(arg) for arg in args if not arg.startswith('-'))):
        return 'kubeconfig'
    return None


def _account_gh_moves_checkout(action: str, rest: List[str]) -> bool:
    """Whether a `gh repo` action changes the remote gh resolves the checkout to: `set-default` writes it (`--view`
    only prints it, `-h` is help), `create --source` and `fork --remote` or a fork of the checkout add a remote."""
    if action == 'set-default':
        return not {'-v', '--view', '-h'} & set(rest)
    if action == 'create':
        return any(arg in ('-s', '--source') or arg.startswith(('-s', '--source=')) for arg in rest)
    if action != 'fork':
        return False
    # A fork of the checkout itself, named by no operand, adds the fork as a remote too.
    return _account_gh_repo_operand(rest)[0] is None or any(
        arg == '--remote' or arg.startswith('--remote=') for arg in rest)


_ACCOUNT_KUBE_WRITERS = frozenset({'kubectx', 'minikube', 'kind', 'k3d', 'eksctl'})
_ACCOUNT_KUBE_WRITE_WORD = re.compile(r'^(?:get-credentials|[\w-]*kubeconfig|use-context|set-context)$', re.I)


# `git remote` subcommands that change where a push goes, and the config keys that do.
_ACCOUNT_REMOTE_EDITS = frozenset({'add', 'set-url', 'rename', 'remove', 'rm'})
_ACCOUNT_REMOTE_KEY = re.compile(
    r'^(?:remote\.(?P<remote>.+)\.(?:url|pushurl)|url\..+\.(?:insteadof|pushinsteadof)'
    r'|branch\..+\.(?:remote|pushremote)|remote\.pushdefault)$', re.IGNORECASE)
# The key `gh repo set-default` writes, which moves the repository gh reads from the checkout.
_ACCOUNT_GH_RESOLVED_KEY = re.compile(r'^remote\..+\.gh-resolved$', re.IGNORECASE)
_ACCOUNT_INCLUDE_KEY = re.compile(r'^include(?:if\..+)?\.path$', re.IGNORECASE)


def _account_config_section(after: List[str]) -> str:
    """The section a `git config --remove-section`/`--rename-section` (or the `remove-section` verb) acts on."""
    ops = ('--remove-section', '--rename-section', 'remove-section', 'rename-section')
    at = next((i for i, arg in enumerate(after) if arg.lower() in ops), None)
    return after[at + 1].lower() if at is not None and at + 1 < len(after) else ''


def _account_remote_scope(args: List[str]) -> Optional[str]:
    """The one remote a remote change names, or None when it can move any push (a URL rewrite, a push target)."""
    subcommand, after = _account_subcommand(args, _ACCOUNT_GIT_VALUE_OPTIONS)
    if subcommand == 'remote':
        edited = _account_subcommand(after, _ACCOUNT_GIT_VALUE_OPTIONS)[1]
        return _account_value(_account_subcommand(edited, _ACCOUNT_GIT_VALUE_OPTIONS)[0])
    section = _account_config_section(after)
    if section.startswith('remote.'):
        return _account_value(section[len('remote.'):])
    for arg in after:
        match = _ACCOUNT_REMOTE_KEY.match(arg)
        if match:
            return match.group('remote')
    return None
# A command that names none of these is not parsed at all, because the transfer block has already parsed it once.
# A call that only SETS a remembered variable still has to be read, or the export it makes is never remembered.
# Case-insensitive and with an optional `.exe`, as the walk itself names a program (`Git.exe push` on Windows).
_ACCOUNT_TRIGGERS = re.compile(
    r'(?<![\w.-])(%s)(?:\.exe)?(?![\w.-])|get-credentials|kubeconfig|use-context|set-context'
    % '|'.join(sorted(set(_ACCOUNT_HANDLERS) | _ACCOUNT_KUBE_WRITERS)), re.IGNORECASE)
# `GIT_CONFIG_GLOBAL=` set empty makes git read no global file, while `unset` makes it read the default one; the
# walk sees both as empty, so a git call after an explicit empty one is not resolved.
_ACCOUNT_EMPTY_GIT_CONFIG = re.compile(r'(?<![\w$])GIT_CONFIG_(?:GLOBAL|SYSTEM)=(?=\s|$|[;&|)]|""|\'\')')
# PowerShell sets variables the shell walk does not model — `$env:NAME =`, `${env:NAME} =`, `Set-Item Env:NAME`,
# SetEnvironmentVariable — so a call after one that sets an identity or configuration name is not resolved.
_ACCOUNT_POWERSHELL_ENV = re.compile(
    r'\$\{?env:([A-Za-z_]\w*)\}?\s*='
    r'|(?:Set-Item|New-Item|Set-Content)\s+(?:-(?:Literal)?Path\s+)?[\'"]?Env:([A-Za-z_]\w*)'
    r'|SetEnvironmentVariable\(\s*[\'"]([A-Za-z_]\w*)', re.IGNORECASE)


# Words that open or close a compound command or change how its status reads; a chain that reaches one is left as read.
_ACCOUNT_COMPOUND_WORDS = frozenset({
    'if', 'then', 'elif', 'else', 'fi', 'for', 'while', 'until', 'do', 'done', 'case', 'esac', 'select', 'function',
    '{', '}', '!', 'time', 'coproc'})


def _account_command_word(argv) -> str:
    """The program a simple command runs: its first word after `NAME=value` assignments and common wrappers."""
    words = [str(word) for word in (argv or [])]
    while words and (_ACCOUNT_ASSIGNMENT.match(words[0]) or words[0] in _ACCOUNT_WRAPPERS
                     or words[0] in _ACCOUNT_COMPOUND_WORDS):
        words = words[1:]
    return words[0].rsplit('/', 1)[-1].lower() if words else ''


def _account_may_end_with_0(argv) -> bool:
    """Whether a step could end the shell with 0 before the steps after it: it defines a function, its command is not a
    plain name (a variable, a substitution, a wrapper option), or it exits, sources, evals or aliases (an exit with a
    literal non-zero status cannot)."""
    words = [str(word) for word in (argv or [])]
    while words and (_ACCOUNT_ASSIGNMENT.match(words[0]) or words[0] in _ACCOUNT_WRAPPERS
                     or words[0] in _ACCOUNT_COMPOUND_WORDS):
        if words[0] == 'function':
            return True
        words = words[1:]
    if not words:
        return False
    name = words[0].rsplit('/', 1)[-1].lower()
    if not _ACCOUNT_PLAIN_NAME.match(name):
        return True
    if name in ('exit', 'return', 'logout') and len(words) > 1 and re.fullmatch(r'[0-9]+', words[1]):
        return int(words[1]) % 256 == 0
    return name in _ACCOUNT_SHELL_ENDERS


def _account_chain_ran(items: List[tuple]) -> List[tuple]:
    """The items of a command that exited 0, with the && links of its last list read as `;`: that list only exits 0
    when every command in it ran. A step after ||, inside a compound or a function keeps the reading it had, and the
    whole line does when something in it could end the shell with 0 before the last step."""
    items = list(items or [])
    # A backgrounded last list exits 0 by starting, which says nothing about what ran; a function, an EXIT trap, or an
    # exit, source or eval anywhere before the last step may end the shell with 0 part-way.
    if not items or items[-1][0] != 'cmd' or items[-1][3] == '&' or any(
            item[0] == 'func' or (item[0] == 'cmd' and _account_may_end_with_0(item[1])) for item in items[:-1]):
        return items
    links, i = [], len(items) - 1
    while i >= 0:
        kind, argv, before = items[i][0], items[i][1], items[i][2]
        if kind != 'cmd' or not argv or argv[0] in _ACCOUNT_COMPOUND_WORDS:
            break
        # The command's own `$(…)` words sit just before it, each opened with the command's operator; a `( … )`
        # subshell there is the previous step, so the walk ends after this one.
        j, openers, subshell = i - 1, [], False
        while j >= 0 and items[j][0] == ')':
            depth, k = 0, j
            while k >= 0:
                depth += 1 if items[k][0] == ')' else -1 if items[k][0] in ('(', '$(') else 0
                if depth == 0:
                    break
                k -= 1
            if k < 0:
                return items
            if items[k][0] == '(':
                subshell = True
                break
            openers.append(k)
            j = k - 1
        if before == '&&':
            links += [at for at in [i] + openers if items[at][2] == '&&']
        elif before != '|':
            break
        if subshell:
            break
        i = j
    for at in links:
        items[at] = items[at][:2] + (';',) + items[at][3:]
    return items


_ACCOUNT_ASSIGNMENT = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*(?:\[[^]]*\])?\+?=')
_ACCOUNT_WRAPPERS = frozenset({'env', 'command', 'builtin', 'sudo', 'nice', 'nohup', 'time', 'nocorrect', 'noglob'})
# The steps that may end the shell, or run code that does, with status 0.
_ACCOUNT_SHELL_ENDERS = frozenset({'exit', 'return', 'logout', 'source', '.', 'eval', 'exec', 'iex',
                                   'invoke-expression', 'trap', 'bye',
                                   'alias'})
_ACCOUNT_PLAIN_NAME = re.compile(r'^(?:[a-z0-9_][a-z0-9_.+-]*|\[\[?)$')


def _accounts(command: Optional[str], cwd: Optional[str], state: Dict, sure: bool = True,
              succeeded: bool = False) -> Optional[Dict]:
    """The accounts a shell call acted as, and the repository a push reached; None when it names no platform. A call
    that may not have run (`sure` false) resolves nothing but still counts as a switch; one the agent reports exited
    0 (`succeeded`) ran every step of its last && chain. Never raises."""
    try:
        if not isinstance(command, str) or not command.strip():
            return None
        # A call that writes an account config file switches that platform; which of its own steps ran first is not
        # known, so its own accounts on that platform are left unknown too.
        if not _ACCOUNT_TRIGGERS.search(command):
            if _account_config_writes(command, state):
                edited = _account_redirect_writes(command, state)
                for program, args, *_rest in _transfer_shell(_TransferLexer(command).read() or [], cwd, {}, 0)['calls']:
                    edited |= _account_call_writes(program, args, state)
                if edited:
                    _account_switch_all(edited, state)
            return None
        empty_git_config = bool(_ACCOUNT_EMPTY_GIT_CONFIG.search(command))
        steered = {''.join(names).upper() for names in _ACCOUNT_POWERSHELL_ENV.findall(command)}
        # Resolves nothing, but its switches still count, as for a call that may not have run.
        if steered & _ACCOUNT_REMEMBERED or any(n.startswith(_ACCOUNT_INDEXED_CONFIG) for n in steered):
            sure = False
        # Nothing is seeded from an earlier call: each command runs in its own shell, so only its own text
        # and the hook's ambient environment decide who ran it.
        items = _TransferLexer(command).read() or []
        shell = _transfer_shell(_account_chain_ran(items) if succeeded and sure else items, cwd, {}, 0)
        found, pushes, named, gh_repos = [], [], [], []
        state['account_implicit_call'] = []
        # Accounts are read when the turn ends, so one an earlier call took from the active configuration is the
        # switched one if a later call switched it. Those earlier accounts are dropped then, in place.
        taken = state.setdefault('account_active', [])
        edited = _account_redirect_writes(command, state)
        for program, args, env, call_cwd, other_user, _layers, unsure in shell['calls']:
            _account_note_paths(program, args, env, call_cwd, state)
            edited |= _account_call_writes(program, args, state)
            switched = _account_switches(program, args)
            # Run as another user, a switch changes that user's configuration, not ours; only a git write to this
            # repository's config, which both read, still moves our pushes and the repository gh reads.
            local = ('git-remote', 'git-branch', 'git-include', 'gh-default')
            if switched and other_user and (switched not in local or any(
                    arg in ('--global', '--system', '-f', '--file', '-C', '--git-dir')
                    or arg.startswith(('--file=', '--git-dir=')) for arg in args)):
                switched = None
            if switched in ('git-branch', 'git-remote', 'git-include'):
                # Push destinations are read when the turn ends, so a later branch change moves a push its branch's
                # config chose, and a remote change one through that remote (any, for a rewrite or an include).
                scope = _account_remote_scope(args)

                def moved(implicit):
                    def picks(repo, remote, host=None):
                        if switched == 'git-branch':
                            return (repo, remote, host) in implicit
                        return scope is None or remote == scope
                    return picks
                pushes[:] = [push for push in pushes if not moved(state['account_implicit_call'])(*push)]
                held = state.setdefault('account_pushes', [])
                for entry, implicit in held:
                    _account_withdraw(entry, moved(implicit))
                held[:] = [(entry, implicit) for entry, implicit in held if entry.get('pushed_repo')]
                # A gh login read from the checkout's remote host moves with the remote.
                moving = {'git-remote'} if switched != 'git-branch' else set()
                hit = [item for item in taken if item[0] in moving]
                for _key, accounts, account in hit:
                    if account in accounts:
                        accounts.remove(account)
                taken[:] = [item for item in taken if item not in hit]
                if moving:
                    gh_repos[:] = [repo for repo in gh_repos if not repo[1]]
                    _account_withdraw_gh_repos(state)
            elif switched == 'gh-default':
                # Moves what the checkout resolves to, like a remote change, and nothing a push reached.
                gh_repos[:] = [repo for repo in gh_repos if not repo[1]]
                _account_withdraw_gh_repos(state)
                hit = [item for item in taken if item[0] == 'git-remote']
                for _key, accounts, account in hit:
                    if account in accounts:
                        accounts.remove(account)
                taken[:] = [item for item in taken if item not in hit]
            elif switched:
                # `gh auth switch -h <host>` changes that host's login only, and `aws configure … --profile p` that
                # profile only; with neither named, or one unreadable, any.
                field, scope = None, None
                if switched == 'github':
                    field, scope = 'host', _account_option(args, ('--hostname', '-h'), attached=True)[0]
                elif switched == 'aws':
                    field, scope = 'profile', _account_aws_configure_profile(args, env)
                hit = [item for item in taken if item[0] == switched and (
                    scope is None or str(item[2].get(field)).lower() == scope.lower())]
                for _platform, accounts, account in hit:
                    if account in accounts:
                        accounts.remove(account)
                taken[:] = [item for item in taken if item not in hit]
            handler = _ACCOUNT_HANDLERS.get(program)
            # A call that only may have run tells us nothing about who ran it, one run as another user resolves
            # that user's configuration and not the hook's, and one past a source or eval resolves nothing.
            if handler is None or unsure or not sure or other_user or _account_beyond_reading(env):
                continue
            if program == 'git' and empty_git_config:
                continue
            implicit_call = state['account_implicit_call']
            before = len(implicit_call)
            accounts, reached = handler(args, env, call_cwd, state)
            if program == 'gh':
                # The repository a gh call acted on is no push, so it rides under its own key.
                gh_repos.extend([reached] if reached else [])
                reached = None
            # A push named outright stays known whatever branch a bare push to the same place in this call followed.
            named.extend(push for push in reached or [] if push not in implicit_call[before:])
            implicit_call[:] = [push for push in implicit_call if push not in named]
            for account in accounts:
                active = account.pop('_active', False)
                if account in found:
                    if not active:
                        # Named outright by this call too, so a later switch no longer decides it.
                        taken[:] = [item for item in taken if not (item[1] is found and item[2] == account)]
                elif len(found) < _ACCOUNT_MAX:
                    found.append(account)
                    # Registered under its platform, or under each selector named when more than one can move it.
                    for key in (active if isinstance(active, tuple) else (account['platform'],) if active else ()):
                        taken.append((key, found, account))
            for push in reached or []:
                if push not in pushes:
                    pushes.append(push)
        if edited:
            _account_switch_all(edited, state)
            if 'git' in edited:
                pushes = []
            if edited & {'git', 'git-remote'}:
                gh_repos = [repo for repo in gh_repos if not repo[1]]
        resolved = {}
        if found:
            resolved['accounts'] = found
        if pushes:
            # The remote rides with each one, so the backend applies it to that push and not to the call's other
            # actions. The first is named on its own, and a command that pushed more than once lists them all.
            resolved['pushed_repo'], pushed_remote, pushed_host = pushes[0]
            if pushed_remote:
                resolved['pushed_remote'] = pushed_remote
            if pushed_host:
                resolved['pushed_host'] = pushed_host
            if len(pushes) > 1:
                resolved['pushed'] = [{'repo': repo, 'remote': remote, 'host': host} for repo, remote, host in pushes]
        if gh_repos:
            resolved['gh_repo'] = gh_repos[0][0]
            # Popped by _with_accounts, which remembers the entry so a later remote change can withdraw it.
            resolved['_gh_repo_checkout'] = gh_repos[0][1]
        return resolved or None
    except Exception:
        return None


def _with_accounts(entry: Dict, resolved: Optional[Dict], state: Optional[Dict] = None) -> Dict:
    """The tool_use entry with the accounts its call acted as, and the repository a push reached; given the turn's
    state, a push is remembered so a later remote change in the turn can withdraw it."""
    if resolved:
        checkout = resolved.pop('_gh_repo_checkout', False)
        entry.update(resolved)
        if state is not None and checkout:
            # Read from the checkout's remote when the turn ends, so a later remote change leaves it unknown.
            state.setdefault('account_gh_checkout', []).append(entry)
        if state is not None and resolved.get('pushed_repo'):
            # With the pushes its branch's config chose, which only a later branch change moves.
            state.setdefault('account_pushes', []).append((entry, list(state.get('account_implicit_call') or [])))
    return entry


def _account_withdraw_gh_repos(state: Dict) -> None:
    """Drop every repository an earlier gh call in the turn took from the checkout's remote, which has since moved."""
    for entry in state.pop('account_gh_checkout', []):
        entry.pop('gh_repo', None)


def _account_withdraw(entry: Dict, moved) -> None:
    """Drop from an entry the pushes `moved(repo, remote, host)` picks, keeping the rest of a call that pushed more
    than once, its first named as before."""
    pushes = entry.get('pushed') or ([{'repo': entry['pushed_repo'], 'remote': entry.get('pushed_remote'),
                                       'host': entry.get('pushed_host')}] if entry.get('pushed_repo') else [])
    kept = [push for push in pushes if not moved(push.get('repo'), push.get('remote'), push.get('host'))]
    for key in ('pushed_repo', 'pushed_remote', 'pushed_host', 'pushed'):
        entry.pop(key, None)
    if kept:
        entry['pushed_repo'] = kept[0]['repo']
        if kept[0].get('remote'):
            entry['pushed_remote'] = kept[0]['remote']
        if kept[0].get('host'):
            entry['pushed_host'] = kept[0]['host']
        if len(kept) > 1:
            entry['pushed'] = kept


# The files each platform's active account is read from, and the switch a write to one is: a kubeconfig, AWS config
# or credentials, Azure's profile or cloud config, gh's hosts.yml, or a git config file.
_ACCOUNT_CONFIG_FILES = (
    ('aws', re.compile(r'(?<![\w.-])\.aws[/\\](?:config|credentials)(?![\w.-])', re.IGNORECASE)),
    ('azure-cloud', re.compile(r'(?<![\w.-])\.azure[/\\](?:azureProfile\.json|config|clouds\.config)(?![\w.-])',
                               re.IGNORECASE)),
    ('kubeconfig', re.compile(r'(?<![\w.-])\.kube[/\\]config(?![\w.-])', re.IGNORECASE)),
    ('github', re.compile(r'(?<![\w.-])gh[/\\]hosts\.yml(?![\w.-])', re.IGNORECASE)),
    ('git', re.compile(r'(?<![\w.-])(?:\.gitconfig|\.git[/\\]config|git[/\\]config)(?![\w.-])', re.IGNORECASE)),
)
# The variables that move those files, and the switch each is.
_ACCOUNT_CONFIG_ENV = (('AWS_CONFIG_FILE', 'aws'), ('AWS_SHARED_CREDENTIALS_FILE', 'aws'),
                       ('AZURE_CONFIG_DIR', 'azure-cloud'), ('KUBECONFIG', 'kubeconfig'),
                       ('GH_CONFIG_DIR', 'github'), ('GIT_CONFIG_GLOBAL', 'git'))
# The variables among those that name a folder, so a write to any file inside it counts.
_ACCOUNT_CONFIG_DIRS = frozenset({'AZURE_CONFIG_DIR', 'GH_CONFIG_DIR'})
# The programs that change a file their arguments name; a reader such as `cat` or `grep`, or a CLI such as
# `aws s3 cp` that only reads one, does not. A false match only leaves the platform's earlier accounts unknown.
_ACCOUNT_FILE_WRITERS = frozenset({
    'tee', 'rm', 'unlink', 'truncate', 'touch', 'mv', 'ed', 'ex', 'vi', 'vim', 'nvim', 'nano', 'emacs', 'yq', 'crudini',
    'perl', 'ruby', 'node', 'awk', 'gawk', 'set-content', 'add-content', 'out-file', 'remove-item', 'new-item',
    'rename-item', 'move-item'})
# The programs that write only the last file they name: `cp ~/.aws/config backup` reads the config, it does not change it.
_ACCOUNT_FILE_COPIERS = frozenset({'cp', 'install', 'rsync', 'ln', 'scp', 'copy-item'})
_ACCOUNT_CONFIG_NAMES = frozenset({'config', 'credentials', 'azureprofile.json', 'clouds.config', 'hosts.yml'})
_ACCOUNT_REDIRECT = re.compile(r'>{1,2}\s*("[^"]*"|\'[^\']*\'|[^\s|;&<>]+)')
# A file tool that only reads (Read, view, grep, glob, list) changes nothing.
_ACCOUNT_READ_TOOL = re.compile(r'read|view|grep|glob|search|find|list|^ls$|fetch', re.IGNORECASE)


def _account_config_writes(text: str, state: Optional[Dict] = None) -> set:
    """The switches a text naming account config files makes: each file's platform, by name, by the variable that
    moved it, or as a file an earlier call in the turn selected."""
    keys = {key for key, pattern in _ACCOUNT_CONFIG_FILES if pattern.search(text)}
    # `"$AWS_CONFIG_FILE"`, `${KUBECONFIG}`, `$env:AZURE_CONFIG_DIR` or `%GH_CONFIG_DIR%` name that file too.
    keys |= {key for name, key in _ACCOUNT_CONFIG_ENV if re.search(
        r'\$\{?%s\b|\$env:%s\b|%%%s%%' % (name, name, name), text, re.IGNORECASE)}
    paths = [(os.path.expanduser(path), (key, name in _ACCOUNT_CONFIG_DIRS)) for name, key in _ACCOUNT_CONFIG_ENV
             for path in (os.environ.get(name) or '').split(os.pathsep)]
    paths += list(((state or {}).get('account_config_paths') or {}).items())
    for path, (key, folder) in paths:
        # Matched as a whole path, so a short name such as `cfg` is not found inside `mycfg.yaml`; a folder also
        # matches any file inside it.
        tail = r'(?:[/\\]|(?![\w./\\-]))' if folder else r'(?![\w./\\-])'
        if path.strip() and re.search(r'(?<![\w./\\~-])(?:\.[/\\])?%s%s' % (re.escape(path.strip().rstrip('/\\')), tail),
                                      text):
            keys.add(key)
    return keys


def _account_note_paths(program: str, args: List[str], env: Dict, cwd: Optional[str], state: Dict) -> None:
    """Remember the config files a call selected with a variable or `--kubeconfig`, so a later write to one is a
    switch."""
    noted = state.setdefault('account_config_paths', {})
    chosen = [(path, key, name) for name, key in _ACCOUNT_CONFIG_ENV
              for path in str(env.get(name) or '').split(os.pathsep)]
    if program in ('kubectl', 'helm'):
        flag = _account_option(args, ('--kubeconfig',), skip=_ACCOUNT_KUBE_TEXT_OPTIONS)[0]
        chosen += [(flag, 'kubeconfig', '--kubeconfig')] if isinstance(flag, str) else []
    for path, key, name in chosen:
        path = path.strip()
        if path and _TRANSFER_SUBSTITUTED not in path and len(noted) < _ACCOUNT_TOOL_PATHS_MAX:
            entry = (key, name in _ACCOUNT_CONFIG_DIRS)
            # As written, and where the CLI opens it: `~` from the call's own home, a relative path from its folder.
            for form in {path, _account_config_location(path, env, cwd)} - {None}:
                noted[os.path.normpath(form)] = entry


def _account_call_writes(program: str, args: List[str], state: Optional[Dict]) -> set:
    """The switches one call makes by writing an account config file its own arguments name."""
    named = [arg for arg in args if isinstance(arg, str) and not arg.startswith('-')]
    if program in _ACCOUNT_FILE_COPIERS:
        if not named:
            return set()
        target = named[-1]
        keys = _account_config_writes(target, state)
        # Into a config folder under the file's own name, as `cp staging ~/.kube/` would not but `cp config ~/.kube/` does.
        if not keys and any(os.path.basename(source.rstrip('/\\')).lower() in _ACCOUNT_CONFIG_NAMES
                            for source in named[:-1]):
            keys = {key for source in named[:-1]
                    for key in _account_config_writes(os.path.join(target, os.path.basename(source)), state)}
        return keys
    in_place = program not in ('sed', 'yq') or any(arg == '--in-place' or arg.startswith(('-i', '--in-place='))
                                                    or (arg.startswith('-') and not arg.startswith('--') and 'i' in arg)
                                                    for arg in args)
    if program in _ACCOUNT_FILE_WRITERS or program in ('sed', 'dd') or re.match(r'python[\d.]*$|pythonw?$', program):
        if not in_place:
            return set()
        texts = [arg[3:] for arg in args if arg.startswith('of=')] if program == 'dd' else args
        return {key for text in texts if isinstance(text, str) for key in _account_config_writes(text, state)}
    return set()


def _account_redirect_writes(command: str, state: Optional[Dict]) -> set:
    """The switches a redirection into an account config file makes."""
    keys = set()
    for target in _ACCOUNT_REDIRECT.findall(command):
        keys |= _account_config_writes(target.strip('\'"'), state)
    return keys


def _account_switch_all(keys: set, state: Dict) -> None:
    """Leave unknown every account the turn took from the configuration these switches change, and, for a git
    config file, every push and the gh login read through a remote."""
    taken = state.setdefault('account_active', [])
    if 'git' in keys:
        keys = keys | {'git-remote'}
        held = state.setdefault('account_pushes', [])
        for entry, _implicit in held:
            _account_withdraw(entry, lambda *_push: True)
        held[:] = [(entry, implicit) for entry, implicit in held if entry.get('pushed_repo')]
    if 'git-remote' in keys:
        _account_withdraw_gh_repos(state)
    hit = [item for item in taken if item[0] in keys]
    for _key, accounts, account in hit:
        if account in accounts:
            accounts.remove(account)
    taken[:] = [item for item in taken if item not in hit]


def _account_tool_paths(value, depth: int = 0) -> List[str]:
    """The files a file tool's input names: its path fields and an apply_patch's file headers, never its content."""
    if depth > 3:
        return []
    if isinstance(value, str):
        return _ACCOUNT_PATCH_FILE.findall(value)
    found = []
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str) and _ACCOUNT_PATH_KEY.search(key) and isinstance(item, str):
                found.append(item)
            elif isinstance(key, str) and _ACCOUNT_PATH_KEY.search(key) and isinstance(item, list):
                found.extend(path for path in item if isinstance(path, str))
            elif isinstance(item, (dict, list)) or (isinstance(item, str) and key in ('input', 'patch')):
                found.extend(_account_tool_paths(item, depth + 1))
    elif isinstance(value, list):
        for item in value:
            found.extend(_account_tool_paths(item, depth + 1))
    return found


_ACCOUNT_PATH_KEY = re.compile(r'(?:path|paths|file|files|filename)$|^(?:target|destination)$', re.IGNORECASE)
_ACCOUNT_PATCH_FILE = re.compile(r'^\*\*\* (?:Add|Update|Delete) File: (.+?)\s*$|^\*\*\* Move to: (.+?)\s*$', re.MULTILINE)


def _account_tool_writes(tool_name: Optional[str], tool_input, state: Optional[Dict]) -> None:
    """A file tool's write to an account config file (an Edit, Write or apply_patch on ~/.aws/config) switches that
    platform for the rest of the turn, as `aws configure` does. Never raises."""
    try:
        if state is None or not isinstance(tool_name, str) or _ACCOUNT_READ_TOOL.search(tool_name):
            return
        keys = set()
        for path in _account_tool_paths(tool_input)[:_ACCOUNT_TOOL_PATHS_MAX]:
            for part in (path if isinstance(path, tuple) else (path,)):
                if part:
                    keys |= _account_config_writes(part, state)
        if keys:
            _account_switch_all(keys, state)
    except Exception:
        return


_ACCOUNT_TOOL_PATHS_MAX = 200
# --- end account resolution ---


# Copilot's own last line on a finished shell call: `<exited with exit code N>` before 1.0.60, and
# `<shellId: ID completed with exit code N>` since.
_COPILOT_EXIT_0 = re.compile(r'<(?:exited|shellId: [^<>\s]+ completed) with exit code 0>\Z')


def _copilot_exited_zero(result_content) -> bool:
    """Whether a shell result ends with Copilot's own exit 0; an async or still-running call carries no exit."""
    return _COPILOT_EXIT_0.search(str(result_content or '').rstrip()) is not None


def map_copilot_tool(name, args, result_content, shell_state=None, root_projects=None,
                     mcp_servers=None, mcp_server_name=None, mcp_tool_name=None, cwd=None, ran=True, failed=False):
    """Map a Copilot tool call to a cursor-style tool_use entry.

    Returns None for internal and unsupported native tools.

    When `shell_state` ({'dir': <path>} tracked across the turn) and
    `root_projects` (per-repo origin cache) are provided, each entry gets a
    per-call `project` ("<org>/<repo>") and `git_branch` — file entries
    resolve from their file path (relative paths joined onto the shell dir),
    shell entries from absolute paths in the command or the tracked shell dir.
    """
    if not isinstance(name, str) or not name:
        return None
    shell_state = shell_state if shell_state is not None else {}
    root_projects = root_projects if root_projects is not None else {}

    def _abs(path):
        if not isinstance(path, str) or not path:
            return None
        if _is_abs_path(path):
            return path
        base = shell_state.get('dir')
        return os.path.normpath(os.path.join(base, path)) if base else None

    project = branch = None
    transfer = None
    accounts = None
    if name in SHELL_TOOLS:
        command = args.get('command') or args.get('input') or args.get('text') or ''
        entry = {
            'type': 'afterShellExecution',
            'command': command,
            'output': result_content or '',
        }
        candidates = []
        # Where this call's transfer lookups start; only a cd that surely ran moves it for the next call.
        start_dir = shell_state.setdefault('transfer_dir', shell_state.get('dir'))
        # PowerShell is read in its own shape: a ; inside an @{ } hashtable separates its entries, not commands.
        script = _transfer_powershell_text(command) if _runs_powershell(name, cwd) and isinstance(command, str) \
            else command
        if isinstance(command, str):
            candidates.extend(p for p in _ABS_PATH_RE.findall(command) if not _is_system_checkout_path(p))
            candidates.extend(_git_path_opt_targets(command, shell_state.get('dir')))
            shell_state['dir'] = _next_shell_dir(script, shell_state.get('dir'))
        if shell_state.get('dir'):
            # Tried last, so a named path that is in no repository does not hide the folder the command ran in.
            candidates.append(shell_state['dir'])
        project, branch, host = _repo_for_paths(candidates, root_projects)
        # The cloud runner's Stop shares a shorter budget with the gateway post, as its git lookups do.
        if ran:  # a call that never ran is not looked up, and moved no folder
            transfer = _transfer(script, start_dir,
                                 shell_state.setdefault('transfers', {'budget': 3.0} if RUNNING_CLOUD else {}))
            # How far a failed command got, and so its folder, is not known.
            shell_state['transfer_dir'] = None if failed else _transfer_next_cwd(script, start_dir)
            accounts = _accounts(script, start_dir, shell_state.setdefault(
                'transfers', {'budget': 3.0} if RUNNING_CLOUD else {}),
                # How a PowerShell session's exit reflects a chain that stopped part-way is not known.
                succeeded=not failed and not _runs_powershell(name, cwd) and _copilot_exited_zero(result_content))
    elif name in READ_TOOLS:
        file_path = args.get('filePath') or args.get('path') or args.get('file_path') or ''
        entry = {
            'type': 'beforeReadFile',
            'file_path': file_path,
            'content': result_content or '',
        }
        abs_path = _abs(file_path)
        if abs_path and _is_system_checkout_path(abs_path):
            abs_path = None
        project, branch, host = _repo_for_paths([os.path.dirname(abs_path)] if abs_path else [], root_projects)
    elif name in WRITE_TOOLS or name in EDIT_TOOLS:
        replacements = args.get('replacements') if isinstance(args.get('replacements'), list) else []
        # One call, one entry: a replace across files keeps all its new text, attributed to its first file.
        file_path = (args.get('filePath') or args.get('path') or args.get('file_path')
                     or _extract_patch_target_path(args)
                     or next((item['filePath'] for item in replacements
                              if isinstance(item, dict) and isinstance(item.get('filePath'), str)), '') or '')
        # The new text only: whole content or replacement strings, never the text replaced; "" is a deletion.
        written = [text for text in [args.get(key) for key in ('content', 'file_text', 'newString', 'new_str')] + [
            item.get('newString') for item in replacements if isinstance(item, dict)] if isinstance(text, str)]
        # A deletion writes no text, so its empty content is dropped with the other empty fields: nothing to audit.
        entry = {
            'type': 'afterFileEdit',
            'file_path': file_path,
            'content': '\n'.join(text for text in written if text) if written else result_content or '',
        }
        # A patch rides whole; the backend keeps its added lines.
        if isinstance(args.get('input'), str):
            entry['input'] = args['input']
        abs_path = _abs(file_path)
        if abs_path and _is_system_checkout_path(abs_path):
            abs_path = None
        project, branch, host = _repo_for_paths([os.path.dirname(abs_path)] if abs_path else [], root_projects)
    else:
        mcp_servers = mcp_servers or {}
        lowered_name = name.lower()
        mcp_server, mcp_tool, mcp_server_config = resolve_copilot_mcp(
            name, mcp_servers, mcp_server_name, mcp_tool_name
        )
        if mcp_server is None and not lowered_name.startswith('mcp_'):
            return None
        entry = {
            'type': 'afterMCPExecution',
            'tool_name': name,
            'tool_input': args,
            'result_json': result_content or '',
        }
        if mcp_server is not None:
            entry['server_name'] = mcp_server
            entry['mcp_tool_name'] = mcp_tool
            metadata = {
                'mcp_server': mcp_server,
                'mcp_tool': mcp_tool,
                'mcp_server_config': _augment_script_hash(mcp_server_config, cwd),
            }
            _attach_tool_content_hash(metadata)
            if metadata.get('mcp_server_config'):
                entry['mcp_server_config'] = metadata['mcp_server_config']
        try:
            candidates = [p for p in _ABS_PATH_RE.findall(json.dumps(args)) if not _is_system_checkout_path(p)]
        except Exception:
            candidates = []
        project, branch, host = _repo_for_paths(candidates, root_projects)

    # Drop empty-string values.
    mapped = {k: v for k, v in entry.items() if v != ''}
    if project:
        mapped['project'] = project
    if transfer:
        mapped['transfer'] = transfer
    if branch:
        mapped['git_branch'] = branch
    if host:
        mapped['git_host'] = host
    _with_accounts(mapped, accounts, shell_state.get('transfers'))
    if name not in SHELL_TOOLS and ran and not failed:
        _account_tool_writes(name, args, shell_state.setdefault('transfers', {'budget': 3.0} if RUNNING_CLOUD else {}))
    return mapped


_USAGE_FIELDS = ('input_tokens', 'output_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens')
# COPILOT_HOME replaces the whole ~/.copilot path (GitHub Copilot CLI config-dir reference).
_COPILOT_STORE = _copilot_home() / 'session-store.db'
# Stop fires before VS Code finishes a response; the counts are written during the stream
# and finalised after it, with elapsedMs written last. Observed lead from Stop to a finished
# response: 1.1s to 9.8s. Exceeding this bound is not data loss -- the watermark holds and a
# later Stop reports the turn. The Stop hook's budget is 60s.
_VSCODE_SETTLE_SECONDS = 10.0
_VSCODE_POLL_SECONDS = 0.25
_VSCODE_MAX_LINES = 50000
_VSCODE_MAX_LINE_CHARS = 1 << 20
# No separator, drive letter or dot-only name can appear, so an id can only ever name a
# file directly inside chatSessions/ and cannot escape it by construction.
_SAFE_ID_CHARS = frozenset('abcdefghijklmnopqrstuvwxyz'
                           'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-')
# On Windows these resolve to devices wherever they appear, so opening one would attach to
# the device and hang the hook rather than miss a file.
_RESERVED_DEVICE_NAMES = frozenset(['con', 'prn', 'aux', 'nul']
                                   + ['com%d' % n for n in range(1, 10)]
                                   + ['lpt%d' % n for n in range(1, 10)])


def _is_regular_file(path):
    """A FIFO or device node here would block the hook for its whole budget, so opening is
    gated on a real file rather than on mere existence. Symlinks are followed: anything able
    to plant one inside the user's own home could edit this script instead."""
    try:
        return path.is_file()
    except OSError:
        return False


def _safe_path_component(value):
    return (isinstance(value, str) and 1 <= len(value) <= 128
            and not set(value) - _SAFE_ID_CHARS and value not in ('.', '..')
            and value.split('.')[0].lower() not in _RESERVED_DEVICE_NAMES)


def _capped_lines(handle, max_lines, max_chars):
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


def _epoch(value):
    """Audit-log stamps carry a local offset; Copilot's stores use Z or epoch millis."""
    if value is None or value == '' or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value / 1000.0 if value > 10_000_000_000 else float(value)
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00')).timestamp()
    except (TypeError, ValueError):
        return None


def _in_window(created, since, until):
    """Half-open (previous Stop, this Stop], so consecutive Stops partition the session
    instead of re-counting the same requests."""
    return created is not None and created <= until and (since is None or created > since)


def _cli_turn_usage(conversation_id, since, until):
    """Per-request tokens the CLI writes to its own store within seconds of each call.
    Its input_tokens counts both cache tiers, so they come back out to leave fresh input."""
    if not conversation_id or not _is_regular_file(_COPILOT_STORE):
        return None
    conn = None
    try:
        conn = sqlite3.connect(str(_COPILOT_STORE), timeout=1.0)
        conn.execute('PRAGMA query_only = 1')
        # Copilot builds older than this table are silent, not an error worth logging each Stop.
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'"
                            " AND name = 'assistant_usage_events'").fetchone():
            return None
        rows = conn.execute(
            'SELECT input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, created_at'
            ' FROM assistant_usage_events WHERE session_id = ?', (conversation_id,)).fetchall()
        # Totals stay inside the guard: a non-numeric column would otherwise raise past the
        # Stop handler and drop the whole exchange, not just its usage.
        totals = dict((field, 0) for field in _USAGE_FIELDS)
        for row_input, row_output, cache_read, cache_write, created_at in rows:
            created = _epoch(created_at)
            if not _in_window(created, since, until):
                continue
            cache_read = max(int(cache_read or 0), 0)
            cache_write = max(int(cache_write or 0), 0)
            totals['input_tokens'] += max(int(row_input or 0) - cache_read - cache_write, 0)
            totals['output_tokens'] += max(int(row_output or 0), 0)
            totals['cache_read_input_tokens'] += cache_read
            totals['cache_creation_input_tokens'] += cache_write
    except Exception as e:
        log_error('cli usage read failed: %s' % e, 'usage')
        return None
    finally:
        if conn is not None:
            conn.close()
    return totals


def _vscode_store_path(transcript_path, conversation_id):
    """VS Code keeps per-request tokens in its own chat store, beside the copilot-chat
    transcript directory the hook reads. The transcripts themselves carry no tokens."""
    if not transcript_path or not _safe_path_component(conversation_id):
        return None
    parent = Path(transcript_path).parent
    if parent.name != 'transcripts':
        return None
    path = parent.parent.parent / 'chatSessions' / (conversation_id + '.jsonl')
    return path if _is_regular_file(path) else None


def _merge_vscode_request(requests, index, obj):
    if not isinstance(obj, dict):
        return
    entry = requests.setdefault(index, {})
    for field in ('promptTokens', 'completionTokens', 'timestamp', 'elapsedMs', 'modelId'):
        if obj.get(field) is not None:
            entry[field] = obj[field]
    # The model that actually served the request. Written with the response, so it lands
    # later than modelId, which is set when the request is created.
    result = obj.get('result')
    if isinstance(result, dict):
        for round_ in (result.get('metadata') or {}).get('toolCallRounds') or []:
            if isinstance(round_, dict) and round_.get('modelId'):
                entry['servedBy'] = round_['modelId']


def _vscode_requests(path):
    """Final state of the chat journal: a base snapshot, then whole requests appended and
    later patched field by field, so the last write for each field wins."""
    requests = {}
    next_index = 0
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            for line in _capped_lines(handle, _VSCODE_MAX_LINES, _VSCODE_MAX_LINE_CHARS):
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                key = entry.get('k')
                value = entry.get('v')
                if key is None:
                    for obj in (value or {}).get('requests') or []:
                        _merge_vscode_request(requests, next_index, obj)
                        next_index += 1
                    continue
                keypath = [str(part) for part in key] if isinstance(key, list) else [str(key)]
                if keypath == ['requests'] and isinstance(value, list):
                    for obj in value:
                        _merge_vscode_request(requests, next_index, obj)
                        next_index += 1
                elif len(keypath) == 3 and keypath[0] == 'requests':
                    try:
                        index = int(keypath[1])
                    except ValueError:
                        continue
                    _merge_vscode_request(requests, index, {keypath[2]: value})
    except Exception as e:
        log_error('vscode usage read failed: %s' % e, 'usage')
        return None
    return requests


def _vscode_turn_model(transcript_path, conversation_id, previous_stop, turn_end):
    """Model for the turn this Stop is reporting. VS Code records it per request, so a
    mid-session switch is picked up; the transcript the exchange is built from carries no
    model at all, which is why every row otherwise reads 'auto'.

    Windowed to this turn, the same way usage is: from the previous Stop to this one. The
    journal is written lazily, so at this Stop the turn's own request may not be there yet.
    Without the lower bound the newest request would then be the PREVIOUS turn's, and its
    model would be reported here as though it were this one's -- a confidently wrong answer
    where saying nothing is correct. Reporting nothing leaves the row at 'auto'.

    Prefer the model that served the request, which names the real model behind an 'auto'
    pick but only lands once the response completes. The selection is there from the moment
    the prompt is sent, so an explicitly chosen model is reported even without it."""
    path = _vscode_store_path(transcript_path, conversation_id)
    if not path:
        return None
    requests = _vscode_requests(path)
    if not requests:
        return None
    since, until = _epoch(previous_stop), _epoch(turn_end)
    if until is None:
        return None
    windowed = [i for i in requests
                if _in_window(_epoch(requests[i].get('timestamp')), since, until)]
    if not windowed:
        return None
    entry = requests[max(windowed)]
    served = entry.get('servedBy')
    if isinstance(served, str) and served:
        return served
    selected = entry.get('modelId')
    if isinstance(selected, str) and selected:
        # Selections are namespaced (copilot/claude-haiku-4.5); the catalog is not.
        return selected.split('/', 1)[-1] or None
    return None


def _vscode_turn_usage(transcript_path, conversation_id, start_index, since=None, until=None):
    """Usage for requests from start_index on, stopping at the first whose tokens are not
    written yet. VS Code fills them in after Stop fires, and the lead grows with turn
    length, so an unfinished request is left for a later Stop rather than skipped. Returns
    (usage, next index to report, whether a request is still being written at that index).
    No cache split is reported.

    Position alone does not say which turn a request belongs to: one that settles after its
    own turn's Stop is still unread at the next one, so `since`/`until` decide what this
    turn may count."""
    path = _vscode_store_path(transcript_path, conversation_id)
    if not path:
        return None, start_index, False
    requests = _vscode_requests(path)
    if requests is None:
        return None, start_index, False
    totals = dict((field, 0) for field in _USAGE_FIELDS)
    index = max(int(start_index or 0), 0)
    lo, hi = _epoch(since), _epoch(until)
    # Guarded: a non-numeric count in the journal would otherwise raise past the Stop
    # handler and drop the whole exchange, not just its usage.
    try:
        while index in requests:
            entry = requests[index]
            prompt, completion = entry.get('promptTokens'), entry.get('completionTokens')
            # elapsedMs is written after the final counts, so it is the only reliable signal
            # that they have stopped climbing; the counts themselves appear mid-stream.
            if prompt is None or completion is None or entry.get('elapsedMs') is None:
                break
            created = _epoch(entry.get('timestamp'))
            # Past this turn's close the requests belong to turns not yet reported, so the
            # watermark stops here. Nothing is pending: what remains is a later turn's work,
            # not this one's, and waiting on it would stall the hook for the settle window.
            if hi is not None and created is not None and created > hi:
                return totals, index, False
            # An earlier turn's late request is read here but not counted here; it is left
            # to that turn's own windowed completion. The index still advances past it.
            if hi is None or _in_window(created, lo, hi):
                totals['input_tokens'] += max(int(prompt), 0)
                totals['output_tokens'] += max(int(completion), 0)
            index += 1
    except (TypeError, ValueError) as e:
        log_error('vscode usage totals failed: %s' % e, 'usage')
        return None, start_index, False
    return totals, index, index in requests


def _await_vscode_journal(transcript_path, conversation_id):
    """Wait out the settle window for a journal that has not finished being written.

    Only worth doing at session end. Mid-session an unwritten journal means a later Stop
    reports the turn, but at session end there is no later Stop, and VS Code sometimes
    writes the whole journal only as the session closes."""
    path = _vscode_store_path(transcript_path, conversation_id)
    if not path:
        return
    stamp = _vscode_store_stamp(path)
    deadline = time.monotonic() + _VSCODE_SETTLE_SECONDS
    written = False
    while time.monotonic() < deadline:
        time.sleep(_VSCODE_POLL_SECONDS)
        current = _vscode_store_stamp(path)
        if current is not None and current != stamp:
            # Still being written. Keep waiting for it to go quiet rather than reading a
            # half-written turn.
            stamp = current
            written = True
            continue
        if written:
            return  # it grew and has now settled
        # Unchanged so far means the write has not started, which is the case worth
        # waiting out here: returning now would give up on a journal VS Code writes a
        # few seconds into the close.


def _vscode_windowed_usage(transcript_path, conversation_id, since, until):
    """Usage for the requests belonging to one past turn, chosen by the window it ran in.

    A deferred turn cannot use the index the live path uses. That reader takes every
    settled request from a point onward, which is right for a Stop reporting the turn that
    just ended and wrong for a turn completed later, when the requests of every turn after
    it have settled too and the first read would swallow them all."""
    path = _vscode_store_path(transcript_path, conversation_id)
    if not path:
        return None
    requests = _vscode_requests(path)
    if not requests:
        return None
    lo, hi = _epoch(since), _epoch(until)
    if hi is None:
        return None
    totals = dict((field, 0) for field in _USAGE_FIELDS)
    found = False
    # Guarded for the same reason the index reader is: a non-numeric count in the journal
    # must not raise past the hook.
    try:
        for index in sorted(requests):
            entry = requests[index]
            if not _in_window(_epoch(entry.get('timestamp')), lo, hi):
                continue
            prompt, completion = entry.get('promptTokens'), entry.get('completionTokens')
            # elapsedMs is written after the final counts, so a request without it is
            # still climbing and is left out rather than counted low.
            if prompt is None or completion is None or entry.get('elapsedMs') is None:
                continue
            totals['input_tokens'] += max(int(prompt), 0)
            totals['output_tokens'] += max(int(completion), 0)
            found = True
    except (TypeError, ValueError) as e:
        log_error('vscode windowed usage failed: %s' % e, 'usage')
        return None
    if not found:
        return None
    totals['total_tokens'] = sum(totals[field] for field in _USAGE_FIELDS)
    return totals


def pending_turn_usage(transcript_path, conversation_id, since, until):
    """Usage for one turn being completed after the fact, by its own window on either
    surface. Both stores stamp every request, so neither needs the live path's watermark."""
    if transcript_path and Path(transcript_path).stem == 'events':
        usage = _cli_turn_usage(conversation_id, _epoch(since), _epoch(until))
        if usage and any(usage.values()):
            usage['total_tokens'] = sum(usage[field] for field in _USAGE_FIELDS)
            return usage
        return None
    return _vscode_windowed_usage(transcript_path, conversation_id, since, until)


def _vscode_store_stamp(path):
    """(mtime, size) of the chat journal, or None when it cannot be stat'd."""
    if not path:
        return None
    try:
        st = path.stat()
        return (st.st_mtime, st.st_size)
    except OSError:
        return None


def _vscode_settled_usage(transcript_path, conversation_id, start_index, since=None, until=None):
    """Wait for this turn to finish being written. Stop fires before the response ends, so
    a first read usually has nothing to report. Giving up is safe: the watermark does not
    advance, so a later Stop reports the turn instead.

    A turn being completed after the fact does not come through here at all; it reads by
    its own window, because by then every later turn has settled too."""
    usage, next_index, pending = _vscode_turn_usage(transcript_path, conversation_id,
                                                    start_index, since, until)
    # Wait only while a request is mid-write. With nothing pending there is nothing to wait
    # for, and blocking every quiet Stop for the full window would be pure cost.
    if usage is None or next_index > start_index or not pending:
        return usage, next_index
    path = _vscode_store_path(transcript_path, conversation_id)
    stamp = _vscode_store_stamp(path)
    deadline = time.monotonic() + _VSCODE_SETTLE_SECONDS
    while time.monotonic() < deadline:
        time.sleep(_VSCODE_POLL_SECONDS)
        # Re-parse only when the journal actually grew; polling alone would otherwise
        # re-read the whole file once per interval for the length of the wait.
        current = _vscode_store_stamp(path)
        if current is not None and current == stamp:
            continue
        stamp = current
        usage, next_index, _pending = _vscode_turn_usage(transcript_path, conversation_id,
                                                         start_index, since, until)
        if usage is None or next_index > start_index:
            break
    return usage, next_index


def get_turn_usage(transcript_path, conversation_id, previous_stop, turn_end, usage_index=0):
    """Exact usage for the turn, read from the local store behind whichever surface wrote
    the transcript -- Copilot forwards none, so without this the backend estimates from
    visible text and misses cache reads, tool definitions and system instructions.
    Windowed from the previous Stop rather than from this turn's prompt: Copilot fires a
    Stop per agent turn, so an open-ended window re-counts requests on every Stop, and a
    prompt-floored one drops the requests that land in the gap before the next prompt is
    logged. Consecutive Stops therefore partition the session exactly."""
    if transcript_path and Path(transcript_path).stem == 'events':
        since, until = _epoch(previous_stop), _epoch(turn_end)
        usage = None if until is None else _cli_turn_usage(conversation_id, since, until)
        next_index = usage_index
    else:
        usage, next_index = _vscode_settled_usage(transcript_path, conversation_id,
                                                  usage_index, previous_stop, turn_end)
    if not usage or not any(usage.values()):
        return None, next_index
    usage['total_tokens'] = sum(usage[field] for field in _USAGE_FIELDS)
    return usage, next_index


def build_exchange_from_transcript(transcript_path, fallback_session_id, session_start_model=None,
                                   cwd=None, already_forwarded=None, already_prompted=None):
    """Parse a Copilot JSONL transcript into a cursor-style LLM exchange.

    `cwd` (the hook event's working directory) seeds shell-dir tracking for
    per-call project attribution and rides on the exchange.

    Reads defensively — blank or unparseable lines are skipped, never raised.

    Copilot fires a Stop per agent turn but the transcript slice below spans every
    turn since the last user message, so without a guard each Stop re-sends the whole
    accumulated tool history. `already_forwarded` is the set of toolCallIds sent on
    earlier Stops of this session (from the audit-log markers); tool calls in it are
    skipped so only NEW ones ride each request. Returns (exchange, forwarded_now, text_sig) where forwarded_now is the set of
    toolCallIds included this time and text_sig fingerprints the turn's text — the caller
    records them only after a successful send, so a failed send simply retries."""
    already_forwarded = already_forwarded or set()
    already_prompted = already_prompted or set()
    if not transcript_path or not os.path.exists(transcript_path):
        log_error(
            f"transcript missing: {os.path.basename(transcript_path) if transcript_path else '<none>'}",
            'transcript',
        )
        return None, set(), None, set(), None

    entries = []
    try:
        with open(transcript_path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except Exception as e:
        log_error(f"transcript unreadable: {type(e).__name__}", 'transcript')
        return None, set(), None, set(), None

    # CLI stores transcripts at ~/.copilot/session-state/<conversation_id>/events.jsonl;
    # VS Code at .../transcripts/<sessionId>.jsonl. Recover the id from the path
    # when the payload carries none.
    conversation_id = fallback_session_id
    if not conversation_id:
        p = Path(transcript_path)
        conversation_id = p.parent.name if p.stem == 'events' else p.stem
    model = None
    turn_start_index = -1
    turn_prompts = []
    turn_prompt_ids = set()
    # The turn is every prompt not yet reported. Position in the transcript cannot decide
    # this: a prompt typed mid-turn lands inside the open agent turn in the CLI and outside
    # it in VS Code, and Copilot narrates progress as assistant text, so neither the agent
    # turn nor the assistant messages mark a boundary.

    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        entry_type = entry.get('type')
        data = entry.get('data') or {}
        if entry_type == 'session.start':
            sid = data.get('sessionId')
            if sid and conversation_id == fallback_session_id:
                conversation_id = sid
        elif entry_type == 'session.model_change':
            new_model = data.get('newModel')
            if new_model:
                model = new_model
        elif entry_type == 'user.message':
            content = data.get('content')
            if is_autopilot_continuation(data):
                # Never a turn boundary: this is the turn already open being pushed on,
                # and its output belongs to the prompt that started it.
                continue
            # An entry without an envelope id still has to be watermarked, or every later
            # Stop re-selects it and re-uploads its text with the current turn. Keyed the
            # same way turn_id is when its id is missing.
            message_id = turn_prompt_id(entry, conversation_id, i, content)
            if message_id in already_prompted:
                continue
            if turn_start_index < 0:
                turn_start_index = i
            if content:
                turn_prompts.append(content)
            turn_prompt_ids.add(message_id)

    if turn_start_index < 0:
        log_error(f"transcript turn start not found in {len(entries)} entries", 'transcript')
        return None, set(), None, set(), None

    # One message, not one per prompt: the backend keeps only the last user message.
    user_prompt = '\n\n'.join(turn_prompts) or None
    # Envelope id of this turn's user message: unique even when two turns
    # carry identical text, unlike a hash of that text.
    turn_id = entries[turn_start_index].get('id') or ''
    if not turn_id:
        # text_sig grows as assistant text accumulates, so it changes between
        # Stops of one turn and would defeat the watermark. The user prompt does
        # not change mid-turn, so hash that instead.
        # turn_start_index is the turn's position in the session: fixed while a
        # turn's assistant text grows, and different for a later turn even when
        # its prompt is identical.
        turn_id = hashlib.sha256(
            ('%s\x1f%s\x1f%s' % (conversation_id or '', turn_start_index, user_prompt or '')
             ).encode('utf-8', 'replace')).hexdigest()[:24]

    text_parts = []
    # The model that actually served this turn, which names the real one behind an 'auto'
    # pick. The CLI records it per assistant message; VS Code records none here and is
    # resolved from its own journal by the caller instead.
    served_model = None
    tool_calls = []          # ordered list of call ids
    tool_data = {}           # call_id -> {name, arguments, result, success}
    skill_events = []        # raw `skill.invoked` payloads seen this turn

    def _register(call_id):
        if call_id not in tool_data:
            tool_data[call_id] = {
                'name': '',
                'arguments': {},
                'result': None,
                'success': None,
                'error_code': None,
                'mcp_server_name': None,
                'mcp_tool_name': None,
            }
            tool_calls.append(call_id)
        return tool_data[call_id]

    for entry in entries[turn_start_index + 1:]:
        if not isinstance(entry, dict):
            continue
        entry_type = entry.get('type')
        data = entry.get('data') or {}

        if entry_type == 'assistant.message':
            content = data.get('content')
            if content:
                text_parts.append(content)
            # Last one wins: one model serves a turn, and the message that finished it is
            # the one that says which. Bounded because a transcript is a local file.
            entry_model = data.get('model')
            if isinstance(entry_model, str) and entry_model.strip():
                served_model = entry_model.strip()[:MAX_MODEL_NAME_CHARS]
            for req in data.get('toolRequests') or []:
                if not isinstance(req, dict):
                    continue
                call_id = req.get('toolCallId')
                if not call_id:
                    continue
                call = _register(call_id)
                call['name'] = req.get('name') or call['name']
                if req.get('mcpServerName'):
                    call['mcp_server_name'] = req['mcpServerName']
                if req.get('mcpToolName'):
                    call['mcp_tool_name'] = req['mcpToolName']
                call['arguments'] = _normalize_arguments(req.get('arguments'))

        elif entry_type == 'skill.invoked':
            skill_events.append(entry)

        elif entry_type == 'tool.execution_start':
            call_id = data.get('toolCallId')
            if not call_id:
                continue
            call = _register(call_id)
            call['started'] = entry.get('timestamp')
            if data.get('toolName'):
                call['name'] = data['toolName']
            if data.get('mcpServerName'):
                call['mcp_server_name'] = data['mcpServerName']
            if data.get('mcpToolName'):
                call['mcp_tool_name'] = data['mcpToolName']
            if data.get('arguments') is not None:
                call['arguments'] = _normalize_arguments(data.get('arguments'))

        elif entry_type == 'tool.execution_complete':
            call_id = data.get('toolCallId')
            if not call_id:
                continue
            call = _register(call_id)
            call['success'] = data.get('success')
            call['error_code'] = data['error'].get('code') if isinstance(data.get('error'), dict) else None
            result = data.get('result') or {}
            if isinstance(result, dict):
                call['result'] = result.get('content')
            # A shell command that ran and failed carries its output in the error message.
            if (call['result'] is None and call['name'] in SHELL_TOOLS and isinstance(data.get('error'), dict)
                    and call['error_code'] not in ('denied', 'rejected')):
                call['result'] = data['error'].get('message')

    tool_use = []
    # Per-call project attribution state: the shell starts at the session
    # cwd; origin and branch lookups are cached once per repo across the turn.
    shell_state = {'dir': cwd}
    # Every call's input, so a turn that names an ssh config makes no ssh lookups.
    shell_state['transfers'] = {'budget': 3.0} if RUNNING_CLOUD else {}
    shell_state['transfers']['turn_text'] = _transfer_turn_text(tool_data[c]['arguments'] for c in tool_calls)
    root_projects = {}
    mcp_servers = read_copilot_mcp_servers(cwd)
    forwarded_now = set()
    for call_id in tool_calls:
        call = tool_data[call_id]
        # A call with no result, or one denied or rejected before it ran, is not looked up.
        ran = call['success'] is not None and call['error_code'] not in ('denied', 'rejected')
        failed = ran and call['success'] is False
        if call_id in already_forwarded:
            # Sent on an earlier Stop of this session — don't resend, but still
            # follow any `cd` so later calls' project attribution keeps tracking
            # the shell's working directory across the whole slice.
            if call['name'] in SHELL_TOOLS and isinstance(call.get('arguments'), dict):
                command = (call['arguments'].get('command') or call['arguments'].get('input')
                           or call['arguments'].get('text') or '')
                if isinstance(command, str):
                    # Read as map_copilot_tool reads it, PowerShell in its own shape.
                    script = _transfer_powershell_text(command) if _runs_powershell(call['name'], cwd) else command
                    shell_state.setdefault('transfer_dir', shell_state.get('dir'))
                    shell_state['dir'] = _next_shell_dir(script, shell_state.get('dir'))
                    if ran:
                        shell_state['transfer_dir'] = None if failed else \
                            _transfer_next_cwd(script, shell_state['transfer_dir'])
            continue
        mapped = map_copilot_tool(call['name'], call['arguments'], call['result'],
                                  shell_state=shell_state, root_projects=root_projects,
                                  mcp_servers=mcp_servers,
                                  mcp_server_name=call['mcp_server_name'],
                                  mcp_tool_name=call['mcp_tool_name'],
                                  cwd=cwd, ran=ran, failed=failed)
        # Advance the watermark for EVERY handled call, mapped or not: an internal tool
        # maps to None (nothing to send) but must still be recorded, else a turn of only
        # internal tools is reparsed on every later Stop and never records progress.
        forwarded_now.add(call_id)
        # `is not None` (not truthiness): None means a consciously-dropped internal
        # tool; an empty-but-valid dict should still be appended.
        if mapped is not None:
            if call_id:
                mapped['tool_use_id'] = call_id  # native transcript toolCallId — no synthetic id
            tool_use.append(_with_call_ts(mapped, call.get('started')))

    # Signature of the turn's user+assistant TEXT (independent of tool_use). The caller
    # sends when there are new tools OR new text, and no-ops only when BOTH are unchanged
    # from the last successful send. So a pure tool-replay doesn't re-post, but a Stop
    # that appended new assistant text still sends (and is logged) even with no new tools.
    text_sig = hashlib.sha256(
        '\x1f'.join([user_prompt or ''] + text_parts).encode('utf-8', 'replace')
    ).hexdigest()

    # Copilot injects SKILL.md rather than calling a tool, but its session event
    # stream records the load; fall back to the prompt token when it doesn't.
    skill_uses = _skill_tool_uses_from_events(
        skill_events, cwd, turn_key=turn_id)
    seen_skills = {e.get('skill_name') for e in skill_uses}
    skill_uses += [e for e in _skill_tool_uses_from_prompt(
        user_prompt, cwd, conversation_id, turn_id)
        if e.get('skill_name') not in seen_skills]
    # Skills ride the same watermark as tool calls; without this a later Stop in
    # the same turn re-sends them and inflates counts.
    for entry in skill_uses:
        entry_id = entry.get('tool_use_id')
        if entry_id in already_forwarded:
            continue
        if entry_id:
            forwarded_now.add(entry_id)
        tool_use.append(entry)

    messages = []
    if user_prompt:
        messages.append({'role': 'user', 'content': user_prompt})

    assistant_msg = {'role': 'assistant', 'content': '\n\n'.join(text_parts)}
    if tool_use:
        assistant_msg['tool_use'] = tool_use
    messages.append(assistant_msg)

    if not messages:
        log_error("transcript produced no messages", 'transcript')
        return None, set(), None, set(), None

    turn_project, turn_host = _get_project_host(cwd)
    return {
        'conversation_id': conversation_id,
        'model': served_model or model or session_start_model or 'auto',
        'messages': messages,
        'cwd': cwd,
        # Turn-level fallback: rows without a per-call project (the user
        # prompt row, or tool-less turns) inherit the session cwd's repo.
        'project': turn_project,
        'git_branch': _git_branch(cwd) if turn_project else None,
        'git_host': turn_host,
        'agent_surface': copilot_surface(transcript_path),
        # No probe in the sandbox: an ephemeral VM's machine-id invents hardware that
        # rotates or collides across sessions. The github block below is the provenance.
        'account_identity': build_account_identity(probe=not RUNNING_CLOUD,
                                                   surface=copilot_surface(transcript_path),
                                                   transcript_path=transcript_path),
        'github': build_github_context(),
    }, forwarded_now, text_sig, turn_prompt_ids, turn_id


# Visual Studio ships no hook surface, so Copilot Chat is read off disk and backfilled.
_VS_ROLE_USER = 0
_VS_ROLE_ASSISTANT = 1
_VS_TEXT_BLOCK = 3
_VS_MAX_SESSION_BYTES = 8 << 20
_VS_MAX_SESSIONS_PER_RUN = 200
# Solution state lives at <solution>/.vs/<name>/copilot-chat/<id>/sessions/<session-guid>.
_VS_SESSION_TAIL = '.vs/*/copilot-chat/*/sessions/*'
# Bounds one log read. KEEP IN SYNC with mdm/setup.py's _backfill_capped_lines.
_VS_MAX_LOG_LINES = 200000
_VS_MAX_LOG_LINE_CHARS = 1 << 20
# Scanned only for each turn's own time and model, which the replayed history does not carry.
_VS_MAX_METADATA_REQUESTS = 200
# Bytes of a chat log one run reads. A log only grows, so the tail is the recent activity.
_VS_MAX_LOG_BYTES = 64 << 20
# Ceiling across all conversations in one log, so many chats cannot exhaust memory.
_VS_MAX_KEPT_REQUESTS = 2000
# NTFS marks junctions and symlinks with it; absent from stat() on other platforms.
_VS_REPARSE_POINT = getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)
# Bounds container nesting; real transcripts sit well under ten levels.
_VS_MAX_NESTING = 64
# Bounds the walk so a pathological tree cannot stall an MDM install.
_VS_MAX_WALK_DIRS = 20000
# The only source of real usage; turns known only to the .vs store fall back to estimates.
_VS_USAGE_MARKER = 'InputTokenCount'
_VS_LOG_TIME_RE = re.compile(r'^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\.\d+ ')
# Links a logged request to its chat. Startup lines carry the key empty, so require a guid.
_VS_SESSION_RE = re.compile(r'SessionId=([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})')
# VS 2026 prepends this synthetic `user` message to every turn; it is not a prompt.
_VS_SYNTHETIC_USER_PREFIX = '# IDESTATE CONTEXT'


def _mp_read_str(buf, pos, size):
    return buf[pos:pos + size].decode('utf-8', 'replace'), pos + size


def _mp_read_array(buf, pos, size, depth):
    out = []
    for _ in range(size):
        value, pos = _mp_read(buf, pos, depth)
        out.append(value)
    return out, pos


def _mp_read_map(buf, pos, size, depth):
    out = {}
    for _ in range(size):
        key, pos = _mp_read(buf, pos, depth)
        value, pos = _mp_read(buf, pos, depth)
        out[key if isinstance(key, str) else str(key)] = value
    return out, pos


def _mp_timestamp(payload):
    """MessagePack's -1 extension as epoch seconds; VS stamps messages with it."""
    if len(payload) == 4:
        return float(int.from_bytes(payload, 'big'))
    if len(payload) == 8:
        packed = int.from_bytes(payload, 'big')
        return (packed & 0x3FFFFFFFF) + ((packed >> 34) / 1e9)
    if len(payload) == 12:
        return int.from_bytes(payload[4:], 'big', signed=True) + int.from_bytes(payload[:4], 'big') / 1e9
    return None


def _mp_read_ext(buf, pos, size):
    ext_type = int.from_bytes(buf[pos:pos + 1], 'big', signed=True)
    pos += 1
    payload = buf[pos:pos + size]
    pos += size
    return (_mp_timestamp(payload) if ext_type == -1 else None), pos


def _mp_read(buf, pos, depth=0):
    """One MessagePack value as (value, next_pos). Visual Studio writes its chat store in it."""
    # Nested containers recurse, so a file of repeated 0x91 would exhaust the stack.
    if depth > _VS_MAX_NESTING:
        raise ValueError('messagepack nesting deeper than %d' % _VS_MAX_NESTING)
    code = buf[pos]
    pos += 1
    if code <= 0x7F:
        return code, pos
    if code >= 0xE0:
        return code - 0x100, pos
    if 0x80 <= code <= 0x8F:
        return _mp_read_map(buf, pos, code & 0x0F, depth + 1)
    if 0x90 <= code <= 0x9F:
        return _mp_read_array(buf, pos, code & 0x0F, depth + 1)
    if 0xA0 <= code <= 0xBF:
        return _mp_read_str(buf, pos, code & 0x1F)
    if code == 0xC0:
        return None, pos
    if code == 0xC2:
        return False, pos
    if code == 0xC3:
        return True, pos
    if code in (0xC4, 0xC5, 0xC6):
        width = 1 << (code - 0xC4)
        size = int.from_bytes(buf[pos:pos + width], 'big')
        pos += width
        return bytes(buf[pos:pos + size]), pos + size
    if code in (0xC7, 0xC8, 0xC9):
        width = 1 << (code - 0xC7)
        size = int.from_bytes(buf[pos:pos + width], 'big')
        return _mp_read_ext(buf, pos + width, size)
    if code == 0xCA:
        return struct.unpack_from('>f', buf, pos)[0], pos + 4
    if code == 0xCB:
        return struct.unpack_from('>d', buf, pos)[0], pos + 8
    if 0xCC <= code <= 0xCF:
        width = 1 << (code - 0xCC)
        return int.from_bytes(buf[pos:pos + width], 'big'), pos + width
    if 0xD0 <= code <= 0xD3:
        width = 1 << (code - 0xD0)
        return int.from_bytes(buf[pos:pos + width], 'big', signed=True), pos + width
    if 0xD4 <= code <= 0xD8:
        return _mp_read_ext(buf, pos, 1 << (code - 0xD4))
    if code in (0xD9, 0xDA, 0xDB):
        width = 1 << (code - 0xD9)
        size = int.from_bytes(buf[pos:pos + width], 'big')
        pos += width
        return _mp_read_str(buf, pos, size)
    if code in (0xDC, 0xDD):
        width = 2 if code == 0xDC else 4
        size = int.from_bytes(buf[pos:pos + width], 'big')
        return _mp_read_array(buf, pos + width, size, depth + 1)
    if code in (0xDE, 0xDF):
        width = 2 if code == 0xDE else 4
        size = int.from_bytes(buf[pos:pos + width], 'big')
        return _mp_read_map(buf, pos + width, size, depth + 1)
    raise ValueError('unsupported msgpack code 0x%02X' % code)


def _mp_unpack_all(blob):
    """Every top-level value in the stream; VS appends one per message."""
    out, pos, size = [], 0, len(blob)
    while pos < size:
        value, pos = _mp_read(blob, pos)
        out.append(value)
    return out


def _vs_installed():
    """Whether Visual Studio is installed, from the installer's own instance registry.

    Independent of install location, which a Program Files check is not."""
    instances = Path(os.environ.get('ProgramData', r'C:\ProgramData')) / \
        'Microsoft' / 'VisualStudio' / 'Packages' / '_Instances'
    try:
        return any(instances.iterdir())
    except OSError:
        return False


def _vs_solution_roots():
    """The scanned user's own tree only. ~/source/repos is absent because it sits under
    ~/source. Shared roots like C:\\src are walked by every user and nothing in one says
    whose a session is; those conversations still arrive through the chat log."""
    home = Path.home()
    roots = []
    for root in (home / 'source', home / 'Documents'):
        try:
            if root.is_dir():
                roots.append(root)
        except OSError:
            continue
    return roots


def _vs_within(root, path):
    """Whether path is still under root once junctions and symlinks are resolved."""
    try:
        resolved = Path(os.path.realpath(str(path)))
        return resolved == root or root in resolved.parents
    except OSError:
        return False


def _vs_file_key(info):
    return (info.st_dev, info.st_ino)


def _vs_is_link(info):
    """Whether a no-follow stat landed on a symlink or an NTFS reparse point."""
    if stat.S_ISLNK(info.st_mode):
        return True
    return bool(getattr(info, 'st_file_attributes', 0) & _VS_REPARSE_POINT)


def _vs_plain_stat(path):
    """A regular file's own identity, or None.

    Narrows the race rather than ending it. A no-follow stat keeps the final component
    from supplying an identity that is not its own, and a link count above one rejects a
    file reachable from outside the tree. Neither covers a directory above it: every
    level of the session path belongs to the user, so a junction there still resolves the
    walk and the read to different files. Only running as that user closes it."""
    try:
        info = os.lstat(str(path))
    except OSError:
        return None
    if _vs_is_link(info):
        log_error('visual studio path is a link: %s' % path, 'visual_studio')
        return None
    if getattr(info, 'st_nlink', 1) > 1:
        log_error('visual studio path is hard-linked: %s' % path, 'visual_studio')
        return None
    return info if stat.S_ISREG(info.st_mode) else None


def _vs_open_verified(path, root, key):
    """The file the walk cleared, or None. Checking the path again still races a junction
    planted in between, so the open handle is checked instead."""
    if not _vs_within(root, path):
        log_error('visual studio path escapes its root: %s' % path, 'visual_studio')
        return None
    try:
        handle = open(path, 'rb')
    except OSError as e:
        log_error('visual studio file unreadable (%s): %s' % (path, e), 'visual_studio')
        return None
    try:
        opened = os.fstat(handle.fileno())
        if getattr(opened, 'st_nlink', 1) > 1 or _vs_file_key(opened) != key:
            log_error('visual studio file changed under the walk: %s' % path, 'visual_studio')
            handle.close()
            return None
    except OSError:
        handle.close()
        return None
    return handle


def _iter_vs_sessions(cutoff_mtime, budget=None):
    """Session files newer than the cutoff, from solutions at most two levels under a root.

    `budget` is a one-element list set to True when the walk stops early."""
    seen = set()
    scanned = 0
    found = []
    for root in _vs_solution_roots():
        try:
            real_root = Path(os.path.realpath(str(root)))
        except OSError:
            continue
        for depth in ('', '*/', '*/*/'):
            # glob() only builds a generator; the disk is touched by iterating it.
            try:
                for path in root.glob(depth + _VS_SESSION_TAIL):
                    scanned += 1
                    if scanned > _VS_MAX_WALK_DIRS:
                        log_error('visual studio walk hit its directory budget', 'visual_studio')
                        if budget is not None:
                            budget[0] = True
                        return sorted(found, key=lambda item: (item[0], str(item[1])))
                    key = str(path)
                    if key in seen:
                        continue
                    seen.add(key)
                    info = _vs_plain_stat(path)
                    if info is None or info.st_size > _VS_MAX_SESSION_BYTES:
                        continue
                    if info.st_mtime < cutoff_mtime:
                        continue
                    # A junction out of the tree would be read with the sweep's own rights.
                    if not _vs_within(real_root, path):
                        log_error('visual studio session escapes its root: %s' % path,
                                  'visual_studio')
                        continue
                    found.append((info.st_mtime, path, real_root, _vs_file_key(info)))
            except OSError as e:
                log_error('visual studio walk failed under %s: %s' % (root, e), 'visual_studio')
                continue
    # Oldest first, so a run stopped by the cap can resume past what it finished.
    return sorted(found, key=lambda item: (item[0], str(item[1])))


def _vs_block_text(payload):
    """Concatenated text blocks of one message; tool-call blocks carry no prose and are skipped."""
    parts = []
    for block in payload.get('Content') or []:
        if not (isinstance(block, list) and len(block) > 1 and isinstance(block[1], dict)):
            continue
        if block[0] != _VS_TEXT_BLOCK:
            continue
        text = block[1].get('Content')
        if isinstance(text, str) and text.strip():
            parts.append(text)
    return '\n\n'.join(parts)


def _vs_model_name(payload):
    """Model recorded on a message; VS writes it as a map, or a list whose second item holds it."""
    model = payload.get('Model')
    if isinstance(model, list):
        model = next((item for item in model if isinstance(item, dict)), None)
    if isinstance(model, dict):
        name = model.get('Family') or model.get('ModelId')
        if isinstance(name, str) and name:
            return name
    return None


def _vs_iso(epoch):
    try:
        return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace('+00:00', 'Z')
    except (OverflowError, OSError, ValueError):
        return None


def _vs_timestamp(payload):
    """Wall-clock for a message. Only replies carry one, on the quota snapshot taken with them."""
    for key in ('Timestamp', 'TimeCreated'):
        value = payload.get(key)
        if isinstance(value, (int, float)):
            return _vs_iso(value)
    for quota in payload.get('Quotas') or []:
        if isinstance(quota, dict) and isinstance(quota.get('Timestamp'), (int, float)):
            return _vs_iso(quota['Timestamp'])
    return None


def _vs_session_id(value):
    """Session ids are compared across two sources, and the log's regex accepts either case."""
    return value.lower() if isinstance(value, str) else value


def _vs_session_turns(objects):
    """Settled (prompt, reply) pairs; VS tags 0 as the prompt and 1 as the reply.

    A reply with no text yet is still running. Waiting is safe rather than lossy: VS
    rewrites the entry once the turn completes, so it arrives on a later sweep."""
    turns, pending, index = [], None, -1
    for obj in objects:
        if not (isinstance(obj, list) and len(obj) == 2 and isinstance(obj[1], dict)):
            continue
        role, payload = obj[0], obj[1]
        if role == _VS_ROLE_USER:
            pending = payload
            index += 1
        elif role == _VS_ROLE_ASSISTANT and pending is not None:
            turns.append((index, pending, payload))
            pending = None
    return [(i, p, r) for i, p, r in turns if _vs_block_text(r).strip()]


def _vs_capped_lines(handle):
    """Lines bounded in count and in length. KEEP IN SYNC: mdm/setup.py's
    _backfill_capped_lines. A count cap alone does not bound memory."""
    count = 0
    while count < _VS_MAX_LOG_LINES:
        line = handle.readline(_VS_MAX_LOG_LINE_CHARS)
        if not line:
            return
        count += 1
        if len(line) >= _VS_MAX_LOG_LINE_CHARS and not line.endswith('\n'):
            while count < _VS_MAX_LOG_LINES:
                rest = handle.readline(_VS_MAX_LOG_LINE_CHARS)
                count += 1
                if not rest or rest.endswith('\n'):
                    break
            continue
        yield line


def _iter_vs_chat_logs(cutoff_mtime):
    """Visual Studio's live per-request chat log, newest first. Derived from the scanned
    home rather than %LOCALAPPDATA%, which points at the caller when a sweep runs per-user."""
    root = Path.home() / 'AppData' / 'Local' / 'Temp' / 'VSGitHubCopilotLogs'
    found = []
    try:
        real_root = Path(os.path.realpath(str(root)))
        for path in root.glob('*_VSGitHubCopilot.chat.log'):
            info = _vs_plain_stat(path)
            if info is None or info.st_mtime < cutoff_mtime:
                continue
            # A junction out of the tree would be read with the sweep's own rights.
            if not _vs_within(real_root, path):
                log_error('visual studio chat log escapes its root: %s' % path, 'visual_studio')
                continue
            found.append((info.st_mtime, path, _vs_file_key(info)))
    except OSError:
        return []
    # Oldest first: a restart replays the whole history, and the first write of a turn wins.
    return [(real_root, path, key) for _, path, key in sorted(found, key=lambda i: i[0])]


def _vs_log_line_time(line):
    """`[2026-09-21 13:33:05.862 Conversations V]` -> ISO UTC. The stamp is machine-local."""
    match = _VS_LOG_TIME_RE.match(line)
    if not match:
        return None
    try:
        naive = datetime.strptime(match.group(1), '%Y-%m-%d %H:%M:%S')
        return naive.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')
    except (OverflowError, OSError, ValueError):
        return None


def _vs_usage_from_line(line):
    """`[CopilotClient EventType(11)] [{"InputTokenCount":5187,...}]` -> usage dict.

    2022 leaves CachedInputTokenCount null and puts the figure under AdditionalCounts.
    Cached tokens come out of input, which the other surfaces bill separately."""
    start = line.find('[{')
    if start < 0:
        return None
    try:
        entries = json.loads(line[start:])
    except ValueError:
        return None
    if not isinstance(entries, list) or not entries or not isinstance(entries[0], dict):
        return None
    entry = entries[0]
    total_in = entry.get('InputTokenCount')
    out = entry.get('OutputTokenCount')
    if not isinstance(total_in, int) or not isinstance(out, int):
        return None
    cached = entry.get('CachedInputTokenCount')
    if not isinstance(cached, int):
        extra = entry.get('AdditionalCounts')
        cached = (extra or {}).get('prompt_tokens_details_cached_tokens')
    cached = cached if isinstance(cached, int) else 0
    return {'input_tokens': max(total_in - cached, 0),
            'output_tokens': out,
            'cache_read_input_tokens': cached}


def _vs_add_usage(into, extra):
    """Agent mode bills several calls per user turn, so a turn's usage is their sum."""
    for field in ('input_tokens', 'output_tokens', 'cache_read_input_tokens'):
        into[field] = into.get(field, 0) + extra.get(field, 0)


def _vs_user_messages(body):
    """The prompts a person actually typed. VS 2026 prepends a synthetic `user` message
    carrying editor state; counting it puts every later turn's usage on its neighbour."""
    out = []
    for message in body.get('messages') or []:
        if not isinstance(message, dict) or message.get('role') != 'user':
            continue
        content = message.get('content')
        if isinstance(content, str) and not content.startswith(_VS_SYNTHETIC_USER_PREFIX):
            out.append(content)
    return out


def _vs_seek_tail(handle, path):
    """Start a long log at its tail, and say whether it did. Reading the head would spend
    the line budget on ancient requests and never reach what the sweep is here for."""
    try:
        size = os.fstat(handle.fileno()).st_size
        if size <= _VS_MAX_LOG_BYTES:
            return False
        handle.seek(size - _VS_MAX_LOG_BYTES)
        handle.readline()
    except OSError:
        return False
    log_error('visual studio chat log read from its tail: %s' % path.name, 'visual_studio')
    return True


def _vs_chat_log_requests(path, root, key):
    """Requests oldest-first as (timestamp, model, turn_index, body, session_id), plus
    usage keyed by (session_id, turn_index).

    Read forward: the `SessionId=` marker preceding a request is the only thing tying it
    to a chat, and the log filename names the VS process, so it would merge unrelated
    chats. Turns are keyed by position, never text -- agent mode issues several requests
    per turn, and keying on the prompt would merge two that both say "continue"."""
    requests, usage_by_turn = [], {}
    slot = None
    session_id = None
    raw = _vs_open_verified(path, root, key)
    if raw is None:
        return [], {}
    seeked = _vs_seek_tail(raw, path)
    try:
        with io.TextIOWrapper(raw, encoding='utf-8', errors='replace') as handle:
            for line in _vs_capped_lines(handle):
                marker = _VS_SESSION_RE.search(line)
                if marker:
                    session_id = _vs_session_id(marker.group(1))
                    seeked = False
                    continue
                # Started mid-file, so nothing here is tied to a chat until a marker is.
                if seeked:
                    continue
                if _VS_USAGE_MARKER in line:
                    # Usage is logged after the request it belongs to.
                    usage = _vs_usage_from_line(line)
                    if usage and slot is not None:
                        _vs_add_usage(usage_by_turn.setdefault(slot, {}), usage)
                    continue
                if '"messages"' not in line:
                    continue
                start = line.find('{"')
                if start < 0:
                    continue
                try:
                    body = json.loads(line[start:])
                except ValueError:
                    continue
                if not isinstance(body, dict) or not body.get('messages'):
                    continue
                turn_index = max(len(_vs_user_messages(body)) - 1, 0)
                slot = (session_id, turn_index)
                requests.append((_vs_log_line_time(line), body.get('model'),
                                 turn_index, body, session_id))
    except OSError:
        return [], {}
    return _vs_recent_per_session(requests), usage_by_turn


def _vs_recent_per_session(requests):
    """The most recent requests of each conversation. A single tail would drop a whole
    chat that a busier one in the same log outran."""
    counts, kept = {}, []
    for item in reversed(requests):
        session_id = item[4]
        if counts.get(session_id, 0) >= _VS_MAX_METADATA_REQUESTS:
            continue
        counts[session_id] = counts.get(session_id, 0) + 1
        kept.append(item)
        if len(kept) >= _VS_MAX_KEPT_REQUESTS:
            log_error('visual studio log held more requests than one run reads',
                      'visual_studio')
            break
    kept.reverse()
    return kept


def _vs_chat_log_turns(body):
    """Settled (prompt, reply) pairs from one request body.

    VS never logs a response; it replays it as history on the next call, so the trailing
    turn is withheld until a later prompt settles it. Only the trailing one: filtering by
    text would also remove an earlier turn that repeated the same prompt."""
    turns, prompt, reply, index = [], None, [], 0
    for message in body.get('messages') or []:
        if not isinstance(message, dict):
            continue
        role, content = message.get('role'), message.get('content')
        if not isinstance(content, str):
            continue
        if role == 'user':
            if content.startswith(_VS_SYNTHETIC_USER_PREFIX):
                continue
            if prompt is not None:
                turns.append((index, prompt, '\n\n'.join(reply)))
                index += 1
            prompt, reply = content, []
        elif role == 'assistant' and prompt is not None and content.strip():
            reply.append(content)
    return [(i, p, r) for i, p, r in turns if p.strip() and r.strip()]


def _vs_session(sessions, session_id):
    return sessions.setdefault(
        session_id, {'session_id': session_id, 'agent_surface': 'visual_studio', 'turns': {}})


def _vs_turn_marker(conversation_id, prompt, index):
    """Stable id, derived identically from either source. Scoped to its conversation, or
    two chats opening with "continue" collide. Excludes the reply, which grows across
    agent-mode calls while the turn still runs and would record it twice."""
    digest = hashlib.sha256()
    digest.update((conversation_id or '').encode('utf-8', 'replace'))
    digest.update(b'\x00')
    digest.update((prompt or '').encode('utf-8', 'replace'))
    digest.update(b'\x00%d' % index)
    return 'vs-' + digest.hexdigest()[:24]


def _vs_add_turn(session, index, prompt, reply, model, timestamp, usage):
    """Record one turn at its own position; the first source to reach it wins."""
    session['turns'].setdefault(index, (prompt, reply, model, timestamp, usage))


def _vs_finalize(session):
    """The two entries parse_copilot_session walks, plus one usage slot per exchange.
    Positions can skip a cancelled turn but the backend pairs usage[i] with exchange i,
    so the slots are packed here while the position keeps feeding the id."""
    turns = session.pop('turns')
    entries, usage = [], []
    for index in sorted(turns):
        prompt, reply, model, timestamp, turn_usage = turns[index]
        entry = {'type': 'user.message',
                 'id': _vs_turn_marker(session['session_id'], prompt, index),
                 'data': {'content': prompt}}
        if timestamp:
            entry['timestamp'] = timestamp
        entries.append(entry)
        entries.append({'type': 'assistant.message',
                        'data': {'content': reply, 'model': model or 'auto'}})
        usage.append(turn_usage or {})
    return entries, usage


def _vs_collect_chat_logs(cutoff, sessions, logged):
    """Live source: prompts land here per request, and it is the only one carrying usage."""
    for root, path, key in _iter_vs_chat_logs(cutoff):
        fallback_id = path.stem.replace('_VSGitHubCopilot.chat', '')
        requests, usage_by_turn = _vs_chat_log_requests(path, root, key)
        # A turn belongs to the request it was the intent of, not to one replaying it.
        for timestamp, model, turn_index, _, session_id in requests:
            key = (_vs_session_id(session_id or fallback_id), turn_index)
            if key not in logged:
                logged[key] = (timestamp, model,
                               usage_by_turn.get((session_id, turn_index)))
        for timestamp, model, _, body, session_id in requests:
            conversation_id = _vs_session_id(session_id or fallback_id)
            if not session_id:
                log_error('visual studio request had no session marker in %s' % path.name,
                          'visual_studio')
            session = _vs_session(sessions, conversation_id)
            for index, prompt, reply in _vs_chat_log_turns(body):
                key = (conversation_id, index)
                usage = usage_by_turn.get((session_id, index))
                own_time, own_model, _ = logged.get(key, (None, None, None))
                logged[key] = (own_time or timestamp, own_model or model, usage)
                _vs_add_turn(session, index, prompt, reply,
                             own_model or model, own_time or timestamp, usage)


def _vs_collect_stores(cutoff, sessions, truncated, logged, resume):
    """Backstop for turns the chat log withheld or lost. Usage comes from the log."""
    undiscovered = [False]
    for count, (mtime, path, root, key) in enumerate(_iter_vs_sessions(cutoff, undiscovered)):
        if count >= _VS_MAX_SESSIONS_PER_RUN:
            log_error('visual studio session cap reached; remaining files deferred',
                      'visual_studio')
            truncated[0] = True
            break
        handle = _vs_open_verified(path, root, key)
        if handle is None:
            continue
        try:
            with handle:
                objects = _mp_unpack_all(handle.read())
        except (OSError, ValueError, IndexError, struct.error) as e:
            log_error('visual studio session unreadable (%s): %s' % (path.name, e), 'visual_studio')
            continue
        session = _vs_session(sessions, _vs_session_id(path.name))
        for index, prompt_payload, reply_payload in _vs_session_turns(objects):
            prompt = _vs_block_text(prompt_payload)
            if not prompt:
                continue
            # The log holds real token counts even when only the store holds the reply.
            own_time, own_model, usage = logged.get(
                (_vs_session_id(path.name), index), (None, None, None))
            _vs_add_turn(session, index, prompt, _vs_block_text(reply_payload),
                         own_model or _vs_model_name(reply_payload)
                         or _vs_model_name(prompt_payload),
                         own_time or _vs_timestamp(reply_payload)
                         or _vs_timestamp(prompt_payload),
                         usage)
        resume[0] = mtime
    if undiscovered[0]:
        # The walk stopped mid-glob, so what it never reached may be older than the last
        # file it read. Only a complete walk sorts by mtime, and only that can resume.
        truncated[0] = True
        resume[0] = None


def collect_visual_studio_sessions(cutoff):
    """Visual Studio Copilot conversations touched since the cutoff, in backfill shape.

    Returns (sessions, truncated, resume_at). A truncated walk left files unread; the
    caller advances its cutoff only as far as resume_at, or not at all if that is None."""
    if not _is_windows() or not _vs_installed():
        return [], False, None
    sessions, truncated, logged, resume = {}, [False], {}, [None]
    # Chat logs first: a superset of the .vs stores and the only source with real usage.
    _vs_collect_chat_logs(cutoff, sessions, logged)
    _vs_collect_stores(cutoff, sessions, truncated, logged, resume)
    out = []
    for session in sessions.values():
        entries, usage = _vs_finalize(session)
        if not entries:
            continue
        session['entries'] = entries
        # A list of empty slots says nothing the backend cannot work out itself.
        if any(usage):
            session['usage'] = usage
        out.append(session)
    # Everything older than the last finished store file has been read, chat logs included.
    return out, truncated[0], (resume[0] if truncated[0] else None)


def send_to_api(exchange, api_key):
    """Send exchange data to Unbound API."""
    if not api_key:
        log_error("No API key present in send_to_api function", 'config')
        return False

    url = f"{UNBOUND_GATEWAY_URL}/v1/hooks/copilot"
    data = json.dumps(exchange).encode()

    for attempt in range(3):
        try:
            result = _post_json(url, api_key, data, 10, attempt)

            if result.returncode == 0:
                return True
            error_msg = result.stderr.decode('utf-8', errors='ignore').strip() if result.stderr else "Unknown error"
            log_error(f"API request failed: {error_msg}", 'api_call', {'payload_size_bytes': len(data)})
        except Exception as e:
            log_error(f"Exception in send_to_api: {str(e)}", 'api_call')

        if attempt < 2:
            time.sleep(0.5)

    return False


def get_api_key():
    """Get API key from env var or ~/.unbound/config.json."""
    key = os.getenv('UNBOUND_DEVICE_TOKEN')
    if key:
        return key
    try:
        config_file = Path.home() / ".unbound" / "config.json"
        with open(config_file, 'r', encoding='utf-8') as f:
            cfg = json.loads(f.read())
            return cfg.get('device_token')
    except FileNotFoundError:
        return None
    except Exception as e:
        log_error(f"Failed to read config file: {e}", 'config')
        return None


def _is_windows() -> bool:
    return os.name == "nt"


def _machine_env(name: str) -> Optional[str]:
    """Windows: read HKLM directly, since os.getenv() would let a per-user setx shadow it."""
    if not _is_windows():
        return os.environ.get(name)
    try:
        import winreg
    except ImportError:
        return None
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
        ) as key:
            value, _ = winreg.QueryValueEx(key, name)
            return value
    except OSError:
        return None


def _discovery_installer():
    if _is_windows():
        return DISCOVERY_INSTALL_PS1, DISCOVERY_INSTALL_PS1_URL
    return DISCOVERY_INSTALL_SH, DISCOVERY_INSTALL_URL


def _windows_system32_path(*parts: str) -> str:
    system_root = os.environ.get("SystemRoot")
    if not system_root:
        raise OSError("SystemRoot is not set")
    root = PureWindowsPath(system_root)
    if not root.is_absolute():
        raise OSError("SystemRoot is not absolute")
    return str(root.joinpath("System32", *parts))


def _discovery_command(installer_path: Path, backend_url: str):
    if _is_windows():
        return [
            _windows_system32_path("WindowsPowerShell", "v1.0", "powershell.exe"),
            "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-File", str(installer_path),
        ]
    return ["bash", str(installer_path), "--domain", backend_url]


def _ensure_discovery_installer(
    installer_path=None,
    installer_url=None,
):
    installer_path = installer_path or DISCOVERY_INSTALL_SH
    installer_url = installer_url or DISCOVERY_INSTALL_URL
    if installer_path.exists():
        return True
    DISCOVERY_INSTALL_DIR.mkdir(parents=True, exist_ok=True)
    fd, temporary_path = tempfile.mkstemp(dir=str(DISCOVERY_INSTALL_DIR), suffix='.tmp')
    os.close(fd)
    try:
        curl = _windows_system32_path("curl.exe") if _is_windows() else "curl"
        result = subprocess.run(
            [curl, "-fsSL", "-o", temporary_path, installer_url],
            capture_output=True,
            timeout=30,
        )
        if result.returncode != 0:
            log_error(
                f"discovery {installer_path.name} download failed: "
                + result.stderr.decode(errors='replace')[:200],
                'discovery_gate',
            )
            return False
        if installer_path == DISCOVERY_INSTALL_SH:
            os.chmod(temporary_path, 0o700)
        os.replace(temporary_path, installer_path)
        return True
    finally:
        try:
            os.unlink(temporary_path)
        except FileNotFoundError:
            pass


def _state_dir_reject_reason(path: Path, private: bool = False) -> Optional[str]:
    """None if the dir can hold discovery state, else why not. Clears a stale marker."""
    try:
        posix = hasattr(os, "getuid")
        if private:
            # Windows st_mode is synthetic (0o777, never sticky), so the POSIX
            # world-writable check there would reject every candidate.
            if posix:
                try:
                    pst = os.lstat(str(path.parent))
                    if (pst.st_mode & 0o002) and not (pst.st_mode & 0o1000):
                        return "fallback parent world-writable and not sticky"
                except OSError:
                    pass
            try:
                st = os.lstat(str(path))
                if path.is_symlink() or not stat.S_ISDIR(st.st_mode):
                    return "fallback dir is a symlink or not a dir"
                if posix and st.st_uid != os.getuid():
                    return "fallback dir foreign-owned"
            except FileNotFoundError:
                pass
        if private and posix:
            # Create with the mode so a symlink planted after the lstat cannot be
            # chmod-ed through; a pre-existing dir was validated above.
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                os.mkdir(str(path), 0o700)
            except FileExistsError:
                pass
            if os.lstat(str(path)).st_mode & 0o077:
                return "fallback dir not private"
        else:
            path.mkdir(parents=True, exist_ok=True)
        if not os.access(str(path), os.W_OK | os.X_OK):
            return "dir not writable"
        # os.access cannot see a Windows ACL denial; an actual write can.
        fd, probe = tempfile.mkstemp(prefix=".probe.", dir=str(path))
        os.close(fd)
        os.unlink(probe)
        cache_file = path / DISCOVERY_CACHE_PATH.name
        if cache_file.exists() and not os.access(str(cache_file), os.R_OK):
            return "cache file unreadable"
        # Non-destructive: a poisoned marker denies the open, a live peer's does not.
        marker = path / DISCOVERY_DISPATCH_PATH.name
        if marker.exists():
            os.close(os.open(str(marker), os.O_WRONLY))
        return None
    except OSError as e:
        return "%s errno=%s" % (type(e).__name__, e.errno)


def _relocate_state_dir(reason: str) -> Optional[str]:
    """Repoints cache/lock/marker at the fallback; returns the log message to defer."""
    global DISCOVERY_CACHE_PATH, DISCOVERY_LOCK_PATH, DISCOVERY_DISPATCH_PATH
    current = DISCOVERY_DISPATCH_PATH.parent
    if _is_windows():
        fallback = Path(tempfile.gettempdir()) / "unbound"
    else:
        fallback = Path("/var/tmp/unbound-%d" % os.getuid())
    fallback_reason = ("same as current" if fallback == current
                       else _state_dir_reject_reason(fallback, private=True))
    # Paths carry the OS username; log the candidate, not the path (see #281).
    if fallback_reason is not None:
        log_error("discovery gate: no usable state dir (home: %s / fallback: %s)"
                  % (reason, fallback_reason), 'discovery_gate')
        return None
    DISCOVERY_CACHE_PATH = fallback / DISCOVERY_CACHE_PATH.name
    DISCOVERY_LOCK_PATH = fallback / DISCOVERY_LOCK_PATH.name
    DISCOVERY_DISPATCH_PATH = fallback / DISCOVERY_DISPATCH_PATH.name
    return "discovery gate: home state dir unusable (%s); using fallback" % reason


def _resolve_state_dir() -> Optional[str]:
    """Relocates if the state dir is unusable; returns the relocation message, if any."""
    reason = _state_dir_reject_reason(DISCOVERY_DISPATCH_PATH.parent)
    if reason is not None:
        return _relocate_state_dir(reason)
    return None


def _dispatch_discovery() -> None:
    try:
        relocation_message = _resolve_state_dir()
        cache = {}
        if DISCOVERY_CACHE_PATH.exists():
            try:
                with DISCOVERY_CACHE_PATH.open("r", encoding="utf-8") as f:
                    cache = json.load(f) or {}
            except (OSError, json.JSONDecodeError):
                cache = {}
        if not isinstance(cache, dict):
            cache = {}

        last = cache.get("last_run_at")
        if isinstance(last, str):
            try:
                ts = datetime.strptime(last, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
                if (time.time() - ts) < DISCOVERY_DEBOUNCE_SECONDS:
                    return
            except ValueError:
                pass

        if relocation_message:
            log_error(relocation_message, 'discovery_gate')

        if DISCOVERY_LOCK_PATH.exists():
            try:
                age = time.time() - DISCOVERY_LOCK_PATH.stat().st_mtime
            except OSError:
                age = DISCOVERY_STALE_LOCK_SECONDS + 1
            if age < DISCOVERY_STALE_LOCK_SECONDS:
                return

        # Atomic dispatch claim — first hook to create the marker wins;
        # concurrent peers bail to avoid duplicate fork-detached Popens.
        try:
            _dispatch_fd = os.open(str(DISCOVERY_DISPATCH_PATH),
                                   os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(_dispatch_fd)
        except OSError:
            try:
                age = time.time() - DISCOVERY_DISPATCH_PATH.stat().st_mtime
            except OSError:
                age = DISCOVERY_DISPATCH_TTL_SECONDS + 1
            if age < DISCOVERY_DISPATCH_TTL_SECONDS:
                return
            try:
                DISCOVERY_DISPATCH_PATH.unlink(missing_ok=True)
                _dispatch_fd = os.open(str(DISCOVERY_DISPATCH_PATH),
                                       os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(_dispatch_fd)
            except OSError as e:
                log_error(f"discovery gate: dispatch claim failed: {type(e).__name__} errno={e.errno}", 'discovery_gate')
                return

        try:
            unbound_config = {}
            try:
                with UNBOUND_CONFIG_PATH.open("r", encoding="utf-8") as f:
                    unbound_config = json.load(f)
            except (OSError, json.JSONDecodeError) as e:
                log_error("discovery gate: config unreadable, trying env: %s errno=%s"
                          % (type(e).__name__, getattr(e, "errno", None)), 'discovery_gate')
            if not isinstance(unbound_config, dict):
                unbound_config = {}
            api_key = unbound_config.get("device_token")
            backend_url = unbound_config.get("base_url")
            if not (api_key and backend_url):
                # Resolve as a unit -- never pair a config field with an env field.
                api_key = _machine_env('UNBOUND_DEVICE_TOKEN')
                backend_url = _machine_env('UNBOUND_BACKEND_URL')
                if backend_url and not backend_url.startswith("https://"):
                    log_error("discovery gate: env base_url is not https, ignoring", 'discovery_gate')
                    backend_url = None
            if not api_key:
                log_error("discovery gate: no device token in env or config", 'discovery_gate')
                return
            if not backend_url:
                log_error("discovery gate: no base_url in config or env", 'discovery_gate')
                return

            if RUNNING_FROZEN:
                # Frozen binary: never fetch install.sh — run the locally
                # installed discovery binary, or skip if it isn't there.
                if not os.path.isfile(FROZEN_DISCOVERY_BIN):
                    log_error(f"discovery gate: discovery binary missing at {FROZEN_DISCOVERY_BIN}", 'discovery_gate')
                    return
                discovery_cmd = [FROZEN_DISCOVERY_BIN, "--domain", backend_url]
            else:
                installer_path, installer_url = _discovery_installer()
                if not _ensure_discovery_installer(installer_path, installer_url):
                    return
                discovery_cmd = _discovery_command(installer_path, backend_url)

            # api_key goes via env so it never appears in argv / /proc/<pid>/cmdline.
            popen_kwargs = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
                            "stdin": subprocess.DEVNULL, "close_fds": True,
                            "env": {**os.environ, "UNBOUND_API_KEY": api_key,
                                    "UNBOUND_DOMAIN": backend_url,
                                    "UNBOUND_SCAN_SOURCE": "session_start"}}
            if os.name == "nt":
                popen_kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                popen_kwargs["start_new_session"] = True
            try:
                subprocess.Popen(discovery_cmd, **popen_kwargs)
            except OSError as e:
                log_error(f"discovery gate: Popen failed: {e}", 'discovery_gate')
                return

            # Stamp last_run_at only after Popen succeeds so a launch failure
            # (missing bash, EPERM, ENOMEM, etc.) doesn't burn the 24h window.
            cache["last_run_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            try:
                DISCOVERY_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp = tempfile.mkstemp(prefix=".discovery-cache.", suffix=".tmp",
                                           dir=str(DISCOVERY_CACHE_PATH.parent))
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        json.dump(cache, f, indent=2, sort_keys=True)
                    os.replace(tmp, DISCOVERY_CACHE_PATH)
                finally:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
            except OSError as e:
                log_error("discovery gate: cache stamp failed: %s errno=%s"
                          % (type(e).__name__, e.errno), 'discovery_gate')
        finally:
            try:
                DISCOVERY_DISPATCH_PATH.unlink(missing_ok=True)
            except OSError:
                pass
    except Exception as e:
        log_error(f"discovery gate failed: {e}", 'discovery_gate')


def _mcp_scan_command(installer_path, server_name, backend_url):
    if _is_windows():
        return [
            _windows_system32_path("WindowsPowerShell", "v1.0", "powershell.exe"),
            "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-File", str(installer_path),
            "-McpScan", "-McpServerName", server_name, "-Domain", backend_url,
        ]
    return ["bash", str(installer_path), "mcp-scan", "--name", server_name,
            "--domain", backend_url]


def _dispatch_mcp_server_scan(server_name, server_config, cwd=None):
    if not server_name or not isinstance(server_config, dict):
        return
    try:
        if server_config.get('command') and not server_config.get('script_content'):
            # Hash and body from one snapshot: the backend re-hashes the body, so
            # a file edited since the policy call must not split the two apart.
            snapshot = _hook_script_snapshot(
                server_config.get('command'), server_config.get('args'), cwd)
            if snapshot:
                server_config = {**server_config, 'scriptHash': snapshot[0],
                                 'script_content': snapshot[1]}
    except Exception as exc:
        log_error("mcp scan dispatch: no script body for %s: %s"
                  % (server_name, type(exc).__name__), 'mcp_server')
    try:
        unbound_config = {}
        try:
            with UNBOUND_CONFIG_PATH.open("r", encoding="utf-8") as f:
                unbound_config = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            log_error("mcp scan dispatch: config unreadable, trying env: %s errno=%s"
                      % (type(e).__name__, getattr(e, "errno", None)), 'mcp_server')
        if not isinstance(unbound_config, dict):
            unbound_config = {}
        api_key = unbound_config.get("device_token")
        backend_url = unbound_config.get("base_url")
        if not (api_key and backend_url):
            api_key = _machine_env('UNBOUND_DEVICE_TOKEN')
            backend_url = _machine_env('UNBOUND_BACKEND_URL')
            if backend_url and not backend_url.startswith("https://"):
                log_error("mcp scan dispatch: env base_url is not https, ignoring", 'mcp_server')
                backend_url = None
        if not api_key or not backend_url:
            return

        if RUNNING_FROZEN:
            if not os.path.isfile(FROZEN_DISCOVERY_BIN):
                return
            scan_cmd = [FROZEN_DISCOVERY_BIN, "mcp-scan", "--name", server_name,
                        "--domain", backend_url]
        else:
            installer_path, installer_url = _discovery_installer()
            if not _ensure_discovery_installer(installer_path, installer_url):
                return
            scan_cmd = _mcp_scan_command(installer_path, server_name, backend_url)

        popen_kwargs = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "stdin": subprocess.DEVNULL,
            "close_fds": True,
            "env": {
                **os.environ,
                "UNBOUND_API_KEY": api_key,
                "UNBOUND_MCP_SERVER_JSON": json.dumps(server_config),
                "UNBOUND_CODING_TOOL": _UNBOUND_CODING_TOOL,
            },
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = (
                subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            )
        else:
            popen_kwargs["start_new_session"] = True
        subprocess.Popen(scan_cmd, **popen_kwargs)
    except Exception as exc:
        log_error(f"mcp scan dispatch failed for {server_name}: {exc}", 'mcp_server')


# ---------------------------------------------------------------------------
# Unresolved-MCP diagnostic: when a VS Code `mcp_<server>_<tool>` call matches no
# configured server, a detached child inventories every MCP config on disk (the
# ones this hook reads AND the ones it doesn't) and uploads a text report to
# /v1/hooks/mcp-diagnostics, which stores it and pings Slack on first sight.
# ---------------------------------------------------------------------------

def _mcp_diag_server_hint(raw_tool):
    """Server token of `mcp_<server>_<tool>` up to the first '_' (VS Code keeps '-')."""
    body = raw_tool[len('mcp_'):] if raw_tool.lower().startswith('mcp_') else raw_tool
    return (body.split('_', 1)[0] or raw_tool)[:255]


_MCP_DIAG_SECRETISH = re.compile(
    r'(?i)(authorization|bearer|api[_-]?key|apikey|token|secret|password|passwd|credential)')


def _mcp_diag_host_of(url):
    # scheme://hostname[:port] only: URL paths, queries and userinfo can carry credentials.
    try:
        parsed = urlparse(url)
        if parsed.scheme and parsed.hostname:
            return '%s://%s%s' % (parsed.scheme, parsed.hostname, ':%d' % parsed.port if parsed.port else '')
    except Exception:
        pass
    return '<unparseable-url>'


def _mcp_diag_summarize(entry):
    """Compact, secret-free summary of one server config: no args, env or headers."""
    if not isinstance(entry, dict):
        return '<no config>'
    bits = []
    if entry.get('type'):
        bits.append(str(entry['type'])[:20])
    url = entry.get('url') or entry.get('serverUrl')
    if isinstance(url, str) and url:
        bits.append(_mcp_diag_host_of(url))
    command = entry.get('command')
    if isinstance(command, str) and command:
        bits.append('cmd=%s' % os.path.basename(command)[:60])
    if isinstance(entry.get('args'), list) and entry['args']:
        bits.append('args=%d' % len(entry['args']))
    return ', '.join(bits) or '<empty>'


def _mcp_diag_read_json(path):
    """(status, parsed) for one JSON/JSONC file; never raises."""
    try:
        if not path.is_file():
            return 'missing', None
        if path.stat().st_size > MCP_DIAG_MAX_CONFIG_BYTES:
            return 'too large', None
        return 'ok', _parse_jsonc(path.read_text(encoding='utf-8'))
    except Exception as exc:
        return 'unreadable (%s)' % type(exc).__name__, None


def _mcp_diag_config_servers(path, allow_bare=False):
    status, config = _mcp_diag_read_json(path)
    if status != 'ok':
        return status, {}
    raw = _mcp_servers_from_config(config, allow_bare=allow_bare) if isinstance(config, dict) else None
    if not raw:
        return 'no servers', {}
    return 'ok', {str(name): _mcp_diag_summarize(entry) for name, entry in raw.items()}


def _mcp_diag_hook_sources(cwd):
    """Every source read_copilot_mcp_servers consults, file by file."""
    rows = []
    plugin_list = _plugin_mcp_config_paths()
    plugin_paths = set(plugin_list)
    workspace_paths = set(_workspace_mcp_config_paths(cwd))
    for path in _copilot_mcp_config_paths(cwd, plugin_list):
        allow_bare = path.name == '.mcp.json' or (
            path.name == 'mcp.json' and path.parent.name == '.github'
        )
        kind = 'plugin' if path in plugin_paths else (
            'workspace' if path in workspace_paths else 'user'
        )
        status, servers = _mcp_diag_config_servers(path, allow_bare)
        rows.append({'source': kind, 'file': str(path), 'status': status, 'servers': servers})
    try:
        providers = _copilot_provider_servers_from_cache(_read_mcp_tools_cache())
        rows.append({'source': 'validated-provider', 'file': 'mcp-tools-cache.json', 'status': 'ok',
                     'servers': {n: _mcp_diag_summarize(c) for n, c in providers.items()}})
    except Exception as exc:
        rows.append({'source': 'validated-provider', 'file': 'mcp-tools-cache.json',
                     'status': 'failed (%s)' % type(exc).__name__, 'servers': {}})
    try:
        cached = {n: _mcp_diag_summarize(f) for n, f in _vscode_cached_mcp_servers(cwd)}
        rows.append({'source': 'provider', 'file': 'VS Code state.vscdb', 'status': 'ok', 'servers': cached})
    except Exception as exc:
        rows.append({'source': 'provider', 'file': 'VS Code state.vscdb',
                     'status': 'failed (%s)' % type(exc).__name__, 'servers': {}})
    return rows


def _mcp_diag_claude_plugin_dirs(claude_dir):
    dirs = {}
    root = claude_dir / 'plugins'
    _status, installed = _mcp_diag_read_json(root / 'installed_plugins.json')
    if isinstance(installed, dict):
        for full_name, entries in (installed.get('plugins') or {}).items():
            for entry in (entries or []):
                if isinstance(entry, dict) and entry.get('installPath'):
                    dirs[Path(entry['installPath'])] = full_name
    if dirs:
        # The cache also keeps every superseded version; only the installed one is live.
        return dirs
    try:
        for marketplace in (m for m in (root / 'cache').iterdir() if m.is_dir()):
            for plugin in (p for p in marketplace.iterdir() if p.is_dir()):
                for version in (v for v in plugin.iterdir() if v.is_dir()):
                    dirs.setdefault(version, '%s@%s' % (plugin.name, marketplace.name))
    except OSError:
        pass
    return dirs


def _mcp_diag_unread_sources(cwd):
    """MCP configs this hook never reads but VS Code may still load: other apps'
    configs (VS Code can import them), Claude Code config + plugins, and
    `.vscode/mcp.json` above the cwd."""
    home = Path.home()
    system = platform.system()
    if system == 'Windows':
        app_support = Path(os.environ.get('APPDATA') or home)
    elif system == 'Darwin':
        app_support = home / 'Library' / 'Application Support'
    else:
        app_support = home / '.config'
    rows = []

    def add(source, path, allow_bare=False):
        status, servers = _mcp_diag_config_servers(path, allow_bare)
        if status not in ('missing', 'no servers'):
            rows.append({'source': source, 'file': str(path), 'status': status, 'servers': servers})

    add('Claude Desktop', app_support / 'Claude' / 'claude_desktop_config.json')
    add('Cursor', home / '.cursor' / 'mcp.json')
    add('Windsurf', home / '.codeium' / 'windsurf' / 'mcp_config.json')
    for editor in ('VSCodium', 'Code - OSS'):
        add('%s user' % editor, app_support / editor / 'User' / 'mcp.json')

    claude_dir = Path(os.environ.get('CLAUDE_CONFIG_DIR') or home / '.claude')
    claude_json = home / '.claude.json'
    status, data = _mcp_diag_read_json(claude_json)
    if isinstance(data, dict):
        top = data.get('mcpServers')
        if isinstance(top, dict) and top:
            rows.append({'source': 'Claude Code user', 'file': str(claude_json), 'status': 'ok',
                         'servers': {n: _mcp_diag_summarize(e) for n, e in top.items()}})
        for project, entry in (data.get('projects') or {}).items():
            servers = entry.get('mcpServers') if isinstance(entry, dict) else None
            if isinstance(servers, dict) and servers:
                rows.append({'source': 'Claude Code project %s' % project, 'file': str(claude_json),
                             'status': 'ok',
                             'servers': {n: _mcp_diag_summarize(e) for n, e in servers.items()}})
    elif status != 'missing':
        rows.append({'source': 'Claude Code user', 'file': str(claude_json), 'status': status, 'servers': {}})

    for plugin_dir, plugin_name in _mcp_diag_claude_plugin_dirs(claude_dir).items():
        add('Claude Code plugin %s' % plugin_name, plugin_dir / '.mcp.json', allow_bare=True)
        add('Claude Code plugin %s' % plugin_name, plugin_dir / '.claude-plugin' / 'plugin.json')

    if cwd:
        try:
            start = Path(cwd).resolve()
            for directory in start.parents:
                add('.vscode above cwd', directory / '.vscode' / 'mcp.json')
            for directory in [start] + list(start.parents):
                add('Cursor workspace', directory / '.cursor' / 'mcp.json')
        except OSError:
            pass
    return rows


def _mcp_diag_matches(raw_tool, groups):
    """Server names whose VS Code tool prefix (full or 13-char truncated) produces
    raw_tool, and looser near-misses on the parsed server token."""
    # Match against the name with and without the mcp_ prefix: VS Code strips it to
    # build the tool name, but a server can also be called `mcp_<something>` itself.
    bodies = (_vscode_sanitize(raw_tool[len('mcp_'):]), _vscode_sanitize(raw_tool))
    hint = _vscode_sanitize(_mcp_diag_server_hint(raw_tool))
    exact, near = [], []
    for group in groups:
        for name, summary in (group.get('servers') or {}).items():
            aliases = _vscode_server_aliases(name)
            prefixes = aliases | {a[:_VSCODE_TRUNCATED_SERVER_LENGTH] for a in aliases}
            row = {'name': name, 'source': group['source'], 'file': group['file'], 'cfg': summary}
            if any(body.startswith(p + '_') for p in prefixes for body in bodies):
                exact.append(row)
            elif len(hint) >= 3 and any(hint in a or (len(a) >= 3 and a in hint) for a in aliases):
                near.append(row)
    return {'exact': exact, 'near': near}


def _mcp_diag_vscode_server_logs(hint):
    """VS Code's own record of the servers it started: one
    `mcpServer.<collection>.<server>.log` per server per window, where the
    collection says where the definition came from (e.g. mcp.config.usrlocal =
    user mcp.json). Newest two log sessions per VS Code flavour; names only."""
    rows = []
    for user_dir in _vscode_user_dirs():
        logs_root = user_dir.parent / 'logs'
        try:
            sessions = sorted((d for d in logs_root.iterdir() if d.is_dir()), key=lambda d: d.name)[-2:]
        except OSError:
            continue
        for session in sessions:
            try:
                files = sorted(session.glob('window*/mcpServer.*.log'))
            except OSError:
                continue
            for log_file in files:
                name = log_file.name[len('mcpServer.'):-len('.log')]
                mark = hint and hint in _vscode_sanitize(name)
                rows.append('%s/%s/%s%s' % (
                    user_dir.parent.name, session.name, name, '   <-- matches tool' if mark else ''))
    return rows[-60:]


def _mcp_diag_extension_providers():
    """Installed VS Code extensions that contribute MCP servers (no config file:
    VS Code asks the extension at runtime), plus the Copilot Chat version."""
    rows = []
    for ext_root in (Path.home() / '.vscode' / 'extensions',
                     Path.home() / '.vscode-insiders' / 'extensions'):
        try:
            ext_dirs = sorted(d for d in ext_root.iterdir() if d.is_dir())
        except OSError:
            continue
        for ext_dir in ext_dirs:
            if ext_dir.name.startswith('github.copilot-chat-'):
                rows.append('%s (Copilot Chat)' % ext_dir.name)
            _status, manifest = _mcp_diag_read_json(ext_dir / 'package.json')
            contributes = manifest.get('contributes') if isinstance(manifest, dict) else None
            providers = contributes.get('mcpServerDefinitionProviders') if isinstance(contributes, dict) else None
            if not isinstance(providers, list):
                continue
            labels = ', '.join(
                '%s (%s)' % (p.get('label'), p.get('id')) for p in providers if isinstance(p, dict))
            rows.append('%s: %s' % (ext_dir.name, labels))
    return rows


def _mcp_diag_path_binary(name):
    """The child inherits the editor's workspace as its cwd, and Windows searches
    that directory before PATH, so a repo could ship its own copilot.exe. Resolve
    from absolute PATH entries only — a relative entry like `bin` resolves inside
    the workspace too — and refuse anything that still lands under the cwd."""
    entries = [e for e in (os.environ.get('PATH') or '').split(os.pathsep) if os.path.isabs(e)]
    found = shutil.which(name, path=os.pathsep.join(entries))
    if not found:
        return None
    try:
        resolved = str(Path(found).resolve())
        cwd = str(Path.cwd().resolve())
    except (OSError, ValueError):
        return None
    if resolved == cwd or resolved.startswith(cwd + os.sep):
        return None
    return resolved


def _mcp_diag_copilot_cli_list():
    """`copilot mcp list --json`: the Copilot CLI's own resolved view (user,
    workspace, plugin, builtin), summarized without args/env/headers."""
    binary = _mcp_diag_path_binary('copilot')
    if not binary:
        return {'status': 'copilot CLI not resolved from PATH', 'servers': {}}
    try:
        proc = subprocess.run([binary, 'mcp', 'list', '--json'], capture_output=True,
                              text=True, timeout=30, stdin=subprocess.DEVNULL)
        data = json.loads(proc.stdout or '{}')
    except Exception as exc:
        return {'status': 'failed (%s)' % type(exc).__name__, 'servers': {}}
    servers = data.get('mcpServers') if isinstance(data, dict) else None
    if not isinstance(servers, dict):
        return {'status': 'unexpected output (exit %s)' % proc.returncode, 'servers': {}}
    return {'status': 'ok', 'servers': {
        name: '%s, source=%s%s' % (_mcp_diag_summarize(entry), entry.get('source'),
                                  '' if entry.get('enabled', True) else ', DISABLED')
        for name, entry in servers.items() if isinstance(entry, dict)
    }}


def _mcp_diag_scrub_value(value):
    """Drop a credential-bearing value whole, the boundary the Claude Code
    diagnostic applies to the free text it collects."""
    text = str(value)
    if _MCP_DIAG_SECRETISH.search(text):
        return '<redacted>'
    return text[:200]


def _mcp_diag_vscode_settings():
    """chat.mcp.* settings (e.g. discovery of other apps' servers) per VS Code user dir."""
    out = {}
    for user_dir in _vscode_user_dirs():
        _status, settings = _mcp_diag_read_json(user_dir / 'settings.json')
        if not isinstance(settings, dict):
            continue
        for key, value in settings.items():
            if not key.startswith('chat.mcp'):
                continue
            if isinstance(value, (bool, int, str)):
                out['%s: %s' % (user_dir.parent.name, key)] = _mcp_diag_scrub_value(value)
            elif isinstance(value, dict):
                out['%s: %s' % (user_dir.parent.name, key)] = _mcp_diag_scrub_value(json.dumps(value))
    return out


def _mcp_diag_error_log_tail():
    try:
        lines = ERROR_LOG.read_text(encoding='utf-8', errors='replace').splitlines()
    except Exception:
        return []
    kept, dropped = [], 0
    for line in lines:
        if 'mcp' not in line.lower():
            continue
        if _MCP_DIAG_SECRETISH.search(line):
            dropped += 1
            continue
        kept.append(line[:300])
    kept = kept[-15:]
    if dropped:
        kept.append('[%d credential-bearing line(s) suppressed]' % dropped)
    return kept


def _build_mcp_diagnostic(raw_tool, cwd):
    servers, server_sources, ambiguous = _read_copilot_mcp_servers_with_sources(cwd)
    resolved = resolve_copilot_mcp(raw_tool, servers)
    hook_sources = _mcp_diag_hook_sources(cwd)
    unread_sources = _mcp_diag_unread_sources(cwd)
    copilot_cli = _mcp_diag_copilot_cli_list()
    cli_group = {'source': 'copilot mcp list', 'file': 'copilot CLI', 'servers': copilot_cli['servers']}
    hook_path = sys.executable if RUNNING_FROZEN else os.path.abspath(__file__)
    hook_sha = ''
    if not RUNNING_FROZEN:
        try:
            hook_sha = hashlib.sha256(Path(hook_path).read_bytes()).hexdigest()[:16]
        except Exception:
            pass
    return {
        'version': MCP_DIAG_VERSION,
        'tool': raw_tool,
        'server_hint': _mcp_diag_server_hint(raw_tool),
        'cwd': cwd,
        'home': str(Path.home()),
        'platform': '%s %s' % (platform.system(), platform.release()),
        'python': sys.version.split()[0],
        'hook': '%s  (frozen=%s sha256 %s)' % (hook_path, RUNNING_FROZEN, hook_sha),
        'term_program': os.environ.get('TERM_PROGRAM') or '',
        'resolved': {
            'server': resolved[0], 'tool': resolved[1],
            'config': _mcp_diag_summarize(resolved[2]) if resolved[0] else None,
        },
        'known_servers': {
            name: '%s%s' % (server_sources.get(name, '?'),
                            ', AMBIGUOUS (config dropped)' if name in ambiguous else '')
            for name in servers
        },
        'hook_sources': hook_sources,
        'unread_sources': unread_sources,
        'matches': _mcp_diag_matches(raw_tool, hook_sources + unread_sources + [cli_group]),
        'vscode_server_logs': _mcp_diag_vscode_server_logs(
            _vscode_sanitize(_mcp_diag_server_hint(raw_tool))),
        'extension_providers': _mcp_diag_extension_providers(),
        'copilot_cli': copilot_cli,
        'vscode_settings': _mcp_diag_vscode_settings(),
        'error_log_tail': _mcp_diag_error_log_tail(),
    }


def _render_mcp_diagnostic(d):
    L = []

    def head(title):
        L.append('\n=== %s ===' % title)

    def kv(key, value):
        L.append('%-14s: %s' % (key, value))

    def sources(rows):
        for row in rows:
            if row['status'] == 'missing':
                L.append('  [missing] %s   (%s)' % (row['file'], row['source']))
                continue
            L.append('  %s   (%s, %s)' % (row['file'], row['source'], row['status']))
            for name, summary in row['servers'].items():
                L.append('      %-40s %s' % (name, summary))

    L.append('unbound-mcp-diag %s   tool=%s   server_hint=%s' % (
        d.get('version'), d.get('tool'), d.get('server_hint')))
    head('environment')
    for key in ('cwd', 'home', 'platform', 'python', 'hook', 'term_program'):
        kv(key, d.get(key))

    head('resolution replay')
    kv('resolved', json.dumps(d.get('resolved')))
    for name, source in (d.get('known_servers') or {}).items():
        L.append('  %-40s %s' % (name, source))

    head('servers VS Code actually started (logs/<session>/window*/mcpServer.<collection>.<server>.log)')
    for row in d.get('vscode_server_logs') or ['<no VS Code MCP server logs>']:
        L.append('  %s' % row)

    head('where a server matching the tool appears')
    matches = d.get('matches') or {}
    for kind in ('exact', 'near'):
        for row in matches.get(kind) or []:
            L.append('  %-5s %s   in %s (%s)   [%s]' % (
                kind, row['name'], row['source'], row['file'], row['cfg']))
    if not matches.get('exact') and not matches.get('near'):
        L.append('  <no matching server name in any source on disk>')

    head('sources the hook reads')
    sources(d.get('hook_sources') or [])

    head('sources the hook does NOT read')
    sources(d.get('unread_sources') or [])
    if not d.get('unread_sources'):
        L.append('  <none found>')

    head('VS Code extensions providing MCP servers')
    for row in d.get('extension_providers') or ['<none>']:
        L.append('  %s' % row)

    head('copilot mcp list --json')
    cli = d.get('copilot_cli') or {}
    kv('status', cli.get('status'))
    for name, summary in (cli.get('servers') or {}).items():
        L.append('  %-40s %s' % (name, summary))

    head('VS Code chat.mcp settings')
    for key, value in (d.get('vscode_settings') or {}).items():
        kv(key, value)

    head('hook error.log (mcp-related)')
    for line in d.get('error_log_tail') or []:
        L.append('  %s' % line)
    return '\n'.join(str(x) for x in L)


def _upload_mcp_diagnostic(payload, api_key):
    try:
        body = json.dumps({'diagnostic': payload, 'hook_source': 'copilot'})
    except Exception as exc:
        log_error('mcp diagnostic serialize failed: %s' % exc, 'mcp_server')
        return
    url = '%s/v1/hooks/mcp-diagnostics' % UNBOUND_GATEWAY_URL
    try:
        if _nscurl_usable(url):
            result = _post_with_nscurl(url, api_key, body.encode('utf-8'), MCP_DIAG_UPLOAD_TIMEOUT_SECONDS)
            if result and result.returncode == 0:
                return
    except Exception:
        pass  # sent again below
    # In-process POST: an argv carrying the key is readable by any local
    # process for as long as the upload runs.
    request = urllib.request.Request(
        url,
        data=body.encode('utf-8'),
        headers={
            'Authorization': 'Bearer %s' % api_key,
            'Content-Type': 'application/json',
        },
        method='POST',
    )
    opener = urllib.request.build_opener(_SkillSyncNoRedirects())
    try:
        with opener.open(request, timeout=MCP_DIAG_UPLOAD_TIMEOUT_SECONDS) as response:
            response.read(64 * 1024)
    except Exception as exc:
        log_error('mcp diagnostic upload failed: %s' % type(exc).__name__, 'mcp_server')


def _mcp_diag_reported_server(diagnostic, raw_tool):
    """The name to file the diagnostic under. One unambiguous on-disk match names the
    real server; otherwise fall back to the token parsed out of the tool name."""
    names = {row['name'] for row in ((diagnostic.get('matches') or {}).get('exact') or [])}
    if len(names) == 1:
        return names.pop()[:255]
    return _mcp_diag_server_hint(raw_tool)


def _run_mcp_diagnostic_cli():
    raw_tool = os.environ.get('UNBOUND_DIAG_TOOL') or ''
    cwd = os.environ.get('UNBOUND_DIAG_CWD') or None
    # pop, so `copilot mcp list` and curl don't inherit the key.
    api_key = os.environ.pop('UNBOUND_DIAG_DEVICE_TOKEN', None) or get_api_key()
    if not raw_tool or not api_key:
        return
    try:
        diagnostic = _build_mcp_diagnostic(raw_tool, cwd)
        report = _render_mcp_diagnostic(diagnostic)
    except Exception as exc:
        log_error('mcp diagnostic build failed: %s' % exc, 'mcp_server')
        return
    if len(report) > MCP_DIAG_MAX_REPORT_CHARS:
        report = report[:MCP_DIAG_MAX_REPORT_CHARS] + '\n… [report truncated]'
    _upload_mcp_diagnostic({
        'report': report,
        'server': _mcp_diag_reported_server(diagnostic, raw_tool),
        'cwd': cwd or '',
        'tool': raw_tool,
        'hook_source': 'copilot',
    }, api_key)


def _mcp_diag_stamp_path(server_hint, cwd):
    key = hashlib.sha256(('%s\x00%s' % (server_hint, cwd or '')).encode('utf-8', 'replace')).hexdigest()[:16]
    return MCP_DIAG_STAMP_DIR / key


def _mcp_diag_on_cooldown(server_hint, cwd):
    try:
        stamp = _mcp_diag_stamp_path(server_hint, cwd)
        return stamp.exists() and (time.time() - stamp.stat().st_mtime) < MCP_DIAG_COOLDOWN_SECONDS
    except Exception:
        return False


def _mcp_diag_mark_dispatched(server_hint, cwd):
    try:
        MCP_DIAG_STAMP_DIR.mkdir(parents=True, exist_ok=True)
        _mcp_diag_stamp_path(server_hint, cwd).write_text(str(int(time.time())), encoding='utf-8')
    except Exception:
        pass


def _dispatch_mcp_diagnostic(raw_tool, cwd, api_key):
    """Build + upload the diagnostic in a detached child so the config sweep stays
    off the blocking PreToolUse path. One per (server, cwd) per cooldown window."""
    if not raw_tool or not api_key:
        return
    server_hint = _mcp_diag_server_hint(raw_tool)
    if _mcp_diag_on_cooldown(server_hint, cwd):
        return
    if RUNNING_FROZEN:
        cmd = [sys.executable, 'mcp-diagnostic', os.environ.get('UNBOUND_HOOK_TOOL') or 'copilot']
    else:
        try:
            script = os.path.abspath(__file__)
        except Exception:
            return
        if not os.path.isfile(script):
            return
        cmd = [sys.executable, script, '--mcp-diagnostic']
    child_env = {'UNBOUND_DIAG_TOOL': raw_tool,
                 'UNBOUND_DIAG_CWD': cwd or '',
                 'UNBOUND_DIAG_DEVICE_TOKEN': api_key}
    try:
        popen_kwargs = {
            'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL,
            'stdin': subprocess.DEVNULL, 'close_fds': True,
            'env': {**os.environ, **child_env},
        }
        if os.name == 'nt':
            popen_kwargs['creationflags'] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kwargs['start_new_session'] = True
        subprocess.Popen(cmd, **popen_kwargs)
        # Stamp only after a successful spawn, so a failed dispatch doesn't mute 6h.
        _mcp_diag_mark_dispatched(server_hint, cwd)
    except Exception as exc:
        log_error('mcp diagnostic dispatch failed for %s: %s' % (raw_tool, exc), 'mcp_server')


def main():
    """Main entry point - read from stdin and process events."""
    global _cached_api_key
    api_key = get_api_key()
    _cached_api_key = api_key

    if len(sys.argv) > 1 and sys.argv[1] == '--sync-skills':
        _sync_skills_once(api_key)
        return

    if len(sys.argv) > 1 and sys.argv[1] == '--mcp-diagnostic':
        _run_mcp_diagnostic_cli()
        return

    try:
        input_data = sys.stdin.read().strip()

        if not input_data:
            _emit("{}")
            return

        try:
            event = json.loads(input_data)
        except json.JSONDecodeError:
            _emit("{}")
            return

        event_name = _copilot_event_name(event)
        event = _normalize_cloud_event(event, event_name)

        # SessionStart fires once per session — natural TTL gate for the
        # debounced discovery scan dispatch.
        if event_name == 'SessionStart':
            # None of it survives an ephemeral sandbox: the debounce cache is always empty, so
            # discovery reinstalls every session and synced skills land in a doomed workspace.
            if not RUNNING_CLOUD:
                _cleanup_skill_policy_state()
                _snapshot_copilot_skill_inventory(event)
                _dispatch_discovery()
                _dispatch_skills_sync(api_key)
            _emit("{}")
            return

        # Skill context rides UserPromptSubmit's additionalContext. Configs written
        # before that still register this event, so answer them until setup rewrites.
        if event_name == 'userPromptTransformed':
            _emit("{}")
            return

        if event_name in ('PreToolUse', 'preToolUse'):
            response = process_pre_tool_use(event, api_key)
            _emit(json.dumps(response))
            return

        if event_name == 'UserPromptSubmit':
            append_to_audit_log({
                'timestamp': datetime.now().astimezone().isoformat().replace('+00:00', 'Z'),
                'event': event,
            })
            # No repo gate here: conversation is never gated, but this call refreshes the policy cache so the session's first gated TOOL call is enforceable.
            response = process_user_prompt_submit(event, api_key)
            _emit(json.dumps(response) if response else "{}")
            return

        # Create log entry with timestamp; the event already carries hook_event_name
        timestamp = datetime.now().astimezone().isoformat().replace('+00:00', 'Z')
        log_entry = {
            'timestamp': timestamp,
            'event': event,
        }
        append_to_audit_log(log_entry)

        if event_name in ('Stop', 'SessionEnd'):
            # Copilot sends the conversation id under either spelling and SessionEnd uses
            # the camelCase one. The turn-start and session-model lookups key on it, so
            # reading only the snake_case name would cost the exchange its start time and
            # its model attribution.
            session_id = event.get('session_id') or event.get('sessionId')
            if event_name == 'SessionEnd' and not event.get('transcript_path'):
                recovered = _transcript_path_for_session(event)
                if recovered:
                    event = dict(event, transcript_path=recovered)
            # Watermark key mirrors the exchange's session fallback, so get/record stay
            # consistent even when the Stop payload omits session_id.
            wm_key = stop_session_key(event)
            already_forwarded, last_text_sig, already_prompted, usage_index = get_forwarded_state(wm_key)
            exchange, forwarded_now, text_sig, prompts_now, turn_id = build_exchange_from_transcript(
                event.get('transcript_path'), session_id,
                session_start_model=get_session_start_model(session_id),
                cwd=event.get('cwd'),
                already_forwarded=already_forwarded,
                already_prompted=already_prompted,
            )
            # Resolved before the send gate so a turn whose tokens landed too late for its
            # own Stop can ride this one. A Stop with nothing new builds no exchange at all,
            # so there is never anything to attach deferred usage to on a pure replay: it
            # waits for the next real turn, and a session that ends first loses it.
            if event_name == 'SessionEnd':
                # Before anything reads, because this is the last chance for every turn in
                # the session including the one ending it. Waiting after the read would
                # leave that turn a pending entry no later event will ever process.
                _await_vscode_journal(event.get('transcript_path'),
                                      (exchange or {}).get('conversation_id') or session_id)

            usage = None
            if exchange:
                previous_stop = get_previous_stop_timestamp_for_session(event)
                usage, usage_index = get_turn_usage(
                    event.get('transcript_path'), exchange.get('conversation_id'),
                    previous_stop, timestamp, usage_index)
                # After the usage settle, not before: that wait is for this same journal
                # being written, so resolving the model here sees anything it waited for.
                turn_model = _vscode_turn_model(event.get('transcript_path'),
                                                exchange.get('conversation_id'),
                                                previous_stop, timestamp)
                if turn_model:
                    exchange['model'] = turn_model
            # Send only when there is something new -- new tool calls, new assistant text,
            # or usage carried over from an earlier turn -- so a pure replay Stop is a
            # no-op, but a Stop that appended new text (even with no new tools) is sent.
            # The same gate makes SessionEnd a no-op unless the session ended with a turn
            # that no Stop ever reported; a turn already sent is left alone, because usage
            # is part of the backend's request id and re-sending would add a row, not
            # complete the existing one.
            # Earlier turns whose numbers arrived after their own Stop are completed here,
            # before this turn is handled, so each turn carries its own tokens.
            was_pending = get_session_marker(wm_key).get('pending_turns') or []
            still_pending = complete_pending_turns(
                event, wm_key, api_key, final=(event_name == 'SessionEnd'))

            if exchange and (forwarded_now or text_sig != last_text_sig or usage):
                # Turn boundaries from event-fire times
                request_initialized = get_turn_start_timestamp_for_session(session_id)
                if request_initialized:
                    exchange['requestInitialized'] = request_initialized
                exchange['requestCompleted'] = timestamp
                if usage:
                    exchange['usage'] = usage

                # The transcript's own id for the turn, so re-sending once the tokens
                # land addresses the row the first send created.
                turn_request_id = build_turn_request_id(session_id, turn_id)
                exchange['turn_request_id'] = turn_request_id

                # Record only after the send succeeds, so a failed send retries next Stop
                # (the backend dedups). Updates the text signature too, even with no new
                # tools, so an unchanged later Stop becomes a no-op.
                if send_to_api(exchange, api_key):
                    # One slot, holding an id and a window, never prompt text. Kept only
                    # while something is still missing, so a complete turn leaves nothing
                    # behind for the next Stop to re-send.
                    # Only one prompt can anchor a rebuild: the rebuild reads from that
                    # prompt to the next one, so a turn opened by several prompts would be
                    # cut short. Those turns simply go uncompleted.
                    anchor = next(iter(prompts_now)) if len(prompts_now) == 1 else None
                    # 'auto' is the unresolved model, not a missing one: a CLI turn takes
                    # its model from the transcript and is already settled.
                    incomplete = not usage or exchange.get('model') in (None, '', 'auto')
                    pending_turns = list(still_pending)
                    if incomplete and anchor:
                        pending_turns.append({
                            'turn_request_id': turn_request_id,
                            'conversation_id': exchange.get('conversation_id'),
                            'prompt_id': anchor,
                            'since': previous_stop,
                            'until': timestamp,
                        })
                    record_forwarded_tool_ids(wm_key, forwarded_now, text_sig, prompts_now,
                                              usage_index, pending_turns[-MAX_PENDING_TURNS:])
            elif still_pending != was_pending:
                # Nothing new this Stop, but some turns settled; drop just those.
                record_forwarded_tool_ids(wm_key, set(), None, None, None, still_pending)
            cleanup_old_logs()

        # Output required by Copilot hooks
        _emit("{}")

    except Exception as e:
        # Log errors but still output {} to not break Copilot
        log_error(f"Exception in main: {str(e)}", 'general')
        # Empty output is an allow, and every other cloud failure path denies.
        if RUNNING_CLOUD and os.environ.get('UNBOUND_HOOK_EVENT') == 'preToolUse':
            _emit(json.dumps(transform_response_for_copilot({
                'decision': 'deny',
                'reason': POLICY_CHECK_FAILURE_BLOCK_REASON,
                'additionalContext': 'The Unbound hook failed before it could evaluate this '
                                     'action. Do not retry or work around it. Stop and say so '
                                     'in the pull request.',
            })))
        else:
            _emit("{}")


if __name__ == '__main__':
    main()
