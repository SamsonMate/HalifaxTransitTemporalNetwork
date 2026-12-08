import numpy as np
import pytest

from conftest import make_tracks, shape
from parser.io import Match, Passage
from parser.match import match_run
from parser.passages import RunFeed, RunPlan, crossing, pick_passages

PC = Passage()


def _plan(d, stop_ids=None, feed=None, skipped=None):
    n = len(d)
    return RunPlan(
        trip_id="R", route_id="1", direction_id="0", shape_id="SH", sched_source="published",
        seq=np.arange(1, n + 1), stop_ids=stop_ids or [f"S{i}" for i in range(n)],
        sched=np.full(n, np.nan), d=np.array(d, dtype=float), feed=feed,
        skipped=np.zeros(n, dtype=bool) if skipped is None else np.array(skipped),
    )


def test_jitter_across_a_stop_gives_exactly_one_passage():
    s = shape((0, 0), (2000, 0))
    xs = [400, 490, 510, 495, 505, 520, 600, 700]
    tr = make_tracks([("V", "R", 30 * i, float(x), 0.0) for i, x in enumerate(xs)])
    m = match_run(tr, np.arange(len(xs)), s, Match())
    assert len(m.kept) == len(xs)  # small backward jitter is within back_tol
    hit = crossing(m.P, m.t, 500.0, PC.max_gap_s)
    assert hit is not None
    t_pass, window = hit
    assert window == 30
    assert t_pass == pytest.approx(30 + 30 * (500 - 490) / (510 - 490))
    # P never decreases, so the stop is crossed by exactly one pair.
    assert int(((m.P[:-1] < 500) & (m.P[1:] >= 500)).sum()) == 1


def test_crossing_rejects_gaps_over_max_gap():
    P = np.array([0.0, 100.0, 900.0])
    t = np.array([0, 30, 300])
    assert crossing(P, t, 500.0, 120) is None


def test_origin_and_terminal_use_margin_thresholds():
    # A bus parked within 30 m of the first stop, then leaving; then arriving at the terminal.
    s = shape((0, 0), (1000, 0))
    xs = [5, 10, 20, 15, 25, 60, 300, 600, 900, 960, 990, 1000]
    tr = make_tracks([("V", "R", 30 * i, float(x), 0.0) for i, x in enumerate(xs)])
    m = match_run(tr, np.arange(len(xs)), s, Match())
    plan = _plan([0.0, 500.0, 1000.0])
    plan.match = m
    sps, facts = pick_passages(plan, PC)
    # Departure at the d_first + 30 m crossing (between x=25 at t=120 and x=60 at t=150).
    assert sps[0].pass_source == "gps_origin"
    assert sps[0].pass_utc == pytest.approx(120 + 30 * (30 - 25) / (60 - 25))
    # Arrival at the d_last - 30 m crossing (between x=960 at t=270 and x=990 at t=300).
    assert sps[2].pass_source == "gps_terminal"
    assert sps[2].pass_utc == pytest.approx(270 + 30 * (970 - 960) / (990 - 960))
    assert sps[1].pass_source == "gps"
    assert facts["origin_eligible"] and facts["origin_recorded"]
    assert facts["terminal_eligible"] and facts["terminal_recorded"]


def test_origin_none_when_first_fix_already_past_threshold_and_no_feed_fallback_for_ends():
    s = shape((0, 0), (1000, 0))
    xs = [100, 400, 700]
    tr = make_tracks([("V", "R", 30 * i, float(x), 0.0) for i, x in enumerate(xs)])
    rf = RunFeed()
    rf.tu_final = {1: (5, True), 2: (77, True), 3: (9, True)}
    plan = _plan([0.0, 500.0, 1000.0], feed=rf)
    plan.match = match_run(tr, np.arange(3), s, Match())
    sps, facts = pick_passages(plan, PC)
    assert sps[0].pass_source == "none" and sps[0].tu_final_utc is None
    assert sps[2].pass_source == "none" and sps[2].tu_final_utc is None
    assert sps[1].pass_source == "gps" and sps[1].tu_final_utc == 77  # tu_final always filled
    assert not facts["origin_eligible"]


def test_tu_final_fallback_and_skipped_stops():
    rf = RunFeed()
    rf.tu_final = {2: (1000, True), 3: (1100, True)}
    plan = _plan([0.0, 300.0, 600.0, 1000.0], feed=rf, skipped=[False, False, True, False])
    plan.match = None
    sps, _ = pick_passages(plan, PC)
    assert [sp.pass_source for sp in sps] == ["none", "tu_final", "none", "none"]
    assert sps[1].pass_utc == 1000
    assert sps[2].tu_final_utc == 1100 and sps[2].pass_utc is None  # skipped: no passage


def test_unplaceable_stop_gets_no_gps_but_keeps_fallback():
    s = shape((0, 0), (1000, 0))
    xs = [0, 200, 400, 600, 800, 1000]
    tr = make_tracks([("V", "R", 30 * i, float(x), 0.0) for i, x in enumerate(xs)])
    rf = RunFeed()
    rf.tu_final = {2: (4242, True)}
    plan = _plan([0.0, np.nan, 1000.0], feed=rf)
    plan.match = match_run(tr, np.arange(len(xs)), s, Match())
    sps, _ = pick_passages(plan, PC)
    assert sps[1].pass_source == "tu_final" and sps[1].pass_utc == 4242
