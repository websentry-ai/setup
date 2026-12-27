#!/bin/bash
# Ship bytecode for the vendored hook modules, so the hook does not recompile them on every call.
# Usage: compile-vendored.sh <unbound-hook-bundle-dir> <python>
#   <python> must be the interpreter version the bundle was built with.
set -euo pipefail

[[ $# -eq 2 ]] || { echo "usage: $0 <bundle-dir> <python>" >&2; exit 2; }
bundle="$1"; python="$2"

vendored="$(find "$bundle" -type d -name vendored)"
[[ -n "$vendored" && "$vendored" != *$'\n'* ]] || { echo "ERROR: expected one vendored/ in $bundle, found: ${vendored:-none}" >&2; exit 1; }

# checked-hash, not the default timestamp: build-pkg.sh's cp -R changes mtimes, and the root-owned install cannot be rewritten.
"$python" -m compileall -q -f --invalidation-mode checked-hash "$vendored"
echo "compiled vendored modules in $vendored"
