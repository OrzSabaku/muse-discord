"""Trusted-side operations for a live isolated assignment. No caller-supplied grants."""

import contextlib
import io
import json
import subprocess
import sys
from pathlib import Path

from muse_discord import muse_settings as MS
from muse_discord.discord_tools.cli import JSON_COMMANDS, CommandCLI, snowflake
from muse_discord.discord_tools.session import ToolSession
from muse_discord.external_apps.broker import Broker
from muse_discord.work_packet import MAX_PACKET, encode
from muse_discord.work_store import Refused

# Text-only operations. In particular, neither thread uploads nor media/file
# retrieval can be used to select a pathname on the monitor.
READ_COMMANDS = {
    "get-messages": (1, 3),
    "list-unread": (1, 2),
    "resolve-channel": (2, 2),
    "list-threads": (2, 2),
    "read": (1, 2),
}
WRITE_COMMANDS = {
    "send-message": (2, 2),
    "reply-message": (3, 3),
    "mark-read": (1, 2),
    "post": (2, 2),
    "thread": (3, 3),
    "edit": (3, 3),
    "react": (3, 3),
    "pin": (2, 2),
    "unpin": (2, 2),
    "delete-own": (2, 2),
}
TOOL_TIMEOUT = 75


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
        plan = broker.plan(mid, nonce, call["app"], call["tool"], call["arguments"])
        store.reserve_tool(uid, mid, lease, "app", False)
        result = broker.execute(mid, nonce, plan["request_id"])["result"]
    elif set(call) == {"command", "args"}:
        result = _owner(instance, store, uid, request, q)
    else:
        raise Refused()
    source()  # Never release a tool result to an expired/reassigned lease.
    return {"untrusted": True, "result": result}


def _owner(instance, store, uid, request, q):
    mid, lease, call = request["id"], request["lease"], request["call"]
    op, args = call["command"], call["args"]
    arity = (READ_COMMANDS | WRITE_COMMANDS).get(op)
    if (
        not arity
        or not isinstance(args, list)
        or not arity[0] <= len(args) <= arity[1]
        or not all(isinstance(arg, str) for arg in args)
    ):
        raise Refused()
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
    session = ToolSession(str(instance.state))
    api = session.api

    def leased_api(method, path, data=None):
        store.leased_item(uid, mid, lease)
        return api(method, path, data)

    session.api = leased_api
    nonce = _nonce(session.owner_items_file, mid, record=True)
    session.token = session.load_token()
    cli = CommandCLI(session)
    if op in ("resolve-channel", "list-threads"):
        if q["kind"] != "mention" or args[0] != q["guild_id"]:
            raise Refused()
        if op == "list-threads":
            cli.auth.authorize_command(op, mid, nonce)(snowflake(args[1]))
    # Runs in a dedicated subprocess: stdout capture cannot intercept monitor logs.
    output = io.StringIO()
    store.reserve_tool(uid, mid, lease, "discord", op in WRITE_COMMANDS)
    with contextlib.redirect_stdout(output):
        if cli.main(["discord-api", "--for", mid, "--nonce", nonce, op, *args]) != 0:
            raise Refused()
    text = session.scrub(output.getvalue())
    return json.loads(text) if op in JSON_COMMANDS else text


def run_helper(uid, req):
    path = Path(__file__).resolve().parents[2] / "bin/assignment-tool.py"
    result = subprocess.run(
        [sys.executable, "-I", str(path)],
        input=encode([uid, req]),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=TOOL_TIMEOUT,
    )
    if result.returncode or len(result.stdout) > MAX_PACKET:
        raise Refused()
    return json.loads(result.stdout)
