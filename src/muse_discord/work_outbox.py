"""Convert a worker's text result into a monitor-addressed reply for normal policy checks."""

import json
from collections.abc import Callable
from dataclasses import dataclass, field

from muse_discord.message_models import Settlement
from muse_discord.reply_delivery import SEND_RETRY_SECS
from muse_discord.work_store import OutcomeUnknown, Stopping, WorkStore


@dataclass
class Batch:
    state: dict
    picked: float
    index: dict
    kind: str = ""
    remaining: list = field(default_factory=list)
    rejects: list = field(default_factory=list)
    settled: list = field(default_factory=list)
    current: dict = field(default_factory=dict)


@dataclass
class WorkOutbox:
    store: WorkStore
    index: Callable
    deliver: Callable
    checkpoint: Callable
    publish: Callable
    stopping: Callable
    settle: Callable

    def waiting(self, since):
        # IPC submissions wake the monitor directly; retries run on the next normal tick.
        return False

    def pass_once(self, state):
        # Import trusted, owner-approved held replies idempotently. An approval
        # cannot resurrect a completed/unknown send after a restart.
        for item in state.get("released", []):
            with self.store.transaction() as db:
                db.execute(
                    "UPDATE jobs SET status='submitted',payload=?,result=?,kind=CASE WHEN kind IN "
                    "('reminder','watch-met') THEN 'approved-fire' ELSE 'approved' END "
                    "WHERE id=? AND status='held'",
                    (json.dumps(item), item["text"], item["item"]),
                )
        if state.pop("released", None):
            self.checkpoint(state)
        rows = self.store.pending()
        if not rows:
            return
        index = self.index(state)
        for row in rows:
            if self.stopping():
                break
            self._process(state, row, index)

    @staticmethod
    def _item(state, row):
        mid, cid = row["id"], row["channel"]
        if row["kind"] in ("approved", "approved-fire"):
            item = json.loads(row["payload"])
        else:
            item = {"item": mid, "channel_id": cid, "reply_to": mid}
            if row["result"] is None:
                item["silent"] = True
            else:
                item["text"] = row["result"]
            if schedule := json.loads(row["payload"]).get("requested_schedule"):
                item["schedule"] = schedule
            for state_key, out_key in [
                ("reply_nonces", "reply_nonce"),
                ("nl_nonces", "owner_dm_nonce"),
            ]:
                if nonce := state.get(state_key, {}).get(mid, {}).get("nonce"):
                    item[out_key] = nonce
        if row["retry"]:
            item["_retry"] = json.loads(row["retry"])
        return item

    def _process(self, state, row, index):
        mid, cid = row["id"], row["channel"]
        item = self._item(state, row)
        batch = Batch(state, self.store.clock(), index, row["kind"])
        with self.store.transaction(write=False) as db:
            unresolved = db.execute(
                "SELECT min(started) FROM parts WHERE job=? AND receipt IS NULL", (mid,)
            ).fetchone()[0]
        status, reason = "done", None
        try:
            if (
                unresolved is not None
                and not 0 <= self.store.clock() - unresolved < SEND_RETRY_SECS
            ):
                raise OutcomeUnknown()
            self.deliver(batch, item)
        except Stopping:
            return
        except OutcomeUnknown:
            status, reason = "unknown", "Discord send outcome unknown"
            # Includes burst fragments: reconciliation must not turn an unknown
            # send into a separate, newly generated reply to another fragment.
            self.settle(state, item, outcome=Settlement("skipped", reason, replied=True))
            print(f"Unconfirmed Discord send: channel={cid} item={mid}; not requeued.", flush=True)
        else:
            if batch.remaining:
                self.store.defer(mid, item["_retry"])
                return
            if batch.rejects or not batch.settled:
                status, reason = "rejected", "monitor refused reply"
            elif any(hold.get("qid") == mid for hold in state.get("holds", {}).values()):
                status = "held"
        # Save normal policy effects before discarding confirmed receipts.
        self.checkpoint(state)
        self.store.finish(mid, status, reason)
        for key in ("reply_nonces", "nl_nonces", "owner_items"):
            state.get(key, {}).pop(mid, None)
        if "_hold" in item:
            state.get("hold_released", {}).pop(item["_hold"], None)
        self.publish(state)
        self.checkpoint(state)
