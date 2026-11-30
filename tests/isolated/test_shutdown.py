"""Real SIGTERM and abrupt process exit around an in-flight Discord call (offline)."""

import os
import signal
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from muse_discord.work_delivery import JournaledParts
from muse_discord.work_store import OutcomeUnknown, Stopping, WorkStore


def child(mode):
    from muse_discord import monitor

    # Keep the real instance layout, initialization, signal handler and socket
    # lifetime. Stub network discovery and deliver a single deterministic tick.
    with patch.object(monitor, "read_token", return_value="offline"):
        monitor.initialize()
    state = monitor.load_state()
    monitor._start_monitor = lambda: (state, None, monitor._GATEWAY.status)
    store = monitor._WORK
    store.edit(add=[{"message_id": "1", "channel_id": "2", "kind": "mention"}])
    store.clock = lambda: 1000
    sender = Mock()

    def post(*_, **kw):
        if mode == "crash":
            os._exit(27)  # remote accepted; no receipt reached the monitor
        os.kill(os.getpid(), signal.SIGTERM)
        return {"id": "confirmed"}

    sender.reply.side_effect = post

    def tick(*_):
        try:
            JournaledParts(store, "1", sender, monitor._STOP.is_set).send(
                "2", ["first", "second"], "1"
            )
        except Stopping:
            return
        raise AssertionError("sent a new part while stopping")

    monitor._run_loop = tick
    monitor.main()


class Shutdown(unittest.TestCase):
    def test_restart_uses_only_durable_receipts(self):
        for mode in ["term", "crash"]:
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as d:
                state = Path(d)
                config = state / "config.yaml"
                config.write_text('owners: ["123"]\n')
                with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify:
                    notify.bind(str(state / "notify"))
                    notify.settimeout(1)
                    env = dict(
                        os.environ,
                        MUSE_DISCORD_INSTANCE="test",
                        MUSE_DISCORD_STATE_DIR=d,
                        MUSE_DISCORD_CONFIG=str(config),
                        MUSE_DISCORD_RUNTIME_DIR=d,
                        MUSE_DISCORD_WORKER_UID=str(os.getuid() + 1),
                        NOTIFY_SOCKET=str(state / "notify"),
                    )
                    result = subprocess.run(
                        [sys.executable, __file__, mode], env=env, timeout=10, capture_output=True
                    )
                    self.assertEqual(result.returncode, 0 if mode == "term" else 27, result.stderr)
                    self.assertEqual(notify.recv(128), b"READY=1")
                    if mode == "term":
                        self.assertEqual(notify.recv(128), b"STOPPING=1")
                store = WorkStore(state / "work.sqlite", lambda: 2000)
                sender = Mock()
                sender.reply.return_value = {"id": "recovered"}
                delivery = JournaledParts(store, "1", sender, lambda: False)
                if mode == "term":
                    delivery.send("2", ["first", "second"], "1")
                    self.assertEqual(sender.reply.call_args.args[1], "second")
                    self.assertEqual(sender.reply.call_count, 1)
                else:
                    with self.assertRaises(OutcomeUnknown):
                        delivery.send("2", ["first", "second"], "1")
                    sender.reply.assert_not_called()


if __name__ == "__main__":
    if sys.argv[1:] in (["term"], ["crash"]):
        child(sys.argv[1])
    else:
        unittest.main()
