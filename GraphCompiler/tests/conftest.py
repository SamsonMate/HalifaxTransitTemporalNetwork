"""Synthetic parsed day folders and a config pointing at temp roots."""

from __future__ import annotations

import csv
import json
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from transitnet.schema import ALERT_REQUIRED, EDGE_OPTIONAL, EDGE_REQUIRED, STOP_REQUIRED

# Real column order: trip_modified and detour sit between sched_source and schedule_version.
EDGE_COLUMNS = (*EDGE_REQUIRED[:-1], *EDGE_OPTIONAL, EDGE_REQUIRED[-1])
VERSION = "2026_08_August_20260806"


def utc(y, mo, d, h, mi=0, s=0) -> int:
    return int(datetime(y, mo, d, h, mi, s, tzinfo=timezone.utc).timestamp())


def trip(trip_id, stops, t0, *, day="2026-10-20", route="1", delays=None, run_s=60, **extra) -> list[dict]:
    """Edges for one trip over ``stops``; scheduled hops of ``run_s``; ``delays`` per stop (s)."""
    delays = delays or [0] * len(stops)
    rows = []
    for k in range(len(stops) - 1):
        sf, st = t0 + k * run_s, t0 + (k + 1) * run_s
        pf, pt = sf + delays[k], st + delays[k + 1]
        dd = delays[k + 1] - delays[k]
        rows.append({
            "service_date": day, "trip_id": trip_id, "route_id": route, "direction_id": "0",
            "vehicle_id": "1001", "from_stop_id": stops[k], "from_seq": str(k + 1),
            "to_stop_id": stops[k + 1], "to_seq": str(k + 2),
            "sched_from_utc": str(sf), "sched_to_utc": str(st),
            "pass_from_utc": str(pf), "pass_to_utc": str(pt),
            "sched_runtime_s": str(run_s), "obs_runtime_s": str(pt - pf), "runtime_excess_s": str(dd),
            "delay_from_s": str(delays[k]), "delay_to_s": str(delays[k + 1]), "delay_delta_s": str(dd),
            "pass_source_from": "gps", "pass_source_to": "gps", "quality": "gps",
            "skipped_between": "0", "sched_source": "published",
            "trip_modified": "false", "detour": "", "schedule_version": VERSION,
            **extra,
        })
    return rows


def stop_rows(ids, version=VERSION, lat=44.65, lon=-63.6) -> list[dict]:
    return [{"stop_id": s, "stop_code": s, "stop_name": f"Stop {s}", "stop_lat": str(lat + i * 0.001),
             "stop_lon": str(lon), "schedule_version": version} for i, s in enumerate(ids)]


def alert(alert_id="1", *, route="", stop="", trip_id="", first, last, start="", end="32503694400",
          effect="OTHER_EFFECT") -> dict:
    return {"alert_id": alert_id, "first_seen_utc": str(first), "last_seen_utc": str(last),
            "active_start_utc": str(start), "active_end_utc": str(end), "cause": "CONSTRUCTION",
            "effect": effect, "route_id": route, "stop_id": stop, "trip_id": trip_id, "header_text": "x"}


def _write(path: Path, cols, rows) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(cols), extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def write_day(folder: Path, edges, stops=None, alerts=(), *, service_date=None,
              drop=(), optional=True) -> Path:
    """A parsed day folder. ``drop``: edge columns to omit; ``optional=False`` omits trip_modified/detour."""
    folder.mkdir(parents=True, exist_ok=True)
    cols = [c for c in EDGE_COLUMNS if c not in drop and (optional or c not in EDGE_OPTIONAL)]
    _write(folder / "edges_traversals.csv", cols, edges)
    if stops is None:
        ids = sorted({e["from_stop_id"] for e in edges} | {e["to_stop_id"] for e in edges})
        stops = stop_rows(ids)
    _write(folder / "nodes_stops.csv", STOP_REQUIRED, stops)
    _write(folder / "alerts.csv", ALERT_REQUIRED, alerts)
    _write(folder / "stop_passages.csv", ("service_date",), [])
    (folder / "parse_report.json").write_text(
        json.dumps({"service_date": service_date or folder.name}), encoding="utf-8")
    return folder


@pytest.fixture
def roots(tmp_path):
    """``(parsed_root, network_root, config_path)`` with start_date 2026-10-21."""
    parsed, network = tmp_path / "parsed", tmp_path / "network"
    parsed.mkdir()
    cfg = tmp_path / "compiler.toml"
    cfg.write_text(
        f'parsed_root = "{parsed.as_posix()}"\nnetwork_root = "{network.as_posix()}"\n'
        'start_date = "2026-10-21"\ntimezone = "America/Halifax"\nholidays = ["2026-11-11"]\n'
        "extreme_weight_s = 1800\n",
        encoding="utf-8",
    )
    return parsed, network, cfg


def day_inputs(folder: Path):
    from transitnet.build import read_day
    return read_day(folder)


def build(folder: Path, day: date | None = None):
    """Events for one synthetic folder with default config."""
    from transitnet.build import build_events
    from transitnet.config import Config
    return build_events(day_inputs(folder), day or date.fromisoformat(folder.name), Config())
