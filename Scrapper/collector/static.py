"""Static GTFS snapshots: check at startup and daily at ``check_at`` local time."""

from __future__ import annotations

import contextlib
import csv
import hashlib
import io
import logging
import os
import re
import threading
import time
import zipfile
from dataclasses import dataclass
from datetime import date as Date
from pathlib import Path
from typing import Callable

import requests

from .common import fsync_dir, local_date, next_local_time, truncate_error, wait_until
from .config import Config
from .fetch import make_session

log = logging.getLogger(__name__)

REQUIRED_FILES = ("feed_info.txt", "stop_times.txt", "trips.txt", "shapes.txt")
SNAPSHOT_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})_google_transit\.zip$")
SNAPSHOT_SUFFIX = "_google_transit.zip"
MAX_ZIP_BYTES = 1024 * 1024 * 1024
RETRY_AFTER_FAILURE_S = 1800
EXPIRY_WARN_DAYS = 14


class StaticError(Exception):
    pass


@dataclass
class StaticResult:
    status: str  # "saved" | "unchanged" | "failed"
    path: Path | None = None
    sha256: str = ""
    feed_info: dict | None = None
    error: str = ""


def snapshots(static_dir: Path) -> list[Path]:
    if not static_dir.is_dir():
        return []
    return sorted(p for p in static_dir.iterdir() if p.is_file() and SNAPSHOT_RE.match(p.name))


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def validate_zip(path: Path) -> dict:
    """Check the zip and required members; return the first row of feed_info.txt."""
    if not zipfile.is_zipfile(path):
        raise StaticError("not a zip file")
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        missing = [n for n in REQUIRED_FILES if n not in names]
        if missing:
            raise StaticError(f"zip missing {', '.join(missing)}")
        bad = z.testzip()
        if bad is not None:
            raise StaticError(f"corrupt member {bad}")
        with z.open("feed_info.txt") as f:
            rows = list(csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")))
    info = {k.strip(): (v or "").strip() for k, v in (rows[0] if rows else {}).items() if k}
    return info


def http_fallback(url: str) -> str | None:
    return "http://" + url[len("https://") :] if url.startswith("https://") else None


class StaticChecker:
    def __init__(
        self,
        cfg: Config,
        stop: threading.Event | None = None,
        session: requests.Session | None = None,
        now: Callable[[], float] = time.time,
        timeout: tuple[float, float] = (10, 60),
    ):
        self.cfg = cfg
        self.stop = stop or threading.Event()
        self.session = session or make_session(cfg.user_agent)
        self.now, self.timeout = now, timeout
        self.dir = cfg.archive_root / "static"
        self._sha_cache: dict[tuple[str, int, int], str] = {}

    def _download(self, url: str, dest: Path) -> tuple[str, int]:
        h, size = hashlib.sha256(), 0
        try:
            with self.session.get(url, timeout=self.timeout, stream=True) as r:
                if r.status_code != 200:
                    raise StaticError(f"HTTP {r.status_code}")
                with open(dest, "wb") as f:
                    for chunk in r.iter_content(chunk_size=1 << 16):
                        if self.stop.is_set():
                            raise StaticError("aborted: shutting down")
                        size += len(chunk)
                        if size > MAX_ZIP_BYTES:
                            raise StaticError("download too large")
                        f.write(chunk)
                        h.update(chunk)
                    f.flush()
                    os.fsync(f.fileno())
        except BaseException:
            with contextlib.suppress(OSError):
                dest.unlink()
            raise
        return h.hexdigest(), size

    def _newest_sha(self) -> tuple[Path | None, str]:
        snaps = snapshots(self.dir)
        if not snaps:
            return None, ""
        p = snaps[-1]
        st = p.stat()
        key = (p.name, st.st_size, st.st_mtime_ns)
        if key not in self._sha_cache:
            self._sha_cache = {key: file_sha256(p)}
        return p, self._sha_cache[key]

    def check_once(self) -> StaticResult:
        today = local_date(self.now(), self.cfg.tz)
        self.dir.mkdir(parents=True, exist_ok=True)
        final = self.dir / f"{today}{SNAPSHOT_SUFFIX}"
        tmp = final.with_name(final.name + ".tmp")
        url = self.cfg.static_url
        try:
            try:
                sha, size = self._download(url, tmp)
            except Exception as e:
                alt = http_fallback(url)
                if alt is None:
                    raise
                log.warning("static: HTTPS download failed (%s); retrying once over HTTP", truncate_error(e))
                sha, size = self._download(alt, tmp)
                log.warning("static: downloaded over plain HTTP")
            info = validate_zip(tmp)
        except Exception as e:
            with contextlib.suppress(OSError):
                tmp.unlink()
            log.error("static: check failed: %s", truncate_error(e))
            return StaticResult("failed", error=truncate_error(e))

        desc = (
            f"feed_version={info.get('feed_version', '?')} "
            f"feed_start_date={info.get('feed_start_date', '?')} feed_end_date={info.get('feed_end_date', '?')}"
        )
        self._warn_if_expiring(info, today)
        newest, newest_sha = self._newest_sha()
        if newest is not None and newest_sha == sha:
            tmp.unlink()
            log.info("static: unchanged (matches %s, %d bytes) %s", newest.name, size, desc)
            return StaticResult("unchanged", newest, sha, info)
        if final.exists():
            log.warning("static: replacing today's snapshot %s with changed content", final.name)
        os.replace(tmp, final)
        fsync_dir(self.dir)
        log.info("static: saved %s (%d bytes, sha256=%s) %s", final.name, size, sha[:12], desc)
        return StaticResult("saved", final, sha, info)

    @staticmethod
    def _warn_if_expiring(info: dict, today: str) -> None:
        end = info.get("feed_end_date", "")
        if not re.fullmatch(r"\d{8}", end):
            return
        days = (Date(int(end[:4]), int(end[4:6]), int(end[6:])) - Date.fromisoformat(today)).days
        if days < EXPIRY_WARN_DAYS:
            log.warning("static: schedule feed_end_date %s is %d day(s) away", end, days)

    def run(self) -> None:
        hour, minute = self.cfg.static_check_at
        next_at = self.now()  # check at startup
        while wait_until(self.stop, next_at, self.now):
            try:
                ok = self.check_once().status != "failed"
            except Exception:
                log.exception("static: unexpected error")
                ok = False
            scheduled = next_local_time(self.now(), self.cfg.tz, hour, minute)
            next_at = scheduled if ok else min(scheduled, self.now() + RETRY_AFTER_FAILURE_S)
        log.info("static: stopped")
