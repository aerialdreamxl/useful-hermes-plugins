"""Disk authority for PaperHermes session freezes (no session TTL).

First use imports session_freezes.json, if present, into session_freezes.sqlite3
without changing the source. Stop old writers before the first import: after
publication SQLite alone is authoritative, and parallel old-version writes are
not supported. Use a local filesystem supporting SQLite locks and hard links.

A corrupt store is not reset by rearm or subsequent writes. Offline recovery:
stop all hosts, preserve the database (and its journal) and legacy JSON, then
restore from a verified backup/repair with all known melts intact. Deleting the
SQLite file or rolling back to a pre-melt backup can resurrect sessions.
"""
from contextlib import closing, contextmanager
import json
import logging
import os
from pathlib import Path
import sqlite3
import tempfile
from uuid import uuid4

logger = logging.getLogger(__name__)
_ERRORS = (OSError, sqlite3.Error)
_JSON_ERRORS = (ValueError, TypeError, OverflowError, RecursionError)
_COUNTS = ("frozen", "committed", "melted", "bad")


def _valid_sid(sid):
    return isinstance(sid, str) and bool(sid.strip()) and "\x00" not in sid and not any(
        0xD800 <= ord(c) <= 0xDFFF for c in sid)


def _status(sid, snapshot):
    if not isinstance(snapshot, dict) or snapshot.get("session_id") != sid:
        return "bad"
    if snapshot.get("melted"):
        return "melted"
    return "ok" if isinstance(snapshot.get("decision"), dict) else "bad"


def _encode(sid, snapshot):
    if _status(sid, snapshot) != "ok":
        raise ValueError("invalid snapshot or session identity")
    return json.dumps(snapshot, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key in legacy JSON")
        result[key] = value
    return result


class _LoadedSnapshot(dict):
    def __init__(self, value, revision):
        super().__init__(value)
        self._revision = revision


class FreezeStore:
    """root is the PaperHermes data directory, not HERMES_HOME."""

    def __init__(self, root, *, timeout=2.0):
        self.root = Path(root).resolve()
        self._db = self.root / "session_freezes.sqlite3"
        self._legacy = self.root / "session_freezes.json"
        self._bad_legacy = None
        self._uri = self._db.as_uri() + "?mode=rw"
        self._timeout = timeout

    def _read_legacy(self):
        try:
            st = self._legacy.stat()
        except FileNotFoundError:
            return None
        identity = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        if self._bad_legacy == identity:
            raise OSError("legacy freeze table corrupt; restore it offline")
        try:
            with self._legacy.open(encoding="utf-8") as source:
                table = json.load(source, object_pairs_hook=_unique_object)
            if not isinstance(table, dict) or not isinstance(table.get("sessions"), dict):
                raise ValueError("expected a sessions object")
        except _JSON_ERRORS as exc:
            self._bad_legacy = identity
            raise OSError("legacy freeze table corrupt; restore it offline") from exc
        return table["sessions"]

    def _create_db(self, legacy):
        # Publish a complete database without replacing a competing writer's file.
        # Never initialize an existing empty or corrupt file: it may have held tombstones.
        self.root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".freeze-init-", dir=self.root) as tmp:
            path = Path(tmp) / self._db.name
            with closing(sqlite3.connect(path, isolation_level=None)) as db:
                db.executescript("""
                    PRAGMA synchronous=EXTRA;
                    BEGIN IMMEDIATE;
                    CREATE TABLE freezes (sid TEXT PRIMARY KEY, revision TEXT NOT NULL,
                                          snapshot TEXT NOT NULL) WITHOUT ROWID;
                    CREATE TABLE melted (sid TEXT PRIMARY KEY) WITHOUT ROWID;
                    PRAGMA user_version=1;
                """)
                for sid, snapshot in (legacy or {}).items():
                    if not _valid_sid(sid):
                        continue
                    if _status(sid, snapshot) == "melted":
                        db.execute("INSERT INTO melted VALUES (?)", (sid,))
                        continue
                    try:
                        encoded = _encode(sid, snapshot)
                    except _JSON_ERRORS:
                        encoded = "null"  # durable bad row; do not turn it into missing
                    db.execute("INSERT INTO freezes VALUES (?, ?, ?)", (sid, uuid4().hex, encoded))
                db.commit()
            try:
                os.link(path, self._db)
            except FileExistsError:
                pass
            else:
                if os.name == "posix":
                    fd = os.open(self.root, os.O_RDONLY)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)

    @contextmanager
    def _transaction(self, *, write=False):
        try:
            self._db.lstat()
        except FileNotFoundError:
            legacy = self._read_legacy()
            if legacy is None and not write:
                yield None
                return
            self._create_db(legacy)
        with closing(sqlite3.connect(self._uri, uri=True, timeout=self._timeout,
                                     isolation_level=None)) as db:
            if write:
                db.execute("PRAGMA synchronous=EXTRA")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            if db.execute("PRAGMA user_version").fetchone() != (1,):
                raise sqlite3.DatabaseError("invalid freeze database format")
            yield db
            if write:
                db.commit()

    @staticmethod
    def _melted(db, sid):
        return db is not None and db.execute("SELECT 1 FROM melted WHERE sid=?", (sid,)).fetchone() is not None

    def _lookup(self, db, sid):
        if self._melted(db, sid):
            return "melted", None
        row = db.execute("SELECT revision, snapshot FROM freezes WHERE sid=?", (sid,)).fetchone() if db else None
        if row is None:
            return "missing", None
        try:
            snapshot = json.loads(row[1])
        except _JSON_ERRORS:
            return "bad", None
        if _status(sid, snapshot) != "ok" or not isinstance(row[0], str) or not row[0]:
            return "bad", None  # melt state is read only from the tombstone table
        return "ok", _LoadedSnapshot(snapshot, row[0])

    def lookup(self, sid):
        """Return ('ok', snapshot) or (missing/bad/melted/bypass, None).

        'bad' is an invalid identity or one bad row, 'bypass' an unavailable
        store. Neither can be rearmed. Apply only the returned 'ok' snapshot.
        """
        if not _valid_sid(sid):
            return "bad", None
        try:
            with self._transaction() as db:
                return self._lookup(db, sid)
        except _ERRORS as exc:
            logger.warning("paperhermes: freeze lookup bypassed (%s)", exc)
            return "bypass", None

    def save_if_missing(self, sid, snapshot):
        """Return ('ok', winning_snapshot) only once the winner is durable."""
        if not _valid_sid(sid):
            return "bad", None
        try:
            encoded = _encode(sid, snapshot)
        except _JSON_ERRORS:
            return "bad", None
        try:
            with self._transaction(write=True) as db:
                assert db is not None
                current = self._lookup(db, sid)
                if current[0] != "missing":
                    return current
                revision = uuid4().hex
                db.execute("INSERT INTO freezes VALUES (?, ?, ?)", (sid, revision, encoded))
                return "ok", _LoadedSnapshot(json.loads(encoded), revision)
        except _ERRORS as exc:
            logger.warning("paperhermes: freeze save bypassed (%s)", exc)
            return "bypass", None

    def compare_and_set(self, sid, expected, snapshot):
        """Replace if expected is the current loaded revision; return durable success.

        Retain the dict returned by lookup/save_if_missing as expected; dict(expected)
        strips its revision. Build a separate candidate and look up again for the new token.
        """
        if not _valid_sid(sid) or not isinstance(expected, _LoadedSnapshot) or expected.get("session_id") != sid:
            return False
        try:
            encoded = _encode(sid, snapshot)
        except _JSON_ERRORS:
            return False
        try:
            with self._transaction(write=True) as db:
                assert db is not None
                _, current = self._lookup(db, sid)
                if current is None or current._revision != expected._revision:
                    return False
                db.execute("UPDATE freezes SET revision=?, snapshot=? WHERE sid=?", (uuid4().hex, encoded, sid))
                return True
        except _ERRORS as exc:
            logger.warning("paperhermes: freeze replacement bypassed (%s)", exc)
            return False

    def is_melted(self, sid):
        """Read disk; True also on bypass/invalid identity (do not transform)."""
        if not _valid_sid(sid):
            return True
        try:
            with self._transaction() as db:
                return self._melted(db, sid)
        except _ERRORS as exc:
            logger.warning("paperhermes: melt status unknown; bypassing (%s)", exc)
            return True

    def melt(self, sid):
        """Irreversibly disable this session; True only once the tombstone is durable."""
        if not _valid_sid(sid):
            return False
        try:
            with self._transaction(write=True) as db:
                assert db is not None
                db.execute("INSERT OR IGNORE INTO melted VALUES (?)", (sid,))
                db.execute("DELETE FROM freezes WHERE sid=?", (sid,))
                return True
        except _ERRORS as exc:
            logger.warning("paperhermes: melt not persisted (%s)", exc)
            return False

    def rearm(self, sid):
        """Remove only a non-melted session's freeze. Does not reset the store."""
        if not _valid_sid(sid):
            return False
        try:
            with self._transaction(write=True) as db:
                assert db is not None
                status, _ = self._lookup(db, sid)
                if status not in ("ok", "missing"):
                    return False
                db.execute("DELETE FROM freezes WHERE sid=?", (sid,))
                return True
        except _ERRORS as exc:
            logger.warning("paperhermes: freeze rearm refused (%s)", exc)
            return False

    def summary(self):
        """Explicit stats only; scans snapshots. Never call on the request path."""
        counts = dict.fromkeys(_COUNTS, 0)
        try:
            with self._transaction() as db:
                if db is not None:
                    counts["melted"] = db.execute("SELECT COUNT(*) FROM melted").fetchone()[0]
                    for sid, revision, raw in db.execute("SELECT sid, revision, snapshot FROM freezes"):
                        try:
                            snapshot = json.loads(raw)
                        except _JSON_ERRORS:
                            snapshot = None
                        if (isinstance(snapshot, dict) and _status(sid, snapshot) == "ok"
                                and isinstance(revision, str) and revision):
                            counts["frozen"] += 1
                            counts["committed"] += int(bool(snapshot.get("committed")))
                        else:
                            counts["bad"] += 1
        except _ERRORS as exc:
            logger.warning("paperhermes: freeze summary bypassed (%s)", exc)
            return {"status": "bypass", **dict.fromkeys(_COUNTS, 0)}
        return {"status": "ok", **counts}
