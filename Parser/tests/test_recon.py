"""Recon test on the 8 Oct 2026 capture (18:52-19:28 ADT). Skipped unless RECON_ARCHIVE is set.

    python scripts/recon_to_daily.py ../Pre/recon_data ../Pre/google_transit.zip local_archive/recon
    RECON_ARCHIVE=local_archive/recon pytest tests/test_recon.py

Only targets that apply to a 36-minute window are asserted. The lateness-band metric
needs whole runs, and terminal arrivals suffer from the capture's 45 s polling (buses
leave the positions feed near the terminal, 60-400 m before arriving), so both are
reported but not asserted.
"""

import json
import os
from pathlib import Path

import pytest

from parser import cli
from parser.report import compute_acceptance, format_acceptance

ARCHIVE = os.environ.get("RECON_ARCHIVE")
pytestmark = pytest.mark.skipif(not ARCHIVE, reason="RECON_ARCHIVE not set")
DAY = "2026-10-08"


@pytest.fixture(scope="module")
def parsed():
    archive = Path(ARCHIVE)
    assert cli.main(["run", "--date", DAY, "--archive", str(archive), "--force"]) == 0
    day = archive / "parsed" / DAY
    report = json.loads((day / "parse_report.json").read_text(encoding="utf-8"))
    acc = compute_acceptance(day / "stop_passages.csv", report["acceptance_inputs"])
    print(format_acceptance(acc))
    return report, acc["metrics"]


def test_recon_hard_asserts(parsed):
    _, m = parsed
    assert m["stops_multiple_gps_passages"]["value"] == 0
    assert m["tu_final_from_unassigned"]["value"] == 0
    assert m["runs_span_two_dates"]["value"] == 0
    assert m["runs_trailing_fixes_skipped"]["value"] == 0


def test_recon_gps_agrees_with_tu_final(parsed):
    _, m = parsed
    g = m["gps_vs_tu_final"]
    assert g["n"] > 2000
    assert abs(g["value"]) <= 30
    assert g["share_within_60s"] > 0.6


def test_recon_origin_departures_and_volume(parsed):
    report, m = parsed
    assert m["origin_departure_rate"]["value"] >= 0.8
    assert report["passages_by_source"]["gps"] > 4000  # design doc: 4,268 GPS passages
    assert report["inputs"]["tripupdates"]["corrupt"] == 0
    assert 40 <= m["median_pass_window_s"]["value"] <= 75  # 45 s polling: ~60 s
