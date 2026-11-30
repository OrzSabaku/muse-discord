#!/usr/bin/env python3
"""Trusted dispatcher: claim. Isolated worker: submit {id,lease,text} on stdin."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from muse_discord.work_socket import MAX_PACKET, exchange


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--socket", required=True)
    parser.add_argument("operation", choices=("claim", "submit"))
    args = parser.parse_args()
    try:
        req = {"op": args.operation}
        if args.operation == "submit":
            data = sys.stdin.buffer.read(MAX_PACKET + 1)
            if len(data) > MAX_PACKET:
                raise ValueError()
            result = json.loads(data)
            if not isinstance(result, dict) or set(result) != {"id", "lease", "text"}:
                raise ValueError()
            req.update(result)
        assignment = exchange(args.socket, req)
        if args.operation == "claim":
            print(json.dumps(assignment, ensure_ascii=False))
        return 0
    except OSError, ValueError, RecursionError:
        print("Assignment request refused or monitor unavailable.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
