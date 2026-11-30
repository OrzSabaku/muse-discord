#!/bin/sh
# The monitor account claims one assignment. PID 1 transfers a private copy
# to the worker unit with LoadCredential; no lease is present in argv or logs.
set -eu
umask 077
runtime=$1
install -d -m 0700 "$runtime/dispatch"
exec /opt/muse-discord/.venv/bin/python /opt/muse-discord/bin/worker-ipc.py \
    --socket "$runtime/worker.sock" claim >"$runtime/dispatch/assignment"
