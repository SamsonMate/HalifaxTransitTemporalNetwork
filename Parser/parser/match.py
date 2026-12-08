"""Step 2: match a run's fixes to its shape with a Viterbi over along-route candidates."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .io import Match, Passage
from .static import Shape
from .tracks import Tracks


@dataclass
class MatchResult:
    idx: np.ndarray  # global fix indices of the fix set, time-ordered
    had_cand: np.ndarray  # bool per fix-set element: any candidate within fix_radius_m
    cand_max: np.ndarray  # per fix-set element: furthest candidate along the shape (NaN if none)
    kept: np.ndarray  # positions into idx that were kept, ascending
    a: np.ndarray  # along-route position of each kept fix
    P: np.ndarray  # forward-only progress (running max of a)
    t: np.ndarray  # time of each kept fix

    @property
    def unmatched(self) -> bool:
        return len(self.kept) == 0

    @property
    def kept_idx(self) -> np.ndarray:
        return self.idx[self.kept]

    def off_shape_stretches(self, own: np.ndarray, min_fixes: int) -> list[tuple[float, float]]:
        """Along-route intervals (P[k], P[k+1]) the bus spent off the scheduled shape.

        A stretch is a pair of consecutive kept fixes with at least ``min_fixes`` of the
        run's own fixes between them that had no candidate. Only interior stretches are
        reported: before the first and after the last kept fix the bus may be in a
        layover or deadhead rather than on a detour.
        """
        out = []
        for j in range(len(self.kept) - 1):
            a, b = self.kept[j], self.kept[j + 1]
            if b - a - 1 < min_fixes:
                continue
            mid = slice(a + 1, b)
            if int((~self.had_cand[mid] & own[mid]).sum()) >= min_fixes:
                out.append((float(self.P[j]), float(self.P[j + 1])))
        return out

    def trailing_skipped(self, mask: np.ndarray | None = None, ahead_of: float | None = None) -> int:
        """Fix-set elements after the last kept fix that had a candidate (all skipped).

        ``mask`` (per fix-set element) restricts the count, e.g. to the run's own labels;
        ``ahead_of`` counts only fixes with a candidate at or beyond that along position.
        """
        last = self.kept[-1] if len(self.kept) else -1
        had = self.had_cand if mask is None else self.had_cand & mask
        if ahead_of is not None:
            with np.errstate(invalid="ignore"):
                had = had & (self.cand_max >= ahead_of)
        return int(had[last + 1 :].sum())


def empty_match() -> MatchResult:
    e = np.empty(0)
    ei = np.empty(0, dtype=np.int64)
    return MatchResult(ei, np.empty(0, dtype=bool), e, ei, e, e, ei)


def fix_set(
    tracks: Tracks,
    trip_id: str,
    vcode: int,
    first_xy: tuple[float, float],
    last_xy: tuple[float, float],
    pc: Passage,
) -> np.ndarray:
    """Global indices of run R's fix set on vehicle V, time-ordered.

    V's fixes labelled R, plus V's fixes within ``terminal_window_s`` before the first
    labelled fix that lie within ``terminal_radius_m`` of R's first stop, plus the same
    after the last labelled fix near R's last stop.
    """
    if vcode < 0:
        return np.empty(0, dtype=np.int64)
    a, b = tracks.veh_range(vcode)
    code = tracks.trip_codes.get(trip_id, -1)
    rel = np.flatnonzero(tracks.trip[a:b] == code)
    if not len(rel):
        return np.empty(0, dtype=np.int64)
    tv = tracks.t[a:b]
    t0, t1 = tv[rel[0]], tv[rel[-1]]
    parts = [a + rel]
    for (sx, sy), lo, hi in (
        (first_xy, np.searchsorted(tv, t0 - pc.terminal_window_s, "left"), rel[0]),
        (last_xy, rel[-1] + 1, np.searchsorted(tv, t1 + pc.terminal_window_s, "right")),
    ):
        if hi <= lo or np.isnan(sx):
            continue
        g = np.arange(a + lo, a + hi)
        near = np.hypot(tracks.x[g] - sx, tracks.y[g] - sy) <= pc.terminal_radius_m
        parts.append(g[near])
    return np.unique(np.concatenate(parts))


def viterbi(t: np.ndarray, A: np.ndarray, O: np.ndarray, mc: Match) -> list[tuple[int, int]]:
    """Best (fix, candidate) path; fixes not on the path are skipped.

    allowed(j,c' -> i,c): -back_tol <= a[i,c]-a[j,c'] <= vmax*(t[i]-t[j]) + slack
    cost[i,c] = off[i,c] + min(skip*i, min_{j in lookback window, allowed} cost[j,c'] + skip*(i-j-1))
    end = argmin cost[i,c] + skip*(n-1-i)

    The lookback window is the last ``lookback`` fixes *that have candidates*. Fixes
    without candidates can only be skipped (they still pay the skip cost), so a detour
    off the shape longer than ``lookback`` fixes does not lock the rest of the run out.
    """
    n, k = A.shape
    if n == 0:
        return []
    skip = mc.skip_cost_m
    valid = ~np.isnan(O)
    cost = np.full((n, k), np.inf)
    bpj = np.full((n, k), -1, dtype=np.int64)
    bpc = np.full((n, k), -1, dtype=np.int64)
    ar_k = np.arange(k)
    recent: list[int] = []  # last `lookback` fixes with candidates
    for i in range(n):
        if not valid[i].any():
            continue
        best = np.full(k, skip * i)
        bj = np.full(k, -1, dtype=np.int64)
        bc = np.full(k, -1, dtype=np.int64)
        if recent:
            js = np.array(recent)
            Aj = A[js]
            dt = (t[i] - t[js]).astype(float)
            diff = A[i][None, None, :] - Aj[:, :, None]  # (W, k', k)
            with np.errstate(invalid="ignore"):
                ok = (diff >= -mc.back_tol_m) & (diff <= (mc.vmax_mps * dt + mc.slack_m)[:, None, None])
            tot = cost[js][:, :, None] + (skip * (i - js - 1))[:, None, None]
            tot = np.where(ok, tot, np.inf).reshape(-1, k)
            am = np.argmin(tot, axis=0)
            mv = tot[am, ar_k]
            better = mv <= best  # prefer continuing a chain over restarting on ties
            best = np.where(better, mv, best)
            bj = np.where(better, js[am // k], -1)
            bc = np.where(better, am % k, -1)
        cost[i] = np.where(valid[i], O[i] + best, np.inf)
        bpj[i] = bj
        bpc[i] = bc
        recent.append(i)
        if len(recent) > mc.lookback:
            recent.pop(0)
    final = cost + (skip * (n - 1 - np.arange(n)))[:, None]
    flat = int(np.argmin(final))
    i, c = divmod(flat, k)
    if not np.isfinite(final[i, c]):
        return []
    path = []
    while i >= 0:
        path.append((i, c))
        i, c = int(bpj[i, c]), int(bpc[i, c])
    path.reverse()
    return path


def match_run(tracks: Tracks, idx: np.ndarray, shape: Shape | None, mc: Match) -> MatchResult:
    if shape is None or not len(idx):
        r = empty_match()
        r.idx = idx
        r.had_cand = np.zeros(len(idx), dtype=bool)
        r.cand_max = np.full(len(idx), np.nan)
        return r
    t = tracks.t[idx]
    A, O = shape.candidates(tracks.x[idx], tracks.y[idx], mc.fix_radius_m, mc.max_candidates)
    had = ~np.isnan(O).all(axis=1)
    cmax = np.full(len(idx), np.nan)
    cmax[had] = np.nanmax(A[had], axis=1)
    path = viterbi(t, A, O, mc)
    kept = np.array([i for i, _ in path], dtype=np.int64)
    a = np.array([A[i, c] for i, c in path], dtype=float)
    P = np.maximum.accumulate(a) if len(a) else a
    return MatchResult(idx, had, cmax, kept, a, P, t[kept] if len(kept) else np.empty(0, dtype=np.int64))
