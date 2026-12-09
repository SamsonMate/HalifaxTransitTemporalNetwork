"""Time frame metrics 1-4: delay averages, totals, bursts, and delay spread.

Writes CSVs to results/ and a JSON of headline numbers to results/summary_metrics.json.
"""
import json
from pathlib import Path
import numpy as np
import pandas as pd
from tfm_load import load, DAYS, DAY_START_H, DETOUR_ROUTES

OUT = Path(__file__).with_name("results")
OUT.mkdir(exist_ok=True)
N_DAYS = len(DAYS)
BIN_S = 15 * 60
MIN_OBS = N_DAYS            # need about one observation per day before ranking an edge/stop


def clock(sod):
    """Seconds since the 04:00 service-day start -> HH:MM local."""
    t = (int(sod) + DAY_START_H * 3600) % 86400
    return f"{t // 3600:02d}:{(t % 3600) // 60:02d}"


def group_mode_minutes(df, keys, col):
    """Mode of a delay column, rounded to whole minutes (seconds are too fine to have a useful mode)."""
    m = (df[col] / 60).round().astype(np.int16)
    c = df[keys].assign(_m=m).groupby(keys + ["_m"], observed=True).size().rename("cnt").reset_index()
    c = c.sort_values(keys + ["cnt"], ascending=[True] * len(keys) + [False]).drop_duplicates(keys)
    return c.set_index(keys)["_m"].rename(f"mode_min")


def describe(df, keys, col):
    g = df.groupby(keys, observed=True)[col]
    out = pd.DataFrame({
        "n": g.size(),
        "mean_s": g.mean(),
        "median_s": g.median(),
        "std_s": g.std(),
        "p90_s": g.quantile(0.9),
        "total_s": g.sum(),
        "total_late_s": df[col].clip(lower=0).groupby([df[k] for k in keys], observed=True).sum(),
    })
    out = out.join(group_mode_minutes(df, keys, col))
    out["n_per_day"] = out.n / N_DAYS
    out["total_per_avg_day_min"] = out.total_s / N_DAYS / 60
    out["late_per_avg_day_min"] = out.total_late_s / N_DAYS / 60
    return out


def detour_only(routes: pd.Series) -> pd.Series:
    """True when every route serving the edge/stop was on an all-day detour."""
    return routes.map(lambda r: set(r.split()) <= DETOUR_ROUTES)


def name(stops, sid):
    return stops.stop_name.get(sid, str(sid))


# ---------------------------------------------------------------- 1 + 2: averages and totals
def averages_and_totals(e, n, stops, summary):
    edge = describe(e, ["from_stop_id", "to_stop_id"], "runtime_excess_s")
    edge["mean_arrival_delay_s"] = e.groupby(["from_stop_id", "to_stop_id"]).delay_to_s.mean()
    edge["routes"] = e.groupby(["from_stop_id", "to_stop_id"]).route_id.agg(lambda r: " ".join(sorted(set(r))))
    edge["detour_routes_only"] = detour_only(edge.routes)
    edge = edge.reset_index()
    edge.insert(1, "from_name", edge.from_stop_id.map(lambda s: name(stops, s)))
    edge.insert(3, "to_name", edge.to_stop_id.map(lambda s: name(stops, s)))
    edge.round(2).to_csv(OUT / "edge_delay_stats.csv", index=False)

    node = describe(n, ["stop_id"], "delay_s")
    node["share_late_5min"] = (n.delay_s > 300).groupby(n.stop_id).mean()
    node["routes"] = n.groupby("stop_id").route_id.agg(lambda r: " ".join(sorted(set(r))))
    node["detour_routes_only"] = detour_only(node.routes)
    node = node.reset_index()
    node.insert(1, "stop_name", node.stop_id.map(lambda s: name(stops, s)))
    node = node.join(stops[["stop_lat", "stop_lon"]], on="stop_id")
    node.round(3).to_csv(OUT / "node_delay_stats.csv", index=False)

    em = (e.runtime_excess_s / 60).round()
    nm = (n.delay_s / 60).round()
    summary["network"] = {
        "edge_traversals": len(e), "stop_passages": len(n),
        "edges_observed": len(edge), "stops_observed": len(node),
        "edge_excess_mean_s": e.runtime_excess_s.mean(), "edge_excess_median_s": e.runtime_excess_s.median(),
        "edge_excess_mode_min": em.mode().iat[0],
        "node_delay_mean_s": n.delay_s.mean(), "node_delay_median_s": n.delay_s.median(),
        "node_delay_mode_min": nm.mode().iat[0],
        "node_share_late_5min": (n.delay_s > 300).mean(),
        "node_share_early_1min": (n.delay_s < -60).mean(),
        "edge_total_excess_per_avg_day_h": e.runtime_excess_s.sum() / N_DAYS / 3600,
        "edge_total_added_late_per_avg_day_h": e.runtime_excess_s.clip(lower=0).sum() / N_DAYS / 3600,
        "node_total_delay_per_avg_day_h": n.delay_s.sum() / N_DAYS / 3600,
        "node_total_late_per_avg_day_h": n.delay_s.clip(lower=0).sum() / N_DAYS / 3600,
    }
    return edge, node


# ---------------------------------------------------------------- 3: delay bursts
def bursts(n, stops, summary):
    n = n.assign(bin=(n.sod // BIN_S).astype(np.int16))

    # network level: average-day profile and its sharpest rises
    day_bin = n.groupby(["service_date", "bin"], observed=True).delay_s.agg(["mean", "size"]).reset_index()
    day_bin = day_bin[day_bin["size"] >= 30]
    prof = day_bin.groupby("bin")["mean"].agg(["mean", "median", "std", "size"]).rename(
        columns={"mean": "avg_day_mean_s", "median": "median_over_days_s", "std": "sd_over_days_s", "size": "days"})
    prof["rise_from_prev_s"] = prof.avg_day_mean_s.diff()
    prof.insert(0, "clock", [clock(b * BIN_S) for b in prof.index])
    prof.round(1).to_csv(OUT / "network_delay_profile_15min.csv")

    # network-wide unusual windows: a day's bin far above that bin's typical value
    med = day_bin.groupby("bin")["mean"].transform("median")
    mad = day_bin.groupby("bin")["mean"].transform(lambda x: (x - x.median()).abs().median()) * 1.4826
    day_bin["excess_s"] = day_bin["mean"] - med
    day_bin["z"] = day_bin.excess_s / mad.clip(lower=15)
    net_bursts = day_bin[(day_bin.z >= 3) & (day_bin.excess_s >= 60) & (day_bin["size"] >= 200)].copy()
    net_bursts["clock"] = net_bursts.bin.map(lambda b: clock(b * BIN_S))
    net_bursts.sort_values("excess_s", ascending=False).round(1).to_csv(OUT / "network_burst_windows.csv", index=False)

    # stop level: a stop's 15-min bin on one day far above its own typical value for that bin
    sb = n.groupby(["stop_id", "bin", "service_date"], observed=True).delay_s.agg(["mean", "size"]).reset_index()
    g = sb.groupby(["stop_id", "bin"])["mean"]
    sb["base"] = g.transform("median")
    sb["days"] = g.transform("size")
    sb["spread"] = (sb["mean"] - sb.base).abs().groupby([sb.stop_id, sb.bin]).transform("median") * 1.4826
    sb["excess_s"] = sb["mean"] - sb.base
    is_b = (sb.days >= 8) & (sb.excess_s >= 300) & (sb.excess_s >= 3 * sb.spread.clip(lower=60))
    b = sb[is_b].copy()
    b["clock"] = b.bin.map(lambda x: clock(x * BIN_S))
    b["stop_name"] = b.stop_id.map(lambda s: name(stops, s))
    b.sort_values("excess_s", ascending=False).round(1).to_csv(OUT / "stop_bursts.csv", index=False)

    eligible = sb[sb.days >= 8]
    per_stop = pd.DataFrame({
        "bursts": b.groupby("stop_id").size(),
        "stop_bins_observed": eligible.groupby("stop_id").size(),
        "mean_burst_excess_s": b.groupby("stop_id").excess_s.mean(),
    }).fillna({"bursts": 0})
    per_stop["burst_rate"] = per_stop.bursts / per_stop.stop_bins_observed
    per_stop["stop_name"] = per_stop.index.map(lambda s: name(stops, s))
    per_stop["routes"] = n.groupby("stop_id").route_id.agg(lambda r: " ".join(sorted(set(r)))).reindex(per_stop.index)
    per_stop["detour_routes_only"] = detour_only(per_stop.routes.fillna(""))
    per_stop = per_stop.join(stops[["stop_lat", "stop_lon"]])
    per_stop.sort_values("bursts", ascending=False).round(4).to_csv(OUT / "stop_burst_counts.csv")

    per_bin = pd.DataFrame({"bursts": b.groupby("bin").size(), "observed": eligible.groupby("bin").size()}).fillna(0)
    per_bin["burst_rate"] = per_bin.bursts / per_bin.observed
    per_bin.insert(0, "clock", [clock(x * BIN_S) for x in per_bin.index])
    per_bin.round(5).to_csv(OUT / "burst_rate_by_time.csv")

    # burst events: many stops bursting in the same day and window
    ev = b.groupby(["service_date", "bin"], observed=True).agg(
        stops_bursting=("stop_id", "size"), mean_excess_s=("excess_s", "mean")).reset_index()
    ev["clock"] = ev.bin.map(lambda x: clock(x * BIN_S))
    top_routes = (n.assign(bin=n.bin).merge(b[["service_date", "bin", "stop_id"]], on=["service_date", "bin", "stop_id"])
                  .groupby(["service_date", "bin"], observed=True).route_id
                  .agg(lambda r: " ".join(r.value_counts().index[:4])))
    ev = ev.join(top_routes.rename("main_routes"), on=["service_date", "bin"])
    ev.sort_values("stops_bursting", ascending=False).round(1).to_csv(OUT / "burst_events.csv", index=False)

    per_day = b.groupby("service_date", observed=True).size().rename("stop_bursts")
    summary["bursts"] = {
        "definition": "stop x 15-min bin x day whose mean delay is >= 5 min and >= 3 robust SD above that stop's median for that bin over the 31 days (>= 8 days observed)",
        "stop_bursts_total": int(len(b)),
        "stop_bin_days_eligible": int(len(eligible)),
        "network_burst_windows": int(len(net_bursts)),
        "bursts_per_day": per_day.astype(int).to_dict(),
        "avg_day_peak_bins": prof.nlargest(5, "avg_day_mean_s")[["clock", "avg_day_mean_s"]].round(1).to_dict("records"),
        "avg_day_sharpest_rises": prof[prof.days >= 31].nlargest(5, "rise_from_prev_s")[["clock", "rise_from_prev_s", "avg_day_mean_s"]].round(1).to_dict("records"),
    }
    return per_stop, per_bin, ev


# ---------------------------------------------------------------- 4: delay spread
def spread(e, stops, summary, origin_s=120):
    """Where delay is created and how far downstream, in stops, it persists on the same trip."""
    e = e.sort_values(["service_date", "trip_id", "from_seq"]).reset_index(drop=True)
    trip_key = e.service_date.astype(str) + "|" + e.trip_id
    codes, _ = pd.factorize(trip_key)
    starts = np.r_[0, np.flatnonzero(np.diff(codes)) + 1]
    ends = np.r_[starts[1:], len(e)]
    trip_end = np.repeat(ends, ends - starts)

    excess = e.runtime_excess_s.to_numpy()
    d_from = e.delay_from_s.to_numpy()
    d_to = e.delay_to_s.to_numpy()
    to_seq = e.to_seq.to_numpy()
    origins = np.flatnonzero(excess >= origin_s)

    reach = np.empty(len(origins), np.int32)
    to_end = np.empty(len(origins), bool)
    retained_end = np.empty(len(origins), np.float32)
    for k, i in enumerate(origins):
        thr = d_from[i] + 0.5 * excess[i]          # half the injected delay still present
        seg = d_to[i + 1:trip_end[i]]
        below = np.flatnonzero(seg < thr)
        if len(below):
            j = i + 1 + below[0]
            reach[k] = to_seq[j - 1] - to_seq[i] if j - 1 > i else 0
            to_end[k] = False
        else:
            last = trip_end[i] - 1
            reach[k] = to_seq[last] - to_seq[i]
            to_end[k] = True
        last = trip_end[i] - 1
        retained_end[k] = (d_to[last] - d_from[i]) / excess[i]

    o = e.loc[origins, ["from_stop_id", "to_stop_id", "route_id", "sod", "runtime_excess_s"]].copy()
    o["spread_stops"] = reach
    o["persists_to_trip_end"] = to_end
    o["share_retained_at_trip_end"] = np.clip(retained_end, -2, 2)

    g = o.groupby(["from_stop_id", "to_stop_id"])
    out = pd.DataFrame({
        "origin_events": g.size(),
        "origin_events_per_avg_day": g.size() / N_DAYS,
        "mean_added_s": g.runtime_excess_s.mean(),
        "mean_spread_stops": g.spread_stops.mean(),
        "median_spread_stops": g.spread_stops.median(),
        "share_persist_to_trip_end": g.persists_to_trip_end.mean(),
        "mean_share_retained_at_end": g.share_retained_at_trip_end.mean(),
    })
    trav = e.groupby(["from_stop_id", "to_stop_id"]).size()
    out["traversals"] = trav.reindex(out.index)
    out["origin_rate"] = out.origin_events / out.traversals
    out["generated_late_per_avg_day_min"] = (e.runtime_excess_s.clip(lower=0)
                                             .groupby([e.from_stop_id, e.to_stop_id]).sum()
                                             .reindex(out.index) / N_DAYS / 60)
    # delay-stop-minutes pushed downstream per average day: events x added delay x stops it lasts
    out["spread_impact_min_stops_per_day"] = out.origin_events_per_avg_day * out.mean_added_s / 60 * out.mean_spread_stops
    out["routes"] = g.route_id.agg(lambda r: " ".join(sorted(set(r))))
    out["detour_routes_only"] = detour_only(out.routes)
    out = out.reset_index()
    out.insert(1, "from_name", out.from_stop_id.map(lambda s: name(stops, s)))
    out.insert(3, "to_name", out.to_stop_id.map(lambda s: name(stops, s)))
    out.sort_values("spread_impact_min_stops_per_day", ascending=False).round(3).to_csv(OUT / "edge_delay_spread.csv", index=False)

    by_route = o.groupby("route_id").agg(origin_events=("spread_stops", "size"), mean_spread_stops=("spread_stops", "mean"),
                                         share_persist_to_trip_end=("persists_to_trip_end", "mean"))
    by_route.sort_values("origin_events", ascending=False).round(3).to_csv(OUT / "route_delay_spread.csv")

    summary["spread"] = {
        "definition": f"origin event = edge traversal adding >= {origin_s}s; spread = stops downstream on the same trip until less than half of the added delay remains",
        "origin_events": int(len(o)),
        "origin_events_per_avg_day": len(o) / N_DAYS,
        "share_of_traversals_that_are_origins": len(o) / len(e),
        "mean_spread_stops": float(o.spread_stops.mean()),
        "median_spread_stops": float(o.spread_stops.median()),
        "share_persist_to_trip_end": float(o.persists_to_trip_end.mean()),
        "median_share_retained_at_trip_end": float(np.median(o.share_retained_at_trip_end)),
    }
    return out


def main():
    e, n, stops, _ = load()
    summary = {"days": [DAYS[0], DAYS[-1]], "n_days": N_DAYS}
    print("averages/totals", flush=True)
    averages_and_totals(e, n, stops, summary)
    print("bursts", flush=True)
    bursts(n, stops, summary)
    print("spread", flush=True)
    spread(e, stops, summary)
    (OUT / "summary_metrics.json").write_text(json.dumps(summary, indent=2, default=float))
    print(json.dumps(summary, indent=2, default=float)[:6000])


if __name__ == "__main__":
    main()
