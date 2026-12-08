"""``nodes.parquet``: the union of every compiled day's stops, plus placeholders."""

from __future__ import annotations

import re
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.dataset as ds
import pyarrow.parquet as pq

from .schema import NODE_COLUMNS, NODES_SCHEMA
from .store import EVENTS_DIR, NODES_NAME, STOPS_DIR, parquet_bytes, write_bytes_if_changed

MOVED_M = 10.0
EARTH_R_M = 6_371_008.8
_VERSION_DATE = re.compile(r"(\d{8})$")


def version_key(v) -> tuple:
    """Order schedule versions by their trailing YYYYMMDD (``2026_08_August_20260806``), then text."""
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return (0, "", "")
    m = _VERSION_DATE.search(str(v))
    return (1, m.group(1) if m else "", str(v))


def haversine_m(lat1, lon1, lat2, lon2):
    p1, p2 = np.radians(lat1), np.radians(lat2)
    dp, dl = p2 - p1, np.radians(np.asarray(lon2) - np.asarray(lon1))
    a = np.sin(dp / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dl / 2) ** 2
    return 2 * EARTH_R_M * np.arcsin(np.sqrt(a))


def _event_stops(root: Path) -> set[str]:
    events = root / EVENTS_DIR
    if not events.exists():
        return set()
    t = ds.dataset(events, format="parquet", partitioning="hive").to_table(columns=["src", "dst"])
    return {s for col in ("src", "dst") for s in t.column(col).unique().to_pylist() if s is not None}


def build_nodes(root: Path) -> pd.DataFrame:
    files = sorted((root / STOPS_DIR).glob("*.parquet")) if (root / STOPS_DIR).exists() else []
    if files:
        s = pd.concat([pq.read_table(f).to_pandas() for f in files], ignore_index=True)
        s = s.dropna(subset=["stop_id"])
    else:
        s = pd.DataFrame({c: pd.Series(dtype=object) for c in ("stop_id", "stop_code", "stop_name", "schedule_version")})
        s["lat"], s["lon"] = pd.Series(dtype=float), pd.Series(dtype=float)

    # Later days win within one version; then the newest version per stop is the node row.
    s = s.drop_duplicates(["stop_id", "schedule_version"], keep="last").copy()
    s["_vkey"] = s["schedule_version"].map(version_key)
    s = s.sort_values(["stop_id", "_vkey"], kind="stable")
    nodes = s.groupby("stop_id", sort=True).tail(1).set_index("stop_id")
    nodes["n_versions"] = s.groupby("stop_id")["schedule_version"].nunique()

    # moved: any two versions of a stop more than MOVED_M apart.
    pts = s[["stop_id", "lat", "lon"]].drop_duplicates()
    pairs = pts.merge(pts, on="stop_id", suffixes=("_a", "_b"))
    pairs["d"] = haversine_m(pairs["lat_a"], pairs["lon_a"], pairs["lat_b"], pairs["lon_b"])
    nodes["moved"] = pairs.groupby("stop_id")["d"].max().reindex(nodes.index).gt(MOVED_M)
    nodes["placeholder"] = False
    nodes = nodes.reset_index()

    missing = sorted(_event_stops(root) - set(nodes["stop_id"]))
    if missing:
        ph = pd.DataFrame({"stop_id": missing, "n_versions": 0, "moved": False, "placeholder": True})
        nodes = pd.concat([nodes, ph], ignore_index=True)

    nodes = nodes.sort_values("stop_id", kind="stable").reset_index(drop=True)
    nodes["n_versions"] = nodes["n_versions"].fillna(0).astype("int16")
    nodes["moved"] = nodes["moved"].fillna(False).astype(bool)
    nodes["placeholder"] = nodes["placeholder"].astype(bool)
    return nodes[list(NODE_COLUMNS)]


def write_nodes(root: Path) -> tuple[pd.DataFrame, bool]:
    nodes = build_nodes(root)
    return nodes, write_bytes_if_changed(root / NODES_NAME, parquet_bytes(nodes, NODES_SCHEMA))
