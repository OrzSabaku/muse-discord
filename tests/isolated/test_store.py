import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from muse_discord.work_delivery import JournaledParts, OutcomeUnknown
from muse_discord.work_store import Refused, WorkStore


class Assignment(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = 1000
        self.path = Path(self.temp.name) / "work.sqlite"
        self.store = WorkStore(self.path, lambda: self.now)
        self.q = {"message_id": "123", "channel_id": "456", "kind": "mention", "content": "hello"}
        self.store.edit(add=[self.q])

    def test_concurrent_claim_expiration_and_reissue(self):
        with ThreadPoolExecutor(2) as pool:
            leases = list(pool.map(self.store.claim, [10, 10]))
        (old,) = [x for x in leases if x]
        self.now += 600
        with self.assertRaises(Refused):
            self.store.submit(10, "123", old["lease"], "late")
        new = self.store.claim(11)
        for uid, mid, token in [
            (10, "123", old["lease"]),
            (10, "123", new["lease"]),
            (11, "124", new["lease"]),
        ]:
            with self.assertRaises(Refused):
                self.store.submit(uid, mid, token, "wrong")
        self.store.submit(11, "123", new["lease"], None)
        self.assertIsNone(WorkStore(self.path).claim(10))
        self.store.finish("123", "done")
        self.assertEqual(self.store.edit(add=[self.q]), 0)

    def test_restart_skips_confirmed_part_and_preserves_original_nonce_and_deadline(self):
        sender = Mock()
        sender.reply.side_effect = [{"id": "first"}, TimeoutError(), TimeoutError()]

        def send():
            JournaledParts(
                WorkStore(self.path, lambda: self.now), "123", sender, lambda: False
            ).send("456", ["one", "two"], "123")

        with self.assertRaises(TimeoutError):
            send()
        self.now += 75
        with self.assertRaises(TimeoutError):
            send()
        calls = sender.reply.call_args_list
        self.assertEqual(calls[1], calls[2])
        self.now += 15
        with self.assertRaises(OutcomeUnknown):
            send()
        self.assertEqual(sender.reply.call_count, 3)


if __name__ == "__main__":
    unittest.main()
