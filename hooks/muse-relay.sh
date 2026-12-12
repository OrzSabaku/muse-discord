#!/usr/bin/env bash
# One wake per turn. Never put conversation data in the wake notification.
set -euo pipefail
# shellcheck source=/dev/null
source "$HATCH_HOOK_RUNTIME"
pkg="${MUSE_DISCORD_DIR:-/opt/muse-discord}"
runtime="${MUSE_RELAY_DIR:?set MUSE_RELAY_DIR to the instance runtime directory}"
python="${MUSE_RELAY_PYTHON:-$pkg/.venv/bin/python}"
payload=$("$python" "$pkg/bin/muse-relay.py" "$runtime" claim)
if [[ -z "$payload" ]]; then
    silent "no pending Muse relay turn" '{}'
    exit 0
fi
wake "muse-discord relay turn" "$payload"
