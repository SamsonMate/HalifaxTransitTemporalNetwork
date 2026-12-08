"""Per-day ``manifest.csv``: one row per fetch attempt, shared by all feed threads."""

from __future__ import annotations

import csv
import io
import logging
import os
import threading
from collections import Counter, defaultdict
from pathlib import Path
from zoneinfo import ZoneInfo

from .common import fsync_dir, local_date, truncate_error

FIELDS = [
    "fetch_utc",
    "feed",
    "status",
    "http_status",
    "bytes_raw",
    "bytes_gz",
    "header_ts",
    "entities",
    "elapsed_ms",
    "error",
]
STATUSES = ("saved", "unchanged", "http_error", "timeout", "invalid", "error")
OK_STATUSES = ("saved", "unchanged")
MANIFEST_NAME = "manifest.csv"

log = logging.getLogger(__name__)


def format_row(row: dict) -> bytes:
    values = []
    for name in FIELDS:
        v = row.get(name)
        if v is None:
            v = ""
        elif name == "error":
            v = truncate_error(str(v))
        values.append(v)
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\n").writerow(values)
    return buf.getvalue().encode("utf-8")


HEADER = (",".join(FIELDS) + "\n").encode()


class ManifestWriter:
    """Thread-safe appender. The row's ``fetch_utc`` picks the day folder.

    Each row is written, flushed and fsynced before ``append`` returns. If a
    write fails (e.g. disk full), the file is reopened on the next append and a
    torn last line is terminated so later rows stay parseable.
    """

    def __init__(self, root: Path, tz: ZoneInfo):
        self.root = Path(root)
        self.tz = tz
        self._lock = threading.Lock()
        self._fh = None
        self._date: str | None = None

    def append(self, row: dict) -> None:
        date = local_date(row["fetch_utc"], self.tz)
        line = format_row(row)
        with self._lock:
            try:
                if self._fh is None or self._date != date:
                    self._open(date)
                self._fh.write(line)
                self._fh.flush()
                os.fsync(self._fh.fileno())
            except BaseException:
                self._close()
                raise

    def _open(self, date: str) -> None:
        self._close()
        day = self.root / date
        day.mkdir(parents=True, exist_ok=True)
        path = day / MANIFEST_NAME
        fh = open(path, "ab")
        try:
            size = os.fstat(fh.fileno()).st_size
            if size == 0:
                fh.write(HEADER)
                fh.flush()
                os.fsync(fh.fileno())
                fsync_dir(day)
            else:
                with open(path, "rb") as r:
                    r.seek(-1, os.SEEK_END)
                    if r.read(1) != b"\n":
                        fh.write(b"\n")
        except BaseException:
            fh.close()
            raise
        self._fh, self._date = fh, date

    def _close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
        self._fh, self._date = None, None

    def close(self) -> None:
        with self._lock:
            self._close()


def read_manifest(path: Path) -> list[dict]:
    """Rows of a manifest; malformed or torn lines are skipped."""
    rows = []
    try:
        with open(path, newline="", encoding="utf-8", errors="replace") as f:
            for row in csv.DictReader(f):
                try:
                    row["fetch_utc"] = int(row["fetch_utc"])
                except (TypeError, ValueError, KeyError):
                    continue
                if row.get("status") not in STATUSES:
                    continue
                rows.append(row)
    except FileNotFoundError:
        pass
    return rows


def summarize(rows: list[dict]) -> dict[str, dict]:
    """Per feed: status counts, bytes saved (gz), last ok fetch, last row."""
    out: dict[str, dict] = defaultdict(lambda: {"counts": Counter(), "bytes_gz": 0, "last_ok": None, "last": None})
    for row in rows:
        s = out[row["feed"]]
        s["counts"][row["status"]] += 1
        if row["status"] == "saved":
            try:
                s["bytes_gz"] += int(row["bytes_gz"] or 0)
            except ValueError:
                pass
        if row["status"] in OK_STATUSES and (s["last_ok"] is None or row["fetch_utc"] >= s["last_ok"]["fetch_utc"]):
            s["last_ok"] = row
        if s["last"] is None or row["fetch_utc"] >= s["last"]["fetch_utc"]:
            s["last"] = row
    return dict(out)
