"""Private, ephemeral turn files between the worker's bridge and a Muse hook."""

import argparse
import asyncio
import json
import os
import pwd
import re
import socket
import struct
import sys
import tempfile
from contextlib import suppress
from pathlib import Path

from muse_discord.work_packet import (
    DEADLINE_SECONDS,
    MAX_PACKET,
    MAX_TURNS,
    encode,
    valid_reply_text,
)


class InvalidReplyText(ValueError):
    """The agent can correct the text before publishing this turn."""


def _check_directory(path, forbidden):
    info = path.lstat()
    if (
        path.is_symlink()
        or not path.is_dir()
        or info.st_uid != os.geteuid()
        or info.st_mode & forbidden
    ):
        raise PermissionError("unsafe relay directory")


def claim(turns):
    """Only one polling hook may wake for a given turn."""
    for pending in sorted(turns.glob("turn-*/pending")):
        try:
            pending.rename(pending.with_name("claimed"))
        except FileNotFoundError:
            continue
        return pending.parent.name
    return None


def respond(folder, data):
    if len(data) > MAX_PACKET or not (folder / "opened").is_file():
        raise ValueError()
    reply = json.loads(data)
    if not isinstance(reply, dict):
        raise ValueError()
    if set(reply) - {"target", "reminder"} == {"text"}:
        if not valid_reply_text(reply["text"]):
            raise InvalidReplyText()
    elif set(reply) != {"tool"} or not isinstance(reply["tool"], dict):
        raise ValueError()
    line = encode(reply) + b"\n"
    if len(line) > MAX_PACKET:
        raise ValueError()
    # A late or duplicate answer must never replace an already published answer.
    with tempfile.NamedTemporaryFile(dir=folder, delete_on_close=False) as tmp:
        tmp.write(line)
        tmp.close()
        os.link(tmp.name, folder / "response")


async def _turn(turns, transcript, reader):
    with tempfile.TemporaryDirectory(dir=turns, prefix="turn-") as tmp:
        folder = Path(tmp)
        draft = folder / "draft"
        draft.write_bytes(encode(transcript))
        draft.rename(folder / "pending")
        while True:
            try:
                with (folder / "response").open("rb") as stream:
                    line = stream.read(MAX_PACKET + 1)
                if len(line) > MAX_PACKET:
                    raise ValueError()
                return line
            except FileNotFoundError:
                pass
            # While awaiting a reply, EOF means the worker has gone away.
            # Pipelining additional requests is not part of this protocol.
            with suppress(TimeoutError):
                await asyncio.wait_for(reader.read(1), timeout=0.2)
                raise ConnectionAbortedError()


async def _session(turns, reader, writer):
    history = []
    transcript = {}
    for index in range(MAX_TURNS + 1):
        line = await reader.readline()
        if not line.endswith(b"\n") or len(line) > MAX_PACKET:
            return
        packet = json.loads(line)
        key = "tool_result" if index else "context"
        if not isinstance(packet, dict) or set(packet) != {key}:
            return
        if index:
            history[-1].update(packet)
        else:
            context = packet[key]
            if not isinstance(context, dict) or not context.get("memory_instruction"):
                return
            transcript.update(packet)
            transcript["tool_exchanges"] = history
        response = await _turn(turns, transcript, reader)
        reply = json.loads(response)
        writer.write(response)
        await writer.drain()
        if "tool" not in reply:
            return
        history.append(reply)


async def handle(turns, worker_uid, reader, writer):
    try:
        peer = writer.get_extra_info("socket")
        creds = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        if struct.unpack("3i", creds)[1] != worker_uid:
            return
        async with asyncio.timeout(DEADLINE_SECONDS):
            await _session(turns, reader, writer)
    except OSError, ValueError, RecursionError:
        print("Muse relay session interrupted.", file=sys.stderr, flush=True)
    finally:
        writer.close()


async def serve(runtime, worker_uid):
    if worker_uid in (0, os.geteuid()):
        raise PermissionError("relay and worker require distinct users")
    turns = runtime / "turns"
    turns.mkdir(mode=0o700, exist_ok=True)
    _check_directory(turns, 0o077)
    path = runtime / "session.sock"
    # The instance timer dispatches one worker at a time. Bound the number
    # of sessions even if that worker opens multiple connections.
    slots = asyncio.Semaphore(2)

    async def accept(reader, writer):
        if slots.locked():
            writer.close()
            return
        async with slots:
            await handle(turns, worker_uid, reader, writer)

    async with await asyncio.start_unix_server(accept, path, limit=MAX_PACKET) as server:
        path.chmod(0o660)
        await server.serve_forever()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("runtime", type=Path)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("serve").add_argument("worker")
    commands.add_parser("claim").add_argument("--raw", action="store_true")
    for action in ("show", "reply", "release"):
        commands.add_parser(action).add_argument("turn")
    args = parser.parse_args()
    turns = args.runtime / "turns"
    try:
        _check_directory(args.runtime, 0o022)
        if args.action == "serve":
            asyncio.run(serve(args.runtime, pwd.getpwnam(args.worker).pw_uid))
            return 0
        _check_directory(turns, 0o077)
        if args.action == "claim":
            if turn := claim(turns):
                print(turn if args.raw else json.dumps({"turn": turn}))
            return 0
        if not re.fullmatch(r"turn-[a-zA-Z0-9_-]+", args.turn):
            raise ValueError()
        folder = turns / args.turn
        _check_directory(folder, 0o077)
        if args.action == "release":
            (folder / "claimed").rename(folder / "pending")
        elif args.action == "show":
            # Reading and releasing compete for the same file. Once opened,
            # a turn can be read again but cannot be requeued.
            with suppress(FileNotFoundError):
                (folder / "claimed").rename(folder / "opened")
            sys.stdout.buffer.write((folder / "opened").read_bytes() + b"\n")
        else:
            respond(folder, sys.stdin.buffer.read(MAX_PACKET + 1))
        return 0
    except InvalidReplyText:
        print(
            "Invalid reply text: use nonblank text up to 32 KiB (UTF-8) or null.", file=sys.stderr
        )
        return 3
    except OSError, ValueError, RecursionError, KeyError:
        print("Relay unavailable, invalid response or expired turn.", file=sys.stderr)
        return 1
