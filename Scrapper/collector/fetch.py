"""One thread per GTFS-Realtime feed: fetch, validate, dedupe, gzip, save, record."""

from __future__ import annotations

import gzip
import hashlib
import logging
import math
import socket
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

import requests
import urllib3
from google.transit import gtfs_realtime_pb2

from .common import atomic_write, local_date, truncate_error
from .heartbeat import FeedStats
from .manifest import ManifestWriter

log = logging.getLogger(__name__)

DEFAULT_TIMEOUT = (5, 20)  # (connect, read) seconds
MAX_BODY_BYTES = 64 * 1024 * 1024  # trip updates are ~1 MB; anything this big is wrong
TOTAL_DEADLINE_S = 60.0  # bounds a server that trickles bytes slower than the read timeout
GZIP_LEVEL = 6


class BodyTooLarge(Exception):
    pass


class DeadlineExceeded(Exception):
    pass


def make_session(user_agent: str) -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = user_agent
    return s


def is_timeout(exc: BaseException) -> bool:
    """True for connect/read timeouts, including ones requests wraps in ConnectionError."""
    seen = set()
    stack = [exc]
    while stack:
        e = stack.pop()
        if e is None or id(e) in seen:
            continue
        seen.add(id(e))
        if isinstance(
            e, (requests.Timeout, urllib3.exceptions.TimeoutError, socket.timeout, TimeoutError, DeadlineExceeded)
        ):
            return True
        reason = getattr(e, "reason", None)  # urllib3 MaxRetryError
        stack.extend((e.__cause__, e.__context__, reason if isinstance(reason, BaseException) else None))
        stack.extend(a for a in e.args if isinstance(a, BaseException))
    return False


def read_body(resp: requests.Response, started: float, deadline_s: float, max_bytes: int) -> bytes:
    chunks, total = [], 0
    for chunk in resp.iter_content(chunk_size=64 * 1024):
        total += len(chunk)
        if total > max_bytes:
            raise BodyTooLarge(f"body exceeds {max_bytes} bytes")
        if time.monotonic() - started > deadline_s:
            raise DeadlineExceeded(f"download exceeded {deadline_s:.0f}s")
        chunks.append(chunk)
    return b"".join(chunks)


@dataclass
class _Saved:
    date: str
    digest: bytes
    header_ts: int
    entities: int


class FeedFetcher:
    """Fetches one feed per tick and records exactly one manifest row per tick.

    Dedup compares against the last body *saved on the same local date*, so the
    first valid fetch of each day (and after every restart) is always saved and
    each day folder is self-contained.
    """

    def __init__(
        self,
        name: str,
        url: str,
        interval_s: float,
        archive_root: Path,
        tz: ZoneInfo,
        manifest: ManifestWriter,
        stats: FeedStats | None = None,
        session: requests.Session | None = None,
        user_agent: str = "halifax-transit-delay-research/1.0",
        timeout: tuple[float, float] = DEFAULT_TIMEOUT,
        deadline_s: float = TOTAL_DEADLINE_S,
        now: Callable[[], float] = time.time,
    ):
        self.name, self.url, self.interval_s = name, url, interval_s
        self.root, self.tz = Path(archive_root), tz
        self.manifest, self.stats = manifest, stats
        self.session = session or make_session(user_agent)
        self.timeout, self.deadline_s, self.now = timeout, deadline_s, now
        self._last: _Saved | None = None
        self._fail_streak = 0

    # -- one fetch ---------------------------------------------------------
    def fetch(self) -> dict:
        """Do one fetch attempt and return its manifest row (does not record it)."""
        fetch_utc = int(self.now())
        started = time.monotonic()
        row: dict = {"fetch_utc": fetch_utc, "feed": self.name}
        try:
            with self.session.get(self.url, timeout=self.timeout, stream=True) as resp:
                row["http_status"] = resp.status_code
                body = read_body(resp, started, self.deadline_s, MAX_BODY_BYTES)
            row["bytes_raw"] = len(body)
            if resp.status_code != 200:
                row.update(status="http_error", error=f"HTTP {resp.status_code} {resp.reason or ''}".strip())
            else:
                self._handle_body(row, body, fetch_utc)
        except Exception as e:
            row["status"] = "timeout" if is_timeout(e) else "error"
            row["error"] = truncate_error(e)
        row["elapsed_ms"] = int((time.monotonic() - started) * 1000)
        return row

    def _handle_body(self, row: dict, body: bytes, fetch_utc: int) -> None:
        date = local_date(fetch_utc, self.tz)
        digest = hashlib.sha256(body).digest()
        last = self._last
        if last is not None and last.date == date and last.digest == digest:
            # Byte-identical to a body we already validated and saved today.
            row.update(status="unchanged", header_ts=last.header_ts, entities=last.entities)
            return

        msg = gtfs_realtime_pb2.FeedMessage()
        try:
            msg.ParseFromString(body)
        except Exception as e:
            row.update(status="invalid", error=truncate_error(e))
            return
        header_ts = msg.header.timestamp if msg.HasField("header") else 0
        if not header_ts:
            row.update(status="invalid", error="missing header.timestamp")
            return
        entities = len(msg.entity)
        row.update(header_ts=header_ts, entities=entities)

        gz = gzip.compress(body, compresslevel=GZIP_LEVEL, mtime=0)
        path = self.root / date / self.name / f"{self.name}_{fetch_utc}.pb.gz"
        try:
            atomic_write(path, gz)
        except Exception as e:  # disk full, permissions...; retry on the next tick
            row.update(status="error", error=truncate_error(e))
            return
        row.update(status="saved", bytes_gz=len(gz))
        self._last = _Saved(date, digest, header_ts, entities)

    # -- tick = fetch + record ---------------------------------------------
    def tick(self) -> dict:
        row = self.fetch()
        try:
            self.manifest.append(row)
        except Exception as e:
            log.error("%s: manifest write failed: %s", self.name, truncate_error(e))
        if self.stats is not None:
            self.stats.record(self.name, row["status"], row["fetch_utc"], row.get("header_ts"))
        self._log_transition(row)
        return row

    def _log_transition(self, row: dict) -> None:
        if row["status"] in ("saved", "unchanged"):
            if self._fail_streak:
                log.info("%s: recovered after %d failed fetches", self.name, self._fail_streak)
            self._fail_streak = 0
            return
        self._fail_streak += 1
        n = self._fail_streak
        if n == 1 or n % 20 == 0:
            log.warning("%s: %s (%d in a row): %s", self.name, row["status"], n, row.get("error", ""))

    def run(self, stop: threading.Event) -> None:
        log.info("%s: polling every %ss", self.name, self.interval_s)

        def safe_tick() -> None:
            try:
                self.tick()
            except Exception:
                log.exception("%s: unexpected error in tick", self.name)

        def on_skip(n: int) -> None:
            log.warning("%s: tick overran, skipped %d slot(s)", self.name, n)

        run_on_schedule(self.interval_s, safe_tick, stop, on_skip=on_skip)
        log.info("%s: stopped", self.name)


def run_on_schedule(
    interval: float,
    tick: Callable[[], None],
    stop: threading.Event,
    clock: Callable[[], float] = time.monotonic,
    wait: Callable[[float], bool] | None = None,
    on_skip: Callable[[int], None] | None = None,
) -> None:
    """Call ``tick`` at ``t0 + k*interval`` on a monotonic clock.

    If a tick overruns, the missed slots are skipped (no burst). ``wait(delay)``
    returns True when it is time to stop (``Event.wait`` semantics).
    """
    wait = wait or stop.wait
    t0 = clock()
    k = 0
    while not stop.is_set():
        delay = t0 + k * interval - clock()
        if delay > 0 and wait(delay):
            break
        if stop.is_set():
            break
        tick()
        next_k = max(k + 1, math.ceil((clock() - t0) / interval - 1e-9))
        if next_k > k + 1 and on_skip:
            on_skip(next_k - k - 1)
        k = next_k
