from datetime import date

import pytest

from conftest import stop_rows, trip, utc, write_day
from transitnet.cli import main
from transitnet.load import by_trip, load_events, load_nodes, to_multidigraph


@pytest.fixture
def network(roots):
    parsed, network, cfg = roots
    # Two trips over the same A->B pair (parallel edges), on a weekday and a Saturday.
    t0 = utc(2026, 10, 21, 12)
    edges = (trip("T1", ["A", "B", "C"], t0, day="2026-10-21", route="1", delays=[0, 20, 50])
             + trip("T2", ["A", "B"], t0 + 300, day="2026-10-21", route="2"))
    edges[0]["quality"] = "mixed"
    write_day(parsed / "2026-10-21", edges, stops=stop_rows(["A", "B"]))  # C unknown -> placeholder
    write_day(parsed / "2026-10-24", trip("T3", ["A", "B"], utc(2026, 10, 24, 12), day="2026-10-24"))
    assert main(["compile", "--config", str(cfg)]) == 0
    return network


def test_load_everything_and_filters(network):
    ev = load_events(network)
    assert len(ev) == 4
    assert ev["service_date"].tolist().count(date(2026, 10, 21)) == 3
    assert ev.columns[ev.columns.get_loc("sched_to_utc") + 1] == "service_date"
    assert len(load_events(network, dates=["2026-10-24"])) == 1
    assert len(load_events(network, start="2026-10-22")) == 1
    assert len(load_events(network, end=date(2026, 10, 21))) == 3
    assert len(load_events(network, day_types=["saturday"])) == 1
    assert len(load_events(network, routes=["2"])) == 1
    assert len(load_events(network, quality=["mixed"])) == 1
    assert len(load_events(network, drop_flags=("flag_unknown_stop",))) == 3
    assert list(load_events(network, columns=["event_id", "weight"]).columns) == ["event_id", "weight"]


def test_nodes_union_and_placeholder(network):
    nodes = load_nodes(network).set_index("stop_id")
    assert list(nodes.index) == ["A", "B", "C"]
    assert nodes.loc["C", "placeholder"] and nodes["lat"].isna()["C"]
    assert not nodes.loc["A", "placeholder"]


def test_multidigraph_keeps_parallel_edges(network):
    ev = load_events(network, dates=["2026-10-21"])
    g = to_multidigraph(ev, load_nodes(network))
    assert g.number_of_edges("A", "B") == 2
    assert set(g["A"]["B"]) == {"2026-10-21:T1:1", "2026-10-21:T2:1"}
    e = g["A"]["B"]["2026-10-21:T1:1"]
    assert e["weight"] == 20 and e["route_id"] == "1" and "alert_any" in e
    assert g.nodes["A"]["stop_name"] == "Stop A"
    assert g.number_of_nodes() == 3


def test_by_trip_cumulative_weight(network):
    ev = load_events(network)
    for (_, trip_id), g in by_trip(ev):
        assert g["from_seq"].is_monotonic_increasing
        assert g["weight"].sum() == pytest.approx(g["delay_to_s"].iloc[-1] - g["delay_from_s"].iloc[0])


def test_moved_and_versions(roots):
    from transitnet.nodes import build_nodes
    parsed, network, cfg = roots
    old, new = "2026_08_August_20260806", "2026_11_November_20261101"
    write_day(parsed / "2026-10-21", trip("T1", ["A", "B"], utc(2026, 10, 21, 12), day="2026-10-21"),
              stops=stop_rows(["A", "B"], version=old))
    moved = stop_rows(["A", "B"], version=new)
    moved[0]["stop_lat"] = str(float(moved[0]["stop_lat"]) + 0.001)  # ~111 m
    moved[1]["stop_lon"] = str(float(moved[1]["stop_lon"]) + 0.00005)  # ~4 m
    write_day(parsed / "2026-10-22", trip("T1", ["A", "B"], utc(2026, 10, 22, 12), day="2026-10-22"),
              stops=moved)
    assert main(["compile", "--config", str(cfg)]) == 0
    n = build_nodes(network).set_index("stop_id")
    assert n.loc["A", "schedule_version"] == new and n.loc["A", "n_versions"] == 2
    assert n.loc["A", "moved"] and not n.loc["B", "moved"]
