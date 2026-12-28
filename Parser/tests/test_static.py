from datetime import date, datetime, timezone

import numpy as np
import pandas as pd
import pytest

from conftest import shape, static_zip
from parser.io import Projection
from parser.static import StaticError, StaticFeed, parse_hms, place_stops, sched_utc, secs_of, select_static


def test_out_and_back_gives_two_candidates_on_shared_road():
    # Out along y=0 and back along y=10: a point on the shared road sees both legs.
    s = shape((0, 0), (250, 0), (500, 0), (750, 0), (1000, 0),
              (1000, 10), (750, 10), (500, 10), (250, 10), (0, 10))
    along, off = s.candidates([500.0], [5.0], radius=150, k=4)
    got = sorted(a for a in along[0] if not np.isnan(a))
    assert len(got) == 2
    assert got[0] == pytest.approx(500, abs=1)
    assert got[1] == pytest.approx(1000 + 10 + 500, abs=1)
    assert np.nanmax(off[0]) == pytest.approx(5, abs=0.01)


def test_candidates_respect_radius_and_k():
    s = shape((0, 0), (1000, 0))
    along, off = s.candidates([500.0, 500.0], [100.0, 400.0], radius=150, k=2)
    assert along[0, 0] == pytest.approx(500)
    assert off[0, 0] == pytest.approx(100)
    assert np.isnan(along[0, 1])  # only one run of segments
    assert np.isnan(along[1]).all()  # out of radius


def test_stop_dp_on_loop_is_non_decreasing():
    # Square loop, start = end: the first and last stops sit on the same point.
    s = shape((0, 0), (1000, 0), (1000, 1000), (0, 1000), (0, 0))
    xs = [0, 1000, 0, 0]
    ys = [0, 500, 500, 0]
    d = place_stops(s, xs, ys, radius=100, k=4)
    assert np.all(np.diff(d) >= 0)
    assert d[0] == pytest.approx(0)
    assert d[1] == pytest.approx(1500)
    assert d[2] == pytest.approx(3500)
    assert d[3] == pytest.approx(4000)


def test_stop_without_candidates_is_unplaceable_and_does_not_constrain():
    s = shape((0, 0), (1000, 0))
    d = place_stops(s, [100, 500, 900], [0, 800, 0], radius=100, k=4)
    assert d[0] == pytest.approx(100)
    assert np.isnan(d[1])
    assert d[2] == pytest.approx(900)


def test_sched_utc_noon_minus_12h_on_dst_end_day():
    # DST ends 2026-11-01: local noon is AST (UTC-4), so 12:00:00 is 16:00Z.
    secs = secs_of("12:00:00")
    want = datetime(2026, 11, 1, 16, 0, tzinfo=timezone.utc).timestamp()
    assert sched_utc(date(2026, 11, 1), secs) == want
    # The day before is still ADT (UTC-3).
    assert sched_utc(date(2026, 10, 31), secs) == datetime(2026, 10, 31, 15, 0, tzinfo=timezone.utc).timestamp()


def test_sched_utc_after_clocks_go_back_uses_new_wall_clock():
    d = date(2026, 10, 31)  # clocks go back at 02:00 ADT (05:00Z) that night

    def z(h, m):
        return datetime(2026, 11, 1, h, m, tzinfo=timezone.utc).timestamp()

    # A trip starting at 25:00 or later runs by the new clock: 25:30 is the second 01:30 (AST).
    late = np.array([secs_of("25:30:00"), np.nan, secs_of("26:10:00")])
    got = sched_utc(d, late)
    assert got[0] == z(5, 30) and np.isnan(got[1]) and got[2] == z(6, 10)
    # A trip already under way at 01:00 keeps its elapsed times, with no hour-long jump.
    under_way = np.array([secs_of("24:50:00"), secs_of("25:20:00")], dtype=float)
    assert sched_utc(d, under_way).tolist() == [z(3, 50), z(4, 20)]
    # Ordinary nights are unchanged, and so is a trip with no times at all.
    assert sched_utc(date(2026, 10, 30), late)[0] == z(4, 30) - 86400
    assert np.isnan(sched_utc(d, np.array([np.nan]))).all()


def test_leading_space_and_hours_past_24_parse():
    assert secs_of(" 5:49:00") == 5 * 3600 + 49 * 60
    v = parse_hms(pd.Series([" 5:49:00", "26:01:30", "", "bad"]))
    assert v[0] == 20940
    assert v[1] == 26 * 3600 + 90
    assert np.isnan(v[2]) and np.isnan(v[3])


def _cal(service="S1", **days):
    row = {"service_id": service, "start_date": "20261001", "end_date": "20261130"}
    for d in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"):
        row[d] = days.get(d, 0)
    return row


def test_select_static_and_calendar(tmp_path):
    archive = tmp_path
    static_zip(archive / "static" / "2026-10-01_google_transit.zip", feed_start="20261001", feed_end="20261130",
               version="A", calendar=[_cal(friday=1)],
               trips=[{"route_id": "1", "service_id": "S1", "trip_id": "T1", "direction_id": 0, "shape_id": "SH"}],
               calendar_dates=[{"service_id": "S1", "date": "20261023", "exception_type": 2},
                               {"service_id": "S1", "date": "20261024", "exception_type": 1}])
    # A newer snapshot that does not cover the date must be passed over.
    static_zip(archive / "static" / "2026-10-10_google_transit.zip", feed_start="20261201", feed_end="20261231",
               version="B")
    path, fi = select_static(archive, date(2026, 10, 16))
    assert path.name == "2026-10-01_google_transit.zip" and fi["feed_version"] == "A"
    sf = StaticFeed(path, Projection(), 100, 4)
    assert sf.active_trips(date(2026, 10, 16)) == ["T1"]  # Friday
    assert sf.active_trips(date(2026, 10, 23)) == []  # Friday, removed
    assert sf.active_trips(date(2026, 10, 24)) == ["T1"]  # Saturday, added
    with pytest.raises(StaticError):
        select_static(archive, date(2026, 9, 30))
