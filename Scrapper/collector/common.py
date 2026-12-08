"""Shared helpers: local dates, atomic writes, disk space, wall-clock waits, logging."""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import sys
import threading
import time
from datetime import datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

log = logging.getLogger(__name__)


def setup_logging(level: int = logging.INFO) -> None:
    """Log to stdout (journald adds timestamps under systemd)."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(levelname)s [%(threadName)s] %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    # urllib3 logs every retry/connection at WARNING with the full URL; keep it quiet.
    logging.getLogger("urllib3").setLevel(logging.ERROR)


def local_date(epoch: float, tz: ZoneInfo) -> str:
    """The local calendar date (YYYY-MM-DD) of a UTC epoch timestamp."""
    return datetime.fromtimestamp(epoch, tz).date().isoformat()


def next_local_time(now_epoch: float, tz: ZoneInfo, hour: int, minute: int) -> float:
    """Epoch of the next local wall-clock HH:MM strictly after ``now_epoch``."""
    now = datetime.fromtimestamp(now_epoch, tz)
    day = now.date()
    for _ in range(3):
        cand = datetime.combine(day, dtime(hour, minute), tzinfo=tz).timestamp()
        if cand > now_epoch:
            return cand
        day += timedelta(days=1)
    raise AssertionError("unreachable")


def wait_until(
    stop: threading.Event,
    target_epoch: float,
    now: Callable[[], float] = time.time,
    max_step: float = 60.0,
) -> bool:
    """Sleep until a wall-clock time. Returns False if ``stop`` was set first.

    Sleeps in bounded steps so NTP adjustments or VM suspends can't push a
    daily job hours late.
    """
    while True:
        if stop.is_set():
            return False
        remaining = target_epoch - now()
        if remaining <= 0:
            return True
        if stop.wait(min(remaining, max_step)):
            return False


def fsync_dir(path: Path) -> None:
    with contextlib.suppress(OSError):
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def atomic_write(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` via ``path.tmp`` + fsync + rename.

    Readers only ever see the complete file. The temp file is removed on failure.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    fsync_dir(path.parent)


def free_bytes(path: Path) -> int:
    """Free bytes on the filesystem holding ``path`` (or its nearest existing parent)."""
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    return shutil.disk_usage(p).free


def date_dirs(root: Path) -> list[Path]:
    """Sorted YYYY-MM-DD subdirectories of ``root``."""
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir() and DATE_DIR_RE.match(p.name))


def sweep_tmp(root: Path) -> int:
    """Delete ``*.tmp`` files left by a crash in not-yet-uploaded day folders and static/."""
    removed = 0
    dirs = [d for d in date_dirs(root) if not (d / ".uploaded").exists()]
    dirs.append(root / "static")
    for d in dirs:
        if not d.is_dir():
            continue
        for dirpath, _, filenames in os.walk(d):
            for name in filenames:
                if name.endswith(".tmp"):
                    with contextlib.suppress(OSError):
                        os.unlink(os.path.join(dirpath, name))
                        removed += 1
    return removed


def truncate_error(exc: BaseException | str, limit: int = 200) -> str:
    text = exc if isinstance(exc, str) else f"{type(exc).__name__}: {exc}"
    text = " ".join(text.split())  # one line, no CR/LF
    return text[:limit]


def fmt_gb(n: int | float) -> str:
    return f"{n / 1e9:.2f}GB"
