# Copilot Hooks - MDM Setup

```bash
curl -fsSL https://getunbound.ai/setup/copilot/hooks/mdm-install | sudo python3 -I - --api-key YOUR_ADMIN_API_KEY
```

```bash
curl -fsSL https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main/copilot/hooks/mdm/setup.py | sudo python3 -I - --api-key YOUR_ADMIN_API_KEY
```

Optional overrides for tenant deployments: `--backend-url <url>`, `--gateway-url <url>` (defaults: `https://backend.getunbound.ai`, `https://api.getunbound.ai`).

### Clearing Setup

```bash
curl -fsSL https://getunbound.ai/setup/copilot/hooks/mdm-install | sudo python3 -I - --clear
```

```bash
curl -fsSL https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main/copilot/hooks/mdm/setup.py | sudo python3 -I - --clear
```
