from conftest import alert, build, trip, utc, write_day

T0 = utc(2026, 10, 20, 12)  # trips below run T0 .. T0+180


def _flags(tmp_path, alerts, edges=None):
    edges = edges or (trip("T1", ["A", "B", "C", "D"], T0, route="1")
                      + trip("T2", ["X", "B", "Y"], T0, route="2"))
    ev, stats = build(write_day(tmp_path / "2026-10-20", edges, alerts=alerts))
    ev = ev.set_index("event_id")
    return ev["alert_any"].to_dict(), ev["alert_detour"].to_dict(), stats


def _hits(d):
    return sorted(k.removeprefix("2026-10-20:") for k, v in d.items() if v)


def test_route_wide(tmp_path):
    a, _, _ = _flags(tmp_path, [alert(route="1", first=T0 - 100, last=T0 + 1000)])
    assert _hits(a) == ["T1:1", "T1:2", "T1:3"]


def test_stop_specific_matches_src_or_dst(tmp_path):
    a, _, _ = _flags(tmp_path, [alert(stop="B", first=T0 - 100, last=T0 + 1000)])
    assert _hits(a) == ["T1:1", "T1:2", "T2:1", "T2:2"]


def test_trip_specific(tmp_path):
    a, _, _ = _flags(tmp_path, [alert(route="2", stop="Y", trip_id="T2", first=T0 - 100, last=T0 + 1000)])
    assert _hits(a) == ["T2:2"]


def test_non_overlapping_time(tmp_path):
    a, _, _ = _flags(tmp_path, [alert(route="1", first=T0 + 5000, last=T0 + 6000)])
    assert _hits(a) == []


def test_detour_effect(tmp_path):
    a, d, _ = _flags(tmp_path, [
        alert("1", route="1", first=T0 - 100, last=T0 + 1000, effect="DETOUR"),
        alert("2", route="2", first=T0 - 100, last=T0 + 1000),
    ])
    assert _hits(a) == ["T1:1", "T1:2", "T1:3", "T2:1", "T2:2"]
    assert _hits(d) == ["T1:1", "T1:2", "T1:3"]


def test_open_ended_active_uses_seen_window(tmp_path):
    # Active since months ago until the year-3000 sentinel, but only in the feed T0+70..T0+90.
    a, _, _ = _flags(tmp_path, [alert(route="1", first=T0 + 70, last=T0 + 90,
                                      start=T0 - 90 * 86400, end=32503694400)])
    assert _hits(a) == ["T1:2"]


def test_active_window_also_limits(tmp_path):
    # Seen all day, but only active T0+130..T0+150.
    a, _, _ = _flags(tmp_path, [alert(route="1", first=T0 - 9999, last=T0 + 9999,
                                      start=T0 + 130, end=T0 + 150)])
    assert _hits(a) == ["T1:3"]


def test_route_and_stop_does_not_hit_other_route_at_that_stop(tmp_path):
    a, _, _ = _flags(tmp_path, [alert(route="2", stop="B", first=T0 - 100, last=T0 + 1000)])
    assert _hits(a) == ["T2:1", "T2:2"]


def test_untargeted_rows_match_nothing_and_are_counted(tmp_path):
    a, _, stats = _flags(tmp_path, [alert(first=T0 - 100, last=T0 + 1000)])
    assert _hits(a) == []
    assert stats["untargeted_rows"] == 1
