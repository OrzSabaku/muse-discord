"""Submit a worker result to the real policy/delivery pipeline with fake Discord I/O."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_lib"))
from monitor_harness import load_monitor, sf

from muse_discord.work_outbox import WorkOutbox
from muse_discord.work_store import WorkStore


class Pipeline(unittest.TestCase):
    def test_missing_fire_does_not_fall_back_to_a_normal_reply(self):
        from isolated_harness import isolated_queue

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ):
            m = load_monitor(tmp)
            store = isolated_queue(m, tmp)
            mid, cid = sf(), sf()
            state = m.load_state()
            state.setdefault("reply_nonces", {})[mid] = {"nonce": "valid-but-not-a-fire"}
            store.edit(
                add=[
                    {
                        "kind": "reminder",
                        "channel_id": cid,
                        "message_id": mid,
                        "reminder": {"items": []},
                    }
                ]
            )
            assignment = store.claim(1)
            store.submit(1, mid, assignment["lease"], "stale notice")
            m._send_outbox(state)
            self.assertFalse(m.api.posts)
            with store.transaction(write=False) as db:
                self.assertEqual(
                    db.execute("SELECT status FROM jobs WHERE id=?", (mid,)).fetchone()[0],
                    "rejected",
                )

    def test_delivery_and_expired_unknown_are_not_reassigned(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ):
            m = load_monitor(tmp)
            now = [100.0]
            store = m._WORK = WorkStore(Path(tmp) / "work.sqlite", lambda: now[0])
            m._OUTBOX = WorkOutbox(
                store,
                m.queue_index,
                m._deliver_outbox_item,
                m._STATE_STORE.save,
                m._CAPABILITIES.publish,
                lambda: False,
                m._REPLIES.settle,
            )
            state = m.load_state()
            cid = sf()
            m._DIRECTORY.channels[cid] = {"id": cid, "guild_id": "100"}
            for fails in [False, True]:
                mid = sf()
                store.edit(add=[{"kind": "mention", "channel_id": cid, "message_id": mid}])
                state.setdefault("reply_nonces", {})[mid] = {"nonce": "private-binding"}
                assignment = store.claim(1)
                store.submit(1, mid, assignment["lease"], "hello")
                if fails:
                    m.api.errors["/channels/"] = TimeoutError()
                m._send_outbox(state)
                if fails:
                    # Simulate downtime longer than the send nonce window.
                    now[0] += 200
                    with store.transaction() as db:
                        db.execute("UPDATE jobs SET due=0 WHERE id=?", (mid,))
                    m._send_outbox(state)
                with store.transaction(write=False) as db:
                    status = db.execute("SELECT status FROM jobs WHERE id=?", (mid,)).fetchone()[0]
                self.assertEqual(status, "unknown" if fails else "done")
                self.assertIsNone(store.claim(1))
            sends = [(path, body) for path, body in m.api.posts if path.endswith("/messages")]
            self.assertEqual(len(sends), 2)
            self.assertTrue(all(path == f"/channels/{cid}/messages" for path, _ in sends))
            self.assertTrue(all(body["enforce_nonce"] for _, body in sends))


if __name__ == "__main__":
    unittest.main()
