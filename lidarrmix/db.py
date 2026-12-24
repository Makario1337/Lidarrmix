"""SQLite state store, replaces the thousands of flag files under /config/extended.

One file: /config/extended/lidarrmix.db (WAL mode, safe for several services).
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

from . import config

SCHEMA_VERSION = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS download_history (
    source    TEXT NOT NULL,              -- 'deezer'
    album_id  TEXT NOT NULL,              -- id at the source
    status    TEXT NOT NULL CHECK (status IN ('downloaded', 'failed')),
    ts        INTEGER NOT NULL,
    PRIMARY KEY (source, album_id)
);
CREATE TABLE IF NOT EXISTS notfound (
    lidarr_album_id INTEGER PRIMARY KEY,
    artist_mbid     TEXT,
    album_mbid      TEXT,
    ts              INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS notfound_ts ON notfound(ts);
CREATE TABLE IF NOT EXISTS handed_off (     -- albums sent to Lidarr for import
    lidarr_album_id INTEGER PRIMARY KEY,
    source_album_id TEXT NOT NULL,
    ts              INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS mb_matched (
    release_group_id TEXT PRIMARY KEY,
    ts               INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS artist_searched (
    artist_mbid TEXT PRIMARY KEY,
    ts          INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS missing_links (
    artist_mbid TEXT NOT NULL,
    service     TEXT NOT NULL,
    artist_name TEXT,
    ts          INTEGER NOT NULL,
    PRIMARY KEY (artist_mbid, service)
);
CREATE TABLE IF NOT EXISTS api_cache (
    key        TEXT PRIMARY KEY,
    body       TEXT NOT NULL,
    fetched_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS api_cache_fetched ON api_cache(fetched_at);
CREATE TABLE IF NOT EXISTS runs (
    id       INTEGER PRIMARY KEY,
    service  TEXT NOT NULL,
    started  INTEGER NOT NULL,
    finished INTEGER,
    status   TEXT,
    stats    TEXT
);
CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


class DB:
    def __init__(self, path: Path = config.DB_PATH) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA busy_timeout=30000")
        self._migrate_schema()

    def _migrate_schema(self) -> None:
        with self._lock:
            version = self.conn.execute("PRAGMA user_version").fetchone()[0]
            if version < SCHEMA_VERSION:
                self.conn.executescript("BEGIN;" + _SCHEMA + f"PRAGMA user_version={SCHEMA_VERSION}; COMMIT;")

    def execute(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
        with self._lock:
            return self.conn.execute(sql, params)

    def executemany(self, sql: str, rows) -> None:
        with self._lock:
            self.conn.execute("BEGIN")
            try:
                self.conn.executemany(sql, rows)
                self.conn.execute("COMMIT")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    # ---- download history -------------------------------------------------
    def download_status(self, source: str, album_id: str | int,
                        retry_failed_days: float = 0) -> str | None:
        """'downloaded', 'failed' or None. Failures older than retry_failed_days (>0) count as None."""
        row = self.execute("SELECT status, ts FROM download_history WHERE source=? AND album_id=?",
                           (source, str(album_id))).fetchone()
        if not row:
            return None
        if row["status"] == "failed" and retry_failed_days > 0 \
                and row["ts"] < time.time() - retry_failed_days * 86400:
            return None
        return row["status"]

    def mark_download(self, source: str, album_id: str | int, status: str) -> None:
        self.execute("INSERT OR REPLACE INTO download_history VALUES (?,?,?,?)",
                     (source, str(album_id), status, int(time.time())))

    def purge_failed_downloads(self, older_than_days: float, source: str = "deezer") -> int:
        cutoff = int(time.time() - older_than_days * 86400)
        return self.execute("DELETE FROM download_history WHERE source=? AND status='failed' AND ts < ?",
                            (source, cutoff)).rowcount

    def clear_failed_downloads(self, source: str = "deezer") -> int:
        return self.execute("DELETE FROM download_history WHERE source=? AND status='failed'",
                            (source,)).rowcount

    # ---- not found --------------------------------------------------------
    def notfound_ids(self, newer_than_days: float | None = None) -> set[int]:
        if newer_than_days is None:
            return {r[0] for r in self.execute("SELECT lidarr_album_id FROM notfound")}
        cutoff = int(time.time() - newer_than_days * 86400)
        return {r[0] for r in self.execute("SELECT lidarr_album_id FROM notfound WHERE ts >= ?", (cutoff,))}

    def mark_notfound(self, album_id: int, artist_mbid: str, album_mbid: str) -> None:
        self.execute("INSERT OR REPLACE INTO notfound VALUES (?,?,?,?)",
                     (album_id, artist_mbid, album_mbid, int(time.time())))

    def purge_notfound(self, older_than_days: float) -> int:
        cutoff = int(time.time() - older_than_days * 86400)
        return self.execute("DELETE FROM notfound WHERE ts < ?", (cutoff,)).rowcount

    def clear_notfound(self) -> int:
        return self.execute("DELETE FROM notfound").rowcount

    def mark_handed_off(self, album_id: int, source_album_id: str | int) -> None:
        self.execute("INSERT OR REPLACE INTO handed_off VALUES (?,?,?)",
                     (album_id, str(source_album_id), int(time.time())))

    def handed_off_ids(self, newer_than_days: float) -> set[int]:
        cutoff = int(time.time() - newer_than_days * 86400)
        return {r[0] for r in self.execute("SELECT lidarr_album_id FROM handed_off WHERE ts >= ?", (cutoff,))}

    def purge_handed_off(self, older_than_days: float) -> int:
        cutoff = int(time.time() - older_than_days * 86400)
        return self.execute("DELETE FROM handed_off WHERE ts < ?", (cutoff,)).rowcount

    # ---- small flags ------------------------------------------------------
    def mark_mb_matched(self, release_group_id: str) -> None:
        self.execute("INSERT OR IGNORE INTO mb_matched VALUES (?,?)", (release_group_id, int(time.time())))

    def artist_searched(self, mbid: str) -> bool:
        return self.execute("SELECT 1 FROM artist_searched WHERE artist_mbid=?", (mbid,)).fetchone() is not None

    def mark_artist_searched(self, mbid: str) -> None:
        self.execute("INSERT OR IGNORE INTO artist_searched VALUES (?,?)", (mbid, int(time.time())))

    def add_missing_link(self, mbid: str, service: str, name: str) -> bool:
        """Returns True if this is the first time we see the missing link."""
        cur = self.execute("INSERT OR IGNORE INTO missing_links VALUES (?,?,?,?)",
                           (mbid, service, name, int(time.time())))
        return cur.rowcount == 1

    # ---- api cache --------------------------------------------------------
    def cache_get(self, key: str, max_age: float) -> dict | list | None:
        row = self.execute("SELECT body, fetched_at FROM api_cache WHERE key=?", (key,)).fetchone()
        if row and time.time() - row["fetched_at"] <= max_age:
            return json.loads(row["body"])
        return None

    def cache_put(self, key: str, value) -> None:
        self.execute("INSERT OR REPLACE INTO api_cache VALUES (?,?,?)",
                     (key, json.dumps(value, separators=(",", ":")), int(time.time())))

    def cache_purge(self, max_age: float) -> int:
        return self.execute("DELETE FROM api_cache WHERE fetched_at < ?",
                            (int(time.time() - max_age),)).rowcount

    # ---- runs / kv --------------------------------------------------------
    def run_start(self, service: str) -> int:
        # a run that never finished was killed (e.g. container restart)
        self.execute("UPDATE runs SET status='interrupted' WHERE service=? AND finished IS NULL "
                     "AND status IS NULL", (service,))
        cur = self.execute("INSERT INTO runs(service, started) VALUES (?,?)", (service, int(time.time())))
        # keep the last 500 runs per service
        self.execute("DELETE FROM runs WHERE service=? AND id NOT IN "
                     "(SELECT id FROM runs WHERE service=? ORDER BY id DESC LIMIT 500)", (service, service))
        return cur.lastrowid

    def run_finish(self, run_id: int, status: str, stats: dict) -> None:
        self.execute("UPDATE runs SET finished=?, status=?, stats=? WHERE id=?",
                     (int(time.time()), status, json.dumps(stats), run_id))

    def kv_get(self, key: str) -> str | None:
        row = self.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def kv_set(self, key: str, value: str) -> None:
        self.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (key, value))
