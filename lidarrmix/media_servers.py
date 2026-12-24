"""Tell media servers about newly imported music: Plex, Jellyfin, Emby, Navidrome.

Each server is used when its URL + credentials are set in extended.conf.
mediaServerPathMap="/music:/data/music" rewrites Lidarr paths to the path the
media server sees (several mappings separated by ';').
"""
from __future__ import annotations

import hashlib
import logging
import secrets
import xml.etree.ElementTree as ET
from dataclasses import dataclass

import requests

from .config import Settings

log = logging.getLogger("MediaServerNotify")
TIMEOUT = 20


@dataclass
class Result:
    server: str
    ok: bool
    message: str


def map_path(path: str, mapping: str) -> str:
    """'/music:/data/music;/x:/y' -> first matching prefix is replaced."""
    path = path.rstrip("/")
    for pair in filter(None, (p.strip() for p in mapping.split(";"))):
        src, sep, dst = pair.partition(":")
        if not sep:
            continue
        src, dst = src.rstrip("/"), dst.rstrip("/")
        if path == src or path.startswith(src + "/"):
            return dst + path[len(src):]
    return path


def plex(url: str, token: str, path: str) -> Result:
    r = requests.get(f"{url}/library/sections", params={"X-Plex-Token": token}, timeout=TIMEOUT)
    r.raise_for_status()
    root = ET.fromstring(r.content)
    hits = []
    for d in root.iter("Directory"):
        if d.get("type") != "artist":
            continue
        for loc in d.iter("Location"):
            lib = (loc.get("path") or "").rstrip("/")
            if lib and (path == lib or path.startswith(lib + "/")):
                requests.get(f"{url}/library/sections/{d.get('key')}/refresh",
                             params={"path": path, "X-Plex-Token": token}, timeout=TIMEOUT).raise_for_status()
                hits.append(d.get("title") or d.get("key"))
    if not hits:
        return Result("Plex", False, f"no Plex music library contains {path} (check mediaServerPathMap)")
    return Result("Plex", True, f"scan of {path} requested in library {', '.join(hits)}")


def _media_updated(name: str, url: str, headers: dict, path: str) -> Result:
    r = requests.post(f"{url}/Library/Media/Updated", headers=headers, timeout=TIMEOUT,
                      json={"Updates": [{"Path": path, "UpdateType": "Modified"}]})
    r.raise_for_status()
    return Result(name, True, f"notified about {path}")


def jellyfin(url: str, api_key: str, path: str) -> Result:
    return _media_updated("Jellyfin", url, {"Authorization": f'MediaBrowser Token="{api_key}"'}, path)


def emby(url: str, api_key: str, path: str) -> Result:
    return _media_updated("Emby", url, {"X-Emby-Token": api_key}, path)


def navidrome(url: str, user: str, password: str) -> Result:
    """Subsonic API startScan (Navidrome scans incrementally, so this is cheap)."""
    salt = secrets.token_hex(6)
    params = {"u": user, "t": hashlib.md5((password + salt).encode()).hexdigest(), "s": salt,
              "v": "1.16.1", "c": "lidarrmix", "f": "json"}
    r = requests.get(f"{url}/rest/startScan", params=params, timeout=TIMEOUT)
    r.raise_for_status()
    resp = (r.json() or {}).get("subsonic-response") or {}
    if resp.get("status") != "ok":
        return Result("Navidrome", False, f"scan refused: {(resp.get('error') or {}).get('message', resp)}")
    return Result("Navidrome", True, "library scan started")


def notify_all(s: Settings, artist_path: str) -> list[Result]:
    path = map_path(artist_path, s.str("mediaServerPathMap"))
    jobs = []
    if s.str("plexUrl") and s.str("plexToken"):
        jobs.append(("Plex", lambda: plex(s.str("plexUrl").rstrip("/"), s.str("plexToken"), path)))
    if s.str("jellyfinUrl") and s.str("jellyfinApiKey"):
        jobs.append(("Jellyfin", lambda: jellyfin(s.str("jellyfinUrl").rstrip("/"), s.str("jellyfinApiKey"), path)))
    if s.str("embyUrl") and s.str("embyApiKey"):
        jobs.append(("Emby", lambda: emby(s.str("embyUrl").rstrip("/"), s.str("embyApiKey"), path)))
    if s.str("navidromeUrl") and s.str("navidromeUser"):
        jobs.append(("Navidrome", lambda: navidrome(s.str("navidromeUrl").rstrip("/"), s.str("navidromeUser"),
                                                    s.str("navidromePassword"))))
    results = []
    for name, job in jobs:
        try:
            results.append(job())
        except (requests.RequestException, ET.ParseError, ValueError) as e:
            results.append(Result(name, False, f"request failed: {e}"))
    return results
