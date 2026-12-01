"""Run the worker side under a different kernel UID without changing host accounts."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from muse_discord.work_socket import exchange, serve
from muse_discord.work_store import Refused, WorkStore


class Boundary(unittest.TestCase):
    def test_worker_uid(self):
        if os.geteuid() != 0:
            command = ["unshare", "--user", "--map-auto", "--map-root-user"]
            try:
                permitted = (
                    subprocess.run(
                        [*command, "setpriv", "--reuid=1", "--regid=1", "--keep-groups", "true"],
                        capture_output=True,
                    ).returncode
                    == 0
                )
            except FileNotFoundError:
                permitted = False
            if not permitted:
                self.skipTest("requires Linux user namespaces with two mapped UIDs or root")
            subprocess.run([*command, sys.executable, __file__], check=True, timeout=30)
            return
        # Both test UIDs must be able to traverse the parent (TMPDIR can be private).
        with tempfile.TemporaryDirectory(dir="/tmp") as temp:
            root = Path(temp)
            state = root / "state"
            state.mkdir(mode=0o700)
            (state / "token").write_text("dummy")
            code = root / "worker.py"
            code.write_text("# immutable code")
            code.chmod(0o644)
            root.chmod(0o755)
            store = WorkStore(state / "work.sqlite")
            store.edit(add=[{"message_id": "101", "channel_id": "201", "kind": "mention"}])
            path = root / "worker.sock"
            with (
                patch(
                    "muse_discord.work_tools.run_helper",
                    return_value={"untrusted": True, "result": "fake"},
                ) as tool,
                serve(path, store, 1, lambda: False, Event().set),
            ):
                lease = exchange(path, {"op": "claim"})
                req = dict(op="submit", id="101", lease=lease["lease"], text="hello")
                query = {k: req[k] for k in ("id", "lease")} | {
                    "op": "tool",
                    "call": {"command": "read", "args": ["201"]},
                }
                with self.assertRaises(Refused):
                    exchange(path, query)  # even a valid lease is not a worker UID
                # Fork only the client; the monitor socket and DB stay in the parent.
                pid = os.fork()
                if not pid:
                    try:
                        os.setgid(0)  # IPC group can traverse the socket dir, not private state.
                        os.setuid(1)
                        for f in [state / "token", store.path]:
                            with self.assertRaises(PermissionError):
                                f.read_bytes()
                        with self.assertRaises(PermissionError):
                            code.write_text("changed")
                        for bad in [
                            {"op": "claim"},
                            {**req, "id": "102"},
                            {**req, "channel": "202"},
                            {**query, "lease": "x" * 64},
                            {**query, "id": "102"},
                        ]:
                            with self.assertRaises(Refused):
                                exchange(path, bad)
                        self.assertEqual(exchange(path, query)["result"], "fake")
                        exchange(path, req)
                        with self.assertRaises(Refused):
                            exchange(path, query)
                        with self.assertRaises(Refused):
                            exchange(path, req)
                    except BaseException:
                        import traceback

                        traceback.print_exc()
                        os._exit(1)
                    os._exit(0)
                self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 0)
                tool.assert_called_once_with(1, query)
            self.assertEqual(store.pending()[0]["channel"], "201")


if __name__ == "__main__":
    unittest.main()
