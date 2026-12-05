"""Exercise the isolated outbox failure boundary with a persistent queue."""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from muse_discord.rest_scheduler import run_phase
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


if __name__ == "__main__":
    unittest.main()
