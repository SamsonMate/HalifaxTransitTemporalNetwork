"""CSV outputs: nodes, stop passages, edges, alerts; and the multi-day ``combine``."""

from __future__ import annotations

import csv
import logging
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

from google.transit import gtfs_realtime_pb2 as gtfs

from .io import REPORT_NAME, CsvWriter, Snapshot, iter_feeds, parsed_dir

log = logging.getLogger(__name__)

NODE_COLS = ["stop_id", "stop_code", "stop_name", "stop_lat", "stop_lon", "schedule_version"]
PASSAGE_COLS = [
    "service_date", "trip_id", "route_id", "direction_id", "vehicle_id", "stop_sequence", "stop_id",
    "skipped", "sched_utc", "sched_source", "feed_sched_utc", "pass_utc", "pass_source", "pass_window_s",
    "tu_final_utc", "delay_s", "dist_status", "dist_m_at_sched", "dist_approx", "trip_modified", "detour",
    "schedule_version",
]
EDGE_COLS = [
    "service_date", "trip_id", "route_id", "direction_id", "vehicle_id", "from_stop_id", "from_seq",
    "to_stop_id", "to_seq", "sched_from_utc", "sched_to_utc", "pass_from_utc", "pass_to_utc",
    "sched_runtime_s", "obs_runtime_s", "runtime_excess_s", "delay_from_s", "delay_to_s", "delay_delta_s",
    "pass_source_from", "pass_source_to", "quality", "skipped_between", "sched_source", "trip_modified", "detour",
    "schedule_version",
]
ALERT_COLS = [
    "alert_id", "first_seen_utc", "last_seen_utc", "active_start_utc", "active_end_utc", "cause", "effect",
    "route_id", "stop_id", "trip_id", "header_text",
]
OUTPUT_FILES = {
    "nodes_stops.csv": NODE_COLS,
    "stop_passages.csv": PASSAGE_COLS,
    "edges_traversals.csv": EDGE_COLS,
    "alerts.csv": ALERT_COLS,
}


def _diff(a, b):
    return None if a is None or b is None else a - b


def _overlaps(lo: float, hi: float, stretches) -> bool:
    if lo != lo or hi != hi:  # NaN: unplaceable end
        return False
    return any(max(lo, a) < min(hi, b) for a, b in stretches)


def edges_for_run(rows: list[dict], stats: Counter, stretches=()) -> list[dict]:
    """Edges between consecutive served (non-skipped) stops of one run, in sequence order.

    ``stretches`` are the run's off-shape intervals (along-route metres); an edge whose
    span overlaps one is flagged ``detour = off_shape``. Rows carry their position in ``_d``.
    """
    out = []
    served = [r for r in rows if not r["skipped"]]
    for f, t in zip(served[:-1], served[1:]):
        if f["pass_utc"] is None or t["pass_utc"] is None:
            stats["edges_dropped_no_passage"] += 1
            continue
        skipped_between = sum(1 for r in rows if r["skipped"] and f["stop_sequence"] < r["stop_sequence"] < t["stop_sequence"])
        gps_f = f["pass_source"].startswith("gps")
        gps_t = t["pass_source"].startswith("gps")
        obs = t["pass_utc"] - f["pass_utc"]
        sched = _diff(t["sched_utc"], f["sched_utc"])
        out.append({
            "service_date": f["service_date"], "trip_id": f["trip_id"], "route_id": f["route_id"],
            "direction_id": f["direction_id"], "vehicle_id": f["vehicle_id"],
            "from_stop_id": f["stop_id"], "from_seq": f["stop_sequence"],
            "to_stop_id": t["stop_id"], "to_seq": t["stop_sequence"],
            "sched_from_utc": f["sched_utc"], "sched_to_utc": t["sched_utc"],
            "pass_from_utc": f["pass_utc"], "pass_to_utc": t["pass_utc"],
            "sched_runtime_s": sched, "obs_runtime_s": obs, "runtime_excess_s": _diff(obs, sched),
            "delay_from_s": f["delay_s"], "delay_to_s": t["delay_s"],
            "delay_delta_s": _diff(t["delay_s"], f["delay_s"]),
            "pass_source_from": f["pass_source"], "pass_source_to": t["pass_source"],
            "quality": "gps" if gps_f and gps_t else ("mixed" if gps_f or gps_t else "tu_final"),
            "skipped_between": skipped_between, "sched_source": f["sched_source"],
            "trip_modified": f["trip_modified"],
            "detour": "off_shape" if _overlaps(f["_d"], t["_d"], stretches) else "",
            "schedule_version": f["schedule_version"],
        })
    stats["edges_written"] += len(out)
    return out


# --------------------------------------------------------------------------- alerts

def _text(ts: gtfs.TranslatedString) -> str:
    for tr in ts.translation:
        if tr.language.lower().startswith("en"):
            return tr.text
    return ts.translation[0].text if len(ts.translation) else ""


def write_alerts(path: Path, snaps: list[Snapshot], stats: Counter) -> int:
    """One row per alert x informed entity, from folder-D snapshots in header order."""
    seen: dict[str, list] = {}  # id -> [first_seen, last_seen, latest Alert]
    Cause, Effect = gtfs.Alert.Cause, gtfs.Alert.Effect
    for snap, feed in iter_feeds(snaps, "alerts", stats):
        for e in feed.entity:
            if not e.HasField("alert"):
                continue
            try:
                # Copy via bytes: CopyFrom can fuse upb arenas and keep every
                # snapshot's whole buffer alive.
                a = gtfs.Alert.FromString(e.alert.SerializeToString())
                rec = seen.get(e.id)
                if rec is None:
                    seen[e.id] = [snap.header_ts, snap.header_ts, a]
                else:
                    rec[1] = snap.header_ts
                    rec[2] = a
            except Exception:
                stats["alert_entities_unparseable"] += 1
    with CsvWriter(path, ALERT_COLS) as w:
        for aid, (first, last, a) in seen.items():
            ap = a.active_period[0] if len(a.active_period) else None
            base = {
                "alert_id": aid,
                "first_seen_utc": first,
                "last_seen_utc": last,
                "active_start_utc": (ap.start or None) if ap is not None else None,
                "active_end_utc": (ap.end or None) if ap is not None else None,
                "cause": Cause.Name(a.cause) if a.cause in Cause.values() else str(a.cause),
                "effect": Effect.Name(a.effect) if a.effect in Effect.values() else str(a.effect),
                "header_text": _text(a.header_text),
            }
            ents = list(a.informed_entity) or [None]
            for ie in ents:
                row = dict(base)
                if ie is not None:
                    row.update(route_id=ie.route_id, stop_id=ie.stop_id, trip_id=ie.trip.trip_id)
                w.write(row)
        stats["alerts"] = len(seen)
        return w.rows


# --------------------------------------------------------------------------- combine

def combine(archive: Path, d_from: date, d_to: date) -> dict:
    """Concatenate parsed days into ``parsed/combined/``; nodes deduped on (stop_id, schedule_version)."""
    out_dir = archive / "parsed" / "combined"
    days, missing = [], []
    d = d_from
    while d <= d_to:
        pd_ = parsed_dir(archive, d)
        (days if (pd_ / REPORT_NAME).is_file() else missing).append(pd_)
        d += timedelta(days=1)
    counts = {}
    for name, cols in OUTPUT_FILES.items():
        seen_nodes: set[tuple[str, str]] = set()
        with CsvWriter(out_dir / name, cols) as w:
            for day in days:
                src = day / name
                if not src.is_file():
                    continue
                with open(src, newline="", encoding="utf-8") as f:
                    for row in csv.DictReader(f):
                        if name == "nodes_stops.csv":
                            key = (row["stop_id"], row["schedule_version"])
                            if key in seen_nodes:
                                continue
                            seen_nodes.add(key)
                        w.write(row)
            counts[name] = w.rows
    return {"days": [p.name for p in days], "missing": [p.name for p in missing], "rows": counts}
