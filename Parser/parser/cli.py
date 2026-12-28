"""``python -m parser {run,check,combine,notify-fail}`` and the one-day pipeline."""

from __future__ import annotations

import argparse
import logging
import math
import os
import sys
import time
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np

from . import __version__
from .clean import clean_snapshot
from .io import (
    DEFAULT_CONFIG_PATH,
    FEEDS,
    REPORT_NAME,
    TZ,
    Config,
    ConfigError,
    CsvWriter,
    _short,
    date_dirs,
    day_folders,
    gtfs_date,
    iter_feeds,
    list_snapshots,
    load_config,
    noon_minus_12h,
    parse_date,
    parsed_dir,
    setup_logging,
    write_json,
)
from .match import fix_set, match_run
from .measures import DistContext, dist_for_run
from .outputs import EDGE_COLS, NODE_COLS, PASSAGE_COLS, combine, edges_for_run, write_alerts
from .passages import FeedState, RunPlan, pick_passages
from .report import compute_acceptance, format_acceptance, load_report, summary_line
from .static import StaticFeed, select_static, sched_utc
from .tracks import TrackBuilder

log = logging.getLogger("parser")

PENDING_AFTER_HOUR = 5  # day D is finished at 05:00 local on D+1
MAX_RUN_SPAN_S = 12 * 3600  # a run whose labelled fixes span longer mixes two service dates
TRAILING_SKIPPED_LIMIT = 5


class DayError(RuntimeError):
    pass


def _peak_rss_mb() -> float | None:
    try:
        import resource  # Unix only
    except ImportError:
        return None
    kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(kb / 1024 / (1024 if sys.platform == "darwin" else 1), 1)


def _in_window(snaps, lo: float, hi: float, feed: str, stats: Counter):
    out = [s for s in snaps if lo <= s.header_ts <= hi]
    stats[f"{feed}_outside_window"] += len(snaps) - len(out)
    return out


def _int(v) -> int | None:
    return None if v is None or (isinstance(v, float) and math.isnan(v)) else int(round(v))


# --------------------------------------------------------------------------- one day


def parse_day(archive: Path, d: date, cfg: Config, debug: dict | None = None) -> dict:
    """Parse one service day into ``parsed/D/``. ``debug``, if given, receives internal state."""
    t_start = time.time()
    stats: Counter = Counter()
    warnings: list[str] = []
    D, D1 = day_folders(d)
    sd = gtfs_date(d)
    if not (archive / D).is_dir():
        raise DayError(f"no raw folder {archive / D}")
    if not (archive / D1).is_dir():
        warnings.append(f"next-day folder {D1} missing: runs after midnight may lack data")
    out_dir = parsed_dir(archive, d)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / REPORT_NAME).unlink(missing_ok=True)  # the report marks a finished day

    # Static step
    zpath, _ = select_static(archive, d)
    static = StaticFeed(zpath, cfg.projection, cfg.match.stop_radius_m, cfg.match.max_candidates)
    log.info("%s: static %s (version %s)", D, zpath.name, static.version)
    active = static.active_trips(d)
    trip_stops = {tid: static.trip_stops(tid) for tid in active}
    trip_stops = {k: v for k, v in trip_stops.items() if v is not None and len(v.seq)}
    noon = noon_minus_12h(d)
    scheds = {tid: sched_utc(d, ts.secs) for tid, ts in trip_stops.items()}
    all_sched = np.concatenate(list(scheds.values())) if scheds else noon + np.array([0.0, 86400.0])
    lo = np.nanmin(all_sched) - cfg.window.before_first_sched_s
    hi = np.nanmax(all_sched) + cfg.window.after_last_sched_s

    # Step 1 + Step 5 state: stream trip updates
    tu_snaps = _in_window(list_snapshots(archive, (D, D1), "tripupdates", stats), lo, hi, "tripupdates", stats)
    fs = FeedState()
    for snap, feed in iter_feeds(tu_snaps, "tripupdates", stats):
        fs.update(snap.header_ts, clean_snapshot(feed, sd, stats))
    log.info("%s: %d trip-update snapshots, %d runs in feed", D, stats["tripupdates_decoded"], len(fs.runs))

    # Vehicle-day tracks
    veh_snaps = _in_window(list_snapshots(archive, (D, D1), "vehicles", stats), lo, hi, "vehicles", stats)
    tb = TrackBuilder(sd, cfg.projection)
    for _, feed in iter_feeds(veh_snaps, "vehicles", stats):
        tb.add(feed, stats)
    tracks = tb.build(stats)
    log.info("%s: %d vehicle snapshots, %d fixes, %d vehicles", D, stats["vehicles_decoded"], len(tracks), len(tracks.veh_names))

    # Rows: active non-cancelled static runs + ADDED runs from the feed
    runs: dict[str, RunPlan] = {}
    cancelled, added, added_skipped = [], [], []
    for tid, ts in trip_stops.items():
        rf = fs.runs.get(tid)
        if rf is not None and rf.cancelled:
            cancelled.append(tid)
            continue
        info = static.trip_info(tid)
        runs[tid] = RunPlan(
            trip_id=tid, route_id=info["route_id"], direction_id=info["direction_id"], shape_id=info["shape_id"],
            sched_source="published", seq=ts.seq, stop_ids=ts.stop_ids, sched=scheds[tid],
            d=static.place(info["shape_id"], ts.stop_ids), feed=rf,
        )
    active_set = set(trip_stops)
    rt_not_active = []
    for tid, rf in fs.runs.items():
        if tid in active_set:
            continue
        if static.has_trip(tid):
            rt_not_active.append(tid)
            continue
        if rf.cancelled:
            cancelled.append(tid)
            continue
        base = rf.base_trip_id
        if not base or not static.has_trip(base) or not rf.listing:
            added_skipped.append(tid)
            continue
        info = static.trip_info(base)
        seqs = sorted(rf.listing)
        stop_ids = [rf.listing[s][0] for s in seqs]
        sched = np.array(
            [rf.listing[s][2] if rf.listing[s][2] is not None else rf.feed_sched.get(s, np.nan) for s in seqs],
            dtype=float,
        )
        runs[tid] = RunPlan(
            trip_id=tid, route_id=info["route_id"] or rf.route_id, direction_id=info["direction_id"] or rf.direction_id,
            shape_id=info["shape_id"], sched_source="feed", seq=np.array(seqs, dtype=np.int64), stop_ids=stop_ids,
            sched=sched, d=static.place(info["shape_id"], stop_ids), feed=rf,
        )
        added.append(tid)
    for run in runs.values():
        rf = run.feed
        run.skipped = np.array(
            [bool(rf.listing.get(int(s), ("", False, None))[1]) if rf else False for s in run.seq], dtype=bool
        )

    # Vehicle of each run, and run order per vehicle
    order_raw = tracks.run_order()
    extra: dict[int, list[tuple[float, str]]] = {}
    for run in runs.values():
        vcode, nveh = tracks.vehicle_of_labels(run.trip_id)
        if vcode >= 0:
            run.vcode, run.vehicle_id, run.labelled = vcode, tracks.veh_names[vcode], True
            if nveh > 1:
                stats["runs_multi_vehicle_labels"] += 1
        elif run.feed is not None and run.feed.vehicle_id:
            run.vehicle_id = run.feed.vehicle_id
            run.vcode = tracks.veh_codes.get(run.vehicle_id, -1)
            if run.vcode >= 0:
                key = float(np.nanmin(run.sched)) if np.isfinite(run.sched).any() else math.inf
                extra.setdefault(run.vcode, []).append((key, run.trip_id))
    order = {}
    for v in set(order_raw) | set(extra):
        order[v] = [tid for _, tid in sorted(order_raw.get(v, []) + extra.get(v, []))]

    # Step 2: match
    acc_inputs = Counter()
    unmatched = []
    for run in runs.values():
        if not run.labelled:
            continue
        fx, fy = static.stop_xy([run.stop_ids[0], run.stop_ids[-1]])
        idx = fix_set(tracks, run.trip_id, run.vcode, (fx[0], fy[0]), (fx[1], fy[1]), cfg.passage)
        run.match = match_run(tracks, idx, static.shape(run.shape_id), cfg.match)
        m = run.match
        if m.unmatched:
            unmatched.append(run.trip_id)
        elif m.trailing_skipped() >= TRAILING_SKIPPED_LIMIT:
            # The raw count includes the next trip's fixes in the terminal window and
            # fixes behind the bus's progress (turning back after the terminal), which
            # forward-only matching skips by design. A lock-out is the run's own fixes
            # skipped although they lie ahead of its progress.
            acc_inputs["runs_trailing_skipped_raw"] += 1
            own = tracks.trip[m.idx] == tracks.trip_codes[run.trip_id]
            ahead = float(m.P[-1]) - cfg.match.back_tol_m
            if m.trailing_skipped(own, ahead) >= TRAILING_SKIPPED_LIMIT:
                acc_inputs["runs_trailing_skipped"] += 1
        lab = tracks.labelled(run.trip_id)
        if len(lab) and int(tracks.t[lab].max() - tracks.t[lab].min()) > MAX_RUN_SPAN_S:
            acc_inputs["runs_span_two_dates"] += 1

    if debug is not None:
        debug.update(static=static, tracks=tracks, runs=runs, order=order, feed=fs)

    # Steps 3-5, measures, rows, edges
    ctx = DistContext(tracks, runs, order, cfg.passage, cfg.distance, lambda s: static._stop_xy.get(s, (np.nan, np.nan)))
    by_source, by_dist, detours = Counter(), Counter(), Counter()
    unplaceable = 0
    with CsvWriter(out_dir / "nodes_stops.csv", NODE_COLS) as w:
        for row in static.nodes():
            w.write(row)
    with CsvWriter(out_dir / "stop_passages.csv", PASSAGE_COLS) as pw, CsvWriter(
        out_dir / "edges_traversals.csv", EDGE_COLS
    ) as ew:
        def sort_key(r: RunPlan):
            fin = r.sched[np.isfinite(r.sched)]
            return (float(fin[0]) if len(fin) else math.inf, r.trip_id)

        for run in sorted(runs.values(), key=sort_key):
            sps, facts = pick_passages(run, cfg.passage)
            for k in ("origin_eligible", "origin_recorded", "terminal_eligible", "terminal_recorded"):
                acc_inputs[k] += int(facts[k])
            acc_inputs["tu_final_unassigned"] += facts["tu_final_unassigned"]
            dists = dist_for_run(run, ctx)
            unplaceable += int((~run.placeable).sum())
            rf = run.feed
            modified = bool(rf and rf.modified)
            stretches = []
            m = run.match
            if m is not None and not m.unmatched:
                own = tracks.trip[m.idx] == tracks.trip_codes[run.trip_id]
                stretches = m.off_shape_stretches(own, cfg.detour.min_off_shape_fixes)
            detours["runs_trip_modified"] += modified
            detours["runs_off_shape"] += bool(stretches)
            rows = []
            for i, sp in enumerate(sps):
                d_i = float(run.d[i])
                off_shape = any(a < d_i < b for a, b in stretches)  # False for NaN
                detours["stops_off_shape"] += off_shape
                seq = int(run.seq[i])
                sched = _int(run.sched[i])
                pass_utc = _int(sp.pass_utc)
                dv, dstat, dapprox = dists[i]
                rows.append({
                    "service_date": D, "trip_id": run.trip_id, "route_id": run.route_id,
                    "direction_id": run.direction_id, "vehicle_id": run.vehicle_id, "stop_sequence": seq,
                    "stop_id": run.stop_ids[i], "skipped": bool(run.skipped[i]), "sched_utc": sched,
                    "sched_source": run.sched_source,
                    "feed_sched_utc": rf.feed_sched.get(seq) if rf else None,
                    "pass_utc": pass_utc, "pass_source": sp.pass_source, "pass_window_s": _int(sp.pass_window_s),
                    "tu_final_utc": sp.tu_final_utc,
                    "delay_s": None if pass_utc is None or sched is None else pass_utc - sched,
                    "dist_status": dstat, "dist_m_at_sched": None if dv is None else round(float(dv), 1),
                    "dist_approx": dapprox, "trip_modified": modified,
                    "detour": "off_shape" if off_shape else "", "schedule_version": static.version,
                    "_d": d_i,
                })
                by_source[sp.pass_source] += 1
                by_dist[dstat] += 1
            for r in rows:
                pw.write(r)
            for e in edges_for_run(rows, stats, stretches):
                detours["edges_off_shape"] += e["detour"] == "off_shape"
                ew.write(e)
        n_rows = pw.rows

    alert_rows = write_alerts(out_dir / "alerts.csv", list_snapshots(archive, (D,), "alerts", stats), stats)
    acceptance = compute_acceptance(out_dir / "stop_passages.csv", dict(acc_inputs))

    def feed_counts(feed: str) -> dict:
        return {k: stats.get(f"{feed}_{k}", 0) for k in ("files", "corrupt", "duplicate_header", "outside_window", "decoded")}

    report = {
        "service_date": D,
        "parser_version": __version__,
        "schedule_version": static.version,
        "static_snapshot": zpath.name,
        "warnings": warnings,
        "inputs": {f: feed_counts(f) for f in FEEDS},
        "decode_window_utc": [int(lo), int(hi)],
        "feed_cleaning": {k: v for k, v in sorted(stats.items()) if k.startswith("tu_entities")},
        "tracks": {k: v for k, v in sorted(stats.items()) if k.startswith("veh_fixes")}
        | {"vehicles": len(tracks.veh_names), "runs_multi_vehicle_labels": stats["runs_multi_vehicle_labels"]},
        "runs": {
            "scheduled": len(active),
            "with_rt": sum(1 for t in trip_stops if t in fs.runs),
            "in_feed": len(fs.runs),
            "cancelled": len(cancelled),
            "cancelled_ids": sorted(cancelled),
            "unmatched": len(unmatched),
            "no_vehicle": sum(1 for r in runs.values() if not r.vehicle_id),
            "added": len(added),
            "added_ids": sorted(added),
            "added_skipped": len(added_skipped),
            "added_skipped_ids": sorted(added_skipped),
            "rt_not_active_on_date": len(rt_not_active),
            "rows_runs": len(runs),
        },
        "stops": {"rows": n_rows, "unplaceable": unplaceable},
        "passages_by_source": {k: by_source.get(k, 0) for k in ("gps", "gps_origin", "gps_terminal", "tu_final", "none")},
        "dist_status": {k: by_dist.get(k, 0) for k in
                        ("on_trip", "previous_trip", "between_trips", "trip_finished", "off_route", "no_fixes",
                         "no_vehicle")},
        "edges": {"written": stats["edges_written"], "dropped_no_passage": stats["edges_dropped_no_passage"]},
        "detours": {k: detours.get(k, 0) for k in
                    ("runs_trip_modified", "runs_off_shape", "stops_off_shape", "edges_off_shape")},
        "alerts": {"alerts": stats["alerts"], "rows": alert_rows},
        "acceptance_inputs": dict(acc_inputs),
        "acceptance": acceptance,
        "config": cfg.resolved(),
        "run_time_s": round(time.time() - t_start, 1),
        "peak_rss_mb": _peak_rss_mb(),
    }
    write_json(out_dir / REPORT_NAME, report)
    log.info("%s: done in %.0f s, %d rows, %d edges; acceptance %s", D, report["run_time_s"], n_rows,
             stats["edges_written"], "PASS" if acceptance["pass"] else "FAIL " + ",".join(acceptance["failed"]))
    return report


# --------------------------------------------------------------------------- pending / health


def pending_days(archive: Path, now: float | None = None) -> list[date]:
    """Days with a raw folder and no report whose next day has reached 05:00 local, oldest first."""
    now_local = datetime.fromtimestamp(time.time() if now is None else now, TZ)
    out = []
    for p in date_dirs(archive):
        d = date.fromisoformat(p.name)
        if (parsed_dir(archive, d) / REPORT_NAME).is_file():
            continue
        nxt = d + timedelta(days=1)
        if now_local >= datetime(nxt.year, nxt.month, nxt.day, PENDING_AFTER_HOUR, tzinfo=TZ):
            out.append(d)
    return out


def ping(url: str, suffix: str, body: str) -> bool:
    """POST to the parser's Healthchecks.io check. The URL is never logged."""
    if not url:
        return False
    import requests

    target = url.rstrip("/") + suffix
    for attempt in range(3):
        try:
            requests.post(target, data=body.encode("utf-8")[:90_000], timeout=10)
            return True
        except requests.RequestException as e:
            log.warning("healthcheck ping failed (attempt %d): %s", attempt + 1, type(e).__name__)
            time.sleep(2 * (attempt + 1))
    return False


def run_pending(archive: Path, cfg: Config) -> int:
    days = pending_days(archive)
    log.info("pending days: %s", ", ".join(map(str, days)) or "none")
    lines, failed = [], []
    for d in days:
        try:
            report = parse_day(archive, d, cfg)
            lines.append(summary_line(d.isoformat(), report))
        except Exception as e:
            log.exception("%s: parse failed", d)
            failed.append(f"{d} FAILED: {_short(e)}")
    body = "\n".join(failed + lines) or "no pending days"
    ping(cfg.monitor.healthcheck_url, "/fail" if failed else "", body)
    return 1 if failed else 0


KILLED_RESULTS = {"oom-kill", "timeout", "signal", "core-dump", "watchdog", "resources", "start-limit-hit"}


def notify_fail(cfg: Config, result: str) -> int:
    """ExecStopPost hook: report a parser killed before it could ping (OOM, timeout, signal)."""
    if result not in KILLED_RESULTS:
        return 0
    ping(cfg.monitor.healthcheck_url, "/fail", f"halifax-parser killed: SERVICE_RESULT={result}")
    return 0


# --------------------------------------------------------------------------- main


def _load_cfg(path: str | None) -> Config:
    if path is None:
        if Path(DEFAULT_CONFIG_PATH).is_file():
            path = DEFAULT_CONFIG_PATH
        else:
            log.info("no --config given and %s absent: using built-in defaults", DEFAULT_CONFIG_PATH)
            return load_config(None)
    return load_config(path)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m parser", description="Halifax Transit delay parser")
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("run", help="parse one service day, or every pending day")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--date", help="service date YYYY-MM-DD")
    g.add_argument("--pending", action="store_true", help="parse every finished day without a report")
    p.add_argument("--archive", required=True, type=Path)
    p.add_argument("--config")
    p.add_argument("--force", action="store_true", help="re-parse a day that already has a report")

    p = sub.add_parser("check", help="print acceptance metrics of a parsed day")
    p.add_argument("--date", required=True)
    p.add_argument("--archive", required=True, type=Path)

    p = sub.add_parser("combine", help="concatenate parsed days into parsed/combined/")
    p.add_argument("--from", dest="d_from", required=True)
    p.add_argument("--to", dest="d_to", required=True)
    p.add_argument("--archive", required=True, type=Path)

    p = sub.add_parser("notify-fail", help="ExecStopPost hook: ping /fail if the service was killed")
    p.add_argument("--config")
    p.add_argument("--result", default=None, help="systemd $SERVICE_RESULT (default: from the environment)")

    for sp in sub.choices.values():
        sp.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    setup_logging(logging.DEBUG if args.verbose else logging.INFO)

    try:
        if args.command == "run":
            cfg = _load_cfg(args.config)
            if args.pending:
                return run_pending(args.archive, cfg)
            d = parse_date(args.date)
            if (parsed_dir(args.archive, d) / REPORT_NAME).is_file() and not args.force:
                log.info("%s already parsed (use --force to re-parse)", d)
                return 0
            report = parse_day(args.archive, d, cfg)
            print(summary_line(d.isoformat(), report))
            return 0
        if args.command == "check":
            d = parse_date(args.date)
            day_dir = parsed_dir(args.archive, d)
            report = load_report(day_dir)
            acc = compute_acceptance(day_dir / "stop_passages.csv", report.get("acceptance_inputs", {}))
            print(f"{d}  schedule {report.get('schedule_version')}  rows {report.get('stops', {}).get('rows')}")
            print(format_acceptance(acc))
            return 0 if acc["pass"] else 1
        if args.command == "combine":
            res = combine(args.archive, parse_date(args.d_from), parse_date(args.d_to))
            print(f"combined {len(res['days'])} day(s) into {args.archive / 'parsed' / 'combined'}: {res['rows']}")
            if res["missing"]:
                print(f"not parsed (skipped): {', '.join(res['missing'])}")
            return 0
        if args.command == "notify-fail":
            result = args.result if args.result is not None else os.environ.get("SERVICE_RESULT", "")
            return notify_fail(_load_cfg(args.config), result)
    except (ConfigError, ValueError, FileNotFoundError, DayError) as e:
        log.error("%s", e)
        return 2
    except Exception as e:
        log.exception("failed: %s", _short(e))
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
