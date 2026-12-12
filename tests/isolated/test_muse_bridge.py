import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from threading import Thread
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from muse_discord.directory.scopes import DirectoryScopes
from muse_discord.muse_context import MuseContext
from muse_discord.work_packet import MAX_PACKET
from muse_discord.work_socket import WorkServer, _handler
from muse_discord.work_store import WorkStore

ROOT = Path(__file__).resolve().parents[2]


class MuseBridge(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.settings = Mock(persona="voice.md", owners=[])
        self.settings.resolve.side_effect = lambda scope: {
            "style.notes": f"notes for {scope.guild_id}",
            "privacy.memory": self.policy,
        }
        self.policy = "everything"
        self.store = WorkStore(
            self.root / "work.sqlite",
            context_factory=lambda: MuseContext(
                self.root, self.settings, DirectoryScopes({}, {}, {})
            ),
        )
        (self.root / "voice.md").write_text("Muse")
        (self.root / "memory-public.md").write_text("public")
        (self.root / "memory-full.md").write_text("private")

    def claim(self, mid, level, *, owner_command=False):
        job = {
            "kind": "mention",
            "message_id": mid,
            "guild_id": "321",
            "channel_id": "456",
            "content": "hello",
            "owner_command": owner_command,
            "settings": {"memory": level},
        }
        self.store.edit(add=[job])
        return self.store.claim(os.geteuid())

    def test_both_snapshots_limit_memory(self):
        for i, (queued, live, expected) in enumerate(
            [
                ("everything", "everything", "private"),
                ("everything", "public-only", "public"),
                ("public-only", "everything", "public"),
                ("nothing", "everything", None),
                ("everything", "nothing", None),
            ]
        ):
            self.policy = live
            context = self.claim(str(i), queued)["context"]
            self.assertEqual(context["persona"], "Muse")
            self.assertEqual(context["style_notes"], "notes for 321")
            self.assertEqual(context.get("memory"), expected)

    def test_oversize_summaries_do_not_reject_message(self):
        (self.root / "memory-full.md").write_text("x" * MAX_PACKET)
        (self.root / "voice.md").write_text("y" * (MAX_PACKET + 1))
        context = self.claim("123", "everything")["context"]
        self.assertCountEqual(context["omitted"], ["memory", "persona"])
        self.assertEqual(context["content"], "hello")

    def test_timeout_declines_assignment(self):
        path = str(self.root / "silent.sock")
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(path)
            listener.listen()
            listener.settimeout(8)
            with subprocess.Popen(
                [sys.executable, ROOT / "bin/muse-bridge.py", path],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            ) as worker:
                worker.stdin.write(b"{}")
                worker.stdin.close()
                conn, _ = listener.accept()
                with conn:
                    worker.send_signal(signal.SIGALRM)
                    self.assertEqual(worker.wait(timeout=8), 0)
                    self.assertEqual(json.load(worker.stdout), {"text": None})

    def test_adapter_round_trip(self):
        self.check_tool_exchange(extra_line=False, expected="hello Muse")

    def test_blank_line_after_tool_request_declines_reply(self):
        self.check_tool_exchange(extra_line=True, expected=None)

    def check_tool_exchange(self, *, extra_line, expected):
        marker = "full-memory-only-72ac"
        (self.root / "memory-full.md").write_text(marker)
        self.policy = "public-only"
        assignment = self.claim("123", "everything", owner_command=True)
        (self.root / "assignment").write_text(json.dumps(assignment))
        ipc = str(self.root / "worker.sock")
        path = str(self.root / "muse.sock")
        handler = _handler(self.store, os.geteuid(), lambda: False, lambda: None)
        result = {"untrusted": True, "result": "recent messages"}
        server = self.enterContext(WorkServer(ipc, handler))
        with (
            patch("muse_discord.work_tools.run_helper", return_value=result) as helper,
            socket.socket(socket.AF_UNIX) as listener,
        ):
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(server.shutdown)
            listener.bind(path)
            listener.listen()
            listener.settimeout(8)
            with subprocess.Popen(
                [
                    sys.executable,
                    ROOT / "bin/run-assignment.py",
                    ipc,
                    sys.executable,
                    ROOT / "bin/muse-bridge.py",
                    path,
                ],
                env=dict(os.environ, CREDENTIALS_DIRECTORY=str(self.root)),
            ) as worker:
                conn, _ = listener.accept()
                conn.settimeout(8)
                with conn, conn.makefile("rb") as reader:
                    packet = json.loads(reader.readline())
                    self.assertEqual(packet, {"context": assignment["context"]})
                    self.assertEqual(packet["context"]["memory"], "public")
                    self.assertNotIn(marker, json.dumps(packet))
                    call = {"command": "get-messages", "args": ["456", "5"]}
                    ending = b"\n\n" if extra_line else b"\n"
                    conn.sendall(json.dumps({"tool": call}).encode() + ending)
                    self.assertEqual(json.loads(reader.readline()), {"tool_result": result})
                    if not extra_line:
                        conn.sendall(b'{"text":"hello Muse"}\n')
                self.assertEqual(worker.wait(timeout=8), 0)
            helper.assert_called_once()
            self.assertEqual(helper.call_args.args[1]["call"], call)
            self.assertEqual(self.store.pending()[0]["result"], expected)


if __name__ == "__main__":
    unittest.main()
