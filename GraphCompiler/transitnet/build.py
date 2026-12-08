"""One parsed day folder -> the ``events`` table (one row per input traversal, none dropped)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from .alerts import alert_flags, prepare_alerts
from .config import Config
from .schema import (
    ALERT_REQUIRED,
    ALERTS_FILE,
    DAY_TYPES,
    EDGE_OPTIONAL,
    EDGE_REQUIRED,
    EDGES_FILE,
    EVENT_COLUMNS,
    STOP_REQUIRED,
    STOPS_FILE,
    read_csv,
    to_bool,
    to_category,
    to_float,
    to_int,
    to_str,
)


@dataclass
class DayInputs:
    edges: pd.DataFrame
    stops: pd.DataFrame
    alerts: pd.DataFrame


def read_day(folder: Path) -> DayInputs:
    """Read and column-check the three input files (all str; see ``schema.read_csv``)."""
    return DayInputs(
        edges=read_csv(folder / EDGES_FILE, EDGE_REQUIRED, EDGE_OPTIONAL),
        stops=read_csv(folder / STOPS_FILE, STOP_REQUIRED),
        alerts=read_csv(folder / ALERTS_FILE, ALERT_REQUIRED),
    )


def stops_table(raw: pd.DataFrame) -> pd.DataFrame:
    """``nodes_stops.csv`` typed, with ``stop_lat/lon`` renamed to ``lat/lon``."""
    s = pd.DataFrame({
        "stop_id": to_str(raw, "stop_id"),
        "stop_code": to_str(raw, "stop_code"),
        "stop_name": to_str(raw, "stop_name"),
        "lat": to_float(raw, "stop_lat"),
        "lon": to_float(raw, "stop_lon"),
        "schedule_version": to_str(raw, "schedule_version"),
    })
    return s.sort_values(["stop_id", "schedule_version"], kind="stable", na_position="last").reset_index(drop=True)


def day_type(day: date, holidays) -> str:
    if day in holidays:
        return "holiday"
    return {5: "saturday", 6: "sunday"}.get(day.weekday(), "weekday")


def _optional_bool(e: pd.DataFrame, col: str) -> pd.Series:
    return to_bool(e, col) if col in e.columns else pd.Series(pd.NA, index=e.index, dtype="boolean")


def build_events(inputs: DayInputs, day: date, cfg: Config) -> tuple[pd.DataFrame, dict]:
    """Return ``(events, stats)``; events are in ``EVENT_COLUMNS`` order, sorted.

    ``stats`` holds the alert matching counts plus ``service_date_mismatch_rows`` (input rows
    whose ``service_date`` differs from the day being compiled).
    """
    e = inputs.edges
    ev = pd.DataFrame({
        "event_id": f"{day.isoformat()}:" + e["trip_id"] + ":" + e["from_seq"],
        "src": to_str(e, "from_stop_id"),
        "dst": to_str(e, "to_stop_id"),
        "t_start": to_int(e, "pass_from_utc", "Int64"),
        "t_end": to_int(e, "pass_to_utc", "Int64"),
        "weight": to_float(e, "delay_delta_s"),
        "duration_s": to_float(e, "obs_runtime_s"),
        "sched_duration_s": to_float(e, "sched_runtime_s"),
        "delay_from_s": to_float(e, "delay_from_s"),
        "delay_to_s": to_float(e, "delay_to_s"),
        "sched_from_utc": to_int(e, "sched_from_utc", "Int64"),
        "sched_to_utc": to_int(e, "sched_to_utc", "Int64"),
        "trip_id": to_str(e, "trip_id"),
        "route_id": to_str(e, "route_id"),
        "direction_id": to_int(e, "direction_id", "Int8"),
        "vehicle_id": to_str(e, "vehicle_id"),
        "from_seq": to_int(e, "from_seq", "Int16"),
        "to_seq": to_int(e, "to_seq", "Int16"),
        "skipped_between": to_int(e, "skipped_between", "Int16"),
        "quality": to_str(e, "quality"),
        "pass_source_from": to_str(e, "pass_source_from"),
        "pass_source_to": to_str(e, "pass_source_to"),
        "sched_source": to_str(e, "sched_source"),
        "schedule_version": to_str(e, "schedule_version"),
        "trip_modified": _optional_bool(e, "trip_modified"),
        "off_shape": (e["detour"] == "off_shape").astype("boolean") if "detour" in e.columns
        else pd.Series(pd.NA, index=e.index, dtype="boolean"),
    })

    ev = ev.sort_values(["t_start", "src", "trip_id", "from_seq"], kind="stable", na_position="last")
    ev = ev.reset_index(drop=True)

    ev["day_type"] = to_category(pd.Series(day_type(day, cfg.holidays), index=ev.index), DAY_TYPES)
    local = pd.to_datetime(ev["t_start"].astype("float64"), unit="s", utc=True).dt.tz_convert(ZoneInfo(cfg.timezone))
    ev["hour_local"] = local.dt.hour.astype("Int16")
    ev["minute_of_day_local"] = (local.dt.hour * 60 + local.dt.minute).astype("Int16")
    for c in ("quality", "pass_source_from", "pass_source_to", "sched_source", "schedule_version"):
        ev[c] = to_category(ev[c])

    alerts = prepare_alerts(inputs.alerts)
    ev["alert_any"], ev["alert_detour"], stats = alert_flags(ev, alerts)
    stats["service_date_mismatch_rows"] = int((e["service_date"] != day.isoformat()).sum())

    known = set(to_str(inputs.stops, "stop_id").dropna())
    dur, w = ev["duration_s"], ev["weight"]
    ev["flag_nonpositive_duration"] = (dur <= 0).to_numpy()
    ev["flag_extreme_weight"] = (w.abs() > cfg.extreme_weight_s).to_numpy()
    ev["flag_weight_mismatch"] = ((w - (dur - ev["sched_duration_s"])).abs() > 1).to_numpy()
    ev["flag_self_loop"] = (ev["src"].notna() & (ev["src"] == ev["dst"])).to_numpy()
    ev["flag_bridges_skipped"] = (ev["skipped_between"] > 0).fillna(False).astype(bool).to_numpy()
    ev["flag_unknown_stop"] = (~ev["src"].isin(known) | ~ev["dst"].isin(known)).to_numpy()
    ev["flag_feed_schedule"] = (ev["sched_source"] == "feed").to_numpy(dtype=bool, na_value=False)

    return ev[list(EVENT_COLUMNS)], stats
