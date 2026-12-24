import os
import time
from pathlib import Path

import pytest

from lidarrmix import config, migrate
from lidarrmix.config import Settings, parse_conf_text, parse_interval, ConfigError
from lidarrmix.db import DB

HERE = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------- config
def test_parse_shipped_extended_conf():
    s = Settings.load(HERE / "extended.conf")
    assert s.bool("enableAudio") is True
    assert s.str("downloadPath") == "/config/extended/downloads"
    assert s.interval("audioScriptInterval", "15m") == 900
    assert s.int("matchDistance", 3) == 3
    assert s.str("arlToken") == ""


def test_parse_values_like_bash():
    v = parse_conf_text(
        'a="x # y" # comment\n'
        "b=15m  #s or #m\n"
        "c=abc#def\n"
        "d='single quoted'\n"
        'e=""\n'
        '# f="commented"\n'
        'g="discord://id/token"   # Apprise\n'
        'h="esc \\"q\\""\r\n'
        "  i=indented\n"
    )
    assert v == {"a": "x # y", "b": "15m", "c": "abc#def", "d": "single quoted", "e": "",
                 "g": "discord://id/token", "h": 'esc "q"', "i": "indented"}


def test_empty_means_default():
    s = Settings({"ignoreInstrumentalRelease": "", "x": "false", "n": ""})
    assert s.bool("ignoreInstrumentalRelease", True) is True
    assert s.bool("x", True) is False
    assert s.int("n", 6) == 6
    assert s.bool("missing", True) is True


@pytest.mark.parametrize("v,secs", [("30", 30), ("30s", 30), ("15m", 900), ("12h", 43200),
                                    ("1d", 86400), ("1.5m", 90)])
def test_interval(v, secs):
    assert parse_interval(v, "15m") == secs


def test_interval_invalid_falls_back_to_default():
    assert parse_interval("soon", "15m") == 900
    with pytest.raises(ConfigError):
        parse_interval("soon", "")


def test_config_xml(tmp_path):
    xml = tmp_path / "config.xml"
    xml.write_text("<Config><Port>8686</Port><UrlBase>/lidarr/</UrlBase><ApiKey>abc</ApiKey></Config>")
    app = config.arr_app(Settings({}), xml)
    assert app.url == "http://127.0.0.1:8686/lidarr" and app.api_key == "abc"
    app = config.arr_app(Settings({"arrUrl": "http://x:1/", "arrApiKey": "k"}), xml)
    assert app.url == "http://x:1" and app.api_key == "k"


# ---------------------------------------------------------------- db
def test_db_roundtrip(tmp_path):
    db = DB(tmp_path / "t.db")
    db.mark_download("deezer", 123, "failed")
    assert db.download_status("deezer", "123") == "failed"
    db.mark_notfound(5, "a", "b")
    assert db.notfound_ids() == {5}
    db.execute("UPDATE notfound SET ts = ?", (int(time.time()) - 100 * 86400,))
    assert db.purge_notfound(90) == 1
    db.cache_put("k", {"a": 1})
    assert db.cache_get("k", 60) == {"a": 1}
    assert db.add_missing_link("mb", "deezer", "X") is True
    assert db.add_missing_link("mb", "deezer", "X") is False
    assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


# ---------------------------------------------------------------- migrate
@pytest.fixture
def old_tree(tmp_path, monkeypatch):
    root = tmp_path / "config"
    ext = root / "extended"
    monkeypatch.setattr(config, "CONFIG_ROOT", root)
    monkeypatch.setattr(config, "EXTENDED_DIR", ext)
    monkeypatch.setattr(config, "LOG_DIR", root / "logs")
    old = time.time() - 50 * 86400

    def touch(rel, mtime=None):
        p = ext / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.touch()
        if mtime:
            os.utime(p, (mtime, mtime))

    for i in range(200):
        touch(f"logs/notfound/{i}--artist{i}--album{i}", old)
    touch("logs/downloaded/deezer/111")
    touch("logs/downloaded/failed/deezer/222")
    touch("logs/downloaded/tidal/333")
    touch("logs/downloaded/musicbrainz_matched/rg-1")
    touch("logs/searched/lidarr/artist/mb-1")
    touch("logs/video/complete/mb-1")
    touch("cache/deezer/1.json")
    touch("cache/lidarr/list/5-missing")
    (root / "logs").mkdir(parents=True)
    (root / "logs" / "Audio-2025_01_31_09_15_AM.txt").touch()
    (root / "logs" / "deezer-artist-id-not-found.txt").touch()
    return root, ext, old


def test_migrate(old_tree):
    root, ext, old = old_tree
    db = DB(ext / "lidarrmix.db")
    stats = migrate.run(db)
    assert stats["logs/notfound"] == 200
    assert len(db.notfound_ids()) == 200
    row = db.execute("SELECT * FROM notfound WHERE lidarr_album_id=7").fetchone()
    assert (row["artist_mbid"], row["album_mbid"]) == ("artist7", "album7")
    assert abs(row["ts"] - old) < 2  # mtime preserved
    assert db.download_status("deezer", "111") == "downloaded"
    assert db.download_status("deezer", "222") == "failed"
    assert db.artist_searched("mb-1")
    # old folders gone, db + kept report file remain
    assert sorted(p.name for p in ext.iterdir()) == ["lidarrmix.db", "lidarrmix.db-shm", "lidarrmix.db-wal"]
    assert sorted(p.name for p in (root / "logs").iterdir()) == ["deezer-artist-id-not-found.txt"]
    # idempotent
    assert migrate.run(db) == {}


def test_migrate_does_not_overwrite_newer_rows(old_tree):
    root, ext, _ = old_tree
    db = DB(ext / "lidarrmix.db")
    db.mark_download("deezer", "222", "downloaded")
    migrate.run(db)
    assert db.download_status("deezer", "222") == "downloaded"


def test_migrate_dry_run_changes_nothing(old_tree):
    root, ext, _ = old_tree
    db = DB(ext / "lidarrmix.db")
    migrate.run(db, dry_run=True)
    assert db.notfound_ids() == set()
    assert (ext / "logs/notfound").is_dir() and (ext / "cache").is_dir()


# ---------------------------------------------------------------- arl checker config edit
def test_arl_replace_value_keeps_comments(tmp_path, monkeypatch):
    from lidarrmix import arl_checker
    conf = tmp_path / "extended.conf"
    conf.write_text('dlClientSource="deezer" # x\narlToken=""                # OPTIONAL comment\n'
                    'telegramBotEnable="true" # Enable\n')
    monkeypatch.setattr(config, "EXTENDED_CONF", conf)
    arl_checker._replace_value("arlToken", "abc123")
    arl_checker._replace_value("telegramBotEnable", "false")
    text = conf.read_text()
    assert 'arlToken="abc123"                # OPTIONAL comment\n' in text
    assert 'telegramBotEnable="false" # Enable' in text
    assert parse_conf_text(text)["arlToken"] == "abc123"


def test_log_files_are_txt_and_rotate_as_txt(tmp_path, monkeypatch):
    import logging
    from lidarrmix import log as logsetup
    monkeypatch.setattr(config, "LOG_DIR", tmp_path)
    monkeypatch.setattr(logsetup, "MAX_BYTES", 200)
    lg = logsetup.setup("Audio", to_stdout=False)
    for i in range(20):
        lg.info("line %d %s", i, "x" * 40)
    names = sorted(p.name for p in tmp_path.iterdir())
    assert "Audio.txt" in names and "Audio.1.txt" in names and "Audio-clients.txt" in names
    assert not any(n.endswith(".log") or ".txt." in n for n in names)
    logging.getLogger().handlers.clear()


def test_migrate_removes_first_release_log_files(old_tree):
    root, ext, _ = old_tree
    for n in ("Audio.log", "Audio.log.1", "Audio-clients.log", "lidarr.txt", "other.log"):
        (root / "logs" / n).touch()
    migrate.run(DB(ext / "lidarrmix.db"))
    assert sorted(p.name for p in (root / "logs").iterdir()) == ["deezer-artist-id-not-found.txt", "lidarr.txt",
                                                                  "other.log"]


def test_unfinished_runs_marked_interrupted(tmp_path):
    db = DB(tmp_path / "t.db")
    first = db.run_start("Audio")
    other = db.run_start("Audio-dryrun")
    db.run_start("Audio")
    rows = dict(db.execute("SELECT id, status FROM runs").fetchall())
    assert rows[first] == "interrupted" and rows[other] is None


def test_runner_records_interrupt(tmp_path, monkeypatch):
    from lidarrmix import runner

    monkeypatch.setattr(config, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(runner, "DB", lambda: DB(tmp_path / "t.db"))
    monkeypatch.setattr(runner, "_load_settings", lambda log: Settings({"enableX": "true"}))

    def boom(ctx):
        ctx.stats.inc("searched", 3)
        raise KeyboardInterrupt

    svc = runner.Service("X", boom, lambda s: True, "", needs_lidarr=False)
    with pytest.raises(KeyboardInterrupt):
        runner.main(svc, ["--once"])
    row = DB(tmp_path / "t.db").execute("SELECT status, stats, finished FROM runs").fetchone()
    assert row["status"] == "interrupted" and '"searched": 3' in row["stats"] and row["finished"]
