"""Exercise the isolated outbox failure boundary with a persistent queue."""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from muse_discord.generated_replies import GeneratedReplies
from muse_discord.message_queue import QueueFiles
from muse_discord.owner.authorization import OwnerAuthorization
from muse_discord.owner.review import ReplyReview
from muse_discord.reply_binding import ReplyBinding, StalePrompt
from muse_discord.reply_delivery import OutboxDelivery, ReplyEffects
from muse_discord.reply_policy import ReplyPolicy
from muse_discord.rest_scheduler import run_phase
from muse_discord.watches.delivery import WatchDelivery
from muse_discord.work_delivery import JournaledParts
from muse_discord.work_outbox import WorkOutbox
from muse_discord.work_store import WorkStore


class OutboxFailures(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        store = WorkStore(Path(tmp) / "work.sqlite")
        for mid in ("11", "22"):
            store.edit(add=[{"kind": "mention", "message_id": mid, "channel_id": "33"}])
            store.submit(1, mid, store.claim(1)["lease"], "hello")
        self.outbox = WorkOutbox(store, lambda _: {}, Mock(), Mock(), Mock(), lambda: False, Mock())

    def jobs(self):
        with self.outbox.store.transaction(write=False) as db:
            rows = db.execute("SELECT status, failures, reason FROM jobs ORDER BY rowid")
            return [tuple(r) for r in rows]

    def check_failed_head(self, *, started):
        attempted = []

        def deliver(batch, item):
            attempted.append(item["item"])
            if item["item"] == "11":
                if started:
                    with self.outbox.store.transaction() as db:
                        db.execute("INSERT INTO parts VALUES('11',0,'body','nonce',1,NULL)")
                raise RuntimeError("bad item")
            batch.settled.append(item)

        self.outbox.deliver = deliver
        self.outbox.pass_once({})
        self.assertEqual(attempted, ["11", "22"])
        self.assertEqual(self.jobs()[1], ("done", 0, None))
        for _ in range(3):
            self.outbox.pass_once({})
        self.assertEqual(attempted.count("11"), 1 if started else 3)
        status, count, reason = self.jobs()[0]
        self.assertEqual((status, count), ("unknown", 1) if started else ("rejected", 3))
        self.assertIn("RuntimeError", reason)

    def test_repeated_failure_does_not_block_next_reply(self):
        self.check_failed_head(started=False)

    def test_unexpected_failure_after_send_start_is_not_retried(self):
        self.check_failed_head(started=True)

    def test_storage_error_is_reported_at_phase_boundary(self):
        self.outbox.deliver.side_effect = sqlite3.OperationalError("database or disk is full")
        with patch("builtins.print") as report:
            run_phase("Outbox", self.outbox.pass_once, {})
        report.assert_called_once_with("Outbox error: database or disk is full", flush=True)
        self.assertEqual(self.jobs(), [("submitted", 0, None)] * 2)
        self.outbox.deliver.assert_called_once()


class RealSendPathFailures(unittest.TestCase):
    """A failure inside JournaledParts.send(), driven through the real
    OutboxDelivery composition instead of a replaced deliver callable."""

    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.store = WorkStore(Path(tmp) / "work.sqlite")
        for mid in ("11", "22"):
            self.store.edit(add=[{"kind": "mention", "message_id": mid, "channel_id": "33"}])
            self.store.submit(1, mid, self.store.claim(1)["lease"], "hello")
        self.sender = Mock()
        self.sender.guard = Mock()

        def reply(cid, text, ref, delivery=None):
            if ref == "11":
                raise RuntimeError("connection lost after the post")
            return {"id": "m" + ref}

        self.sender.reply = Mock(side_effect=reply)
        binding = Mock(spec=ReplyBinding)
        binding.stale_prompt = Mock(spec=StalePrompt)
        self.policy = ReplyPolicy(
            binding=binding,
            owners=Mock(spec=OwnerAuthorization),
            review=Mock(spec=ReplyReview),
            generated=Mock(spec=GeneratedReplies),
            watches=Mock(spec=WatchDelivery),
            proactive_outbox=Mock(return_value=None),
            queue=Mock(spec=QueueFiles),
            rejected_path="rejected.json",
            max_reply_chars=2000,
        )
        self.policy.watches.bind.return_value = None
        self.policy.owners.gate.return_value = None
        self.policy.binding.problem.return_value = None
        self.policy.binding.bound_elsewhere.return_value = False
        self.policy.review.hit.return_value = False
        self.policy.generated.attachments.return_value = (None, None, [], [])

    def deliver(self, batch, item):
        effects = Mock(spec=ReplyEffects)
        effects.state = Mock()
        effects.memory = Mock()
        effects.memory.check.return_value = (None, None)
        effects.schedules = Mock()
        effects.watches = Mock()
        effects.conversation = Mock()
        effects.conversation.link_mentions.side_effect = lambda text, *_: text
        effects.typing = Mock()
        effects.parts = JournaledParts(self.store, item["item"], self.sender, lambda: False)
        effects.sender = Mock()
        effects.response = Mock()
        effects.directory = Mock()
        effects.opt_action = Mock(return_value=None)
        effects.max_reply_chars = 2000
        OutboxDelivery(batch, item, self.policy, effects, {}).process()

    def attempts_for(self, mid):
        return [c for c in self.sender.reply.call_args_list if c.args[2] == mid]

    def test_post_start_failure_ends_unknown_and_is_not_resent(self):
        outbox = WorkOutbox(
            self.store, lambda _: {}, self.deliver, Mock(), Mock(), lambda: False, Mock()
        )
        state = {"replied_to": []}
        outbox.pass_once(state)
        with self.store.transaction(write=False) as db:
            rows = {r["id"]: r["status"] for r in db.execute("SELECT id, status FROM jobs")}
        self.assertEqual(rows, {"11": "unknown", "22": "done"})
        self.assertEqual(len(self.attempts_for("11")), 1)
        outbox.pass_once(state)
        self.assertEqual(len(self.attempts_for("11")), 1)


if __name__ == "__main__":
    unittest.main()
