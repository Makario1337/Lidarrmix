"""Small Lidarr v1 API client (one HTTP session, retries, readable waiting logs)."""
from __future__ import annotations

import logging
import time
from typing import Any, Iterator

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .config import ArrApp

log = logging.getLogger("lidarr")

VARIOUS_ARTISTS_MBID = "89ad4ac3-39f7-470e-963a-56509c546377"
EXTENDED_TAG = "arr-extended"
DOWNLOAD_CLIENT_NAME = "Arr-Extended"


class LidarrError(Exception):
    pass


class Lidarr:
    def __init__(self, app: ArrApp, timeout: float = 120) -> None:
        self.base = app.url.rstrip("/") + "/api/v1"
        self.timeout = timeout
        self.s = requests.Session()
        self.s.headers.update({"X-Api-Key": app.api_key, "Content-Type": "application/json"})
        retry = Retry(total=5, backoff_factor=1, status_forcelist=(502, 503, 504),
                      allowed_methods=None, raise_on_status=False)
        self.s.mount("http://", HTTPAdapter(max_retries=retry))
        self.s.mount("https://", HTTPAdapter(max_retries=retry))

    # ---- plumbing -----------------------------------------------------------
    def request(self, method: str, path: str, **kw) -> Any:
        kw.setdefault("timeout", self.timeout)
        r = self.s.request(method, self.base + path, **kw)
        if r.status_code >= 400:
            raise LidarrError(f"{method} {path} -> HTTP {r.status_code}: {r.text[:300]}")
        if not r.content:
            return None
        try:
            return r.json()
        except ValueError:
            return r.text

    def get(self, path: str, **params) -> Any:
        return self.request("GET", path, params=params or None)

    def post(self, path: str, body: Any) -> Any:
        return self.request("POST", path, json=body)

    def put(self, path: str, body: Any) -> Any:
        return self.request("PUT", path, json=body)

    def delete(self, path: str, **params) -> Any:
        return self.request("DELETE", path, params=params or None)

    # ---- status ------------------------------------------------------------
    def wait_ready(self, poll: float = 5) -> dict:
        """Block until Lidarr answers; log at most every 60s."""
        last_log = 0.0
        while True:
            try:
                status = self.get("/system/status")
                if isinstance(status, dict) and status.get("version"):
                    return status
            except (requests.RequestException, LidarrError) as e:
                err = e
            else:
                err = "unexpected response"
            if time.time() - last_log > 60:
                log.info("Waiting for Lidarr API at %s (%s)", self.base, err)
                last_log = time.time()
            time.sleep(poll)

    def running_commands(self) -> list[str]:
        return [c.get("name", "?") for c in self.get("/command") or [] if c.get("status") == "started"]

    def wait_idle(self, poll: float = 2, heartbeat: float = 60) -> None:
        """Wait until Lidarr has no running tasks (so imports don't collide)."""
        started = time.time()
        last_log = 0.0
        while True:
            busy = self.running_commands()
            if not busy:
                if last_log:
                    log.info("Lidarr is idle again (waited %ds)", time.time() - started)
                return
            if time.time() - last_log >= heartbeat:
                log.info("Lidarr busy (%s), waiting... %ds so far", ", ".join(sorted(set(busy))),
                         time.time() - started)
                last_log = time.time()
            time.sleep(poll)

    # ---- wanted / albums ---------------------------------------------------
    def wanted_pages(self, kind: str, sort_key: str, direction: str,
                     page_size: int = 250) -> Iterator[tuple[list[dict], int, int]]:
        """Yield (records, offset, totalRecords) page by page from /wanted/missing or /wanted/cutoff.

        Pages are fetched lazily, so the caller can start working after the first request.
        Records are small (no embedded artist); albums imported meanwhile shift later pages,
        anything skipped that way is picked up by the next run.
        """
        page = 1
        while True:
            data = self.get(f"/wanted/{kind}", page=page, pageSize=page_size,
                            sortKey=sort_key, sortDirection=direction, includeArtist="false")
            records = data.get("records") or []
            total = data.get("totalRecords", 0)
            yield records, (page - 1) * page_size, total
            if page * page_size >= total or not records:
                return
            page += 1

    def artist_albums(self, artist_id: int) -> list[dict]:
        return self.get("/album", artistId=artist_id) or []

    def album(self, album_id: int) -> dict:
        return self.get(f"/album/{album_id}")

    def artists(self) -> list[dict]:
        return self.get("/artist") or []

    def track_files(self, **params) -> list[dict]:
        return self.get("/trackFile", **params) or []

    def root_folders(self) -> list[dict]:
        return self.get("/rootFolder") or []

    def command(self, name: str, **body) -> Any:
        return self.post("/command", {"name": name, **body})

    # ---- tags / download client --------------------------------------------
    def tag_id(self, label: str = EXTENDED_TAG, create: bool = True) -> int | None:
        label = label.strip().lower()  # Lidarr stores tag labels in lowercase
        for t in self.get("/tag") or []:
            if (t.get("label") or "").lower() == label:
                return t["id"]
        if create:
            log.info("Creating tag '%s' in Lidarr", label)
            return self.post("/tag", {"label": label})["id"]
        return None

    def ensure_download_client(self, import_path: str) -> None:
        clients = self.get("/downloadclient") or []
        if any(c.get("name") == DOWNLOAD_CLIENT_NAME for c in clients):
            return
        self.tag_id()
        log.info("Adding '%s' Usenet Blackhole download client (%s)", DOWNLOAD_CLIENT_NAME, import_path)
        self.post("/downloadclient", {
            "enable": True, "protocol": "usenet", "priority": 10,
            "removeCompletedDownloads": True, "removeFailedDownloads": True,
            "name": DOWNLOAD_CLIENT_NAME,
            "fields": [{"name": "nzbFolder", "value": import_path},
                       {"name": "watchFolder", "value": import_path}],
            "implementationName": "Usenet Blackhole", "implementation": "UsenetBlackhole",
            "configContract": "UsenetBlackholeSettings", "tags": [],
        })


def deezer_ids(artist: dict) -> list[str]:
    """Deezer artist ids from a Lidarr artist's links (e.g. https://www.deezer.com/artist/27)."""
    ids: list[str] = []
    for link in artist.get("links") or []:
        if link.get("name") == "deezer":
            digits = "".join(ch if ch.isdigit() else " " for ch in link.get("url", "")).split()
            for d in digits:
                if d not in ids:
                    ids.append(d)
    return ids
