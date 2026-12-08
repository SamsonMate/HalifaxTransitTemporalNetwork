"""Acceptance metrics (shared by ``run`` and ``check``) and report helpers."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pandas as pd

from .io import REPORT_NAME
from .measures import MEASURED

BANDS = [("<2", -math.inf, 2), ("2-5", 2, 5), ("5-10", 5, 10), ("10-20", 10, 20), (">20", 20, math.inf)]
BAND_MIN_STOPS = 30  # bands with fewer stops are shown but not compared
BAND_MAX_GAP_PTS = 5.0


def _rate(num: int, den: int) -> float | None:
    return None if den == 0 else num / den


def compute_acceptance(passages_csv: Path, inputs: dict) -> dict:
    """Acceptance metrics for one parsed day.

    ``inputs`` holds the run-level counts the CSVs cannot reproduce (stored in the
    report as ``acceptance_inputs``).
    """
    num_cols = ["stop_sequence", "pass_utc", "pass_window_s", "tu_final_utc", "delay_s", "dist_m_at_sched"]
    df = pd.read_csv(
        passages_csv,
        usecols=["service_date", "trip_id", "pass_source", "dist_status", *num_cols],
        dtype={"service_date": "category", "trip_id": "category", "pass_source": "category", "dist_status": "category",
               **{c: "float64" for c in num_cols}},
        keep_default_na=False,
        na_values={c: [""] for c in num_cols},
    )
    m: dict[str, dict] = {}

    r = _rate(inputs.get("terminal_recorded", 0), inputs.get("terminal_eligible", 0))
    m["terminal_arrival_rate"] = {
        "value": r, "n": inputs.get("terminal_eligible", 0), "target": ">= 0.80",
        "pass": r is None or r >= 0.8,
    }
    r = _rate(inputs.get("origin_recorded", 0), inputs.get("origin_eligible", 0))
    m["origin_departure_rate"] = {
        "value": r, "n": inputs.get("origin_eligible", 0), "target": ">= 0.80",
        "pass": r is None or r >= 0.8,
    }

    delay = df["delay_s"] / 60.0
    has_dist = df["dist_m_at_sched"].notna()
    # Measured = interpolated from kept fixes; between_trips rows are estimates.
    measured = has_dist & df["dist_status"].astype(str).isin(MEASURED)
    bands = {}
    for name, lo, hi in BANDS:
        sel = (delay >= lo) & (delay < hi)
        n = int(sel.sum())
        bands[name] = {
            "n": n,
            "share": float(has_dist[sel].mean()) if n else None,
            "share_measured": float(measured[sel].mean()) if n else None,
        }

    def gap(key):
        vals = [b[key] for b in bands.values() if b["n"] >= BAND_MIN_STOPS]
        return (max(vals) - min(vals)) * 100 if vals else 0.0

    worst_gap = gap("share")
    m["dist_share_by_lateness"] = {
        "value": bands, "worst_gap_pts": round(worst_gap, 2),
        "worst_gap_pts_measured_only": round(gap("share_measured"), 2),
        "target": f"no band (n >= {BAND_MIN_STOPS}) > {BAND_MAX_GAP_PTS:g} pts below the best",
        "pass": worst_gap <= BAND_MAX_GAP_PTS,
    }

    v = int(inputs.get("runs_span_two_dates", 0))
    m["runs_span_two_dates"] = {"value": v, "target": "0", "pass": v == 0}
    v = int(inputs.get("runs_trailing_skipped", 0))
    m["runs_trailing_fixes_skipped"] = {"value": v, "target": "0", "pass": v == 0}

    src = df["pass_source"].astype(str)
    gps = df[src.str.startswith("gps")]
    dup = (
        int(gps.groupby(["service_date", "trip_id", "stop_sequence"], observed=True).size().gt(1).sum())
        if len(gps)
        else 0
    )
    m["stops_multiple_gps_passages"] = {"value": dup, "target": "0 (assert)", "pass": dup == 0, "assert": True}
    v = int(inputs.get("tu_final_unassigned", 0))
    m["tu_final_from_unassigned"] = {"value": v, "target": "0 (assert)", "pass": v == 0, "assert": True}

    both = df[(src == "gps") & df["tu_final_utc"].notna()]
    diff = (both["tu_final_utc"] - both["pass_utc"]).dropna()
    med = float(diff.median()) if len(diff) else None
    m["gps_vs_tu_final"] = {
        "value": med, "n": int(len(diff)),
        "share_within_60s": float((diff.abs() <= 60).mean()) if len(diff) else None,
        "p10": float(diff.quantile(0.1)) if len(diff) else None,
        "p90": float(diff.quantile(0.9)) if len(diff) else None,
        "target": "median within +-30 s", "pass": med is None or abs(med) <= 30,
    }
    w = df["pass_window_s"].dropna()
    m["median_pass_window_s"] = {"value": float(w.median()) if len(w) else None, "target": "report", "pass": True}

    failed = [k for k, x in m.items() if not x["pass"]]
    return {"metrics": m, "pass": not failed, "failed": failed}


def load_report(day_dir: Path) -> dict:
    with open(day_dir / REPORT_NAME, encoding="utf-8") as f:
        return json.load(f)


def _fmt(v) -> str:
    if v is None:
        return "-"
    if isinstance(v, float):
        return f"{v:.3f}" if abs(v) < 10 else f"{v:.1f}"
    return str(v)


def format_acceptance(acc: dict) -> str:
    lines = []
    for name, x in acc["metrics"].items():
        flag = "PASS" if x["pass"] else ("FAIL (assert)" if x.get("assert") else "FAIL")
        if name == "dist_share_by_lateness":
            parts = ", ".join(f"{b}: {_fmt(v['share'])} (n={v['n']})" for b, v in x["value"].items())
            lines.append(f"{flag:<13} {name}: worst gap {x['worst_gap_pts']} pts  [{parts}]")
            parts = ", ".join(f"{b}: {_fmt(v.get('share_measured'))}" for b, v in x["value"].items())
            lines.append(f"{'':<13}   measured only (excl. between_trips): worst gap "
                         f"{x.get('worst_gap_pts_measured_only', '-')} pts  [{parts}]")
        elif name == "gps_vs_tu_final":
            lines.append(
                f"{flag:<13} {name}: median {_fmt(x['value'])} s, within 60 s {_fmt(x['share_within_60s'])}, "
                f"p10 {_fmt(x['p10'])}, p90 {_fmt(x['p90'])} (n={x['n']})"
            )
        else:
            extra = f" (n={x['n']})" if "n" in x else ""
            lines.append(f"{flag:<13} {name}: {_fmt(x['value'])}{extra}  target {x['target']}")
    lines.append("ACCEPTANCE: " + ("PASS" if acc["pass"] else "FAIL: " + ", ".join(acc["failed"])))
    return "\n".join(lines)


def summary_line(day: str, report: dict) -> str:
    """One-line health summary for a parsed day."""
    ps = report.get("passages_by_source", {})
    src = " ".join(f"{k}={ps.get(k, 0)}" for k in ("gps", "gps_origin", "gps_terminal", "tu_final", "none"))
    acc = report.get("acceptance", {})
    verdict = "PASS" if acc.get("pass") else "FAIL(" + ",".join(acc.get("failed", [])) + ")"
    return f"{day} ok: {src} edges={report.get('edges', {}).get('written', 0)} acceptance={verdict}"
