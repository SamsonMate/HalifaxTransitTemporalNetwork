"""Temporal (time-window) betweenness.

For each time window, build the directed stop graph from the edges actually run in that window,
weight each edge by its mean OBSERVED travel time in the window, and compute exact weighted
betweenness. The same graph weighted by SCHEDULED travel time is the control: the difference
shows which stops gain or lose importance because of delay in that window.
"""
import json
import os
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import networkx as nx
import numpy as np
import pandas as pd
from tfm_load import load, DAY_START_H

OUT = Path(__file__).with_name("results")
MIN_TRAV = 5   # an edge must be run at least this many times in the window over the 31 days


def sod(hhmm):
    h, m = map(int, hhmm.split(":"))
    return ((h - DAY_START_H) * 3600 + m * 60) % 86400


# (label, start, end, day filter). Windows match the delay heatmaps; the last two are the
# highest-delay 2-hour windows found in tfm_metrics (average-day peak, and the 2026-11-05 event).
WINDOWS = [
    ("all_day", "04:00", "03:59", None),
    ("morning_rush_0717_0917", "07:17", "09:17", None),
    ("midday_1117_1317", "11:17", "13:17", None),
    ("school_out_1447_1617", "14:47", "16:17", None),
    ("afternoon_rush_1547_1817", "15:47", "18:17", None),
    ("evening_1917_2117", "19:17", "21:17", None),
    ("peak_delay_1615_1815", "16:15", "18:15", None),
    ("event_2026-11-05_1700_1900", "17:00", "19:00", "2026-11-05"),
]


def window_graph(e, start, end, day):
    a, b = sod(start), sod(end)
    w = e[(e.sod >= a) & (e.sod <= b)]
    if day:
        w = w[w.service_date == day]
    g = w.groupby(["from_stop_id", "to_stop_id"]).agg(
        n=("obs_runtime_s", "size"), obs=("obs_runtime_s", "mean"),
        sched=("sched_runtime_s", "mean"), excess=("runtime_excess_s", "mean"))
    min_n = 2 if day else MIN_TRAV
    return g[g.n >= min_n].reset_index()


def betweenness(edges, weight):
    G = nx.DiGraph()
    for r in edges.itertuples(index=False):
        G.add_edge(r.from_stop_id, r.to_stop_id, w=max(float(getattr(r, weight)), 1.0))
    return pd.Series(nx.betweenness_centrality(G, weight="w", normalized=True)), G


def run(args):
    label, edges = args
    bo, G = betweenness(edges, "obs")
    bs, _ = betweenness(edges, "sched")
    df = pd.DataFrame({f"{label}__obs": bo, f"{label}__sched": bs})
    info = {"window": label, "nodes": G.number_of_nodes(), "edges": G.number_of_edges(),
            "mean_edge_excess_s": float(np.average(edges.excess, weights=edges.n)),
            "largest_wcc": len(max(nx.weakly_connected_components(G), key=len))}
    return df, info


def main():
    e, n, stops, _ = load()
    e = e[["service_date", "from_stop_id", "to_stop_id", "sod", "obs_runtime_s", "sched_runtime_s", "runtime_excess_s"]]
    jobs = [(lab, window_graph(e, s0, s1, d)) for lab, s0, s1, d in WINDOWS]
    with ProcessPoolExecutor(max_workers=min(len(jobs), os.cpu_count() or 2)) as ex:
        results = list(ex.map(run, jobs))

    table = pd.concat([r[0] for r in results], axis=1).fillna(0.0)
    infos = [r[1] for r in results]
    labels = [w[0] for w in WINDOWS]
    for lab in labels:
        table[f"{lab}__delay_gain"] = table[f"{lab}__obs"] - table[f"{lab}__sched"]
        table[f"{lab}__rank"] = table[f"{lab}__obs"].rank(ascending=False, method="min").astype(int)
    table.index.name = "stop_id"
    table.insert(0, "stop_name", table.index.map(lambda s: stops.stop_name.get(s, str(s))))
    table = table.join(stops[["stop_lat", "stop_lon"]])
    table.sort_values("all_day__obs", ascending=False).round(6).to_csv(OUT / "temporal_betweenness.csv")

    summarize(table, infos, labels)


def summarize(table, infos, labels):
    summary = {"windows": infos, "top": {}}
    for lab in labels:
        top = table.nlargest(10, f"{lab}__obs")
        summary["top"][lab] = [
            {"stop": r["stop_name"], "betweenness": round(r[f"{lab}__obs"], 4),
             "all_day_rank": int(r["all_day__rank"]), "delay_gain": round(r[f"{lab}__delay_gain"], 4)}
            for _, r in top.iterrows()]
        gain = table.nlargest(5, f"{lab}__delay_gain")
        summary["top"][lab + "__biggest_delay_gain"] = [
            {"stop": r["stop_name"], "delay_gain": round(r[f"{lab}__delay_gain"], 4)} for _, r in gain.iterrows()]
    for lab in labels[1:]:
        common = table[(table.all_day__obs > 0) | (table[f"{lab}__obs"] > 0)]
        summary.setdefault("spearman_vs_all_day", {})[lab] = round(
            common[f"{lab}__obs"].corr(common.all_day__obs, method="spearman"), 3)
        summary.setdefault("spearman_obs_vs_sched", {})[lab] = round(
            common[f"{lab}__obs"].corr(common[f"{lab}__sched"], method="spearman"), 3)
    (OUT / "summary_betweenness.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=1)[:7000])


if __name__ == "__main__":
    main()
