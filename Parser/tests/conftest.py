"""Synthetic builders: shapes, tracks, GTFS-RT messages, and a tiny static zip + archive."""

from __future__ import annotations

import gzip
import io
import zipfile
from pathlib import Path

import numpy as np
from google.transit import gtfs_realtime_pb2 as gtfs

from parser.io import Projection
from parser.static import Shape
from parser.tracks import Tracks

PROJ = Projection()
TD = gtfs.TripDescriptor
STU = gtfs.TripUpdate.StopTimeUpdate


def shape(*pts) -> Shape:
    return Shape(np.array(pts, dtype=float))


def make_tracks(fixes) -> Tracks:
    """``fixes``: iterable of (vehicle_id, trip_id, t, x, y) in metres."""
    fixes = sorted(fixes, key=lambda f: (f[0], f[2]))
    veh_codes: dict[str, int] = {}
    trip_codes: dict[str, int] = {}
    for v, tr, *_ in fixes:
        veh_codes.setdefault(v, len(veh_codes))
        trip_codes.setdefault(tr, len(trip_codes))
    # Tracks expects arrays sorted by vehicle code, then time.
    fixes.sort(key=lambda f: (veh_codes[f[0]], f[2]))
    return Tracks(
        np.array([veh_codes[f[0]] for f in fixes], dtype=np.int32),
        np.array([trip_codes[f[1]] for f in fixes], dtype=np.int32),
        np.array([f[2] for f in fixes], dtype=np.int64),
        np.array([f[3] for f in fixes], dtype=float),
        np.array([f[4] for f in fixes], dtype=float),
        list(veh_codes),
        list(trip_codes),
        veh_codes,
        trip_codes,
    )


# --------------------------------------------------------------------------- GTFS-RT


def feed(ts: int, entities=()) -> gtfs.FeedMessage:
    m = gtfs.FeedMessage()
    m.header.gtfs_realtime_version = "2.0"
    m.header.incrementality = gtfs.FeedHeader.FULL_DATASET
    m.header.timestamp = ts
    for e in entities:
        m.entity.append(e)
    return m


def tu(
    trip_id: str = "",
    start_date: str = "",
    stops=(),
    vehicle: str = "",
    rel: int = TD.SCHEDULED,
    props_trip_id: str = "",
    props_start_date: str = "",
    entity_id: str | None = None,
    route_id: str = "",
) -> gtfs.FeedEntity:
    """``stops``: (seq, stop_id, arr_time|None, sched_time|None[, skipped])."""
    e = gtfs.FeedEntity()
    e.id = entity_id if entity_id is not None else (trip_id or props_trip_id)
    t = e.trip_update.trip
    if trip_id:
        t.trip_id = trip_id
    if start_date:
        t.start_date = start_date
    if route_id:
        t.route_id = route_id
    t.schedule_relationship = rel
    if vehicle:
        e.trip_update.vehicle.id = vehicle
    if props_trip_id:
        e.trip_update.trip_properties.trip_id = props_trip_id
    if props_start_date:
        e.trip_update.trip_properties.start_date = props_start_date
    for s in stops:
        seq, stop_id, arr, sched = s[:4]
        skipped = len(s) > 4 and s[4]
        u = e.trip_update.stop_time_update.add()
        u.stop_sequence = seq
        u.stop_id = stop_id
        if skipped:
            u.schedule_relationship = STU.SKIPPED
        else:
            if arr is not None:
                u.arrival.time = arr
            if sched is not None:
                u.arrival.scheduled_time = sched
    return e


def vp(vehicle: str, trip_id: str, start_date: str, ts: int, lat: float, lon: float) -> gtfs.FeedEntity:
    e = gtfs.FeedEntity()
    e.id = vehicle
    v = e.vehicle
    v.vehicle.id = vehicle
    v.trip.trip_id = trip_id
    v.trip.start_date = start_date
    v.timestamp = ts
    v.position.latitude = lat
    v.position.longitude = lon
    return e


def xy_to_latlon(x: float, y: float, proj: Projection = PROJ) -> tuple[float, float]:
    import math

    lat = proj.lat0 + y / 110540.0
    lon = proj.lon0 + x / (111320.0 * math.cos(math.radians(proj.lat0)))
    return lat, lon


def write_pb(path: Path, msg: gtfs.FeedMessage) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(msg.SerializeToString()))
    return path


# --------------------------------------------------------------------------- static zip


def static_zip(path: Path, feed_start="20260801", feed_end="20261231", version="TEST_V1",
               trips=None, stops=None, stop_times=None, shapes=None, calendar=None, calendar_dates=None) -> Path:
    """Write a minimal GTFS zip. Tables are lists of row dicts (header from first row)."""
    def csv_text(rows, header):
        buf = io.StringIO()
        buf.write(",".join(header) + "\n")
        for r in rows:
            buf.write(",".join(str(r.get(h, "")) for h in header) + "\n")
        return buf.getvalue()

    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("feed_info.txt", csv_text(
            [{"feed_publisher_name": "T", "feed_start_date": feed_start, "feed_end_date": feed_end,
              "feed_version": version}],
            ["feed_publisher_name", "feed_start_date", "feed_end_date", "feed_version"]))
        zf.writestr("stops.txt", csv_text(stops or [], ["stop_id", "stop_code", "stop_name", "stop_lat", "stop_lon"]))
        zf.writestr("trips.txt", csv_text(trips or [], ["route_id", "service_id", "trip_id", "direction_id", "shape_id"]))
        zf.writestr("stop_times.txt", csv_text(
            stop_times or [], ["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence", "shape_dist_traveled"]))
        zf.writestr("shapes.txt", csv_text(
            shapes or [], ["shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"]))
        zf.writestr("calendar.txt", csv_text(
            calendar or [], ["service_id", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday",
                             "sunday", "start_date", "end_date"]))
        zf.writestr("calendar_dates.txt", csv_text(calendar_dates or [], ["service_id", "date", "exception_type"]))
    return path
