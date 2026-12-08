"""Which day folders take part in a compile, and whether each one changed."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from .config import Config
from .schema import HASHED_FILES, REPORT_FILE, DayError

log = logging.getLogger(__name__)

DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass(frozen=True)
class DaySource:
    day: date
    path: Path
    explicit: bool


def date_dirs(parsed_root: Path) -> dict[date, Path]:
    """``YYYY-MM-DD`` folders directly under ``parsed_root``."""
    if not parsed_root.is_dir():
        return {}
    out = {}
    for p in parsed_root.iterdir():
        if p.is_dir() and DATE_DIR_RE.match(p.name):
            try:
                out[date.fromisoformat(p.name)] = p
            except ValueError:
                continue
    return out


def day_dir_date(path: Path) -> date:
    """Service date of a ``--day-dir`` folder: ``parse_report.json``, else the folder name."""
    report = path / REPORT_FILE
    if report.is_file():
        try:
            return date.fromisoformat(json.loads(report.read_text(encoding="utf-8"))["service_date"])
        except (ValueError, KeyError, TypeError) as exc:
            log.warning("%s: no usable service_date (%s); using the folder name", report, exc)
    try:
        return date.fromisoformat(path.name)
    except ValueError:
        raise DayError(f"{path}: cannot tell its service date (no {REPORT_FILE}, folder not YYYY-MM-DD)") from None


def input_hashes(folder: Path) -> dict[str, str]:
    """SHA-256 per change-detection file."""
    out = {}
    for name in HASHED_FILES:
        path = folder / name
        if not path.is_file():
            raise DayError(f"{path}: file not found")
        h = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        out[name] = h.hexdigest()
    return out


def plan_days(cfg: Config, manifest: dict, *, date_from: date | None = None, date_to: date | None = None,
              dates=(), day_dirs=()) -> tuple[dict[date, DaySource], list[str]]:
    """Days to consider this run, and problems found while resolving them.

    Range days run from ``date_from`` (default ``start_date``) to ``date_to`` (default the newest
    folder), minus removed days. Explicit days (``--dates``, ``--day-dir``, and those recorded
    in the manifest) are always included; naming one again clears its removal.
    """
    available = date_dirs(cfg.parsed_root)
    excluded = {date.fromisoformat(d) for d in manifest["excluded"]}
    problems: list[str] = []
    plan: dict[date, DaySource] = {}

    if available:
        lo = date_from or cfg.start_date
        hi = date_to or max(available)
        for d, p in available.items():
            if lo <= d <= hi and d not in excluded:
                plan[d] = DaySource(d, p, False)

    for ds, entry in manifest["days"].items():
        if entry.get("explicit"):
            d, p = date.fromisoformat(ds), Path(entry["source"])
            if p.is_dir():
                plan[d] = DaySource(d, p, True)
            else:
                log.warning("%s: source %s is gone; keeping its compiled partition", ds, p)

    for d in dates:
        p = cfg.parsed_root / d.isoformat()
        if p.is_dir():
            plan[d] = DaySource(d, p, True)
        else:
            problems.append(f"{d}: no folder {p}")

    for p in day_dirs:
        p = Path(p).expanduser().resolve()
        if not p.is_dir():
            problems.append(f"{p}: not a folder")
            continue
        try:
            d = day_dir_date(p)
        except DayError as exc:
            problems.append(str(exc))
            continue
        plan[d] = DaySource(d, p, True)

    for d, src in plan.items():
        if src.explicit:
            manifest["excluded"] = [x for x in manifest["excluded"] if x != d.isoformat()]
    return dict(sorted(plan.items())), problems
