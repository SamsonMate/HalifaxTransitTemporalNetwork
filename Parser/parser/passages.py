"""Steps 3-5: GPS crossings, origin/terminal, feed fallback, and the per-stop pick."""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from .clean import REL_CANCELED, Record
from .io import Passage
from .match import MatchResult

# --------------------------------------------------------------------------- Step 5 state


@dataclass(slots=True)
class RunFeed:
    """Everything the parser keeps about one run from the trip-updates stream."""

    prev_seqs: frozenset = frozenset()
    last_pred: dict = field(default_factory=dict)  # seq -> (arr_time, from_assigned_record)
    feed_sched: dict = field(default_factory=dict)  # seq -> latest non-empty scheduled_time
    tu_final: dict = field(default_factory=dict)  # seq -> (time, from_assigned_record)
    listing: dict = field(default_factory=dict)  # seq -> (stop_id, skipped, scheduled_time) from last listing record
    rel: int = 0  # trip schedule relationship of the last record
    vehicle_id: str = ""  # vehicle of the last record that had one
    base_trip_id: str = ""
    route_id: str = ""
    direction_id: str = ""
    n_records: int = 0
    modified: bool = False  # any record carried a trip modification
    first_ts: int = 0
    last_ts: int = 0

    @property
    def cancelled(self) -> bool:
        return self.rel == REL_CANCELED


class FeedState:
    """Walks cleaned records in snapshot order (Step 5); keeps nothing per snapshot."""

    def __init__(self) -> None:
        self.runs: dict[str, RunFeed] = {}

    def update(self, header_ts: int, records: dict[str, Record]) -> None:
        for trip_id, rec in records.items():
            rf = self.runs.get(trip_id)
            if rf is None:
                rf = self.runs[trip_id] = RunFeed(first_ts=header_ts)
            cur = rec.stops
            if rf.prev_seqs:
                # Stops in the run's previous record but absent now dropped off the front:
                # their last assigned prediction is the fallback passage. A later drop
                # (after a stop came back) overwrites an earlier one.
                for seq in rf.prev_seqs.difference(cur):
                    lp = rf.last_pred.get(seq)
                    if lp is not None:
                        rf.tu_final[seq] = lp
            for seq, (stop_id, skipped, arr, sched) in cur.items():
                rf.listing[seq] = (stop_id, skipped, sched)
                if sched is not None:
                    rf.feed_sched[seq] = sched
                if rec.has_vehicle and arr is not None:
                    rf.last_pred[seq] = (arr, True)
            rf.prev_seqs = frozenset(cur)
            rf.rel = rec.trip_rel
            if rec.has_vehicle:
                rf.vehicle_id = rec.vehicle_id
            if rec.base_trip_id:
                rf.base_trip_id = rec.base_trip_id
            if rec.route_id:
                rf.route_id = rec.route_id
            if rec.direction_id:
                rf.direction_id = rec.direction_id
            rf.modified |= rec.modified
            rf.n_records += 1
            rf.last_ts = header_ts


# --------------------------------------------------------------------------- Steps 3-4


def crossing(P: np.ndarray, t: np.ndarray, thr: float, max_gap_s: float) -> tuple[float, float] | None:
    """First kept pair (k, k+1) with P[k] < thr <= P[k+1] and a gap <= max_gap_s.

    Returns (interpolated time, gap). P never decreases, so at most one pair brackets
    ``thr``: a stop gets at most one passage.
    """
    if len(P) < 2 or np.isnan(thr):
        return None
    dt = np.diff(t).astype(float)
    hit = np.flatnonzero((P[:-1] < thr) & (P[1:] >= thr) & (dt <= max_gap_s))
    if not len(hit):
        return None
    k = int(hit[0])
    frac = (thr - P[k]) / (P[k + 1] - P[k])
    return float(t[k] + dt[k] * frac), float(dt[k])


# --------------------------------------------------------------------------- pick


@dataclass
class RunPlan:
    """One row-producing run: static schedule run or ADDED run from the feed."""

    trip_id: str
    route_id: str
    direction_id: str
    shape_id: str
    sched_source: str  # published | feed
    seq: np.ndarray
    stop_ids: list[str]
    sched: np.ndarray  # float UTC epoch, NaN if unknown
    d: np.ndarray  # along-shape stop positions, NaN = unplaceable
    feed: RunFeed | None = None
    vehicle_id: str = ""
    vcode: int = -1
    labelled: bool = False  # vehicle comes from position labels
    match: MatchResult | None = None
    skipped: np.ndarray | None = None

    @property
    def placeable(self) -> np.ndarray:
        return ~np.isnan(self.d)

    def d_first(self) -> float:
        p = np.flatnonzero(self.placeable)
        return float(self.d[p[0]]) if len(p) else np.nan

    def d_last(self) -> float:
        p = np.flatnonzero(self.placeable)
        return float(self.d[p[-1]]) if len(p) else np.nan


@dataclass
class StopPassage:
    pass_utc: float | None = None
    pass_source: str = "none"
    pass_window_s: float | None = None
    tu_final_utc: int | None = None


def pick_passages(run: RunPlan, pc: Passage) -> tuple[list[StopPassage], dict]:
    """Per-stop passage for one run, plus per-run facts the acceptance metrics need."""
    n = len(run.seq)
    skipped = run.skipped if run.skipped is not None else np.zeros(n, dtype=bool)
    m = run.match
    P = m.P if m is not None else np.empty(0)
    t = m.t if m is not None else np.empty(0)
    feed = run.feed
    out = [StopPassage() for _ in range(n)]
    facts = {"gps_passages": 0, "origin_eligible": False, "origin_recorded": False,
             "terminal_eligible": False, "terminal_recorded": False, "tu_final_unassigned": 0}
    for i in range(n):
        sp = out[i]
        first, last = i == 0, i == n - 1
        mid = not first and not last
        if mid and feed is not None:
            tf = feed.tu_final.get(int(run.seq[i]))
            if tf is not None:
                sp.tu_final_utc = int(tf[0])
                if not tf[1]:
                    facts["tu_final_unassigned"] += 1
        if skipped[i]:
            continue
        di = run.d[i]
        if first:
            thr = di + pc.terminal_margin_m
            if len(P) and not np.isnan(thr) and P[0] < thr:
                facts["origin_eligible"] = True
            hit = crossing(P, t, thr, pc.max_gap_s)
            if hit:
                sp.pass_utc, sp.pass_window_s = hit
                sp.pass_source = "gps_origin"
                facts["origin_recorded"] = True
        elif last:
            thr = di - pc.terminal_margin_m
            if len(P) and not np.isnan(di) and P[-1] >= di - pc.terminal_radius_m:
                facts["terminal_eligible"] = True
            hit = crossing(P, t, thr, pc.max_gap_s)
            if hit:
                sp.pass_utc, sp.pass_window_s = hit
                sp.pass_source = "gps_terminal"
                facts["terminal_recorded"] = facts["terminal_eligible"]
        else:
            hit = crossing(P, t, di, pc.max_gap_s)
            if hit:
                sp.pass_utc, sp.pass_window_s = hit
                sp.pass_source = "gps"
                facts["gps_passages"] += 1
            elif sp.tu_final_utc is not None:
                sp.pass_utc = float(sp.tu_final_utc)
                sp.pass_source = "tu_final"
    return out, facts
