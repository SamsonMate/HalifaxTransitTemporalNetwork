# Halifax Transit delay parser: implementation instructions

You are implementing an offline parser that turns archived Halifax Transit GTFS-Realtime snapshots into per-stop passage times, delays, and a stop-to-stop edge list for a temporal graph. The design rationale is in "Halifax Transit Delay Parser: Design v2". This file is the build spec. Where they differ, follow this file.

## Ground rules

- Python ≥ 3.11, pandas + numpy, `gtfs-realtime-bindings>=3.0.0` (needs `StopTimeEvent.scheduled_time`), `requests` (for the health ping only), `tzdata`, and `pytest`. Use stdlib `tomllib` and `zoneinfo`. Add no other dependencies.
- **Primary host:** the Azure VM `CNProjectVM` (Linux, about 3.8 GiB RAM as measured after resizing), next to the collector, which must never be starved. Stream snapshots one file at a time and never hold a day of parsed protobufs in memory. Store fixes as numpy arrays, not per-row Python objects. **Keep peak RSS under 1 GB**, leaving ample room for the collector and the OS.
- **Secondary host:** a Windows 10 PC, used for re-parsing old days. The code must run there unchanged:
  - Use `pathlib` everywhere and no shell commands.
  - `tzdata` is required, because Windows has no IANA time-zone database for `zoneinfo`.
  - Open CSVs with `newline=""` and `encoding="utf-8"`.
  - Guard any multiprocessing with `if __name__ == "__main__"`.
  - Nothing may depend on file permissions or symlinks.
- **One service day per run.** Every key includes the service date. The same `trip_id` runs every weekday.
- All internal times are UTC epoch seconds (int). Local time (`America/Halifax`) is used only to compute scheduled times and to name folders.
- Never fail a whole day on one bad input. Skip corrupt `.pb.gz` files and unparseable entities, count them in the report, and continue.
- Every threshold comes from `config.toml`. Write the resolved config into each day's report.

## Input layout (written by the collector)

```
archive/
  YYYY-MM-DD/                      # local (America/Halifax) date of fetch time
    vehicles/vehicles_<epoch>.pb.gz
    tripupdates/tripupdates_<epoch>.pb.gz
    alerts/alerts_<epoch>.pb.gz
  static/
    YYYY-MM-DD_google_transit.zip  # checked daily, saved when changed; date = download date
```

To parse service date `D`, read folders `D` and `D+1` and keep only entities whose service date is `D`. Static times reach 26:xx, so `D`'s trips run into the next calendar day. Order snapshots by the feed header timestamp, not the filename. Skip a snapshot whose header timestamp equals the previous one for that feed.

**Static snapshot for `D`:** the newest `static/*.zip` dated ≤ `D` whose `feed_info` `feed_start_date ≤ D ≤ feed_end_date`. If none matches, abort the day with a clear error. `schedule_version` = `feed_info.feed_version`.

## Outputs

`archive/parsed/YYYY-MM-DD/`: `nodes_stops.csv`, `stop_passages.csv`, `edges_traversals.csv`, `alerts.csv`, `parse_report.json`. The `combine` command concatenates days into `archive/parsed/combined/` and dedupes nodes on (`stop_id`, `schedule_version`).

| File | One row per | Columns |
|---|---|---|
| `nodes_stops.csv` | stop in the schedule | `stop_id, stop_code, stop_name, stop_lat, stop_lon, schedule_version` |
| `stop_passages.csv` | stop on each non-cancelled run | `service_date, trip_id, route_id, direction_id, vehicle_id, stop_sequence, stop_id, skipped, sched_utc, sched_source, feed_sched_utc, pass_utc, pass_source, pass_window_s, tu_final_utc, delay_s, dist_status, dist_m_at_sched, dist_approx, schedule_version` |
| `edges_traversals.csv` | hop between consecutive served stops of a run | `service_date, trip_id, route_id, direction_id, vehicle_id, from_stop_id, from_seq, to_stop_id, to_seq, sched_from_utc, sched_to_utc, pass_from_utc, pass_to_utc, sched_runtime_s, obs_runtime_s, runtime_excess_s, delay_from_s, delay_to_s, delay_delta_s, pass_source_from, pass_source_to, quality, skipped_between, sched_source, schedule_version` |
| `alerts.csv` | alert × informed entity | `alert_id, first_seen_utc, last_seen_utc, active_start_utc, active_end_utc, cause, effect, route_id, stop_id, trip_id, header_text` |

Enums: `pass_source` ∈ {`gps`, `gps_origin`, `gps_terminal`, `tu_final`, `none`}; `sched_source` ∈ {`published`, `feed`}; `dist_status` ∈ {`on_trip`, `previous_trip`, `trip_finished`, `off_route`, `no_fixes`, `no_vehicle`}; `quality` ∈ {`gps`, `mixed`, `tu_final`}. Empty cells are empty strings, never `NaN` text. Write enums as their names (`DETOUR`, not `4`).

## config.toml (defaults)

```toml
[projection]            # equirectangular, metres
lat0 = 44.65
lon0 = -63.6

[match]
fix_radius_m = 150      # fix candidates
stop_radius_m = 100     # stop candidates
max_candidates = 4
back_tol_m = 30         # allowed backward move between kept fixes
vmax_mps = 30           # speed limit for allowed moves
slack_m = 50
skip_cost_m = 150       # = fix_radius_m, so a valid fix is never skipped for free
lookback = 8            # fixes; ~4 min at the buses' ~30 s report interval

[passage]
max_gap_s = 120
terminal_margin_m = 30
terminal_radius_m = 500
terminal_window_s = 900

[distance]
deadhead_flag_m = 200

[monitor]
healthcheck_url = ""    # parser's own Healthchecks.io check; empty disables pinging. Never log it.
```

## Code layout and CLI

```
parser/  io.py static.py clean.py tracks.py match.py passages.py measures.py outputs.py report.py cli.py
tests/   test_*.py   (unit tests + recon tests)
scripts/ recon_to_daily.py
config.toml
deploy/  halifax-parser.service  halifax-parser.timer
```

- `python -m parser run --date YYYY-MM-DD --archive PATH [--config PATH] [--force]` parses one day. It skips a day that already has `parse_report.json` unless `--force` is given.
- `python -m parser run --pending --archive PATH [--config PATH]` parses every day `D` that has a raw folder and no `parse_report.json`, where `D+1` is already finished. Today that means `D ≤ yesterday` and the time is past 05:00 local. Days are processed oldest first. This is what the timer runs: it catches up after downtime and handles the first deployment.
- `python -m parser check --date YYYY-MM-DD --archive PATH` prints the acceptance metrics (below) from a parsed day.
- `python -m parser combine --from YYYY-MM-DD --to YYYY-MM-DD --archive PATH`

## Feed facts (measured on real data; do not "fix" them)

| Fact | Handling |
|---|---|
| Detour trip updates have empty `trip.trip_id` and **empty `trip.start_date`** (~36% of entities) | `trip_id = trip.trip_id or trip_properties.trip_id`; `start_date = trip.start_date or trip_properties.start_date`. The second always succeeded in recon. |
| The same trip can appear 2–4× in one snapshot (plain + detour copies, with/without vehicle) | Step 1 dedup |
| Extra buses: an ADDED + DUPLICATED pair sharing an entity ID, `trip_id` like `4651058_1`, base trip in `trip_properties.trip_id` | Keep one, keyed `4651058_1`. Not in static. |
| `delay` is often missing; `arrival.scheduled_time` is almost always present | Never read `delay`. Use `arrival.time` and `arrival.scheduled_time`. |
| Passed stops drop off the **front** of `stop_time_update` | Basis of Step 5 |
| Copies without a vehicle carry timetable-projected times | Ignore their times (Step 5) |
| `VehiclePosition.current_stop_sequence` / `stop_id` run several stops ahead of the bus | **Never use them** |
| Vehicle positions always have `vehicle.id`, `trip.trip_id`, `trip.start_date`, `timestamp` | Use `timestamp` (bus report time), not fetch time |
| `stop_times.arrival_time` has leading spaces (`" 5:49:00"`), and hours go up to 26 | Strip, then parse `H:MM:SS` |
| `stop_times.shape_dist_traveled` is empty | Compute stop positions (Static step) |

## Algorithm

### Static step (`static.py`)

1. **Active runs for `D`:** a `calendar.txt` service with `D`'s weekday flag set and `start_date ≤ D ≤ end_date`; `calendar_dates.txt` `exception_type` 1 adds, 2 removes.
2. **Scheduled time:** `sched_utc = epoch(D 12:00 America/Halifax) − 43200 + secs(arrival_time)`. This is the GTFS noon-minus-12h rule, and it is correct for daytime trips across DST (DST ends 2026-11-01). Trips after 01:00 on the night of the change need the adjustment in `README.md`, difference 7.
3. **Shapes to metres:** `x = (lon − lon0)·111320·cos(lat0)`, `y = (lat − lat0)·110540`. Per shape, store the points `P`, the segment vectors, and the cumulative length `L`.
4. **Candidates** of a point on a shape: project it onto every segment (clamp `t` to [0, 1]). Keep segments within the radius, split them into runs of consecutive segment indices, and take each run's closest point as `(along, off)`. Keep the best `max_candidates` by `off`. Vectorise this over segments.
5. **Stop positions:** for each distinct (`shape_id`, ordered stop list), with `stop_radius_m` candidates per stop, pick one candidate per stop by DP. Positions must be non-decreasing in stop order, minimising the total `off`. A stop with no candidates is `unplaceable`: it gets no GPS passage, and the fallback still applies. Cache the result per pattern. Output: `d_stop[seq]`.

### Step 1: clean trip updates (`clean.py`)

For each snapshot, build one **record per run** `(trip_id, start_date)`, keeping only `start_date == D`. When there are several candidate entities, prefer one with `vehicle.id` non-empty. Among equals, keep the last in file order. Record fields: `has_vehicle`, `vehicle_id`, `trip_rel` (schedule relationship), and per `stop_sequence`: `stop_id`, `skipped`, `arr_time`, `sched_time`.

A run is **cancelled** if its last record has `trip_rel == CANCELED`. Cancelled runs get no rows; list them in the report.

### Vehicle-day tracks (`tracks.py`)

Group all vehicle-position fixes with `trip.start_date == D` by `vehicle.id`. Dedupe on (`vehicle_id`, `timestamp`) and sort by time. Each fix keeps its `trip_id` label and its x/y in metres.

**Vehicle of a run** = the vehicle whose fixes are labelled with that run. If none, use the `vehicle_id` of the run's last `has_vehicle` record. If neither exists, the run has no vehicle.

**Run order per vehicle** = that vehicle's labelled runs, sorted by first labelled fix time.

### Step 2: match fixes to the route (`match.py`)

**Fix set for run R** (vehicle V): V's fixes labelled R, plus V's fixes from `terminal_window_s` before R's first labelled fix that lie within `terminal_radius_m` (straight line) of R's first stop, plus V's fixes from `terminal_window_s` after R's last labelled fix that lie within the same radius of R's last stop.

Use Viterbi over fixes `i = 0..n−1`, each with candidates `c` (`fix_radius_m`):

```
allowed(j,c' -> i,c): -back_tol_m <= a[i,c] - a[j,c'] <= vmax_mps*(t[i]-t[j]) + slack_m
cost[i,c] = off[i,c] + min( skip_cost_m*i,                                      # start here
                            min over j in [i-lookback, i-1], allowed c':
                                cost[j,c'] + skip_cost_m*(i-j-1) )
best end  = argmin over (i,c) of cost[i,c] + skip_cost_m*(n-1-i)
```

Backtrack to get the kept fixes and their along-route positions `a`. **Forward-only progress** `P` = running max of `a` over the kept fixes. A fix with no candidates can only be skipped. If no fix is kept, the run is unmatched.

### Step 3: mid-route GPS passages (`passages.py`)

For each placeable, non-skipped stop other than the first and last: find the first consecutive kept pair `(k, k+1)` with `P[k] < d_stop ≤ P[k+1]` and `t[k+1] − t[k] ≤ max_gap_s`. Then:

`pass_utc = t[k] + (t[k+1]−t[k])·(d_stop−P[k])/(P[k+1]−P[k])`, `pass_window_s = t[k+1]−t[k]`, `pass_source = gps`.

Because `P` never decreases, this gives at most one passage per stop.

### Step 4: origin and terminal (`passages.py`)

Use the same crossing rule on `P`, but with a threshold in place of `d_stop`:

- First stop: threshold `d_first + terminal_margin_m` → `gps_origin`.
- Last stop: threshold `d_last − terminal_margin_m` → `gps_terminal`.

If the first kept fix is already past the threshold, there is no passage. There is never a feed fallback for these two stops.

### Step 5: feed fallback (`passages.py`)

Walk the cleaned records for `D` in snapshot order. For each run, keep `last_pred[seq]`, **updated only from records with `has_vehicle`**, and `feed_sched[seq]` from any record. When `seq` was in the run's previous record but is absent from its current one (and the run is still present), set `tu_final[seq] = last_pred[seq]` if defined. A later drop overwrites an earlier one. Mid-route stops only.

### Pick and measure (`passages.py`, `measures.py`)

- **Rows:** active non-cancelled runs from the static schedule, plus ADDED runs seen in the feed.
- **ADDED runs:** stops and `sched_utc` come from the feed (union of `stop_sequence`s; `scheduled_time` from the last record listing each stop), with `sched_source = feed`. Their shape is the shape of the base trip `trip_properties.trip_id`; if that base trip is unknown, skip the run and count it.
- **`skipped`:** true if the last record listing the stop marked it SKIPPED. A skipped stop gets `pass_source = none`, even if GPS crossed its position.
- **Passage:** mid-route stops take `gps`, else `tu_final`, else `none`. The first stop takes `gps_origin` or `none`; the last takes `gps_terminal` or `none`. Always fill `tu_final_utc` when one exists. Set `delay_s = pass_utc − sched_utc`.
- **`dist_m_at_sched`** for stop s of run R with vehicle V at `t = sched_utc`:
  1. If R has no vehicle → `no_vehicle`.
  2. Find V's consecutive fixes `a`, `b` (from the whole vehicle-day track) with `t_a ≤ t < t_b` and `t_b − t_a ≤ max_gap_s`. If there are none → `no_fixes`.
  3. Let `L` be the run on which `a` and `b` were both kept by Step 2. Prefer R if both fixes are in R's matched set; otherwise take the run whose label `a` carries. If that run did not keep both fixes → `off_route`.
  4. Interpolate `P_L(t)` between `a` and `b`.
     - `L == R`: value is `P_R(t) − d_s`; status `on_trip`.
     - `L` is earlier than R in V's run order: value is `−[(d_last(L) − P_L(t)) + Σ over runs strictly between (d_last − d_first) + (d_s − d_first(R)) + gaps]`; status `previous_trip`. A gap is the straight-line distance from one run's last stop to the next run's first stop, added only if it exceeds `deadhead_flag_m`; adding any gap sets `dist_approx = true`.
     - `L` is later than R → `trip_finished`, value empty.

### Edges, alerts, report (`outputs.py`, `report.py`)

- **Edges:** per run, take the non-skipped stops in `stop_sequence` order and pair each with the next. Write an edge only if both ends have `pass_utc`. Otherwise count it as `edges_dropped_no_passage`. `skipped_between` = skipped stops between the pair. `obs_runtime_s = pass_to − pass_from`, `sched_runtime_s = sched_to − sched_from`, `runtime_excess_s = obs − sched`, `delay_delta_s = delay_to − delay_from`. `quality = gps` if both sources start with `gps`, `mixed` if one does, else `tu_final`.
- **Alerts:** from folder `D` only. Per entity ID: `first_seen` and `last_seen` header timestamps, the first `active_period`, cause and effect names, and `header_text` (`en` translation, else the first). Write one row per `informed_entity`.
- **`parse_report.json`:** input file counts, skipped/corrupt files, runs scheduled / with RT / cancelled (with IDs) / unmatched / ADDED / ADDED skipped, unplaceable stops, passages by `pass_source`, `dist_status` counts, edges written and dropped, the acceptance metrics, `schedule_version`, the resolved config, and the run time.

## Tests

**Unit tests** (synthetic, fast):

1. Candidates: an out-and-back shape gives two candidates for a point on the shared road.
2. Stop DP on a loop shape (start = end) keeps positions non-decreasing.
3. Viterbi: a straight track with one fix snapped to a parallel leg skips that fix and keeps every later fix (the lock-out regression).
4. GPS jitter back and forth across a stop yields exactly one passage, with `pass_window_s` equal to the bracketing gap.
5. Origin: a bus parked within 30 m of the first stop gets no departure until progress crosses `d_first + 30 m`. Terminal: arrival is at the `d_last − 30 m` crossing.
6. Fallback: assigned → unassigned → drop keeps the assigned prediction.
7. The same `trip_id` on two dates gives two separate runs.
8. Missing `trip.start_date` falls back to `trip_properties.start_date`.
9. `sched_utc` for `D=2026-11-01`, `"12:00:00"` equals 2026-11-01T16:00:00Z; and `" 5:49:00"` parses.
10. A distance case for each `dist_status`.

**Recon tests** (skip unless `RECON_ARCHIVE` is set): `scripts/recon_to_daily.py SRC_RECON_DIR STATIC_ZIP OUT_ARCHIVE` converts the flat recon capture (`recon_data/{vehicles,tripupdates,alerts}/<feed>_<epoch>.pb.gz`, 8 Oct 2026 18:52–19:28 ADT) into the daily layout, with the static file as `static/2026-10-08_google_transit.zip`. Then run `run` + `check` for 2026-10-08 and assert the acceptance targets that apply to a 36-minute window.

## Acceptance metrics (`check`)

| Metric | Target |
|---|---|
| Terminal arrival recorded, among runs whose kept fixes reach within 500 m of the last stop | ≥ 80% |
| Origin departure recorded, among runs with a kept fix before the origin threshold | ≥ 80% |
| Share of stops with `dist_m_at_sched`, by lateness band (<2, 2–5, 5–10, 10–20, >20 min) | no band > 5 pts below the best |
| Runs whose fixes span two service dates | 0 |
| Runs with ≥ 5 trailing fixes within 150 m of the shape that were all skipped | 0 |
| Stops with more than one GPS passage | 0 (assert) |
| `tu_final` values taken from an unassigned record | 0 (assert) |
| GPS vs `tu_final`, on stops that have both | median within ±30 s; also print the share within 60 s |
| Median `pass_window_s` | report it (≈ 30 s expected at 15 s polling; recon used 45 s polling) |

## Deployment (on the VM)

The parser runs on the same VM as the collector. It reads `/data/archive`, writes `/data/archive/parsed/YYYY-MM-DD/`, and runs as the collector's service user. The collector's 06:00 uploader then ships each `parsed/` day that has a `parse_report.json` and applies 7-day retention. The parser must not upload or delete anything itself.

**`deploy/halifax-parser.service`** (`Type=oneshot`):

- `ExecStart=/opt/halifax-parser/venv/bin/python -m parser run --pending --archive /data/archive --config /etc/halifax/parser.toml`
- **`MemoryMax=1200M`**: if the parser exceeds this, the kernel kills only the parser, never the collector.
- `Nice=10` and `IOSchedulingClass=idle`, so the collector's fetches keep priority.
- `TimeoutStartSec=2h`.

**`deploy/halifax-parser.timer`:** `OnCalendar=*-*-* 05:00:00 America/Halifax`, `Persistent=true` (a run missed while the VM was off happens at next boot).

**Health alerts:** use a **separate** Healthchecks.io check, so parser problems never mark the collector as down. Set it to period 1 day, grace 3 hours.

- After each `run --pending`, `POST` the check URL with a one-line summary per day parsed: date, passages by source, edges written, and acceptance-check pass/fail.
- If any day raises an exception or the process is killed, ping `<url>/fail` with the error. Use `ExecStopPost=` with `$SERVICE_RESULT` for the out-of-memory case, since the process cannot ping after being killed.
- Days that parse but fail an acceptance metric still count as success, with the failures named in the message body.
- Exit non-zero if any day failed. Continue to the next day after a failure; one bad day must not block the rest.

Also include `deploy/README.md`: install into `/opt/halifax-parser/venv`, copy `config.toml` to `/etc/halifax/parser.toml` (mode 640, root:service user), set the URL, enable the timer, and run `systemctl start halifax-parser` once to catch up the existing days.

**Re-parsing elsewhere (Windows 10):** download `raw/YYYY-MM-DD.tar` and the next day's tar from the blob, extract both into a local archive root with the same layout, then run `python -m parser run --date ... --archive <root> --force`.

## Out of scope

Collector code, combining with ridership or other data, analysis or plots, and any use of the Transit app API.
