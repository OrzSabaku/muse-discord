"""Isolated-instance overlay: current scoped values and undo history commit together."""

import json
import sqlite3
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path

from muse_discord.settings.values import SettingsError

_active: ContextVar[tuple[Path, sqlite3.Connection] | None] = ContextVar(
    "settings_db", default=None
)


def _replace(db, doc):
    db.execute("DELETE FROM settings_values")
    db.executemany(
        "INSERT INTO settings_values VALUES (?,?)",
        ((key, json.dumps(value)) for key, value in doc["values"].items()),
    )
    db.execute("DELETE FROM settings_history")
    db.executemany(
        "INSERT INTO settings_history VALUES (?,?)",
        ((n, json.dumps(change)) for n, change in enumerate(doc["history"])),
    )


def initialize(path, legacy):
    # Never partially import a YAML overlay, even if two processes start together.
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        (version,) = db.execute("PRAGMA user_version").fetchone()
        if version == 1:
            return
        if version or db.execute("SELECT name FROM sqlite_master").fetchone():
            raise SettingsError("unrecognized settings database")
        db.execute("CREATE TABLE settings_values (key TEXT PRIMARY KEY, entry TEXT NOT NULL)")
        db.execute(
            "CREATE TABLE settings_history (position INTEGER PRIMARY KEY, entry TEXT NOT NULL)"
        )
        _replace(db, legacy())
        db.execute("PRAGMA user_version=1")


@contextmanager
def transaction(path, *, write):
    active = _active.get()
    if active and Path(path) == active[0]:
        yield active[1]
        return
    try:
        with closing(sqlite3.connect(Path(path).as_uri() + "?mode=rw", uri=True)) as db, db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            token = _active.set((Path(path), db))
            try:
                yield db
            finally:
                _active.reset(token)
    except (sqlite3.Error, ValueError) as exc:
        raise SettingsError("Cannot read or commit isolated Discord settings.") from exc


def read(path):
    with transaction(path, write=False) as db:
        return {
            "version": 1,
            "values": {
                k: json.loads(v) for k, v in db.execute("SELECT key,entry FROM settings_values")
            },
            "history": [
                json.loads(r[0])
                for r in db.execute("SELECT entry FROM settings_history ORDER BY position")
            ],
        }


def write(path, doc):
    with transaction(path, write=True) as db:
        _replace(db, doc)
