"""Common service loop: config reload, enable check, Lidarr wait, run stats, sleep."""
from __future__ import annotations

import argparse
import signal
import sys
import logging
import time
import traceback
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Callable

from . import config
from . import log as logsetup
from .config import ConfigError, Settings
from .db import DB
from .lidarr_api import Lidarr
from .log import RunStats
from .notify import webhook

DISABLED_RECHECK = 300  # seconds between re-reading the config while disabled


class FatalRunError(Exception):
    """Stop this run (e.g. download client broken); retried after the interval."""


@dataclass
class Context:
    service: str
    settings: Settings
    lidarr: Lidarr
    db: DB
    log: logging.Logger
    dry_run: bool = False
    stats: RunStats = field(default_factory=RunStats)


@dataclass
class Service:
    name: str
    run: Callable[[Context], None]
    enabled: Callable[[Settings], bool]
    disabled_hint: str
    interval_key: str | None = None       # None = run once, then idle forever
    default_interval: str = "15m"
    summary_order: list[str] | None = None
    needs_lidarr: bool = True


def parse_args(service: Service, argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog=f"lidarrmix-{service.name.lower()}")
    ap.add_argument("--once", action="store_true", help="run a single cycle and exit")
    ap.add_argument("--dry-run", action="store_true",
                    help="search and log what would happen, but change nothing")
    ap.add_argument("--log-level", help="override logLevel from extended.conf (DEBUG, INFO, ...)")
    return ap.parse_args(argv)


def _load_settings(log: logging.Logger) -> Settings:
    while True:
        try:
            return Settings.load()
        except ConfigError as e:
            log.error("Config problem: %s (retrying in 5 minutes)", e)
            time.sleep(300)


def _arr_app(settings: Settings, log: logging.Logger) -> config.ArrApp:
    """Lidarr writes config.xml on its first start; wait for it instead of crashing."""
    waited = False
    while True:
        try:
            app = config.arr_app(settings)
            if app.api_key:
                return app
        except (OSError, ET.ParseError):
            pass
        if not waited:
            log.info("Waiting for Lidarr to create %s ...", config.CONFIG_ROOT / "config.xml")
            waited = True
        time.sleep(5)


def main(service: Service, argv: list[str] | None = None) -> None:
    args = parse_args(service, argv)
    # turn `docker stop` (SIGTERM) into SystemExit so the current run is recorded as interrupted
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    # a dry run gets its own log file so it never interferes with the running service
    log_name = service.name + ("-dryrun" if args.dry_run else "")
    log = logsetup.setup(log_name, args.log_level or "INFO")
    db = DB()
    first = True
    while True:
        settings = _load_settings(log)
        logsetup.set_level(args.log_level or settings.str("logLevel", "INFO"))

        if not service.enabled(settings):
            if first:
                log.info("Disabled. %s in %s to enable.", service.disabled_hint, config.EXTENDED_CONF)
            first = False
            if args.once:
                return
            time.sleep(DISABLED_RECHECK)
            continue
        first = False

        lidarr = None
        if service.needs_lidarr:
            lidarr = Lidarr(_arr_app(settings, log))
            lidarr.wait_ready()

        ctx = Context(service.name, settings, lidarr, db, log, dry_run=args.dry_run)
        run_id = db.run_start(log_name)
        status = "ok"
        log.info("Run started%s", " (DRY RUN - nothing will be changed)" if args.dry_run else "")
        try:
            service.run(ctx)
        except (FatalRunError, ConfigError) as e:
            status = "fatal"
            log.error("Run aborted: %s", e)
            webhook(settings, "FatalError", str(e))
        except Exception as e:  # keep the service alive no matter what
            status = "error"
            log.error("Run crashed: %s", e)
            log.debug("%s", traceback.format_exc())
        except BaseException:  # Ctrl+C or container stop (SIGTERM)
            db.run_finish(run_id, "interrupted", dict(ctx.stats.counts))
            log.info("Run interrupted: %s", ctx.stats.summary(service.summary_order))
            raise
        db.run_finish(run_id, status, dict(ctx.stats.counts))
        log.info("Run %s: %s", status, ctx.stats.summary(service.summary_order))

        if args.once:
            return
        if service.interval_key is None:
            log.info("Done; idle until the container restarts.")
            while True:
                time.sleep(86400)
        try:
            interval = settings.interval(service.interval_key, service.default_interval)
        except ConfigError:
            interval = config.parse_interval(service.default_interval, "15m")
        log.info("Next run in %s", logsetup.fmt_duration(interval))
        time.sleep(interval)
