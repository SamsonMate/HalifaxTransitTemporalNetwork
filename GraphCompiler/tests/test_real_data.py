"""Compile the real reference day. Skipped unless PARSED_ROOT points at the parser output."""

import os
from pathlib import Path

import numpy as np
import pytest

from transitnet.alerts import alert_flags, prepare_alerts
from transitnet.cli import main
from transitnet.load import load_events
from transitnet.schema import ALERT_REQUIRED, read_csv
from transitnet.validate import chaining

DAY = "2026-10-20"
PARSED_ROOT = os.environ.get("PARSED_ROOT")
pytestmark = pytest.mark.skipif(not PARSED_ROOT or not (Path(PARSED_ROOT) / DAY).is_dir(),
                                reason="set PARSED_ROOT to the folder holding 2026-10-20")


@pytest.fixture(scope="module")
def events(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("real")
    cfg = tmp / "compiler.toml"
    cfg.write_text(f'parsed_root = "{Path(PARSED_ROOT).as_posix()}"\n'
                   f'network_root = "{(tmp / "network").as_posix()}"\n', encoding="utf-8")
    assert main(["compile", "--config", str(cfg), "--dates", DAY, "--to", DAY]) == 0
    return load_events(tmp / "network")


def test_reference_counts(events):
    assert len(events) == 132_214
    assert events["flag_weight_mismatch"].sum() == 0
    assert events["flag_unknown_stop"].sum() == 29
    assert events["flag_nonpositive_duration"].sum() == 212
    assert events["flag_extreme_weight"].sum() == 26
    assert events["flag_bridges_skipped"].sum() == 2_816
    assert events["flag_feed_schedule"].sum() == 1_305
    assert events["weight"].median() == -3


def test_chaining(events):
    pairs, breaks = chaining(events)
    assert (pairs - breaks) / pairs >= 0.999


def test_nonpositive_all_have_tu_final_end(events):
    nonpos = events[events["flag_nonpositive_duration"]]
    tu = (nonpos["pass_source_from"] == "tu_final") | (nonpos["pass_source_to"] == "tu_final")
    assert tu.all()


def test_alert_windows_are_intersections(events):
    """The spec's check was "no route is alerted on every event". On 2026-10-20 six routes
    (64, 192, 194, 196, 330A, 330B) legitimately are: each has a route-wide DETOUR alert that
    was in the feed all day. So instead: a fully-alerted route must be covered by a route-wide
    alert's *intersection* window, and the overall share must be below the union-window share.
    """
    raw = prepare_alerts(read_csv(Path(PARSED_ROOT) / DAY / "alerts.csv", ALERT_REQUIRED))
    route_wide = raw[raw["route_id"].notna() & raw["stop_id"].isna() & raw["trip_id"].isna()]
    span = events.groupby("route_id").agg(alerted=("alert_any", "mean"),
                                          t0=("t_start", "min"), t1=("t_end", "max"))
    for route, row in span[span["alerted"] == 1.0].iterrows():
        rw = route_wide[route_wide["route_id"] == route]
        assert ((rw["lo"] <= row["t0"]) & (rw["hi"] >= row["t1"])).any(), route

    union = raw.assign(lo=-np.inf, hi=np.inf)
    union_any, _, _ = alert_flags(events, union)
    assert events["alert_any"].mean() < union_any.mean()
