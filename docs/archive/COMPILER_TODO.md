# TODO: build the temporal network compiler

> Archived working notes from building `GraphCompiler/`. The checkboxes were never updated. For current usage, see [`GraphCompiler/README.md`](../../GraphCompiler/README.md).

**Spec:** [`COMPILER_IMPLEMENTATION.md`](../../GraphCompiler/COMPILER_IMPLEMENTATION.md) is authoritative. This list orders the work and adds the checks; it does not restate the spec. Read the spec fully before task 1.

**Goal:** turn the parser's daily CSVs into a directed temporal multigraph stored as Parquet, plus a NetworkX loader.

- **Node:** a stop.
- **Edge:** one bus traversal from one served stop to the next.
- **Edge weight:** `delay_delta_s`, the delay incurred on that hop.

**Real test data:** `Data/parsed/2026-10-20/` is the **reference day**. Its schema and statistics are already verified, and the spec's *Reference values* table lists the expected counts. More days can be synced by the owner.
**Code location:** `GraphCompiler/`, package `transitnet`.
**Targets:** Linux (Kali) and Windows 10. Plain `venv` + `pyproject.toml`.

## Tasks

- [ ] **0. Schema: already verified on 2026-10-20; encode it in `schema.py`.**
  - All required columns are present.
  - **Extras to use:** `trip_modified` and `detour` (in edges and passages).
  - **Gotchas:**
    - IDs are not numeric: `330B`, `ecs`, `4651058_1`.
    - Booleans are the strings `true` and `false`.
    - An empty string means missing.
    - `active_end_utc` = `32503694400` is a "no end" sentinel.
  - At runtime, still check that the required columns exist.
- [ ] **1. Scaffold.**
  - Create `pyproject.toml` with the spec's dependencies, and the modules `config, schema, discover, build, alerts, nodes, store, validate, load, cli`, plus `__main__`, `compiler.toml` (spec values) and `README.md`.
  - The README gives setup commands for both OSes:
    - Linux: `python3 -m venv .venv && .venv/bin/pip install -e .`
    - Windows: `py -m venv .venv && .venv\Scripts\pip install -e .`
  - Done when `python -m transitnet --help` lists `compile`, `remove` and `info`.
- [ ] **2. Config and CLI.**
  - Load TOML, and let CLI flags override paths.
  - Implement exactly the spec's flags: `--from --to --dates --day-dir --force` for compile, `--dates` for remove.
- [ ] **3. Day discovery and manifest** (spec *Which days*).
  - Default range: `start_date` (2026-10-21) to the newest folder.
  - Explicit days come from `--dates` (looked up under `parsed_root`) or `--day-dir` (any path; date from `parse_report.json`, else the folder name).
  - Explicit days persist across later default runs until `remove`.
  - A day is skipped when the SHA-256 of `edges_traversals.csv` + `alerts.csv` is unchanged, unless `--force`.
- [ ] **4. Readers.**
  - Read every column as `str` (`keep_default_na=False`), then convert explicitly: numbers to float/int with empty as NaN, `true`/`false` to bool, IDs left as str.
  - Check required columns. A day with a missing column fails alone, with the file and column named; the other days continue.
- [ ] **5. Events** (spec *events* table).
  - One output row per input edge row, with no drops.
  - `event_id = f"{service_date}:{trip_id}:{from_seq}"`.
  - `weight = delay_delta_s`.
  - `day_type`: weekday, saturday or sunday, or `holiday` if the date is in config (2026-11-11).
  - `hour_local` and `minute_of_day_local` come from `t_start` via `zoneinfo("America/Halifax")`.
  - Map `trip_modified` to bool and `detour == "off_shape"` to `off_shape`. Both are null if the column is absent.
  - Sort by `t_start`, `src`, `trip_id`. Missing numbers stay NaN.
- [ ] **6. Alert overlap**, vectorised: no Python loop over events × alerts.
  - **Time:** the window is the **intersection** of `[first_seen, last_seen]` and `[active_start, active_end]`, where an end ≥ `32503680000` or empty is open. It must overlap `[t_start, t_end]`.
    - **Never use the union.** Active periods start months earlier and run to "forever", so a union would flag everything.
  - **Target:** **all non-empty** fields of the alert row must match: `route_id` equal, `stop_id` ∈ {`src`, `dst`}, `trip_id` equal.
    - Rows with no target (2 on 2026-10-20) match nothing; count them.
  - Set `alert_any`, and `alert_detour` (the same test with `effect == "DETOUR"`).
- [ ] **7. Flags:** the seven `flag_*` columns exactly as specified. `flag_weight_mismatch` is `|weight − (duration_s − sched_duration_s)| > 1`.
- [ ] **8. Nodes.**
  - Union across compiled days, one row per `stop_id`, taking the newest `schedule_version`.
  - `n_versions`; `moved` when coordinates differ by more than 10 m between versions (haversine).
  - Placeholder rows (null coordinates, `placeholder=true`) for unknown stops seen on edges.
- [ ] **9. Store.**
  - Write `events/service_date=YYYY-MM-DD/part-0.parquet` (hive layout) and `nodes.parquet`, each to a temp file then `os.replace`.
  - Output must be deterministic: same input gives a byte-identical file (stable sort, fixed column order and dtypes, no wall-clock values in the data).
  - Write `manifest.json` and `compile_report.json`.
- [ ] **10. Validation** (spec *Validation*, items 1–7). Rows in ≠ rows out fails the day; everything else is a warning. Print a per-day summary line.
- [ ] **11. Loader and README.**
  - `load_events` (partition pruning and pyarrow filters; `drop_flags`), `load_nodes`, `to_multidigraph` (`key=event_id`; warn above 1 M edges) and `by_trip`.
  - README examples:
    1. One weekday as a MultiDiGraph.
    2. Weekday 07:00–09:00 across days.
    3. One trip's delay propagation, where the cumulative sum of `weight` equals the change in delay.
- [ ] **12. Tests.** All unit tests from the spec (nine plus the three alert and column additions), plus the real-data test on 2026-10-20, gated on the `PARSED_ROOT` environment variable.
- [ ] **13. Run on real data and report back:**
  - `compile --dates 2026-10-20`, then a plain `compile` (adds 21 Oct onward if parsed), then the same `compile` again, which must skip everything.
  - **2026-10-20 must match the spec's *Reference values*:**
    - 132,214 events
    - `flag_weight_mismatch` 0
    - `flag_nonpositive_duration` 212, all with a `tu_final` end
    - `flag_unknown_stop` 29
    - `flag_extreme_weight` 26
    - `flag_bridges_skipped` 2,816
    - `flag_feed_schedule` 1,305
    - chaining 99.995%
    - `weight` median −3 s
  - Any difference is a bug to explain before continuing.
  - Report, per day:
    - events
    - share per `quality`
    - each flag count, with `flag_weight_mismatch` expected to be 0
    - `weight` median/p10/p90
    - trip-chaining share
    - `alert_detour` share
  - Also report: run time, size on disk, the `alert_any`/`alert_detour` shares per route (no route should be 100% alerted all day), and for 2026-10-20 the MultiDiGraph node and edge counts plus approximate RAM.
- [ ] **14. Portability check.** The tests pass on Linux. Confirm by inspection that there's no POSIX-only code (paths, newlines, signals, `fork`). If a Windows machine is available, run `pytest` there.

## Done when

- All tests pass.
- Task 13's numbers are reported, and 2026-10-20 matches the reference values.
- A second identical `compile` changes nothing on disk.
- The README alone is enough to install and use it on Linux and on Windows.

**Out of scope:** the collector, the parser, the VM, aggregation beyond the README examples, and transfer edges.
