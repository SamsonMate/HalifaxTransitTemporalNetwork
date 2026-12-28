# transitnet: Halifax Transit temporal network compiler

Turns the parser's daily CSV folders into one **directed temporal multigraph**, stored as a
link stream in Parquet, plus a loader that builds NetworkX graphs.

- **Node:** a bus stop.
- **Edge (event):** one bus going from one served stop to the next on a trip, at its own time
  (`t_start` to `t_end`, UTC epoch seconds).
- **Weight:** `weight` = `delay_delta_s`, the delay incurred on that hop in seconds (positive means time lost).

Nothing is dropped. Suspicious traversals are kept and marked with `flag_*` columns; you
decide what to filter. The full definition is in `COMPILER_IMPLEMENTATION.md`.

## Setup

Python 3.11 or newer. From this folder:

**Linux**
```sh
python3 -m venv .venv && .venv/bin/pip install -e .
```

**Windows 10** (PowerShell or cmd)
```bat
py -m venv .venv && .venv\Scripts\pip install -e .
```

For the tests, add the extras: `pip install -e ".[test]"`.

By default `compiler.toml` reads `../Data/parsed` and writes `../Data/network`, relative to this
folder. If your data is elsewhere, edit `parsed_root` and `network_root` there. On Windows,
use forward slashes (`"C:/Users/me/Data/parsed"`) or doubled backslashes. You can also keep
several config files and pick one with `--config`.

## Use

Run these with the venv's Python (`.venv/bin/python` on Linux, `.venv\Scripts\python` on Windows):

```sh
python -m transitnet compile                         # every day from start_date to the newest folder
python -m transitnet compile --dates 2026-10-20      # add days outside that range (kept on later runs)
python -m transitnet compile --day-dir PATH          # add any parsed day folder (repeatable; kept)
python -m transitnet compile --from 2026-10-25 --to 2026-10-31   # this range instead, this run only
python -m transitnet compile --force                 # recompile even if the inputs are unchanged
python -m transitnet remove --dates 2026-10-20       # remove days (a later plain compile won't re-add them)
python -m transitnet info                            # days, events, nodes, flag counts, size
```

A day is recompiled only when it is new, `--force` is given, or the SHA-256 of its
`edges_traversals.csv` or `alerts.csv` has changed. Re-running on unchanged input leaves the
output untouched; recompiling gives byte-identical files. A day that fails, for example
because of a missing column, is reported and keeps its previous output, and the other days
still compile. The exit code is 1 if any day failed.

Each compiled day prints a one-line summary with quality shares, flag counts, trip chaining,
weight median/p10/p90 and alert shares. Full details are in `compile_report.json`.

### Output (`network_root`)

```
events/service_date=YYYY-MM-DD/part-0.parquet   one row per traversal, sorted by t_start, src, trip_id
nodes.parquet                                   one row per stop across all compiled days
stops/YYYY-MM-DD.parquet                        each day's stop list (used to rebuild nodes.parquet)
manifest.json                                   per day: source, input hashes, counts, explicit; removed days
compile_report.json                             the last run: compiled/skipped/failed/removed, totals, validation
```

The useful columns:

| Columns | Meaning |
|---|---|
| `src`, `dst`, `t_start`, `t_end`, `weight`, `event_id` | the edge itself |
| `trip_id`, `route_id`, `direction_id`, `vehicle_id`, `from_seq`, `to_seq` | which run it was |
| `day_type`, `hour_local`, `minute_of_day_local`, `service_date` | time grouping (local time is America/Halifax) |
| `trip_modified`, `off_shape` | parser context: the trip ran under a detour plan, or the bus was off its route shape |
| `alert_any`, `alert_detour` | a service alert covered this edge in time and target |
| `flag_nonpositive_duration`, `flag_extreme_weight`, `flag_weight_mismatch`, `flag_self_loop`, `flag_bridges_skipped`, `flag_unknown_stop`, `flag_feed_schedule` | data-quality flags |

Stops that appear on edges but in no stop list get a `nodes` row with `placeholder = True`
and no coordinates.

## Loading in Python

```python
from transitnet.load import load_events, load_nodes, to_multidigraph, by_trip

NET = "../Data/network"   # your network_root
```

`load_events(NET, start=, end=, dates=, day_types=, routes=, quality=, drop_flags=, columns=)`
loads everything compiled by default. The filters are applied while reading. `drop_flags`
removes rows where any named flag is true.

### 1. One weekday as a MultiDiGraph

```python
events = load_events(NET, dates=["2026-10-20"], drop_flags=("flag_nonpositive_duration",))
G = to_multidigraph(events, load_nodes(NET))
print(G.number_of_nodes(), G.number_of_edges())

# Edges are keyed by event_id, so parallel trips between two stops stay separate.
for key, attrs in G.get_edge_data("6108", "7610").items():
    print(key, attrs["t_start"], attrs["weight"], attrs["route_id"])
```

A day is about 130 k edges and a few hundred MB of RAM. `to_multidigraph` warns above
1 M events: a month is about 4 M and needs several GB, so filter first.

### 2. Weekday morning peak (07:00 to 09:00) across all days

```python
peak = load_events(NET, day_types=["weekday"],
                   columns=["src", "dst", "event_id", "t_start", "t_end", "weight", "duration_s",
                            "trip_id", "route_id", "quality", "alert_any", "alert_detour",
                            "hour_local", "service_date"])
peak = peak[peak["hour_local"].between(7, 8)]
G_peak = to_multidigraph(peak, load_nodes(NET))

# Mean delay picked up per stop pair in the peak:
print(peak.groupby(["src", "dst"])["weight"].mean().sort_values().tail(10))
```

### 3. Following one trip's delay propagation

```python
events = load_events(NET, dates=["2026-10-20"])
trips = by_trip(events)                         # groups by (service_date, trip_id), ordered by from_seq
longest = max(trips.groups, key=lambda k: len(trips.groups[k]))
trip = trips.get_group(longest)

trip = trip.assign(cum_delay=trip["delay_from_s"].iloc[0] + trip["weight"].cumsum())
print(trip[["from_seq", "src", "dst", "weight", "delay_to_s", "cum_delay"]])

# The cumulative sum of weight equals the change in delay along the trip:
assert abs(trip["weight"].sum() - (trip["delay_to_s"].iloc[-1] - trip["delay_from_s"].iloc[0])) < 1e-6
```

## Visualising

Two scripts export the network with stops at their map positions, projected from lat/lon.
Nothing is dropped: flagged hops are exported, with their flags as columns.

```sh
python scripts/export_cytoscape.py --dates 2026-10-20 [--hours 7-8] [--aggregate]          # Cytoscape (static)
python scripts/export_gexf.py --from 2026-10-20 --to 2026-10-30 [--aggregate [--bin 15]]  # Gephi (timeline)
```

- **Default: every traversal is its own edge** (id `event_id`) carrying all 37 event columns. A day
  is about 130 MB for Cytoscape and 200 MB for Gephi.
  - In Gephi, each edge exists from `t_start` to `t_end`.
  - Gephi reserves the name `weight`, so the delay column appears there as `delay_delta_s` and
    each edge's Gephi weight is 1.
- **`--aggregate`: one edge per stop pair.** Each edge carries:
  - traversal, trip, vehicle and day counts, plus routes;
  - delay mean, median, min, max, total and standard deviation;
  - mean durations;
  - counts of every flag, alert, `trip_modified`, `off_shape`, `quality` and `sched_source` value.

  The Gephi version also has per-bin `n_traversals_bin` and `mean_delay_s_bin` for the timeline.
- **Every stop** carries every node column, including `latitude`/`longitude` in Gephi for its
  GeoLayout plugin. Placeholder stops have no coordinates. They are placed at the average position
  of the stops they connect to and marked `position_estimated`.

Files go to `<network_root>/Graphs/`, named after the first and last service dates they contain:

- **Several days:** `2026-10-20_2026-10-30.gexf`.
- **One day:** `2026-10-20.gexf`.
- **Options** add a suffix: `_pairs` for `--aggregate`, `_h7-8` for `--hours`, `_bin5` for a non-default `--bin`.
- **Leaving out the dates** exports every compiled day.

Pass an output path as the first argument to write somewhere else.

- **Cytoscape:** File → Import → Network from File. Don't re-run a layout, because that replaces the map positions.
- **Gephi:** File → Open. Set "Edges merge strategy" to *Don't merge* so parallel traversals stay
  separate, then open Window → Timeline.

## Tests

```sh
.venv/bin/python -m pytest                       # Windows: .venv\Scripts\python -m pytest
PARSED_ROOT=/path/to/Data/parsed .venv/bin/python -m pytest   # also checks the real 2026-10-20 day
```

On Windows, set the variable first: `set PARSED_ROOT=C:/path/to/Data/parsed` (cmd) or
`$env:PARSED_ROOT="C:/path/to/Data/parsed"` (PowerShell).
