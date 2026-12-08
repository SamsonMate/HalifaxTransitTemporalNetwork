"""Step 1: reduce one trip-updates snapshot to one record per run (trip_id, start_date)."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

from google.transit import gtfs_realtime_pb2 as gtfs

TD = gtfs.TripDescriptor
STU = gtfs.TripUpdate.StopTimeUpdate

REL_SCHEDULED = TD.SCHEDULED
REL_ADDED = TD.ADDED
REL_CANCELED = TD.CANCELED
REL_DUPLICATED = TD.DUPLICATED
STOP_SKIPPED = STU.SKIPPED

_SUFFIX_RE = re.compile(r"_\d+$")


@dataclass(slots=True)
class Record:
    """One run's state in one snapshot.

    ``stops`` maps stop_sequence -> (stop_id, skipped, arr_time, sched_time); the
    times are UTC epoch seconds or None.
    """

    trip_id: str
    has_vehicle: bool
    vehicle_id: str
    trip_rel: int
    base_trip_id: str
    route_id: str
    direction_id: str
    stops: dict[int, tuple[str, bool, int | None, int | None]] = field(default_factory=dict)
    modified: bool = False  # some entity for this run carried a trip modification


def run_key(tu: gtfs.TripUpdate) -> tuple[str, str]:
    """(trip_id, start_date) with the feed's fallbacks for detour and modified-trip copies."""
    t = tu.trip
    tp = tu.trip_properties
    trip_id = t.trip_id or tp.trip_id or t.modified_trip.affected_trip_id
    start = t.start_date or tp.start_date or t.modified_trip.start_date
    return trip_id, start


def base_trip_of(trip_id: str, tu: gtfs.TripUpdate) -> str:
    """Base (static) trip of an extra bus like ``4651058_1``."""
    return tu.trip_properties.trip_id or _SUFFIX_RE.sub("", trip_id)


def _event_time(ev) -> tuple[int | None, int | None]:
    t = ev.time if ev.HasField("time") and ev.time else None
    s = ev.scheduled_time if ev.HasField("scheduled_time") and ev.scheduled_time else None
    return t, s


def _build(tu: gtfs.TripUpdate, trip_id: str) -> Record:
    t = tu.trip
    vid = tu.vehicle.id
    stops: dict[int, tuple[str, bool, int | None, int | None]] = {}
    for u in tu.stop_time_update:
        if not u.HasField("stop_sequence"):
            continue
        skipped = u.schedule_relationship == STOP_SKIPPED
        arr = sched = None
        if not skipped:
            # The feed's own `delay` is never read (often missing).
            if u.HasField("arrival"):
                arr, sched = _event_time(u.arrival)
            if (arr is None or sched is None) and u.HasField("departure"):
                d_arr, d_sched = _event_time(u.departure)
                arr = arr if arr is not None else d_arr
                sched = sched if sched is not None else d_sched
        stops[int(u.stop_sequence)] = (u.stop_id, skipped, arr, sched)
    return Record(
        trip_id=trip_id,
        has_vehicle=bool(vid),
        vehicle_id=vid,
        trip_rel=int(t.schedule_relationship),
        base_trip_id=base_trip_of(trip_id, tu),
        route_id=t.route_id,
        direction_id=str(t.direction_id) if t.HasField("direction_id") else "",
        stops=stops,
    )


def clean_snapshot(feed: gtfs.FeedMessage, service_date: str, stats: Counter) -> dict[str, Record]:
    """One record per run with ``start_date == service_date``, keyed by trip_id.

    Among several entities for a run, one with a vehicle wins; among equals the last
    in file order wins. ADDED/DUPLICATED entities with an empty ``trip.trip_id`` are
    detour copies of an extra bus whose explicit ``_N`` entity carries the same data;
    keyed by ``trip_properties`` they would land on the base scheduled run, so they
    are dropped and counted.
    """
    chosen: dict[str, tuple[int, bool]] = {}  # trip_id -> (entity index, has_vehicle)
    modified: set[str] = set()
    ents = feed.entity
    for i, e in enumerate(ents):
        if not e.HasField("trip_update"):
            continue
        tu = e.trip_update
        trip_id, start = run_key(tu)
        if start != service_date:
            continue
        if not trip_id:
            stats["tu_entities_no_key"] += 1
            continue
        if not tu.trip.trip_id and tu.trip.schedule_relationship in (REL_ADDED, REL_DUPLICATED):
            stats["tu_entities_dropped_keyless_added"] += 1
            continue
        # The feed marks detours and stop closures with a trip modification, or a
        # realtime shape id starting with "v". Checked on every copy, not just the winner.
        if tu.trip.HasField("modified_trip") or tu.trip_properties.shape_id.startswith("v"):
            modified.add(trip_id)
        hv = bool(tu.vehicle.id)
        prev = chosen.get(trip_id)
        if prev is not None:
            stats["tu_entities_deduped"] += 1
            if prev[1] and not hv:
                continue
        chosen[trip_id] = (i, hv)
    out: dict[str, Record] = {}
    for trip_id, (i, _) in chosen.items():
        try:
            out[trip_id] = _build(ents[i].trip_update, trip_id)
            out[trip_id].modified = trip_id in modified
        except Exception:
            stats["tu_entities_unparseable"] += 1
    return out
