import json
import os
import runpy
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Thread
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from muse_discord.directory.scopes import DirectoryScopes
from muse_discord.directory.state import DirectoryState
from muse_discord.muse_context import MuseContext
from muse_discord.work_packet import MAX_PACKET
from muse_discord.work_socket import WorkServer, _handler
from muse_discord.work_store import BRIDGE_RETRY_SECONDS, Refused, WorkStore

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
        self.store = WorkStore(self.root / "work.sqlite")
        (self.root / "voice.md").write_text("Muse")
        (self.root / "memory-public.md").write_text("public")
        (self.root / "memory-full.md").write_text("private")

    def enrich(self):
        return MuseContext(self.root, self.settings, DirectoryScopes({}, {}, {}))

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
        return self.store.claim(os.geteuid(), self.enrich())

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
            if expected is None:
                self.assertIn("Do not use", context["memory_instruction"])
            elif expected == "private":
                self.assertIn("may use", context["memory_instruction"])

    def test_thread_scope_waits_for_directory_refresh(self):
        cleared, resume, reading = Event(), Event(), Event()

        class PausedChannels(dict):
            def clear(self):
                super().clear()
                cleared.set()
                if not resume.wait(5):
                    raise TimeoutError()

        channels = {"456": {"thread": True, "parent_id": "123"}}
        directory = DirectoryState(channels=PausedChannels(channels))
        enrich = MuseContext(self.root, self.settings, directory.scopes)
        self.settings.resolve.side_effect = lambda scope: {
            "style.notes": scope.channel_id,
            "privacy.memory": "nothing" if scope.channel_id == "123" else "everything",
        }

        def resolve():
            reading.set()
            return enrich(
                {"kind": "mention", "channel_id": "456", "settings": {"memory": "everything"}}
            )

        with ThreadPoolExecutor(2) as pool:
            refresh = pool.submit(directory.adopt, channels, {})
            try:
                self.assertTrue(cleared.wait(2))
                pending = pool.submit(resolve)
                self.assertTrue(reading.wait(2))
                with self.assertRaises(TimeoutError):
                    pending.result(timeout=0.1)
            finally:
                resume.set()
            refresh.result()
            context = pending.result()
        self.assertEqual(context["style_notes"], "123")
        self.assertEqual(context["memory_policy"], "nothing")
        self.assertNotIn("memory", context)

    def test_public_summary_updates_and_never_falls_back_to_full_memory(self):
        public = self.root / "memory-public.md"
        self.policy = "public-only"
        for i, content in enumerate((None, b"approved", b"\xff", b"x" * MAX_PACKET)):
            if content is None:
                public.unlink()
            else:
                public.write_bytes(content)
            context = self.claim(str(i), "everything")["context"]
            self.assertEqual(context["memory_policy"], "public-only")
            self.assertEqual(context.get("memory"), "approved" if content == b"approved" else None)
            self.assertIn("If absent, use no personal memory", context["memory_instruction"])

    def test_everything_does_not_require_a_copy_of_muse_memory(self):
        (self.root / "memory-full.md").unlink()
        context = self.claim("123", "everything")["context"]
        self.assertEqual(context["memory_policy"], "everything")
        self.assertNotIn("memory", context)

    def test_missing_scope_and_multiple_targets_default_to_no_memory(self):
        for job in ({"kind": "mention", "channel_id": "456"}, {"kind": "proactive"}):
            fields = self.enrich()(job)
            self.assertEqual(fields["memory_policy"], "nothing")
            self.assertIn("Do not use", fields["memory_instruction"])
            self.assertNotIn("memory", fields)

    def test_oversize_summaries_do_not_reject_message(self):
        (self.root / "memory-full.md").write_text("x" * MAX_PACKET)
        (self.root / "voice.md").write_text("y" * (MAX_PACKET + 1))
        context = self.claim("123", "everything")["context"]
        self.assertCountEqual(context["omitted"], ["memory", "persona"])
        self.assertEqual(context["content"], "hello")
        self.assertIn("memory_instruction", context)

    def test_connect_recovers_before_sending_context(self):
        connect = runpy.run_path(str(ROOT / "bin/muse-bridge.py"))["connect"]
        first, second = Mock(), Mock()
        first.connect.side_effect = ConnectionRefusedError()
        with patch("socket.socket", side_effect=[first, second]), patch("time.sleep"):
            self.assertIs(connect("muse.sock"), second)
        first.close.assert_called_once()
        first.sendall.assert_not_called()
        second.connect.assert_called_once_with("muse.sock")

    def test_assignment_deadline_during_connect_is_not_retried(self):
        bridge = runpy.run_path(str(ROOT / "bin/muse-bridge.py"))
        with patch("socket.socket") as factory:
            factory.return_value.connect.side_effect = bridge["timeout"]
            with self.assertRaises(bridge["DeadlineExpired"]):
                bridge["connect"]("muse.sock")
            factory.assert_called_once()

    def start_worker(self, assignment, path):
        (self.root / "assignment").write_text(json.dumps(assignment))
        ipc = str(self.root / "worker.sock")
        handler = _handler(self.store, os.geteuid(), lambda: False, lambda: None)
        server = self.enterContext(WorkServer(ipc, handler))
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return subprocess.Popen(
            [
                sys.executable,
                ROOT / "bin/run-assignment.py",
                ipc,
                sys.executable,
                ROOT / "bin/muse-bridge.py",
                path,
            ],
            env=dict(os.environ, CREDENTIALS_DIRECTORY=str(self.root)),
        )

    def test_unavailable_bridge_defers_without_silent_submission(self):
        now = time.time()
        self.store.clock = lambda: now
        assignment = self.claim("123", "nothing")
        with self.start_worker(assignment, str(self.root / "missing.sock")) as worker:
            self.assertEqual(worker.wait(timeout=10), 0)
        self.assertFalse(self.store.pending())
        with self.assertRaises(Refused):
            self.store.submit(os.geteuid(), "123", assignment["lease"], "stale")
        self.assertEqual(self.claim("124", "nothing")["id"], "124")
        now += BRIDGE_RETRY_SECONDS - 1
        self.assertIsNone(self.store.claim(os.geteuid()))
        now += 1
        retry = self.store.claim(os.geteuid(), self.enrich())
        self.assertEqual(retry["id"], "123")
        self.assertNotEqual(retry["lease"], assignment["lease"])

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
                conn.settimeout(8)
                with conn, conn.makefile("rb") as reader:
                    self.assertEqual(json.loads(reader.readline()), {"context": {}})
                    worker.send_signal(signal.SIGALRM)
                    try:
                        self.assertEqual(worker.wait(timeout=8), 0)
                    finally:
                        if worker.poll() is None:
                            worker.kill()
                    self.assertEqual(json.load(worker.stdout), {"text": None})

    def test_adapter_round_trip(self):
        self.check_tool_exchange(expected="hello Muse")

    def test_blank_line_after_tool_request_declines_reply(self):
        self.check_tool_exchange(extra_line=True, expected=None)

    def test_disconnect_after_tool_does_not_replay(self):
        self.check_tool_exchange(expected=None)

    def check_tool_exchange(self, *, expected, extra_line=False):
        marker = "full-memory-only-72ac"
        (self.root / "memory-full.md").write_text(marker)
        self.policy = "public-only"
        assignment = self.claim("123", "everything", owner_command=True)
        path = str(self.root / "muse.sock")
        result = {"untrusted": True, "result": "recent messages"}
        with (
            patch("muse_discord.work_tools.run_helper", return_value=result) as helper,
            socket.socket(socket.AF_UNIX) as listener,
        ):
            listener.bind(path)
            listener.listen()
            listener.settimeout(8)
            with self.start_worker(assignment, path) as worker:
                conn, _ = listener.accept()
                conn.settimeout(8)
                with conn, conn.makefile("rb") as reader:
                    packet = json.loads(reader.readline())
                    self.assertEqual(packet, {"context": assignment["context"]})
                    self.assertEqual(packet["context"]["memory"], "public")
                    instruction = packet["context"]["memory_instruction"]
                    self.assertIn("only the public summary", instruction)
                    self.assertNotIn(marker, json.dumps(packet))
                    call = {"command": "get-messages", "args": ["456", "5"]}
                    ending = b"\n\n" if extra_line else b"\n"
                    conn.sendall(json.dumps({"tool": call}).encode() + ending)
                    self.assertEqual(json.loads(reader.readline()), {"tool_result": result})
                    if expected is not None:
                        conn.sendall(b'{"text":"hello Muse"}\n')
                    elif extra_line:
                        self.assertEqual(reader.read(1), b"")
                    else:
                        conn.shutdown(socket.SHUT_RDWR)
                self.assertEqual(worker.wait(timeout=8), 0)
            helper.assert_called_once()
            self.assertEqual(helper.call_args.args[1]["call"], call)
            self.assertEqual(self.store.pending()[0]["result"], expected)


if __name__ == "__main__":
    unittest.main()
