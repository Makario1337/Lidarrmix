"""Audio service: finds Lidarr's missing / cutoff albums on Deezer, downloads,
tags and hands them to Lidarr for import.

    lidarrmix-audio [--once] [--dry-run] [--log-level DEBUG]
"""
from __future__ import annotations

import collections
import datetime as dt
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from . import config, matching, migrate, tagging
from .config import ConfigError, Settings
from .deezer import Deezer
from .lidarr_api import VARIOUS_ARTISTS_MBID, deezer_ids
from .notify import webhook
from .runner import Context, FatalRunError, Service, main as run_service

log = logging.getLogger("Audio")
clients_log = logging.getLogger("clients")

SOURCE = "deezer"
NEW_RELEASE_DAYS = 8
MISSING_LINK_REPORT = "deezer-artist-id-not-found.txt"


# --------------------------------------------------------------------------- settings
@dataclass
class AudioSettings:
    audio_path: Path
    import_path: Path
    search_sort: str
    match_distance: int
    retry_notfound: int
    ignore_instrumental: bool
    prefer_special: bool
    lyric_passes: list[bool]          # True = explicit, False = clean
    audio_format: str
    audio_bitrate: str
    deemix_quality: str
    require_quality: bool
    beets: bool
    beets_pct: int
    replaygain: bool
    arl: str
    client_timeout: float
    fail_threshold: int
    test_album_id: str
    search_artists_after: bool
    retry_failed: int                 # days, 0 = never retry failed downloads
    single_track_tolerance: int       # +- tracks allowed for singles and EPs
    only_tag: str                     # Lidarr tag label: only these artists are searched
    priority_tag: str                 # Lidarr tag label: these artists are searched first

    @classmethod
    def from_settings(cls, s: Settings) -> "AudioSettings":
        fmt = s.str("audioFormat", "native").lower()
        bitrate = s.str("audioBitrate", "lossless").lower()
        if fmt == "native":
            q = {"master": "flac", "lossless": "flac", "high": "320", "low": "128"}.get(bitrate)
            if not q:
                raise ConfigError(f"audioBitrate={bitrate!r} is invalid for audioFormat=native "
                                  "(use master, lossless, high or low)")
        else:
            if fmt not in ("mp3", "alac", "opus", "aac"):
                raise ConfigError(f"audioFormat={fmt!r} is invalid (native, mp3, aac, opus or alac)")
            if fmt != "alac" and not bitrate.isdigit():
                raise ConfigError(f"audioBitrate={bitrate!r} must be a number like 192 when converting to {fmt}")
            q = "flac"
        lyric = s.str("audioLyricType", "both").lower()
        passes = {"both": [True, False], "explicit": [True], "clean": [False]}.get(lyric)
        if passes is None:
            raise ConfigError(f"audioLyricType={lyric!r} is invalid (both, explicit or clean)")
        source = s.str("dlClientSource", "deezer").lower()
        if source not in ("deezer", "both"):
            raise ConfigError(f"dlClientSource={source!r}: only 'deezer' is supported (Tidal was removed)")
        download_path = Path(s.str("downloadPath", "/config/extended/downloads"))
        arl = re.sub(r"[^0-9A-Za-z]", "", s.str("arlToken"))
        return cls(
            audio_path=download_path / "audio",
            import_path=Path(s.str("importPath", "/config/extended/import")),
            search_sort=s.str("searchSort", "date").lower(),
            match_distance=s.int("matchDistance", 3),
            retry_notfound=s.int("retryNotFound", 90),
            ignore_instrumental=s.bool("ignoreInstrumentalRelease", True),
            prefer_special=s.bool("preferSpecialEditions", True),
            lyric_passes=passes,
            audio_format=fmt,
            audio_bitrate=bitrate,
            deemix_quality=q,
            require_quality=s.bool("requireQuality", False),
            beets=s.bool("enableBeetsTagging", False),
            beets_pct=min(max(s.int("beetsMatchPercentage", 90), 1), 100),
            replaygain=s.bool("enableReplaygainTags", False),
            arl=arl,
            client_timeout=s.interval("downloadClientTimeOut", "10m"),
            fail_threshold=s.int("failedDownloadAttemptThreshold", 6),
            test_album_id=s.str("deezerClientTestDownloadId", "197472472"),
            search_artists_after=any(s.bool(k) for k in (
                "addDeezerTopArtists", "addDeezerTopAlbumArtists", "addDeezerTopTrackArtists",
                "addRelatedArtists")),
            retry_failed=max(s.int("retryFailedDownloads", 180), 0),
            single_track_tolerance=max(s.int("singleTrackTolerance", 0), 0),
            only_tag=s.str("audioOnlyTag").strip(),
            priority_tag=s.str("audioPriorityTag", "lidarrmix-priority").strip(),
        )

    @property
    def incomplete(self) -> Path:
        return self.audio_path / "incomplete"

    def describe(self) -> str:
        client = "deemix (ARL set)" if self.arl else "freyr (no ARL token)"
        out = (f"{self.audio_format}/{self.audio_bitrate}" if self.audio_format != "native"
               else f"native/{self.audio_bitrate}")
        lyric = {2: "explicit then clean", 1: "explicit" if self.lyric_passes == [True] else "clean"}
        return (f"client={client}, quality={out}, lyrics={lyric[len(self.lyric_passes)]}, "
                f"matchDistance={self.match_distance}, singleTrackTolerance={self.single_track_tolerance}, beets={'%d%%' % self.beets_pct if self.beets else 'off'}, "
                f"replaygain={'on' if self.replaygain else 'off'}, retryNotFound={self.retry_notfound}d, "
                f"retryFailedDownloads={str(self.retry_failed) + 'd' if self.retry_failed else 'never'}, "
                f"sort={self.search_sort}, onlyTag={self.only_tag or '-'}, priorityTag={self.priority_tag or '-'}")


# --------------------------------------------------------------------------- run
class AudioRun:
    def __init__(self, ctx: Context) -> None:
        self.ctx = ctx
        self.cfg = AudioSettings.from_settings(ctx.settings)
        self.lidarr = ctx.lidarr
        self.db = ctx.db
        self.stats = ctx.stats
        self.deezer = Deezer(ctx.db)
        self.fail_streak = 0
        self.tag = ""  # log prefix of the album being processed

    # ---- helpers ------------------------------------------------------------
    def info(self, msg, *a):
        log.info("%s :: " + msg, self.tag, *a)

    def debug(self, msg, *a):
        log.debug("%s :: " + msg, self.tag, *a)

    def warn(self, msg, *a):
        log.warning("%s :: " + msg, self.tag, *a)

    def _env(self) -> dict:
        return {**os.environ, "XDG_CONFIG_HOME": str(config.XDG_DIR)}

    def run_client(self, cmd: list[str], timeout: float | None) -> tuple[int, list[str]]:
        """Run a download/processing tool; output goes to the clients log.

        The timeout kills the whole process group, even if the tool hangs silently.
        """
        clients_log.info("$ %s", " ".join(cmd))
        tail: collections.deque[str] = collections.deque(maxlen=15)
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, text=True, errors="replace", env=self._env(),
                                    start_new_session=True)
        except FileNotFoundError:
            raise FatalRunError(f"{cmd[0]} is not installed")
        timed_out = threading.Event()

        def kill() -> None:
            timed_out.set()
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        timer = threading.Timer(timeout, kill) if timeout else None
        if timer:
            timer.daemon = True
            timer.start()
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.rstrip()
                if line:
                    clients_log.info("%s", line)
                    tail.append(line)
            rc = proc.wait()
        finally:
            if timer:
                timer.cancel()
        if timed_out.is_set():
            tail.append(f"killed after {timeout:.0f}s timeout")
            self.warn("%s timed out after %ds and was killed", cmd[0], timeout)
        return rc, list(tail)

    @staticmethod
    def _clear(folder: Path) -> None:
        if folder.is_dir():
            for p in folder.iterdir():
                shutil.rmtree(p) if p.is_dir() and not p.is_symlink() else p.unlink()
        else:
            folder.mkdir(parents=True, exist_ok=True)

    # ---- setup --------------------------------------------------------------
    def setup(self) -> None:
        cfg = self.cfg
        log.info("Settings: %s", cfg.describe())
        if self.ctx.settings.str("dlClientSource", "deezer").lower() == "both":
            log.warning("dlClientSource=both: Tidal support was removed, using Deezer only")

        if not self.lidarr.root_folders():
            raise FatalRunError("No root folder configured in Lidarr")
        if not cfg.arl:
            log.warning("No arlToken set: using the freyr fallback client (lower reliability)")
        if self.ctx.dry_run:
            # don't touch files a running Audio service may be using
            self.lidarr.wait_idle()
            return

        n = self.db.purge_handed_off(cfg.retry_notfound)
        if n:
            log.info("%d downloads Lidarr did not import are older than %d days and may be searched again",
                     n, cfg.retry_notfound)
        purged = self.db.purge_notfound(cfg.retry_notfound)
        if purged:
            log.info("%d not-found albums are older than %d days and will be retried", purged, cfg.retry_notfound)
        if cfg.retry_failed:
            n = self.db.purge_failed_downloads(cfg.retry_failed)
            if n:
                log.info("%d failed downloads are older than %d days and may be tried again",
                         n, cfg.retry_failed)
        self.db.cache_purge(30 * 86400)

        # deemix configuration
        deemix_dir = config.XDG_DIR / "deemix"
        deemix_dir.mkdir(parents=True, exist_ok=True)
        if cfg.arl:
            (deemix_dir / ".arl").write_text(cfg.arl)
        default_cfg = config.EXTENDED_DIR / "deemix_config.json"
        if default_cfg.is_file():
            shutil.copyfile(default_cfg, deemix_dir / "config.json")

        cfg.import_path.mkdir(parents=True, exist_ok=True)
        self._clear(cfg.incomplete)
        self.lidarr.ensure_download_client(str(cfg.import_path))
        self.lidarr.wait_idle()

    # ---- main flow ----------------------------------------------------------
    def resolve_tags(self) -> tuple[set[int] | None, set[int]]:
        """Artist ids for the only/priority tags (tags are created in Lidarr so they can be assigned)."""
        tag_ids = {}
        for label in filter(None, (self.cfg.only_tag, self.cfg.priority_tag)):
            tag_ids[label] = self.lidarr.tag_id(label, create=not self.ctx.dry_run)
        if not tag_ids:
            return None, set()
        artists = self.lidarr.artists()

        def with_tag(label: str) -> set[int]:
            tid = tag_ids.get(label)
            return {a["id"] for a in artists if tid is not None and tid in (a.get("tags") or [])}

        only = with_tag(self.cfg.only_tag) if self.cfg.only_tag else None
        prio = with_tag(self.cfg.priority_tag) if self.cfg.priority_tag else set()
        if only is not None:
            log.info("Only searching artists tagged '%s': %d artists", self.cfg.only_tag, len(only))
            if not only:
                log.warning("No artist has the tag '%s' - nothing will be searched. Tag artists in Lidarr "
                            "or clear audioOnlyTag", self.cfg.only_tag)
        if prio:
            log.info("%d artists tagged '%s' are searched first", len(prio), self.cfg.priority_tag)
        return only, prio

    def run(self) -> None:
        self.setup()
        if self.cfg.search_sort == "album":
            sort_key, direction = "albumType", "ascending"
        else:
            sort_key, direction = "releaseDate", "descending"
        # dry run: ignore expired entries without deleting them
        self.notfound = self.db.notfound_ids(self.cfg.retry_notfound if self.ctx.dry_run else None)
        self.handed_off = self.db.handed_off_ids(self.cfg.retry_notfound)
        self.done: set[int] = set()
        only, prio = self.resolve_tags()

        # 1) priority artists: read their albums directly, no need to load the whole wanted list first
        if prio:
            self.artist_pass("priority", prio if only is None else prio & only)

        if only is None:
            # 2) everything else, page by page: searching starts after the first page
            for kind in ("missing", "cutoff"):
                self.wanted_pass(kind, sort_key, direction)
        else:
            # 2) only tagged artists: their missing albums come straight from their album lists
            #    (no need to page through the whole wanted list), cutoff unmet is filtered by artist
            self.artist_pass("missing", only)
            self.wanted_pass("cutoff", sort_key, direction, only)

        if self.cfg.search_artists_after and not self.ctx.dry_run:
            self.lidarr_artist_search()

    def _skip(self, album_id: int) -> bool:
        """Albums already handled: searched this run, recently not found, or handed to Lidarr."""
        if album_id in self.done:
            return True
        if album_id in self.notfound:
            self.stats.inc("skipped_notfound")
            return True
        if album_id in self.handed_off:
            # downloaded before but Lidarr did not import it (e.g. not an upgrade): don't download again
            self.stats.inc("skipped_not_imported")
            return True
        return False

    def wanted_pass(self, kind: str, sort_key: str, direction: str, only: set[int] | None = None) -> None:
        searched_before = self.stats.counts["searched"]
        if only is None:
            for records, offset, total in self.lidarr.wanted_pages(kind, sort_key, direction):
                if offset == 0:
                    self.stats.inc("wanted", total)
                    log.info("%s: %d albums wanted (Lidarr sort: %s)", kind.capitalize(), total,
                             self.cfg.search_sort)
                for i, r in enumerate(records, offset + 1):
                    if not self._skip(r["id"]):
                        self._process(r["id"], f"[{kind} {i}/{total}]")
        else:
            # collect the tagged artists' albums first, so the counter shows only those
            ids, total = [], 0
            for records, _, total in self.lidarr.wanted_pages(kind, sort_key, direction):
                for r in records:
                    if self._artist_id(r) in only:
                        ids.append(r["id"])
                    else:
                        self.stats.inc("skipped_untagged")
            self.stats.inc("wanted", len(ids))
            log.info("%s: %d of %d wanted albums are from tagged artists", kind.capitalize(), len(ids), total)
            self._process_list(kind, ids)
        log.info("%s: done, %d albums searched", kind.capitalize(),
                 self.stats.counts["searched"] - searched_before)

    def artist_pass(self, kind: str, artist_ids: set[int]) -> None:
        """Missing albums (monitored, released, tracks without files) of the given artists, read per artist."""
        searched_before = self.stats.counts["searched"]
        monitored = {a["id"] for a in self.lidarr.artists() if a.get("monitored")}
        today = dt.date.today().isoformat()
        albums = []
        for aid in sorted(artist_ids & monitored):
            for alb in self.lidarr.artist_albums(aid):
                # same rule as Lidarr's Wanted -> Missing: a track of the monitored release has no file
                stats = alb.get("statistics") or {}
                total = stats.get("totalTrackCount") or 0
                if (alb.get("monitored") and (stats.get("trackFileCount") or 0) < total
                        and (alb.get("releaseDate") or "")[:10] <= today):
                    albums.append(alb)
        if self.cfg.search_sort == "album":
            albums.sort(key=lambda a: (a.get("albumType") or "", a.get("title") or ""))
        else:
            albums.sort(key=lambda a: a.get("releaseDate") or "", reverse=True)
        if kind != "priority":
            self.stats.inc("wanted", len(albums))
        log.info("%s: %d missing albums from %d tagged artists", kind.capitalize(), len(albums), len(artist_ids))
        self._process_list(kind, [a["id"] for a in albums])
        log.info("%s: done, %d albums searched", kind.capitalize(),
                 self.stats.counts["searched"] - searched_before)

    def _process_list(self, kind: str, ids: list[int]) -> None:
        # count only what will actually be searched, so the counter shows the real remaining work
        todo = [aid for aid in ids if not self._skip(aid)]
        for n, aid in enumerate(todo, 1):
            self._process(aid, f"[{kind} {n}/{len(todo)}]")

    @staticmethod
    def _artist_id(r: dict):
        return r.get("artistId") or (r.get("artist") or {}).get("id")

    def _process(self, album_id: int, prefix: str) -> None:
        self.done.add(album_id)
        try:
            self.process_album(album_id, prefix)
        except FatalRunError:
            raise
        except Exception as e:
            self.stats.inc("errors")
            log.error("%s album %s failed: %s", prefix, album_id, e)
            log.debug("details", exc_info=True)

    def process_album(self, album_id: int, prefix: str) -> None:
        album = self.lidarr.album(album_id)
        artist = album.get("artist") or {}
        artist_name = artist.get("artistName") or "?"
        artist_mbid = artist.get("foreignArtistId") or ""
        self.tag = f"{prefix} {artist_name} - {album.get('title')} ({album.get('albumType')})"
        self.album, self.artist = album, artist

        # release date checks
        is_new = False
        released = (album.get("releaseDate") or "")[:10]
        if released:
            rdate = dt.date.fromisoformat(released)
            today = dt.date.today()
            if rdate > today:
                self.debug("not released yet (%s), skipping", released)
                self.stats.inc("unreleased")
                return
            is_new = (today - rdate).days < NEW_RELEASE_DAYS

        self.lidarr.wait_idle()
        self.stats.inc("searched")
        self.info("searching")

        is_va = artist_mbid == VARIOUS_ARTISTS_MBID
        dz_ids = [] if is_va else deezer_ids(artist)
        if not is_va and not dz_ids:
            self.report_missing_link(artist_mbid, artist_name)

        lo, hi = matching.track_bounds(album)
        tol = self.cfg.single_track_tolerance
        if tol and (album.get("albumType") or "").lower() in ("single", "ep") and hi:
            # stores often differ from MusicBrainz by a B-side or bonus track on singles/EPs
            lo, hi = max(lo - tol, 1), hi + tol
        album_is_instrumental = matching.is_instrumental(album.get("title") or "")
        titles = matching.release_titles(album, self.cfg.prefer_special)
        search_artist = None if is_va else matching.clean_spaced(artist_name)

        for explicit in self.cfg.lyric_passes:
            for title in titles:
                if (self.cfg.ignore_instrumental and not album_is_instrumental
                        and matching.is_instrumental(title)):
                    self.debug("skipping instrumental release title '%s'", title)
                    continue
                for dz in dz_ids:
                    if self.artist_search(dz, title, explicit, lo, hi):
                        return
                if self.fuzzy_search(title, search_artist, explicit, lo, hi):
                    return

        self.stats.inc("not_found")
        if self.ctx.dry_run:
            self.info("not found")
        elif is_new:
            self.info("not found (new release, will retry next run)")
        else:
            self.info("not found, next retry in %d days", self.cfg.retry_notfound)
            self.db.mark_notfound(album_id, artist_mbid, album.get("foreignAlbumId") or "")

    def report_missing_link(self, mbid: str, name: str) -> None:
        if self.ctx.dry_run:
            self.info("artist has no Deezer link on MusicBrainz (only fuzzy search possible)")
            return
        if self.db.add_missing_link(mbid, "deezer", name):
            url = f"https://musicbrainz.org/artist/{mbid}/edit"
            self.warn("artist has no Deezer link on MusicBrainz, only fuzzy search possible. Add it: %s", url)
            config.LOG_DIR.mkdir(parents=True, exist_ok=True)
            with open(config.LOG_DIR / MISSING_LINK_REPORT, "a", encoding="utf-8") as fh:
                fh.write(f'Update Musicbrainz Relationship Page: {url} for "{name}" with Deezer Artist Link\n')
            webhook(self.ctx.settings, "ArtistError",
                    f"Update Musicbrainz Relationship Page: <{url}> for {name} with Deezer Artist Link")
        else:
            self.debug("artist has no Deezer link (already reported)")

    # ---- searching ------------------------------------------------------------
    def _try_candidate(self, how: str, cand_id, cand_title: str, title: str, explicit: bool,
                       lo: int, hi: int, check_explicit: bool) -> bool:
        diff = matching.title_distance(title, cand_title)
        if diff > self.cfg.match_distance:
            self.debug("%s: '%s' vs '%s' distance %d > %d", how, title, cand_title, diff, self.cfg.match_distance)
            return False
        info = self.deezer.album(cand_id)
        if not info:
            return False
        if check_explicit and bool(info.get("explicit_lyrics")) != explicit:
            return False
        tracks = int(info.get("nb_tracks") or 0)
        if not lo <= tracks <= hi:
            self.debug("%s: '%s' has %d tracks, need %d-%d", how, cand_title, tracks, lo, hi)
            return False
        year = (info.get("release_date") or "")[:4]
        self.info("match via %s: Deezer album %s '%s' (%s, %d tracks, %s, distance %d)", how, cand_id,
                  cand_title, year, tracks, "explicit" if explicit else "clean", diff)
        return self.download(str(cand_id), cand_title, year, tracks)

    def artist_search(self, deezer_artist: str, title: str, explicit: bool, lo: int, hi: int) -> bool:
        albums = self.deezer.artist_albums(deezer_artist)
        cands = [a for a in albums if bool(a.get("explicit_lyrics")) == explicit]
        self.debug("artist search %s '%s' (%s): %d candidates", deezer_artist, title,
                   "explicit" if explicit else "clean", len(cands))
        for a in cands:
            if self._try_candidate("artist search", a["id"], a.get("title") or "", title, explicit, lo, hi, False):
                return True
        return False

    def fuzzy_search(self, title: str, artist: str | None, explicit: bool, lo: int, hi: int) -> bool:
        results = self.deezer.search_albums(matching.clean_spaced(title), artist)
        seen: dict = {}
        for r in results:
            alb = r.get("album") or {}
            if alb.get("id") and alb["id"] not in seen:
                seen[alb["id"]] = alb.get("title") or ""
        self.debug("fuzzy search '%s' (%s): %d results", title, "explicit" if explicit else "clean", len(seen))
        for cid, ctitle in seen.items():
            if self._try_candidate("fuzzy search", cid, ctitle, title, explicit, lo, hi, True):
                return True
        return False

    # ---- downloading ----------------------------------------------------------
    def download(self, dz_id: str, title: str, year: str, tracks: int) -> bool:
        """Returns True when the album was handed to Lidarr (stops the search)."""
        status = self.db.download_status(SOURCE, dz_id, self.cfg.retry_failed)
        if status:
            self.debug("Deezer album %s was %s before, skipping", dz_id, status)
            return False
        if self.ctx.dry_run:
            self.info("DRY RUN: would download Deezer album %s", dz_id)
            self.stats.inc("dry_run_matches")
            return True

        cfg = self.cfg
        inc = cfg.incomplete
        count = 0
        for attempt in (1, 2):
            self._clear(inc)
            started = time.time()
            self.info("downloading %d tracks (attempt %d)", tracks, attempt)
            rc, tail = self.fetch(dz_id)
            files = tagging.audio_files(inc)
            self._track_client_health(bool(files))
            for f in files:
                if f.suffix.lower() == ".flac" and f.stat().st_mtime >= started - 1:
                    if subprocess.run(["flac", "--totally-silent", "-t", str(f)]).returncode != 0:
                        self.warn("flac verification failed, deleting %s", f.name)
                        f.unlink()
            count = len(tagging.audio_files(inc, tagging.COUNTED_EXTS))
            if count == tracks:
                break
            self.warn("download incomplete: %d of %d tracks (client exit %s). Last output: %s",
                      count, tracks, rc, " | ".join(tail[-3:]) or "-")
        else:
            self._clear(inc)
            count = 0

        # flatten nested folders
        for f in [p for p in inc.rglob("*") if p.is_file() and p.parent != inc]:
            shutil.move(str(f), inc / f.name)
        for d in [p for p in inc.iterdir() if p.is_dir()]:
            shutil.rmtree(d, ignore_errors=True)

        if count and cfg.require_quality:
            self.quality_check(inc)
            count = len(tagging.audio_files(inc, tagging.COUNTED_EXTS))

        if count != tracks:
            self.warn("download failed, Deezer album %s marked as failed", dz_id)
            self.db.mark_download(SOURCE, dz_id, "failed")
            self.stats.inc("failed")
            self._clear(inc)
            return False

        self.db.mark_download(SOURCE, dz_id, "downloaded")
        self.post_process(inc)

        folder_name = (f"{self.artist_folder_name()}-{matching.clean_folder(title)[:100]} ({year})")
        target = cfg.import_path / folder_name
        if target.exists():
            shutil.rmtree(target)
        target.mkdir(parents=True)
        for f in inc.iterdir():
            shutil.move(str(f), target / f.name)
        self.lidarr.command("DownloadedAlbumsScan", path=str(target))
        # if Lidarr refuses the import (e.g. not an upgrade) the album stays wanted: don't fetch it again
        self.db.mark_handed_off(self.album["id"], dz_id)
        self.info("downloaded, sent to Lidarr for import: %s", target)
        self.stats.inc("imported")
        self.lidarr.wait_idle()
        return True

    def artist_folder_name(self) -> str:
        base = os.path.basename((self.artist.get("path") or self.artist.get("artistName") or "").rstrip("/"))
        return re.sub(r" \(.*\)$", "", base).replace("-", " ")

    def fetch(self, dz_id: str) -> tuple[int, list[str]]:
        inc = str(self.cfg.incomplete)
        if self.cfg.arl:
            cmd = ["deemix", "-b", self.cfg.deemix_quality, "-p", inc, f"https://www.deezer.com/album/{dz_id}"]
            # deemix itself has no timeout; give it plenty, it only guards against hangs
            result = self.run_client(cmd, max(self.cfg.client_timeout * 3, 1800))
            shutil.rmtree("/tmp/deemix-imgs", ignore_errors=True)
        else:
            cmd = ["freyr", "--no-bar", "--no-net-check", "-d", inc, f"deezer:album:{dz_id}"]
            result = self.run_client(cmd, self.cfg.client_timeout)
            shutil.rmtree(Path.home() / ".cache" / "FreyrCLI", ignore_errors=True)
        return result

    def _track_client_health(self, got_files: bool) -> None:
        self.fail_streak = 0 if got_files else self.fail_streak + 1
        if self.fail_streak < self.cfg.fail_threshold:
            return
        self.fail_streak = 0
        if not self.cfg.arl:
            self.warn("freyr failed %d downloads in a row", self.cfg.fail_threshold)
            return
        log.warning("%d downloads in a row returned nothing, testing deemix with album %s",
                    self.cfg.fail_threshold, self.cfg.test_album_id)
        self._clear(self.cfg.incomplete)
        cmd = ["deemix", "-b", "128", "-p", str(self.cfg.incomplete),
               f"https://www.deezer.com/album/{self.cfg.test_album_id}"]
        _, tail = self.run_client(cmd, 900)
        ok = bool(tagging.audio_files(self.cfg.incomplete))
        self._clear(self.cfg.incomplete)
        if not ok:
            raise FatalRunError("Deezer test download failed: the ARL token is probably expired. "
                                f"Last deemix output: {' | '.join(tail[-3:])}")
        log.info("deemix test download OK, continuing")

    def quality_check(self, folder: Path) -> None:
        cfg = self.cfg
        if cfg.audio_format != "native" or cfg.audio_bitrate in ("master", "lossless"):
            unwanted = {".opus", ".m4a", ".mp3"}
        else:
            unwanted = {".opus", ".m4a", ".flac"}
        if any(p.suffix.lower() in unwanted for p in folder.iterdir()):
            self.warn("download is not in the required quality, discarding")
            self._clear(folder)

    # ---- post processing --------------------------------------------------------
    def post_process(self, folder: Path) -> None:
        cfg = self.cfg
        if cfg.beets:
            self.beets(folder)
        embedded = sum(tagging.embed_lrc(f) for f in folder.glob("*.flac"))
        if embedded:
            self.debug("embedded lyrics into %d files", embedded)
        if cfg.audio_format != "native":
            self.convert(folder)
        if cfg.replaygain:
            self.debug("adding ReplayGain tags")
            rc, tail = self.run_client(["r128gain", "-r", "-a", str(folder)], 1800)
            if rc != 0:
                self.warn("r128gain failed: %s", " | ".join(tail[-3:]))

    def beets_config(self) -> Path:
        """User's beets config with strong_rec_thresh derived from beetsMatchPercentage."""
        import yaml

        src = config.EXTENDED_DIR / "beets-config.yaml"
        data = yaml.safe_load(src.read_text()) or {}
        data.setdefault("match", {})["strong_rec_thresh"] = round((100 - self.cfg.beets_pct) / 100, 2)
        out = config.EXTENDED_DIR / "beets-config.runtime.yaml"
        text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
        if not out.is_file() or out.read_text() != text:
            out.write_text(text)
        return out

    def beets(self, folder: Path) -> None:
        library = config.EXTENDED_DIR / "beets-library.blb"
        library.unlink(missing_ok=True)
        started = time.time()
        self.debug("matching with beets")
        rc, tail = self.run_client(["beet", "-c", str(self.beets_config()), "-l", str(library), "-d", str(folder),
                                    "import", "-qC", str(folder)], 1800)
        library.unlink(missing_ok=True)
        if rc != 0:
            self.warn("beets failed (exit %s): %s (continuing untagged)", rc, " | ".join(tail[-3:]))
            return
        files = tagging.audio_files(folder)
        if not any(f.stat().st_mtime > started for f in files):
            self.warn("beets could not match the files to a MusicBrainz release (continuing untagged)")
            return
        for f in files:
            if f.suffix.lower() == ".flac":
                tagging.fix_flac_artist_tags(f, self.artist.get("artistName") or "",
                                             self.artist.get("foreignArtistId") or None)
        rg = tagging.release_group_id(files[0]) if files else ""
        if rg:
            self.db.mark_mb_matched(rg)
        self.info("beets matched the album%s", f" (release group {rg})" if rg else "")

    def convert(self, folder: Path) -> None:
        cfg = self.cfg
        fmt, br = cfg.audio_format, cfg.audio_bitrate
        ext = {"opus": "opus", "mp3": "mp3", "aac": "m4a", "alac": "m4a"}[fmt]
        opts = {"mp3": ["-c:a", "libmp3lame", "-b:a", f"{br}k"],
                "aac": ["-c:a", "aac", "-b:a", f"{br}k", "-movflags", "faststart"],
                "alac": ["-c:a", "alac", "-movflags", "faststart"]}.get(fmt, [])
        flacs = sorted(folder.glob("*.flac"))
        self.info("converting %d files to %s%s", len(flacs), fmt.upper(), "" if fmt == "alac" else f" {br}k")

        def one(src: Path) -> bool:
            dst = src.with_suffix("." + ext)
            if fmt == "opus":
                cmd = ["opusenc", "--quiet", "--bitrate", br, "--vbr", "--music", str(src), str(dst)]
            else:
                cmd = ["ffmpeg", "-loglevel", "error", "-hide_banner", "-nostats", "-i", str(src), "-n", "-vn",
                       *opts, str(dst)]
            r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace")
            if r.returncode == 0:
                src.unlink()
                return True
            clients_log.info("conversion failed %s: %s", src.name, r.stderr.strip())
            dst.unlink(missing_ok=True)
            return False

        with ThreadPoolExecutor(max_workers=os.cpu_count() or 2) as pool:
            failed = [f.name for f, ok in zip(flacs, pool.map(one, flacs)) if not ok]
        if failed:
            self.warn("conversion failed for %d files: %s", len(failed), ", ".join(failed[:5]))

    # ---- after the search -------------------------------------------------------
    def lidarr_artist_search(self) -> None:
        """Ask Lidarr's own indexers to search each artist once (as the old script did)."""
        artists = self.lidarr.artists()
        new = [a for a in artists if not self.db.artist_searched(a.get("foreignArtistId") or "")]
        if not new:
            return
        log.info("Asking Lidarr to search %d artists via its indexers", len(new))
        for a in new:
            self.lidarr.command("ArtistSearch", artistId=a["id"])
            self.db.mark_artist_searched(a["foreignArtistId"])
            self.stats.inc("lidarr_artist_searches")


def run(ctx: Context) -> None:
    if not ctx.dry_run:
        stats = migrate.run(ctx.db)
        if stats:
            log.info("Migrated old flag files into the database: %s", stats)
    AudioRun(ctx).run()


SERVICE = Service(
    name="Audio",
    run=run,
    enabled=lambda s: s.bool("enableAudio"),
    disabled_hint='Set enableAudio="true"',
    interval_key="audioScriptInterval",
    default_interval="15m",
    summary_order=["wanted", "skipped_untagged", "skipped_notfound", "skipped_not_imported", "unreleased", "searched", "imported", "dry_run_matches",
                   "failed", "not_found", "errors", "lidarr_artist_searches"],
)


def main(argv: list[str] | None = None) -> None:
    run_service(SERVICE, argv)


if __name__ == "__main__":
    main()
