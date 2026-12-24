#!/usr/bin/env bash
# Adds the caches to read to NIX_CONFIG, for every later step's nix: accept-flake-config once
# a job, the caches in $SUBSTITUTERS and $PUBLIC_KEYS each time (the extra- settings add up).
# The nix-cache and setup-nix actions run it.
set -euo pipefail
conf=()
[ -n "${NIX_CONFIG:-}" ] && conf+=("$NIX_CONFIG")
grep -qx 'accept-flake-config = true' <<<"${NIX_CONFIG:-}" || conf+=("accept-flake-config = true")
[ -n "${SUBSTITUTERS:-}" ] && conf+=("extra-substituters = $SUBSTITUTERS")
[ -n "${PUBLIC_KEYS:-}" ] && conf+=("extra-trusted-public-keys = $PUBLIC_KEYS")
eof="EOF_$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')"
{ echo "NIX_CONFIG<<$eof"; printf '%s\n' "${conf[@]}"; echo "$eof"; } >> "$GITHUB_ENV"
