# Unbound Browser Extension

Installs the [Unbound extension](https://chromewebstore.google.com/detail/unbound/dhmncefokekbnfblnlcdappkednipdlc) in Google Chrome for every user on the device. The extension logs chats on ChatGPT, Claude, Gemini and z.ai to the Unbound gateway.

The script does three things:

1. Force-installs the extension from the Chrome Web Store with Chrome's `ExtensionInstallForcelist` policy. Users can't remove or turn it off.
2. Installs the native host `com.unbound.host`. The extension uses it to read the device token from `~/.unbound/config.json`.
3. Restarts Chrome on macOS so the extension installs right away. Chrome reopens with the same tabs. If Chrome can't be restarted, it installs the extension the next time it starts.

It needs admin rights and Python 3. Devices that already ran Unbound setup have both, and they already have `~/.unbound/config.json`, so the token is optional.

## Install

macOS and Linux:

```bash
curl -fsSL https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main/unbound-browser-extension/setup.py | sudo python3 -I -
```

Windows, from an elevated Command Prompt:

```bat
curl.exe -fsSL https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main/unbound-browser-extension/setup.py | py -3 -I -
```

Options:

- `UNBOUND_API_KEY=<device token>` (environment variable): also writes the token to `~/.unbound/config.json` for every user. Other settings in the file stay as they are. If a user's file isn't valid JSON, the script leaves it alone and skips that user. Set it from an MDM script variable, for example `sudo UNBOUND_API_KEY="$TOKEN" python3 -I -`, so the token stays out of the process list and shell history.
- `--api-key <device token>`: does the same as `UNBOUND_API_KEY`. The token shows up in `ps` while the script runs, so prefer the variable.
- `--gateway-url <url>`: with a token, also writes the gateway URL. Without it, the extension uses `https://api.getunbound.ai`.
- `--debug`: prints more detail.

## Clear

```bash
curl -fsSL https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main/unbound-browser-extension/setup.py | sudo python3 -I - --clear
```

```bat
curl.exe -fsSL https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main/unbound-browser-extension/setup.py | py -3 -I - --clear
```

This removes the policy entry and the native host. Chrome then uninstalls the extension. `~/.unbound/config.json` stays, because other Unbound tools use it.

## What it changes

| | macOS | Linux | Windows |
|---|---|---|---|
| Chrome policy | `/Library/Managed Preferences/com.google.Chrome.plist` | `/etc/opt/chrome/policies/managed/unbound-browser-extension.json` | `HKLM\SOFTWARE\Policies\Google\Chrome\ExtensionInstallForcelist` |
| Host manifest | `/Library/Google/Chrome/NativeMessagingHosts/com.unbound.host.json` | `/etc/opt/chrome/native-messaging-hosts/com.unbound.host.json` | `C:\Program Files\Unbound\BrowserExtension\com.unbound.host.json`, registered at `HKLM\SOFTWARE\Google\Chrome\NativeMessagingHosts\com.unbound.host` |
| Host | `/Library/Application Support/Unbound/BrowserExtension/unbound_host.py` | `/opt/unbound/browser-extension/unbound_host.py` | `unbound_host.py` and `unbound_host.bat` in the folder above |

All files are in admin-owned folders, so users can't change them. On macOS and Linux the script stops if a host folder is not owned by root or users can write to it. On Windows it resets the host folder so only administrators and SYSTEM can write to it. Chrome runs the host directly: the `.py` file through its first line on macOS and Linux, and the one-line `.bat` file on Windows.

On Macs set up with the signed runtime (`unbound-hook setup --include-browser-extension`), the host manifest names the `unbound-hook` binary and no `unbound_host.py` is written.

The host runs on the Python that ran the setup when root owns that Python. Otherwise, for example with Homebrew, it runs on `/usr/bin/python3`. On Windows, the host runs on the setup Python only when it is under Program Files. Otherwise, or when a user can't reach it, each user's own `py -3` runs the host.

The script adds its entry to an existing policy list and leaves other entries alone. It also adds `ExtensionInstallForcelist` to `PolicyListMultipleSourceMergeList`. Without that, Chrome uses only this device's list and ignores extensions forced from Chrome Enterprise Core. Clear removes that merge entry only if this script added it.

## Check it works

1. Open `chrome://policy`. `ExtensionInstallForcelist` lists `dhmncefokekbnfblnlcdappkednipdlc`.
2. Open `chrome://extensions`. Unbound shows as installed by your organization.
3. Send a message on chatgpt.com. The chat shows up under **Logs** on the dashboard.

If the extension doesn't appear, restart Chrome. If Logs stay empty, open the extension's service worker console from `chrome://extensions`. `Specified native messaging host not found` means the host isn't installed. `config unreadable` or `no api_key in config` means `~/.unbound/config.json` has no token, so run the script again with `UNBOUND_API_KEY`.

## MDM notes

- **macOS:** macOS can rebuild `/Library/Managed Preferences` from the MDM's profiles. If the extension disappears later, set the policies in a configuration profile for `com.google.Chrome` through your MDM instead: `ExtensionInstallForcelist` = `dhmncefokekbnfblnlcdappkednipdlc;https://clients2.google.com/service/update2/crx`, and `PolicyListMultipleSourceMergeList` = `ExtensionInstallForcelist`. Run the script anyway for the native host.
- **Windows:** if Group Policy already sets `ExtensionInstallForcelist`, a policy refresh can replace this entry. Add the same entry to the Group Policy instead.
- **Linux:** if another file in `/etc/opt/chrome/policies/managed/` already sets `ExtensionInstallForcelist`, the script adds its entry to that file, because Chrome reads the list from only one file. If a tool rewrites that file later, add the entry in that tool.
