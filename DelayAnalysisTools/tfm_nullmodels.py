"""Randomized delay models (null models) for edge delay = runtime_excess_s and stop delay = delay_s.

A  timing:   shuffle delays among the traversals of the SAME EDGE (time of day randomized,
             location kept). Tests whether delay depends on when the edge is run.
B  location: shuffle delays among the edges of the SAME ROUTE + DIRECTION in the SAME HOUR
             (location along the route randomized, timing kept). Tests whether delay depends
             on where along the route it happens.
C  days:     shuffle day labels within the same edge + hour (and stop + hour for stop delays).
             Tests which days are more delayed than their edges/hours would give by chance.

Each model is run N_SHUFFLES times; real statistics are reported with the null mean, SD, z and
an empirical p-value.
"""
import json
from pathlib import Path
import numpy as np
import pandas as pd
from tfm_load import load, DAYS

OUT = Path(__file__).with_name("results")
N_SHUFFLES = 100
SEED = 3
N_DAYS = len(DAYS)
RUSH_HOURS_LOCAL = (16, 17)          # 16:00-17:59
RUSH_SOD_H = tuple(h - 4 for h in RUSH_HOURS_LOCAL)


def shuffle_within(groups_sorted, rng):
    """Permutation that only moves elements within their (sorted, contiguous) group."""
    return np.lexsort((rng.random(len(groups_sorted)), groups_sorted))


def zstats(real, null):
    null = np.asarray(null)
    mu, sd = null.mean(axis=0), null.std(axis=0, ddof=1)
    z = (real - mu) / np.where(sd > 0, sd, np.nan)
    p_hi = ((null >= real).sum(axis=0) + 1) / (len(null) + 1)
    return mu, sd, z, p_hi


def gini(v):
    v = np.sort(np.asarray(v, float))
    n = len(v)
    return float((2 * np.arange(1, n + 1) - n - 1).dot(v) / (n * v.sum())) if v.sum() > 0 else 0.0


# ------------------------------------------------------------------ A: timing
def model_timing(e, rng, summary):
    e = e.sort_values("edge").reset_index(drop=True)
    edge = e.edge.to_numpy()
    hour = (e.sod // 3600).to_numpy()
    x = e.runtime_excess_s.to_numpy(np.float64)
    ne, nh = edge.max() + 1, 24
    eh = edge * nh + hour
    n_e = np.bincount(edge, minlength=ne)
    m_e = np.bincount(edge, x, ne) / np.maximum(n_e, 1)
    n_eh = np.bincount(eh, minlength=ne * nh)
    ss_tot_e = np.bincount(edge, (x - m_e[edge]) ** 2, ne)
    n_h = np.bincount(hour, minlength=nh)
    rush = np.isin(hour, RUSH_SOD_H)

    def stats(v):
        m_eh = np.bincount(eh, v, ne * nh) / np.maximum(n_eh, 1)
        ssb = (n_eh * (m_eh - np.repeat(m_e, nh)) ** 2).reshape(ne, nh).sum(1)
        prof = np.bincount(hour, v, nh) / np.maximum(n_h, 1)
        valid = n_h >= 1000
        pos = np.clip(v, 0, None)
        return {"eta2": ssb.sum() / ss_tot_e.sum(),
                "profile_amplitude_s": prof[valid].max() - prof[valid].min(),
                "rush_share_of_added_delay": pos[rush].sum() / pos.sum(),
                "_ssb_e": ssb}

    real = stats(x)
    null = [stats(x[shuffle_within(edge, rng)]) for _ in range(N_SHUFFLES)]
    out = {}
    for k in ("eta2", "profile_amplitude_s", "rush_share_of_added_delay"):
        mu, sd, z, p = zstats(real[k], [d[k] for d in null])
        out[k] = {"real": real[k], "null_mean": mu, "null_sd": sd, "z": z, "p": p}

    eta_e = real["_ssb_e"] / np.where(ss_tot_e > 0, ss_tot_e, np.nan)
    eta_null = np.array([d["_ssb_e"] for d in null]) / np.where(ss_tot_e > 0, ss_tot_e, np.nan)
    mu, sd, z, p = zstats(eta_e, eta_null)
    per_edge = pd.DataFrame({"n": n_e, "eta2_time": eta_e, "eta2_null_mean": mu, "z": z, "p": p})
    summary["A_timing"] = out
    summary["A_timing"]["share_edges_timing_significant_p01"] = float((per_edge[per_edge.n >= N_DAYS].p <= 0.01).mean())
    return per_edge


# ------------------------------------------------------------------ B: location
def model_location(e, rng, summary):
    grp_key = e.route_id + "|" + e.direction_id.astype(str) + "|" + (e.sod // 3600).astype(str)
    e = e.assign(grp=pd.factorize(grp_key)[0]).sort_values("grp").reset_index(drop=True)
    grp, edge = e.grp.to_numpy(), e.edge.to_numpy()
    x = e.runtime_excess_s.to_numpy(np.float64)
    ne = edge.max() + 1
    ge = pd.factorize(grp.astype(np.int64) * (ne + 1) + edge)[0]
    nge, ng = ge.max() + 1, grp.max() + 1
    ge_grp = np.zeros(nge, np.int64)
    ge_grp[ge] = grp
    n_g = np.bincount(grp, minlength=ng)
    m_g = np.bincount(grp, x, ng) / n_g
    n_ge = np.bincount(ge, minlength=nge)
    ss_tot = ((x - m_g[grp]) ** 2).sum()
    n_e = np.bincount(edge, minlength=ne)

    def stats(v):
        m_ge = np.bincount(ge, v, nge) / n_ge
        ssb = (n_ge * (m_ge - m_g[ge_grp]) ** 2).sum()
        pos_e = np.bincount(edge, np.clip(v, 0, None), ne)
        top = np.sort(pos_e)[::-1]
        return {"eta2": ssb / ss_tot, "gini_added_delay": gini(pos_e[n_e > 0]),
                "top5pct_edges_share": top[: max(1, int(0.05 * (n_e > 0).sum()))].sum() / top.sum(),
                "_mean_e": np.bincount(edge, v, ne) / np.maximum(n_e, 1)}

    real = stats(x)
    null = [stats(x[shuffle_within(grp, rng)]) for _ in range(N_SHUFFLES)]
    out = {}
    for k in ("eta2", "gini_added_delay", "top5pct_edges_share"):
        mu, sd, z, p = zstats(real[k], [d[k] for d in null])
        out[k] = {"real": real[k], "null_mean": mu, "null_sd": sd, "z": z, "p": p}
    mu, sd, z, p = zstats(real["_mean_e"], np.array([d["_mean_e"] for d in null]))
    per_edge = pd.DataFrame({"n": n_e, "mean_excess_s": real["_mean_e"], "null_mean_s": mu, "null_sd_s": sd, "z": z, "p_high": p})
    summary["B_location"] = out
    big = per_edge[per_edge.n >= N_DAYS]
    summary["B_location"]["share_edges_hotspot_p01"] = float((big.p_high <= 0.01).mean())
    summary["B_location"]["share_edges_coldspot_z_below_-3"] = float((big.z <= -3).mean())
    return per_edge


# ------------------------------------------------------------------ C: days
def model_days(df, key_cols, value, rng):
    g = pd.factorize(df[key_cols[0]].astype(str) + "|" + (df.sod // 3600).astype(str))[0]
    df = df.assign(_g=g).sort_values("_g").reset_index(drop=True)
    grp = df._g.to_numpy()
    day = df.service_date.cat.codes.to_numpy()
    nd = day.max() + 1
    x = df[value].to_numpy(np.float64)
    n_d = np.bincount(day, minlength=nd)

    def stats(v):
        mean_d = np.bincount(day, v, nd) / n_d
        late_d = np.bincount(day, (v > 300).astype(float), nd) / n_d
        return mean_d, late_d

    rm, rl = stats(x)
    nulls = [stats(x[shuffle_within(grp, rng)]) for _ in range(N_SHUFFLES)]
    nm = np.array([a for a, _ in nulls])
    nl = np.array([b for _, b in nulls])
    mu_m, sd_m, z_m, _ = zstats(rm, nm)
    mu_l, sd_l, z_l, _ = zstats(rl, nl)
    var_real, var_null = rm.var(), nm.var(axis=1)
    res = pd.DataFrame({"day": df.service_date.cat.categories, "obs": n_d,
                        "mean_s": rm, "null_mean_s": mu_m, "z_mean": z_m,
                        "share_over_5min": rl, "null_share_over_5min": mu_l, "z_share_over_5min": z_l})
    res["weekday"] = pd.to_datetime(res.day).dt.day_name()
    return res, {"day_to_day_variance_real": var_real, "null_mean": var_null.mean(),
                 "null_sd": var_null.std(ddof=1), "z": (var_real - var_null.mean()) / var_null.std(ddof=1)}


def main():
    e, n, stops, _ = load()
    rng = np.random.default_rng(SEED)
    e = e[["service_date", "route_id", "direction_id", "from_stop_id", "to_stop_id", "sod", "runtime_excess_s"]].copy()
    e["edge"] = pd.factorize(e.from_stop_id.astype(str) + ">" + e.to_stop_id.astype(str))[0]
    edge_ids = e.drop_duplicates("edge").set_index("edge")[["from_stop_id", "to_stop_id"]].sort_index()
    summary = {"n_shuffles": N_SHUFFLES, "seed": SEED}

    def label(df):
        df = edge_ids.join(df)
        df.insert(1, "from_name", df.from_stop_id.map(lambda s: stops.stop_name.get(s, s)))
        df.insert(3, "to_name", df.to_stop_id.map(lambda s: stops.stop_name.get(s, s)))
        return df

    print("A timing", flush=True)
    a = label(model_timing(e, rng, summary))
    a[a.n >= N_DAYS].sort_values("z", ascending=False).round(4).to_csv(OUT / "null_A_timing_edges.csv")
    print("B location", flush=True)
    b = label(model_location(e, rng, summary))
    b[b.n >= N_DAYS].sort_values("z", ascending=False).round(3).to_csv(OUT / "null_B_location_edges.csv")
    print("C days", flush=True)
    ce, ve = model_days(e.rename(columns={"edge": "key"}), ["key"], "runtime_excess_s", rng)
    cn, vn = model_days(n[["service_date", "stop_id", "sod", "delay_s"]], ["stop_id"], "delay_s", rng)
    days = cn.merge(ce[["day", "mean_s", "null_mean_s", "z_mean"]].rename(columns={
        "mean_s": "edge_mean_excess_s", "null_mean_s": "edge_null_mean_s", "z_mean": "edge_z_mean"}), on="day")
    days = days.rename(columns={"mean_s": "stop_mean_delay_s", "null_mean_s": "stop_null_mean_s", "z_mean": "stop_z_mean"})
    days.round(3).to_csv(OUT / "null_C_days.csv", index=False)
    summary["C_days"] = {"edge_day_to_day_variance": ve, "stop_day_to_day_variance": vn,
                         "most_unusual_high": days.nlargest(5, "stop_z_mean")[["day", "weekday", "stop_mean_delay_s", "stop_null_mean_s", "stop_z_mean", "edge_z_mean"]].round(2).to_dict("records"),
                         "most_unusual_low": days.nsmallest(5, "stop_z_mean")[["day", "weekday", "stop_mean_delay_s", "stop_null_mean_s", "stop_z_mean", "edge_z_mean"]].round(2).to_dict("records")}
    (OUT / "summary_nullmodels.json").write_text(json.dumps(summary, indent=2, default=float))
    print(json.dumps(summary, indent=1, default=float))


if __name__ == "__main__":
    main()
