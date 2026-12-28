# Halifax Transit delay parser

The parser turns archived Halifax Transit GTFS-Realtime snapshots, as written by the
collector in `../Scrapper`, into per-stop passage times, delays, a stop-to-stop edge
list and alerts, one service day at a time. The build spec is
[PARSER_IMPLEMENTATION.md](PARSER_IMPLEMENTATION.md). Deployment is described in
[deploy/README.md](deploy/README.md).

```sh
python -m venv .venv && .venv/bin/pip install -e '.[test]'
.venv/bin/python -m parser run --date 2026-10-16 --archive ../Data/extracted --config config.toml
.venv/bin/python -m parser check --date 2026-10-16 --archive ../Data/extracted
.venv/bin/pytest
```

## Differences from PARSER_IMPLEMENTATION.md

Each change below was made because real data (2026-10-15 to 10-18) showed the spec's
behaviour failing.

1. **ADDED/DUPLICATED detour copies are dropped.** Trip updates for extra buses also
   arrive as copies with an empty `trip.trip_id`, keyed in `trip_properties` by the
   *base* trip. Keying them as the spec says would overwrite the live base run, so they
   are dropped and counted (`tu_entities_dropped_keyless_added`). The explicit `_N`
   entity carries the same data. `trip.modified_trip` is a third fallback for the run
   key, after `trip_properties`.
2. **Viterbi lookback counts only fixes with candidates, and defaults to 16.** A fix
   with no candidates can only be skipped anyway. With the spec's 8 consecutive fixes, a
   detour longer than about 4 minutes cut off the rest of the run.
3. **`dist_m_at_sched`, step 3:** if neither R nor the label of fix `a` kept both fixes,
   any other run of the same vehicle that kept both is used, choosing the one nearest R
   in run order. This is usually the previous run's terminal window, after the label
   has already switched to R.
4. **New `dist_status` value `between_trips` (an estimate).** At R's scheduled time,
   the bus may be between runs: after the last kept fix carrying the previous run L's
   label, and before the first kept fix carrying R's label. The spec says `off_route`
   there. Instead, the bus is taken to be at L's progress as of that time, and the
   distance is computed as for `previous_trip`. This is a lower bound, because the
   layover or deadhead drive is not measured. For measured values only, filter on
   `dist_status in (on_trip, previous_trip)`. `check` prints the lateness-band
   metric both ways.
5. **The trailing-skip acceptance metric counts only the run's own fixes that lie ahead
   of its progress.** Fixes from the next trip in the terminal window, and fixes made
   while turning back after the terminal, are skipped by design. The raw count is kept
   as `runs_trailing_skipped_raw` in the report.

6. **Detour columns** in `stop_passages.csv` and `edges_traversals.csv`, before
   `schedule_version`:
   - `trip_modified` (`true`/`false`, per run): the feed published a trip modification
     for the run, meaning a `modified_trip` copy or a realtime shape id starting with
     `v`. This is broad: on 2026-10-16 it covered 56% of runs, which are mostly stop
     closures or detours on streets close to the route.
   - `detour` (`off_shape` or empty): the stop, or the span of the edge, lies inside an
     interior stretch where at least `[detour] min_off_shape_fixes` (2) consecutive fixes
     carrying the run's own label had no candidate on the scheduled shape. Stretches
     before the first or after the last kept fix are not flagged, because they may be a
     layover or deadhead. On 2026-10-16: 240 runs, 349 stops and 173 edges. Off-shape
     edges had a p90 runtime excess of 647 s, against 37 s for the rest.

   The feed carries no detour geometry (`v…` shapes are neither in the static zip nor in
   the realtime feed), so the detour route itself is not reconstructed.

7. **Trips after 01:00 on the night the clocks go back are scheduled by the new wall clock.**
   The spec's noon-minus-12h rule alone puts them an hour early, so on service day
   2026-10-31 their delays read about +3,550 s. A trip whose first scheduled time falls at
   25:00 or later that night now gets one hour added to all its `sched_utc` values. A trip
   already under way at 01:00 is left alone. Runtimes don't change, because the whole trip
   moves together. `feed_sched_utc`, the feed's own scheduled time, is not adjusted, so it
   can be used to check the result. Files parsed before this change keep the old offset
   until the day is re-parsed with `--force`. The spring change isn't handled, because no
   data covers it.

Other additions: a `[window]` config section, which limits decoding to the hours around
D's schedule; a `notify-fail` command for systemd's `ExecStopPost`; and
`parse_report.json` also records warnings, peak RSS and a `detours` section of counts.

## Known limits (real data)

- **Terminal arrivals:** about 80–81% on full days, just above the 80% target. Buses
  often leave the positions feed, or park off the shape, in the last 100–300 m before
  the terminal.
- **Lateness bands:** with `between_trips`, a weekday passes (2.5 pts). Weekend days
  still miss by 0.6–1.9 pts. The cause is mid-trip detours on a few routes and buses
  not reporting, concentrated in a small set of very late stops (700–1,400 per day).
- **Spec's `previous_trip` formula:** about 2% of its values are slightly positive,
  when the bus overshoots the end of the previous run's shape.
- **2026-10-15 is a partial day:** collection started partway through, so its
  metrics are not meaningful.
