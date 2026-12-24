"""Audio search/download flow against fake Lidarr + Deezer clients."""
import datetime as dt
import logging
from pathlib import Path

import pytest

from lidarrmix import config
from lidarrmix.audio import AudioRun
from lidarrmix.config import Settings
from lidarrmix.db import DB
from lidarrmix.log import RunStats
from lidarrmix.runner import Context

TODAY = dt.date.today()


def album(title="The Album", days_old=400, tracks=(10, 12), artist_mbid="mb-artist", deezer=("27",),
          releases=None):
    return {
        "id": 1, "title": title, "albumType": "Album", "foreignAlbumId": "mb-album",
        "releaseDate": (TODAY - dt.timedelta(days=days_old)).isoformat() + "T00:00:00Z",
        "releases": releases or [{"title": title, "disambiguation": "", "trackCount": t} for t in tracks],
        "artist": {"artistName": "Some Artist", "foreignArtistId": artist_mbid,
                   "path": "/music/Some-Artist (US)",
                   "links": [{"name": "deezer", "url": f"https://www.deezer.com/artist/{d}"} for d in deezer]},
    }


class FakeLidarr:
    def __init__(self, albums, artists=None, tags=None):
        self.albums = {a["id"]: a for a in albums}
        self.commands = []
        self._artists = artists or []
        self.tags = dict(tags or {})
        self.processed = []

    def tag_id(self, label, create=True):
        if label not in self.tags and create:
            self.tags[label] = len(self.tags) + 100
        return self.tags.get(label)

    def album(self, i):
        self.processed.append(i)
        return self.albums[i]
    def wait_idle(self): pass
    def root_folders(self): return [{"path": "/music"}]
    def ensure_download_client(self, p): pass
    def artists(self): return self._artists
    def command(self, name, **kw): self.commands.append((name, kw))

    def wanted_pages(self, kind, *a, page_size=2):
        recs = [{"id": i, "artistId": a.get("artistId", 1)} for i, a in self.albums.items()
                if a.get("kind", "missing") == kind]
        for off in range(0, max(len(recs), 1), page_size):
            yield recs[off:off + page_size], off, len(recs)

    def artist_albums(self, artist_id):
        return [{"id": i, "monitored": True, "releaseDate": a["releaseDate"],
                 "statistics": {"trackFileCount": a.get("files", 0 if a.get("kind", "missing") == "missing" else 10),
                                "totalTrackCount": 10}}
                for i, a in self.albums.items() if a.get("artistId", 1) == artist_id]


class FakeDeezer:
    def __init__(self, artist_albums=None, albums=None, search=None):
        self._artist_albums = artist_albums or {}
        self._albums = albums or {}
        self._search = search or []
        self.searches = []

    def artist_albums(self, a): return self._artist_albums.get(a, [])
    def album(self, i): return self._albums.get(i)
    def reset_run_cache(self): pass

    def search_albums(self, title, artist=None):
        self.searches.append((title, artist))
        return self._search


@pytest.fixture
def make_run(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_ROOT", tmp_path)
    monkeypatch.setattr(config, "EXTENDED_DIR", tmp_path / "extended")
    monkeypatch.setattr(config, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(config, "XDG_DIR", tmp_path / "xdg")

    def make(albums, deezer, dry_run=True, artists=None, tags=None, **conf):
        base = {"downloadPath": str(tmp_path / "dl"), "importPath": str(tmp_path / "import"),
                "arlToken": "abc", "audioLyricType": "both", "matchDistance": "3"}
        base.update({k: str(v) for k, v in conf.items()})
        ctx = Context("Audio", Settings(base), FakeLidarr(albums, artists, tags), DB(tmp_path / "t.db"),
                      logging.getLogger("t"), dry_run=dry_run, stats=RunStats())
        run = AudioRun(ctx)
        run.deezer = deezer
        return run
    return make


def test_artist_search_match(make_run):
    dz = FakeDeezer(artist_albums={"27": [{"id": 5, "title": "The Album (Deluxe)", "explicit_lyrics": True},
                                          {"id": 6, "title": "The Album", "explicit_lyrics": True}]},
                    albums={5: {"nb_tracks": 20, "explicit_lyrics": True, "release_date": "2020-01-01"},
                            6: {"nb_tracks": 11, "explicit_lyrics": True, "release_date": "2020-01-01"}})
    run = make_run([album()], dz)
    run.run()
    assert run.stats.counts["dry_run_matches"] == 1
    assert run.stats.counts.get("not_found", 0) == 0
    assert dz.searches == []  # matched before fuzzy search


def test_clean_pass_used_when_no_explicit(make_run):
    dz = FakeDeezer(artist_albums={"27": [{"id": 6, "title": "The Album", "explicit_lyrics": False}]},
                    albums={6: {"nb_tracks": 10, "explicit_lyrics": False, "release_date": "2020"}})
    run = make_run([album()], dz)
    run.run()
    assert run.stats.counts["dry_run_matches"] == 1
    assert len(dz.searches) == 1  # fuzzy search tried in the explicit pass first


def test_not_found_is_marked_unless_new(make_run):
    dz = FakeDeezer()
    run = make_run([album(days_old=400)], dz, dry_run=False)
    run.run()
    assert run.db.notfound_ids() == {1}

    run2 = make_run([album(days_old=3)], FakeDeezer(), dry_run=False)
    run2.db.clear_notfound()
    run2.run()
    assert run2.db.notfound_ids() == set()
    assert run2.stats.counts["not_found"] == 1


def test_unreleased_skipped(make_run):
    run = make_run([album(days_old=-10)], FakeDeezer())
    run.run()
    assert run.stats.counts["unreleased"] == 1 and run.stats.counts.get("searched", 0) == 0


def test_various_artists_fuzzy_only_without_artist(make_run):
    dz = FakeDeezer(search=[{"album": {"id": 9, "title": "Hits 2020"}}],
                    albums={9: {"nb_tracks": 10, "explicit_lyrics": True, "release_date": "2020"}})
    run = make_run([album(title="Hits 2020", artist_mbid="89ad4ac3-39f7-470e-963a-56509c546377")], dz)
    run.run()
    assert dz.searches[0] == ("Hits 2020", None)
    assert run.stats.counts["dry_run_matches"] == 1


def test_track_count_and_distance_reject(make_run):
    dz = FakeDeezer(artist_albums={"27": [{"id": 5, "title": "Completely Different", "explicit_lyrics": True},
                                          {"id": 6, "title": "The Album", "explicit_lyrics": True}]},
                    albums={5: {"nb_tracks": 10}, 6: {"nb_tracks": 30, "explicit_lyrics": True}})
    run = make_run([album()], dz)
    run.run()
    assert run.stats.counts["not_found"] == 1


def test_missing_deezer_link_reported_once(make_run, tmp_path):
    run = make_run([album(deezer=())], FakeDeezer(), dry_run=False)
    run.run()
    run.run()
    report = (tmp_path / "logs" / "deezer-artist-id-not-found.txt").read_text()
    assert report.count("mb-artist") == 1


def test_download_moves_to_import_and_notifies(make_run, tmp_path, monkeypatch):
    dz = FakeDeezer(artist_albums={"27": [{"id": 6, "title": "The Album", "explicit_lyrics": True}]},
                    albums={6: {"nb_tracks": 10, "explicit_lyrics": True, "release_date": "2021-05-01"}})
    run = make_run([album()], dz, dry_run=False)

    def fake_fetch(dz_id):
        sub = run.cfg.incomplete / "nested"
        sub.mkdir(parents=True, exist_ok=True)
        for i in range(10):
            (sub / f"{i:02d} - Track.mp3").write_bytes(b"x")
        return 0, []
    monkeypatch.setattr(run, "fetch", fake_fetch)
    run.run()
    target = tmp_path / "import" / "Some Artist-The Album (2021)"
    assert len(list(target.glob("*.mp3"))) == 10
    assert run.ctx.lidarr.commands == [("DownloadedAlbumsScan", {"path": str(target)})]
    assert run.db.download_status("deezer", "6") == "downloaded"
    assert run.stats.counts["imported"] == 1


def test_incomplete_download_marked_failed(make_run, monkeypatch):
    dz = FakeDeezer(artist_albums={"27": [{"id": 6, "title": "The Album", "explicit_lyrics": True}]},
                    albums={6: {"nb_tracks": 10, "explicit_lyrics": True, "release_date": "2021"}})
    run = make_run([album()], dz, dry_run=False)
    calls = []

    def fake_fetch(dz_id):
        calls.append(dz_id)
        (run.cfg.incomplete / "01.mp3").write_bytes(b"x")
        return 1, ["error"]
    monkeypatch.setattr(run, "fetch", fake_fetch)
    run.run()
    assert len(calls) == 2  # one retry
    assert run.db.download_status("deezer", "6") == "failed"
    assert run.stats.counts["failed"] == 1


@pytest.mark.parametrize("conf,msg", [
    ({"audioFormat": "native", "audioBitrate": "192"}, "audioBitrate"),
    ({"audioFormat": "mp3", "audioBitrate": "high"}, "number"),
    ({"audioFormat": "wav"}, "audioFormat"),
    ({"dlClientSource": "tidal"}, "Tidal"),
])
def test_invalid_settings(make_run, conf, msg):
    from lidarrmix.config import ConfigError
    with pytest.raises(ConfigError, match=msg):
        make_run([album()], FakeDeezer(), **conf)


def test_alac_does_not_need_bitrate(make_run):
    run = make_run([album()], FakeDeezer(), audioFormat="alac", audioBitrate="lossless")
    assert run.cfg.deemix_quality == "flac"


def test_client_timeout_kills_silent_hang(make_run):
    import time
    run = make_run([album()], FakeDeezer())
    t = time.monotonic()
    rc, tail = run.run_client(["sh", "-c", "sleep 30; echo never"], 1)
    assert time.monotonic() - t < 5
    assert rc != 0 and "timeout" in tail[-1]


def test_client_output_captured(make_run):
    run = make_run([album()], FakeDeezer())
    rc, tail = run.run_client(["sh", "-c", "echo one; echo two; exit 3"], 10)
    assert rc == 3 and tail == ["one", "two"]


def test_dry_run_leaves_running_download_alone(make_run):
    run = make_run([album()], FakeDeezer(), dry_run=True)
    run.cfg.incomplete.mkdir(parents=True)
    (run.cfg.incomplete / "in-progress.flac").write_bytes(b"x")
    run.db.mark_notfound(99, "a", "b")
    run.db.execute("UPDATE notfound SET ts = 0")
    run.run()
    assert (run.cfg.incomplete / "in-progress.flac").exists()
    assert run.db.notfound_ids() == {99}  # expired entry not purged in dry run


def _albums(spec):
    """spec: list of (album id, artist id, kind)"""
    out = []
    for aid, artist, kind in spec:
        a = album(title=f"Album {aid}")
        a.update(id=aid, artistId=artist, kind=kind)
        out.append(a)
    return out


def test_priority_tag_moves_artists_to_top(make_run):
    albums = _albums([(1, 10, "missing"), (2, 20, "missing"), (3, 10, "cutoff"), (4, 20, "cutoff")])
    artists = [{"id": 10, "tags": [], "monitored": True}, {"id": 20, "tags": [7], "monitored": True}]
    run = make_run(albums, FakeDeezer(), artists=artists, tags={"lidarrmix-priority": 7})
    run.run()
    # priority missing first, then the normal pass (priority cutoff keeps its normal place)
    assert run.ctx.lidarr.processed == [2, 1, 3, 4]


def test_priority_skips_unmonitored_artist_and_notfound(make_run):
    albums = _albums([(1, 20, "missing"), (2, 20, "missing"), (3, 30, "missing")])
    artists = [{"id": 20, "tags": [7], "monitored": True}, {"id": 30, "tags": [7], "monitored": False}]
    run = make_run(albums, FakeDeezer(), artists=artists, tags={"lidarrmix-priority": 7})
    run.db.mark_notfound(1, "a", "b")
    run.run()
    assert run.ctx.lidarr.processed[0] == 2      # priority pass: only album 2
    assert 1 not in run.ctx.lidarr.processed     # not found recently
    assert run.ctx.lidarr.processed.count(2) == 1  # not searched twice


def test_pages_processed_as_they_arrive(make_run):
    albums = _albums([(i, 10, "missing") for i in range(1, 6)])
    run = make_run(albums, FakeDeezer())
    fetched = []
    orig = run.lidarr.wanted_pages

    def spy(*a, **kw):
        for page in orig(*a, **kw):
            fetched.append((len(run.ctx.lidarr.processed), [r["id"] for r in page[0]]))
            yield page
    run.lidarr.wanted_pages = spy
    run.run()
    # page 2 is only requested after page 1 was searched
    assert fetched[:2] == [(0, [1, 2]), (2, [3, 4])]


def test_only_tag_limits_search(make_run):
    albums = _albums([(1, 10, "cutoff"), (2, 20, "missing"), (3, 20, "cutoff")])
    artists = [{"id": 10, "tags": [], "monitored": True}, {"id": 20, "tags": [5], "monitored": True}]
    run = make_run(albums, FakeDeezer(), artists=artists, tags={"only-me": 5}, audioOnlyTag="only-me")
    prefixes = []
    orig = run.process_album
    run.process_album = lambda aid, prefix: prefixes.append(prefix) or orig(aid, prefix)
    run.run()
    assert run.ctx.lidarr.processed == [2, 3]
    # counters show only the tagged artists' albums, not the whole wanted list
    assert prefixes == ["[missing 1/1]", "[cutoff 1/1]"]
    assert run.stats.counts["skipped_untagged"] == 1  # untagged cutoff album 1


def test_only_tag_counter_excludes_skipped(make_run):
    albums = _albums([(1, 20, "missing"), (2, 20, "missing"), (3, 20, "missing")])
    artists = [{"id": 20, "tags": [5], "monitored": True}]
    run = make_run(albums, FakeDeezer(), artists=artists, tags={"only-me": 5}, audioOnlyTag="only-me")
    run.db.mark_notfound(2, "", "")
    prefixes = []
    orig = run.process_album
    run.process_album = lambda aid, prefix: prefixes.append(prefix) or orig(aid, prefix)
    run.run()
    assert prefixes == ["[missing 1/2]", "[missing 2/2]"]


def test_album_not_downloaded_again_when_lidarr_did_not_import(make_run, monkeypatch):
    dz = FakeDeezer(artist_albums={"27": [{"id": 6, "title": "The Album", "explicit_lyrics": True},
                                          {"id": 7, "title": "The Album", "explicit_lyrics": False}]},
                    albums={6: {"nb_tracks": 10, "explicit_lyrics": True, "release_date": "2021"},
                            7: {"nb_tracks": 10, "explicit_lyrics": False, "release_date": "2021"}})
    run = make_run([album()], dz, dry_run=False)
    calls = []
    monkeypatch.setattr(run, "download", lambda dz_id, *a: calls.append(dz_id) or
                        run.db.mark_handed_off(run.album["id"], dz_id) or True)
    run.run()
    assert calls == ["6"]
    # restart: the album is still wanted (Lidarr refused the import) -> no other edition downloaded
    run2 = make_run([album()], dz, dry_run=False)
    monkeypatch.setattr(run2, "download", lambda dz_id, *a: calls.append(dz_id) or True)
    run2.run()
    assert calls == ["6"]
    assert run2.stats.counts["skipped_not_imported"] == 1


def test_only_tag_without_tagged_artists_searches_nothing(make_run):
    run = make_run(_albums([(1, 10, "missing")]), FakeDeezer(), artists=[{"id": 10, "tags": []}],
                   audioOnlyTag="only-me", dry_run=False)
    run.run()
    assert run.ctx.lidarr.processed == []
    assert "only-me" in run.ctx.lidarr.tags  # created so the user can assign it


def test_tags_not_created_in_dry_run(make_run):
    run = make_run(_albums([(1, 10, "missing")]), FakeDeezer(), audioOnlyTag="only-me", dry_run=True)
    run.run()
    assert run.ctx.lidarr.tags == {}


def test_failed_downloads_retried_after_days(make_run, monkeypatch):
    import time as _t
    dz = FakeDeezer(artist_albums={"27": [{"id": 6, "title": "The Album", "explicit_lyrics": True}]},
                    albums={6: {"nb_tracks": 10, "explicit_lyrics": True, "release_date": "2021"}})
    run = make_run([album()], dz, dry_run=False, retryFailedDownloads="180")
    run.db.mark_download("deezer", "6", "failed")
    run.db.mark_download("deezer", "7", "failed")
    run.db.execute("UPDATE download_history SET ts=? WHERE album_id='6'", (int(_t.time()) - 200 * 86400,))
    calls = []
    monkeypatch.setattr(run, "fetch", lambda i: calls.append(i) or (1, []))
    run.run()
    assert calls == ["6", "6"]                     # old failure retried (2 attempts)
    assert run.db.download_status("deezer", "7") == "failed"  # recent failure kept


def test_failed_downloads_never_retried_with_zero(make_run, monkeypatch):
    import time as _t
    dz = FakeDeezer(artist_albums={"27": [{"id": 6, "title": "The Album", "explicit_lyrics": True}]},
                    albums={6: {"nb_tracks": 10, "explicit_lyrics": True, "release_date": "2021"}})
    run = make_run([album()], dz, dry_run=False, retryFailedDownloads="0")
    run.db.mark_download("deezer", "6", "failed")
    run.db.execute("UPDATE download_history SET ts=0")
    calls = []
    monkeypatch.setattr(run, "fetch", lambda i: calls.append(i) or (1, []))
    run.run()
    assert calls == []


def test_partially_imported_album_counts_as_missing(make_run):
    albums = _albums([(1, 20, "missing"), (2, 20, "missing"), (3, 20, "missing")])
    albums[1]["files"] = 4   # partially imported: still on Lidarr's missing list
    albums[2]["files"] = 10  # complete
    artists = [{"id": 20, "tags": [5], "monitored": True}]
    run = make_run(albums, FakeDeezer(), artists=artists, tags={"only-me": 5}, audioOnlyTag="only-me")
    run.run()
    assert sorted(run.ctx.lidarr.processed) == [1, 2]


def _single_run(make_run, tol=None):
    a = album(tracks=(2,))
    a["albumType"] = "Single"
    dz = FakeDeezer(artist_albums={"27": [{"id": 6, "title": "The Album", "explicit_lyrics": False}]},
                    albums={6: {"nb_tracks": 1, "explicit_lyrics": False, "release_date": "2026"}})
    conf = {} if tol is None else {"singleTrackTolerance": tol}
    return make_run([a], dz, **conf)


def test_single_with_one_track_less_matches_with_tolerance(make_run):
    run = _single_run(make_run, "1")
    run.run()
    assert run.stats.counts["dry_run_matches"] == 1


def test_single_requires_exact_count_by_default(make_run):
    run = _single_run(make_run)
    run.run()
    assert run.stats.counts["not_found"] == 1


def test_album_type_album_keeps_exact_count(make_run):
    dz = FakeDeezer(artist_albums={"27": [{"id": 6, "title": "The Album", "explicit_lyrics": False}]},
                    albums={6: {"nb_tracks": 9, "explicit_lyrics": False, "release_date": "2026"}})
    run = make_run([album(tracks=(10,))], dz)
    run.run()
    assert run.stats.counts["not_found"] == 1
