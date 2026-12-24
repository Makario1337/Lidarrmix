"""Audio file helpers (mutagen instead of ffprobe/metaflac subprocess chains)."""
from __future__ import annotations

import logging
from pathlib import Path

log = logging.getLogger("tagging")

AUDIO_EXTS = {".flac", ".opus", ".m4a", ".mp3"}
COUNTED_EXTS = {".flac", ".m4a", ".mp3"}  # what the track-count check counts (as before)

_ARTIST_TAGS_TO_CLEAR = [
    "ALBUMARTIST", "ALBUMARTIST_CREDIT", "ALBUM_ARTIST", "ALBUM ARTIST",
    "ARTIST", "ARTIST_CREDIT", "ARTISTSORT", "COMPOSERSORT", "ALBUMARTISTSORT",
]


def audio_files(folder: Path, exts: set[str] = AUDIO_EXTS) -> list[Path]:
    return sorted(p for p in folder.rglob("*") if p.is_file() and p.suffix.lower() in exts)


def _first(tags, key: str) -> str:
    try:
        vals = tags.get(key) or []
    except (KeyError, ValueError):
        return ""
    return str(vals[0]).strip() if vals else ""


def fix_flac_artist_tags(path: Path, album_artist: str, artist_mbid: str | None = None) -> None:
    """After beets: ARTIST = artist credit (or album artist), ALBUMARTIST = Lidarr artist."""
    from mutagen.flac import FLAC

    f = FLAC(path)
    if f.tags is None:
        f.add_tags()
    credit = _first(f.tags, "ARTIST_CREDIT")
    keys = list(_ARTIST_TAGS_TO_CLEAR)
    if artist_mbid:
        keys += ["MUSICBRAINZ_ARTISTID", "MUSICBRAINZ_ALBUMARTISTID"]
    for k in keys:
        if k in f.tags:
            del f.tags[k]
    f.tags["ARTIST"] = credit or album_artist
    f.tags["ALBUMARTIST"] = album_artist
    if artist_mbid:
        f.tags["MUSICBRAINZ_ARTISTID"] = artist_mbid
        f.tags["MUSICBRAINZ_ALBUMARTISTID"] = artist_mbid
    f.save()


def embed_lrc(flac_path: Path) -> bool:
    lrc = flac_path.with_suffix(".lrc")
    if not lrc.is_file():
        return False
    from mutagen.flac import FLAC

    f = FLAC(flac_path)
    if f.tags is None:
        f.add_tags()
    if "LYRICS" in f.tags:
        del f.tags["LYRICS"]
    f.tags["LYRICS"] = lrc.read_text(encoding="utf-8", errors="replace")
    f.save()
    return True


def read_lyrics(path: Path) -> str:
    """Embedded lyrics from flac/opus (Vorbis comment LYRICS, any case)."""
    import mutagen

    f = mutagen.File(path)
    if f is None or f.tags is None:
        return ""
    return _first(f.tags, "LYRICS")


def release_group_id(path: Path) -> str:
    import mutagen

    f = mutagen.File(path, easy=True)
    if f is None or f.tags is None:
        return ""
    return _first(f.tags, "musicbrainz_releasegroupid")
