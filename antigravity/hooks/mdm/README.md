# Antigravity Hooks - MDM Setup

```bash
sudo python3 -c "$(curl -fsSL https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main/antigravity/hooks/mdm/setup.py)" --api-key YOUR_ADMIN_API_KEY
```

For every user on the device, setup installs the hook at `~/.gemini/antigravity-hooks/unbound.py` and adds an `unbound` entry to `~/.gemini/config/hooks.json`. Each user's other hooks are left as they are.

Optional overrides for tenant deployments: `--backend-url <url>`, `--gateway-url <url>` (defaults: `https://backend.getunbound.ai`, `https://api.getunbound.ai`).

### Clearing Setup

```bash
sudo python3 -c "$(curl -fsSL https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main/antigravity/hooks/mdm/setup.py)" --clear
```
