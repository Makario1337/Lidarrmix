"""Lidarr "Connect -> Custom Script" hooks (run by Lidarr after imports/upgrades).

lidarrmix-mediaservernotify / -lyricextractor / -artworkextractor / -beetstagger
Lidarr passes lidarr_eventtype, lidarr_album_id, lidarr_artist_path ... as env vars;
the album id / artist path can also be given as the first argument for manual runs.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from pathlib import Path

from . import config, tagging
from . import log as logsetup
from .config import Settings
from .lidarr_api import Lidarr

log = logging.getLogger("script")


def _start(name: str) -> Settings | None:
    """Common start: logging, Test event handling, config."""
    global log
    log = logsetup.setup(name)
    if os.environ.get("lidarr_eventtype") == "Test":
        log.info("Test event received, script works")
        sys.exit(0)
    settings = Settings.load()
    logsetup.set_level(settings.str("logLevel", "INFO"))
    return settings


def _album_folder(settings: Settings) -> tuple[dict, Path]:
    album_id = os.environ.get("lidarr_album_id") or (sys.argv[1] if len(sys.argv) > 1 else "")
    if not album_id:
        log.error("No album id (lidarr_album_id env var or first argument)")
        sys.exit(1)
    lidarr = Lidarr(config.arr_app(settings))
    album = lidarr.album(int(album_id))
    artist_path = (album.get("artist") or {}).get("path") or ""
    files = lidarr.track_files(albumId=album_id)
    if not files:
        log.error("Album %s has no track files", album_id)
        sys.exit(1)
    folder = Path(files[0]["path"]).parent
    if artist_path and not str(folder).startswith(artist_path.rstrip("/") + "/"):
        log.error("%s is not inside the artist folder %s", folder, artist_path)
        sys.exit(1)
    if not folder.is_dir():
        log.error("Album folder %s is missing", folder)
        sys.exit(1)
    return album, folder


# --------------------------------------------------------------------------- MediaServerNotify
def media_server_notify() -> None:
    from .media_servers import notify_all

    s = _start("MediaServerNotify")
    artist_path = os.environ.get("lidarr_artist_path") or (sys.argv[1] if len(sys.argv) > 1 else "")
    if not artist_path:
        log.error("No artist path (lidarr_artist_path env var or first argument)")
        sys.exit(1)
    results = notify_all(s, artist_path)
    if not results:
        log.info("No media server configured (plexUrl, jellyfinUrl, embyUrl or navidromeUrl in extended.conf)")
        return
    for r in results:
        (log.info if r.ok else log.error)("%s: %s", r.server, r.message)
    if not any(r.ok for r in results):
        sys.exit(1)


plex_notify = media_server_notify  # old name, kept for existing Lidarr entries


# --------------------------------------------------------------------------- LyricExtractor
def lyric_extractor() -> None:
    s = _start("LyricExtractor")
    started = time.time()
    album, folder = _album_folder(s)
    for lrc in folder.glob("*.lrc"):
        lrc.unlink()
    found = 0
    for f in tagging.audio_files(folder, {".flac", ".opus"}):
        lyrics = tagging.read_lyrics(f)
        if lyrics:
            f.with_suffix(".lrc").write_text(lyrics, encoding="utf-8")
            found += 1
        else:
            log.debug("%s: no embedded lyrics", f.name)
    log.info("%s: extracted lyrics for %d files in %.1fs", folder.name, found, time.time() - started)


# --------------------------------------------------------------------------- ArtworkExtractor
def artwork_extractor() -> None:
    s = _start("ArtworkExtractor")
    album, folder = _album_folder(s)
    if (folder / "folder.jpg").exists() or (folder / "folder.jpeg").exists():
        log.info("%s: artwork already exists", folder.name)
        return
    for f in tagging.audio_files(folder):
        r = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(f), "-an", "-vcodec", "copy",
                            str(folder / "folder.jpg")], stdin=subprocess.DEVNULL, capture_output=True)
        if r.returncode == 0 and (folder / "folder.jpg").is_file():
            log.info("%s: artwork extracted from %s", folder.name, f.name)
            return
        (folder / "folder.jpg").unlink(missing_ok=True)
    log.warning("%s: no embedded artwork found", folder.name)


# --------------------------------------------------------------------------- BeetsTagger
def beets_tagger() -> None:
    s = _start("BeetsTagger")
    if not s.bool("enableBeetsTagging"):
        log.info('Beets tagging is disabled (enableBeetsTagging="true" to enable)')
        return
    started = time.time()
    album, folder = _album_folder(s)
    flacs = sorted(folder.glob("*.flac"))
    if not flacs:
        log.info("%s: only flac files are supported, skipping", folder.name)
        return
    library = config.EXTENDED_DIR / "library-lidarr.blb"
    library.unlink(missing_ok=True)
    r = subprocess.run(["beet", "-c", str(config.EXTENDED_DIR / "beets-config-lidarr.yaml"), "-l", str(library),
                        "-d", str(folder), "import", "-qC", str(folder)],
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace")
    library.unlink(missing_ok=True)
    if r.returncode != 0:
        log.warning("%s: beets exited with %d: %s", folder.name, r.returncode, r.stdout[-500:])
    artist = (album.get("artist") or {}).get("artistName") or ""
    for f in flacs:
        tagging.fix_flac_artist_tags(f, artist)
    log.info("%s: beets tagging done in %.1fs", folder.name, time.time() - started)
