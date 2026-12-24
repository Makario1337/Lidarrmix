"""Logging: one rotating file per service + stdout (docker logs).

Format:  2026-12-24 10:00:00 INFO  Audio   | [3/812] Artist - Album :: Downloaded 12 tracks
Download-client output goes to <Service>-clients.txt so it doesn't drown the main log.
Files end in .txt so Lidarr can show them under System -> Logs -> Files.
"""
from __future__ import annotations

import logging
import sys
import time
from collections import Counter
from logging.handlers import RotatingFileHandler

from . import config

_FMT = "%(asctime)s %(levelname)-5s %(name)-15s | %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S"
MAX_BYTES = 5 * 1024 * 1024
BACKUPS = 3


def _rotating(path, backups: int) -> RotatingFileHandler:
    """Rotating handler whose backups stay *.txt (Audio.1.txt), viewable in Lidarr's UI."""
    h = RotatingFileHandler(path, maxBytes=MAX_BYTES, backupCount=backups, encoding="utf-8")

    def namer(name: str) -> str:  # 'Audio.txt.1' -> 'Audio.1.txt'
        base, _, n = name.rpartition(".")
        return f"{base[:-4]}.{n}.txt" if base.endswith(".txt") and n.isdigit() else name

    h.namer = namer
    return h


def setup(service: str, level: str = "INFO", to_stdout: bool = True) -> logging.Logger:
    config.LOG_DIR.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    fmt = logging.Formatter(_FMT, _DATEFMT)

    fh = _rotating(config.LOG_DIR / f"{service}.txt", BACKUPS)
    fh.setFormatter(fmt)
    root.addHandler(fh)
    if to_stdout:
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        root.addHandler(sh)

    # Chatty libraries
    for noisy in ("urllib3", "requests", "charset_normalizer", "httpx", "telegram"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    # retry warnings while Lidarr is starting are expected; real failures surface as exceptions
    logging.getLogger("urllib3.connectionpool").setLevel(logging.ERROR)

    # Download-client output: own file, never on stdout, not propagated.
    clients = logging.getLogger("clients")
    clients.handlers.clear()
    clients.propagate = False
    clients.setLevel(logging.DEBUG)
    ch = _rotating(config.LOG_DIR / f"{service}-clients.txt", 1)
    ch.setFormatter(logging.Formatter("%(asctime)s | %(message)s", _DATEFMT))
    clients.addHandler(ch)

    return logging.getLogger(service)


def set_level(level: str) -> None:
    logging.getLogger().setLevel(getattr(logging, level.upper(), logging.INFO))


class RunStats:
    """Counts what happened in one run and renders a one-line summary."""

    def __init__(self) -> None:
        self.started = time.time()
        self.counts: Counter[str] = Counter()

    def inc(self, key: str, n: int = 1) -> None:
        self.counts[key] += n

    @property
    def duration(self) -> float:
        return time.time() - self.started

    def summary(self, order: list[str] | None = None) -> str:
        keys = order or sorted(self.counts)
        parts = [f"{self.counts[k]} {k.replace('_', ' ')}" for k in keys if k in self.counts]
        return f"finished in {fmt_duration(self.duration)}: " + (", ".join(parts) or "nothing to do")


def fmt_duration(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}m{s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m"
