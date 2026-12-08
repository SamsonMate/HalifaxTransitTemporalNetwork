"""Run the real ``python -m collector run`` process against the local server, then SIGTERM it."""

from __future__ import annotations

import gzip
import signal
import subprocess
import sys
import time
from pathlib import Path

from collector.manifest import read_manifest

from .conftest import make_feed, make_static_zip

ROOT = Path(__file__).resolve().parent.parent


def test_run_then_sigterm_exits_zero_with_contract_layout(tmp_path, server):
    archive = tmp_path / "archive"
    v = server.set("/v", make_feed(n_entities=3))
    t = server.set("/t", make_feed(n_entities=5))
    a = server.set("/a", b"<html>oops</html>")
    z = server.set("/gtfs.zip", make_static_zip())
    cfg = tmp_path / "collector.toml"
    cfg.write_text(
        f"""
archive_root = "{archive}"
timezone = "America/Halifax"
user_agent = "halifax-transit-delay-research/1.0"
[feeds.vehicles]
url = "{v}"
interval_s = 0.5
[feeds.tripupdates]
url = "{t}"
interval_s = 1
[feeds.alerts]
url = "{a}"
interval_s = 1
[static]
url = "{z}"
check_at = "03:30"
[monitor]
healthcheck_url = ""
[upload]
container_url = ""
"""
    )
    env = {"PATH": "/usr/bin:/bin", "NO_PROXY": "*", "PYTHONPATH": str(ROOT)}
    proc = subprocess.Popen(
        [sys.executable, "-m", "collector", "run", "--config", str(cfg)],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    time.sleep(3)
    proc.send_signal(signal.SIGTERM)
    out, _ = proc.communicate(timeout=30)
    assert proc.returncode == 0, out
    assert "received SIGTERM" in out and "collector stopped" in out

    days = [d for d in archive.iterdir() if d.name[:2] == "20"]
    assert len(days) == 1
    day = days[0]
    rows = read_manifest(day / "manifest.csv")
    by_feed = {f: [r for r in rows if r["feed"] == f] for f in ("vehicles", "tripupdates", "alerts")}
    assert len(by_feed["vehicles"]) >= 4
    assert by_feed["vehicles"][0]["status"] == "saved"
    assert {r["status"] for r in by_feed["vehicles"][1:]} == {"unchanged"}
    assert {r["status"] for r in by_feed["alerts"]} == {"invalid"}
    assert not (day / "alerts").exists()
    (vfile,) = (day / "vehicles").iterdir()
    assert vfile.name == f"vehicles_{by_feed['vehicles'][0]['fetch_utc']}.pb.gz"
    assert gzip.decompress(vfile.read_bytes()) == make_feed(n_entities=3)
    assert len(list((day / "tripupdates").glob("tripupdates_*.pb.gz"))) == 1
    assert len(list((archive / "static").glob("*_google_transit.zip"))) == 1
    assert not list(archive.rglob("*.tmp"))

    st = subprocess.run(
        [sys.executable, "-m", "collector", "status", "--config", str(cfg)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert "vehicles" in st.stdout and "free disk" in st.stdout
    assert st.returncode == 1  # alerts has never succeeded
