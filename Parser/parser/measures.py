"""Distance along the route from each stop at its scheduled time (``dist_m_at_sched``)."""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

from .io import Distance, Passage
from .passages import RunPlan
from .tracks import Tracks

ON_TRIP = "on_trip"
PREVIOUS_TRIP = "previous_trip"
TRIP_FINISHED = "trip_finished"
OFF_ROUTE = "off_route"
NO_FIXES = "no_fixes"
NO_VEHICLE = "no_vehicle"
BETWEEN_TRIPS = "between_trips"  # estimate, not in the spec: see _between_trips
MEASURED = (ON_TRIP, PREVIOUS_TRIP)


@dataclass
class DistContext:
    tracks: Tracks
    runs: dict[str, RunPlan]  # every row-producing run, by trip_id
    order: dict[int, list[str]]  # vehicle code -> its runs in run order
    pc: Passage
    dc: Distance
    stop_xy: callable  # stop_id -> (x, y)
    _kept: dict[str, dict[int, float]] = field(default_factory=dict)
    _pos: dict[int, dict[str, int]] = field(default_factory=dict)
    _first_label: dict[tuple[str, int], float] = field(default_factory=dict)
    _own_span: dict[str, tuple[float, float] | None] = field(default_factory=dict)

    def kept(self, trip_id: str) -> dict[int, float]:
        """Global fix index -> forward-only progress P, for fixes kept by the run's Viterbi."""
        k = self._kept.get(trip_id)
        if k is None:
            run = self.runs.get(trip_id)
            m = run.match if run is not None else None
            k = {} if m is None or m.unmatched else dict(zip(m.kept_idx.tolist(), m.P.tolist()))
            self._kept[trip_id] = k
        return k

    def own_kept_span(self, trip_id: str) -> tuple[float, float] | None:
        """(first, last) time of the run's kept fixes that carry its own label."""
        if trip_id in self._own_span:
            return self._own_span[trip_id]
        span = None
        run = self.runs.get(trip_id)
        m = run.match if run is not None else None
        code = self.tracks.trip_codes.get(trip_id)
        if m is not None and not m.unmatched and code is not None:
            own = self.tracks.trip[m.kept_idx] == code
            if own.any():
                t = m.t[own]
                span = (float(t.min()), float(t.max()))
        self._own_span[trip_id] = span
        return span

    def first_label_t(self, trip_id: str, vcode: int) -> float:
        """Time of V's first fix labelled ``trip_id`` (inf if none)."""
        key = (trip_id, vcode)
        t = self._first_label.get(key)
        if t is None:
            idx = self.tracks.labelled(trip_id)
            idx = idx[self.tracks.veh[idx] == vcode]
            t = self._first_label[key] = float(self.tracks.t[idx].min()) if len(idx) else math.inf
        return t

    def position(self, vcode: int, trip_id: str) -> int | None:
        pos = self._pos.get(vcode)
        if pos is None:
            pos = self._pos[vcode] = {r: i for i, r in enumerate(self.order.get(vcode, []))}
        return pos.get(trip_id)


def dist_for_run(run: RunPlan, ctx: DistContext) -> list[tuple[float | None, str, bool]]:
    """(value, status, approx) per stop of ``run``."""
    n = len(run.seq)
    if not run.vehicle_id:
        return [(None, NO_VEHICLE, False)] * n
    if run.vcode < 0:  # assigned in the feed but never reported a position
        return [(None, NO_FIXES, False)] * n
    tr = ctx.tracks
    a0, b0 = tr.veh_range(run.vcode)
    tv = tr.t[a0:b0]
    out = []
    for i in range(n):
        ts = run.sched[i]
        if np.isnan(ts):
            out.append((None, NO_FIXES, False))
            continue
        k = int(np.searchsorted(tv, ts, side="right")) - 1  # t_a <= ts < t_b
        if k < 0 or k + 1 >= len(tv) or tv[k + 1] - tv[k] > ctx.pc.max_gap_s:
            out.append((None, NO_FIXES, False))
            continue
        ga, gb = a0 + k, a0 + k + 1
        out.append(_dist_one(run, i, ts, ga, gb, ctx))
    return out


def _other_keeper(run: RunPlan, ga: int, gb: int, ctx: DistContext) -> str | None:
    """The run of V (closest to R in run order) whose Viterbi kept both fixes, if any."""
    chain = ctx.order.get(run.vcode, [])
    pos_r = ctx.position(run.vcode, run.trip_id)
    best = None
    for p, tid in enumerate(chain):
        if tid in ctx.runs:
            k = ctx.kept(tid)
            if ga in k and gb in k:
                dist = abs(p - pos_r) if pos_r is not None else p
                if best is None or dist < best[0]:
                    best = (dist, tid)
    return None if best is None else best[1]


def _dist_one(run: RunPlan, i: int, ts: float, ga: int, gb: int, ctx: DistContext):
    tr = ctx.tracks
    R = run.trip_id
    kr = ctx.kept(R)
    if ga in kr and gb in kr:
        L = R
        kl = kr
    else:
        L = tr.trip_names[int(tr.trip[ga])]
        kl = ctx.kept(L) if L in ctx.runs else {}
        if ga not in kl or gb not in kl:
            # Another of V's runs may have kept both, e.g. the previous run's terminal
            # window when the label switched to R before the bus finished it.
            L = _other_keeper(run, ga, gb, ctx)
            if L is None:
                return _between_trips(run, i, ts, ctx)
            kl = ctx.kept(L)
    ta, tb = float(tr.t[ga]), float(tr.t[gb])
    pa, pb = kl[ga], kl[gb]
    p_t = pa + (pb - pa) * (ts - ta) / (tb - ta)
    d_s = run.d[i]
    if L == R:
        return (None if np.isnan(d_s) else p_t - d_s, ON_TRIP, False)
    pos_l = ctx.position(run.vcode, L)
    pos_r = ctx.position(run.vcode, R)
    if pos_l is None or pos_r is None:
        return (None, OFF_ROUTE, False)
    if pos_l > pos_r:
        return (None, TRIP_FINISHED, False)
    value, approx = _remaining(run, i, L, pos_l, pos_r, p_t, ctx)
    return (value, PREVIOUS_TRIP, approx)


def _between_trips(run: RunPlan, i: int, ts: float, ctx: DistContext):
    """Estimate for a bus between its previous run and R (layover or deadhead).

    Applies when ``ts`` falls after the last kept fix of V's latest earlier run L that
    carries L's own label, and before R's first kept fix that carries R's label (or,
    if R kept none, its first labelled fix). Terminal-window fixes borrowed from the
    neighbouring run do not count, and later times are mid-run (e.g. detours). The
    bus is taken to be at L's furthest kept progress, so the value is a lower bound
    on the distance still to cover. Not in the spec, which would report
    ``off_route``; flagged by its own status.
    """
    pos_r = ctx.position(run.vcode, run.trip_id)
    if pos_r is None:
        return (None, OFF_ROUTE, False)
    r_own = ctx.own_kept_span(run.trip_id)
    r_start = r_own[0] if r_own else ctx.first_label_t(run.trip_id, run.vcode)
    if ts >= r_start:
        return (None, OFF_ROUTE, False)
    chain = ctx.order[run.vcode]
    for pos_l in range(pos_r - 1, -1, -1):
        prev = ctx.runs.get(chain[pos_l])
        span = ctx.own_kept_span(chain[pos_l]) if prev is not None else None
        if span is None:
            continue
        if span[1] > ts:  # L still running: a mid-run gap, not between trips
            return (None, OFF_ROUTE, False)
        m = prev.match
        p_end = float(m.P[np.searchsorted(m.t, ts, side="right") - 1])  # progress as of ts
        p_end = min(p_end, prev.d_last())  # past L's last stop: nothing left of it
        value, approx = _remaining(run, i, prev.trip_id, pos_l, pos_r, p_end, ctx)
        return (value, BETWEEN_TRIPS, approx)
    return (None, OFF_ROUTE, False)


def _remaining(run: RunPlan, i: int, L: str, pos_l: int, pos_r: int, p_t: float, ctx: DistContext):
    """-(rest of L + runs between + R up to stop i + deadheads), and whether it is approximate."""
    chain = ctx.order[run.vcode][pos_l : pos_r + 1]
    d_s = run.d[i]
    approx = False
    remaining = ctx.runs[L].d_last() - p_t
    for mid in chain[1:-1]:
        mr = ctx.runs.get(mid)
        if mr is None or np.isnan(mr.d_first()):
            approx = True  # a run without geometry contributes nothing
            continue
        remaining += mr.d_last() - mr.d_first()
    if np.isnan(d_s) or np.isnan(run.d_first()) or np.isnan(remaining):
        return None, approx
    remaining += d_s - run.d_first()
    known = [c for c in chain if c in ctx.runs]
    for x, y in zip(known[:-1], known[1:]):
        lx, ly = ctx.stop_xy(ctx.runs[x].stop_ids[-1])
        fx, fy = ctx.stop_xy(ctx.runs[y].stop_ids[0])
        gap = math.hypot(fx - lx, fy - ly)
        if not math.isnan(gap) and gap > ctx.dc.deadhead_flag_m:
            remaining += gap
            approx = True
    return -remaining, approx
