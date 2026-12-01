#!/usr/bin/env python3
"""Claim as the dispatcher, or submit a result / call a leased tool as the worker."""

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from muse_discord.work_socket import MAX_PACKET, exchange
from muse_discord.work_store import ToolError


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--socket", default=os.environ.get("MUSE_DISCORD_WORKER_SOCKET"))
    parser.add_argument("operation", choices=("claim", "submit", "tool"))
    args = parser.parse_args()
    if not args.socket:
        parser.error("worker socket required")
    try:
        req = {"op": args.operation}
        if args.operation in ("submit", "tool"):
            data = sys.stdin.buffer.read(MAX_PACKET + 1)
            if len(data) > MAX_PACKET:
                raise ValueError()
            result = json.loads(data)
            if not isinstance(result, dict):
                raise ValueError()
            if args.operation == "tool":
                credential = json.loads(
                    (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "assignment").read_bytes()
                )
                req.update(id=credential["id"], lease=credential["lease"], call=result)
            elif set(result) - {"target", "reminder"} == {"id", "lease", "text"}:
                req.update(result)
            else:
                raise ValueError()
        assignment = exchange(args.socket, req)
        if args.operation in ("claim", "tool"):
            print(json.dumps(assignment, ensure_ascii=False))
        return 0
    except ToolError as exc:
        print(json.dumps({"error": exc.code}), file=sys.stderr)
        return 1
    except OSError, ValueError, KeyError, TypeError, RecursionError:
        print("Assignment request refused or monitor unavailable.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
