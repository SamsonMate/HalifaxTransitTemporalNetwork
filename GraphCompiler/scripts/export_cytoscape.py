"""Export compiled days as a Cytoscape network (.cyjs), stops at their map positions.

    python scripts/export_cytoscape.py [OUT.cyjs] [--dates D,D | --from D --to D] [--hours 7-9] [--aggregate]

Default: one edge per traversal (id ``event_id``) with every event column; nothing is
dropped. ``--aggregate``: one edge per stop pair with counts and statistics.
Every stop carries every node column. Without OUT, writes
``<network_root>/Graphs/<first>_<last>[_pairs][_h7-9].cyjs`` (one date: just that date).

In Cytoscape: File > Import > Network from File... and pick the file.
"""

from __future__ import annotations

import argparse
import json

from _common import NODE_ATTRS, add_common_args, load, node_table, output_path, pair_summary, py_column


def _write_elements(f, key: str, rows, last: bool) -> None:
    f.write(f'"{key}":[')
    for i, row in enumerate(rows):
        f.write(("," if i else "") + "\n" + json.dumps(row, allow_nan=False, ensure_ascii=False))
    f.write("]" + ("" if last else ","))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_common_args(p)
    p.add_argument("--hours", default=None, help="local start-hour range, e.g. 7-9 for 07:00-09:59")
    args = p.parse_args()

    _, root, ev, nodes = load(args)
    if args.hours:
        lo, hi = (int(h) for h in args.hours.split("-"))
        ev = ev[ev["hour_local"].between(lo, hi)]
        if ev.empty:
            raise SystemExit("no events in those hours")
    out = output_path(args, root, ev, "cyjs", f"_h{args.hours}" if args.hours else "")
    nd = node_table(ev, nodes)

    node_cols = {c: py_column(nd[c]) for c in NODE_ATTRS}
    xs, ys = py_column(nd["x"]), py_column(nd["y"])

    def node_rows():
        for i, sid in enumerate(nd.index):
            data = {"id": sid, "name": node_cols["stop_name"][i] or sid, **{c: node_cols[c][i] for c in NODE_ATTRS}}
            row = {"data": data}
            if xs[i] is not None:
                row["position"] = {"x": xs[i], "y": -ys[i]}  # Cytoscape's y axis points down
            yield row

    if args.aggregate:
        table = pair_summary(ev)
        ids = [f"{s}->{d}" for s, d in zip(table["src"], table["dst"])]
    else:
        table = ev
        ids = table["event_id"].tolist()
    cols = [c for c in table.columns if c not in ("src", "dst")]
    values = {c: py_column(table[c]) for c in cols}
    srcs, dsts = table["src"].tolist(), table["dst"].tolist()

    def edge_rows():
        for i in range(len(table)):
            yield {"data": {"id": ids[i], "source": srcs[i], "target": dsts[i],
                            **{c: values[c][i] for c in cols}}}

    with out.open("w", encoding="utf-8") as f:
        f.write('{"format_version":"1.0","generated_by":"transitnet",'
                f'"data":{json.dumps({"name": f"transit {out.stem}"})},"elements":{{')
        _write_elements(f, "nodes", node_rows(), last=False)
        _write_elements(f, "edges", edge_rows(), last=True)
        f.write("}}\n")
    kind = "stop-pair edges" if args.aggregate else "traversal edges"
    print(f"{out}: {len(nd):,} stops, {len(table):,} {kind} with {len(cols)} columns, "
          f"from {len(ev):,} traversals")


if __name__ == "__main__":
    main()
