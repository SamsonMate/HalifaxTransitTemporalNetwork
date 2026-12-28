from __future__ import annotations

import logging
import threading
from zoneinfo import ZoneInfo

from collector.cli import print_status
from collector.common import atomic_write, next_local_time
from collector.heartbeat import FeedStats, Heartbeat, ping
from collector.manifest import ManifestWriter, read_manifest

TZ = ZoneInfo("America/Halifax")
NOW = 1792000000
GB = 10**9


class FakePost:
    def __init__(self, exc=None):
        self.calls, self.exc = [], exc

    def __call__(self, url, data=None, timeout=None):
        if self.exc:
            raise self.exc
        self.calls.append((url, data.decode()))

        class R:
            status_code = 200

        return R()


def heartbeat(cfg, stats, free=50 * GB, post=None):
    post = post or FakePost()
    hb = Heartbeat(cfg, stats, threading.Event(), now=lambda: NOW, post=post, disk_free=lambda p: free)
    return hb, post


def fresh_stats(cfg, ages=None):
    stats = FeedStats(cfg.feeds)
    for feed in cfg.feeds:
        stats.record(feed, "unchanged", NOW - (ages or {}).get(feed, 10))
    return stats


# 8
def test_heartbeat_ok(make_cfg):
    cfg = make_cfg()
    hb, post = heartbeat(cfg, fresh_stats(cfg))
    ok, _ = hb.check_once()
    assert ok
    assert post.calls[0][0] == "https://hc-ping.com/secret-uuid"
    assert post.calls[0][1].startswith("ok ")


def test_heartbeat_fails_when_one_feed_stale(make_cfg):
    cfg = make_cfg()
    stats = fresh_stats(cfg, ages={"alerts": 301})
    stats.record("alerts", "http_error", NOW - 5)  # failures don't count as success
    hb, post = heartbeat(cfg, stats)
    ok, msg = hb.check_once()
    assert not ok
    url, body = post.calls[0]
    assert url == "https://hc-ping.com/secret-uuid/fail"
    assert "alerts stale" in body and "vehicles stale" not in body


def test_heartbeat_fails_when_feed_never_succeeded(make_cfg):
    cfg = make_cfg()
    stats = FeedStats(cfg.feeds)
    stats.record("vehicles", "saved", NOW)
    stats.record("tripupdates", "saved", NOW)
    hb, post = heartbeat(cfg, stats)
    assert not hb.check_once()[0]
    assert post.calls[0][0].endswith("/fail") and "alerts stale" in post.calls[0][1]


def test_heartbeat_fails_when_a_feed_keeps_sending_the_same_snapshot(make_cfg):
    cfg = make_cfg()
    stats = FeedStats(cfg.feeds)
    # Every fetch succeeds, but each feed's own timestamp is an hour old: fine for alerts only.
    for feed in cfg.feeds:
        stats.record(feed, "unchanged", NOW - 10, NOW - 3600)
    stats.record("tripupdates", "saved", NOW - 5, NOW - 20)
    ok, msg = heartbeat(cfg, stats)[0].check_once()
    assert not ok
    assert "vehicles frozen (same snapshot, 3600s old)" in msg
    assert "tripupdates frozen" not in msg and "alerts frozen" not in msg


def test_unchanged_limit_is_configurable_per_feed(make_cfg):
    feed = {"url": "http://127.0.0.1:9/x", "interval_s": 15}
    cfg = make_cfg(feeds={"vehicles": {**feed, "max_unchanged_s": 7200}, "tripupdates": feed, "alerts": feed})
    assert [f.max_unchanged_s for f in cfg.feeds.values()] == [7200, 900, 72 * 3600]
    stats = FeedStats(cfg.feeds)
    for name in cfg.feeds:
        stats.record(name, "unchanged", NOW, NOW - (7200 if name == "vehicles" else 0))
    hb, _ = heartbeat(cfg, stats)
    assert hb.check_once()[0]
    stats.record("vehicles", "unchanged", NOW, NOW - 7201)
    assert not hb.check_once()[0]


def test_status_reports_a_frozen_feed(make_cfg, capsys):
    cfg = make_cfg()
    mw = ManifestWriter(cfg.archive_root, TZ)
    for feed in cfg.feeds:
        mw.append({"fetch_utc": NOW, "feed": feed, "status": "unchanged", "header_ts": NOW - 60})
    assert print_status(cfg, NOW + 1) == 0
    mw.append({"fetch_utc": NOW + 1, "feed": "vehicles", "status": "unchanged", "header_ts": NOW - 901})
    mw.close()
    assert print_status(cfg, NOW + 1) == 1
    assert "vehicles: frozen, same snapshot for 902s" in capsys.readouterr().out


def test_heartbeat_fails_on_low_disk(make_cfg):
    cfg = make_cfg()
    hb, post = heartbeat(cfg, fresh_stats(cfg), free=int(1.5 * GB))
    assert not hb.check_once()[0]
    assert post.calls[0][0].endswith("/fail") and "low disk" in post.calls[0][1]


def test_heartbeat_disabled_without_url(make_cfg):
    cfg = make_cfg(monitor={"healthcheck_url": ""})
    hb, post = heartbeat(cfg, fresh_stats(cfg))
    hb.check_once()
    assert post.calls == []


def test_ping_never_logs_url(caplog):
    import requests

    with caplog.at_level(logging.DEBUG):
        ok = ping(
            "https://hc-ping.com/secret-uuid",
            "/fail",
            "x",
            FakePost(exc=requests.ConnectionError("Max retries for url https://hc-ping.com/secret-uuid/fail")),
        )
    assert not ok
    assert "secret-uuid" not in caplog.text


def test_daily_summary(make_cfg, caplog):
    cfg = make_cfg()
    mw = ManifestWriter(cfg.archive_root, TZ)
    mw.append({"fetch_utc": NOW, "feed": "vehicles", "status": "saved", "bytes_gz": 700})
    mw.append({"fetch_utc": NOW + 15, "feed": "vehicles", "status": "unchanged"})
    mw.append({"fetch_utc": NOW + 30, "feed": "vehicles", "status": "timeout", "error": "ReadTimeout"})
    mw.close()
    hb, _ = heartbeat(cfg, fresh_stats(cfg))
    with caplog.at_level(logging.INFO):
        line = hb.daily_summary("2026-10-14")
    assert "vehicles: saved=1 unchanged=1 http_error=0 timeout=1 invalid=0 error=0 bytes_saved=700" in line
    assert "alerts: no rows" in line and "free=50.00GB" in line


def test_manifest_concurrent_writers_and_torn_line_recovery(tmp_path):
    mw = ManifestWriter(tmp_path, TZ)

    def writer(feed):
        for i in range(200):
            mw.append({"fetch_utc": NOW + i, "feed": feed, "status": "unchanged", "error": "a,b\nc" * 100})

    threads = [threading.Thread(target=writer, args=(f,)) for f in ("vehicles", "tripupdates", "alerts")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    mw.close()
    path = tmp_path / "2026-10-14" / "manifest.csv"
    rows = read_manifest(path)
    assert len(rows) == 600
    assert all(len(r["error"]) == 200 and "\n" not in r["error"] for r in rows)

    with open(path, "ab") as f:  # simulate a torn write (disk full mid-row)
        f.write(b"1792000999,vehicles,sav")
    mw2 = ManifestWriter(tmp_path, TZ)
    mw2.append({"fetch_utc": NOW + 999, "feed": "alerts", "status": "saved"})
    mw2.close()
    rows = read_manifest(path)
    assert len(rows) == 601 and rows[-1]["feed"] == "alerts"


def test_next_local_time_across_dst_end():
    # 2026-10-31 12:00 ADT -> next local midnight is 2026-11-01 00:00 ADT (03:00Z)
    assert next_local_time(1793458800, TZ, 0, 0) == 1793502000
    # from 2026-11-01 00:00 local the next midnight is 25 hours later (00:00 AST = 04:00Z on 11-02)
    assert next_local_time(1793502000, TZ, 0, 0) == 1793502000 + 25 * 3600
    # 03:30 on DST-end day is after the transition (AST, UTC-4)
    assert next_local_time(1793502000, TZ, 3, 30) == 1793502000 + 4.5 * 3600


def test_atomic_write_cleans_tmp_on_failure(tmp_path):

    target = tmp_path / "x" / "f.bin"
    atomic_write(target, b"ok")
    assert target.read_bytes() == b"ok"
    try:
        atomic_write(target, None)  # type: ignore[arg-type]
    except TypeError:
        pass
    assert target.read_bytes() == b"ok" and not list(target.parent.glob("*.tmp"))
