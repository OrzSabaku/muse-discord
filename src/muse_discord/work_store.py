"""Monitor-private SQLite work queue. No transaction spans worker or Discord I/O."""

import hashlib
import json
import os
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Literal

from muse_discord.work_packet import MAX_PACKET, assignment_response, encode

LEASE_SECONDS = 600
BRIDGE_RETRY_SECONDS = 30
MAX_REPLY_BYTES = 32 * 1024
MAX_TOOL_READS = 8
TOKEN_BYTES = 32
ACTIVE = "('ready','leased','submitted')"
OPTIONAL_CONTEXT = ("memory", "persona", "style_notes", "history", "burst_fragments", "reply_to")


class Refused(ValueError):
    """A result did not match a current assignment."""


# Only fixed codes cross the worker boundary. Never echo provider errors or user arguments.
TOOL_ERRORS = frozenset(
    {
        "invalid_arguments",
        "refused",
        "read_limit",
        "write_spent",
        "busy",
        "execution_failed",
        "result_unavailable",
    }
)


class ToolError(Refused):
    def __init__(self, code):
        self.code = code if isinstance(code, str) and code in TOOL_ERRORS else "refused"
        super().__init__(self.code)


class OutcomeUnknown(Exception):
    pass


class Stopping(Exception):
    pass


def _assignment(row, token, expires, enrich):
    q = json.loads(row["payload"])
    # Only message context. Never export owner/command grants or local file paths.
    context = {
        k: q[k]
        for k in (
            "content",
            "author",
            "channel_name",
            "kind",
            "history",
            "reply_to",
            "burst_fragments",
        )
        if k in q
    }
    assignment = {"id": row["id"], "lease": token, "expires": expires, "context": context}
    if q["kind"] == "proactive":
        context["proactive"] = q["proactive"]
    elif q["kind"] in ("reminder", "watch-met"):
        context["reminder"] = q["reminder"]
    else:
        context["owner_command"] = q.get("owner_command") is True
        context["can_remind"] = (q.get("watches") or {}).get("can_set") is True
        context["channel_id"] = q["channel_id"]
        context["external_apps"] = q.get("external_apps", {"eligible": False})
    if enrich:
        for key, value in enrich(q).items():
            if value is None:
                context.setdefault("omitted", []).append(key)
            else:
                context[key] = value
    for optional in (*OPTIONAL_CONTEXT, None):
        if optional and optional not in context:
            continue
        if len(encode(assignment_response(assignment))) <= MAX_PACKET:
            return assignment
        if optional in context:
            del context[optional]
            context.setdefault("omitted", []).append(optional)
    return None


class WorkStore:
    def __init__(self, path, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        # Includes SQLite journals: the enclosing directory is monitor-only.
        info = self.path.parent.stat()
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise PermissionError("work database requires a private monitor-owned directory")
        with self.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, channel TEXT NOT NULL, payload TEXT, kind TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'ready', uid INTEGER, digest BLOB, expires REAL,
                result TEXT, retry TEXT, due REAL NOT NULL DEFAULT 0, reason TEXT)""")
            db.execute("CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, due)")
            if "failures" not in {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}:
                db.execute("ALTER TABLE jobs ADD COLUMN failures INTEGER NOT NULL DEFAULT 0")
            db.execute("""CREATE TABLE IF NOT EXISTS tool_use (
                job TEXT PRIMARY KEY REFERENCES jobs(id), family TEXT NOT NULL,
                mutated INTEGER NOT NULL, reads INTEGER NOT NULL DEFAULT 0)""")
            if "reads" not in {row["name"] for row in db.execute("PRAGMA table_info(tool_use)")}:
                db.execute("ALTER TABLE tool_use ADD COLUMN reads INTEGER NOT NULL DEFAULT 0")
            db.execute("""CREATE TABLE IF NOT EXISTS parts (
                job TEXT NOT NULL REFERENCES jobs(id), ordinal INTEGER NOT NULL,
                body TEXT NOT NULL, nonce TEXT NOT NULL, started REAL, receipt TEXT,
                PRIMARY KEY(job, ordinal))""")

    @contextmanager
    def transaction(self, *, write=True):
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def load(self):
        with self.transaction(write=False) as db:
            return [
                json.loads(r[0])
                for r in db.execute(
                    f"SELECT payload FROM jobs WHERE status IN {ACTIVE} ORDER BY rowid"
                )
            ]

    def edit(self, add=(), drop=None):
        with self.transaction() as db:
            if drop:
                ids = [
                    r[0]
                    for r in db.execute(
                        f"SELECT id,payload FROM jobs WHERE status IN {ACTIVE} "
                        "AND NOT (kind='proactive' AND status='submitted')"
                    )
                    if drop(json.loads(r[1]))
                ]
                for mid in ids:
                    self._finish(db, mid, "cancelled", None)
            count = 0
            for q in add:
                count += db.execute(
                    "INSERT INTO jobs(id,channel,payload,kind) VALUES(?,?,?,?) "
                    "ON CONFLICT(id) DO NOTHING",
                    (
                        q["message_id"],
                        "" if q["kind"] == "proactive" else q["channel_id"],
                        json.dumps(q),
                        q["kind"],
                    ),
                ).rowcount
            return count

    def claim(self, uid, enrich=None):
        # Context assembly (operator files, live settings) belongs to the
        # caller; the store only merges the prepared fields. ``enrich`` is
        # built before this call, outside the SQLite write lock.
        # Release the write lock between rejected jobs.
        while True:
            with self.transaction() as db:
                now = self.clock()
                row = db.execute(
                    """SELECT id,payload FROM jobs
                    WHERE kind IN ('mention','dm','reminder','watch-met','proactive')
                    AND ((status='ready' AND due<=?) OR (status='leased' AND expires<=?))
                    ORDER BY rowid LIMIT 1""",
                    (now, now),
                ).fetchone()
                if row is None:
                    return None
                token = secrets.token_hex(TOKEN_BYTES)
                expires = now + LEASE_SECONDS
                assignment = _assignment(row, token, expires, enrich)
                if assignment is not None:
                    db.execute(
                        "UPDATE jobs SET status='leased',uid=?,digest=?,expires=?,"
                        "due=0,reason=NULL WHERE id=?",
                        (uid, hashlib.sha256(token.encode()).digest(), expires, row["id"]),
                    )
                    return assignment
                self._finish(db, row["id"], "rejected", "assignment exceeds IPC packet limit")

    def _leased(self, db, uid, mid, lease):
        if not isinstance(mid, str) or not isinstance(lease, str) or len(lease) != 2 * TOKEN_BYTES:
            raise Refused()
        row = db.execute(
            """SELECT payload FROM jobs WHERE id=? AND status='leased'
            AND uid=? AND digest=? AND expires>?""",
            (mid, uid, hashlib.sha256(lease.encode()).digest(), self.clock()),
        ).fetchone()
        if not row:
            raise Refused()
        return json.loads(row[0])

    def leased_item(self, uid, mid, lease):
        with self.transaction(write=False) as db:
            return self._leased(db, uid, mid, lease)

    def bridge_unavailable(self, uid, mid, lease):
        with self.transaction() as db:
            self._leased(db, uid, mid, lease)
            db.execute(
                "UPDATE jobs SET status='ready',uid=NULL,digest=NULL,expires=NULL,"
                "reason='bridge unavailable',due=? WHERE id=?",
                (self.clock() + BRIDGE_RETRY_SECONDS, mid),
            )
        print(f"Muse bridge unavailable; retry in {BRIDGE_RETRY_SECONDS}s: item={mid}", flush=True)

    def reserve_tool(self, uid, mid, lease, family, use: Literal["read", "write", "check_write"]):
        # Calendar results belong only in the source DM. Never mix them with
        # a Discord tool context that could publish elsewhere, even after reissue.
        with self.transaction() as db:
            self._leased(db, uid, mid, lease)
            db.execute(
                "INSERT INTO tool_use(job,family,mutated) VALUES(?,?,0) "
                "ON CONFLICT(job) DO NOTHING",
                (mid, family),
            )
            row = db.execute("SELECT * FROM tool_use WHERE job=?", (mid,)).fetchone()
            if row["family"] != family:
                raise Refused()
            if use != "read" and row["mutated"]:
                raise ToolError("write_spent")
            if use == "read" and row["reads"] >= MAX_TOOL_READS:
                raise ToolError("read_limit")
            if use == "check_write":
                return
            db.execute(
                "UPDATE tool_use SET mutated=max(mutated,?),reads=reads+? WHERE job=?",
                (int(use == "write"), int(use == "read"), mid),
            )

    def submit(self, uid, mid, lease, text, **options):
        if set(options) - {"target", "reminder"}:
            raise Refused()
        target = options.get("target")
        if text is not None and (
            not isinstance(text, str) or not text.strip() or len(text.encode()) > MAX_REPLY_BYTES
        ):
            raise Refused()
        with self.transaction() as db:
            q = self._leased(db, uid, mid, lease)
            if q["kind"] == "proactive" and text is not None:
                if not isinstance(target, str) or not any(
                    t["channel_id"] == target and t["type"] == "channel"
                    for t in q["proactive"]["targets"]
                ):
                    raise Refused()
            elif target is not None:
                raise Refused()
            if "reminder" in options:
                _attach_reminder(q, options["reminder"], text)
                db.execute("UPDATE jobs SET payload=? WHERE id=?", (json.dumps(q), mid))
            db.execute(
                """UPDATE jobs SET status='submitted',result=?,channel=coalesce(?,channel),uid=NULL,
                digest=NULL,expires=NULL WHERE id=?""",
                (text, target, mid),
            )

    def pending(self):
        with self.transaction(write=False) as db:
            return db.execute(
                "SELECT * FROM jobs WHERE status='submitted' AND due<=? ORDER BY rowid",
                (self.clock(),),
            ).fetchall()

    def defer(self, mid, retry):
        with self.transaction() as db:
            db.execute(
                "UPDATE jobs SET retry=?,due=? WHERE id=? AND status='submitted'",
                (json.dumps(retry), retry["next"], mid),
            )

    def record_delivery_failure(self, mid, reason):
        with self.transaction() as db:
            failures = db.execute(
                "UPDATE jobs SET failures=failures+1,reason=? WHERE id=? RETURNING failures",
                (reason, mid),
            ).fetchone()[0]
            started = db.execute(
                "SELECT 1 FROM parts WHERE job=? AND started IS NOT NULL LIMIT 1", (mid,)
            ).fetchone()
            return failures, started is not None

    @staticmethod
    def _finish(db, mid, status, reason):
        # Keep only a tombstone so replaying an ingest backlog cannot reassign a terminal job.
        db.execute(
            """UPDATE jobs SET status=?,reason=?,payload=NULL,result=NULL,retry=NULL,
                   uid=NULL,digest=NULL,expires=NULL WHERE id=?""",
            (status, reason, mid),
        )
        # Retain Discord's receipts for diagnostics; completed message bodies are unnecessary.
        db.execute("UPDATE parts SET body='null' WHERE job=? AND receipt IS NOT NULL", (mid,))

    def finish(self, mid, status, reason=None):
        with self.transaction() as db:
            self._finish(db, mid, status, reason)


def _attach_reminder(q, requested, text):
    from muse_discord.watches.schema import shape_problems

    if (
        q["kind"] not in ("mention", "dm")
        or text is None
        or not isinstance(requested, dict)
        or set(requested) - {"after", "at", "note"}
        or not (q.get("watches") or {}).get("can_set")
    ):
        raise Refused()
    schedule = {"v": 1, "changes": [{"op": "add", "kind": "remind", **requested}]}
    if shape_problems({"item": q["message_id"], "schedule": schedule}):
        raise Refused()
    q["requested_schedule"] = schedule
