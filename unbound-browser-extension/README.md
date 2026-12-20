# Unbound Browser Extension

The [Unbound extension](https://chromewebstore.google.com/detail/unbound/dhmncefokekbnfblnlcdappkednipdlc) logs chats on ChatGPT, Claude, Gemini and other AI sites to the Unbound gateway. A device needs two things:

1. **The native host `com.unbound.host`.** The extension uses it to read the device token from `~/.unbound/config.json`. Unbound onboarding installs it on every run. Nothing else is needed for this part.
2. **The extension itself.** Your org force-installs it in Chrome, from Google Admin or with a Chrome policy from your MDM. See [Install the extension](#install-the-extension).

The order does not matter. The extension starts to log chats when both are in place.

Setup does not write the Chrome policy. An earlier version did, and that caused two problems: macOS deletes policy files that do not come from an MDM profile, and a policy written on the device replaces the extensions an admin forces from Google Admin.

## Install the extension

Use one method. The extension ID is `dhmncefokekbnfblnlcdappkednipdlc`.

### Google Admin

Use this if your org manages Chrome from Google Admin (Google Workspace or Chrome Enterprise Core).

1. Open **Devices → Chrome → Apps & extensions → Users & browsers**.
2. Select the organizational unit.
3. Click **+ → Add Chrome app or extension by ID**, and enter `dhmncefokekbnfblnlcdappkednipdlc` from the Chrome Web Store.
4. Set the installation policy to **Force install**, and save.

This covers the users in that organizational unit when they sign in to Chrome. For every profile on a device, including personal ones, enroll the browsers in Chrome Enterprise Core and apply the setting under **Managed browsers**.

### Chrome policy from your MDM

Use this if your org manages devices with an MDM and does not manage Chrome from Google Admin. The policy is `ExtensionInstallForcelist` with this entry:

```
dhmncefokekbnfblnlcdappkednipdlc;https://clients2.google.com/service/update2/crx
```

| | How to set it |
|---|---|
| macOS (Jamf, Kandji, Intune and others) | Upload [`unbound-chrome-extension.mobileconfig`](unbound-chrome-extension.mobileconfig) as a configuration profile, and scope it to the same devices as the Unbound onboarding policy. In Jamf Pro: **Computers → Configuration Profiles → Upload**. |
| Windows (Intune, Group Policy) | Set **Google Chrome → Extensions → Configure the list of force-installed apps and extensions**. It writes `HKLM\SOFTWARE\Policies\Google\Chrome\ExtensionInstallForcelist`. |
| Linux | Add `{"ExtensionInstallForcelist": ["<the entry above>"]}` to a JSON file in `/etc/opt/chrome/policies/managed/`. |

If your MDM already sets `ExtensionInstallForcelist` for Chrome, add the entry to that list. Do not make a second profile or policy for the same list, because Chrome uses only one of them.

If your org also forces extensions per user from Google Admin, use the Google Admin method. A device-level list can replace a user-level list.

## Install the native host by itself

Onboarding does this for you. To run only this step, with admin rights and Python 3:

macOS and Linux:

```bash
curl -fsSL https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main/unbound-browser-extension/setup.py | sudo python3 -I -
```

Windows, from an elevated Command Prompt:

```bat
curl.exe -fsSL https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main/unbound-browser-extension/setup.py | py -3 -I -
```

Devices that already ran Unbound setup have `~/.unbound/config.json`, so the token is optional.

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

This removes the native host. `~/.unbound/config.json` stays, because other Unbound tools use it. Every onboarding `--clear` runs this step.

To remove the extension, remove it from Google Admin or remove the Chrome policy in your MDM.

Clear never edits Chrome policy, on any OS. An earlier version of setup wrote the policy itself, and an entry there may now be your own, so clear leaves it. If Chrome still force-installs the extension after a clear, clear prints a warning that names the file or registry key:

- **macOS:** the next MDM profile push rebuilds `/Library/Managed Preferences`, which removes an entry no profile sets.
- **Linux:** delete `/etc/opt/chrome/policies/managed/unbound-browser-extension.json`, or remove the entry from the file the warning names.
- **Windows:** open `HKLM\SOFTWARE\Policies\Google\Chrome\ExtensionInstallForcelist`. Its values have numbers as names (`1`, `2` and so on). Delete the value whose data starts with `dhmncefokekbnfblnlcdappkednipdlc`.

## What it changes

| | macOS | Linux | Windows |
|---|---|---|---|
| Host manifest | `/Library/Google/Chrome/NativeMessagingHosts/com.unbound.host.json` | `/etc/opt/chrome/native-messaging-hosts/com.unbound.host.json` | `C:\Program Files\Unbound\BrowserExtension\com.unbound.host.json`, registered at `HKLM\SOFTWARE\Google\Chrome\NativeMessagingHosts\com.unbound.host` |
| Host | `/Library/Application Support/Unbound/BrowserExtension/unbound_host.py` | `/opt/unbound/browser-extension/unbound_host.py` | `unbound_host.py` and `unbound_host.bat` in the folder above |

All files are in admin-owned folders, so users can't change them. On macOS and Linux the script stops if a host folder is not owned by root or users can write to it. On Windows it resets the host folder so only administrators and SYSTEM can write to it. Chrome runs the host directly: the `.py` file through its first line on macOS and Linux, and the one-line `.bat` file on Windows.

On Macs set up with the signed runtime (`unbound-hook setup`), the host manifest names the `unbound-hook` binary and no `unbound_host.py` is written.

The host runs on the Python that ran the setup when root owns that Python. Otherwise, for example with Homebrew, it runs on `/usr/bin/python3`. On Windows, the host runs on the setup Python only when it is under Program Files. Otherwise, or when a user can't reach it, each user's own `py -3` runs the host.

## Check it works

1. Open `chrome://policy` and click **Reload policies**. `ExtensionInstallForcelist` lists `dhmncefokekbnfblnlcdappkednipdlc`.
2. Open `chrome://extensions`. Unbound shows as installed by your organization.
3. Send a message on chatgpt.com. The chat shows up under **Logs** on the dashboard.

If the extension doesn't appear, restart Chrome. If Logs stay empty, open the extension's service worker console from `chrome://extensions`. `Specified native messaging host not found` means the host isn't installed, so run onboarding again. `config unreadable` or `no api_key in config` means `~/.unbound/config.json` has no token.
