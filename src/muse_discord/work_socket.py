"""Linux assignment IPC: one bounded packet per connection, kernel-authenticated UID."""

import json
import os
import socket
import socketserver
import stat
import struct
import threading
from contextlib import contextmanager, suppress

from muse_discord.work_packet import MAX_PACKET, assignment_response, encode
from muse_discord.work_store import Refused

IO_TIMEOUT = 2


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
        conn.settimeout(IO_TIMEOUT * 3)
        conn.connect(str(path))
        send(conn, request)
        response = receive(conn)
        if not response.get("ok"):
            raise Refused()
        return response.get("assignment")


class WorkServer(socketserver.UnixStreamServer):
    socket_type = socket.SOCK_SEQPACKET


@contextmanager
def serve(path, store, worker_uid, stopping, wake):
    info = path.parent.stat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o022 or worker_uid in (os.geteuid(), 0):
        raise PermissionError("invalid worker UID or runtime directory permissions")
    # Caller already holds the single-instance monitor lock.
    if path.is_socket():
        path.unlink()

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
                    send(conn, assignment_response(store.claim(worker_uid)))
                elif (
                    uid == worker_uid
                    and set(req) == {"op", "id", "lease", "text"}
                    and req["op"] == "submit"
                ):
                    store.submit(uid, req["id"], req["lease"], req["text"])
                    wake()
                    send(conn, {"ok": True})
                else:
                    raise Refused()
            except ValueError, TypeError, OSError, RecursionError:
                with suppress(OSError):
                    send(conn, {"ok": False})

    with WorkServer(str(path), Handler) as server:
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
