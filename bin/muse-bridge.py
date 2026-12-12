#!/usr/bin/env python3
"""Relay one assignment to an operator-provided Muse session over a Unix stream."""

import json
import os
import signal
import socket
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from muse_discord.work_packet import DEADLINE_SECONDS, MAX_PACKET, MAX_TURNS, encode
from muse_discord.work_socket import exchange
from muse_discord.work_store import ToolError

CONNECT_ATTEMPTS = 3


class DeadlineExpired(Exception):
    """An assignment deadline must not be retried as a socket timeout."""


def tool(call):
    credential = json.loads((Path(os.environ["CREDENTIALS_DIRECTORY"]) / "assignment").read_bytes())
    request = {"op": "tool", "id": credential["id"], "lease": credential["lease"], "call": call}
    try:
        return exchange(os.environ["MUSE_DISCORD_WORKER_SOCKET"], request)
    except ToolError as exc:
        return {"error": exc.code}


def connect(path):
    for attempt in range(CONNECT_ATTEMPTS):
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            conn.settimeout(2)
            conn.connect(path)
            conn.settimeout(None)
            return conn
        except DeadlineExpired:
            conn.close()
            raise
        except OSError:
            conn.close()
            if attempt + 1 < CONNECT_ATTEMPTS:
                time.sleep(1)
    return None


def bridge(path, context):
    conn = connect(path)
    if conn is None:
        return {"error": "bridge_unavailable"}
    # Once a request may have reached Muse, never reconnect and replay it.
    with conn, conn.makefile("rb") as reader:
        message = {"context": context}
        for turn in range(MAX_TURNS + 1):
            conn.sendall(encode(message) + b"\n")
            line = reader.readline(MAX_PACKET + 1)
            if len(line) > MAX_PACKET or not line.endswith(b"\n"):
                break
            reply = json.loads(line)
            if not isinstance(reply, dict):
                break
            if set(reply) - {"target", "reminder"} == {"text"}:
                return reply
            if set(reply) != {"tool"} or turn == MAX_TURNS:
                break
            message = {"tool_result": tool(reply["tool"])}
    return {"text": None}


def timeout(*_):
    raise DeadlineExpired()


if __name__ == "__main__":
    signal.signal(signal.SIGALRM, timeout)
    signal.alarm(DEADLINE_SECONDS)
    try:
        result = bridge(sys.argv[1], json.load(sys.stdin))
    except DeadlineExpired, OSError, ValueError, RecursionError:
        result = {"text": None}
    finally:
        signal.alarm(0)
    print(json.dumps(result, ensure_ascii=False))
