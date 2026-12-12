import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from muse_discord.work_delivery import JournaledParts, OutcomeUnknown
from muse_discord.work_packet import MAX_PACKET, assignment_response, encode
from muse_discord.work_store import LEASE_SECONDS, Refused, WorkStore


class Assignment(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = 1000
        self.path = Path(self.temp.name) / "work.sqlite"
        self.store = WorkStore(self.path, lambda: self.now)
        self.q = {"message_id": "123", "channel_id": "456", "kind": "mention", "content": "hello"}
        self.store.edit(add=[self.q])

    def test_reply_limit_counts_utf8_bytes(self):
        lease = self.store.claim(10)["lease"]
        text = "あ" * 10922 + "ab"
        for invalid in (" \t\n", text + "x"):
            with self.assertRaises(Refused):
                self.store.submit(10, "123", lease, invalid)
        self.store.submit(10, "123", lease, text)
        self.assertEqual(self.store.pending()[0]["result"], text)

    def test_concurrent_claim_expiration_and_reissue(self):
        with ThreadPoolExecutor(2) as pool:
            leases = list(pool.map(self.store.claim, [10, 10]))
        (old,) = [x for x in leases if x]
        self.assertEqual(old["expires"], self.now + LEASE_SECONDS)
        self.now = old["expires"]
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

    def test_bridge_failure_requires_current_lease_and_preserves_write_budget(self):
        old = self.store.claim(10)
        self.store.reserve_tool(10, "123", old["lease"], "discord", "write")
        with self.assertRaises(Refused):
            self.store.bridge_unavailable(11, "123", old["lease"])
        self.now = old["expires"]
        current = self.store.claim(10)
        with self.assertRaises(Refused):
            self.store.bridge_unavailable(10, "123", old["lease"])
        self.store.bridge_unavailable(10, "123", current["lease"])
        self.now += LEASE_SECONDS
        retry = self.store.claim(10)
        with self.assertRaisesRegex(Refused, "write_spent"):
            self.store.reserve_tool(10, "123", retry["lease"], "discord", "write")

    def test_oversize_context_is_reduced_before_leasing(self):
        self.store.finish("123", "done")
        self.store.edit(
            add=[
                {
                    **self.q,
                    "message_id": "124",
                    "history": ["あ" * (MAX_PACKET // 3)],
                    "burst_fragments": [{"content": "recent"}],
                }
            ]
        )
        assignment = self.store.claim(10)
        context = assignment["context"]
        self.assertLessEqual(len(encode(assignment_response(assignment))), MAX_PACKET)
        self.assertEqual(context["omitted"], ["history"])
        self.assertNotIn("history", context)
        self.assertEqual(context["content"], "hello")
        self.assertEqual(context["burst_fragments"], [{"content": "recent"}])
        self.store.submit(10, "124", assignment["lease"], "answer")

    def test_oversize_body_is_not_reissued_or_left_blocking_next_claim(self):
        self.store.finish("123", "done")
        self.store.edit(
            add=[
                {**self.q, "message_id": "124", "content": "x" * MAX_PACKET},
                {**self.q, "message_id": "125"},
            ]
        )
        lease = self.store.claim(10)
        self.assertEqual(lease["id"], "125")
        with self.store.transaction(write=False) as db:
            self.assertEqual(
                tuple(db.execute("SELECT status,digest FROM jobs WHERE id='124'").fetchone()),
                ("rejected", None),
            )
        self.store.submit(10, "125", lease["lease"], None)
        self.now += LEASE_SECONDS
        self.assertIsNone(self.store.claim(10))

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
