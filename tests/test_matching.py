"""Parity tests: Python title cleaning must equal the old bash/sed pipelines."""
import os
import shutil
import subprocess

import pytest

from lidarrmix import matching

TITLES = [
    "The Wall",
    "The Dark Side of the Moon (2011 Remastered Version)",
    "...Baby One More Time",
    "Sgt. Pepper's Lonely Hearts Club Band",
    "AM.",
    "  leading and trailing  ",
    "Björk – Homogenic",
    "Ænima",
    "Café del Mar, Vol. 1",
    "東京事変 - 教育",
    "Live at the Apollo [Deluxe Edition]",
    "Rock & Roll / Part 2!!",
    "'Til Death",
    "A/B\\C\"D",
    "1989 (Taylor's Version) [Deluxe]",
    "Ça ira...",
    "Hello    World",
    "....",
    "_under_score_",
    "Motörhead — Ace of Spades",
]

COMPACT = """sed -e "s%[^[:alpha:][:digit:]]%%g" -e "s/  */ /g" | sed 's/^[.]*//' | sed  's/[.]*$//g' | sed  's/^ *//g' | sed 's/ *$//g'"""
SPACED = """sed -e "s%[^[:alpha:][:digit:]]% %g" -e "s/  */ /g" | sed 's/^[.]*//' | sed  's/[.]*$//g' | sed  's/^ *//g' | sed 's/ *$//g'"""
FOLDER = """sed -e "s%[^[:alpha:][:digit:]._' ]% %g" -e "s/  */ /g" | sed 's/^[.]*//' | sed  's/[.]*$//g' | sed  's/^ *//g' | sed 's/ *$//g'"""

needs_sed = pytest.mark.skipif(shutil.which("sed") is None or shutil.which("bash") is None,
                               reason="needs bash + sed")


def bash_clean(pipeline: str, title: str) -> str:
    env = {**os.environ, "LC_ALL": "C.UTF-8"}
    out = subprocess.run(["bash", "-c", f'printf "%s\\n" "$1" | {pipeline}', "_", title],
                         capture_output=True, text=True, env=env, check=True)
    return out.stdout.rstrip("\n")


@needs_sed
@pytest.mark.parametrize("title", TITLES)
def test_compact_matches_bash(title):
    assert matching.clean_compact(title) == bash_clean(COMPACT, title)


@needs_sed
@pytest.mark.parametrize("title", TITLES)
def test_spaced_matches_bash(title):
    assert matching.clean_spaced(title) == bash_clean(SPACED, title)


@needs_sed
@pytest.mark.parametrize("title", TITLES)
def test_folder_matches_bash(title):
    assert matching.clean_folder(title) == bash_clean(FOLDER, title)


def test_distance_is_osa_like_pyxdameraulevenshtein():
    # true Damerau-Levenshtein would give 2 for ('ca', 'abc'); OSA gives 3
    assert matching.distance("ca", "abc") == 3
    assert matching.distance("abcd", "acbd") == 1
    assert matching.distance("kitten", "sitting") == 3
    assert matching.distance("", "abc") == 3


def test_title_distance_ignores_case_and_punctuation():
    assert matching.title_distance("The Wall (Deluxe)", "the wall - deluxe") == 0


def test_release_titles_order_and_dedupe():
    album = {
        "title": "Album",
        "releases": [
            {"title": "Album", "disambiguation": "", "trackCount": 10},
            {"title": "Album", "disambiguation": "Deluxe", "trackCount": 14},
            {"title": "Album", "disambiguation": None, "trackCount": 10},
            {"title": "Albun", "disambiguation": "", "trackCount": 10},  # same length as 'Album'
        ],
    }
    assert matching.release_titles(album, True) == ["Album (Deluxe)", "Album", "Albun"]
    assert matching.release_titles(album, False) == ["Album", "Albun", "Album (Deluxe)"]
    assert matching.track_bounds(album) == (10, 14)


def test_pure_python_distance_fallback_matches():
    from rapidfuzz.distance import OSA
    import random
    rnd = random.Random(1)
    for _ in range(500):
        a = "".join(rnd.choice("abc") for _ in range(rnd.randint(0, 8)))
        b = "".join(rnd.choice("abc") for _ in range(rnd.randint(0, 8)))
        assert matching.osa_distance_py(a, b) == OSA.distance(a, b)
