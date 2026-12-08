from datetime import date

import pandas as pd
import pytest

from conftest import build, trip, utc, write_day
from transitnet.build import read_day
from transitnet.schema import DayError

T0 = utc(2026, 10, 20, 12)


def test_four_stop_trip_gives_three_events(tmp_path):
    edges = trip("T1", ["A", "B", "C", "D"], T0, delays=[0, 30, 10, 70])
    ev, _ = build(write_day(tmp_path / "2026-10-20", edges))
    assert len(ev) == 3
    assert ev["event_id"].tolist() == ["2026-10-20:T1:1", "2026-10-20:T1:2", "2026-10-20:T1:3"]
    assert ev["weight"].tolist() == [30.0, -20.0, 60.0]
    assert (ev["src"] + ev["dst"]).tolist() == ["AB", "BC", "CD"]
    assert ev["weight"].sum() == 70  # cumulative weight = change in delay over the trip
    assert ev["day_type"].iloc[0] == "weekday"


def test_ids_stay_strings(tmp_path):
    edges = (trip("4651058_1", ["0123", "0456"], T0, route="330B")
             + trip("0042", ["0456", "0789"], T0 + 600, route="ecs"))
    ev, _ = build(write_day(tmp_path / "2026-10-20", edges))
    assert ev["trip_id"].tolist() == ["4651058_1", "0042"]
    assert ev["route_id"].tolist() == ["330B", "ecs"]
    assert ev["src"].tolist() == ["0123", "0456"]
    assert ev["event_id"].iloc[1] == "2026-10-20:0042:1"
    assert ev["flag_unknown_stop"].sum() == 0  # "0123" in edges matches "0123" in stops


def test_weight_identity_and_mismatch_flag(tmp_path):
    edges = trip("T1", ["A", "B", "C"], T0, delays=[0, 15, 45])
    edges[1]["delay_delta_s"] = "99"  # crafted: no longer duration - sched_duration
    ev, _ = build(write_day(tmp_path / "2026-10-20", edges))
    ok = ev[ev["from_seq"] == 1].iloc[0]
    assert ok["weight"] == ok["duration_s"] - ok["sched_duration_s"]
    assert ev["flag_weight_mismatch"].tolist() == [False, True]


def test_flags(tmp_path):
    edges = trip("T1", ["A", "B", "C", "D", "E"], T0, delays=[0, 0, 2000, 2000, 2000])
    edges[0]["skipped_between"] = "2"
    edges[1]["sched_source"] = "feed"
    edges[2]["obs_runtime_s"] = "0"
    edges[2]["delay_delta_s"] = "-60"
    edges[3]["to_stop_id"] = "D"  # D -> D
    ev, _ = build(write_day(tmp_path / "2026-10-20", edges, stops=None))
    by = ev.set_index("from_seq")
    assert by["flag_bridges_skipped"].tolist() == [True, False, False, False]
    assert by["flag_feed_schedule"].tolist() == [False, True, False, False]
    assert by["flag_extreme_weight"].tolist() == [False, True, False, False]
    assert by["flag_nonpositive_duration"].tolist() == [False, False, True, False]
    assert by["flag_self_loop"].tolist() == [False, False, False, True]


def test_unknown_stop_and_missing_numbers(tmp_path):
    from conftest import stop_rows
    edges = trip("T1", ["A", "B", "X"], T0)
    edges[0]["delay_delta_s"] = ""
    ev, _ = build(write_day(tmp_path / "2026-10-20", edges, stops=stop_rows(["A", "B"])))
    assert ev["flag_unknown_stop"].tolist() == [False, True]
    assert pd.isna(ev["weight"].iloc[0])  # missing stays NaN, never 0
    assert not ev["flag_weight_mismatch"].iloc[0]


def test_optional_columns_map_and_default_to_null(tmp_path):
    edges = trip("T1", ["A", "B", "C"], T0)
    edges[0]["trip_modified"], edges[0]["detour"] = "true", "off_shape"
    ev, _ = build(write_day(tmp_path / "2026-10-20", edges))
    assert ev["trip_modified"].tolist() == [True, False]
    assert ev["off_shape"].tolist() == [True, False]

    ev, _ = build(write_day(tmp_path / "x" / "2026-10-20", edges, optional=False))
    assert ev["trip_modified"].isna().all() and ev["off_shape"].isna().all()


def test_dst_change_hour_local(tmp_path):
    # 2026-11-01: 02:00 ADT (05:00 UTC) falls back to 01:00 AST.
    rows = []
    for i, t in enumerate([utc(2026, 11, 1, 4, 30), utc(2026, 11, 1, 5, 30), utc(2026, 11, 1, 6, 30)]):
        rows += trip(f"T{i}", ["A", "B"], t, day="2026-11-01")
    ev, _ = build(write_day(tmp_path / "2026-11-01", rows))
    assert ev["hour_local"].tolist() == [1, 1, 2]
    assert ev["minute_of_day_local"].tolist() == [90, 90, 150]
    assert ev["day_type"].iloc[0] == "sunday"


def test_holiday_day_type(tmp_path):
    ev, _ = build(write_day(tmp_path / "2026-11-11", trip("T1", ["A", "B"], utc(2026, 11, 11, 12), day="2026-11-11")))
    assert ev["day_type"].iloc[0] == "holiday"


def test_missing_required_column_names_file_and_column(tmp_path):
    folder = write_day(tmp_path / "2026-10-20", trip("T1", ["A", "B"], T0), drop=("delay_delta_s",))
    with pytest.raises(DayError, match=r"edges_traversals\.csv.*delay_delta_s"):
        read_day(folder)


def test_sorted_by_t_start_src_trip(tmp_path):
    edges = trip("T2", ["B", "C"], T0) + trip("T1", ["B", "C"], T0) + trip("T0", ["A", "C"], T0 - 60)
    ev, _ = build(write_day(tmp_path / "2026-10-20", edges))
    assert ev["trip_id"].tolist() == ["T0", "T1", "T2"]
