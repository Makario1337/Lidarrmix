"""UnmappedFilesCleaner: deletes folders of files Lidarr could not map to an album.

Safety: never deletes a Lidarr root folder or an artist folder itself (the old
script would delete the whole artist folder for a loose file inside it).
"""
from __future__ import annotations

import logging
import os
import shutil

from .runner import Context, Service, main as run_service

log = logging.getLogger("UnmappedFilesCleaner")


def _norm(p: str) -> str:
    return os.path.normpath(p).rstrip("/")


def run(ctx: Context) -> None:
    lidarr = ctx.lidarr
    files = lidarr.track_files(unmapped="true")
    if not files:
        log.info("No unmapped files")
        return
    protected = {_norm(r["path"]) for r in lidarr.root_folders()}
    protected |= {_norm(a["path"]) for a in lidarr.artists() if a.get("path")}

    deleted_dirs: set[str] = set()
    for f in files:
        path = f.get("path") or ""
        folder = _norm(os.path.dirname(path))
        if folder in protected or not folder or folder == "/":
            log.warning("Unmapped file %s is directly in a root/artist folder, deleting only the file", path)
            if not ctx.dry_run and os.path.isfile(path):
                os.unlink(path)
        elif folder not in deleted_dirs and os.path.isdir(folder):
            log.info("Deleting unmapped folder %s", folder)
            if not ctx.dry_run:
                shutil.rmtree(folder, ignore_errors=True)
            deleted_dirs.add(folder)
            ctx.stats.inc("folders_deleted")
        log.debug("Removing track file entry %s (%s)", f["id"], os.path.basename(path))
        if not ctx.dry_run:
            lidarr.delete(f"/trackFile/{f['id']}")
        ctx.stats.inc("entries_removed")


SERVICE = Service(
    name="UnmappedFilesCleaner",
    run=run,
    enabled=lambda s: s.bool("enableUnmappedFilesCleaner"),
    disabled_hint='Set enableUnmappedFilesCleaner="true"',
    interval_key="unmappedFolderCleanerScriptInterval",
    default_interval="15m",
    summary_order=["folders_deleted", "entries_removed"],
)


def main(argv=None) -> None:
    run_service(SERVICE, argv)


if __name__ == "__main__":
    main()
