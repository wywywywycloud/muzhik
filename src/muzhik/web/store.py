"""Local SQLite storage for completed YouTube selections."""

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from time import time


@dataclass(frozen=True)
class Summary:
    id: str
    title: str
    channel: str
    confidence: str
    download_ready: bool = True


class LeaseLost(RuntimeError):
    """Another worker owns the lookup or its lease has expired."""


class VariantStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS completed (
                    region TEXT NOT NULL, track_id INTEGER NOT NULL,
                    PRIMARY KEY (region, track_id)
                );
                CREATE TABLE IF NOT EXISTS variants (
                    region TEXT NOT NULL, track_id INTEGER NOT NULL,
                    position INTEGER NOT NULL CHECK (position IN (0, 1)),
                    video TEXT NOT NULL, title TEXT NOT NULL,
                    channel TEXT NOT NULL, confidence TEXT NOT NULL,
                    PRIMARY KEY (region, track_id, video),
                    UNIQUE (region, track_id, position)
                );
                CREATE TABLE IF NOT EXISTS media (
                    region TEXT NOT NULL, track_id INTEGER NOT NULL, video TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK (kind IN ('preview', 'download')),
                    data BLOB NOT NULL CHECK (length(data) > 0),
                    PRIMARY KEY (region, track_id, video, kind),
                    FOREIGN KEY (region, track_id, video)
                        REFERENCES variants (region, track_id, video) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS leases (
                    region TEXT NOT NULL, track_id INTEGER NOT NULL,
                    owner TEXT NOT NULL, expires REAL NOT NULL,
                    PRIMARY KEY (region, track_id)
                );
            """)
            # Drop abandoned partial media after a crash, even for songs never reopened.
            db.execute("BEGIN IMMEDIATE")
            now = time()
            db.execute("""
                DELETE FROM variants WHERE (region, track_id) IN (
                    SELECT region, track_id FROM leases WHERE expires<=?
                )
            """, (now,))
            db.execute("DELETE FROM leases WHERE expires<=?", (now,))

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.execute("PRAGMA foreign_keys=ON")
        return closing(db)

    def summary(self, key):
        with self._connect() as db:
            rows = db.execute("""
                SELECT video, title, channel, confidence FROM variants
                JOIN completed USING (region, track_id)
                WHERE region=? AND track_id=? ORDER BY position
            """, key)
            choices = tuple(Summary(*row) for row in rows)
            # Older completed selections can contain audio matches alongside other uploads.
            for choice in choices:
                if choice.confidence == "audio":
                    return (choice,)
            return choices

    def partial(self, key):
        with self._connect() as db:
            rows = db.execute("""
                SELECT video, title, channel, confidence,
                       EXISTS (SELECT 1 FROM media AS m
                               WHERE m.region=variants.region AND m.track_id=variants.track_id
                               AND m.video=variants.video AND m.kind='download') FROM variants
                JOIN leases USING (region, track_id)
                WHERE region=? AND track_id=? AND expires>? ORDER BY position
            """, (*key, time()))
            return tuple(Summary(*row[:4], bool(row[4])) for row in rows)

    def media(self, key, video, kind):
        with self._connect() as db:
            return db.execute("""
                SELECT variants.title, media.data FROM media
                JOIN variants USING (region, track_id, video)
                WHERE region=? AND track_id=? AND video=? AND kind=?
                AND (EXISTS (SELECT 1 FROM completed WHERE region=? AND track_id=?)
                     OR EXISTS (SELECT 1 FROM leases WHERE region=? AND track_id=? AND expires>?))
            """, (*key, video, kind, *key, *key, time())).fetchone()

    def update_download(self, key, video, original, tagged):
        with self._connect() as db, db:
            db.execute("""UPDATE media SET data=? WHERE region=? AND track_id=?
                          AND video=? AND kind='download' AND data=?""", (tagged, *key, video, original))

    @staticmethod
    def _saved(db, key):
        return db.execute(
            "SELECT 1 FROM completed WHERE region=? AND track_id=?", key
        ).fetchone() is not None

    @staticmethod
    def _active_owner(db, key):
        lease = db.execute("""
            SELECT owner FROM leases WHERE region=? AND track_id=? AND expires>?
        """, (*key, time())).fetchone()
        return lease[0] if lease else None

    def claim(self, key, owner, *, ttl=120):
        if ttl <= 0 or not owner:
            raise ValueError("A positive lease duration and owner are required")
        with self._connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            if self._saved(db, key):
                return False
            active = self._active_owner(db, key)
            if active and owner != active:
                return False
            if active is None:
                db.execute("DELETE FROM variants WHERE region=? AND track_id=?", key)
            db.execute("INSERT OR REPLACE INTO leases VALUES (?, ?, ?, ?)",
                       (*key, owner, time() + ttl))
            return True

    def release(self, key, owner):
        with self._connect() as db, db:
            deleted = db.execute("DELETE FROM leases WHERE region=? AND track_id=? AND owner=?",
                                 (*key, owner))
            if deleted.rowcount:
                db.execute("DELETE FROM variants WHERE region=? AND track_id=?", key)

    @staticmethod
    def _put(db, key, position, item, *, with_download=True):
        db.execute("INSERT INTO variants VALUES (?, ?, ?, ?, ?, ?, ?)",
                   (*key, position, item.id, item.title, item.channel, item.confidence))
        db.execute("INSERT INTO media VALUES (?, ?, ?, 'preview', ?)",
                   (*key, item.id, item.clip))
        if with_download:
            db.execute("INSERT INTO media VALUES (?, ?, ?, 'download', ?)",
                       (*key, item.id, item.full))

    @classmethod
    def _put_first(cls, db, key, item, *, with_download):
        staged = db.execute("""
            SELECT video, EXISTS (SELECT 1 FROM media
                                  WHERE region=? AND track_id=? AND video=variants.video
                                  AND kind='download')
            FROM variants WHERE region=? AND track_id=? AND position=0
        """, (*key, *key)).fetchone()
        if staged and staged[0] == item.id:
            if with_download and not staged[1]:
                db.execute("INSERT INTO media VALUES (?, ?, ?, 'download', ?)",
                           (*key, item.id, item.full))
                db.execute("""
                    UPDATE variants SET title=?, channel=?, confidence=?
                    WHERE region=? AND track_id=? AND position=0
                """, (item.title, item.channel, item.confidence, *key))
            return
        if staged:
            if staged[1]:
                raise ValueError("The first available download cannot be replaced")
            db.execute("DELETE FROM variants WHERE region=? AND track_id=? AND position=0", key)
        cls._put(db, key, 0, item, with_download=with_download)

    def _stage(self, key, owner, variant, *, with_download):
        with self._connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not owner or self._active_owner(db, key) != owner:
                raise LeaseLost("Cannot publish media without the lookup lease")
            self._put_first(db, key, variant, with_download=with_download)

    def stage_preview(self, key, owner, variant):
        self._stage(key, owner, variant, with_download=False)

    def stage_first(self, key, owner, variant):
        self._stage(key, owner, variant, with_download=True)

    def clear_preview(self, key, owner):
        with self._connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not owner or self._active_owner(db, key) != owner:
                raise LeaseLost("Cannot clear a preview without the lookup lease")
            db.execute("""
                DELETE FROM variants WHERE region=? AND track_id=? AND position=0
                AND NOT EXISTS (SELECT 1 FROM media WHERE region=? AND track_id=?
                                AND video=variants.video AND kind='download')
            """, (*key, *key))

    def save(self, key, choices, *, owner=None):
        if not 1 <= len(choices) <= 2:
            raise ValueError("A completed selection must contain one or two variants")
        with self._connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            if self._saved(db, key):
                return
            if self._active_owner(db, key) != owner:
                raise LeaseLost("The lookup lease is no longer owned by this worker")
            if owner is None:
                db.execute("DELETE FROM variants WHERE region=? AND track_id=?", key)
            self._put_first(db, key, choices[0], with_download=True)
            if len(choices) == 2:
                self._put(db, key, 1, choices[1])
            db.execute("INSERT INTO completed VALUES (?, ?)", key)
            db.execute("DELETE FROM leases WHERE region=? AND track_id=?", key)
