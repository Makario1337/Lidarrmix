"""AutoArtistAdder: adds Deezer chart artists and related artists to Lidarr."""
from __future__ import annotations

import logging
import re

from .deezer import Deezer
from .lidarr_api import EXTENDED_TAG, deezer_ids
from .notify import webhook
from .runner import Context, FatalRunError, Service, main as run_service

log = logging.getLogger("AutoArtistAdder")

FLAGS = ("addDeezerTopArtists", "addDeezerTopAlbumArtists", "addDeezerTopTrackArtists", "addRelatedArtists")


class Adder:
    def __init__(self, ctx: Context) -> None:
        self.ctx = ctx
        self.s = ctx.settings
        self.lidarr = ctx.lidarr
        self.deezer = Deezer(ctx.db)
        self.monitored = self.s.bool("autoArtistAdderMonitored", True)
        self.search_missing = self.s.bool("lidarrSearchForMissing", True)
        self.tag_id = self.lidarr.tag_id(EXTENDED_TAG, create=not ctx.dry_run)
        self.refresh_library()

    def refresh_library(self) -> None:
        self.artists = self.lidarr.artists()
        self.known_mbids = {a.get("foreignArtistId") for a in self.artists}
        self.known_deezer = {d for a in self.artists for d in deezer_ids(a)}

    def defaults(self) -> dict:
        roots = self.lidarr.root_folders()
        if not roots:
            raise FatalRunError("No root folder configured in Lidarr")
        r = roots[0]
        return {"rootFolderPath": r["path"], "qualityProfileId": r.get("defaultQualityProfileId"),
                "metadataProfileId": r.get("defaultMetadataProfileId")}

    def add_deezer_artist(self, deezer_id: str, label: str) -> None:
        deezer_id = str(deezer_id)
        if deezer_id in self.known_deezer:
            log.debug("%s :: Deezer artist %s already in Lidarr", label, deezer_id)
            self.ctx.stats.inc("already_in_lidarr")
            return
        info = self.deezer.artist(deezer_id) or {}
        name = info.get("name")
        if not name:
            log.warning("%s :: Deezer artist %s not found", label, deezer_id)
            return
        results = self.lidarr.get("/search", term=name) or []
        link_re = re.compile(rf"/artist/{deezer_id}(?:\D|$)")
        match = None
        for r in results:
            artist = r.get("artist")
            if artist and any(l.get("name") == "deezer" and link_re.search(l.get("url", ""))
                              for l in artist.get("links") or []):
                match = r
                break
        if not match:
            log.warning("%s :: %s: no MusicBrainz artist linked to https://deezer.com/artist/%s "
                        "(add the link on MusicBrainz to make it findable)", label, name, deezer_id)
            webhook(self.s, "ArtistError", f"Artist not found in Musicbrainz, please add "
                                           f"<https://deezer.com/artist/{deezer_id}> to the correct artist on Musicbrainz")
            self.ctx.stats.inc("no_musicbrainz_link")
            return
        mbid = match.get("foreignId") or match["artist"].get("foreignArtistId")
        if mbid in self.known_mbids:
            log.debug("%s :: %s already in Lidarr (%s)", label, name, mbid)
            self.ctx.stats.inc("already_in_lidarr")
            return
        excluded = {e.get("foreignId") for e in self.lidarr.get("/importlistexclusion") or []}
        if mbid in excluded:
            log.info("%s :: %s is on Lidarr's import list exclusion list, skipping", label, name)
            self.ctx.stats.inc("excluded")
            return
        artist_name = match["artist"].get("artistName") or name
        log.info("%s :: adding %s (%s)", label, artist_name, mbid)
        self.ctx.stats.inc("added")
        if self.ctx.dry_run:
            return
        self.lidarr.wait_idle()
        self.lidarr.post("/artist", {
            "artistName": artist_name, "foreignArtistId": mbid, "monitored": self.monitored,
            "monitor": "all", "tags": [self.tag_id] if self.tag_id is not None else [],
            "addOptions": {"searchForMissingAlbums": self.search_missing}, **self.defaults(),
        })
        self.known_mbids.add(mbid)
        self.known_deezer.add(deezer_id)

    def charts(self) -> None:
        limit = self.s.int("topLimit", 10)
        for flag, kind, label in (("addDeezerTopArtists", "artists", "Top Artists"),
                                  ("addDeezerTopAlbumArtists", "albums", "Top Album Artists"),
                                  ("addDeezerTopTrackArtists", "tracks", "Top Track Artists")):
            if not self.s.bool(flag):
                continue
            items = self.deezer.chart(kind, limit)
            ids = [i["id"] if kind == "artists" else (i.get("artist") or {}).get("id") for i in items]
            ids = list(dict.fromkeys(i for i in ids if i))
            log.info("Deezer %s: %d artists", label, len(ids))
            for n, did in enumerate(ids, 1):
                self.add_deezer_artist(did, f"{label} {n}/{len(ids)}")

    def related(self) -> None:
        per_artist = min(max(self.s.int("numberOfRelatedArtistsToAddPerArtist", 1), 1), 20)
        prevent_loop = self.s.bool("preventRelatedArtistsLoop", True)
        artists = list(self.artists)
        log.info("Adding up to %d related artists for each of %d Lidarr artists", per_artist, len(artists))
        for n, a in enumerate(artists, 1):
            label = f"Related {n}/{len(artists)} {a.get('artistName')}"
            if not a.get("monitored"):
                log.debug("%s :: not monitored, skipping", label)
                continue
            if prevent_loop and self.tag_id is not None and self.tag_id in (a.get("tags") or []):
                log.debug("%s :: was added automatically (%s tag), skipping", label, EXTENDED_TAG)
                continue
            for did in deezer_ids(a):
                for rel in self.deezer.related(did, per_artist)[:per_artist]:
                    self.add_deezer_artist(rel["id"], label)


def run(ctx: Context) -> None:
    adder = Adder(ctx)
    adder.charts()
    if ctx.settings.bool("addRelatedArtists"):
        adder.related()


SERVICE = Service(
    name="AutoArtistAdder",
    run=run,
    enabled=lambda s: any(s.bool(f) for f in FLAGS),
    disabled_hint="Set one of " + ", ".join(f'{f}="true"' for f in FLAGS),
    interval_key="autoArtistAdderInterval",
    default_interval="12h",
    summary_order=["added", "already_in_lidarr", "excluded", "no_musicbrainz_link"],
)


def main(argv=None) -> None:
    run_service(SERVICE, argv)


if __name__ == "__main__":
    main()
