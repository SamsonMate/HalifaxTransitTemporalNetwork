"""Healthchecks.io pings every period and a daily per-feed summary log line."""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable

import requests

from .common import fmt_gb, free_bytes, local_date, next_local_time, wait_until
from .config import Config
from .manifest import MANIFEST_NAME, OK_STATUSES, STATUSES, read_manifest, summarize

log = logging.getLogger(__name__)

# Fetches started just before midnight finish within the 60 s download deadline;
# wait for them so the summary counts every row of the day that ended.
SUMMARY_DELAY_S = 90


class FeedStats:
    """In-memory last-success and feed-header times, updated by the fetch threads."""

    def __init__(self, feeds, now: Callable[[], float] = time.time):
        self._lock = threading.Lock()
        self._last_ok: dict[str, float | None] = {f: None for f in feeds}
        self._last_status: dict[str, str | None] = {f: None for f in feeds}
        self._header_ts: dict[str, float | None] = {f: None for f in feeds}
        self.started = now()

    def record(self, feed: str, status: str, when: float, header_ts: float | None = None) -> None:
        with self._lock:
            self._last_status[feed] = status
            if status in OK_STATUSES:
                self._last_ok[feed] = when
                self._header_ts[feed] = header_ts

    def snapshot(self) -> dict[str, tuple[float | None, str | None, float | None]]:
        with self._lock:
            return {f: (self._last_ok[f], self._last_status[f], self._header_ts[f]) for f in self._last_ok}


def evaluate(
    snapshot: dict[str, tuple[float | None, str | None, float | None]],
    now: float,
    window_s: float,
    free: int | None,
    min_free: int,
    max_unchanged: dict[str, float],
) -> tuple[bool, str]:
    """Return (healthy, one-line status)."""
    problems, parts = [], []
    for feed, (last_ok, last_status, header_ts) in sorted(snapshot.items()):
        if last_ok is None:
            problems.append(f"{feed} stale (no success yet, last={last_status})")
            parts.append(f"{feed}:never")
            continue
        age = now - last_ok
        parts.append(f"{feed}:{age:.0f}s")
        if age > window_s:
            problems.append(f"{feed} stale ({age:.0f}s since last success, last={last_status})")
        elif header_ts and now - header_ts > max_unchanged[feed]:
            problems.append(f"{feed} frozen (same snapshot, {now - header_ts:.0f}s old)")
    if free is None:
        problems.append("free disk unknown")
        parts.append("free:?")
    else:
        parts.append(f"free:{fmt_gb(free)}")
        if free < min_free:
            problems.append(f"low disk {fmt_gb(free)} < {fmt_gb(min_free)}")
    if problems:
        return False, "FAIL " + "; ".join(problems) + " | " + " ".join(parts)
    return True, "ok " + " ".join(parts)


def ping(url: str, suffix: str, body: str, post: Callable = requests.post) -> bool:
    """POST to a Healthchecks.io URL. Never logs the URL (it is a secret)."""
    if not url:
        return False
    try:
        r = post(url.rstrip("/") + suffix, data=body.encode("utf-8")[:10_000], timeout=10)
        if 200 <= r.status_code < 300:
            return True
        log.warning("healthcheck ping returned HTTP %s", r.status_code)
    except Exception as e:  # requests exception text contains the URL: log the type only
        log.warning("healthcheck ping failed: %s", type(e).__name__)
    return False


class Heartbeat:
    def __init__(
        self,
        cfg: Config,
        stats: FeedStats,
        stop: threading.Event,
        now: Callable[[], float] = time.time,
        post: Callable = requests.post,
        disk_free: Callable = free_bytes,
    ):
        self.cfg, self.stats, self.stop = cfg, stats, stop
        self.now, self.post, self.disk_free = now, post, disk_free

    def check_once(self) -> tuple[bool, str]:
        try:
            free = self.disk_free(self.cfg.archive_root)
        except OSError:
            free = None
        ok, msg = evaluate(
            self.stats.snapshot(),
            self.now(),
            self.cfg.monitor_period_s,
            free,
            self.cfg.min_free_bytes,
            {f.name: f.max_unchanged_s for f in self.cfg.feeds.values()},
        )
        (log.info if ok else log.warning)("heartbeat %s", msg)
        if self.cfg.healthcheck_url:
            ping(self.cfg.healthcheck_url, "" if ok else "/fail", msg, self.post)
        return ok, msg

    def daily_summary(self, date: str) -> str:
        rows = read_manifest(self.cfg.archive_root / date / MANIFEST_NAME)
        summary = summarize(rows)
        parts = []
        for feed in sorted(set(self.cfg.feeds) | set(summary)):
            s = summary.get(feed)
            if s is None:
                parts.append(f"{feed}: no rows")
                continue
            counts = " ".join(f"{st}={s['counts'].get(st, 0)}" for st in STATUSES)
            parts.append(f"{feed}: {counts} bytes_saved={s['bytes_gz']}")
        try:
            free = fmt_gb(self.disk_free(self.cfg.archive_root))
        except OSError:
            free = "?"
        line = f"daily {date} | " + " | ".join(parts) + f" | free={free}"
        log.info("%s", line)
        return line

    def run(self) -> None:
        tz = self.cfg.tz
        period = self.cfg.monitor_period_s
        next_ping = self.now() + period
        midnight = next_local_time(self.now(), tz, 0, 0)
        while not self.stop.is_set():
            if not wait_until(self.stop, min(next_ping, midnight + SUMMARY_DELAY_S), self.now):
                return
            now = self.now()
            if now >= midnight + SUMMARY_DELAY_S:
                try:
                    self.daily_summary(local_date(midnight - 1, tz))
                except Exception:
                    log.exception("daily summary failed")
                midnight = next_local_time(now, tz, 0, 0)
            if now >= next_ping:
                try:
                    self.check_once()
                except Exception:
                    log.exception("heartbeat check failed")
                next_ping += period
                if next_ping <= now:
                    next_ping = now + period
