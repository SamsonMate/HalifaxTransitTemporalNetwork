# Halifax Transit temporal network compiler: implementation instructions

You are implementing a compiler that turns the parser's per-day CSV outputs into one **directed temporal multigraph**, stored as a link stream (event list) in Parquet, plus a small Python loader that builds NetworkX graphs from it.

- **Nodes** are bus stops.
- **Edges** are individual bus traversals from one stop to the next served stop on a trip.
- Each edge exists at its own time, and is **weighted by the delay incurred on that traversal**.

It runs on demand on the owner's Linux laptop (Kali) **and** Windows 10 PC. Code lives in `/home/samson/School/ComplexNetworks/Project/Compiler`, package `transitnet`, installed into a plain `venv` from `pyproject.toml` (the same setup as the parser). It must work identically on both OSes:

- `pathlib` only, with no shell calls and no hard-coded separators.
- `tzdata` is required, since Windows has no time-zone database.
- Open CSVs with `encoding="utf-8"`.
- Guard any multiprocessing with `if __name__ == "__main__"`.

## Ground rules

- Python ≥ 3.11. Dependencies: `pandas`, `numpy`, `pyarrow`, `networkx`, `tzdata`, `pytest`; stdlib `tomllib` and `zoneinfo`. Add no others.
- **Input is read-only.** Never modify or delete anything under the parsed folder.
- Read input columns **by name**, and check the expected columns exist before processing. If a required column is missing, stop that day with a clear error naming the file and column. Ignore extra columns.
- **Keep every traversal.** Nothing is dropped for being suspicious. Problems become boolean `flag_*` columns, and the analyst decides what to filter.
- All times are UTC epoch seconds (int64). Local-time fields (`America/Halifax`) are derived columns only.
- **Compilation is incremental and per day.** Re-compiling must give byte-identical results for unchanged inputs.

## Input (produced by the parser; one folder per service date)

```
<parsed_root>/YYYY-MM-DD/
  edges_traversals.csv   nodes_stops.csv   stop_passages.csv   alerts.csv   parse_report.json
```

Default `parsed_root`: `/home/samson/School/ComplexNetworks/Project/Data/parsed`.

Required columns:

- **`edges_traversals.csv`:** `service_date, trip_id, route_id, direction_id, vehicle_id, from_stop_id, from_seq, to_stop_id, to_seq, sched_from_utc, sched_to_utc, pass_from_utc, pass_to_utc, sched_runtime_s, obs_runtime_s, runtime_excess_s, delay_from_s, delay_to_s, delay_delta_s, pass_source_from, pass_source_to, quality, skipped_between, sched_source, schedule_version`.
- **`nodes_stops.csv`:** `stop_id, stop_code, stop_name, stop_lat, stop_lon, schedule_version`.
- **`alerts.csv`:** `alert_id, first_seen_utc, last_seen_utc, active_start_utc, active_end_utc, cause, effect, route_id, stop_id, trip_id, header_text`.

**Optional columns (present in the real parser output; use them when present, set null when absent):**

- `edges_traversals.csv` has `trip_modified` (`true`/`false`) and `detour` (empty, or `off_shape`) between `sched_source` and `schedule_version`.
- `stop_passages.csv` has the same two columns.

**Reading rules (verified on the real 2026-10-20 output):**

- **Read every column as `str`** with `keep_default_na=False`, then convert explicitly. IDs stay strings: route IDs include `330B` and `ecs`, and trip IDs include `4651058_1`. Never let pandas infer a numeric type.
- **Empty string means missing.** Numeric columns become NaN, ID columns become null.
- **Booleans** are the literal strings `true` and `false`.
- **The alerts file uses a sentinel.** `active_end_utc = 32503694400` (year 3000) means *no end*; treat any value ≥ `32503680000` as open-ended. `active_start_utc` can be months before the service date.
- **`parse_report.json`** has a top-level `service_date`; use it for `--day-dir`.

## Which days

- **Default range:** every day folder dated from `start_date` (config, default `2026-10-21`) through the newest folder present.
- **Explicit days:** `--dates 2026-10-20,2026-10-19` adds days outside the default range by date (looked up under `parsed_root`). `--day-dir PATH` (repeatable) adds any parsed day folder by path, e.g. a test folder elsewhere. Its service date comes from `parse_report.json`, or else from the folder name.
- **Persistence:** explicitly added days **stay in the network** on later default runs, until removed with `remove --dates ...`. Record them in the output's `manifest.json`.
- **Change detection:** a day is (re)compiled only when it is new, `--force` is given, or the SHA-256 of its `edges_traversals.csv` + `alerts.csv` differs from the manifest.

## Output (`<network_root>`, default `.../Project/Data/network`)

```
network/
  events/service_date=YYYY-MM-DD/part-0.parquet   # one partition per day (hive-style)
  nodes.parquet
  manifest.json          # per day: source path, input hashes, row counts, compile time, explicit flag
  compile_report.json    # last run: days compiled/skipped/removed, totals, flag counts, validation results
```

Write each partition atomically: write to a temp file in the same folder, then rename. A failed day leaves its previous partition intact.

### `events` (one row per traversal; sorted by `t_start`, then `src`, then `trip_id`)

| Column | Type | Definition |
|---|---|---|
| `event_id` | string | `"{service_date}:{trip_id}:{from_seq}"`. Stable across recompiles; used as the NetworkX edge key. |
| `src`, `dst` | string | `from_stop_id`, `to_stop_id` |
| `t_start`, `t_end` | int64 | `pass_from_utc`, `pass_to_utc` (when the edge exists) |
| `weight` | float64 | **Delay incurred on this traversal** = `delay_delta_s` (s; positive = time lost) |
| `duration_s`, `sched_duration_s` | float64 | `obs_runtime_s`, `sched_runtime_s` |
| `delay_from_s`, `delay_to_s` | float64 | Delay at each end |
| `sched_from_utc`, `sched_to_utc` | int64 | Scheduled times |
| `service_date` | date | Partition key |
| `day_type` | category | `weekday` / `saturday` / `sunday` / `holiday` (holiday if `service_date` is in config `holidays`) |
| `hour_local`, `minute_of_day_local` | int16 | Of `t_start`, in America/Halifax |
| `trip_id`, `route_id`, `direction_id`, `vehicle_id` | string / int8 / string | Run identity |
| `from_seq`, `to_seq`, `skipped_between` | int16 | |
| `quality`, `pass_source_from`, `pass_source_to`, `sched_source` | category | As produced by the parser |
| `schedule_version` | category | |
| `trip_modified` | bool (nullable) | From the parser. The trip ran under a Halifax Transit trip modification (detour plan). True for about 68% of edges on 2026-10-20, so it's context, not a filter. |
| `off_shape` | bool (nullable) | From the parser: `detour == "off_shape"`, meaning the bus was observed off its scheduled route shape on this hop (196 edges on 2026-10-20) |
| `alert_any`, `alert_detour` | bool | See below |
| `flag_*` | bool | See below |

Keep every input edge. Missing numeric values stay null (NaN), never 0.

**Alert overlap.** An event is `alert_any` when an alert row overlaps it in time and target:

- **Time:** the alert's effective window is the **intersection** of `[first_seen_utc, last_seen_utc]` (when it was actually in the feed) and `[active_start_utc, active_end_utc]` (open-ended at the sentinel or when empty). The window must overlap `[t_start, t_end]`.
  - **Never use the union.** Active periods routinely run from months earlier to "forever", so a union would mark every edge on that route as alerted for the whole collection.
- **Target:** every **non-empty** field of the alert row must match. A `route_id` must equal the edge's route, a `stop_id` must equal `src` or `dst`, and a `trip_id` must equal the edge's trip.
  - Real rows are mostly `route_id+stop_id+trip_id` (1,716 of 1,888), then `route_id+stop_id` (156), `route_id` alone (10) and `stop_id+trip_id` (4).
  - Rows with all three fields empty (2) match nothing; count them in the report.

`alert_detour` is the same test restricted to `effect == "DETOUR"`. Vectorise this with a per-day merge or sort on route and stop. Do not loop in Python over events × alerts.

**Flags** (all bool):

| Flag | Condition |
|---|---|
| `flag_nonpositive_duration` | `duration_s <= 0` |
| `flag_extreme_weight` | `abs(weight) > extreme_weight_s` (config, default 1800) |
| `flag_weight_mismatch` | `abs(weight − (duration_s − sched_duration_s)) > 1`. These should be identical by definition; any mismatch is a parser issue. |
| `flag_self_loop` | `src == dst` |
| `flag_bridges_skipped` | `skipped_between > 0` |
| `flag_unknown_stop` | `src` or `dst` is not in `nodes` |
| `flag_feed_schedule` | `sched_source == "feed"` (extra buses, not measured against the published timetable) |

### `nodes`

One row per `stop_id` across all compiled days: `stop_id, stop_code, stop_name, lat, lon, schedule_version` (the newest version that lists the stop), `n_versions`, and `moved`. `moved` is true if the stop's coordinates differ by more than 10 m between schedule versions. A stop referenced by events but missing from every `nodes_stops.csv` gets a placeholder row with null coordinates and `placeholder = true`.

## Validation (run per day; results go in `compile_report.json` and the console)

Report these. They are warnings, not failures, except where marked:

1. Rows in equals rows out for the day **(failure if not)**.
2. Counts per flag.
3. Share of events per `quality`.
4. **Trip chaining:** within each (`service_date`, `trip_id`), sorted by `from_seq`, the share of consecutive events where `dst` of one equals `src` of the next **and** `t_end` of one equals `t_start` of the next. Report the share.
5. `t_end >= t_start` except where `flag_nonpositive_duration`.
6. Median and p10/p90 of `weight`, for a quick sanity check.
7. Alert rows matching nothing (all target fields empty), and the share of events with `alert_any` and with `alert_detour`.

**Reference values: real parsed day 2026-10-20 (a Tuesday), measured with pandas.** Use them to sanity-check output. Other days will differ, but large departures mean a bug.

| Measure | Value |
|---|---|
| Input edges / output events | 132,214 |
| `quality`: gps / tu_final / mixed | 128,810 / 3,112 / 292 |
| `sched_source = feed` (`flag_feed_schedule`) | 1,305 |
| `skipped_between > 0` (`flag_bridges_skipped`) | 2,816 |
| `flag_weight_mismatch` | **0**. The identity holds exactly, and `runtime_excess_s == delay_delta_s` on every row. |
| `flag_nonpositive_duration` | 212 (42 zero, 170 negative). **All involve a `tu_final` end**; no gps→gps edge is non-positive. |
| `flag_extreme_weight` (\|w\| > 1800 s) | 26 |
| `flag_self_loop` | 0 |
| `flag_unknown_stop` | 29 edges touching 10 stops (`1060 1065 1067 2314 2316 2318 2390 5914 6127 8196`), all on extra buses (`sched_source = feed`) |
| `weight` median / p10 / p90 | −3 / −28 / +38 s |
| Trip chaining | 6 breaks in 128,338 consecutive pairs (99.995%). The parser drops edges almost only for whole trips without data (277 trips) and at trip ends, so there are almost no mid-trip gaps. |
| Nodes in `nodes_stops.csv` | 2,358 (no empty coordinates) |
| Alert rows / distinct alerts | 1,888 / 176; effect DETOUR on 61 rows; 105 rows with the year-3000 end sentinel |
| `trip_modified = true` / `off_shape` | 89,382 / 196 edges |

## Loader (`transitnet/load.py`)

```python
load_events(network_root, start=None, end=None, dates=None, day_types=None, routes=None,
            quality=None, drop_flags=(), columns=None) -> pd.DataFrame
load_nodes(network_root) -> pd.DataFrame
to_multidigraph(events, nodes, weight="weight") -> nx.MultiDiGraph
by_trip(events) -> pandas GroupBy over (service_date, trip_id), each group sorted by from_seq
```

- Defaults load **everything compiled**, with no filters (the default date range applies only at compile time).
- Filters push down to Parquet: partition pruning on `service_date`, and pyarrow filters on the rest. `drop_flags=("flag_extreme_weight", ...)` removes rows where any named flag is true.
- `to_multidigraph`:
  - **Nodes** get all node columns as attributes.
  - **Edges** are added with `key=event_id` and attributes `t_start, t_end, weight, duration_s, trip_id, route_id, quality`, plus the alert columns.
  - If `len(events) > 1_000_000`, emit a warning before building. A month is about 4 M events and will use several GB of RAM in NetworkX.
- A short `README.md` with three examples:
  1. One weekday, as a MultiDiGraph.
  2. A morning-peak time window across all weekdays.
  3. Following one trip's delay propagation with `by_trip`.

## CLI and config

```
python -m transitnet compile [--config PATH] [--from D] [--to D] [--dates D,D] [--day-dir PATH ...] [--force]
python -m transitnet remove  --dates D,D
python -m transitnet info    # days, events, nodes, flag counts, date range, size on disk
```

`compiler.toml` (all paths overridable on the CLI):

```toml
parsed_root  = "/home/samson/School/ComplexNetworks/Project/Data/parsed"
network_root = "/home/samson/School/ComplexNetworks/Project/Data/network"
start_date   = "2026-10-21"
timezone     = "America/Halifax"
holidays     = ["2026-11-11"]   # Remembrance Day
extreme_weight_s = 1800
```

## Tests

**Unit tests** build tiny synthetic parsed day folders:

1. A trip of 4 stops gives 3 events, with correct `event_id`s and weights.
2. IDs like `"0123"`, `"4651058_1"`, `"330B"` and `"ecs"` survive as strings.
3. The `weight == duration − sched_duration` check, and `flag_weight_mismatch` firing on a crafted row.
4. Alert overlap: route-wide, stop-specific, trip-specific, non-overlapping time, and the DETOUR effect.
5. Default range excludes a day before `start_date`; `--dates` adds it; it persists on the next default run; `remove` deletes it.
6. An unchanged day is skipped, a changed `edges_traversals.csv` recompiles, and output is byte-identical on re-run.
7. A missing required column gives a clear error, and other days still compile.
8. `to_multidigraph` keeps parallel edges between the same stop pair as separate keyed edges.
9. `hour_local` across the DST change on 2026-11-01.

**Real-data test** (skipped unless `PARSED_ROOT` is set): compile `2026-10-20` via `--dates`, then assert:

- 132,214 events
- `flag_weight_mismatch` = 0
- `flag_unknown_stop` = 29
- trip chaining ≥ 99.9%
- every event with `flag_nonpositive_duration` has a `tu_final` end
- `alert_any` is **not** true for all events on any route; that would mean a time-window union bug

Unit-test additions:

- An alert with `active_end_utc = 32503694400` and a short `[first_seen, last_seen]` only marks edges inside the seen window.
- An alert with `route_id` + `stop_id` does not mark a different route's edge at that stop.
- `trip_modified` and `detour` map to `trip_modified` and `off_shape`, and are null when the columns are absent.

## Out of scope

Collector, parser, VM, and any analysis or plotting beyond the README examples.
