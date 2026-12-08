"""End-to-end on a tiny synthetic archive, plus --pending, health pings, check and combine."""

import csv
import json
from datetime import date, datetime

import pytest
from google.transit import gtfs_realtime_pb2 as gtfs

from conftest import TD, feed, static_zip, tu, vp, write_pb, xy_to_latlon
from parser import cli
from parser.io import TZ, noon_minus_12h
from parser.outputs import ALERT_COLS, EDGE_COLS, NODE_COLS, PASSAGE_COLS

D = date(2026, 10, 16)  # a Friday
SD = "20261016"
STOP_X = [0, 500, 1000, 1500, 2000]
T0 = noon_minus_12h(D) + 8 * 3600  # 08:00 local


def _static(archive):
    stops = []
    for i, x in enumerate(STOP_X):
        lat, lon = xy_to_latlon(x, 0)
        stops.append({"stop_id": f"S{i + 1}", "stop_code": f"{i + 1}", "stop_name": f"Stop {i + 1}",
                      "stop_lat": f"{lat:.7f}", "stop_lon": f"{lon:.7f}"})
    shapes = []
    for i, x in enumerate(range(-100, 2101, 100)):
        lat, lon = xy_to_latlon(x, 0)
        shapes.append({"shape_id": "SH", "shape_pt_lat": f"{lat:.7f}", "shape_pt_lon": f"{lon:.7f}",
                       "shape_pt_sequence": i + 1})
    st = []
    for tid, base in (("T1", 0), ("T2", 3600)):
        for i in range(5):
            secs = 8 * 3600 + base + 60 * i
            hms = f"{secs // 3600:2d}:{secs // 60 % 60:02d}:00"  # leading space, as in the real feed
            st.append({"trip_id": tid, "arrival_time": hms, "departure_time": hms, "stop_id": f"S{i + 1}",
                       "stop_sequence": i + 1})
    static_zip(
        archive / "static" / "2026-10-01_google_transit.zip", feed_start="20261001", feed_end="20261130",
        version="TEST_V1", stops=stops, shapes=shapes, stop_times=st,
        trips=[{"route_id": "7", "service_id": "WK", "trip_id": "T1", "direction_id": 0, "shape_id": "SH"},
               {"route_id": "7", "service_id": "WK", "trip_id": "T2", "direction_id": 0, "shape_id": "SH"}],
        calendar=[{"service_id": "WK", "monday": 1, "tuesday": 1, "wednesday": 1, "thursday": 1, "friday": 1,
                   "saturday": 0, "sunday": 0, "start_date": "20261001", "end_date": "20261130"}],
    )


def _bus_x(t, start):
    """Parked at the first stop until start+60, then 10 m/s to the last stop."""
    return min(max(0.0, 10.0 * (t - (start + 60))), 2000.0)


def _archive(tmp_path):
    archive = tmp_path / "archive"
    _static(archive)
    day = archive / D.isoformat()
    runs = [("T1", "V1", T0, ""), ("T1_1", "V2", T0 + 1800, "T1")]  # regular run + extra bus
    for t in range(T0 - 120, T0 + 1800 + 420, 15):
        ents = []
        for tid, veh, start, _ in runs:
            if start - 120 <= t <= start + 400:
                ts = t - 5  # bus report time lags the fetch
                lat, lon = xy_to_latlon(_bus_x(ts, start), 3.0)
                ents.append(vp(veh, tid, SD, ts, lat, lon))
        write_pb(day / "vehicles" / f"vehicles_{t}.pb.gz", feed(t, ents))
    for t in range(T0 - 90, T0 + 1800 + 420, 45):
        ents = []
        for tid, veh, start, base in runs:
            if not start - 90 <= t <= start + 330:
                continue
            stops = []
            for i, sx in enumerate(STOP_X):
                pass_t = start + 60 + sx / 10.0
                if _bus_x(t, start) >= sx and not (i == 0 and t < start + 60):
                    continue  # passed stops drop off the front
                stops.append((i + 1, f"S{i + 1}", int(pass_t + 10), start + 60 * i))
            if stops:
                rel = TD.ADDED if base else TD.SCHEDULED
                ents.append(tu(tid, SD, stops, vehicle=veh, rel=rel, props_trip_id=base or tid,
                               entity_id=tid))
                if base:
                    ents.append(tu(tid, SD, stops, vehicle=veh, rel=TD.DUPLICATED, props_trip_id=base,
                                   entity_id=tid))
        ents.append(tu("T2", SD, [(i + 1, f"S{i + 1}", None, None, True) for i in range(5)], rel=TD.CANCELED))
        write_pb(day / "tripupdates" / f"tripupdates_{t}.pb.gz", feed(t, ents))
    a = gtfs.FeedEntity()
    a.id = "A1"
    a.alert.cause = gtfs.Alert.CONSTRUCTION
    a.alert.effect = gtfs.Alert.DETOUR
    a.alert.active_period.add(start=T0 - 3600)
    for r in ("7", "8"):
        a.alert.informed_entity.add(route_id=r, stop_id="S2")
    a.alert.header_text.translation.add(text="Arrêt fermé", language="fr")
    a.alert.header_text.translation.add(text="Stop closed", language="en")
    for t in (T0 - 90, T0, T0 + 90):
        write_pb(day / "alerts" / f"alerts_{t}.pb.gz", feed(t, [a]))
    return archive


def _rows(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def test_end_to_end_day(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "DEFAULT_CONFIG_PATH", str(tmp_path / "absent.toml"))
    archive = _archive(tmp_path)
    assert cli.main(["run", "--date", D.isoformat(), "--archive", str(archive)]) == 0
    out = archive / "parsed" / D.isoformat()
    for name, cols in (("nodes_stops.csv", NODE_COLS), ("stop_passages.csv", PASSAGE_COLS),
                       ("edges_traversals.csv", EDGE_COLS), ("alerts.csv", ALERT_COLS)):
        text = (out / name).read_text(encoding="utf-8")
        assert text.splitlines()[0] == ",".join(cols)
        assert "nan" not in text.lower().replace("nanaimo", "")
    rep = json.loads((out / "parse_report.json").read_text())
    assert rep["schedule_version"] == "TEST_V1"
    assert rep["runs"]["cancelled_ids"] == ["T2"]
    assert rep["runs"]["added_ids"] == ["T1_1"]
    assert any("2026-10-17" in w for w in rep["warnings"])
    assert rep["config"]["monitor"]["healthcheck_url"] == ""

    rows = _rows(out / "stop_passages.csv")
    t1 = [r for r in rows if r["trip_id"] == "T1"]
    assert [r["pass_source"] for r in t1] == ["gps_origin", "gps", "gps", "gps", "gps_terminal"]
    assert all(r["sched_source"] == "published" for r in t1)
    # Stop 2 (500 m): the bus passes it 110 s after 08:00; scheduled 08:01.
    assert int(t1[1]["pass_utc"]) == pytest.approx(T0 + 110, abs=2)
    assert int(t1[1]["delay_s"]) == pytest.approx(50, abs=2)
    assert int(t1[1]["tu_final_utc"]) == pytest.approx(T0 + 120, abs=1)
    assert t1[0]["tu_final_utc"] == "" and t1[0]["skipped"] == "false"
    assert {r["dist_status"] for r in t1} <= {"on_trip", "no_fixes"}
    assert all(r["detour"] == "" and r["trip_modified"] == "false" for r in t1)
    assert rep["detours"]["runs_off_shape"] == 0 and rep["detours"]["stops_off_shape"] == 0
    extra = [r for r in rows if r["trip_id"] == "T1_1"]
    assert extra and all(r["sched_source"] == "feed" for r in extra)
    assert all(r["vehicle_id"] == "V2" for r in extra)
    assert not [r for r in rows if r["trip_id"] == "T2"]

    edges = _rows(out / "edges_traversals.csv")
    e1 = [e for e in edges if e["trip_id"] == "T1"]
    assert [(e["from_seq"], e["to_seq"]) for e in e1] == [("1", "2"), ("2", "3"), ("3", "4"), ("4", "5")]
    assert all(e["quality"] == "gps" for e in e1)
    assert int(e1[1]["obs_runtime_s"]) == pytest.approx(50, abs=2)
    assert int(e1[1]["sched_runtime_s"]) == 60

    alerts = _rows(out / "alerts.csv")
    assert [(a["route_id"], a["stop_id"]) for a in alerts] == [("7", "S2"), ("8", "S2")]
    assert alerts[0]["cause"] == "CONSTRUCTION" and alerts[0]["effect"] == "DETOUR"
    assert alerts[0]["header_text"] == "Stop closed"
    assert int(alerts[0]["first_seen_utc"]) == T0 - 90 and int(alerts[0]["last_seen_utc"]) == T0 + 90
    assert alerts[0]["active_end_utc"] == ""

    nodes = _rows(out / "nodes_stops.csv")
    assert len(nodes) == 5 and nodes[0]["schedule_version"] == "TEST_V1"

    # A finished day is skipped without --force; check and combine work.
    mtime = (out / "parse_report.json").stat().st_mtime_ns
    assert cli.main(["run", "--date", D.isoformat(), "--archive", str(archive)]) == 0
    assert (out / "parse_report.json").stat().st_mtime_ns == mtime
    assert cli.main(["check", "--date", D.isoformat(), "--archive", str(archive)]) in (0, 1)
    assert cli.main(["combine", "--from", "2026-10-15", "--to", "2026-10-16", "--archive", str(archive)]) == 0
    comb = archive / "parsed" / "combined"
    assert len(_rows(comb / "stop_passages.csv")) == len(rows)
    assert len(_rows(comb / "nodes_stops.csv")) == 5


def test_pending_days_wait_for_0500_on_next_day(tmp_path):
    for d in ("2026-10-14", "2026-10-15", "2026-10-16", "2026-10-17"):
        (tmp_path / d).mkdir()
    (tmp_path / "parsed" / "2026-10-15").mkdir(parents=True)
    (tmp_path / "parsed" / "2026-10-15" / "parse_report.json").write_text("{}")
    (tmp_path / "static").mkdir()
    before = datetime(2026, 10, 17, 4, 59, tzinfo=TZ).timestamp()
    after = datetime(2026, 10, 17, 5, 0, tzinfo=TZ).timestamp()
    assert cli.pending_days(tmp_path, before) == [date(2026, 10, 14)]
    assert cli.pending_days(tmp_path, after) == [date(2026, 10, 14), date(2026, 10, 16)]


def test_run_pending_continues_after_a_failed_day_and_pings_fail(tmp_path, monkeypatch):
    archive = _archive(tmp_path)
    (archive / "2026-09-30").mkdir()  # no static dated <= it -> fails
    pings = []
    monkeypatch.setattr(cli, "ping", lambda url, suffix, body: pings.append((suffix, body)))
    monkeypatch.setattr(cli, "pending_days", lambda a, now=None: [date(2026, 9, 30), D])
    cfg = cli.load_config(None)
    assert cli.run_pending(archive, cfg) == 1
    assert (archive / "parsed" / D.isoformat() / "parse_report.json").is_file()
    assert pings[0][0] == "/fail"
    assert "2026-09-30 FAILED" in pings[0][1] and "2026-10-16 ok" in pings[0][1]


def test_notify_fail_only_for_kills(monkeypatch):
    pings = []
    monkeypatch.setattr(cli, "ping", lambda url, suffix, body: pings.append((suffix, body)))
    cfg = cli.load_config(None)
    for r in ("success", "exit-code", ""):
        cli.notify_fail(cfg, r)
    assert pings == []
    cli.notify_fail(cfg, "oom-kill")
    assert pings == [("/fail", "halifax-parser killed: SERVICE_RESULT=oom-kill")]
