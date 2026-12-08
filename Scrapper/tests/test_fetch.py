from __future__ import annotations

import gzip
import threading
import time
from zoneinfo import ZoneInfo

import pytest

from collector.common import local_date
from collector.fetch import FeedFetcher, run_on_schedule
from collector.heartbeat import FeedStats
from collector.manifest import FIELDS, ManifestWriter, read_manifest

from .conftest import make_feed

TZ = ZoneInfo("America/Halifax")
NOW = 1792000000  # 2026-10-14 14:46 local


def fetcher(tmp_path, url, session, now=lambda: NOW, **kw):
    root = tmp_path / "archive"
    mw = ManifestWriter(root, TZ)
    return FeedFetcher("vehicles", url, 15, root, TZ, mw, FeedStats(["vehicles"]), session=session, now=now, **kw)


def all_files(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


# 1
def test_valid_feed_saved_atomically_and_roundtrips(tmp_path, server, session):
    body = make_feed()
    f = fetcher(tmp_path, server.set("/v", body), session)
    row = f.tick()
    assert row["status"] == "saved"
    assert row["http_status"] == 200 and row["bytes_raw"] == len(body)
    assert row["header_ts"] == 1792000000 and row["entities"] == 2
    day = local_date(NOW, TZ)
    path = f.root / day / "vehicles" / f"vehicles_{NOW}.pb.gz"
    assert path.exists()
    assert gzip.decompress(path.read_bytes()) == body
    assert row["bytes_gz"] == path.stat().st_size
    assert not list(f.root.rglob("*.tmp"))
    rows = read_manifest(f.root / day / "manifest.csv")
    assert len(rows) == 1 and rows[0]["status"] == "saved"
    assert (f.root / day / "manifest.csv").read_text().splitlines()[0] == ",".join(FIELDS)


# 2
def test_identical_body_is_unchanged(tmp_path, server, session):
    clock = iter([NOW, NOW + 15, NOW + 30])
    f = fetcher(tmp_path, server.set("/v", make_feed()), session, now=lambda: next(clock))
    assert f.tick()["status"] == "saved"
    r2 = f.tick()
    assert r2["status"] == "unchanged" and r2["header_ts"] == 1792000000 and r2["entities"] == 2
    assert len(list(f.root.rglob("*.pb.gz"))) == 1
    server.set("/v", make_feed(ts=1792000030))
    assert f.tick()["status"] == "saved"
    assert len(list(f.root.rglob("*.pb.gz"))) == 2
    statuses = [r["status"] for r in read_manifest(f.root / local_date(NOW, TZ) / "manifest.csv")]
    assert statuses == ["saved", "unchanged", "saved"]


def test_first_fetch_of_new_local_day_is_saved_even_if_unchanged(tmp_path, server, session):
    # 23:59:50 and 00:00:05 local on either side of midnight 2026-10-15 -> 2026-10-16 (ADT, UTC-3)
    t1 = 1792119590  # 2026-10-16T02:59:50Z
    clock = iter([t1, t1 + 15])
    f = fetcher(tmp_path, server.set("/v", make_feed()), session, now=lambda: next(clock))
    assert f.tick()["status"] == "saved"
    assert f.tick()["status"] == "saved"
    assert (f.root / "2026-10-15" / "vehicles").is_dir() and (f.root / "2026-10-16" / "vehicles").is_dir()
    assert len(read_manifest(f.root / "2026-10-15" / "manifest.csv")) == 1
    assert len(read_manifest(f.root / "2026-10-16" / "manifest.csv")) == 1


# 3
@pytest.mark.parametrize(
    "body,expect_error",
    [
        (b"<html><body>Service Unavailable</body></html>", ""),
        (b"", "missing header.timestamp"),
        (make_feed(ts=0), "missing header.timestamp"),
    ],
)
def test_invalid_bodies_not_saved(tmp_path, server, session, body, expect_error):
    f = fetcher(tmp_path, server.set("/v", body), session)
    row = f.tick()
    assert row["status"] == "invalid"
    assert expect_error in row["error"]
    assert not list(f.root.rglob("*.pb.gz"))


def test_http_503_is_http_error(tmp_path, server, session):
    f = fetcher(tmp_path, server.set("/v", b"busy", status=503), session)
    row = f.tick()
    assert row["status"] == "http_error" and row["http_status"] == 503
    assert not list(f.root.rglob("*.pb.gz"))


def test_unresponsive_server_times_out_within_read_timeout(tmp_path, server, session):
    url = server.set("/v", make_feed(), delay=30)
    f = fetcher(tmp_path, url, session, timeout=(1, 0.5))
    t = time.monotonic()
    row = f.tick()
    assert row["status"] == "timeout"
    assert time.monotonic() - t < 2
    assert row["elapsed_ms"] < 2000


def test_connection_refused_is_error(tmp_path, session):
    f = fetcher(tmp_path, "http://127.0.0.1:9/v", session, timeout=(1, 1))
    row = f.tick()
    assert row["status"] in ("error", "timeout")
    assert row["error"] and len(row["error"]) <= 200


def test_write_failure_is_error_and_retried(tmp_path, server, session, monkeypatch):
    import collector.fetch as fetch_mod

    f = fetcher(tmp_path, server.set("/v", make_feed()), session)

    def boom(path, data):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(fetch_mod, "atomic_write", boom)
    row = f.tick()
    assert row["status"] == "error" and "No space left" in row["error"]
    monkeypatch.undo()
    assert f.tick()["status"] == "saved"  # same body, but last save failed -> saved now


# 4
def test_folder_date_is_local_date():
    assert local_date(1793511000, TZ) == "2026-11-01"  # 2026-11-01T05:30:00Z
    assert local_date(1792117800, TZ) == "2026-10-15"  # 2026-10-16T02:30:00Z


@pytest.mark.parametrize("epoch,day", [(1793511000, "2026-11-01"), (1792117800, "2026-10-15")])
def test_saved_file_lands_in_local_date_folder(tmp_path, server, session, epoch, day):
    f = fetcher(tmp_path, server.set("/v", make_feed()), session, now=lambda: epoch)
    f.tick()
    assert all_files(f.root) == sorted([f"{day}/manifest.csv", f"{day}/vehicles/vehicles_{epoch}.pb.gz"])


# 5
class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def wait(self, dt):
        self.t += dt
        return False


def test_cadence_skips_missed_slots_after_stall():
    clock = FakeClock()
    stop = threading.Event()
    ticks, skipped = [], []

    def tick():
        ticks.append(clock.t - 1000)
        if len(ticks) == 2:
            clock.t += 50  # stall
        if len(ticks) == 5:
            stop.set()

    run_on_schedule(15, tick, stop, clock=clock, wait=clock.wait, on_skip=skipped.append)
    # slot 15 stalls until 65 -> slots 30, 45, 60 skipped -> next is 75, no burst
    assert ticks == [0, 15, 75, 90, 105]
    assert skipped == [3]


def test_cadence_does_not_drift():
    clock = FakeClock()
    stop = threading.Event()
    ticks = []

    def tick():
        ticks.append(clock.t - 1000)
        clock.t += 3.7  # every fetch takes time
        if len(ticks) == 4:
            stop.set()

    run_on_schedule(45, tick, stop, clock=clock, wait=clock.wait)
    assert ticks == [0, 45, 90, 135]


def test_stop_event_ends_schedule_promptly():
    stop = threading.Event()
    calls = []
    t = threading.Thread(target=run_on_schedule, args=(3600, lambda: calls.append(1), stop))
    t.start()
    time.sleep(0.1)
    stop.set()
    t.join(2)
    assert not t.is_alive() and calls == [1]
