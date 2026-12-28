"""Metric, null-model and betweenness checks on SYNTHETIC tables with answers worked out by hand."""
import numpy as np
import pandas as pd
import pytest

import tfm_betweenness
import tfm_metrics
import tfm_nullmodels as nm


def test_gini():
    assert nm.gini([5, 5, 5, 5]) == pytest.approx(0)
    assert nm.gini([0, 0, 0, 8]) == pytest.approx(0.75)
    assert nm.gini([0, 0]) == 0


def test_shuffle_stays_within_groups():
    groups = np.repeat([0, 1, 2], [50, 1, 30])
    perm = nm.shuffle_within(groups, np.random.default_rng(0))
    assert sorted(perm) == list(range(81))
    assert (groups[perm] == groups).all()
    assert (perm != np.arange(81)).any()


def synthetic_edges(excess, edges, sod=0):
    return pd.DataFrame({"route_id": "1", "direction_id": 0, "sod": sod, "edge": edges, "runtime_excess_s": excess})


def test_location_model_finds_the_concentrated_edge(monkeypatch):
    monkeypatch.setattr(nm, "N_SHUFFLES", 20)
    # 20 edges, 40 runs each. Edge 0 adds 19 s a run and the rest 1 s, so the top 5% (one edge)
    # holds exactly half the added delay. Shuffled, one edge should hold far less.
    edges = np.repeat(np.arange(20), 40)
    summary = {}
    per_edge = nm.model_location(synthetic_edges(np.where(edges == 0, 19, 1), edges),
                                 np.random.default_rng(0), summary)
    top = summary["B_location"]["top5pct_edges_share"]
    assert top["real"] == pytest.approx(0.5)
    assert top["null_mean"] < 0.2
    assert summary["B_location"]["eta2"]["real"] == pytest.approx(1)
    assert per_edge.z.idxmax() == 0


def test_timing_model_sees_delay_set_by_the_hour(monkeypatch):
    monkeypatch.setattr(nm, "N_SHUFFLES", 20)
    hour = np.tile(np.repeat([2, 12], 600), 2)  # 12 = 16:00 local, inside the rush window
    edges = np.repeat([0, 1], 1200)
    summary = {}
    nm.model_timing(synthetic_edges(np.where(hour == 12, 30, 10), edges, sod=hour * 3600),
                    np.random.default_rng(0), summary)
    a = summary["A_timing"]
    assert a["eta2"]["real"] == pytest.approx(1) and a["eta2"]["null_mean"] < 0.1
    assert a["profile_amplitude_s"]["real"] == pytest.approx(20)
    assert a["rush_share_of_added_delay"]["real"] == pytest.approx(0.75)


def test_delay_spread_counts_stops_until_half_is_recovered(tmp_path, monkeypatch):
    monkeypatch.setattr(tfm_metrics, "OUT", tmp_path)
    # Trip R gains 200 s on its first hop, still has 150 s two stops later, then drops to 50 s.
    # Trip P gains 200 s and never recovers.
    rows = [("R", 1, 0, 200), ("R", 2, 200, 180), ("R", 3, 180, 150), ("R", 4, 150, 50),
            ("P", 1, 0, 200), ("P", 2, 200, 200)]
    e = pd.DataFrame(rows, columns=["trip_id", "from_seq", "delay_from_s", "delay_to_s"])
    e["to_seq"] = e.from_seq + 1
    e["from_stop_id"], e["to_stop_id"] = e.from_seq, e.to_seq
    e["runtime_excess_s"] = e.delay_to_s - e.delay_from_s
    e["service_date"], e["route_id"], e["sod"] = "2026-10-30", "1", 0
    summary = {}
    out = tfm_metrics.spread(e, pd.DataFrame({"stop_name": []}), summary)
    assert summary["spread"]["origin_events"] == 2
    assert summary["spread"]["mean_spread_stops"] == pytest.approx(1.5)  # 2 stops for R, 1 for P
    assert summary["spread"]["share_persist_to_trip_end"] == pytest.approx(0.5)
    assert out.mean_share_retained_at_end.tolist() == pytest.approx([(50 / 200 + 1) / 2])


def test_window_graph_and_betweenness():
    def runs(a, b, sched, obs, n=5, sod=8 * 3600):
        return [{"service_date": "2026-10-30", "from_stop_id": a, "to_stop_id": b, "sod": sod, "obs_runtime_s": obs,
                 "sched_runtime_s": sched, "runtime_excess_s": obs - sched}] * n

    # A->D by B is quicker on paper; delay makes the way by C quicker in practice.
    e = pd.DataFrame(runs("A", "B", 60, 300) + runs("B", "D", 60, 60) + runs("A", "C", 90, 90)
                     + runs("C", "D", 90, 90) + runs("A", "D", 1, 1, n=4) + runs("A", "D", 1, 1, sod=0))
    g = tfm_betweenness.window_graph(e, "11:00", "13:00", None)
    assert len(g) == 4  # A->D ran too rarely inside the window
    obs, _ = tfm_betweenness.betweenness(g, "obs")
    sched, _ = tfm_betweenness.betweenness(g, "sched")
    assert obs["C"] > 0 and obs["B"] == 0
    assert sched["B"] > 0 and sched["C"] == 0
