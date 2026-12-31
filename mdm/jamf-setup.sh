#!/bin/bash
# Unbound setup for a pkg deployed from your own Jamf. Downloads nothing; it only
# calls your backend, for the install report. Run it After the pkg.
# Parameters: $4 api key, $5 "include-browser-extension" for older runtimes only (an old discovery key is ignored), $6 backend url, $7 gateway url,
# $8 clear, $9 backfill, $10 skip-managed-settings, $11 frontend url.
set -euo pipefail

PREFIX="/opt/unbound"
GROK_CONFIG="/etc/grok/managed_config.toml"
PKG_ID="ai.getunbound.runtime"
DAEMON_LABEL="ai.getunbound.discovery"
HOOK="$PREFIX/current/unbound-hook/unbound-hook"

API_KEY="${4:-}"
BACKEND_URL="${6:-https://backend.getunbound.ai}"
GATEWAY_URL="${7:-https://api.getunbound.ai}"
FRONTEND_URL="${11:-}"
CURRENT_STEP="preflight"
install_succeeded=0

json_escape() { printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' -e 's/[[:cntrl:]]//g'; }

# Same rule as normalize_url in each tool's setup.py: default to https, no trailing slash.
normalize_url() {
  local v="$1"
  v="${v#"${v%%[![:space:]]*}"}"; v="${v%"${v##*[![:space:]]}"}"
  [[ -n "$v" ]] || return 0
  [[ "$v" == http://* || "$v" == https://* ]] || v="https://$v"
  while [[ "$v" == */ ]]; do v="${v%/}"; done
  printf '%s' "$v"
}

# macOS's nscurl negotiates post-quantum key exchange and its curl does not.
NSCURL="/usr/bin/nscurl"

# Same rules as _nscurl_usable in each tool's setup.py, which explains them.
# shellcheck disable=SC2329  # invoked from the EXIT trap
nscurl_usable() {
  local major dir file newest="" proxies on=' : 1'
  major="$(sw_vers -productVersion | cut -d. -f1)"
  [[ -x "$NSCURL" && "$major" -ge 26 ]] || return 1
  [[ -z "${https_proxy:-}${HTTPS_PROXY:-}${all_proxy:-}${ALL_PROXY:-}" ]] || return 1
  [[ "$(command -v curl)" == /usr/bin/curl || -z "${CURL_CA_BUNDLE:-}${SSL_CERT_FILE:-}${SSL_CERT_DIR:-}" ]] || return 1
  for dir in "${CURL_HOME:-}" "${XDG_CONFIG_HOME:-}" "${HOME:-}" ~root; do
    [[ ! -f "$dir/.curlrc" && ! -f "$dir/curlrc" && ! -f "$dir/.config/curlrc" ]] || return 1
  done
  for file in /Users/*/{.claude/hooks,.codex/hooks,.copilot/hooks,.cursor/hooks,.gemini/antigravity-hooks,.augment/hooks}/.policy_cache.json; do
    [[ -f "$file" && "$file" != /Users/Shared/* ]] || continue
    run_with_timeout 5 plutil -extract nscurl_enabled raw -expect bool -o - "$file" >/dev/null 2>&1 || continue
    [[ -n "$newest" && ! "$file" -nt "$newest" ]] || newest="$file"
  done
  [[ -z "$newest" || -z "$(find "${newest%/.*/*/*}/.unbound/nscurl/paused" -mmin -60 2>/dev/null)" ]] || return 1
  [[ -z "$newest" || "$(run_with_timeout 5 plutil -extract nscurl_enabled raw -o - "$newest" 2>/dev/null)" == true ]] || return 1
  proxies="$(run_with_timeout 2 scutil --proxy 2>/dev/null)" || return 1
  [[ ! "$proxies" =~ (HTTPEnable|HTTPSEnable|SOCKSEnable|ProxyAutoConfigEnable|ProxyAutoDiscoveryEnable)$on ]]
}

# shellcheck disable=SC2329  # invoked from the EXIT trap
run_nscurl() {
  run_with_timeout "$1" "$NSCURL" -i --ignore-location --fast-connect-timeout -m "$@" 2>&1
}

# Prints the report's HTTP status, or fails for curl to send it: a repeat only updates the Mac's one row.
# shellcheck disable=SC2329  # invoked from the EXIT trap
nscurl_report() {
  local url="$1" body="$2" config reply answered='HTTP/[0-9.]+ ([2-5][0-9][0-9])'
  [[ "$url" == https://* ]] && nscurl_usable || return 1
  # A network can drop nscurl's larger handshake without a word, so the report waits for one reply first.
  [[ "$(run_nscurl 12 "${url%"${url#https://*/}"}")" =~ $answered ]] || return 1
  # Any local user can read arguments, so the key goes in a configuration. The rest of it is nscurl's own defaults.
  config="$(printf '{"$version": 100000, "$archiver": "NSKeyedArchiver", "$top": {"root": {"CF$UID": 1}}, "$objects": ["$null",
    {"$class": {"CF$UID": 3}, "HTTPAdditionalHeaders": {"CF$UID": 2}, "TLSMinimumSupportedProtocol": 8,
     "HTTPMaximumConnectionsPerHost": 6, "timeoutIntervalForRequest": 60.0, "allowsCellularAccess": true,
     "allowsConstrainedNetworkAccess": true, "_allowsVirtualInterfaces": true, "_allowsTLSSessionResumption": true,
     "_allowsTLSFallback": true, "usesClassicLoadingMode": true},
    {"$class": {"CF$UID": 4}, "NS.keys": [{"CF$UID": 5}], "NS.objects": [{"CF$UID": 6}]},
    {"$classname": "NSURLSessionConfiguration", "$classes": ["NSURLSessionConfiguration", "NSObject"]},
    {"$classname": "NSDictionary", "$classes": ["NSDictionary", "NSObject"]},
    "X-API-KEY", "%s"]}' "$(json_escape "$API_KEY")" | plutil -convert xml1 -o - -)" || return 1
  # bash has already deleted the files behind 3 and 4 when nscurl reads them. Without room for them, curl needs none.
  exec 3<<<"$config" 4<<<"$body" || return 1
  reply="$(run_nscurl 10 -M POST -H 'Content-Type: application/json' -H 'Accept-Encoding: identity' \
    --effective-configuration-read /dev/fd/3 -T /dev/fd/4 "$url")" || true
  [[ "$reply" =~ $answered && "${BASH_REMATCH[1]}" == 2?? ]] || return 1
  printf '%s' "${BASH_REMATCH[1]}"
}

# Prints the HTTP status of the install report POST.
# shellcheck disable=SC2329  # invoked from the EXIT trap
post_report() {
  local url
  url="$(normalize_url "$BACKEND_URL")/api/v1/automations/mdm/install-report/"
  nscurl_report "$url" "$1" 2>/dev/null && return
  printf 'X-API-KEY: %s\n' "$API_KEY" | curl -sS -m 10 -o /dev/null -w '%{http_code}' -X POST "$url" \
    -H 'Content-Type: application/json' \
    -H @- \
    -d "$1" 2>/dev/null
}

# shellcheck disable=SC2329  # invoked from the EXIT trap
report() {
  local serial version body http_code
  serial="$(ioreg -rd1 -c IOPlatformExpertDevice 2>/dev/null | awk -F'"' '/IOPlatformSerialNumber/{print $4; exit}')" || serial=""
  version="$(pkgutil --pkg-info "$PKG_ID" 2>/dev/null | awk '/^version:/{print $2}')" || version=""
  body="$(printf '{"serial_number":"%s","step":"%s","exit_code":%d,"installer_version":"%s","hostname":"%s","os_version":"%s","ts":%d}' \
    "$(json_escape "$serial")" "$(json_escape "$CURRENT_STEP")" "$1" \
    "$(json_escape "$version")" "$(json_escape "$(hostname)")" \
    "$(json_escape "$(sw_vers -productVersion)")" "$(date +%s)")"
  http_code="$(post_report "$body")" || http_code="000"
  case "$http_code" in
    2??) ;;
    *) echo "::install-report POST failed: HTTP ${http_code} (step=${CURRENT_STEP})" >&2 ;;
  esac
}

# shellcheck disable=SC2329  # invoked from the EXIT trap
on_exit() {
  local code=$1
  if [[ $code -ne 0 ]]; then
    echo "UNBOUND_INSTALL_FAILED step=${CURRENT_STEP} code=${code}" >&2
  fi
  if [[ -n "$API_KEY" && ( $code -ne 0 || $install_succeeded -eq 1 ) ]]; then
    report "$code" || true
  fi
}
trap 'on_exit $?' EXIT

# macOS has no `timeout`.
run_with_timeout() {
  local secs="$1"; shift
  "$@" & local pid=$!
  ( sleep "$secs" && kill -9 "$pid" 2>/dev/null ) >/dev/null 2>&1 & local watchdog=$!
  local rc=0
  wait "$pid" 2>/dev/null || rc=$?
  pkill -P "$watchdog" 2>/dev/null || true
  kill "$watchdog" 2>/dev/null || true; wait "$watchdog" 2>/dev/null || true
  return "$rc"
}

# A runtime released before clear took --initiated-by exits 2 on it, so run the plain clear then.
# The admin key and the admin's backend go to the clear in env, never argv, and only to that one command; the
# clear sends the key nowhere else. An older runtime ignores both.
clear_with_binary() {
  local rc=0
  if [[ -n "${API_KEY:-}" ]]; then
    UNBOUND_MDM_KEY="$API_KEY" UNBOUND_MDM_BACKEND_URL="$(normalize_url "$BACKEND_URL")" \
      run_with_timeout 300 "$1" clear --initiated-by mdm || rc=$?
  else
    run_with_timeout 300 "$1" clear --initiated-by mdm || rc=$?
  fi
  [[ $rc -eq 2 ]] || return "$rc"
  run_with_timeout 300 "$1" clear
}

# Grok keeps running our entries after the binary they call is gone, so take them out without it.
# Fails when they are still there. Same markers and check as cursor/mdm/setup.py.
remove_grok_block() {
  local f="$1" rest tmp ours='^# (>>>|<<<) unbound cursor hooks|^([^#]*[{,])?[[:space:]]*command[[:space:]]*=.*(cursor/hooks/unbound\.py|unbound-hook[^[:space:]]*[[:space:]]+hook[[:space:]]+cursor)'
  [[ -f "$f" ]] && grep -qiE "$ours" "$f" || return 0
  [[ ! -L "$f" && ! -L "${f%/*}" ]] || return 1
  # Only when each marker is there exactly once, in order.
  rest="$(awk '/^# >>> unbound cursor hooks/{s=1;b++} !s{print} /^# <<< unbound cursor hooks$/{s=0;e++} END{exit !(b==1 && e==1 && !s)}' "$f")" || return 1
  ! grep -qiE "$ours" <<<"$rest" || return 1
  [[ "$rest" == *[![:space:]]* ]] || { rm -f "$f"; return; }
  # Through a copy, so a failed write leaves the admin's file whole.
  tmp="$(mktemp "$f.XXXXXX")" && cp -p "$f" "$tmp" && printf '%s\n' "$rest" > "$tmp" && mv -f "$tmp" "$f" || { rm -f "${tmp:-}"; return 1; }
}

# Each slot accepts generic booleans plus only its own token.
is_clear_token()        { case "$(printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]')" in 1|true|yes|clear|--clear) return 0;; *) return 1;; esac; }
is_backfill_token()     { case "$(printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]')" in 1|true|yes|backfill|--backfill) return 0;; *) return 1;; esac; }
is_skip_managed_token() { case "$(printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]')" in 1|true|yes|skip-managed-settings|--skip-managed-settings) return 0;; *) return 1;; esac; }
# Parameter 5 used to hold the discovery key, so only this exact token counts, never a boolean.
is_extension_token() { case "$(printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]')" in include-browser-extension|--include-browser-extension) return 0;; *) return 1;; esac; }

[[ $EUID -eq 0 ]] || { echo "must run as root (Jamf runs scripts as root)" >&2; exit 1; }

if is_clear_token "${8:-}"; then
  CURRENT_STEP="clear"
  if [[ -x "$HOOK" ]] && clear_with_binary "$HOOK"; then
    echo "binary teardown complete"
  else
    echo "binary unavailable or failed; removing runtime files only"
  fi
  launchctl bootout "system/$DAEMON_LABEL" 2>/dev/null || true
  rm -f "/Library/LaunchDaemons/${DAEMON_LABEL}.plist" /etc/newsyslog.d/ai.getunbound.conf
  # Also after a successful clear: an older binary doesn't know about this block.
  if ! remove_grok_block "$GROK_CONFIG"; then
    echo "Unbound's hooks may still be in $GROK_CONFIG; keeping the runtime they call" >&2
    exit 1
  fi
  rm -rf "$PREFIX"
  pkgutil --forget "$PKG_ID" >/dev/null 2>&1 || true
  echo "UNBOUND_CLEAR_OK"
  exit 0
fi

[[ -n "$API_KEY" ]] || { echo "API key (parameter 4) is required" >&2; exit 2; }
args=(setup --api-key "$API_KEY" --backend-url "$BACKEND_URL" --gateway-url "$GATEWAY_URL")
compact_frontend="${FRONTEND_URL//[[:space:]]/}"
if [[ -n "$compact_frontend" ]]; then
  [[ "$compact_frontend" != -* ]] || { echo "frontend url (parameter 11) must be a URL" >&2; exit 2; }
  args+=(--frontend-url "$FRONTEND_URL")
fi
if is_backfill_token "${9:-}"; then args+=(--backfill); fi
if is_skip_managed_token "${10:-}"; then args+=(--skip-managed-settings); fi
# A current runtime installs the extension host on every run and ignores this flag. A runtime from before that
# change installs the host only with it, so keep passing it when parameter 5 asks. Never pass it otherwise:
# a runtime older than the flag rejects it.
if is_extension_token "${5:-}"; then args+=(--include-browser-extension); fi

CURRENT_STEP="runtime_check"
[[ -x "$HOOK" ]] || { echo "Unbound runtime not installed: add the pkg to this policy and run this script After it" >&2; exit 1; }

CURRENT_STEP="setup"
"$HOOK" "${args[@]}"

install_succeeded=1
exit 0
