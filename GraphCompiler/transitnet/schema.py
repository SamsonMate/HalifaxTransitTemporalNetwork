"""Input column contracts and output Parquet schemas.

Verified against the parser's real output for 2026-10-20: IDs are not numeric (``330B``,
``ecs``, ``4651058_1``), booleans are the strings ``true``/``false``, an empty string means
missing, and ``active_end_utc = 32503694400`` (year 3000) means "no end".
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pyarrow as pa

EDGES_FILE = "edges_traversals.csv"
STOPS_FILE = "nodes_stops.csv"
PASSAGES_FILE = "stop_passages.csv"
ALERTS_FILE = "alerts.csv"
REPORT_FILE = "parse_report.json"
HASHED_FILES = (EDGES_FILE, ALERTS_FILE)

OPEN_END = 32503680000  # active_end_utc at or above this is open-ended


class DayError(RuntimeError):
    """A problem that fails one day; other days continue."""


# --------------------------------------------------------------------------- input

EDGE_REQUIRED = (
    "service_date", "trip_id", "route_id", "direction_id", "vehicle_id",
    "from_stop_id", "from_seq", "to_stop_id", "to_seq",
    "sched_from_utc", "sched_to_utc", "pass_from_utc", "pass_to_utc",
    "sched_runtime_s", "obs_runtime_s", "runtime_excess_s",
    "delay_from_s", "delay_to_s", "delay_delta_s",
    "pass_source_from", "pass_source_to", "quality", "skipped_between",
    "sched_source", "schedule_version",
)
EDGE_OPTIONAL = ("trip_modified", "detour")

STOP_REQUIRED = ("stop_id", "stop_code", "stop_name", "stop_lat", "stop_lon", "schedule_version")

ALERT_REQUIRED = (
    "alert_id", "first_seen_utc", "last_seen_utc", "active_start_utc", "active_end_utc",
    "cause", "effect", "route_id", "stop_id", "trip_id", "header_text",
)


def require_columns(df: pd.DataFrame, cols, path: Path) -> None:
    missing = [c for c in cols if c not in df.columns]
    if missing:
        raise DayError(f"{path}: missing required column(s): {', '.join(missing)}")


def read_csv(path: Path, required, optional=()) -> pd.DataFrame:
    """Every column as ``str`` with ``""`` for missing; required columns checked; extras dropped."""
    if not path.is_file():
        raise DayError(f"{path}: file not found")
    df = pd.read_csv(path, dtype=str, keep_default_na=False, encoding="utf-8")
    require_columns(df, required, path)
    df = df[[c for c in (*required, *optional) if c in df.columns]].astype(object)
    df.attrs["path"] = str(path)
    return df


# --------------------------------------------------------------------------- converters
# All take a column read as str ("" = missing); ``df.attrs["path"]`` names the file in errors.

def _where(df: pd.DataFrame, col: str) -> str:
    return f"{df.attrs.get('path', '<input>')}: column {col}"


def to_str(df: pd.DataFrame, col: str) -> pd.Series:
    s = df[col]
    return s.where(s != "", None).astype(object)


def to_float(df: pd.DataFrame, col: str) -> pd.Series:
    s = df[col]
    try:
        return pd.to_numeric(s.where(s != "", None), errors="raise").astype("float64")
    except (ValueError, TypeError) as exc:
        raise DayError(f"{_where(df, col)}: non-numeric value ({exc})") from exc


def to_int(df: pd.DataFrame, col: str, dtype: str) -> pd.Series:
    """Nullable integer (``"Int64"``, ``"Int16"``, ``"Int8"``)."""
    v = to_float(df, col)
    if (v.dropna() % 1 != 0).any():
        raise DayError(f"{_where(df, col)}: non-integer value")
    return v.astype(dtype)


def to_bool(df: pd.DataFrame, col: str) -> pd.Series:
    s = df[col]
    bad = ~s.isin(("true", "false", ""))
    if bad.any():
        raise DayError(f"{_where(df, col)}: expected true/false, got {s[bad].iloc[0]!r}")
    return s.map({"true": True, "false": False, "": None}).astype("boolean")


def to_category(values: pd.Series, categories=None) -> pd.Categorical:
    """Categorical with sorted categories, so identical input always gives identical output."""
    if categories is None:
        categories = sorted(values.dropna().unique())
    return pd.Categorical(values, categories=list(categories))


# --------------------------------------------------------------------------- output

DAY_TYPES = ("weekday", "saturday", "sunday", "holiday")

FLAG_COLUMNS = (
    "flag_nonpositive_duration",
    "flag_extreme_weight",
    "flag_weight_mismatch",
    "flag_self_loop",
    "flag_bridges_skipped",
    "flag_unknown_stop",
    "flag_feed_schedule",
)

CATEGORY_COLUMNS = (
    "day_type", "quality", "pass_source_from", "pass_source_to", "sched_source", "schedule_version",
)

_DICT = pa.dictionary(pa.int32(), pa.string())

# service_date is the hive partition key, so it is not stored inside the files.
EVENTS_SCHEMA = pa.schema([
    ("event_id", pa.string()),
    ("src", pa.string()),
    ("dst", pa.string()),
    ("t_start", pa.int64()),
    ("t_end", pa.int64()),
    ("weight", pa.float64()),
    ("duration_s", pa.float64()),
    ("sched_duration_s", pa.float64()),
    ("delay_from_s", pa.float64()),
    ("delay_to_s", pa.float64()),
    ("sched_from_utc", pa.int64()),
    ("sched_to_utc", pa.int64()),
    ("day_type", _DICT),
    ("hour_local", pa.int16()),
    ("minute_of_day_local", pa.int16()),
    ("trip_id", pa.string()),
    ("route_id", pa.string()),
    ("direction_id", pa.int8()),
    ("vehicle_id", pa.string()),
    ("from_seq", pa.int16()),
    ("to_seq", pa.int16()),
    ("skipped_between", pa.int16()),
    ("quality", _DICT),
    ("pass_source_from", _DICT),
    ("pass_source_to", _DICT),
    ("sched_source", _DICT),
    ("schedule_version", _DICT),
    ("trip_modified", pa.bool_()),
    ("off_shape", pa.bool_()),
    ("alert_any", pa.bool_()),
    ("alert_detour", pa.bool_()),
    *[(f, pa.bool_()) for f in FLAG_COLUMNS],
])
EVENT_COLUMNS = tuple(EVENTS_SCHEMA.names)
PARTITION_COLUMN = "service_date"

STOPS_SCHEMA = pa.schema([
    ("stop_id", pa.string()),
    ("stop_code", pa.string()),
    ("stop_name", pa.string()),
    ("lat", pa.float64()),
    ("lon", pa.float64()),
    ("schedule_version", pa.string()),
])

NODES_SCHEMA = pa.schema([
    *STOPS_SCHEMA,
    ("n_versions", pa.int16()),
    ("moved", pa.bool_()),
    ("placeholder", pa.bool_()),
])
NODE_COLUMNS = tuple(NODES_SCHEMA.names)
