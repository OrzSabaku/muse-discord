"""Linux assignment IPC: one bounded packet per connection, kernel-authenticated UID."""

import json
import os
import socket
import socketserver
import stat
import struct
import subprocess
import threading
from contextlib import contextmanager, suppress

from muse_discord.work_packet import MAX_PACKET, assignment_response, encode
from muse_discord.work_store import Refused, ToolError

IO_TIMEOUT = 2
TOOL_REPLY_TIMEOUT = 85


def receive(conn):
    data, _, flags, _ = conn.recvmsg(MAX_PACKET)
    if flags & socket.MSG_TRUNC:
        raise Refused()
    return json.loads(data)


def send(conn, obj):
    data = encode(obj)
    if len(data) > MAX_PACKET or conn.send(data) != len(data):
        raise Refused()


def exchange(path, request):
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as conn:
        conn.settimeout(TOOL_REPLY_TIMEOUT if request.get("op") == "tool" else IO_TIMEOUT * 3)
        conn.connect(str(path))
        send(conn, request)
        response = receive(conn)
        if not response.get("ok"):
            if request.get("op") == "tool":
                raise ToolError(response.get("error", "refused"))
            raise Refused()
        return response.get("output") if request.get("op") == "tool" else response.get("assignment")


class WorkServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    socket_type = socket.SOCK_SEQPACKET
    daemon_threads = True

    def __init__(self, *args):
        self.slots = threading.BoundedSemaphore(8)
        super().__init__(*args)

    def process_request(self, request, client_address):
        if self.slots.acquire(blocking=False):
            super().process_request(request, client_address)
        else:
            self.shutdown_request(request)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class ToolSlots:
    """At most two helpers per instance and one per assignment; no wait queue."""

    def __init__(self):
        self.lock = threading.Lock()
        self.active = set()

    @contextmanager
    def take(self, mid):
        with self.lock:
            if mid in self.active or len(self.active) >= MAX_HELPERS:
                raise ToolError("busy")
            self.active.add(mid)
        try:
            yield
        finally:
            with self.lock:
                self.active.remove(mid)


MAX_HELPERS = 2


def _tool(store, slots, uid, req):
    from muse_discord.work_tools import run_helper

    store.leased_item(uid, req["id"], req["lease"])
    with slots.take(req["id"]):
        result = run_helper(uid, req)
        store.leased_item(uid, req["id"], req["lease"])
        return result


def _tool_response(output):
    packet = {"ok": True, "output": output}
    if len(encode(packet)) > MAX_PACKET:
        raise ToolError("result_unavailable")
    return packet


def _handler(store, worker_uid, stopping, wake, enrich_factory=None):
    slots = ToolSlots()

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            conn = self.request
            conn.settimeout(IO_TIMEOUT)
            try:
                creds = conn.getsockopt(
                    socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
                )
                _, uid, _ = struct.unpack("3i", creds)
                req = receive(conn)
                if stopping() or not isinstance(req, dict):
                    raise Refused()
                if uid == os.geteuid() and req == {"op": "claim"}:
                    enrich = enrich_factory() if enrich_factory else None
                    send(conn, assignment_response(store.claim(worker_uid, enrich)))
                elif uid != worker_uid:
                    raise Refused()
                elif req.get("op") == "bridge_unavailable" and set(req) == {"op", "id", "lease"}:
                    store.bridge_unavailable(uid, req["id"], req["lease"])
                    send(conn, {"ok": True})
                elif req.get("op") == "submit" and set(req) - {"target", "reminder"} == {
                    "op",
                    "id",
                    "lease",
                    "text",
                }:
                    store.submit(
                        uid,
                        req["id"],
                        req["lease"],
                        req["text"],
                        **{k: req[k] for k in ("target", "reminder") if k in req},
                    )
                    wake()
                    send(conn, {"ok": True})
                elif req.get("op") == "tool" and set(req) == {"op", "id", "lease", "call"}:
                    send(conn, _tool_response(_tool(store, slots, uid, req)))
                else:
                    raise Refused()
            except ToolError as exc:
                with suppress(OSError):
                    send(conn, {"ok": False, "error": exc.code})
            except ValueError, TypeError, OSError, RecursionError, subprocess.SubprocessError:
                with suppress(OSError):
                    send(conn, {"ok": False})

    return Handler


@contextmanager
def serve(path, store, worker_uid, stopping, wake, *, enrich_factory=None):  # noqa: PLR0913
    info = path.parent.stat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o022 or worker_uid in (os.geteuid(), 0):
        raise PermissionError("invalid worker UID or runtime directory permissions")
    # Caller already holds the single-instance monitor lock.
    if path.is_socket():
        path.unlink()
    handler = _handler(store, worker_uid, stopping, wake, enrich_factory)
    with WorkServer(str(path), handler) as server:
        try:
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IWGRP)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield
            finally:
                server.shutdown()
                thread.join()
        finally:
            path.unlink(missing_ok=True)
