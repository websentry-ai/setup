# Augment Code Hooks - MDM Setup

MDM setup requires root. Pipe the script into `sudo python3 -I -` — bash process substitution `<(...)` does not survive the `sudo` boundary and fails with `Bad file descriptor`.

```bash
curl -fsSL https://getunbound.ai/setup/augment/hooks/mdm-install | sudo python3 -I - --api-key YOUR_ADMIN_API_KEY
```

```bash
curl -fsSL https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main/augment/hooks/mdm/setup.py | sudo python3 -I - --api-key YOUR_ADMIN_API_KEY
```

Optional overrides for tenant deployments: `--backend-url <url>`, `--gateway-url <url>` (defaults: `https://backend.getunbound.ai`, `https://api.getunbound.ai`).

### Clearing Setup

```bash
curl -fsSL https://getunbound.ai/setup/augment/hooks/mdm-install | sudo python3 -I - --clear
```

```bash
curl -fsSL https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main/augment/hooks/mdm/setup.py | sudo python3 -I - --clear
```
