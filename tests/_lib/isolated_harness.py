"""Attach the production SQLite queue/outbox to an offline monitor fixture."""

from pathlib import Path

from muse_discord.work_outbox import WorkOutbox
from muse_discord.work_store import WorkStore


def isolated_queue(m, directory):
    store = m._WORK = WorkStore(Path(directory) / "work.sqlite")
    m._OUTBOX = WorkOutbox(
        store,
        m.queue_index,
        m._deliver_outbox_item,
        m._STATE_STORE.save,
        m._CAPABILITIES.publish,
        m._STOP.is_set,
        m._REPLIES.settle,
    )
    return store
