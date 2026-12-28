"""``python -m collector {run,static-once,upload,status} --config PATH``."""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
import time
from datetime import datetime, timezone

from . import __version__
from .common import fmt_gb, free_bytes, local_date, setup_logging, sweep_tmp
from .config import DEFAULT_CONFIG_PATH, Config, ConfigError, load_config
from .fetch import FeedFetcher
from .heartbeat import FeedStats, Heartbeat
from .manifest import MANIFEST_NAME, ManifestWriter, read_manifest, summarize
from .static import StaticChecker, snapshots
from .upload import Uploader

log = logging.getLogger("collector")

WATCHDOG_S = 5
JOIN_TIMEOUT_S = 80  # below systemd's TimeoutStopSec=90


def run_collector(cfg: Config) -> int:
    stop = threading.Event()

    def on_signal(signum, _frame):
        log.info("received %s, stopping", signal.Signals(signum).name)
        stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    cfg.archive_root.mkdir(parents=True, exist_ok=True)
    removed = sweep_tmp(cfg.archive_root)
    if removed:
        log.warning("removed %d leftover .tmp file(s) from a previous run", removed)

    log.info(
        "collector %s starting: archive_root=%s tz=%s feeds=%s healthcheck=%s",
        __version__,
        cfg.archive_root,
        cfg.timezone,
        ", ".join(f"{f.name}/{f.interval_s:g}s" for f in cfg.feeds.values()),
        "enabled" if cfg.healthcheck_url else "disabled",
    )

    manifest = ManifestWriter(cfg.archive_root, cfg.tz)
    stats = FeedStats(cfg.feeds)
    targets = {}
    for f in cfg.feeds.values():
        fetcher = FeedFetcher(f.name, f.url, f.interval_s, cfg.archive_root, cfg.tz, manifest, stats, user_agent=cfg.user_agent)
        targets[f"feed-{f.name}"] = lambda fetcher=fetcher: fetcher.run(stop)
    targets["static"] = StaticChecker(cfg, stop).run
    targets["heartbeat"] = Heartbeat(cfg, stats, stop).run

    # Daemon threads: after the bounded join below, a thread stuck in a slow
    # download can't hold the process past systemd's stop timeout.
    threads = [threading.Thread(target=fn, name=name, daemon=True) for name, fn in targets.items()]
    for t in threads:
        t.start()

    code = 0
    while not stop.wait(WATCHDOG_S):
        dead = [t.name for t in threads if not t.is_alive()]
        if dead:  # should be impossible; let systemd restart us rather than run with a gap
            log.critical("thread(s) died unexpectedly: %s; exiting for restart", ", ".join(dead))
            code = 1
            stop.set()

    deadline = time.monotonic() + JOIN_TIMEOUT_S
    for t in threads:
        t.join(max(0.0, deadline - time.monotonic()))
    stuck = [t.name for t in threads if t.is_alive()]
    if stuck:
        log.warning("threads still busy at exit: %s", ", ".join(stuck))
    manifest.close()
    log.info("collector stopped")
    return code


def print_status(cfg: Config, now: float | None = None) -> int:
    now = time.time() if now is None else now
    today = local_date(now, cfg.tz)
    summary = summarize(read_manifest(cfg.archive_root / today / MANIFEST_NAME))
    print(f"archive {cfg.archive_root}  today {today} ({cfg.timezone})")
    print(f"{'feed':<12} {'last success (UTC)':<21} {'age':>7}  {'last status':<11} {'saved':>6} {'unchgd':>6} {'failed':>6}")
    healthy, frozen = True, []
    for name in cfg.feeds:
        s = summary.get(name)
        if s is None:
            print(f"{name:<12} {'-':<21} {'-':>7}  {'-':<11} {0:>6} {0:>6} {0:>6}")
            healthy = False
            continue
        c = s["counts"]
        failed = sum(c.values()) - c["saved"] - c["unchanged"]
        if s["last_ok"]:
            ts = s["last_ok"]["fetch_utc"]
            when = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            age = f"{now - ts:.0f}s"
            healthy &= now - ts <= cfg.monitor_period_s
            header_age = now - int(s["last_ok"]["header_ts"] or now)
            if header_age > cfg.feeds[name].max_unchanged_s:
                healthy = False
                frozen.append(f"{name}: frozen, same snapshot for {header_age:.0f}s")
        else:
            when, age, healthy = "-", "-", False
        print(f"{name:<12} {when:<21} {age:>7}  {s['last']['status']:<11} {c['saved']:>6} {c['unchanged']:>6} {failed:>6}")
    for line in frozen:
        print(line)
    try:
        free = fmt_gb(free_bytes(cfg.archive_root))
    except OSError as e:
        free = f"unknown ({e})"
    print(f"free disk: {free}")
    snaps = snapshots(cfg.archive_root / "static")
    print(f"static: {len(snaps)} snapshot(s), newest {snaps[-1].name if snaps else '-'}")
    return 0 if healthy else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m collector", description="Halifax Transit GTFS-RT collector")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_ in (
        ("run", "run the collector (all feed, static and heartbeat threads)"),
        ("static-once", "check the static GTFS once and exit"),
        ("upload", "upload finished days to Azure Blob and apply retention"),
        ("status", "show last success per feed from today's manifest, and free disk"),
    ):
        p = sub.add_parser(name, help=help_)
        p.add_argument("--config", default=DEFAULT_CONFIG_PATH, help=f"config file (default {DEFAULT_CONFIG_PATH})")
        p.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    args = parser.parse_args(argv)
    setup_logging(logging.DEBUG if args.verbose else logging.INFO)
    try:
        cfg = load_config(args.config)
    except (OSError, ConfigError) as e:
        log.error("cannot load config %s: %s", args.config, e)
        return 2

    if args.command == "run":
        return run_collector(cfg)
    if args.command == "static-once":
        return 0 if StaticChecker(cfg).check_once().status != "failed" else 1
    if args.command == "upload":
        return Uploader(cfg).run_all()
    if args.command == "status":
        return print_status(cfg)
    return 2


if __name__ == "__main__":
    sys.exit(main())
