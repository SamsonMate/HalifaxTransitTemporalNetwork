"""Alert overlap: which events an alert row covers in time and target.

The effective window is the *intersection* of ``[first_seen, last_seen]`` (when the alert
was in the feed) and ``[active_start, active_end]``. Never the union: active periods
routinely start months earlier and run to the year-3000 sentinel.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from .schema import OPEN_END, to_float, to_str

TARGETS = ("route_id", "stop_id", "trip_id")


def prepare_alerts(raw: pd.DataFrame) -> pd.DataFrame:
    """Typed alert rows with the effective window ``[lo, hi]`` (closed; ``hi`` may be +inf)."""
    a = pd.DataFrame({c: to_str(raw, c) for c in (*TARGETS, "alert_id", "effect")})
    first, last = to_float(raw, "first_seen_utc"), to_float(raw, "last_seen_utc")
    start, end = to_float(raw, "active_start_utc"), to_float(raw, "active_end_utc")
    end = end.where(end.notna() & (end < OPEN_END), np.inf)
    a["lo"] = np.fmax(first, start)  # fmax ignores an empty active_start
    a["hi"] = np.fmin(last, end)
    return a


def alert_flags(events: pd.DataFrame, alerts: pd.DataFrame) -> tuple[np.ndarray, np.ndarray, dict]:
    """``(alert_any, alert_detour, stats)`` for ``events`` (positional), from ``prepare_alerts`` rows.

    Every non-empty target field must match: ``route_id`` equal, ``stop_id`` in {src, dst},
    ``trip_id`` equal. Rows with no target match nothing.
    """
    n = len(events)
    hit_any = np.zeros(n, dtype=bool)
    hit_detour = np.zeros(n, dtype=bool)

    has = alerts[list(TARGETS)].notna()
    untargeted = ~has.any(axis=1)
    empty_window = ~(alerts["lo"] <= alerts["hi"])
    trips = set(events["trip_id"].dropna())
    stats = {
        "alert_rows": int(len(alerts)),
        "distinct_alerts": int(alerts["alert_id"].nunique()),
        "untargeted_rows": int(untargeted.sum()),
        "empty_window_rows": int((empty_window & ~untargeted).sum()),
        "trip_id_not_in_events_rows": int((alerts["trip_id"].notna() & ~alerts["trip_id"].isin(trips)).sum()),
    }

    ev = pd.DataFrame({
        "i": np.arange(n),
        "route_id": events["route_id"].to_numpy(),
        "trip_id": events["trip_id"].to_numpy(),
        "src": events["src"].to_numpy(),
        "dst": events["dst"].to_numpy(),
        "t_start": events["t_start"].astype("float64").to_numpy(),
        "t_end": events["t_end"].astype("float64").to_numpy(),
    })

    usable = alerts[~untargeted & ~empty_window]
    pattern = has.loc[usable.index]
    for key, grp in usable.groupby([pattern[c] for c in TARGETS], sort=True):
        on = [c for c, present in zip(TARGETS, key) if present]
        plain = [c for c in on if c != "stop_id"]
        left = grp[[*on, "lo", "hi", "effect"]]
        if "stop_id" in on:
            m = pd.concat([
                left.merge(ev[[*plain, end, "i", "t_start", "t_end"]],
                           left_on=[*plain, "stop_id"], right_on=[*plain, end])
                for end in ("src", "dst")
            ])
        else:
            m = left.merge(ev[[*plain, "i", "t_start", "t_end"]], on=plain)
        m = m[(m["lo"] <= m["t_end"]) & (m["hi"] >= m["t_start"])]
        hit_any[m["i"].to_numpy()] = True
        hit_detour[m.loc[m["effect"] == "DETOUR", "i"].to_numpy()] = True

    return hit_any, hit_detour, stats
