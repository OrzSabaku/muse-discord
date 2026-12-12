#!/usr/bin/env python3
"""Run the configured text worker under its own UID, with message context on stdin."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from muse_discord.work_socket import MAX_PACKET, exchange

# Allow the full systemd worker timeout plus time to submit the result.
MIN_LEASE_REMAINING = 9 * 60 + 10


def main(socket_path, command):
    assignment = json.loads((Path(os.environ["CREDENTIALS_DIRECTORY"]) / "assignment").read_bytes())
    if assignment is None:
        return 0
    if assignment["expires"] - time.time() < MIN_LEASE_REMAINING:
        return 1
    env = dict(os.environ, MUSE_DISCORD_WORKER_SOCKET=str(socket_path))
    with subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env
    ) as process:
        assert process.stdin and process.stdout
        process.stdin.write(json.dumps(assignment["context"]).encode())
        process.stdin.close()
        data = process.stdout.read(MAX_PACKET + 1)
        if len(data) > MAX_PACKET:
            process.kill()
            return 1
        if process.wait():
            return 1
    reply = json.loads(data)
    if reply == {"error": "bridge_unavailable"}:
        request = {"op": "bridge_unavailable"}
    elif isinstance(reply, dict) and set(reply) - {"target", "reminder"} == {"text"}:
        request = {"op": "submit", **reply}
    else:
        return 1
    exchange(socket_path, {**request, "id": assignment["id"], "lease": assignment["lease"]})
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1], sys.argv[2:]))
    except ValueError, OSError, KeyError:
        raise SystemExit("Worker result unavailable or refused.") from None
