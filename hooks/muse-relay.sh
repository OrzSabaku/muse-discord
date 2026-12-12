#!/usr/bin/env bash
# One wake per turn. Never put conversation data in the wake notification.
set -euo pipefail
# shellcheck source=/dev/null
source "$HATCH_HOOK_RUNTIME"
pkg="${MUSE_DISCORD_DIR:-/opt/muse-discord}"
runtime="${MUSE_RELAY_DIR:?set MUSE_RELAY_DIR to the instance runtime directory}"
python="${MUSE_RELAY_PYTHON:-$pkg/.venv/bin/python}"
relay=("$python" "$pkg/bin/muse-relay.py" "$runtime")
turn=$("${relay[@]}" claim --raw)
if [[ -z "$turn" ]]; then
    silent "no pending Muse relay turn" '{}'
    exit 0
fi
# The runtime may exit inside wake. Buffer its stdout verdict until success.
set +e
verdict=$(set -e; wake "muse-discord relay turn" "{\"turn\":\"$turn\"}")
status=$?
set -e
if (( status == 0 )); then
    printf '%s\n' "$verdict"
elif (( status == 1 )) && [[ -z "$verdict" ]] && "${relay[@]}" release "$turn"; then
    echo "Muse relay wake failed before dispatch; turn requeued." >&2
else
    echo "Muse relay wake outcome unknown; not requeuing." >&2
fi
exit "$status"
