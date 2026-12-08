from __future__ import annotations

import logging

import requests

from collector.static import StaticChecker, snapshots

from .conftest import make_static_zip

DAY1 = 1791913600  # 2026-10-13 14:46 local
DAY2 = DAY1 + 86400


def checker(cfg, session, now):
    return StaticChecker(cfg, session=session, now=lambda: now, timeout=(1, 2))


# 6
def test_unchanged_zip_is_not_saved_again(make_cfg, server, session):
    cfg = make_cfg(static={"url": server.set("/gtfs.zip", make_static_zip())})
    r1 = checker(cfg, session, DAY1).check_once()
    assert r1.status == "saved" and r1.path.name == "2026-10-13_google_transit.zip"
    assert r1.feed_info["feed_version"] == "2026_08_August_20260806"
    assert r1.feed_info["feed_end_date"] == "20261129"
    r2 = checker(cfg, session, DAY2).check_once()
    assert r2.status == "unchanged"
    assert [p.name for p in snapshots(cfg.archive_root / "static")] == ["2026-10-13_google_transit.zip"]
    assert not list((cfg.archive_root / "static").glob("*.tmp"))


def test_changed_zip_is_saved_with_download_date(make_cfg, server, session):
    cfg = make_cfg(static={"url": server.set("/gtfs.zip", make_static_zip())})
    checker(cfg, session, DAY1).check_once()
    server.set("/gtfs.zip", make_static_zip(version="2026_11_November", extra="t1,09:00:00,09:00:00,s2,2\n"))
    r = checker(cfg, session, DAY2).check_once()
    assert r.status == "saved"
    assert [p.name for p in snapshots(cfg.archive_root / "static")] == [
        "2026-10-13_google_transit.zip",
        "2026-10-14_google_transit.zip",
    ]


def test_zip_missing_feed_info_is_rejected(make_cfg, server, session):
    cfg = make_cfg(static={"url": server.set("/gtfs.zip", make_static_zip(omit=("feed_info.txt",)))})
    r = checker(cfg, session, DAY1).check_once()
    assert r.status == "failed" and "feed_info.txt" in r.error
    assert not list((cfg.archive_root / "static").iterdir())


def test_non_zip_is_rejected(make_cfg, server, session):
    cfg = make_cfg(static={"url": server.set("/gtfs.zip", b"<html>maintenance</html>")})
    r = checker(cfg, session, DAY1).check_once()
    assert r.status == "failed" and "not a zip" in r.error
    assert not list((cfg.archive_root / "static").iterdir())


def test_https_failure_retries_once_over_http(make_cfg, caplog):
    cfg = make_cfg(static={"url": "https://gtfs.example/static/google_transit.zip"})
    body = make_static_zip()
    calls = []

    class Resp:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def iter_content(self, chunk_size):
            yield body

    class Sess:
        def get(self, url, **kw):
            calls.append(url)
            if url.startswith("https://"):
                raise requests.exceptions.SSLError("bad cert")
            return Resp()

    with caplog.at_level(logging.WARNING):
        r = StaticChecker(cfg, session=Sess(), now=lambda: DAY1).check_once()
    assert r.status == "saved"
    assert calls == ["https://gtfs.example/static/google_transit.zip", "http://gtfs.example/static/google_transit.zip"]
    assert "over HTTP" in caplog.text


def test_expiry_warning(make_cfg, server, session, caplog):
    cfg = make_cfg(static={"url": server.set("/gtfs.zip", make_static_zip(end="20261020"))})
    with caplog.at_level(logging.WARNING):
        checker(cfg, session, DAY1).check_once()
    assert "feed_end_date 20261020 is 7 day(s) away" in caplog.text
