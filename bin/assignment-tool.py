"""Internal, monitor-UID tool subprocess; all bindings arrive on a private pipe."""

import contextlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from muse_discord.instance import Instance
from muse_discord.work_packet import MAX_PACKET, encode
from muse_discord.work_store import WorkStore
from muse_discord.work_tools import execute


def main():
    instance = Instance.configured()
    if instance is None:
        return 1
    uid, req = json.load(sys.stdin)
    with contextlib.redirect_stdout(sys.stderr):
        result = execute(instance, WorkStore(instance.state / "work.sqlite"), uid, req)
    data = encode(result)
    if len(data) > MAX_PACKET:
        return 1
    sys.stdout.buffer.write(data)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
