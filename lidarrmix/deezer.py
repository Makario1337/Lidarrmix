"""Deezer public API client with rate limiting and an SQLite-backed album cache."""
from __future__ import annotations

import logging
import threading
import time
from typing import Any

import requests

from .db import DB

log = logging.getLogger("deezer")

API = "https://api.deezer.com"
ALBUM_CACHE_TTL = 30 * 86400  # album info rarely changes; was cached forever before
RETRY_CODES = {4, 700}        # 4 = quota exceeded, 700 = service busy


class DeezerError(Exception):
    pass


class RateLimiter:
    """Deezer allows ~50 requests / 5 seconds; stay below with a fixed spacing."""

    def __init__(self, min_interval: float = 0.12) -> None:
        self.min_interval = min_interval
        self._next = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            if now < self._next:
                time.sleep(self._next - now)
            self._next = max(now, self._next) + self.min_interval


class Deezer:
    def __init__(self, db: DB | None = None, timeout: float = 30) -> None:
        self.db = db
        self.timeout = timeout
        self.s = requests.Session()
        self.s.headers["User-Agent"] = "lidarrmix"
        self.limiter = RateLimiter()
        self._artist_albums: dict[str, list[dict]] = {}  # per-run memory cache

    def get(self, path: str, **params) -> Any | None:
        """GET with retries. Returns parsed JSON, or None if Deezer reports an error."""
        url = path if path.startswith("http") else API + path
        delay = 2.0
        for attempt in range(1, 7):
            self.limiter.wait()
            try:
                r = self.s.get(url, params=params or None, timeout=self.timeout)
                data = r.json()
            except (requests.RequestException, ValueError) as e:
                log.debug("Deezer request failed (%s), attempt %d: %s", url, attempt, e)
                time.sleep(delay)
                delay = min(delay * 2, 60)
                continue
            if isinstance(data, dict) and "error" in data:
                err = data["error"] if isinstance(data["error"], dict) else {"message": data["error"]}
                if err.get("code") in RETRY_CODES:
                    log.debug("Deezer quota/busy (%s), backing off %.0fs", err.get("message"), delay)
                    time.sleep(delay)
                    delay = min(delay * 2, 60)
                    continue
                log.debug("Deezer error for %s: %s", url, err)
                return None
            return data
        raise DeezerError(f"Deezer API unavailable after retries: {url}")

    def reset_run_cache(self) -> None:
        self._artist_albums.clear()

    def artist_albums(self, artist_id: str) -> list[dict]:
        """All albums of an artist (cached in memory for the current run only)."""
        if artist_id not in self._artist_albums:
            albums: list[dict] = []
            data = self.get(f"/artist/{artist_id}/albums", limit=1000)
            while data:
                # keep only the fields we need, the run cache can hold thousands of artists
                albums.extend({"id": a.get("id"), "title": a.get("title"),
                               "explicit_lyrics": a.get("explicit_lyrics")} for a in data.get("data") or [])
                nxt = data.get("next")
                data = self.get(nxt) if nxt else None
            self._artist_albums[artist_id] = albums
        return self._artist_albums[artist_id]

    def album(self, album_id: str | int) -> dict | None:
        key = f"deezer:album:{album_id}"
        if self.db:
            cached = self.db.cache_get(key, ALBUM_CACHE_TTL)
            if cached is not None:
                return cached
        data = self.get(f"/album/{album_id}")
        if data and self.db:
            # keep only what we use; full album json (with tracks) is large
            slim = {k: data.get(k) for k in ("id", "title", "nb_tracks", "explicit_lyrics", "release_date")}
            self.db.cache_put(key, slim)
            return slim
        return data

    def search_albums(self, title: str, artist: str | None = None, limit: int = 20) -> list[dict]:
        q = f'artist:"{artist}" album:"{title}"' if artist else f'album:"{title}"'
        data = self.get("/search", q=q, strict="on", limit=limit)
        results = (data or {}).get("data") or []
        if not results:
            # Deezer's field index misses some (often newer) artists entirely, while the
            # plain-text search still finds them. Callers filter by title distance and
            # track count, so the looser query cannot cause a wrong match on its own.
            q = f"{artist} {title}" if artist else title
            data = self.get("/search", q=q, limit=limit)
            results = (data or {}).get("data") or []
            if results:
                log.debug("Deezer field search empty, plain search for '%s' found %d", q, len(results))
        return results

    def artist(self, artist_id: str | int) -> dict | None:
        return self.get(f"/artist/{artist_id}")

    def related(self, artist_id: str | int, limit: int) -> list[dict]:
        data = self.get(f"/artist/{artist_id}/related", limit=limit)
        items = (data or {}).get("data") or []
        return sorted(items, key=lambda a: a.get("nb_fan") or 0, reverse=True)

    def chart(self, kind: str, limit: int) -> list[dict]:
        """kind: artists | albums | tracks"""
        data = self.get(f"/chart/0/{kind}", limit=limit)
        return (data or {}).get("data") or []
