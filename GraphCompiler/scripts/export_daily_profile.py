"""Average day: one dynamic GEXF covering 00:00-24:00 local time, folded across all compiled days.

Each edge is a stop pair (src -> dst). For every time-of-day bin (default 30 s), its attributes are
averaged over all traversals on that pair, on every day, that were on the hop during that bin:

  mean_delay_s   mean delay incurred (weight) over those traversals  (positive = time lost)
  n_traversals   how many traversals contributed
  n_days         on how many distinct days

A traversal counts in every bin between its t_start and t_end (local clock time), so in Gephi's
timeline an edge is visible while buses are on it. Hops after midnight fold onto 00:xx.

Two files are written to <network_root>/Graphs/:
  daily_profile_bin30_all.gexf     every traversal
  daily_profile_bin30_clean.gexf   without flag_extreme_weight and flag_nonpositive_duration

Usage (from the GraphCompiler folder):
  .venv/bin/python scripts/export_daily_profile.py [--config compiler.toml] [--bin 30]
                   [--from D] [--to D] [--day-types weekday,saturday,sunday,holiday] [--only all|clean]
"""
import argparse
import math
import tomllib
from datetime import date
from pathlib import Path
from xml.sax.saxutils import quoteattr

import numpy as np
import pandas as pd

from transitnet.load import load_events, load_nodes

TZ = "America/Halifax"
CLEAN_DROP = ("flag_extreme_weight", "flag_nonpositive_duration")
REF_DAY = "2026-01-01"          # dummy date for Gephi's clock display; only the time of day matters
LAT0, LON0 = 44.65, -63.6        # same projection as the parser


def fold(events: pd.DataFrame, bin_s: int) -> pd.DataFrame:
    """Expand each traversal into the time-of-day bins it covers, then average per (src, dst, bin)."""
    nbins = 86400 // bin_s
    t0 = pd.to_datetime(events["t_start"].to_numpy(), unit="s", utc=True).tz_convert(TZ)
    sod = (t0 - t0.normalize()).total_seconds().to_numpy().astype(np.int64)   # seconds since local midnight
    dur = (events["t_end"].to_numpy() - events["t_start"].to_numpy()).astype(np.int64)
    dur = np.clip(dur, 1, 86400)                                              # nonpositive -> its start bin only
    b0 = sod // bin_s
    b1 = (sod + dur - 1) // bin_s
    n = (b1 - b0 + 1).astype(np.int64)

    idx = np.repeat(np.arange(len(events)), n)
    offs = np.arange(n.sum()) - np.repeat(np.cumsum(n) - n, n)
    long = pd.DataFrame({
        "src": events["src"].to_numpy()[idx],
        "dst": events["dst"].to_numpy()[idx],
        "bin": ((b0[idx] + offs) % nbins).astype(np.int32),
        "w": events["weight"].to_numpy()[idx],
        "day": events["service_date"].astype(str).to_numpy()[idx],
    })
    g = long.groupby(["src", "dst", "bin"], sort=True, observed=True)
    out = g["w"].agg(mean_delay_s="mean", n_traversals="size").reset_index()
    out["n_days"] = (long.drop_duplicates(["src", "dst", "bin", "day"])
                         .groupby(["src", "dst", "bin"], sort=True, observed=True).size().to_numpy())
    return out


def clock(sec: int) -> str:
    sec = min(sec, 86399) if sec >= 86400 else sec
    return f"{REF_DAY}T{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def write_gexf(path: Path, prof: pd.DataFrame, summary: pd.DataFrame, nodes: pd.DataFrame,
               bin_s: int, desc: str) -> None:
    used = set(prof["src"]) | set(prof["dst"])
    nodes = nodes[nodes["stop_id"].astype(str).isin(used)].copy()
    nodes["stop_id"] = nodes["stop_id"].astype(str)
    missing = used - set(nodes["stop_id"])
    tmp = path.with_suffix(".gexf.tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        w = f.write
        w('<?xml version="1.0" encoding="UTF-8"?>\n')
        w('<gexf xmlns="http://www.gexf.net/1.2draft" xmlns:viz="http://www.gexf.net/1.2draft/viz" version="1.2">\n')
        w(f'<meta><creator>transitnet export_daily_profile</creator><description>{desc}</description></meta>\n')
        w('<graph defaultedgetype="directed" mode="dynamic" timeformat="datetime" timerepresentation="interval">\n')
        w('<attributes class="node" mode="static">'
          '<attribute id="stop_name" title="stop_name" type="string"/>'
          '<attribute id="latitude" title="latitude" type="double"/>'
          '<attribute id="longitude" title="longitude" type="double"/>'
          '<attribute id="placeholder" title="placeholder" type="boolean"/></attributes>\n')
        w('<attributes class="edge" mode="static">'
          '<attribute id="mean_delay_s_day" title="mean_delay_s_day" type="double"/>'
          '<attribute id="n_traversals_day" title="n_traversals_day" type="integer"/>'
          '<attribute id="n_days_day" title="n_days_day" type="integer"/></attributes>\n')
        w('<attributes class="edge" mode="dynamic">'
          '<attribute id="mean_delay_s" title="mean_delay_s" type="double"/>'
          '<attribute id="n_traversals" title="n_traversals" type="integer"/>'
          '<attribute id="n_days" title="n_days" type="integer"/></attributes>\n')

        w('<nodes>\n')
        for r in nodes.itertuples(index=False):
            lat, lon = getattr(r, "lat", None), getattr(r, "lon", None)
            has = lat is not None and lon is not None and not (pd.isna(lat) or pd.isna(lon))
            w(f'<node id={quoteattr(r.stop_id)} label={quoteattr(str(r.stop_name))}><attvalues>'
              f'<attvalue for="stop_name" value={quoteattr(str(r.stop_name))}/>')
            if has:
                w(f'<attvalue for="latitude" value="{lat}"/><attvalue for="longitude" value="{lon}"/>')
            w(f'<attvalue for="placeholder" value="{"false" if has else "true"}"/></attvalues>')
            if has:
                x = (lon - LON0) * 111320 * math.cos(math.radians(LAT0)) / 10
                y = (lat - LAT0) * 110540 / 10
                w(f'<viz:position x="{x:.1f}" y="{y:.1f}" z="0.0"/>')
            w('</node>\n')
        for s in sorted(missing):
            w(f'<node id={quoteattr(s)} label={quoteattr(s)}><attvalues>'
              f'<attvalue for="placeholder" value="true"/></attvalues></node>\n')
        w('</nodes>\n<edges>\n')

        summ = summary.set_index(["src", "dst"])
        for (s, d), grp in prof.groupby(["src", "dst"], sort=True, observed=True):
            st = summ.loc[(s, d)]
            b = grp["bin"].to_numpy()
            w(f'<edge id={quoteattr(f"{s}->{d}")} source={quoteattr(s)} target={quoteattr(d)}><attvalues>'
              f'<attvalue for="mean_delay_s_day" value="{st.mean_delay_s:.3f}"/>'
              f'<attvalue for="n_traversals_day" value="{int(st.n_traversals)}"/>'
              f'<attvalue for="n_days_day" value="{int(st.n_days)}"/>')
            # one attvalue interval per run of consecutive bins with identical values
            m = np.round(grp["mean_delay_s"].to_numpy(), 3)
            nt, nd = grp["n_traversals"].to_numpy(), grp["n_days"].to_numpy()
            new = np.r_[True, (np.diff(b) != 1) | (m[1:] != m[:-1]) | (nt[1:] != nt[:-1]) | (nd[1:] != nd[:-1])]
            rs = np.flatnonzero(new)
            re_ = np.r_[rs[1:], len(b)] - 1
            for i, j in zip(rs, re_):
                a, e = clock(int(b[i]) * bin_s), clock(int(b[j] + 1) * bin_s)
                w(f'<attvalue for="mean_delay_s" value="{m[i]:.3f}" start="{a}" end="{e}"/>'
                  f'<attvalue for="n_traversals" value="{nt[i]}" start="{a}" end="{e}"/>'
                  f'<attvalue for="n_days" value="{nd[i]}" start="{a}" end="{e}"/>')
            w('</attvalues><spells>')
            # merge consecutive bins into one presence interval
            breaks = np.flatnonzero(np.diff(b) != 1)
            starts = np.r_[b[0], b[breaks + 1]]
            ends = np.r_[b[breaks], b[-1]] + 1
            for a, e in zip(starts, ends):
                w(f'<spell start="{clock(int(a) * bin_s)}" end="{clock(int(e) * bin_s)}"/>')
            w('</spells></edge>\n')
        w('</edges>\n</graph>\n</gexf>\n')
    tmp.replace(path)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--config", default="compiler.toml")
    ap.add_argument("--network-root")
    ap.add_argument("--bin", type=int, default=30, help="bin size in seconds (must divide 86400)")
    ap.add_argument("--from", dest="start")
    ap.add_argument("--to", dest="end")
    ap.add_argument("--day-types", help="comma list, e.g. weekday (default: all days)")
    ap.add_argument("--only", choices=["all", "clean"])
    a = ap.parse_args()
    if 86400 % a.bin:
        ap.error("--bin must divide 86400")

    root = a.network_root
    if not root:
        with open(a.config, "rb") as f:
            root = tomllib.load(f)["network_root"]
    root = Path(root)
    outdir = root / "Graphs"
    outdir.mkdir(parents=True, exist_ok=True)

    cols = ["src", "dst", "t_start", "t_end", "weight", "service_date", *CLEAN_DROP]
    kw = dict(columns=cols)
    if a.start: kw["start"] = date.fromisoformat(a.start)
    if a.end: kw["end"] = date.fromisoformat(a.end)
    if a.day_types: kw["day_types"] = a.day_types.split(",")
    try:
        ev = load_events(root, **kw)
    except (TypeError, ValueError):            # loader may want ISO strings instead of dates
        for k in ("start", "end"):
            if k in kw: kw[k] = kw[k].isoformat()
        ev = load_events(root, **kw)
    ev = ev.dropna(subset=["t_start", "t_end", "weight"])
    ev["src"], ev["dst"] = ev["src"].astype(str), ev["dst"].astype(str)
    nodes = load_nodes(root)
    days = sorted(ev["service_date"].astype(str).unique())
    print(f"{len(ev):,} traversals over {len(days)} days ({days[0]} .. {days[-1]})")

    variants = {"all": ev, "clean": ev[~ev[list(CLEAN_DROP)].fillna(False).any(axis=1)]}
    for name, e in variants.items():
        if a.only and name != a.only:
            continue
        prof = fold(e, a.bin)
        summary = (e.groupby(["src", "dst"], observed=True)
                    .agg(mean_delay_s=("weight", "mean"), n_traversals=("weight", "size"),
                         n_days=("service_date", "nunique")).reset_index())
        suffix = f"_{a.day_types.replace(',', '-')}" if a.day_types else ""
        path = outdir / f"daily_profile_bin{a.bin}_{name}{suffix}.gexf"
        desc = (f"Average day, {a.bin} s bins, {name} ({len(e):,} traversals, {days[0]}..{days[-1]}"
                f"{', ' + a.day_types if a.day_types else ''})")
        write_gexf(path, prof, summary, nodes, a.bin, desc)
        print(f"{name:>5}: {len(e):,} traversals, {len(summary):,} edges, {len(prof):,} edge-bins "
              f"-> {path} ({path.stat().st_size / 1e6:.0f} MB)")


if __name__ == "__main__":
    main()
