"""Trusted-side operations for a live isolated assignment. No caller-supplied grants."""

import json
import subprocess
import sys
import tempfile
from functools import partial
from pathlib import Path

from muse_discord import muse_settings as MS
from muse_discord.discord_tools.cli import COMMANDS, CommandCLI, MessageAuthorRefused
from muse_discord.discord_tools.session import ToolSession
from muse_discord.external_apps.broker import Broker
from muse_discord.work_packet import MAX_PACKET, encode
from muse_discord.work_store import Refused, ToolError

TOOL_TIMEOUT = 75
AUTHOR_CHECKED_WRITES = {"edit", "delete-own"}


def _nonce(path, mid, *, record=False):
    entry = json.loads(Path(path).read_bytes()).get(mid)
    nonce = entry.get("nonce") if record and isinstance(entry, dict) else entry
    if not isinstance(nonce, str) or not nonce:
        raise Refused()
    return nonce


def execute(instance, store, uid, request):
    mid, lease, call = request["id"], request["lease"], request["call"]

    def source():
        return store.leased_item(uid, mid, lease)

    q = source()
    if q.get("kind") not in ("mention", "dm") or not isinstance(call, dict):
        raise Refused()
    if set(call) == {"app", "tool", "arguments"}:
        nonce = _nonce(instance.state / "owner_dm_nonces.json", mid)
        broker = Broker.isolated_reader(instance, source)
        # A rejected/exhausted read must not keep allocating pending plan rows.
        store.reserve_tool(uid, mid, lease, "app", "read")
        plan = broker.plan(mid, nonce, call["app"], call["tool"], call["arguments"])
        result = broker.execute(mid, nonce, plan["request_id"])["result"]
    elif set(call) == {"command", "args"}:
        result = _owner(instance, store, uid, request, q)
    else:
        raise ToolError("invalid_arguments")
    source()  # Never release a tool result to an expired/reassigned lease.
    return {"untrusted": True, "result": result}


def _leased_command(call):
    op, args = call["command"], call["args"]
    spec = COMMANDS.get(op) if isinstance(op, str) else None
    if not spec or spec.isolated not in ("read", "write"):
        raise Refused()
    try:
        spec.validate_leased(args)
    except ValueError, SystemExit:
        raise ToolError("invalid_arguments") from None
    return op, args, spec


def _require_owner(instance, q):
    settings = MS.load(str(instance.config))
    scope = (
        MS.Scope.dm()
        if q["kind"] == "dm"
        else MS.Scope.server(q["guild_id"], channel_id=q["channel_id"])
    )
    if (
        q.get("owner_command") is not True
        or str(q.get("author_id")) not in settings.owners
        or not settings.get("abilities.owner_commands", scope)
    ):
        raise Refused()


def _owner(instance, store, uid, request, q):
    mid, lease = request["id"], request["lease"]
    op, args, spec = _leased_command(request["call"])
    _require_owner(instance, q)
    session = ToolSession(str(instance.state))
    api = session.api

    def leased_api(method, path, data=None):
        store.leased_item(uid, mid, lease)
        return api(method, path, data)

    session.api = leased_api
    nonce = _nonce(session.owner_items_file, mid, record=True)
    session.token = session.load_token()
    lines = []
    cli = CommandCLI(session, emit=lines.append)
    reserve = partial(store.reserve_tool, uid, mid, lease, "discord")
    guard = _guard_for(cli, q, request, nonce, reserve)
    try:
        handler, _ = cli.commands[op]
        if op in AUTHOR_CHECKED_WRITES:
            handler(args, guard, before_write=partial(reserve, "write"))
        else:
            handler(args, guard)
    except MessageAuthorRefused:
        raise Refused() from None
    except Refused:
        raise
    except Exception, SystemExit:
        raise ToolError("execution_failed") from None
    text = cli.session.scrub("\n".join(lines))
    return json.loads(text) if spec.json_output else text


def _guard_for(cli, q, request, nonce, reserve):
    op, args = request["call"]["command"], request["call"]["args"]
    writes = COMMANDS[op].isolated == "write"
    try:
        authorized = cli.auth.authorize_command(op, request["id"], nonce)
        if op in ("resolve-channel", "list-threads") and (
            q["kind"] != "mention" or args[0] != q["guild_id"]
        ):
            raise Refused()
        if not writes:
            reserve("read")
        if op == "list-threads":
            authorized(args[1])
    except SystemExit:
        raise Refused() from None

    def guard(cid):
        try:
            authorized(cid)
        except SystemExit:
            raise Refused() from None
        if writes:
            # Keep the tool family and spent-slot checks before the message lookup.
            reserve("check_write" if op in AUTHOR_CHECKED_WRITES else "write")

    return guard


def run_helper(uid, req):
    path = Path(__file__).resolve().parents[2] / "bin/assignment-tool.py"
    with tempfile.TemporaryFile() as result:
        fd = result.fileno()
        try:
            child = subprocess.run(
                [sys.executable, "-I", str(path), str(fd)],
                pass_fds=(fd,),
                input=encode([uid, req]),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=TOOL_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            raise ToolError("execution_failed") from None
        result.seek(0)
        data = result.read(MAX_PACKET + 1)
    if child.returncode or len(data) > MAX_PACKET:
        raise ToolError("result_unavailable")
    try:
        packet = json.loads(data)
        if isinstance(packet, dict) and set(packet) == {"error"}:
            raise ToolError(packet["error"])
        if (
            isinstance(packet, dict)
            and set(packet) == {"result", "untrusted"}
            and packet["untrusted"] is True
        ):
            return packet
    except UnicodeError, json.JSONDecodeError:
        pass
    raise ToolError("result_unavailable")
