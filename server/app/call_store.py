"""Bounded SQLite state for a single Responses worker. No transcript payloads."""
from collections import OrderedDict
from contextlib import closing
import os
import re
import secrets
import sqlite3
import stat
from typing import NamedTuple


class Record(NamedTuple):
    signature: str
    batch: str
    context: str
    result: str | None = None
    followup: str | None = None


class StoreError(Exception):
    """The entire turn must fail before releasing any executable item."""


class CallStore:
    """Persist changes in one transaction, including ordering and eviction."""

    def __init__(self, path):
        self.path = path
        self.revision = None

    def _open(self):
        info = self.path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise StoreError()
        # Never silently create a replacement if the file disappears mid-turn.
        return sqlite3.connect(self.path.absolute().as_uri() + "?mode=rw", uri=True,
                               timeout=0.1, isolation_level=None)

    def load(self, limit):
        try:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                created = False
            else:
                os.close(fd)
                created = True
            with closing(self._open()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                version, = db.execute("PRAGMA user_version").fetchone()
                if created and version == 0 and not db.execute("SELECT 1 FROM sqlite_schema").fetchone():
                    db.execute("CREATE TABLE state (id INTEGER PRIMARY KEY CHECK(id=1), revision TEXT NOT NULL)")
                    db.execute("INSERT INTO state VALUES(1, ?)", (secrets.token_hex(16),))
                    db.execute("""CREATE TABLE calls (
                        position INTEGER PRIMARY KEY, call_id TEXT NOT NULL UNIQUE,
                        signature TEXT NOT NULL, batch TEXT NOT NULL, context TEXT NOT NULL,
                        result TEXT, followup TEXT
                    )""")
                    db.execute("PRAGMA user_version=1")
                elif version != 1:
                    raise StoreError()
                row = db.execute("SELECT revision FROM state WHERE id=1").fetchone()
                if not row or not re.fullmatch("[0-9a-f]{32}", row[0]):
                    raise StoreError()
                self.revision = row[0]
                calls = OrderedDict()
                for key, *values in db.execute(
                    "SELECT call_id,signature,batch,context,result,followup FROM calls ORDER BY position"
                ):
                    if (len(calls) >= limit or not re.fullmatch(r"[\w.:-]{1,256}", key)
                            or any(not re.fullmatch("[0-9a-f]{64}", v) for v in values if v is not None)
                            or None in values[:3] or (values[3] is None) != (values[4] is None)):
                        raise StoreError()
                    calls[key] = Record(*values)
                return calls
        except (OSError, sqlite3.Error, StoreError, TypeError):
            raise ValueError("Cannot load Responses journal. Check the work directory and database.") from None

    def commit(self, victims, touched):
        revision = secrets.token_hex(16)
        try:
            with closing(self._open()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                changed = db.execute("UPDATE state SET revision=? WHERE id=1 AND revision=?",
                                     (revision, self.revision))
                if changed.rowcount != 1:
                    raise StoreError()  # another worker wrote to this file
                db.executemany("DELETE FROM calls WHERE call_id=?", ((k,) for k in victims))
                # Replacement assigns a fresh position in the same LRU order as memory.
                db.executemany("""INSERT OR REPLACE INTO calls
                    (call_id,signature,batch,context,result,followup) VALUES(?,?,?,?,?,?)""",
                               ((key, *row) for key, row in touched.items()))
        except (OSError, sqlite3.Error):
            raise StoreError() from None
        self.revision = revision
