# Antigravity Hooks for Unbound Gateway
Run the command to setup Antigravity Hooks with Unbound:

```bash
python3 <(curl -fsSL https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main/antigravity/hooks/setup.py) --domain gateway.getunbound.ai
```

Setup adds an `unbound` entry to `~/.gemini/config/hooks.json` and installs the hook at `~/.gemini/antigravity-hooks/unbound.py`. Your other hooks are left as they are. Run again with `--clear` to remove both.

Optional overrides for tenant deployments: `--backend-url <url>`, `--gateway-url <url>` (defaults: `https://backend.getunbound.ai`, `https://api.getunbound.ai`).
