"""SQLite journal for one Responses worker. Keep only the hot set in memory."""
from collections import OrderedDict, defaultdict
from contextlib import closing
import hashlib
from itertools import groupby
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import time
from typing import NamedTuple


class Record(NamedTuple):
    signature: str
    batch: str
    context: str
    result: str | None = None
    followup: str | None = None


class StoreError(Exception):
    """The entire turn must fail before releasing any executable item."""


def digest(*values):
    data = json.dumps(values, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def release_id():
    """Detect an application upgrade even when no git checkout is installed."""
    root = Path(__file__).resolve().parents[1]
    files = [*(root / "app").rglob("*.py"), root / "run.py", root / "requirements.txt"]
    return digest([(p.relative_to(root).as_posix(), hashlib.sha256(p.read_bytes()).hexdigest())
                   for p in sorted(files) if p.is_file()])


_COLUMNS = "call_id,signature,batch,context,result,followup"
_HASH = re.compile("[0-9a-f]{64}")
_SNAPSHOT = re.compile(r"before-[0-9]{20}-[0-9a-f]{16}\.sqlite3")
_STORAGE_ERRORS = (OSError, sqlite3.Error, TypeError, UnicodeError, OverflowError)


def checked(key, values, *, archived=False):
    if (not re.fullmatch(r"[\w.:-]{1,256}", key)
            or any(not _HASH.fullmatch(v) for v in values if v is not None)
            or None in values[:3] or (values[3] is None) != (values[4] is None)
            or (archived and values[3] is None)):
        raise StoreError()
    return Record(*values)


def check_group(batch, rows):
    if (batch != digest(sorted(key for key, _ in rows))
            or len({record.followup for _, record in rows}) != 1):
        raise StoreError()


def integrity(db):
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise StoreError()


def snapshot(db_path, revision):
    """Called under BEGIN IMMEDIATE. Use a second reader for SQLite's backup API."""
    folder = db_path.parent / "journal-backups"
    folder.mkdir(mode=0o700, exist_ok=True)
    if not stat.S_ISDIR(folder.lstat().st_mode):
        raise StoreError()
    # A supervisor can restart a failed migration repeatedly. Reuse an
    # integrity-checked copy of that exact source revision instead of filling
    # the disk and pushing older good snapshots out of the rotation.
    for existing in folder.glob(f"before-*-{revision[:16]}.sqlite3"):
        if not _SNAPSHOT.fullmatch(existing.name) or not stat.S_ISREG(existing.lstat().st_mode):
            continue
        try:
            with closing(sqlite3.connect(existing.absolute().as_uri() + "?mode=ro", uri=True)) as copy:
                integrity(copy)
                if copy.execute("SELECT revision FROM state WHERE id=1").fetchone() == (revision,):
                    return
        except (sqlite3.Error, StoreError):
            continue
    # Keep a monotonic ordering even if the host clock moves backwards.
    last = max((int(p.name.split("-")[1]) for p in folder.iterdir()
                if _SNAPSHOT.fullmatch(p.name)), default=0)
    order = max(time.time_ns(), last + 1)
    name = f"before-{order:020d}-{revision[:16]}.sqlite3"
    if not _SNAPSHOT.fullmatch(name):
        raise StoreError()
    target = folder / f".{name}.{secrets.token_hex(8)}.partial"
    os.close(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    try:
        with closing(sqlite3.connect(db_path.absolute().as_uri() + "?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(target)) as dst:
                src.backup(dst)
                integrity(dst)
        # A partial backup is never eligible for rotation, including after a crash.
        os.replace(target, folder / name)
    except BaseException:
        target.unlink(missing_ok=True)
        raise


def trim_backups(folder):
    # Only private snapshots with this exact naming scheme. A failed cleanup
    # must not undo an already committed upgrade or invalidate a good journal.
    try:
        if not stat.S_ISDIR(folder.lstat().st_mode):
            return
        files = sorted(p for p in folder.iterdir()
                       if _SNAPSHOT.fullmatch(p.name) and stat.S_ISREG(p.lstat().st_mode))
        for path in files[:-3]:
            path.unlink()
    except OSError:
        pass


class CallStore:
    """Archive whole completed batches in the same transaction as hot-set changes."""

    def __init__(self, path, archive_days=365, require_journal=False):
        self.path = path
        self.ttl = archive_days * 86400
        self.required = require_journal
        self.revision = None

    def _open(self):
        info = self.path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise StoreError()
        return sqlite3.connect(self.path.absolute().as_uri() + "?mode=rw", uri=True,
                               timeout=0.1, isolation_level=None)

    def load(self, limit):
        created_info = None
        step = "Проверьте доступ к файлам версии шлюза."
        try:
            release = release_id()
            step = "Проверьте рабочую папку. Для продолжения нужен прежний файл calls.sqlite3."
            created = False
            if not self.required:
                try:
                    fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                except FileExistsError:
                    pass
                else:
                    try:
                        created_info = os.fstat(fd)
                    finally:
                        os.close(fd)
                    created = True
            with closing(self._open()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                step = "Проверьте целостность базы, её версию и последнюю резервную копию."
                integrity(db)
                version, = db.execute("PRAGMA user_version").fetchone()
                if created and version == 0 and not db.execute("SELECT 1 FROM sqlite_schema").fetchone():
                    db.execute("CREATE TABLE state (id INTEGER PRIMARY KEY CHECK(id=1), revision TEXT NOT NULL)")
                    db.execute("INSERT INTO state VALUES(1, ?)", (secrets.token_hex(16),))
                    db.execute("""CREATE TABLE calls (
                        position INTEGER PRIMARY KEY, call_id TEXT NOT NULL UNIQUE,
                        signature TEXT NOT NULL, batch TEXT NOT NULL, context TEXT NOT NULL,
                        result TEXT, followup TEXT
                    )""")
                elif version not in (1, 2):
                    raise StoreError()
                row = db.execute("SELECT revision FROM state WHERE id=1").fetchone()
                if not row or not re.fullmatch("[0-9a-f]{32}", row[0]):
                    raise StoreError()
                self.revision = row[0]
                calls = OrderedDict()
                groups = defaultdict(list)
                for key, *values in db.execute(f"SELECT {_COLUMNS} FROM calls ORDER BY position"):
                    if len(calls) >= limit or key in calls:
                        raise StoreError()
                    record = calls[key] = checked(key, values)
                    groups[record.batch].append((key, record))
                for batch, rows in groups.items():
                    check_group(batch, rows)
                saved = None
                if version == 2:
                    self._check_archive(db, calls)
                    saved, = db.execute("SELECT release FROM state WHERE id=1").fetchone()
                    if not _HASH.fullmatch(saved):
                        raise StoreError()
                upgrading = version != 2 or saved != release
                if upgrading and not created:
                    step = "Не удалось создать или проверить резервную копию. Проверьте права и место на диске."
                    snapshot(self.path, self.revision)
                step = "Не удалось обновить журнал. Проверьте место на диске, права и целостность базы."
                if version < 2:
                    db.execute("ALTER TABLE state ADD COLUMN release TEXT")
                    db.execute("""CREATE TABLE archive (
                        call_id TEXT PRIMARY KEY NOT NULL, signature TEXT NOT NULL, batch TEXT NOT NULL,
                        context TEXT NOT NULL, result TEXT NOT NULL, followup TEXT NOT NULL,
                        saved INTEGER NOT NULL
                    )""")
                    db.execute("CREATE INDEX archive_saved ON archive(saved)")
                    db.execute("CREATE INDEX archive_batch ON archive(batch)")
                    db.execute("PRAGMA user_version=2")
                expired = db.execute("DELETE FROM archive WHERE saved<=?", (int(time.time()) - self.ttl,))
                if upgrading or expired.rowcount:
                    self.revision = secrets.token_hex(16)
                    db.execute("UPDATE state SET revision=?,release=? WHERE id=1", (self.revision, release))
                integrity(db)
            if upgrading and not created:
                trim_backups(self.path.parent / "journal-backups")
            return calls
        except (*_STORAGE_ERRORS, StoreError, ValueError):
            if created_info is not None:
                try:
                    info = self.path.lstat()
                    if info.st_size == 0 and os.path.samestat(created_info, info):
                        self.path.unlink()
                except OSError:
                    pass
            raise ValueError(f"Cannot load Responses journal. {step}") from None

    @staticmethod
    def _check_archive(db, calls):
        rows = db.execute(f"SELECT {_COLUMNS},saved FROM archive ORDER BY batch")
        for batch, group in groupby(rows, key=lambda row: row[2]):
            members, times = [], set()
            for key, *values, stamp in group:
                if key in calls or type(stamp) is not int or stamp < 0:
                    raise StoreError()
                members.append((key, checked(key, values, archived=True)))
                times.add(stamp)
            check_group(batch, members)
            if len(times) != 1:
                raise StoreError()

    def lookup(self, ids, pinned=()):
        """Read only the historical IDs requested. A failed read is never a cache miss."""
        if not ids:
            return {}
        try:
            cutoff = int(time.time()) - self.ttl
            result = {}
            with closing(self._open()) as db, db:
                db.execute("BEGIN")
                if db.execute("SELECT revision FROM state WHERE id=1").fetchone() != (self.revision,):
                    raise StoreError()
                for start in range(0, len(ids), 400):
                    chunk = ids[start:start + 400]
                    params = ",".join("?" for _ in chunk)
                    query = f"SELECT {_COLUMNS},saved FROM archive WHERE call_id IN ({params})"
                    for key, *values, stamp in db.execute(query, chunk):
                        if stamp > cutoff or key in pinned:
                            result[key] = checked(key, values, archived=True)
            return result
        except _STORAGE_ERRORS:
            raise StoreError() from None

    def commit(self, victims, touched, archived, pinned):
        revision = secrets.token_hex(16)
        try:
            with closing(self._open()) as db, db:
                db.execute("PRAGMA temp_store=MEMORY")
                db.execute("BEGIN IMMEDIATE")
                changed = db.execute("UPDATE state SET revision=? WHERE id=1 AND revision=?",
                                     (revision, self.revision))
                if changed.rowcount != 1:
                    raise StoreError()
                now = int(time.time())
                # Renew only this successful turn. Other in-flight requests
                # delay deletion without renewing the TTL if they later abort.
                db.executemany("UPDATE archive SET saved=? WHERE call_id=?", ((now, k) for k in archived))
                protected = pinned.difference(archived)
                if protected:
                    db.execute("CREATE TEMP TABLE held (key TEXT PRIMARY KEY NOT NULL)")
                    db.executemany("INSERT INTO held VALUES(?)", ((k,) for k in protected))
                    db.execute("DELETE FROM archive WHERE saved<=? AND call_id NOT IN (SELECT key FROM held)",
                               (now - self.ttl,))
                else:
                    db.execute("DELETE FROM archive WHERE saved<=?", (now - self.ttl,))
                db.executemany(f"""INSERT INTO archive ({_COLUMNS},saved)
                    SELECT {_COLUMNS},? FROM calls WHERE call_id=? AND result IS NOT NULL""",
                               ((now, k) for k in victims))
                db.executemany("DELETE FROM calls WHERE call_id=?", ((k,) for k in victims))
                # Replacement assigns a fresh position in the same LRU order as memory.
                db.executemany("""INSERT OR REPLACE INTO calls
                    (call_id,signature,batch,context,result,followup) VALUES(?,?,?,?,?,?)""",
                               ((key, *row) for key, row in touched.items()))
            self.revision = revision
        except _STORAGE_ERRORS:
            raise StoreError() from None
