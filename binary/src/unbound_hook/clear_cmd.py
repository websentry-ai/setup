"""`unbound-hook clear` — full deregistration.

Reuses each vendored MDM module's clear_setup() verbatim (system env vars
from every user's rc files, managed/enterprise hook settings, codex feature
flag, per-user copilot hooks, cursor restart) — those writers operate on the
same files whether the registered command was python or the binary — then
removes the legacy per-user remote-fetch discovery LaunchAgents.

Each clear_setup() first tells the backend who removed its tool and leaves a
receipt for the next setup run. --initiated-by mdm marks an MDM agent's
unattended run as an admin removal.

Parity note: like the python --clear, this does NOT remove
~/.unbound/config.json. The pkg-owned system LaunchDaemon is left to the
pkg's own uninstall.
"""

import os
import sys
import uuid

from ._loader import load_browser_extension_module, load_mdm_setup_module
from . import migration

CLEAR_TOOLS = ("claude-code", "cursor", "codex", "copilot", "augment", "antigravity")
USAGE = "Usage: unbound-hook clear [--debug] [--initiated-by mdm]"


def _bad_argument(argv):
    """The first argument clear doesn't take, or None. --initiated-by takes mdm or user."""
    i = 0
    while i < len(argv):
        if argv[i] == "--initiated-by" and i + 1 < len(argv) and argv[i + 1] in ("mdm", "user"):
            i += 2
        elif argv[i] == "--debug":
            i += 1
        else:
            return argv[i]
    return None


def _set_removal_env() -> None:
    """Every tool's clear reports the same removal: the CLI's values when it ran this, else the binary's."""
    os.environ.setdefault("UNBOUND_CLEAR_SOURCE", "unbound_hook")
    os.environ.setdefault("UNBOUND_CLEAR_COMMAND", "unbound-hook clear")
    try:
        uuid.UUID(os.environ.get("UNBOUND_REMOVAL_ID", ""))
    except ValueError:
        os.environ["UNBOUND_REMOVAL_ID"] = str(uuid.uuid4())


def run(argv) -> int:
    m0 = load_mdm_setup_module("claude-code")
    # The MDM admin key and its backend a wrapper handed over, out of env before anything forks or runs.
    mdm_key, mdm_backend = m0.take_mdm_key()
    bad = _bad_argument(argv)
    if bad is not None:
        print(f"Unknown argument: {bad}", file=sys.stderr)
        print(USAGE, file=sys.stderr)
        return 2

    if not m0.check_admin_privileges():
        print("unbound-hook clear requires administrator/root privileges. Re-run with sudo.",
              file=sys.stderr)
        return 1

    _set_removal_env()
    failures = []
    for tool in CLEAR_TOOLS:
        print(f"\n{'=' * 60}\n[{tool}] clear\n{'=' * 60}")
        try:
            m = load_mdm_setup_module(tool)
            m.DEBUG = True
            m.clear_setup(argv=argv, mdm_key=mdm_key, mdm_backend=mdm_backend)
            # A registration left in place (a Grok block, or hooks.json) still runs the hook.
            if tool == "cursor" and (not m.remove_grok_managed_hooks()
                                     or os.path.lexists(m.get_enterprise_hooks_dir() / "hooks.json")):
                failures.append(tool)
        except SystemExit:
            failures.append(tool)
        except Exception as e:
            print(f"[{tool}] clear failed: {e}", file=sys.stderr)
            failures.append(tool)

    # Removes the extension's native host, and the Chrome policy entry an older setup wrote.
    try:
        if not load_browser_extension_module().clear_setup():
            failures.append("browser-extension")
    except Exception as e:
        print(f"[browser-extension] clear failed: {e}", file=sys.stderr)
        failures.append("browser-extension")

    print(f"\n{'=' * 60}\n[migration] python-era sweep (LaunchAgents, hook files, remote-fetch artifacts)\n{'=' * 60}")
    status, reason = migration.run_sweep()
    if status == "deferred":
        print(f"[migration] {reason}", file=sys.stderr)
        failures.append("migration")

    # Each tool's clear keeps the shared token while another tool's hook remains; all are gone now.
    if not m0._remove_env_var_for_all_users("UNBOUND_DEVICE_TOKEN"):
        failures.append("UNBOUND_DEVICE_TOKEN")

    if failures:
        print(f"\nClear finished with failure(s): {', '.join(failures)}", file=sys.stderr)
        return 1
    print("\nClear complete.")
    return 0
