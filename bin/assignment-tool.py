"""Internal, monitor-UID tool subprocess; all bindings arrive on a private pipe."""

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from muse_discord.external_apps.policy import Refused as AppRefused
from muse_discord.instance import Instance
from muse_discord.work_packet import MAX_PACKET, encode
from muse_discord.work_store import Refused, ToolError, WorkStore
from muse_discord.work_tools import execute


def main():
    fd = int(sys.argv[1])
    os.set_inheritable(fd, False)
    instance = Instance.configured()
    if instance is None:
        return 1
    uid, req = json.load(sys.stdin)
    try:
        result = execute(instance, WorkStore(instance.state / "work.sqlite"), uid, req)
    except ToolError as exc:
        result = {"error": exc.code}
    except AppRefused as exc:
        result = {
            "error": {
                "INVALID_ARGUMENTS": "invalid_arguments",
                "EXECUTION_UNCERTAIN": "execution_failed",
            }.get(exc.code, "refused")
        }
    except Refused, SystemExit:
        result = {"error": "refused"}
    data = encode(result)
    if len(data) > MAX_PACKET:
        data = encode({"error": "result_unavailable"})
    with os.fdopen(fd, "wb") as output:
        output.write(data)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
