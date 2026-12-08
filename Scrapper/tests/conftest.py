from __future__ import annotations

import io
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import requests
from google.transit import gtfs_realtime_pb2

from collector.config import parse_config


class FeedServer:
    """Local HTTP server serving canned bytes per path."""

    def __init__(self):
        self.routes: dict[str, tuple[int, bytes, float]] = {}
        self.release = threading.Event()
        self.hits: dict[str, int] = {}
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.hits[self.path] = outer.hits.get(self.path, 0) + 1
                status, body, delay = outer.routes.get(self.path, (404, b"not found", 0))
                if delay:
                    outer.release.wait(delay)  # "never responds" until teardown
                    if outer.release.is_set():
                        return
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.httpd.server_port}{path}"

    def set(self, path: str, body: bytes, status: int = 200, delay: float = 0) -> str:
        self.routes[path] = (status, body, delay)
        return self.url(path)

    def close(self):
        self.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server():
    s = FeedServer()
    yield s
    s.close()


@pytest.fixture
def session():
    s = requests.Session()
    s.trust_env = False  # ignore any proxy env vars
    return s


def make_feed(ts: int = 1792000000, n_entities: int = 2, tag: str = "") -> bytes:
    msg = gtfs_realtime_pb2.FeedMessage()
    msg.header.gtfs_realtime_version = "2.0"
    msg.header.timestamp = ts
    for i in range(n_entities):
        e = msg.entity.add()
        e.id = f"{tag}{i}"
        e.vehicle.vehicle.id = f"bus{i}"
        e.vehicle.position.latitude = 44.65
        e.vehicle.position.longitude = -63.58
    return msg.SerializeToString()


def make_static_zip(version: str = "2026_08_August_20260806", end: str = "20261129", omit: tuple = (), extra: str = "") -> bytes:
    files = {
        "feed_info.txt": f"feed_publisher_name,feed_version,feed_start_date,feed_end_date\nHRM,{version},20260806,{end}\n",
        "stop_times.txt": "trip_id,arrival_time,departure_time,stop_id,stop_sequence\nt1,08:00:00,08:00:00,s1,1\n" + extra,
        "trips.txt": "route_id,service_id,trip_id\nr1,wk,t1\n",
        "shapes.txt": "shape_id,shape_pt_lat,shape_pt_lon,shape_pt_sequence\nsh1,44.6,-63.5,1\n",
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in files.items():
            if name not in omit:
                z.writestr(name, text)
    return buf.getvalue()


@pytest.fixture
def make_cfg(tmp_path: Path):
    def _make(**overrides):
        data = {
            "archive_root": str(tmp_path / "archive"),
            "timezone": "America/Halifax",
            "user_agent": "halifax-transit-delay-research/1.0",
            "feeds": {
                "vehicles": {"url": "http://127.0.0.1:9/v", "interval_s": 15},
                "tripupdates": {"url": "http://127.0.0.1:9/t", "interval_s": 45},
                "alerts": {"url": "http://127.0.0.1:9/a", "interval_s": 45},
            },
            "static": {"url": "http://127.0.0.1:9/static.zip", "check_at": "03:30"},
            "monitor": {"healthcheck_url": "https://hc-ping.com/secret-uuid", "period_s": 300, "min_free_gb": 2},
            "upload": {"container_url": "https://acct.blob.core.windows.net/cont", "retention_days": 7},
        }
        for k, v in overrides.items():
            if isinstance(v, dict) and isinstance(data.get(k), dict):
                data[k] = {**data[k], **v}
            else:
                data[k] = v
        return parse_config(data)

    return _make
