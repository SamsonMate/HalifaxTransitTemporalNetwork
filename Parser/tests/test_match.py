import numpy as np
import pytest

from conftest import make_tracks, shape
from parser.io import Match, Passage
from parser.match import fix_set, match_run, viterbi

MC = Match()


def test_lockout_regression_parallel_leg_fix_is_skipped_and_later_fixes_kept():
    # Out along y=0, back along y=200. One fix jumps next to the return leg.
    s = shape((0, 0), (2000, 0), (2000, 200), (0, 200))
    fixes = []
    for i in range(12):
        x = 100.0 * i
        y = 195.0 if i == 4 else 0.0  # > 150 m from the outbound leg, 5 m from the return leg
        fixes.append(("V", "R", 30 * i, x, y))
    tr = make_tracks(fixes)
    idx = np.arange(len(tr))
    m = match_run(tr, idx, s, MC)
    assert 4 not in m.kept.tolist()
    assert m.kept.tolist() == [i for i in range(12) if i != 4]
    assert m.P[-1] == pytest.approx(1100)


def test_detour_longer_than_lookback_does_not_lock_out():
    s = shape((0, 0), (5000, 0))
    fixes = [("V", "R", 30 * i, 100.0 * i, 0.0) for i in range(10)]
    # 20 fixes on a detour 500 m off the shape, then back on it further along.
    fixes += [("V", "R", 30 * (10 + i), 1000 + 100.0 * i, 500.0) for i in range(20)]
    fixes += [("V", "R", 30 * (30 + i), 3000 + 100.0 * i, 0.0) for i in range(10)]
    tr = make_tracks(fixes)
    m = match_run(tr, np.arange(len(tr)), s, MC)
    assert len(m.kept) == 20
    assert m.P[-1] == pytest.approx(3900)
    assert m.trailing_skipped() == 0


def test_backward_jump_beyond_tolerance_is_skipped():
    t = np.array([0, 30, 60, 90])
    A = np.array([[100.0], [400.0], [300.0], [700.0]])  # 400 -> 300 goes back 100 m
    O = np.zeros_like(A)
    path = viterbi(t, A, O, MC)
    kept = [i for i, _ in path]
    assert 0 in kept and 3 in kept
    assert not (1 in kept and 2 in kept)


def test_fix_without_candidates_is_only_skipped_and_no_fix_kept_means_unmatched():
    s = shape((0, 0), (1000, 0))
    tr = make_tracks([("V", "R", 30 * i, 100.0 * i, 900.0) for i in range(5)])
    m = match_run(tr, np.arange(5), s, MC)
    assert m.unmatched
    assert not m.had_cand.any()


def test_fix_set_includes_terminal_window_fixes_near_first_and_last_stop():
    pc = Passage()
    fixes = [
        ("V", "PREV", 0, 0.0, 0.0),  # 1000 s before: outside the window
        ("V", "PREV", 500, 100.0, 0.0),  # within window and radius of the first stop
        ("V", "PREV", 600, 2000.0, 0.0),  # within window, too far
        ("V", "R", 1000, 0.0, 0.0),
        ("V", "R", 1030, 300.0, 0.0),
        ("V", "NEXT", 1100, 320.0, 0.0),  # near the last stop, after the run
        ("W", "R", 1010, 0.0, 0.0),  # other vehicle
    ]
    tr = make_tracks(fixes)
    v = tr.veh_codes["V"]
    idx = fix_set(tr, "R", v, (0.0, 0.0), (300.0, 0.0), pc)
    assert sorted(tr.t[idx].tolist()) == [500, 1000, 1030, 1100]


def test_off_shape_stretches_are_interior_only_and_need_min_fixes():
    s = shape((0, 0), (5000, 0))
    fixes = [("V", "R", 30 * i, 100.0 * i, 900.0) for i in range(3)]  # leading: off-shape, not reported
    fixes += [("V", "R", 30 * (3 + i), 300 + 100.0 * i, 0.0) for i in range(5)]  # 300..700
    fixes += [("V", "R", 30 * 8, 800.0, 400.0)]  # a single off-shape fix: below min_fixes
    fixes += [("V", "R", 30 * (9 + i), 900 + 100.0 * i, 0.0) for i in range(3)]  # 900..1100
    fixes += [("V", "R", 30 * (12 + i), 1200 + 100.0 * i, 500.0) for i in range(4)]  # detour
    fixes += [("V", "R", 30 * (16 + i), 1600 + 100.0 * i, 0.0) for i in range(3)]  # 1600..1800
    fixes += [("W", "X", 30 * 13, 1300.0, 900.0)]  # another vehicle: irrelevant
    tr = make_tracks(fixes)
    v = tr.veh_codes["V"]
    a, b = tr.veh_range(v)
    idx = np.arange(a, b)
    m = match_run(tr, idx, s, MC)
    own = tr.trip[m.idx] == tr.trip_codes["R"]
    assert m.off_shape_stretches(own, 2) == [(pytest.approx(1100), pytest.approx(1600))]
    assert len(m.off_shape_stretches(own, 1)) == 2
