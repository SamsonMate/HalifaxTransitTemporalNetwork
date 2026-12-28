# Halifax Transit Temporal Network

**Question:** Where in the Halifax bus network is delay added, and is it more concentrated than chance would explain?

**Main finding:** 5% of route segments account for 47% of added delay, twice the share expected by chance.

**Team:** 2-person team.

A route segment is one stop-to-stop stretch. The chance comparison is the location null model in [`tfm_nullmodels.py`](DelayAnalysisTools/tfm_nullmodels.py), which shuffles delays along the same route, direction and hour. The study covers 21 Oct to 20 Nov 2026; see [Limits](#limits). The saved numbers behind it are in [`DelayAnalysisTools/results/`](DelayAnalysisTools/results), and you can draw delay maps from parsed data with [`Transit_Delay_Heatmap.html`](DelayHeatmap/Transit_Delay_Heatmap.html).

Code for building and analysing a **temporal network of Halifax Transit buses** from one month of live GTFS-Realtime data. Each stop is a node. Each time a bus drives from one stop to the next is a time-stamped edge, weighted by the delay the bus picked up on that stretch.

The repository covers the whole pipeline:

```
Halifax Transit feeds ──► Scrapper ──► Parser ──► GraphCompiler ──► Gephi / Cytoscape / NetworkX
  (GTFS-Realtime)        (archive)   (daily CSVs)  (Parquet link stream)
                                         │                 │ GEXF
                                         ├─────────────────┴──► DelayHeatmap ──► animated delay maps, PNG / GIF
                                         │
                                         └──────► DelayAnalysisTools ──► metrics, null models, betweenness
```

> **Data is not included.** The raw archive and its derived files are about 16 GB, with single files over GitHub's 100 MB limit, so the `Data/` folder is ignored. Running the pipeline needs your own collected archive.

## Repository layout

| Folder | Package | What it does |
|---|---|---|
| [`Scrapper/`](Scrapper) | `collector` | Archives the realtime feeds and the static schedule, and uploads finished days to Azure Blob Storage |
| [`Parser/`](Parser) | `parser` | Turns one day of raw snapshots into stop passages, delays, a stop-to-stop edge list and alerts |
| [`GraphCompiler/`](GraphCompiler) | `transitnet` | Compiles the parsed days into one directed temporal multigraph, and exports it for Gephi and Cytoscape |
| [`DelayAnalysisTools/`](DelayAnalysisTools) | scripts | Computes the delay metrics, randomized null models and time-window betweenness used in the report |
| [`DelayHeatmap/`](DelayHeatmap) | single HTML page | Interactive map of delay across the network through the day, with PNG and GIF export |

Every Python package needs **Python 3.11 or newer**. Scrapper, Parser and GraphCompiler each have a `pyproject.toml` and a `tests/` folder (`pip install -e ".[test]"`, then `pytest`). DelayAnalysisTools has a `requirements.txt` and a `tests/` folder that uses small synthetic tables. The Scrapper and its tests need Linux.

Working notes from the build are in [`docs/archive/`](docs/archive).

## 1. Scrapper (data collection)

A long-running collector, deployed on a small Azure VM (B1s) under systemd. It polls Halifax Transit's three GTFS-Realtime feeds:

| Feed | Interval |
|---|---|
| Vehicle positions | 15 s |
| Trip updates | 45 s |
| Service alerts | 45 s |

It also checks the static GTFS schedule once a day at 03:30. Each response is validated, de-duplicated by hash, gzipped and written atomically to `<archive_root>/YYYY-MM-DD/<feed>/`, with one `manifest.csv` row per fetch attempt. A new static zip is saved only when its content changes.

The collector is built never to stop: network errors, bad responses and a full disk are recorded and skipped, because missed data can't be fetched later. A nightly timer uploads finished days to Azure Blob Storage with `azcopy`. Healthchecks.io pings report if a feed stops, or keeps sending the same snapshot for longer than its `max_unchanged_s` limit.

- Design spec: [`Scrapper/COLLECTOR_IMPLEMENTATION.md`](Scrapper/COLLECTOR_IMPLEMENTATION.md)
- Server setup: [`Scrapper/AzureServerBreakdown.md`](Scrapper/AzureServerBreakdown.md) and [`Scrapper/deploy/README.md`](Scrapper/deploy/README.md)

```sh
python -m collector run    --config local.toml   # start collecting
python -m collector status --config local.toml   # health of each feed
```

## 2. Parser (cleaning and delay measurement)

Runs nightly at 05:00 on the same VM, one service day at a time. It matches each vehicle position to its scheduled route shape, works out when each bus passed each stop, and compares that with the timetable. For each day it writes:

| File | Contents |
|---|---|
| `stop_passages.csv` | one row per bus per stop, with its scheduled time, pass time and delay |
| `nodes_stops.csv` | one row per stop, with its name and coordinates |
| `edges_traversals.csv` | one row per stop-to-stop hop, with scheduled and observed runtime and the delay gained on it |
| `alerts.csv` | the service alerts in effect that day |
| `parse_report.json` | quality metrics, warnings and detour counts |

Detours are kept and flagged (`trip_modified`, `detour = off_shape`) rather than dropped.

- Design spec: [`Parser/PARSER_IMPLEMENTATION.md`](Parser/PARSER_IMPLEMENTATION.md)
- Usage, changes from the spec and known limits: [`Parser/README.md`](Parser/README.md)

```sh
python -m parser run   --date 2026-10-21 --archive ../Data/extracted --config config.toml
python -m parser check --date 2026-10-21 --archive ../Data/extracted
```

## 3. GraphCompiler (temporal network)

Compiles the parser's daily folders into one **directed temporal multigraph**, stored as a link stream in Parquet:

- **Node:** a bus stop.
- **Edge (event):** one bus going from one stop to the next, from `t_start` to `t_end`.
- **Weight:** the delay gained on that hop, in seconds (positive means time lost).

Recompiling is incremental and reproducible. Suspicious hops are kept with `flag_*` columns so you can decide what to filter. A loader builds NetworkX graphs from any date range, and export scripts write map-positioned graphs:

- `scripts/export_gexf.py`: Gephi, with a timeline.
- `scripts/export_cytoscape.py`: Cytoscape.
- `scripts/export_daily_profile.py`: an "average day" Gephi file folded across all days.

`export_all.sh` runs the full set.

- Network definition: [`GraphCompiler/COMPILER_IMPLEMENTATION.md`](GraphCompiler/COMPILER_IMPLEMENTATION.md) and [`Halifax Transit Temporal Network Definition.pdf`](GraphCompiler/Halifax%20Transit%20Temporal%20Network%20Definition.pdf)
- Usage and loading examples: [`GraphCompiler/README.md`](GraphCompiler/README.md)

```sh
python -m transitnet compile   # compile every new parsed day
python -m transitnet info      # days, events, nodes and flag counts
```

## 4. DelayAnalysisTools (time-frame metrics)

The scripts behind the real-time results in the report. They read the parsed CSVs for the study period, **21 Oct to 20 Nov 2026 (31 days)**, on a 04:00–04:00 service day in local Halifax time.

| Script | What it computes |
|---|---|
| `tfm_load.py` | Loads and cleans the parsed days. Edge delay is `runtime_excess_s`; stop delay is `delay_s`. Caches the cleaned tables in `cache/` after the first run. |
| `tfm_metrics.py` | Delay averages and totals per stop and edge, the network delay profile in 15-minute bins, delay bursts, and how far a +2 minute delay spreads along a trip |
| `tfm_nullmodels.py` | Randomized null models, each shuffled 100 times: timing (within an edge), location (within a route, direction and hour) and days. Also the Gini coefficient of added delay. |
| `tfm_betweenness.py` | Exact weighted betweenness for set time windows (all day, rush hours, the peak-delay window, the 5 Nov event), on observed versus scheduled travel times |

Each script writes CSVs (and a JSON summary) to `DelayAnalysisTools/results/`. They read the parsed days from `Data/parsed` in this repository. To use another folder, set the `PARSED_ROOT` environment variable, then run `python tfm_load.py` once to rebuild the cache.

```sh
cd DelayAnalysisTools
pip install -r requirements.txt
python tfm_metrics.py
python tfm_nullmodels.py
python tfm_betweenness.py
```

Stops served only by the detour routes (192, 194, 196, 330A, 330B, 64) are flagged in the outputs.

## 5. DelayHeatmap (interactive delay map)

`DelayHeatmap/Transit_Delay_Heatmap.html` is a self-contained web page for watching delay move through the network over a service day. Open it in any modern browser. It needs no server, install or internet connection, and uses no external libraries. Files are read locally in the browser and never uploaded.

**Loading data.** Drop files onto the page or use *Open files…*. Either of these works:
- one parsed day from the Parser: `nodes_stops.csv` plus `edges_traversals.csv`, with `alerts.csv` optional;
- a `.gexf` file from GraphCompiler: a single day, or the average-day profile from `export_daily_profile.py`.

**Two linked maps:**

| Map | What it shows |
|---|---|
| Lateness | How late buses are. Each edge fades from the lateness at its start stop to the lateness at its end stop. |
| Delay added on segment | Delay gained (red) or recovered (blue) on each stop-to-stop segment |

Grey edges had no buses in the current time window. Both maps zoom and pan together, and hovering shows the values for a stop or edge.

**Controls:**
- **Timeline:** a sliding time window over the 04:00–04:00 service day, with play, step and speed controls, and presets for morning rush, midday, school's out, afternoon rush and evening.
- **Aggregation:** window length (5 min to 2 h), mean, median or max, a minimum number of traversals, and the colour-scale range.
- **Layout:** geographic (latitude and longitude), force-directed, or the positions stored in a GEXF file.
- **Filters:** by route, and by data quality (feed-only times, mixed GPS and feed times, detours and modified trips, flagged traversals). Stops with active service alerts can be highlighted.
- **Export:** a PNG of the current view, one PNG per preset, or an animated GIF over any time range.

## Limits

- **One 31-day window.** The results cover 21 Oct to 20 Nov 2026 only, so they say nothing about other seasons.
- **Some trips are left out.** The analysis drops hops where the bus left its scheduled route shape (detours), hops across a skipped stop, and extra buses that aren't in the published timetable.
- **Extreme delays are cut.** Hops that gained or lost more than 30 minutes, and stop delays over 60 minutes either way, are treated as bad data.
- **Clock change.** Passages after 01:00 on the night of 31 Oct to 1 Nov are dropped, because the parsed files behind the results had a one-hour schedule offset there. The parser now corrects it, but the results have not been recomputed.
- **Pass times are estimates.** They are interpolated between GPS reports, or taken from the feed's last prediction when GPS is missing. About 80% of arrivals at the last stop are recorded on full days ([details](Parser/README.md#known-limits-real-data)).
- **The full data isn't included**, only the main result tables, so the results can't be recalculated from scratch with this repository alone.

## Data source

Realtime and static GTFS from [Halifax Transit's open data feeds](https://gtfs.halifax.ca/). The collector identifies itself with a generic research User-Agent and polls well within the feeds' normal load.

## Who did what

This was a 2-person project.

| Person | Work |
|---|---|
| Samson Mate | Collector, parser, network builder, heatmap and delay analysis |
| Teammate | Research, report writing, the presentation and delay analysis |

AI (Claude) assisted throughout with programming, proofreading and help. The project's design, decisions and conclusions are our own. I went through all of the code to make sure I understand it.
