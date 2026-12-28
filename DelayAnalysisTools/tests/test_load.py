"""SYNTHETIC parsed days: made-up rows that each hit one cleaning rule."""
import importlib
from pathlib import Path

import pandas as pd
import pytest

import tfm_load

DAY, DST_DAY = "2026-10-30", "2026-10-31"


def ts(local):
    return int(pd.Timestamp(local, tz="America/Halifax").timestamp())


def edge(day, trip, passed, **kw):
    return {"service_date": day, "trip_id": trip, "route_id": "1", "direction_id": 0, "from_stop_id": 10,
            "from_seq": 1, "to_stop_id": 11, "to_seq": 2, "pass_from_utc": ts(passed), "sched_runtime_s": 60,
            "obs_runtime_s": 90, "runtime_excess_s": 30, "delay_from_s": 0, "delay_to_s": 30,
            "skipped_between": 0, "sched_source": "published", "detour": "", **kw}


def passage(day, trip, sched, **kw):
    return {"service_date": day, "trip_id": trip, "route_id": "1", "stop_sequence": 1, "stop_id": 10,
            "skipped": False, "sched_utc": ts(sched), "pass_utc": ts(sched) + 30, "pass_source": "gps",
            "delay_s": 30, "sched_source": "published", **kw}


def write_day(root, day, edges, passages):
    d = root / day
    d.mkdir(parents=True)
    pd.DataFrame(edges).to_csv(d / "edges_traversals.csv", index=False)
    pd.DataFrame(passages).to_csv(d / "stop_passages.csv", index=False)
    pd.DataFrame({"stop_id": [10, 11], "stop_name": ["Synthetic A", "Synthetic B"],
                  "stop_lat": [44.6, 44.7], "stop_lon": [-63.6, -63.5]}).to_csv(d / "nodes_stops.csv", index=False)


@pytest.fixture
def parsed(tmp_path, monkeypatch):
    noon = f"{DAY} 12:00"
    write_day(tmp_path / "parsed", DAY, [
        edge(DAY, "keep", noon),
        edge(DAY, "skips_a_stop", noon, skipped_between=1),
        edge(DAY, "no_runtime", noon, obs_runtime_s=0),
        edge(DAY, "extra_bus", noon, sched_source="feed"),
        edge(DAY, "detour", noon, detour="off_shape"),
        edge(DAY, "too_extreme", noon, runtime_excess_s=1801),
        edge(DAY, "after_midnight", "2026-10-31 01:30"),
    ], [
        passage(DAY, "keep", noon),
        passage(DAY, "skipped", noon, skipped=True),
        passage(DAY, "no_pass", noon, pass_source="none", delay_s=None),
        passage(DAY, "extra_bus", noon, sched_source="feed"),
        passage(DAY, "too_late", noon, delay_s=3601),
    ])
    write_day(tmp_path / "parsed", DST_DAY, [
        edge(DST_DAY, "before_cut", "2026-11-01 00:59"),
        edge(DST_DAY, "after_cut", "2026-11-01 02:30"),
    ], [
        passage(DST_DAY, "before_cut", "2026-11-01 00:59"),
        passage(DST_DAY, "after_cut", "2026-11-01 02:30"),
    ])
    monkeypatch.setattr(tfm_load, "PARSED", tmp_path / "parsed")
    monkeypatch.setattr(tfm_load, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(tfm_load, "DAYS", [DAY, DST_DAY])


def test_cleaning_rules_and_dst_cut(parsed):
    edges, nodes, stops, log = tfm_load.load()
    # Only the DST service day loses its tail after 01:00; the same clock time on another day stays.
    assert edges.trip_id.tolist() == ["keep", "after_midnight", "before_cut"]
    assert nodes.trip_id.tolist() == ["keep", "before_cut"]
    assert edges.sod.tolist() == [8 * 3600, 21 * 3600 + 1800, 20 * 3600 + 59 * 60]  # seconds since 04:00
    assert log.edge_rows.tolist() == [7, 2] and log.edge_kept.tolist() == [2, 1]
    assert stops.stop_name[10] == "Synthetic A"


def test_second_load_uses_the_cache(parsed, monkeypatch):
    first = tfm_load.load()[0]
    monkeypatch.setattr(tfm_load, "PARSED", Path("does-not-exist"))
    pd.testing.assert_frame_equal(tfm_load.load()[0], first)
    with pytest.raises(FileNotFoundError):
        tfm_load.load(force=True)


def test_parsed_root_comes_from_the_environment(tmp_path, monkeypatch):
    with monkeypatch.context() as m:
        m.setenv("PARSED_ROOT", str(tmp_path))
        assert importlib.reload(tfm_load).PARSED == tmp_path
        m.delenv("PARSED_ROOT")
        repo = Path(tfm_load.__file__).resolve().parents[1]
        assert importlib.reload(tfm_load).PARSED == repo / "Data" / "parsed"
    importlib.reload(tfm_load)
