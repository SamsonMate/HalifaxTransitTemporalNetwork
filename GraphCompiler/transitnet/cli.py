"""``python -m transitnet {compile,remove,info}``."""

from __future__ import annotations

import argparse
import logging
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

import pyarrow.compute as pc

from . import __version__
from .build import build_events, read_day, stops_table
from .config import Config, ConfigError, load_config
from .discover import DaySource, input_hashes, plan_days
from .nodes import write_nodes
from .schema import FLAG_COLUMNS, DayError
from .store import (
    delete_day,
    disk_size,
    load_manifest,
    partition_path,
    save_manifest,
    save_report,
    stops_path,
    write_events,
    write_stops,
)
from .validate import summary_line, validate_day

log = logging.getLogger("transitnet")


def _dates(text: str) -> list[date]:
    try:
        return sorted({date.fromisoformat(t.strip()) for t in text.split(",") if t.strip()})
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD[,YYYY-MM-DD...]: {exc}") from None


def _date(text: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD: {exc}") from None


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m transitnet",
                                description="Compile parsed Halifax Transit days into a temporal network.")
    p.add_argument("--version", action="version", version=f"transitnet {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    def with_config(sp):
        sp.add_argument("--config", type=Path, help="compiler.toml (default: the one beside the package)")
        return sp

    c = with_config(sub.add_parser("compile", help="compile new or changed days"))
    c.add_argument("--from", dest="date_from", type=_date, help="first date of the range (default start_date)")
    c.add_argument("--to", dest="date_to", type=_date, help="last date of the range (default newest folder)")
    c.add_argument("--dates", type=_dates, default=[], help="add days by date (kept on later runs)")
    c.add_argument("--day-dir", dest="day_dirs", type=Path, action="append", default=[],
                   help="add a parsed day folder by path (repeatable; kept on later runs)")
    c.add_argument("--force", action="store_true", help="recompile even if inputs are unchanged")

    r = with_config(sub.add_parser("remove", help="remove days from the network"))
    r.add_argument("--dates", type=_dates, required=True)

    with_config(sub.add_parser("info", help="summarise the compiled network"))
    return p


# --------------------------------------------------------------------------- compile

def compile_day(cfg: Config, src: DaySource) -> dict:
    """Build, validate, then write one day. Nothing is written if any step fails."""
    inputs = read_day(src.path)
    events, stats = build_events(inputs, src.day, cfg)
    rec = validate_day(src.day, len(inputs.edges), events, stats)
    write_events(cfg.network_root, src.day, events)
    write_stops(cfg.network_root, src.day, stops_table(inputs.stops))
    return rec


def _is_current(cfg: Config, entry: dict | None, hashes: dict) -> bool:
    return (entry is not None and entry.get("hashes") == hashes
            and partition_path(cfg.network_root, date.fromisoformat(entry["day"])).is_file()
            and stops_path(cfg.network_root, date.fromisoformat(entry["day"])).is_file())


def _totals(cfg: Config, manifest: dict, n_nodes: int) -> dict:
    days = manifest["days"]
    flags = {f: sum(e.get("flags", {}).get(f, 0) for e in days.values()) for f in FLAG_COLUMNS}
    return {
        "days": len(days),
        "events": sum(e["rows_out"] for e in days.values()),
        "nodes": n_nodes,
        "date_range": [min(days), max(days)] if days else None,
        "flags": flags,
    }


def cmd_compile(cfg: Config, args) -> int:
    t0 = time.perf_counter()
    manifest = load_manifest(cfg.network_root)
    plan, problems = plan_days(cfg, manifest, date_from=args.date_from, date_to=args.date_to,
                               dates=args.dates, day_dirs=args.day_dirs)
    for p in problems:
        log.error("%s", p)
    compiled, skipped, failed, results = [], [], {}, {}

    for d, src in plan.items():
        key = d.isoformat()
        entry = manifest["days"].get(key)
        try:
            hashes = input_hashes(src.path)
            if not args.force and _is_current(cfg, entry, hashes):
                skipped.append(key)
                if src.explicit and not entry.get("explicit"):
                    entry["explicit"] = True
                continue
            log.info("%s: compiling %s", key, src.path)
            rec = compile_day(cfg, src)
        except DayError as exc:
            log.error("%s: failed: %s", key, exc)
            failed[key] = str(exc)
            continue
        manifest["days"][key] = {
            "day": key,
            "source": str(src.path),
            "explicit": src.explicit or bool(entry and entry.get("explicit")),
            "hashes": hashes,
            "rows_in": rec["rows_in"],
            "rows_out": rec["rows_out"],
            "flags": rec["flags"],
            "compiled_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        }
        compiled.append(key)
        results[key] = rec
        print(summary_line(d, rec))
        for w in rec["warnings"]:
            log.warning("%s: %s", key, w)

    nodes, _ = write_nodes(cfg.network_root)
    save_manifest(cfg.network_root, manifest)
    save_report(cfg.network_root, {
        "command": "compile",
        "days_compiled": compiled,
        "days_skipped": skipped,
        "days_failed": failed,
        "problems": problems,
        "days_removed": [],
        "totals": _totals(cfg, manifest, len(nodes)),
        "validation": results,
    })
    print(f"compiled {len(compiled)}, skipped {len(skipped)}, failed {len(failed) + len(problems)} day(s); "
          f"{len(nodes):,} nodes; {time.perf_counter() - t0:.1f}s")
    return 1 if failed or problems else 0


# --------------------------------------------------------------------------- remove / info

def cmd_remove(cfg: Config, args) -> int:
    manifest = load_manifest(cfg.network_root)
    removed = []
    for d in args.dates:
        key = d.isoformat()
        existed = delete_day(cfg.network_root, d)
        if manifest["days"].pop(key, None) is not None or existed:
            removed.append(key)
        else:
            log.warning("%s: not in the network", key)
        manifest["excluded"].append(key)  # keeps default-range runs from re-adding it
    nodes, _ = write_nodes(cfg.network_root)
    save_manifest(cfg.network_root, manifest)
    save_report(cfg.network_root, {
        "command": "remove",
        "days_compiled": [], "days_skipped": [], "days_failed": {}, "problems": [],
        "days_removed": removed,
        "totals": _totals(cfg, manifest, len(nodes)),
        "validation": {},
    })
    print(f"removed {len(removed)} day(s): {', '.join(removed) or '-'}")
    return 0


def cmd_info(cfg: Config, args) -> int:
    from .load import events_dataset, load_nodes

    root = cfg.network_root
    manifest = load_manifest(root)
    print(f"network_root: {root}")
    if not manifest["days"]:
        print("nothing compiled yet")
        return 0
    days = sorted(manifest["days"])
    try:
        table = events_dataset(root).to_table(columns=list(FLAG_COLUMNS))
        n_events = table.num_rows
        flags = {f: int(pc.sum(table.column(f)).as_py() or 0) for f in FLAG_COLUMNS}
        n_nodes = len(load_nodes(root))
    except (FileNotFoundError, OSError) as exc:
        log.error("cannot read the network: %s", exc)
        return 1
    print(f"days:       {len(days)}  ({days[0]} .. {days[-1]})")
    explicit = [d for d in days if manifest["days"][d].get("explicit")]
    if explicit:
        print(f"explicit:   {', '.join(explicit)}")
    if manifest["excluded"]:
        print(f"removed:    {', '.join(manifest['excluded'])}")
    print(f"events:     {n_events:,}")
    print(f"nodes:      {n_nodes:,}")
    for f, v in flags.items():
        print(f"  {f:<27} {v:,}")
    print(f"size:       {disk_size(root) / 1e6:.1f} MB")
    return 0


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    args = build_arg_parser().parse_args(argv)
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        log.error("%s", exc)
        return 2
    return {"compile": cmd_compile, "remove": cmd_remove, "info": cmd_info}[args.command](cfg, args)
