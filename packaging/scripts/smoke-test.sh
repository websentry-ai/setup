#!/bin/bash
# Smoke-run both freshly built bundles on the runner (WEB-4789):
#   * --version on each binary
#   * a REAL tool+event hook dispatch that proves a vendored module loaded
#   * SessionStart re-launches the binary itself (sync-skills) through sys.executable
#   * if Rosetta is available, repeat --version under forced x86_64 so the
#     Intel slice is proven to EXECUTE, not just exist in lipo output.
# Usage: smoke-test.sh <dist-dir>
set -euo pipefail

[[ $# -eq 1 ]] || { echo "usage: $0 <dist-dir>" >&2; exit 2; }
dist="$1"
hook="$dist/unbound-hook/unbound-hook"
discovery="$dist/unbound-discovery/unbound-discovery"

echo "--- unbound-hook --version"
"$hook" --version

echo "--- unbound-discovery --version"
"$discovery" --version

# json falls back to its pure-Python parser without _json and nothing fails, the
# hooks just parse transcripts about 8x slower.
echo "--- unbound-hook bundles json's C parser (_json)"
if [[ -z "$(find "$dist/unbound-hook" -name '_json*.so' -print -quit)" ]]; then
  echo "FAIL: no _json extension in $dist/unbound-hook — json would run its pure-Python parser" >&2
  exit 1
fi

# Real vendored-module dispatch — NOT just dispatcher boot.
#
# Why a full tool+event (claude-code PreToolUse), not bare `hook`: with no
# tool arg the dispatcher short-circuits at hook_cmd.py ("args[0] not in
# TOOLS" -> print {} exit 0) WITHOUT loading any vendored module, so a bundle
# with a missing/corrupt _internal/vendored/ tree would still pass. We must
# force a vendored import.
#
# Why exit 0 is NOT a sufficient assertion: the hook fails OPEN by design.
# A failed vendored import is caught at hook_cmd.py and prints the neutral
# `{}` with exit 0 — invisible to a returncode check. The hooks run as root
# on the fleet and a silently-non-enforcing hook is exactly the regression
# CI must catch (the fleet never will). So we assert on OUTPUT, not status:
# the claude-code PreToolUse module, gateway unreachable, fails open to the
# literal `{"suppressOutput": true}` (claude-code/hooks/unbound.py). A bundle
# whose vendored module failed to import emits `{}` instead — no
# "suppressOutput" token. That token is the proof the module actually ran.
echo "--- unbound-hook hook claude-code PreToolUse (vendored-module dispatch)"
sample='{"hook_event_name":"PreToolUse","tool_name":"Bash","tool_input":{"command":"ls -la"},"session_id":"ci-smoke"}'
# Dead local port so the module fails open instead of hanging on / reaching a
# real gateway; HOME is the runner's, which has no ~/.unbound config.
out="$(printf '%s' "$sample" | UNBOUND_GATEWAY_URL="http://127.0.0.1:9" "$hook" hook claude-code PreToolUse)"
echo "$out"

# (a) JSON sanity, pure shell (plutil -lint mis-parses bare JSON from stdin).
case "$out" in
  "{"*"}"|"["*"]") ;;
  *) echo "FAIL: hook output is not JSON: [$out]" >&2; exit 1 ;;
esac
# (b) Load-bearing: the vendored claude-code module MUST have run. The
# fail-open neutral `{}` (missing/corrupt vendored module) lacks this token.
case "$out" in
  *'"suppressOutput": true'*|*'"suppressOutput":true'*) ;;
  *) echo "FAIL: hook claude-code PreToolUse returned '$out', not the vendored module's fail-open response — the vendored module did not load (missing/corrupt _internal/vendored/). The bundle would silently STOP enforcing on the fleet." >&2
     exit 1 ;;
esac

# Tenant-gateway resolution (unbound_hook/_tenant.py) — the one dispatch path
# the case above cannot reach: it exports UNBOUND_GATEWAY_URL, which wins
# before ~/.unbound/config.json is ever read. Here the variable is UNSET and a
# throwaway HOME records a gateway, so the bundle must read + parse + validate
# the config itself.
#
# Again exit 0 / the fail-open token prove nothing on their own: a bundle whose
# resolver failed would quietly fall back to the default gateway. So a fake
# `curl` first on PATH records the URL the module asked for (and answers
# "connection refused", exit 7, so the module fails open) — the recorded URL is
# the proof, and it guarantees this case can never reach a real host.
echo "--- unbound-hook hook claude-code PreToolUse (gateway_url from config.json)"
smoke_tmp="$(mktemp -d)"
trap 'rm -rf "$smoke_tmp"' EXIT
mkdir -p "$smoke_tmp/home/.unbound" "$smoke_tmp/bin"
printf '%s' '{"device_token":"smoke-key","gateway_url":"https://127.0.0.1:9"}' \
  > "$smoke_tmp/home/.unbound/config.json"
cat > "$smoke_tmp/bin/curl" <<'SHIM'
#!/bin/sh
for arg in "$@"; do
  case "$arg" in
    http://*|https://*) printf '%s\n' "$arg" >> "$SMOKE_CURL_LOG" ;;
  esac
done
cat > /dev/null
exit 7
SHIM
chmod +x "$smoke_tmp/bin/curl"
out="$(printf '%s' "$sample" | env -u UNBOUND_GATEWAY_URL -u UNBOUND_DEVICE_TOKEN \
  HOME="$smoke_tmp/home" PATH="$smoke_tmp/bin:$PATH" \
  SMOKE_CURL_LOG="$smoke_tmp/curl.log" "$hook" hook claude-code PreToolUse)"
echo "$out"
case "$out" in
  *'"suppressOutput": true'*|*'"suppressOutput":true'*) ;;
  *) echo "FAIL: hook claude-code PreToolUse (config gateway) returned '$out', not the vendored module's fail-open response." >&2
     exit 1 ;;
esac
touch "$smoke_tmp/curl.log"
cat "$smoke_tmp/curl.log"
if ! grep -qxF 'https://127.0.0.1:9/v1/hooks/pretool' "$smoke_tmp/curl.log"; then
  echo "FAIL: the hook did not route to the gateway_url recorded in ~/.unbound/config.json — tenant devices would send hook traffic to the default gateway." >&2
  exit 1
fi
if grep -qv '^https://127\.0\.0\.1:9/' "$smoke_tmp/curl.log"; then
  echo "FAIL: the hook requested a URL outside the recorded gateway (see log above)." >&2
  exit 1
fi

# Chrome native host: the reply comes from the bundled extension installer's host source, so a bundle
# without that file fails here. The request is {"type":"get_key"} behind its 4-byte length (18).
echo "--- unbound-hook chrome-extension://... (native messaging host)"
out="$(printf '\x12\x00\x00\x00{"type":"get_key"}' | HOME="$smoke_tmp/home" \
  "$hook" chrome-extension://dhmncefokekbnfblnlcdappkednipdlc/ | tr -d '\000')"
case "$out" in
  *'"api_key": "smoke-key"'*) ;;
  *) echo "FAIL: the native host returned '$out', not the device token from config.json." >&2
     exit 1 ;;
esac

# Self re-launch: SessionStart starts a detached `<this binary> sync-skills`
# through sys.executable. A bundle whose sys.executable is not runnable
# (Nuitka points it at <dist>/python) fails open, so only the child's own
# request proves the re-launch worked: wait for its skills-sync URL in the log.
echo "--- unbound-hook hook claude-code SessionStart (sync-skills re-launch)"
: > "$smoke_tmp/curl.log"
session_start='{"hook_event_name":"SessionStart","source":"startup","session_id":"ci-smoke"}'
out="$(printf '%s' "$session_start" | env -u UNBOUND_GATEWAY_URL -u UNBOUND_DEVICE_TOKEN -u UNBOUND_CLAUDE_API_KEY \
  HOME="$smoke_tmp/home" PATH="$smoke_tmp/bin:/usr/bin:/bin" \
  SMOKE_CURL_LOG="$smoke_tmp/curl.log" "$hook" hook claude-code SessionStart)"
echo "$out"
synced=false
for _ in $(seq 1 30); do
  if grep -qxF 'https://127.0.0.1:9/v1/hooks/skills/sync' "$smoke_tmp/curl.log"; then
    synced=true
    break
  fi
  sleep 1
done
cat "$smoke_tmp/curl.log"
if [[ "$synced" != true ]]; then
  echo "FAIL: SessionStart did not re-launch '$hook sync-skills', so org skills would never sync on devices." >&2
  exit 1
fi

if arch -x86_64 /usr/bin/true 2>/dev/null; then
  echo "--- Rosetta present: re-running --version under x86_64"
  arch -x86_64 "$hook" --version
  arch -x86_64 "$discovery" --version
else
  echo "--- Rosetta not available; skipping forced-x86_64 execution check"
fi

echo "Smoke test passed."
