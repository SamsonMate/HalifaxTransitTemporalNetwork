"""Load and clean the parsed Halifax Transit days used for the time frame metrics.

Edge delay  = runtime_excess_s on a stop-to-stop traversal (observed - scheduled runtime),
              the same quantity used as edge weight in the compiled network.
Node delay  = delay_s at a stop passage (observed pass time - scheduled time).

Time of day is local Halifax time on a 04:00-04:00 service day, stored as seconds
since 04:00 ("sod"), matching the 0400-0400 delay heatmap GIF.
"""
import os
from pathlib import Path
import numpy as np
import pandas as pd

PARSED = Path(os.environ.get("PARSED_ROOT") or Path(__file__).resolve().parents[1] / "Data" / "parsed")
CACHE = Path(__file__).with_name("cache")
DAYS = [d.strftime("%Y-%m-%d") for d in pd.date_range("2026-10-21", "2026-11-20")]
DAY_START_H = 4
TZ = "America/Halifax"

EDGE_COLS = ["service_date", "trip_id", "route_id", "direction_id", "from_stop_id", "from_seq",
             "to_stop_id", "to_seq", "pass_from_utc", "sched_runtime_s", "obs_runtime_s",
             "runtime_excess_s", "delay_from_s", "delay_to_s", "skipped_between", "sched_source",
             "detour"]
NODE_COLS = ["service_date", "trip_id", "route_id", "stop_sequence", "stop_id", "skipped",
             "sched_utc", "pass_utc", "pass_source", "delay_s", "sched_source"]

STR_DTYPES = {"trip_id": str, "route_id": str, "detour": str, "sched_source": str, "pass_source": str}

MAX_EDGE_EXCESS = 1800   # |runtime excess| above 30 min treated as bad data
MAX_NODE_DELAY = 3600    # |stop delay| above 60 min treated as bad data

# DST ended 02:00 on 2026-11-01. In the parsed files behind the published results, passages after
# 01:00 local on the 2026-10-31 service day carry a one-hour schedule offset (delays read ~ +3550 s),
# so that tail is dropped. The parser now corrects the offset (Parser/README.md, difference 7), but
# older files keep it until re-parsed, and the published numbers were computed with this cut.
# Remove it only after re-parsing that day, and then recompute every result.
DST_DAY, DST_CUT_SOD = "2026-10-31", (25 - DAY_START_H) * 3600

# Routes under an all-day construction detour alert for most of the period (compile_report.json).
DETOUR_ROUTES = {"192", "194", "196", "330A", "330B", "64"}


def _sod(utc_seconds: pd.Series) -> np.ndarray:
    local = pd.to_datetime(utc_seconds, unit="s", utc=True).dt.tz_convert(TZ)
    secs = local.dt.hour * 3600 + local.dt.minute * 60 + local.dt.second
    return ((secs - DAY_START_H * 3600) % 86400).to_numpy(np.int32)


def _clean_edges(e: pd.DataFrame) -> pd.DataFrame:
    n0 = len(e)
    e = e[(e.skipped_between == 0) & (e.obs_runtime_s > 0) & (e.sched_source == "published")
          & e.detour.isna() & (e.runtime_excess_s.abs() <= MAX_EDGE_EXCESS)]
    e = e.drop(columns=["skipped_between", "sched_source", "detour"]).copy()
    e["sod"] = _sod(e.pass_from_utc)
    e["route_id"] = e.route_id.astype(str)
    e = e[~((e.service_date == DST_DAY) & (e.sod >= DST_CUT_SOD))]
    return e, n0


def _clean_nodes(s: pd.DataFrame) -> pd.DataFrame:
    n0 = len(s)
    s = s[(~s.skipped.astype(bool)) & (s.pass_source != "none") & s.delay_s.notna()
          & (s.sched_source == "published") & (s.delay_s.abs() <= MAX_NODE_DELAY)]
    s = s.drop(columns=["skipped", "pass_source", "sched_source"]).copy()
    s["sod"] = _sod(s.sched_utc)
    s["route_id"] = s.route_id.astype(str)
    s["delay_s"] = s.delay_s.astype(np.int32)
    s = s[~((s.service_date == DST_DAY) & (s.sod >= DST_CUT_SOD))]
    return s, n0


def load(force: bool = False):
    """Return (edges, nodes, stops, cleaning_log). Cached as pickles after the first run."""
    CACHE.mkdir(exist_ok=True)
    paths = {k: CACHE / f"{k}.pkl" for k in ("edges", "nodes", "stops", "log")}
    if not force and all(p.exists() for p in paths.values()):
        return tuple(pd.read_pickle(paths[k]) for k in ("edges", "nodes", "stops", "log"))

    edges, nodes, log = [], [], []
    for day in DAYS:
        e, ne = _clean_edges(pd.read_csv(PARSED / day / "edges_traversals.csv", usecols=EDGE_COLS, dtype=STR_DTYPES, low_memory=False))
        s, ns = _clean_nodes(pd.read_csv(PARSED / day / "stop_passages.csv", usecols=NODE_COLS, dtype=STR_DTYPES, low_memory=False))
        edges.append(e)
        nodes.append(s)
        log.append({"day": day, "edge_rows": ne, "edge_kept": len(e), "node_rows": ns, "node_kept": len(s)})
        print(f"{day}: edges {len(e)}/{ne}  nodes {len(s)}/{ns}", flush=True)
    edges = pd.concat(edges, ignore_index=True)
    nodes = pd.concat(nodes, ignore_index=True)
    for df in (edges, nodes):
        df["service_date"] = df.service_date.astype("category")
    stops = (pd.read_csv(PARSED / DAYS[-1] / "nodes_stops.csv")
             .drop_duplicates("stop_id").set_index("stop_id")[["stop_name", "stop_lat", "stop_lon"]])
    log = pd.DataFrame(log)
    for k, v in (("edges", edges), ("nodes", nodes), ("stops", stops), ("log", log)):
        v.to_pickle(paths[k])
    return edges, nodes, stops, log


if __name__ == "__main__":
    e, n, s, log = load(force=True)
    print(log.sum(numeric_only=True))
    print(e.shape, n.shape, s.shape)
