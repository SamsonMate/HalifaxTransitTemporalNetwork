"""Config, archive layout, snapshot ordering and safe reading, CSV/JSON writing."""

from __future__ import annotations

import csv
import gzip
import json
import logging
import math
import os
import re
import sys
import tomllib
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable, Iterator
from zoneinfo import ZoneInfo

from google.transit import gtfs_realtime_pb2 as gtfs

log = logging.getLogger(__name__)

TZ = ZoneInfo("America/Halifax")
DEFAULT_CONFIG_PATH = "/etc/halifax/parser.toml"
DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
FEEDS = ("vehicles", "tripupdates", "alerts")
REPORT_NAME = "parse_report.json"


class ConfigError(ValueError):
    pass


# --------------------------------------------------------------------------- config

@dataclass(frozen=True)
class Projection:
    lat0: float = 44.65
    lon0: float = -63.6


@dataclass(frozen=True)
class Match:
    fix_radius_m: float = 150.0
    stop_radius_m: float = 100.0
    max_candidates: int = 4
    back_tol_m: float = 30.0
    vmax_mps: float = 30.0
    slack_m: float = 50.0
    skip_cost_m: float = 150.0
    lookback: int = 16


@dataclass(frozen=True)
class Passage:
    max_gap_s: float = 120.0
    terminal_margin_m: float = 30.0
    terminal_radius_m: float = 500.0
    terminal_window_s: float = 900.0


@dataclass(frozen=True)
class Distance:
    deadhead_flag_m: float = 200.0


@dataclass(frozen=True)
class Detour:
    min_off_shape_fixes: int = 2


@dataclass(frozen=True)
class Window:
    before_first_sched_s: float = 7200.0
    after_last_sched_s: float = 10800.0


@dataclass(frozen=True)
class Monitor:
    healthcheck_url: str = ""


@dataclass(frozen=True)
class Config:
    projection: Projection = field(default_factory=Projection)
    match: Match = field(default_factory=Match)
    passage: Passage = field(default_factory=Passage)
    distance: Distance = field(default_factory=Distance)
    detour: Detour = field(default_factory=Detour)
    window: Window = field(default_factory=Window)
    monitor: Monitor = field(default_factory=Monitor)

    def resolved(self) -> dict:
        """The config as written into each report. The healthcheck URL is a secret."""
        d = asdict(self)
        d["monitor"]["healthcheck_url"] = "<set>" if self.monitor.healthcheck_url else ""
        return d


_SECTIONS = {
    "projection": Projection,
    "match": Match,
    "passage": Passage,
    "distance": Distance,
    "detour": Detour,
    "window": Window,
    "monitor": Monitor,
}


def parse_config(data: dict) -> Config:
    unknown = set(data) - set(_SECTIONS)
    if unknown:
        raise ConfigError(f"unknown config section(s): {', '.join(sorted(unknown))}")
    parts = {}
    for name, cls in _SECTIONS.items():
        raw = data.get(name, {})
        if not isinstance(raw, dict):
            raise ConfigError(f"[{name}] must be a table")
        defaults = cls()
        kwargs = {}
        for key, value in raw.items():
            if not hasattr(defaults, key):
                raise ConfigError(f"unknown key {name}.{key}")
            want = type(getattr(defaults, key))
            try:
                if want is int:
                    if isinstance(value, float) and not value.is_integer():
                        raise ValueError("must be an integer")
                    kwargs[key] = int(value)
                elif want is float:
                    kwargs[key] = float(value)
                else:
                    kwargs[key] = str(value).strip()
            except (TypeError, ValueError) as e:
                raise ConfigError(f"{name}.{key}: {e}") from None
        parts[name] = cls(**kwargs)
    cfg = Config(**parts)
    m = cfg.match
    if m.max_candidates < 1 or m.lookback < 1:
        raise ConfigError("match.max_candidates and match.lookback must be >= 1")
    if min(m.fix_radius_m, m.stop_radius_m, m.vmax_mps, cfg.passage.max_gap_s) <= 0:
        raise ConfigError("radii, vmax_mps and max_gap_s must be > 0")
    return cfg


def load_config(path: str | Path | None) -> Config:
    if path is None:
        return Config()
    with open(path, "rb") as f:
        return parse_config(tomllib.load(f))


# --------------------------------------------------------------------------- dates

def parse_date(s: str) -> date:
    try:
        return date.fromisoformat(s)
    except ValueError:
        raise ValueError(f"bad date {s!r}, expected YYYY-MM-DD") from None


def noon_minus_12h(d: date) -> int:
    """GTFS service-day origin: local noon on ``d`` minus 12 h, as UTC epoch seconds."""
    return int(datetime(d.year, d.month, d.day, 12, tzinfo=TZ).timestamp()) - 43200


def gtfs_date(d: date) -> str:
    return d.strftime("%Y%m%d")


def date_dirs(archive: Path) -> list[Path]:
    if not archive.is_dir():
        return []
    return sorted(p for p in archive.iterdir() if p.is_dir() and DATE_DIR_RE.match(p.name))


def parsed_dir(archive: Path, d: date | str) -> Path:
    return archive / "parsed" / (d if isinstance(d, str) else d.isoformat())


# --------------------------------------------------------------------------- snapshots

@dataclass(frozen=True, order=True)
class Snapshot:
    header_ts: int
    path: Path
    folder: str  # YYYY-MM-DD of the raw folder it came from


def _varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, pos
        shift += 7
        if shift > 63:
            raise ValueError("varint too long")


def read_header_ts(path: Path) -> int:
    """``header.timestamp`` of a ``.pb.gz`` snapshot, decoding only the leading header.

    The header is field 1 and is serialised first by every producer seen so far;
    otherwise fall back to a full parse.
    """
    with gzip.open(path, "rb") as f:
        head = f.read(1024)
    if len(head) > 2 and head[0] == 0x0A:
        n, pos = _varint(head, 1)
        if pos + n <= len(head):
            h = gtfs.FeedHeader()
            h.ParseFromString(head[pos : pos + n])
            return int(h.timestamp)
    return int(read_feed(path).header.timestamp)


def read_feed(path: Path) -> gtfs.FeedMessage:
    with gzip.open(path, "rb") as f:
        data = f.read()
    msg = gtfs.FeedMessage()
    msg.ParseFromString(data)
    return msg


def list_snapshots(archive: Path, folders: Iterable[str], feed: str, stats: Counter) -> list[Snapshot]:
    """Snapshots of ``feed`` in ``folders``, ordered by header timestamp.

    Unreadable files and files whose header timestamp is 0 are counted and skipped.
    A snapshot whose header timestamp equals the previous one is skipped.
    """
    found: list[Snapshot] = []
    for folder in folders:
        d = archive / folder / feed
        if not d.is_dir():
            continue
        for p in sorted(d.glob(f"{feed}_*.pb.gz")):
            stats[f"{feed}_files"] += 1
            try:
                ts = read_header_ts(p)
            except Exception as e:  # corrupt gzip, truncated protobuf, ...
                stats[f"{feed}_corrupt"] += 1
                log.warning("skipping corrupt %s: %s", p.name, _short(e))
                continue
            if ts <= 0:
                stats[f"{feed}_corrupt"] += 1
                continue
            found.append(Snapshot(ts, p, folder))
    found.sort(key=lambda s: (s.header_ts, s.path.name))
    out: list[Snapshot] = []
    for s in found:
        if out and s.header_ts == out[-1].header_ts:
            stats[f"{feed}_duplicate_header"] += 1
            continue
        out.append(s)
    return out


def iter_feeds(snaps: Iterable[Snapshot], feed: str, stats: Counter) -> Iterator[tuple[Snapshot, gtfs.FeedMessage]]:
    """Decode snapshots one at a time; corrupt files are counted and skipped."""
    for s in snaps:
        try:
            msg = read_feed(s.path)
        except Exception as e:
            stats[f"{feed}_corrupt"] += 1
            log.warning("skipping corrupt %s: %s", s.path.name, _short(e))
            continue
        stats[f"{feed}_decoded"] += 1
        yield s, msg


def _short(e: BaseException) -> str:
    return " ".join(f"{type(e).__name__}: {e}".split())[:200]


# --------------------------------------------------------------------------- writing

def fmt(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float):
        if math.isnan(v):
            return ""
        if v.is_integer() and abs(v) < 1e15:
            return str(int(v))
        return repr(v)
    return str(v)


class CsvWriter:
    """Streams rows to ``path.tmp`` and renames on close, so readers never see a partial file."""

    def __init__(self, path: Path, columns: list[str]):
        self.path = path
        self.columns = columns
        self.tmp = path.with_name(path.name + ".tmp")
        path.parent.mkdir(parents=True, exist_ok=True)
        self._f = open(self.tmp, "w", newline="", encoding="utf-8")
        self._w = csv.writer(self._f, lineterminator="\n")
        self._w.writerow(columns)
        self.rows = 0

    def write(self, row: dict) -> None:
        self._w.writerow([fmt(row.get(c)) for c in self.columns])
        self.rows += 1

    def close(self) -> None:
        self._f.close()
        os.replace(self.tmp, self.path)

    def abort(self) -> None:
        self._f.close()
        try:
            self.tmp.unlink()
        except OSError:
            pass

    def __enter__(self) -> "CsvWriter":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is None:
            self.close()
        else:
            self.abort()


def write_json(path: Path, obj) -> None:
    tmp = path.with_name(path.name + ".tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, indent=2, sort_keys=False, default=_json_default)
        f.write("\n")
    os.replace(tmp, path)


def _json_default(o):
    try:
        import numpy as np

        if isinstance(o, np.integer):
            return int(o)
        if isinstance(o, np.floating):
            return None if math.isnan(o) else float(o)
    except ImportError:  # pragma: no cover
        pass
    if isinstance(o, (Path, date)):
        return str(o)
    raise TypeError(f"not JSON serialisable: {type(o).__name__}")


def setup_logging(level: int = logging.INFO) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    logging.getLogger("urllib3").setLevel(logging.ERROR)


def day_folders(d: date) -> tuple[str, str]:
    return d.isoformat(), (d + timedelta(days=1)).isoformat()
