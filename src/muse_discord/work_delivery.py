"""Send an immutable text-reply plan; a crash never renews a Discord nonce window."""

import json
import secrets

from muse_discord.message_models import DeliveryOptions
from muse_discord.reply_delivery import SEND_RETRY_SECS
from muse_discord.work_store import OutcomeUnknown, Stopping


class JournaledParts:
    def __init__(self, store, job, sender, stopping):
        self.store, self.job, self.sender, self.stopping = store, job, sender, stopping

    def send(self, channel_id, parts, reply_to=None, attachments=(), delivery=None):
        if attachments:
            raise ValueError("isolated assignments only accept text")
        with self.store.transaction() as db:
            rows = db.execute(
                "SELECT * FROM parts WHERE job=? ORDER BY ordinal", (self.job,)
            ).fetchall()
            if not rows:
                for i, text in enumerate(parts):
                    body = json.dumps(
                        [
                            channel_id,
                            text,
                            reply_to if not i else None,
                            delivery.mentions if delivery else None,
                        ]
                    )
                    db.execute(
                        "INSERT INTO parts(job,ordinal,body,nonce) VALUES(?,?,?,?)",
                        (self.job, i, body, secrets.token_hex(12)),
                    )
                rows = db.execute(
                    "SELECT * FROM parts WHERE job=? ORDER BY ordinal", (self.job,)
                ).fetchall()
        plan = [json.loads(row["body"]) for row in rows]
        # A changed configuration/mention resolution must not approve one text
        # while retrying a different, previously frozen text under that approval.
        if plan != [
            [
                channel_id,
                text,
                reply_to if i == 0 else None,
                delivery.mentions if delivery else None,
            ]
            for i, text in enumerate(parts)
        ]:
            raise OutcomeUnknown()
        self.sender.guard({"content": [body[1] for body in plan]}, channel_id)
        receipts = []
        for row, (cid, text, ref, mentions) in zip(rows, plan, strict=True):
            if row["receipt"] is not None:
                receipts.append(row["receipt"])
                continue
            if self.stopping():
                raise Stopping()
            key = (self.job, row["ordinal"])
            with self.store.transaction() as db:
                now = self.store.clock()
                first = row["started"]
                if first is not None and not 0 <= now - first < SEND_RETRY_SECS:
                    raise OutcomeUnknown()
                db.execute(
                    "UPDATE parts SET started=coalesce(started,?) WHERE job=? AND ordinal=?",
                    (now, *key),
                )
            result = self.sender.reply(
                cid, text, ref, delivery=DeliveryOptions(row["nonce"], mentions)
            )
            receipt = result.get("id") if isinstance(result, dict) else None
            if not receipt:
                raise OSError("Discord returned no message ID")
            with self.store.transaction() as db:
                db.execute("UPDATE parts SET receipt=? WHERE job=? AND ordinal=?", (receipt, *key))
            receipts.append(receipt)
        return receipts
