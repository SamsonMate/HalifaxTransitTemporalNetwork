"""Vehicle-day tracks: every fix of service date D, grouped by vehicle, as numpy arrays."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

import numpy as np
from google.transit import gtfs_realtime_pb2 as gtfs

from .io import Projection
from .static import project


class TrackBuilder:
    """Accumulates fixes snapshot by snapshot in small numpy chunks."""

    def __init__(self, service_date: str, proj: Projection):
        self.service_date = service_date
        self.proj = proj
        self.veh_codes: dict[str, int] = {}
        self.trip_codes: dict[str, int] = {}
        self._chunks: list[tuple[np.ndarray, ...]] = []

    def _code(self, table: dict[str, int], key: str) -> int:
        c = table.get(key)
        if c is None:
            c = table[key] = len(table)
        return c

    def add(self, feed: gtfs.FeedMessage, stats: Counter) -> int:
        """Add one snapshot's fixes; returns how many had start_date == D."""
        v_l, tr_l, t_l, lat_l, lon_l = [], [], [], [], []
        sd = self.service_date
        for e in feed.entity:
            if not e.HasField("vehicle"):
                continue
            vp = e.vehicle
            if vp.trip.start_date != sd:
                continue
            vid = vp.vehicle.id
            tid = vp.trip.trip_id
            ts = vp.timestamp
            pos = vp.position
            if not vid or not tid or not ts or not vp.HasField("position") or (pos.latitude == 0 and pos.longitude == 0):
                stats["veh_fixes_incomplete"] += 1
                continue
            v_l.append(self._code(self.veh_codes, vid))
            tr_l.append(self._code(self.trip_codes, tid))
            t_l.append(ts)
            lat_l.append(pos.latitude)
            lon_l.append(pos.longitude)
        if v_l:
            self._chunks.append(
                (
                    np.array(v_l, dtype=np.int32),
                    np.array(tr_l, dtype=np.int32),
                    np.array(t_l, dtype=np.int64),
                    np.array(lat_l, dtype=np.float64),
                    np.array(lon_l, dtype=np.float64),
                )
            )
        stats["veh_fixes_raw"] += len(v_l)
        return len(v_l)

    def build(self, stats: Counter) -> "Tracks":
        if self._chunks:
            veh, trip, t, lat, lon = (np.concatenate(c) for c in zip(*self._chunks))
        else:
            veh = trip = np.empty(0, dtype=np.int32)
            t = np.empty(0, dtype=np.int64)
            lat = lon = np.empty(0)
        self._chunks = []
        # Dedupe on (vehicle, timestamp), keeping the first seen; then sort by vehicle, time.
        order = np.lexsort((t, veh))  # stable: snapshot order breaks ties
        veh, trip, t, lat, lon = veh[order], trip[order], t[order], lat[order], lon[order]
        keep = np.ones(len(t), dtype=bool)
        keep[1:] = (veh[1:] != veh[:-1]) | (t[1:] != t[:-1])
        stats["veh_fixes_duplicate"] += int((~keep).sum())
        veh, trip, t, lat, lon = veh[keep], trip[keep], t[keep], lat[keep], lon[keep]
        x, y = project(lat, lon, self.proj)
        stats["veh_fixes"] = len(t)
        veh_names = [None] * len(self.veh_codes)
        for k, c in self.veh_codes.items():
            veh_names[c] = k
        trip_names = [None] * len(self.trip_codes)
        for k, c in self.trip_codes.items():
            trip_names[c] = k
        return Tracks(veh, trip, t, x, y, veh_names, trip_names, dict(self.veh_codes), dict(self.trip_codes))


@dataclass
class Tracks:
    veh: np.ndarray  # int32 vehicle code, sorted
    trip: np.ndarray  # int32 trip-label code
    t: np.ndarray  # int64 bus report time (UTC epoch)
    x: np.ndarray
    y: np.ndarray
    veh_names: list[str]
    trip_names: list[str]
    veh_codes: dict[str, int]
    trip_codes: dict[str, int]
    _veh_bounds: np.ndarray = field(init=False, repr=False)
    _labelled: dict[int, np.ndarray] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        nv = len(self.veh_names)
        self._veh_bounds = np.searchsorted(self.veh, np.arange(nv + 1), side="left")
        # Global fix indices per trip label, in (vehicle, time) order.
        order = np.argsort(self.trip, kind="stable")
        tr = self.trip[order]
        b = np.flatnonzero(np.r_[True, tr[1:] != tr[:-1], True]) if len(tr) else np.array([0])
        self._labelled = {int(tr[a]): order[a:c] for a, c in zip(b[:-1], b[1:])} if len(tr) else {}

    def __len__(self) -> int:
        return len(self.t)

    def veh_range(self, vcode: int) -> tuple[int, int]:
        return int(self._veh_bounds[vcode]), int(self._veh_bounds[vcode + 1])

    def labelled(self, trip_id: str) -> np.ndarray:
        """Global indices of fixes labelled with ``trip_id`` (all vehicles), time-ordered per vehicle."""
        c = self.trip_codes.get(trip_id)
        if c is None:
            return np.empty(0, dtype=np.int64)
        return self._labelled.get(c, np.empty(0, dtype=np.int64))

    def vehicle_of_labels(self, trip_id: str) -> tuple[int, int]:
        """(vehicle code, number of vehicles) whose fixes carry this label; (-1, 0) if none.

        If several vehicles carry it, the one with the most labelled fixes wins.
        """
        idx = self.labelled(trip_id)
        if not len(idx):
            return -1, 0
        vs, counts = np.unique(self.veh[idx], return_counts=True)
        return int(vs[np.argmax(counts)]), len(vs)

    def run_order(self) -> dict[int, list[tuple[float, str]]]:
        """Per vehicle, its labelled runs as (first labelled fix time, trip_id), sorted."""
        out: dict[int, list[tuple[float, str]]] = {}
        if not len(self.t):
            return out
        # First fix per (vehicle, trip label).
        key = self.veh.astype(np.int64) * (len(self.trip_names) + 1) + self.trip
        order = np.lexsort((self.t, key))
        k = key[order]
        first = np.r_[True, k[1:] != k[:-1]]
        for gi in order[first]:
            out.setdefault(int(self.veh[gi]), []).append((float(self.t[gi]), self.trip_names[int(self.trip[gi])]))
        for v in out:
            out[v].sort()
        return out
