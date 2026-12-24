"""QueueCleaner: removes queue items that will never import (failed / stalled /
completed-with-warning) and blocklists them so Lidarr searches again."""
from __future__ import annotations

import logging

from .runner import Context, Service, main as run_service

log = logging.getLogger("QueueCleaner")


def stuck(item: dict) -> bool:
    status = (item.get("status") or "").lower()
    tracked = (item.get("trackedDownloadStatus") or "").lower()
    return status in ("failed", "stalled") or (status == "completed" and tracked == "warning")


def run(ctx: Context) -> None:
    change_category = ctx.settings.bool("enableChangeCategory", False)
    data = ctx.lidarr.get("/queue", page=1, pageSize=1000, sortDirection="descending", sortKey="progress",
                          includeUnknownArtistItems="true") or {}
    records = data.get("records") or []
    todo = [r for r in records if stuck(r)]
    ctx.stats.inc("in_queue", len(records))
    if not todo:
        log.info("%d items in queue, nothing to clean up", len(records))
        return
    for item in todo:
        title = item.get("title") or item.get("id")
        reason = item.get("status")
        msgs = [m for s in item.get("statusMessages") or [] for m in s.get("messages") or []]
        params = {"removeFromClient": "true", "blocklist": "true"}
        if change_category and item.get("protocol") == "torrent":
            params = {"removeFromClient": "false", "blocklist": "true", "changeCategory": "true"}
            action = "changing category (torrent kept seeding)"
        else:
            action = "removing"
        log.info("%s (%s%s) :: %s and blocklisting", title, reason, f": {msgs[0]}" if msgs else "", action)
        if ctx.dry_run:
            continue
        try:
            ctx.lidarr.delete(f"/queue/{item['id']}", **params)
            ctx.stats.inc("removed")
        except Exception as e:
            log.error("%s :: removal failed: %s", title, e)
            ctx.stats.inc("errors")


SERVICE = Service(
    name="QueueCleaner",
    run=run,
    enabled=lambda s: s.bool("enableQueueCleaner"),
    disabled_hint='Set enableQueueCleaner="true"',
    interval_key="queueCleanerScriptInterval",
    default_interval="15m",
    summary_order=["in_queue", "removed", "errors"],
)


def main(argv=None) -> None:
    run_service(SERVICE, argv)


if __name__ == "__main__":
    main()
