import numpy as np
import pytest

from conftest import make_tracks, shape
from parser.io import Distance, Match, Passage
from parser.match import fix_set, match_run
from parser.measures import DistContext, dist_for_run
from parser.passages import RunPlan

PC = Passage()

# Shapes and stops, in metres. Each run has 3 stops at 0, 500, 1000 m along its shape.
SHAPES = {
    "L": shape((0, 0), (1000, 0)),
    "R": shape((1000, 0), (2000, 0)),
    "M": shape((2000, 0), (3000, 0)),
    "L2": shape((0, 1000), (1000, 1000)),
    "R2": shape((1000, 1500), (2000, 1500)),
    "Q": shape((0, -5000), (1000, -5000)),
    "L3": shape((0, 3000), (1000, 3000)),
    "R3": shape((1000, 3000), (2000, 3000)),
}
VEHICLE = {"L": "V", "R": "V", "M": "V", "L2": "V2", "R2": "V2", "Q": "W", "L3": "V3", "R3": "V3"}
STOP_XY = {}
for name, s in SHAPES.items():
    (x0, y0), (x1, y1) = s.P[0], s.P[-1]
    for i, f in enumerate((0.0, 0.5, 1.0)):
        STOP_XY[f"{name}{i}"] = (x0 + f * (x1 - x0), y0 + f * (y1 - y0))


def _fixes():
    out = []
    for t in range(0, 301, 20):  # vehicle V: L, then R, then M at 10 m/s along y=0
        x = 10.0 * t
        lab = "L" if t <= 100 else ("R" if t <= 200 else "M")
        out.append(("V", lab, t, x, 0.0))
    for t in range(0, 101, 20):  # vehicle V2: L2, then a 500 m deadhead to R2
        out.append(("V2", "L2", t, 10.0 * t, 1000.0))
    for t in range(120, 221, 20):
        out.append(("V2", "R2", t, 1000 + 10.0 * (t - 120), 1500.0))
    for t in range(0, 101, 20):  # vehicle W: labelled Q but far off its shape
        out.append(("W", "Q", t, 10.0 * t, -3000.0))
    for t in range(0, 101, 20):  # vehicle V3: L3, a layover 400 m off both shapes, then R3
        out.append(("V3", "L3", t, 10.0 * t, 3000.0))
    for t in range(120, 201, 20):
        out.append(("V3", "L3", t, 1000.0, 3400.0))
    for t in range(220, 321, 20):
        x = 1000 + 10.0 * (t - 220)
        out.append(("V3", "R3", t, x, 3400.0 if t == 280 else 3000.0))  # one mid-trip excursion
    return out


def _build(sched: dict[str, list[float]]):
    tr = make_tracks(_fixes())
    runs = {}
    for name, s in SHAPES.items():
        vid = VEHICLE[name]
        stop_ids = [f"{name}{i}" for i in range(3)]
        run = RunPlan(
            trip_id=name, route_id="1", direction_id="0", shape_id=name, sched_source="published",
            seq=np.array([1, 2, 3]), stop_ids=stop_ids,
            sched=np.array(sched.get(name, [np.nan] * 3), dtype=float),
            d=np.array([0.0, 500.0, 1000.0]), vehicle_id=vid, vcode=tr.veh_codes[vid], labelled=True,
        )
        first, last = STOP_XY[stop_ids[0]], STOP_XY[stop_ids[-1]]
        run.match = match_run(tr, fix_set(tr, name, run.vcode, first, last, PC), s, Match())
        runs[name] = run
    order = {v: [tid for _, tid in lst] for v, lst in tr.run_order().items()}
    ctx = DistContext(tr, runs, order, PC, Distance(), lambda s: STOP_XY.get(s, (np.nan, np.nan)))
    return runs, ctx


def test_on_trip_previous_trip_trip_finished():
    runs, ctx = _build({"R": [50, 150, 250]})
    res = dist_for_run(runs["R"], ctx)
    # t=50: bus at 500 m on L. Remaining = (1000 - 500) on L + (0 - 0) on R.
    assert res[0][1] == "previous_trip" and res[0][0] == pytest.approx(-500) and res[0][2] is False
    # t=150: bus at 1500 m = 500 m along R, at stop 2.
    assert res[1][1] == "on_trip" and res[1][0] == pytest.approx(0)
    # t=250: bus already on the later run M.
    assert res[2] == (None, "trip_finished", False)


def test_previous_trip_adds_deadhead_gap_and_flags_approx():
    runs, ctx = _build({"R2": [50, np.nan, np.nan]})
    v, status, approx = dist_for_run(runs["R2"], ctx)[0]
    assert status == "previous_trip"
    assert v == pytest.approx(-(500 + 0 + 500))  # rest of L2 + R2 up to stop + 500 m deadhead
    assert approx is True


def test_no_fixes_off_route_no_vehicle():
    runs, ctx = _build({"R": [1000, np.nan, 150], "Q": [50, 50, 50]})
    res = dist_for_run(runs["R"], ctx)
    assert res[0] == (None, "no_fixes", False)  # beyond the track
    assert res[1] == (None, "no_fixes", False)  # no scheduled time
    assert all(r == (None, "off_route", False) for r in dist_for_run(runs["Q"], ctx))
    runs["Q"].vehicle_id, runs["Q"].vcode = "", -1
    assert all(r == (None, "no_vehicle", False) for r in dist_for_run(runs["Q"], ctx))


def test_gap_over_max_gap_is_no_fixes():
    runs, ctx = _build({"R": [150, np.nan, np.nan]})
    tight = DistContext(ctx.tracks, ctx.runs, ctx.order, Passage(max_gap_s=10), ctx.dc, ctx.stop_xy)
    assert dist_for_run(runs["R"], tight)[0] == (None, "no_fixes", False)


def test_between_trips_estimate_during_layover_and_detour_stays_off_route():
    # t=160: layover after L3 (fixes off both shapes); t=270: R3's fix at t=280 is off-route.
    runs, ctx = _build({"R3": [np.nan, 160, 270]})
    res = dist_for_run(runs["R3"], ctx)
    # Bus taken to be at the end of L3: rest of L3 (0) + R3 up to stop 2 (500 m).
    assert res[1][1] == "between_trips" and res[1][0] == pytest.approx(-500) and res[1][2] is False
    # Mid-trip (after R3's first kept fix): still off_route, no estimate.
    assert res[2] == (None, "off_route", False)


def test_off_route_without_an_earlier_run_gets_no_estimate():
    runs, ctx = _build({"Q": [50, 50, 50]})
    assert all(r[1] == "off_route" for r in dist_for_run(runs["Q"], ctx))
