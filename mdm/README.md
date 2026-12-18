# mdm-onboard

Runs all five MDM setup steps for an admin device enrollment in one shot:

1. **Claude Code** MDM setup
2. **Cursor** MDM setup
3. **Codex** MDM setup
4. **GitHub Copilot** MDM setup
5. **Coding-discovery** scan (separate repo)

**Pi Coding Agent** MDM setup also runs, before the discovery scan, but only when pi is detected on the device: the `pi` binary on `PATH`, in a machine bin directory or in any user's bin directories, or `.pi/agent/auth.json` / `.pi/agent/sessions` in any user's home. A device without pi skips the step; that is reported as skipped, not as a failure. A device where that could not be checked, such as one with a home that cannot be read, gets Pi set up. Every other tool installs unconditionally. This applies on Windows too, since `onboard.ps1` forwards to `onboard.py`. `--clear` / `-Clear` always runs Pi's clear step, because a device whose pi was uninstalled still carries the extension and the key export.

Every step uses `--api-key` (the admin MDM key). The discovery scan authenticates as the device's owner, whose key is resolved from the hardware serial, so no separate discovery key is needed. `--discovery-key` / `-DiscoveryKey` is still accepted so existing MDM policies keep working, but it is ignored.

Every run installs the **browser extension's native host** after the tools (see `unbound-browser-extension/README.md`), and every `--clear` / `-Clear` removes it. Onboarding does not install the extension itself: force-install it from Google Admin, or with a Chrome policy from your MDM. The macOS binary onboard (`onboard.sh`) does the same; there the `unbound-hook` binary is the native host, so no Python is needed. `--include-browser-extension` / `-IncludeBrowserExtension`, and `include-browser-extension` in Jamf parameter 5, are still accepted so existing MDM policies keep working, but they are ignored.

Each step runs in its own subprocess; a failure in one does not abort the others. A summary at the end lists which steps succeeded and which failed.

## Windows

MDM setup requires Administrator privileges. Download and execute the PowerShell wrapper:

```powershell
Invoke-WebRequest -Uri 'https://getunbound.ai/setup/mdm/windows/onboard' -OutFile onboard.ps1; .\onboard.ps1 -ApiKey YOUR_ADMIN_API_KEY
```

The wrapper automatically:
- Checks for Administrator privileges
- Detects Python (py/python3/python)
- Downloads and executes onboard.py
- Deletes itself after completion

Optional parameters:
```powershell
# Tenant deployment URLs
.\onboard.ps1 -ApiKey YOUR_KEY -BackendUrl https://backend.example.com -GatewayUrl https://api.example.com

# Enable backfill of historical transcripts (opt-in)
.\onboard.ps1 -ApiKey YOUR_KEY -Backfill

# Claude Code only: install the hook script, leave managed-settings.json alone
.\onboard.ps1 -ApiKey YOUR_KEY -SkipManagedSettings
```

### Clearing Setup (Windows)

```powershell
Invoke-WebRequest -Uri 'https://getunbound.ai/setup/mdm/windows/onboard' -OutFile onboard.ps1; .\onboard.ps1 -Clear
```

## macOS/Linux

MDM setup requires root privileges. Pass the script to `python3 -c` via command substitution — bash process substitution `<(...)` does not survive the `sudo` boundary and fails with `Bad file descriptor`.

```bash
sudo python3 -c "$(curl -fsSL https://getunbound.ai/setup/mdm/onboard)" \
    --api-key YOUR_ADMIN_API_KEY
```

```bash
sudo python3 -c "$(curl -fsSL https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main/mdm/onboard.py)" \
    --api-key YOUR_ADMIN_API_KEY
```

Optional overrides for tenant deployments: `--backend-url <url>`, `--gateway-url <url>` (defaults: `https://backend.getunbound.ai`, `https://api.getunbound.ai`). The `--backend-url` value also becomes the discovery scan's `--domain`.

`--skip-managed-settings` is passed to the **Claude Code** step only: it installs the hook script and leaves `managed-settings.json` alone, for orgs whose Claude Code policy is managed remotely from the Anthropic admin console. See `claude-code/hooks/mdm/README.md` for the ordering caveats.

### Clearing Setup (macOS/Linux)

```bash
sudo python3 -c "$(curl -fsSL https://getunbound.ai/setup/mdm/onboard)" --clear
```

```bash
sudo python3 -c "$(curl -fsSL https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main/mdm/onboard.py)" --clear
```

A clear passes `--initiated-by mdm` to every tool. Each tool first tells the backend it was removed. A run by the MDM agent (root, no `sudo`, no terminal) shows on the dashboard as Removed by Admin. A run from a terminal, as above, shows as Uninstalled.
