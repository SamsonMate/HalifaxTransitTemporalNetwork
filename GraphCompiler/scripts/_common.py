"""Shared by the export scripts: arguments, loading, file naming, stop positions, pair summaries.

Exports carry every event and node column and drop nothing; flags stay as columns.
"""

from __future__ import annotations

import argparse
import math
from pathlib import Path

import numpy as np
import pandas as pd

from transitnet.config import Config, load_config
from transitnet.load import load_events, load_nodes
from transitnet.schema import FLAG_COLUMNS

GRAPHS_DIR = "Graphs"
PX_PER_M = 0.1  # 10 m per pixel: the Halifax network is a few thousand pixels wide
NODE_ATTRS = ("stop_code", "stop_name", "lat", "lon", "schedule_version", "n_versions", "moved",
              "placeholder", "position_estimated")
COUNTED = ("alert_any", "alert_detour", "trip_modified", "off_shape", *FLAG_COLUMNS)


def add_common_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("out", type=Path, nargs="?", help="output file (default: under <network_root>/Graphs)")
    p.add_argument("--network-root", type=Path, default=None)
    p.add_argument("--dates", default=None, help="YYYY-MM-DD[,YYYY-MM-DD...] (default: all compiled)")
    p.add_argument("--from", dest="date_from", default=None, help="first service date (inclusive)")
    p.add_argument("--to", dest="date_to", default=None, help="last service date (inclusive)")
    p.add_argument("--aggregate", action="store_true",
                   help="one edge per stop pair with summaries, instead of one edge per traversal")


def load(args) -> tuple[Config, Path, pd.DataFrame, pd.DataFrame]:
    """``(config, network_root, events, nodes)``: every column, nothing filtered out."""
    cfg = load_config()
    root = args.network_root or cfg.network_root
    ev = load_events(root, start=args.date_from, end=args.date_to,
                     dates=args.dates.split(",") if args.dates else None)
    if ev.empty:
        raise SystemExit("no events match those dates")
    return cfg, root, ev, load_nodes(root)


def output_path(args, root: Path, ev: pd.DataFrame, ext: str, suffix: str = "") -> Path:
    """``<network_root>/Graphs/<first>_<last><suffix>.<ext>`` from the dates actually exported."""
    if args.out:
        out = args.out
    else:
        first, last = min(ev["service_date"]), max(ev["service_date"])
        span = first.isoformat() if first == last else f"{first.isoformat()}_{last.isoformat()}"
        out = root / GRAPHS_DIR / f"{span}{'_pairs' if args.aggregate else ''}{suffix}.{ext}"
    out.parent.mkdir(parents=True, exist_ok=True)
    return out


def node_table(ev: pd.DataFrame, nodes: pd.DataFrame) -> pd.DataFrame:
    """Stops on the exported edges, indexed by ``stop_id``: every node column plus ``x``/``y``.

    ``x``/``y`` project lat/lon (equirectangular, ``PX_PER_M`` pixels per metre, north = +y).
    Stops without coordinates are placed at the mean position of their positioned
    neighbours and get ``position_estimated = True``.
    """
    used = pd.unique(pd.concat([ev["src"], ev["dst"]], ignore_index=True).dropna())
    nd = nodes.drop_duplicates("stop_id").set_index("stop_id").reindex(used)
    nd["placeholder"] = nd["placeholder"].fillna(True).astype(bool)  # not even in nodes.parquet
    nd["moved"] = nd["moved"].fillna(False).astype(bool)
    nd["n_versions"] = nd["n_versions"].fillna(0).astype(int)

    lat0, lon0 = nd["lat"].mean(), nd["lon"].mean()
    nd["x"] = (nd["lon"] - lon0) * math.cos(math.radians(lat0)) * 111_320 * PX_PER_M
    nd["y"] = (nd["lat"] - lat0) * 110_540 * PX_PER_M

    links = pd.concat([ev[["src", "dst"]].set_axis(["a", "b"], axis=1),
                       ev[["dst", "src"]].set_axis(["a", "b"], axis=1)]).dropna().drop_duplicates()
    nd["position_estimated"] = False
    while True:  # repeat so chains of unpositioned stops fill in from their ends
        known = nd["x"].notna()
        step = links[~links["a"].map(known) & links["b"].map(known)]
        if step.empty:
            break
        guess = step.assign(x=step["b"].map(nd["x"]), y=step["b"].map(nd["y"])).groupby("a")[["x", "y"]].mean()
        nd.loc[guess.index, ["x", "y"]] = guess.to_numpy()
        nd.loc[guess.index, "position_estimated"] = True
    return nd


def pair_summary(ev: pd.DataFrame) -> pd.DataFrame:
    """One row per (src, dst): counts, delay and duration statistics, flag/alert/quality counts."""
    g = ev.groupby(["src", "dst"], sort=True)
    out = g.agg(
        n_traversals=("event_id", "size"),
        n_trips=("trip_id", "nunique"),
        n_vehicles=("vehicle_id", "nunique"),
        n_days=("service_date", "nunique"),
        routes=("route_id", lambda s: " ".join(sorted(s.dropna().unique()))),
        mean_delay_s=("weight", "mean"),
        median_delay_s=("weight", "median"),
        min_delay_s=("weight", "min"),
        max_delay_s=("weight", "max"),
        total_delay_s=("weight", "sum"),
        std_delay_s=("weight", "std"),
        mean_duration_s=("duration_s", "mean"),
        mean_sched_duration_s=("sched_duration_s", "mean"),
        mean_delay_from_s=("delay_from_s", "mean"),
        mean_delay_to_s=("delay_to_s", "mean"),
        first_t_start=("t_start", "min"),
        last_t_end=("t_end", "max"),
    )
    for c in COUNTED:
        out[f"n_{c}"] = g[c].sum().astype(int)
    for c in ("quality", "sched_source"):
        counts = ev.groupby(["src", "dst", c], observed=True).size().unstack(fill_value=0)
        out = out.join(counts.add_prefix(f"n_{c}_"), how="left")
    counts = [c for c in out.columns if c.startswith("n_")]
    out[counts] = out[counts].fillna(0).astype("int64")
    return out.reset_index()


def py_column(s: pd.Series) -> list:
    """Column as Python values: missing -> None, categories -> str, dates -> ISO string."""
    vals = s.astype(object).where(s.notna(), None).tolist()
    if len(vals) and hasattr(next((v for v in vals if v is not None), None), "isoformat"):
        vals = [v.isoformat() if v is not None else None for v in vals]
    return [None if isinstance(v, float) and math.isnan(v) else
            v.item() if isinstance(v, np.generic) else v for v in vals]
