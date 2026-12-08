from collections import Counter

from conftest import TD, feed, tu, vp
from parser.clean import clean_snapshot
from parser.io import Projection
from parser.passages import FeedState
from parser.tracks import TrackBuilder

D = "20261016"


def test_same_trip_on_two_dates_gives_two_runs():
    f = feed(1000, [
        tu("T1", "20261015", [(5, "A", 900, 900)], vehicle="V1", entity_id="e1"),
        tu("T1", "20261016", [(1, "X", 1100, 1100)], vehicle="V2", entity_id="e2"),
    ])
    st = Counter()
    r15 = clean_snapshot(f, "20261015", st)
    r16 = clean_snapshot(f, "20261016", st)
    assert list(r15["T1"].stops) == [5] and r15["T1"].vehicle_id == "V1"
    assert list(r16["T1"].stops) == [1] and r16["T1"].vehicle_id == "V2"


def test_same_trip_on_two_dates_tracks_are_separate():
    tb = TrackBuilder(D, Projection())
    st = Counter()
    tb.add(feed(1000, [vp("V1", "T1", "20261015", 990, 44.65, -63.6), vp("V2", "T1", D, 995, 44.66, -63.6)]), st)
    tr = tb.build(st)
    assert len(tr) == 1 and tr.veh_names == ["V2"]


def test_missing_start_date_falls_back_to_trip_properties():
    # Detour copies: empty trip.trip_id and trip.start_date.
    e = tu("", "", [(3, "B", 1200, 1150)], vehicle="V1", props_trip_id="T9", props_start_date=D, entity_id="T9")
    recs = clean_snapshot(feed(1000, [e]), D, Counter())
    assert set(recs) == {"T9"}
    assert recs["T9"].stops[3] == ("B", False, 1200, 1150)


def test_prefers_vehicle_copy_then_last_in_file_order():
    f = feed(1000, [
        tu("T1", D, [(1, "A", 100, 100)], vehicle="V1", entity_id="a"),
        tu("T1", D, [(1, "A", 999, 100)], entity_id="b"),  # no vehicle: timetable projection
        tu("", "", [(1, "A", 150, 100)], vehicle="V1", props_trip_id="T1", props_start_date=D, entity_id="c"),
    ])
    st = Counter()
    recs = clean_snapshot(f, D, st)
    assert recs["T1"].stops[1][2] == 150  # last copy with a vehicle
    assert st["tu_entities_deduped"] == 2


def test_extra_bus_pair_kept_once_and_keyless_added_copies_dropped():
    f = feed(1000, [
        tu("4651058_1", D, [(20, "S", 500, 490)], vehicle="V7", rel=TD.ADDED, props_trip_id="4651058"),
        tu("4651058_1", D, [(20, "S", 500, 490)], vehicle="V7", rel=TD.DUPLICATED, props_trip_id="4651058"),
        # Detour copy keyed only by the base trip: must not land on the base run.
        tu("", "", [(20, "S", 777, 490)], vehicle="V7", rel=TD.ADDED, props_trip_id="4651058",
           props_start_date=D, entity_id="4651058"),
    ])
    st = Counter()
    recs = clean_snapshot(f, D, st)
    assert set(recs) == {"4651058_1"}
    assert recs["4651058_1"].base_trip_id == "4651058"
    assert st["tu_entities_dropped_keyless_added"] == 1


def test_delay_field_is_never_read():
    e = tu("T1", D, [(1, "A", 1000, 900)], vehicle="V")
    e.trip_update.stop_time_update[0].arrival.delay = 12345
    rec = clean_snapshot(feed(1, [e]), D, Counter())["T1"]
    assert rec.stops[1] == ("A", False, 1000, 900)


def test_fallback_assigned_then_unassigned_then_drop_keeps_assigned_prediction():
    fs = FeedState()
    st = Counter()
    snaps = [
        feed(100, [tu("T1", D, [(2, "A", 1000, 990), (3, "B", 1100, 1090)], vehicle="V1")]),
        feed(145, [tu("T1", D, [(2, "A", 1500, 990), (3, "B", 1600, 1090)])]),  # unassigned copy only
        feed(190, [tu("T1", D, [(3, "B", 1650, 1090)], vehicle="V1")]),  # stop 2 dropped off the front
    ]
    for f in snaps:
        fs.update(f.header.timestamp, clean_snapshot(f, D, st))
    rf = fs.runs["T1"]
    assert rf.tu_final == {2: (1000, True)}
    assert rf.feed_sched[2] == 990
    assert rf.vehicle_id == "V1"


def test_stop_dropping_with_whole_trip_gives_no_fallback_and_later_drop_overwrites():
    fs = FeedState()
    st = Counter()
    for f in [
        feed(100, [tu("T1", D, [(2, "A", 1000, 990), (3, "B", 1100, 1090)], vehicle="V")]),
        feed(145, []),  # whole trip missing: nothing dropped
        feed(190, [tu("T1", D, [(2, "A", 1010, 990), (3, "B", 1110, 1090)], vehicle="V")]),
        feed(235, [tu("T1", D, [(3, "B", 1120, 1090)], vehicle="V")]),
        feed(280, [tu("T1", D, [(2, "A", 1300, 990), (3, "B", 1130, 1090)], vehicle="V")]),  # came back
        feed(325, [tu("T1", D, [(3, "B", 1140, 1090)], vehicle="V")]),
    ]:
        fs.update(f.header.timestamp, clean_snapshot(f, D, st))
    assert fs.runs["T1"].tu_final[2] == (1300, True)
    assert 3 not in fs.runs["T1"].tu_final


def test_cancelled_is_decided_by_last_record():
    fs = FeedState()
    for f in [
        feed(100, [tu("T1", D, [(1, "A", None, None, True)], rel=TD.CANCELED)]),
        feed(145, [tu("T1", D, [(1, "A", 1000, 1000)], vehicle="V")]),
    ]:
        fs.update(f.header.timestamp, clean_snapshot(f, D, Counter()))
    assert not fs.runs["T1"].cancelled
    fs.update(190, clean_snapshot(feed(190, [tu("T1", D, [], rel=TD.CANCELED)]), D, Counter()))
    assert fs.runs["T1"].cancelled


def test_trip_modified_flag_from_any_copy():
    plain = tu("T1", D, [(1, "A", 100, 100)], vehicle="V1", entity_id="a")
    detour = tu("", "", [(1, "A", 90, 100)], props_trip_id="T1", props_start_date=D, entity_id="b")
    detour.trip_update.trip.modified_trip.affected_trip_id = "T1"
    other = tu("T2", D, [(1, "A", 100, 100)], vehicle="V2", entity_id="c")
    vshape = tu("T3", D, [(1, "A", 100, 100)], vehicle="V3", entity_id="d")
    vshape.trip_update.trip_properties.shape_id = "v6723"
    recs = clean_snapshot(feed(1000, [plain, detour, other, vshape]), D, Counter())
    assert recs["T1"].stops[1][2] == 100  # the plain copy with a vehicle wins...
    assert recs["T1"].modified  # ...but the detour copy still marks the run
    assert not recs["T2"].modified
    assert recs["T3"].modified
    fs = FeedState()
    fs.update(1000, recs)
    fs.update(1045, clean_snapshot(feed(1045, [tu("T1", D, [(1, "A", 100, 100)], vehicle="V1")]), D, Counter()))
    assert fs.runs["T1"].modified  # sticky across snapshots
