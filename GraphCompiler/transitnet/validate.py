"""Per-day validation (spec items 1-7). Only rows in != rows out fails a day."""

from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd

from .schema import FLAG_COLUMNS, DayError

MIN_CHAINING = 0.999


def chaining(events: pd.DataFrame) -> tuple[int, int]:
    """``(pairs, breaks)`` over consecutive events of each trip, ordered by ``from_seq``.

    A pair chains when ``dst`` of one is ``src`` of the next and ``t_end`` is the next ``t_start``.
    """
    s = events[["trip_id", "from_seq", "src", "dst", "t_start", "t_end"]]
    s = s.sort_values(["trip_id", "from_seq"], kind="stable")
    nxt = s.shift(-1)
    same = s["trip_id"].notna() & (s["trip_id"] == nxt["trip_id"])
    linked = (s["dst"] == nxt["src"]) & (s["t_end"] == nxt["t_start"]).fillna(False).astype(bool)
    pairs = int(same.sum())
    return pairs, pairs - int((same & linked).sum())


def validate_day(day: date, rows_in: int, events: pd.DataFrame, stats: dict) -> dict:
    """Return the day's validation record; raise ``DayError`` if any input row was lost."""
    n = len(events)
    if n != rows_in:
        raise DayError(f"{day}: {rows_in} input edges but {n} events")

    flags = {f: int(events[f].sum()) for f in FLAG_COLUMNS}
    quality = {str(k): int(v) for k, v in events["quality"].value_counts(dropna=False).sort_index().items()}
    pairs, breaks = chaining(events)
    w = events["weight"].dropna()
    nonpos = events["flag_nonpositive_duration"]
    tu_end = (events["pass_source_from"] == "tu_final") | (events["pass_source_to"] == "tu_final")
    by_route = events.groupby("route_id", observed=True)[["alert_any", "alert_detour"]].mean()

    rec = {
        "rows_in": rows_in,
        "rows_out": n,
        "flags": flags,
        "quality": quality,
        "quality_share": {k: v / n for k, v in quality.items()} if n else {},
        "chaining": {"pairs": pairs, "breaks": breaks, "share": (pairs - breaks) / pairs if pairs else None},
        "time_order_violations": int(((events["t_end"] < events["t_start"]).fillna(False) & ~nonpos).sum()),
        "nonpositive_without_tu_final": int((nonpos & ~tu_end).sum()),
        "weight": {
            "median": float(w.median()) if len(w) else None,
            "p10": float(np.percentile(w, 10)) if len(w) else None,
            "p90": float(np.percentile(w, 90)) if len(w) else None,
            "missing": int(n - len(w)),
        },
        "alerts": {
            **stats,
            "alert_any_share": float(events["alert_any"].mean()) if n else 0.0,
            "alert_detour_share": float(events["alert_detour"].mean()) if n else 0.0,
            "routes_fully_alerted": sorted(by_route.index[by_route["alert_any"] >= 1.0]),
        },
        "trip_modified_true": int(events["trip_modified"].sum()),
        "off_shape": int(events["off_shape"].sum()),
    }

    warn = []
    if flags["flag_weight_mismatch"]:
        warn.append(f"flag_weight_mismatch on {flags['flag_weight_mismatch']} events (parser issue)")
    if pairs and rec["chaining"]["share"] < MIN_CHAINING:
        warn.append(f"trip chaining {rec['chaining']['share']:.3%} < {MIN_CHAINING:.1%}")
    if rec["time_order_violations"]:
        warn.append(f"{rec['time_order_violations']} events with t_end < t_start not flagged nonpositive")
    if stats.get("service_date_mismatch_rows"):
        warn.append(f"{stats['service_date_mismatch_rows']} input rows have a different service_date")
    if rec["alerts"]["routes_fully_alerted"]:
        warn.append(f"routes alerted on every event: {', '.join(rec['alerts']['routes_fully_alerted'])}")
    if rec["weight"]["missing"]:
        warn.append(f"{rec['weight']['missing']} events with no weight")
    rec["warnings"] = warn
    return rec


def summary_line(day: date, rec: dict) -> str:
    n, w, c, a = rec["rows_out"], rec["weight"], rec["chaining"], rec["alerts"]
    q = " ".join(f"{k} {v:.1%}" for k, v in rec["quality_share"].items())
    f = " ".join(f"{k.removeprefix('flag_')}={v}" for k, v in rec["flags"].items())
    chain = f"{c['share']:.3%}" if c["share"] is not None else "n/a"
    wtxt = f"{w['median']:+.0f}/{w['p10']:+.0f}/{w['p90']:+.0f}s" if w["median"] is not None else "n/a"
    return (f"{day}  {n:,} events | {q} | {f} | chain {chain} | weight med/p10/p90 {wtxt}"
            f" | alert any {a['alert_any_share']:.1%} detour {a['alert_detour_share']:.1%}")
