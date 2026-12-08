"""Load the compiled network: events and nodes as DataFrames, and NetworkX graphs.

Defaults load everything compiled; filters are pushed down to Parquet (partition pruning
on ``service_date``, pyarrow filters on the rest).
"""

from __future__ import annotations

import warnings
from datetime import date
from pathlib import Path

import networkx as nx
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.dataset as ds
import pyarrow.parquet as pq

from .schema import EVENT_COLUMNS, PARTITION_COLUMN
from .store import EVENTS_DIR, NODES_NAME

LARGE_GRAPH_EVENTS = 1_000_000
EDGE_ATTRS = (
    "t_start", "t_end", "weight", "duration_s", "trip_id", "route_id", "quality",
    "alert_any", "alert_detour",
)

# Column order of a loaded events frame: service_date sits after the scheduled times, as in the spec.
_ORDER = (*EVENT_COLUMNS[:EVENT_COLUMNS.index("sched_to_utc") + 1], PARTITION_COLUMN,
          *EVENT_COLUMNS[EVENT_COLUMNS.index("sched_to_utc") + 1:])


def _date(d) -> date:
    return d if isinstance(d, date) else date.fromisoformat(str(d))


def events_dataset(network_root) -> ds.Dataset:
    root = Path(network_root) / EVENTS_DIR
    if not root.is_dir():
        raise FileNotFoundError(f"no compiled events under {root}; run `python -m transitnet compile` first")
    part = ds.partitioning(pa.schema([(PARTITION_COLUMN, pa.date32())]), flavor="hive")
    return ds.dataset(root, format="parquet", partitioning=part)


def load_events(network_root, start=None, end=None, dates=None, day_types=None, routes=None,
                quality=None, drop_flags=(), columns=None) -> pd.DataFrame:
    """Events as a DataFrame.

    ``start``/``end`` (inclusive) and ``dates`` select service dates; ``day_types``, ``routes``
    and ``quality`` keep rows whose value is in the given list; ``drop_flags`` removes rows
    where any named ``flag_*`` column is true; ``columns`` limits the columns read.
    """
    dataset = events_dataset(network_root)
    expr = None

    def add(e):
        nonlocal expr
        expr = e if expr is None else expr & e

    field = pc.field
    if start is not None:
        add(field(PARTITION_COLUMN) >= pa.scalar(_date(start), pa.date32()))
    if end is not None:
        add(field(PARTITION_COLUMN) <= pa.scalar(_date(end), pa.date32()))
    if dates is not None:
        add(field(PARTITION_COLUMN).isin(pa.array([_date(d) for d in dates], pa.date32())))
    for col, values in (("day_type", day_types), ("route_id", routes), ("quality", quality)):
        if values is not None:
            add(field(col).isin(pa.array([str(v) for v in values], pa.string())))
    for flag in drop_flags:
        if not flag.startswith("flag_"):
            raise ValueError(f"drop_flags takes flag_* column names, got {flag!r}")
        add(~field(flag))

    if columns is not None:
        unknown = sorted(set(columns) - set(_ORDER))
        if unknown:
            raise ValueError(f"unknown column(s): {', '.join(unknown)}")
        columns = [c for c in _ORDER if c in set(columns)]
    table = dataset.to_table(columns=columns, filter=expr).unify_dictionaries()
    df = table.to_pandas()
    return df[[c for c in _ORDER if c in df.columns]]


def load_nodes(network_root) -> pd.DataFrame:
    return pq.read_table(Path(network_root) / NODES_NAME).to_pandas()


def to_multidigraph(events: pd.DataFrame, nodes: pd.DataFrame, weight: str = "weight") -> nx.MultiDiGraph:
    """One node per stop touched by ``events`` (all node columns as attributes); one keyed edge
    per event (``key=event_id``). The edge's ``weight`` attribute is taken from column ``weight``.
    """
    if len(events) > LARGE_GRAPH_EVENTS:
        warnings.warn(
            f"building a MultiDiGraph from {len(events):,} events; about 4 M (one month) needs "
            "several GB of RAM. Filter with load_events first if that is too much.",
            ResourceWarning, stacklevel=2,
        )
    g = nx.MultiDiGraph()
    used = pd.unique(pd.concat([events["src"], events["dst"]], ignore_index=True).dropna())
    attrs = nodes.drop_duplicates("stop_id").set_index("stop_id").reindex(used)
    g.add_nodes_from(zip(attrs.index, attrs.to_dict("records")))

    cols = [c for c in EDGE_ATTRS if c != "weight" and c in events.columns]
    records = events[cols].copy()
    records["weight"] = events[weight].to_numpy()
    g.add_edges_from(zip(events["src"], events["dst"], events["event_id"], records.to_dict("records")))
    return g


def by_trip(events: pd.DataFrame):
    """``groupby`` over (``service_date``, ``trip_id``); each group is ordered by ``from_seq``."""
    s = events.sort_values([PARTITION_COLUMN, "trip_id", "from_seq"], kind="stable")
    return s.groupby([PARTITION_COLUMN, "trip_id"], sort=True, observed=True)
