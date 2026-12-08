"""Output layout, atomic writes, ``manifest.json`` and ``compile_report.json``."""

from __future__ import annotations

import json
import os
import shutil
from datetime import date
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from .schema import EVENTS_SCHEMA, PARTITION_COLUMN, STOPS_SCHEMA

MANIFEST_NAME = "manifest.json"
REPORT_NAME = "compile_report.json"
NODES_NAME = "nodes.parquet"
EVENTS_DIR = "events"
STOPS_DIR = "stops"  # per-day copy of nodes_stops.csv, so nodes.parquet can always be rebuilt
PART_NAME = "part-0.parquet"


def partition_dir(root: Path, day: date) -> Path:
    return root / EVENTS_DIR / f"{PARTITION_COLUMN}={day.isoformat()}"


def partition_path(root: Path, day: date) -> Path:
    return partition_dir(root, day) / PART_NAME


def stops_path(root: Path, day: date) -> Path:
    return root / STOPS_DIR / f"{day.isoformat()}.parquet"


# --------------------------------------------------------------------------- writing

def write_bytes_if_changed(path: Path, data: bytes) -> bool:
    """Atomically replace ``path`` with ``data`` unless it already holds exactly that."""
    if path.is_file() and path.read_bytes() == data:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    # Leading dot: pyarrow dataset discovery ignores the temp file.
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        with tmp.open("wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return True


def parquet_bytes(df: pd.DataFrame, schema: pa.Schema) -> bytes:
    """Deterministic Parquet: fixed schema and column order, no index, no timestamps."""
    table = pa.Table.from_pandas(df[list(schema.names)], schema=schema, preserve_index=False)
    sink = pa.BufferOutputStream()
    pq.write_table(table, sink, compression="zstd")
    return sink.getvalue().to_pybytes()


def write_events(root: Path, day: date, events: pd.DataFrame) -> bool:
    return write_bytes_if_changed(partition_path(root, day), parquet_bytes(events, EVENTS_SCHEMA))


def write_stops(root: Path, day: date, stops: pd.DataFrame) -> bool:
    return write_bytes_if_changed(stops_path(root, day), parquet_bytes(stops, STOPS_SCHEMA))


def delete_day(root: Path, day: date) -> bool:
    """Remove a day's partition and stops copy. Returns whether anything existed."""
    found = False
    part = partition_dir(root, day)
    if part.exists():
        shutil.rmtree(part)
        found = True
    stops = stops_path(root, day)
    if stops.exists():
        stops.unlink()
        found = True
    return found


def json_bytes(obj) -> bytes:
    return (json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


# --------------------------------------------------------------------------- manifest

def load_manifest(root: Path) -> dict:
    """``{"days": {date: entry}, "excluded": [date, ...]}``; empty when not yet compiled."""
    path = root / MANIFEST_NAME
    if not path.is_file():
        return {"days": {}, "excluded": []}
    m = json.loads(path.read_text(encoding="utf-8"))
    m.setdefault("days", {})
    m.setdefault("excluded", [])
    return m


def save_manifest(root: Path, manifest: dict) -> bool:
    manifest["excluded"] = sorted(set(manifest["excluded"]))
    return write_bytes_if_changed(root / MANIFEST_NAME, json_bytes(manifest))


def save_report(root: Path, report: dict) -> None:
    write_bytes_if_changed(root / REPORT_NAME, json_bytes(report))


def disk_size(root: Path) -> int:
    return sum(p.stat().st_size for p in root.rglob("*") if p.is_file()) if root.exists() else 0
