"""Export compiled days as a dynamic Gephi network (.gexf) for the timeline, stops at map positions.

    python scripts/export_gexf.py [OUT.gexf] [--dates D,D | --from D --to D] [--aggregate [--bin 15]]

Default: one edge per traversal (id ``event_id``), present from ``t_start`` to ``t_end``, with
every event column; nothing is dropped. Gephi reserves ``weight``, so the delay column is
exported as ``delay_delta_s`` and each edge's Gephi weight is 1.
``--aggregate``: one edge per stop pair, present in the time bins where a bus made that hop,
with per-bin ``n_traversals_bin``/``mean_delay_s_bin`` and whole-period summaries; its Gephi
weight is the traversal count.

Every stop carries every node column, including ``latitude``/``longitude`` for GeoLayout.
Times are local (America/Halifax) clock times. Without OUT, writes
``<network_root>/Graphs/<first>_<last>[_pairs][_binN].gexf`` (one date: just that date).

In Gephi: File > Open the file (Edges merge strategy: Don't merge), then Window > Timeline.
"""

from __future__ import annotations

import argparse
from xml.sax.saxutils import escape, quoteattr

import pandas as pd

from _common import NODE_ATTRS, add_common_args, load, node_table, output_path, pair_summary, py_column

FMT = "%Y-%m-%dT%H:%M:%S"
DEFAULT_BIN = 15
NODE_TITLES = {"lat": "latitude", "lon": "longitude"}  # the names GeoLayout looks for
EDGE_TITLES = {"weight": "delay_delta_s"}  # Gephi's own Weight column would clash


def gexf_type(s: pd.Series) -> str:
    if pd.api.types.is_bool_dtype(s):
        return "boolean"
    if pd.api.types.is_integer_dtype(s):
        return "long"
    if pd.api.types.is_float_dtype(s):
        return "double"
    return "string"


def fmt(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, bool):
        return "true" if v else "false"
    return repr(v) if isinstance(v, float) else str(v)


class Columns:
    """A table's columns declared as GEXF attributes (ids a0, a1, ...), values pre-formatted."""

    def __init__(self, table: pd.DataFrame, cols, titles: dict):
        self.ids = {c: f"a{i}" for i, c in enumerate(cols)}
        self.decl = [(self.ids[c], titles.get(c, c), gexf_type(table[c])) for c in cols]
        self.values = {c: [fmt(v) for v in py_column(table[c])] for c in cols}

    def declare(self, f, cls: str) -> None:
        f.write(f'<attributes class="{cls}" mode="static">\n')
        for aid, title, typ in self.decl:
            f.write(f'<attribute id="{aid}" title={quoteattr(title)} type="{typ}"/>\n')
        f.write("</attributes>\n")

    def attvalues(self, i: int) -> str:
        return "".join(f'<attvalue for="{self.ids[c]}" value={quoteattr(vals[i])}/>'
                       for c, vals in self.values.items() if vals[i] is not None)


def local_naive(t: pd.Series, tz: str) -> pd.Series:
    return pd.to_datetime(t.astype("float64"), unit="s", utc=True).dt.tz_convert(tz).dt.tz_localize(None)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_common_args(p)
    p.add_argument("--bin", type=int, default=DEFAULT_BIN,
                   help=f"--aggregate bin width in minutes (default {DEFAULT_BIN})")
    args = p.parse_args()

    cfg, root, ev, nodes = load(args)
    suffix = f"_bin{args.bin}" if args.aggregate and args.bin != DEFAULT_BIN else ""
    out = output_path(args, root, ev, "gexf", suffix)
    nd = node_table(ev, nodes)
    node_cols = Columns(nd, NODE_ATTRS, NODE_TITLES)
    start = local_naive(ev["t_start"], cfg.timezone)

    if args.aggregate:
        width = pd.Timedelta(minutes=args.bin)
        ev = ev.assign(bin=start.dt.floor(width))
        table = pair_summary(ev)
        per_bin = (ev.groupby(["src", "dst", "bin"])
                     .agg(n=("event_id", "size"), delay=("weight", "mean")).reset_index())
        # Consecutive active bins form one spell. Bins end 1 s early so neighbours never overlap.
        per_bin["spell"] = (per_bin.groupby(["src", "dst"])["bin"].diff() != width).cumsum()
        spells = (per_bin.groupby(["src", "dst", "spell"])
                         .agg(s=("bin", "min"), e=("bin", "max")).reset_index())
        last = width - pd.Timedelta(seconds=1)
        bins = {k: g for k, g in per_bin.groupby(["src", "dst"], sort=False)}
        spans = {k: g for k, g in spells.groupby(["src", "dst"], sort=False)}
        ids = [f"{s}->{d}" for s, d in zip(table["src"], table["dst"])]
        weights = table["n_traversals"].astype(str).tolist()
        times = None
    else:
        table = ev
        ids = ev["event_id"].tolist()
        weights = ["1"] * len(ev)
        # End = start + duration (never negative), so intervals stay valid across the DST change.
        span = (ev["t_end"] - ev["t_start"]).astype("float64").clip(lower=0)
        end = start + pd.to_timedelta(span.fillna(0), unit="s")
        times = list(zip(start.dt.strftime(FMT).where(start.notna(), None),
                         end.dt.strftime(FMT).where(start.notna(), None)))
    edge_cols = Columns(table, [c for c in table.columns if c not in ("src", "dst", "bin")], EDGE_TITLES)

    with out.open("w", encoding="utf-8", newline="\n") as f:
        f.write('<?xml version="1.0" encoding="UTF-8"?>\n'
                '<gexf xmlns="http://www.gexf.net/1.2draft" xmlns:viz="http://www.gexf.net/1.2draft/viz" version="1.2">\n'
                f"<meta><description>{escape(f'Halifax Transit stop network {out.stem}')}</description></meta>\n"
                '<graph mode="dynamic" defaultedgetype="directed" timeformat="dateTime">\n')
        node_cols.declare(f, "node")
        edge_cols.declare(f, "edge")
        if args.aggregate:
            f.write('<attributes class="edge" mode="dynamic">\n'
                    '<attribute id="bn" title="n_traversals_bin" type="long"/>\n'
                    '<attribute id="bd" title="mean_delay_s_bin" type="double"/>\n</attributes>\n')

        f.write("<nodes>\n")
        xs, ys = py_column(nd["x"]), py_column(nd["y"])
        for i, sid in enumerate(nd.index):
            label = node_cols.values["stop_name"][i] or sid
            pos = f'<viz:position x="{xs[i]:.2f}" y="{ys[i]:.2f}" z="0"/>' if xs[i] is not None else ""
            f.write(f"<node id={quoteattr(sid)} label={quoteattr(label)}>"
                    f"<attvalues>{node_cols.attvalues(i)}</attvalues>{pos}</node>\n")
        f.write("</nodes>\n<edges>\n")

        srcs, dsts = table["src"].tolist(), table["dst"].tolist()
        for i in range(len(table)):
            when = ""
            if times is not None and times[i][0] is not None:
                when = f' start="{times[i][0]}" end="{times[i][1]}"'
            f.write(f"<edge id={quoteattr(ids[i])} source={quoteattr(srcs[i])} target={quoteattr(dsts[i])}"
                    f' weight="{weights[i]}"{when}><attvalues>{edge_cols.attvalues(i)}')
            if args.aggregate:
                key = (srcs[i], dsts[i])
                for b in bins[key].itertuples(index=False):
                    se = f'start="{b.bin.strftime(FMT)}" end="{(b.bin + last).strftime(FMT)}"'
                    f.write(f'<attvalue for="bn" value="{b.n}" {se}/>')
                    if pd.notna(b.delay):
                        f.write(f'<attvalue for="bd" value="{b.delay!r}" {se}/>')
                f.write("</attvalues><spells>")
                for s in spans[key].itertuples(index=False):
                    f.write(f'<spell start="{s.s.strftime(FMT)}" end="{(s.e + last).strftime(FMT)}"/>')
                f.write("</spells></edge>\n")
            else:
                f.write("</attvalues></edge>\n")
        f.write("</edges>\n</graph>\n</gexf>\n")

    kind = "stop-pair edges" if args.aggregate else "traversal edges"
    print(f"{out}: {len(nd):,} stops, {len(table):,} {kind} with {len(edge_cols.decl)} columns, "
          f"from {len(ev):,} traversals")


if __name__ == "__main__":
    main()
