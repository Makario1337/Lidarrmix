"""Import the old flag-file state into SQLite, then delete the old folders.

Safe to run on every start: it only imports what still exists on disk and
never overwrites newer database rows. File modification times become the
timestamps (retryNotFound is based on them).

    python -m lidarrmix.migrate [--dry-run]
"""
from __future__ import annotations

import argparse
import logging
import os
import re
import shutil
from pathlib import Path

from . import config
from . import log as logsetup
from .db import DB

log = logging.getLogger("migrate")

# (folder, table, sql, row builder)  -- row builder gets (name, mtime) and returns a tuple or None
def _notfound_row(name: str, ts: int):
    parts = name.split("--")
    if not parts[0].isdigit():
        return None
    return (int(parts[0]), parts[1] if len(parts) > 1 else None, parts[2] if len(parts) > 2 else None, ts)


IMPORTS = [
    ("logs/notfound", "notfound",
     "INSERT OR IGNORE INTO notfound VALUES (?,?,?,?)", _notfound_row),
    ("logs/downloaded/deezer", "download_history",
     "INSERT OR IGNORE INTO download_history VALUES (?,?,?,?)",
     lambda n, ts: ("deezer", n, "downloaded", ts)),
    ("logs/downloaded/failed/deezer", "download_history",
     "INSERT OR IGNORE INTO download_history VALUES (?,?,?,?)",
     lambda n, ts: ("deezer", n, "failed", ts)),
    ("logs/downloaded/musicbrainz_matched", "mb_matched",
     "INSERT OR IGNORE INTO mb_matched VALUES (?,?)",
     lambda n, ts: (n, ts) if n and n != "null" else None),
    ("logs/searched/lidarr/artist", "artist_searched",
     "INSERT OR IGNORE INTO artist_searched VALUES (?,?)",
     lambda n, ts: (n, ts)),
]

# Folders that are pure cache or belong to removed features (Tidal / Video).
DELETE_ONLY = [
    "cache",
    "logs/downloaded/tidal",
    "logs/downloaded/failed/tidal",
    "logs/downloaded/notfound",
    "logs/video",
    "logs/tidal-video",
    "logs/beets",
]

def _old_files() -> list[Path]:
    return [config.EXTENDED_DIR / "beets-error",
            config.CONFIG_ROOT / "beets-match",
            config.LOG_DIR / "tidal-artist-id-not-found.txt"]

# Old per-run log files like Audio-2025_01_31_09_15_AM.txt
OLD_LOG_RE = re.compile(r"^[A-Za-z]+-\d{4}_\d{2}_\d{2}_\d{2}_\d{2}_(AM|PM)\.txt$")


# .log files written by the first lidarrmix release (now .txt)
SERVICES = "Audio|AutoConfig|AutoArtistAdder|QueueCleaner|UnmappedFilesCleaner|ARLChecker|Migrate|" \
           "MediaServerNotify|LyricExtractor|ArtworkExtractor|BeetsTagger"
OLD_LIDARRMIX_LOG_RE = re.compile(rf"^({SERVICES})(-clients|-dryrun)?\.log(\.\d+)?$")


def _scan(folder: Path):
    with os.scandir(folder) as it:
        for e in it:
            if e.is_file(follow_symlinks=False):
                yield e.name, int(e.stat(follow_symlinks=False).st_mtime)


def _prune_empty(path: Path) -> None:
    """Remove empty parent folders, stopping at /config/extended."""
    while path != config.EXTENDED_DIR and path.is_dir() and not any(path.iterdir()):
        path.rmdir()
        path = path.parent


def run(db: DB, dry_run: bool = False) -> dict[str, int]:
    stats: dict[str, int] = {}
    ext = config.EXTENDED_DIR
    for rel, table, sql, build in IMPORTS:
        folder = ext / rel
        if not folder.is_dir():
            continue
        rows = [r for r in (build(n, ts) for n, ts in _scan(folder)) if r is not None]
        stats[rel] = len(rows)
        log.info("Migrating %d entries from %s -> %s", len(rows), folder, table)
        if dry_run:
            continue
        db.executemany(sql, rows)
        if not _verify(db, table, rows):
            log.error("Migration check failed for %s, keeping the folder", folder)
            continue
        shutil.rmtree(folder)
        _prune_empty(folder.parent)

    for rel in DELETE_ONLY:
        folder = ext / rel
        if folder.is_dir():
            log.info("Deleting obsolete folder %s", folder)
            if not dry_run:
                shutil.rmtree(folder, ignore_errors=True)
                _prune_empty(folder.parent)

    for f in _old_files():
        if f.is_file():
            log.info("Deleting obsolete file %s", f)
            if not dry_run:
                f.unlink(missing_ok=True)

    if config.LOG_DIR.is_dir():
        old_logs = [p for p in config.LOG_DIR.iterdir()
                    if OLD_LOG_RE.match(p.name) or OLD_LIDARRMIX_LOG_RE.match(p.name)]
        if old_logs:
            log.info("Deleting %d old per-run log files", len(old_logs))
            if not dry_run:
                for p in old_logs:
                    p.unlink(missing_ok=True)
    return stats


def _verify(db: DB, table: str, rows: list[tuple]) -> bool:
    """Every imported key must now exist in the table."""
    if not rows:
        return True
    if table == "download_history":
        keys = {(r[0], r[1]) for r in rows}
        have = {(r[0], r[1]) for r in db.execute("SELECT source, album_id FROM download_history")}
    else:
        col = {"notfound": "lidarr_album_id", "mb_matched": "release_group_id",
               "artist_searched": "artist_mbid"}[table]
        keys = {r[0] for r in rows}
        have = {r[0] for r in db.execute(f"SELECT {col} FROM {table}")}
    return keys <= have


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    logsetup.setup("Migrate")
    db = DB()
    stats = run(db, dry_run=args.dry_run)
    log.info("Migration done: %s", stats or "nothing to migrate")


if __name__ == "__main__":
    main()
