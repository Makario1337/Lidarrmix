import hashlib
import logging
from urllib.parse import parse_qs, urlparse

import pytest

from lidarrmix import autoconfig, media_servers
from lidarrmix.config import Settings
from lidarrmix.log import RunStats
from lidarrmix.runner import Context


class Resp:
    def __init__(self, status=200, content=b"", json=None):
        self.status_code, self.content, self._json = status, content, json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise media_servers.requests.HTTPError(str(self.status_code))

    def json(self):
        return self._json


@pytest.fixture
def http(monkeypatch):
    calls = []
    plex_xml = (b'<MediaContainer><Directory type="artist" key="3" title="Music">'
                b'<Location path="/data/music"/></Directory>'
                b'<Directory type="movie" key="1"><Location path="/data/music"/></Directory></MediaContainer>')

    def get(url, params=None, **kw):
        calls.append(("GET", url, params, kw))
        if url.endswith("/library/sections"):
            return Resp(content=plex_xml)
        if "/rest/startScan" in url:
            return Resp(json={"subsonic-response": {"status": "ok"}})
        return Resp()

    def post(url, **kw):
        calls.append(("POST", url, None, kw))
        return Resp(204)

    monkeypatch.setattr(media_servers.requests, "get", get)
    monkeypatch.setattr(media_servers.requests, "post", post)
    return calls


@pytest.mark.parametrize("path,mapping,expected", [
    ("/music/Artist", "/music:/data/music", "/data/music/Artist"),
    ("/music/Artist/", "", "/music/Artist"),
    ("/musicals/A", "/music:/x", "/musicals/A"),
    ("/b/A", "/a:/x; /b/:/y/", "/y/A"),
])
def test_map_path(path, mapping, expected):
    assert media_servers.map_path(path, mapping) == expected


def test_notify_all(http):
    s = Settings({"plexUrl": "http://plex:32400/", "plexToken": "pt",
                  "jellyfinUrl": "http://jf:8096", "jellyfinApiKey": "jk",
                  "embyUrl": "http://emby:8096", "embyApiKey": "ek",
                  "navidromeUrl": "http://nd:4533", "navidromeUser": "u", "navidromePassword": "pw",
                  "mediaServerPathMap": "/music:/data/music"})
    results = media_servers.notify_all(s, "/music/Some Artist")
    assert [(r.server, r.ok) for r in results] == [("Plex", True), ("Jellyfin", True), ("Emby", True),
                                                   ("Navidrome", True)]
    refresh = [c for c in http if c[1].endswith("/library/sections/3/refresh")]
    assert refresh[0][2]["path"] == "/data/music/Some Artist"
    jf = next(c for c in http if c[1] == "http://jf:8096/Library/Media/Updated")
    assert jf[3]["json"] == {"Updates": [{"Path": "/data/music/Some Artist", "UpdateType": "Modified"}]}
    assert jf[3]["headers"] == {"Authorization": 'MediaBrowser Token="jk"'}
    emby = next(c for c in http if c[1] == "http://emby:8096/Library/Media/Updated")
    assert emby[3]["headers"] == {"X-Emby-Token": "ek"}
    nd = next(c for c in http if "/rest/startScan" in c[1])[2]
    assert nd["t"] == hashlib.md5(("pw" + nd["s"]).encode()).hexdigest()


def test_plex_library_not_found(http):
    s = Settings({"plexUrl": "http://plex:32400", "plexToken": "pt"})
    [r] = media_servers.notify_all(s, "/elsewhere/Artist")
    assert not r.ok and "no Plex music library" in r.message


def test_nothing_configured():
    assert media_servers.notify_all(Settings({}), "/music/A") == []


# ---------------------------------------------------------------- autoconfig custom scripts
class FakeLidarr:
    def __init__(self, existing):
        self.existing = existing
        self.posted, self.put_calls = [], []

    def get(self, path):
        return self.existing

    def post(self, path, body):
        self.posted.append(body)

    def put(self, path, body):
        self.put_calls.append((path, body))


def test_custom_scripts_added_and_old_bash_entries_migrated(tmp_path, monkeypatch):
    for exe, _ in autoconfig.CUSTOM_SCRIPTS.values():
        (tmp_path / exe).touch()
    monkeypatch.setattr(autoconfig, "BIN", str(tmp_path))
    existing = [
        {"id": 7, "name": "PlexNotify.bash",
         "fields": [{"name": "path", "value": "/config/extended/PlexNotify.bash"}, {"name": "arguments"}]},
        {"id": 8, "name": "LyricExtractor",
         "fields": [{"name": "path", "value": str(tmp_path / "lidarrmix-lyricextractor")}]},
    ]
    lidarr = FakeLidarr(existing)
    ctx = Context("AutoConfig", Settings({}), lidarr, None, logging.getLogger("t"), stats=RunStats())
    autoconfig.configure_custom_scripts(ctx)
    assert [p for p, _ in lidarr.put_calls] == ["/notification/7"]
    body = lidarr.put_calls[0][1]
    assert body["name"] == "MediaServerNotify"
    assert body["fields"][0]["value"] == str(tmp_path / "lidarrmix-mediaservernotify")
    assert sorted(b["name"] for b in lidarr.posted) == ["ArtworkExtractor", "BeetsTagger"]
