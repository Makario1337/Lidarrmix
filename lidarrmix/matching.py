"""Title normalisation and fuzzy matching (same rules as the old bash/sed pipeline)."""
from __future__ import annotations

import re

def osa_distance_py(a: str, b: str) -> int:
    """Optimal string alignment distance (what pyxdameraulevenshtein computed)."""
    la, lb = len(a), len(b)
    prev2: list[int] = []
    prev = list(range(lb + 1))
    for i in range(1, la + 1):
        cur = [i] + [0] * lb
        for j in range(1, lb + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        prev2, prev = prev, cur
    return prev[lb]


try:
    from rapidfuzz.distance import OSA as _OSA

    def distance(a: str, b: str) -> int:
        return _OSA.distance(a, b)
except ImportError:  # pragma: no cover
    distance = osa_distance_py


_SPACES = re.compile(r" +")
MATCH_TITLE_LEN = 130


def _alnum(c: str) -> bool:
    # [:alpha:] is locale/unicode aware, [:digit:] is only 0-9
    return c.isalpha() or "0" <= c <= "9"


def clean_compact(title: str) -> str:
    """Letters and digits only, e.g. 'The Wall (Deluxe)' -> 'TheWallDeluxe'."""
    return "".join(c for c in title if _alnum(c))


def match_key(title: str) -> str:
    """What gets compared: compact, max 130 chars, lowercase."""
    return clean_compact(title)[:MATCH_TITLE_LEN].lower()


def clean_spaced(title: str) -> str:
    """Non-alphanumerics -> spaces, collapsed and trimmed (used for search queries)."""
    s = "".join(c if _alnum(c) else " " for c in title)
    return _SPACES.sub(" ", s).strip(" ")


def clean_folder(title: str) -> str:
    """Folder-safe title: keeps letters, digits, . _ ' and spaces."""
    s = "".join(c if (_alnum(c) or c in "._' ") else " " for c in title)
    s = _SPACES.sub(" ", s)
    return s.lstrip(".").rstrip(".").strip(" ")


def title_distance(a: str, b: str) -> int:
    return distance(match_key(a), match_key(b))


def release_titles(album: dict, prefer_special_editions: bool) -> list[str]:
    """Candidate titles: each release 'Title (Disambiguation)' + the album title.

    Sorted by length, longest first when prefer_special_editions (deluxe editions
    tend to have longer names). Duplicates removed, ties keep input order.
    """
    releases = sorted(album.get("releases") or [], key=lambda r: r.get("trackCount") or 0, reverse=True)
    titles: list[str] = []
    for r in releases:
        t = r.get("title") or ""
        dis = r.get("disambiguation") or ""
        titles.append(f"{t} ({dis})" if dis else t)
    titles.append(album.get("title") or "")
    unique = list(dict.fromkeys(t for t in titles if t))
    return sorted(unique, key=len, reverse=prefer_special_editions)


def track_bounds(album: dict) -> tuple[int, int]:
    counts = [r.get("trackCount") or 0 for r in album.get("releases") or []]
    return (min(counts), max(counts)) if counts else (0, 0)


def is_instrumental(title: str) -> bool:
    return "instrumental" in title.lower()
