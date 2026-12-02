# claude-code-mdm-setup

MDM setup requires root. Pipe the script into `sudo python3 -I -` — bash process substitution `<(...)` does not survive the `sudo` boundary and fails with `Bad file descriptor`.

```bash
curl -fsSL https://getunbound.ai/setup/claude-code/gateway/mdm-install | sudo python3 -I - --api-key YOUR_ADMIN_API_KEY
```

```bash
curl -fsSL https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main/claude-code/gateway/mdm/setup.py | sudo python3 -I - --api-key YOUR_ADMIN_API_KEY
```

### Optional Parameters

- `--backend-url <url>` - Backend REST API host (default: `https://backend.getunbound.ai`)
- `--gateway-url <url>` - AI gateway host wired into ANTHROPIC_BASE_URL (default: `https://api.getunbound.ai`)
- `--app_name JumpCloud` - Specify MDM provider
- `--debug` - Show detailed output

### Clearing Setup

```bash
curl -fsSL https://getunbound.ai/setup/claude-code/gateway/mdm-install | sudo python3 -I - --clear
```

```bash
curl -fsSL https://raw.githubusercontent.com/websentry-ai/setup/refs/heads/main/claude-code/gateway/mdm/setup.py | sudo python3 -I - --clear
```
