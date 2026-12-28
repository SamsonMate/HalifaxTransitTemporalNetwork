"""Static GTFS: snapshot choice, active runs, scheduled times, shapes in metres, stop positions."""

from __future__ import annotations

import io as _stdio
import logging
import math
import re
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from .io import TZ, Projection, gtfs_date, noon_minus_12h

log = logging.getLogger(__name__)

STATIC_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})_google_transit\.zip$")
UNPLACED_PENALTY = 1e6  # a stop is left unplaceable only when no ordered placement exists
_CHUNK_ELEMS = 250_000  # points x segments per vectorised block (~2 MB per array)


class StaticError(RuntimeError):
    pass


# --------------------------------------------------------------------------- geometry

def project(lat, lon, proj: Projection):
    """Equirectangular projection to metres around (lat0, lon0)."""
    lat = np.asarray(lat, dtype=float)
    lon = np.asarray(lon, dtype=float)
    x = (lon - proj.lon0) * 111320.0 * math.cos(math.radians(proj.lat0))
    y = (lat - proj.lat0) * 110540.0
    return x, y


class Shape:
    """A polyline in metres: points ``P``, segment origins/vectors, cumulative length ``L``."""

    __slots__ = ("P", "A", "D", "len2", "seglen", "L", "length")

    def __init__(self, xy: np.ndarray):
        xy = np.asarray(xy, dtype=float).reshape(-1, 2)
        if len(xy) == 0:
            raise ValueError("empty shape")
        if len(xy) == 1:
            xy = np.vstack([xy, xy])
        self.P = xy
        self.A = xy[:-1]
        self.D = xy[1:] - xy[:-1]
        self.len2 = (self.D**2).sum(axis=1)
        self.seglen = np.sqrt(self.len2)
        self.L = np.concatenate([[0.0], np.cumsum(self.seglen)])
        self.length = float(self.L[-1])

    def candidates(self, xs, ys, radius: float, k: int) -> tuple[np.ndarray, np.ndarray]:
        """Along-shape candidates of each point, as ``(along, off)`` arrays of shape (m, k).

        Each point is projected on every segment (t clamped to [0, 1]). Segments within
        ``radius`` are split into runs of consecutive indices; each run contributes its
        closest point. The best ``k`` by ``off`` are kept, sorted by ``off``; missing
        entries are NaN.
        """
        xs = np.atleast_1d(np.asarray(xs, dtype=float))
        ys = np.atleast_1d(np.asarray(ys, dtype=float))
        m = len(xs)
        along = np.full((m, k), np.nan)
        off = np.full((m, k), np.nan)
        nseg = len(self.len2)
        chunk = max(1, _CHUNK_ELEMS // max(nseg, 1))
        Ax, Ay = self.A[:, 0], self.A[:, 1]
        Dx, Dy = self.D[:, 0], self.D[:, 1]
        safe_len2 = np.where(self.len2 > 0, self.len2, 1.0)
        for s in range(0, m, chunk):
            px = xs[s : s + chunk, None]
            py = ys[s : s + chunk, None]
            rx = px - Ax
            ry = py - Ay
            t = np.clip((rx * Dx + ry * Dy) / safe_len2, 0.0, 1.0)
            t[:, self.len2 <= 0] = 0.0
            o = np.hypot(rx - t * Dx, ry - t * Dy)
            rows, segs = np.nonzero(o <= radius)  # row-major: rows, then segs, ascending
            if len(rows) == 0:
                continue
            ov = o[rows, segs]
            av = self.L[segs] + t[rows, segs] * self.seglen[segs]
            new = np.ones(len(rows), dtype=bool)
            new[1:] = (rows[1:] != rows[:-1]) | (segs[1:] != segs[:-1] + 1)
            rid = np.cumsum(new) - 1
            order = np.lexsort((ov, rid))
            first = np.ones(len(order), dtype=bool)
            first[1:] = rid[order][1:] != rid[order][:-1]
            sel = order[first]
            r_rows, r_off, r_al = rows[sel], ov[sel], av[sel]
            o2 = np.lexsort((r_off, r_rows))
            rr = r_rows[o2]
            rank = np.arange(len(rr)) - np.searchsorted(rr, rr, side="left")
            keep = rank < k
            along[s + rr[keep], rank[keep]] = r_al[o2][keep]
            off[s + rr[keep], rank[keep]] = r_off[o2][keep]
        return along, off


def place_stops(shape: Shape, xs, ys, radius: float, k: int) -> np.ndarray:
    """Along-shape position of each stop (in stop order); NaN = unplaceable.

    Picks one candidate per stop so positions are non-decreasing in stop order and
    the total offset is minimal. A stop with no candidates is unplaceable and does not
    constrain its neighbours. If no ordered placement exists for some stop, it is
    left unplaceable at a large penalty, so the fewest possible stops are dropped.
    """
    along, off = shape.candidates(xs, ys, radius, k)
    n = len(along)
    # Flattened DP states, one per placed (stop, candidate); back = index of the
    # previous placed state, -1 = start.
    flat_al = np.empty(0)
    flat_cost = np.empty(0)
    flat_stop = np.empty(0, dtype=np.int64)
    flat_back = np.empty(0, dtype=np.int64)
    for j in range(n):
        valid = ~np.isnan(off[j])
        a_j = along[j][valid]
        o_j = off[j][valid]
        if len(a_j) == 0:
            continue
        start_cost = UNPLACED_PENALTY * j  # all earlier stops unplaced
        if len(flat_al):
            prev = flat_cost + UNPLACED_PENALTY * (j - flat_stop - 1)
            ok = flat_al[None, :] <= a_j[:, None]
            tot = np.where(ok, prev[None, :], np.inf)
            bi = np.argmin(tot, axis=1)
            bv = tot[np.arange(len(a_j)), bi]
            use_prev = bv < start_cost
            cost = o_j + np.where(use_prev, bv, start_cost)
            back = np.where(use_prev, bi, -1)
        else:
            cost = o_j + start_cost
            back = np.full(len(a_j), -1)
        flat_al = np.concatenate([flat_al, a_j])
        flat_cost = np.concatenate([flat_cost, cost])
        flat_stop = np.concatenate([flat_stop, np.full(len(a_j), j)])
        flat_back = np.concatenate([flat_back, back])
    d = np.full(n, np.nan)
    if not len(flat_al):
        return d
    end = flat_cost + UNPLACED_PENALTY * (n - 1 - flat_stop)
    i = int(np.argmin(end))
    while i >= 0:
        d[flat_stop[i]] = flat_al[i]
        i = int(flat_back[i])
    return d


# --------------------------------------------------------------------------- snapshot choice

def _read_csv(zf: zipfile.ZipFile, name: str, usecols=None) -> pd.DataFrame:
    with zf.open(name) as f:
        df = pd.read_csv(
            _stdio.TextIOWrapper(f, encoding="utf-8-sig"),
            dtype=str,
            keep_default_na=False,
            usecols=usecols,
        )
    df.columns = [c.strip() for c in df.columns]
    for c in df.columns:
        df[c] = df[c].str.strip()
    return df


def _feed_info(path: Path) -> dict:
    with zipfile.ZipFile(path) as zf:
        fi = _read_csv(zf, "feed_info.txt")
    if fi.empty:
        raise StaticError(f"{path.name}: empty feed_info.txt")
    return fi.iloc[0].to_dict()


def select_static(archive: Path, d: date) -> tuple[Path, dict]:
    """Newest ``static/*.zip`` dated <= d whose feed_info covers d."""
    sdir = archive / "static"
    snaps = []
    if sdir.is_dir():
        for p in sdir.iterdir():
            m = STATIC_RE.match(p.name)
            if m and date.fromisoformat(m[1]) <= d:
                snaps.append((m[1], p))
    tried = []
    target = gtfs_date(d)
    for _, p in sorted(snaps, reverse=True):
        try:
            fi = _feed_info(p)
        except Exception as e:
            tried.append(f"{p.name} (unreadable: {e})")
            continue
        start, end = fi.get("feed_start_date", ""), fi.get("feed_end_date", "")
        if start <= target <= end:
            return p, fi
        tried.append(f"{p.name} ({start}-{end})")
    raise StaticError(
        f"no static snapshot covers {d}: "
        + ("; ".join(tried) if tried else f"no {sdir}/YYYY-MM-DD_google_transit.zip dated <= {d}")
    )


# --------------------------------------------------------------------------- static feed

def parse_hms(values: pd.Series) -> np.ndarray:
    """``H:MM:SS`` (leading spaces allowed, hours may exceed 23) to seconds; NaN if blank."""
    s = values.astype(str).str.strip()
    parts = s.str.extract(r"^(\d+):(\d{2}):(\d{2})$")
    h = pd.to_numeric(parts[0], errors="coerce")
    m = pd.to_numeric(parts[1], errors="coerce")
    sec = pd.to_numeric(parts[2], errors="coerce")
    return (h * 3600 + m * 60 + sec).to_numpy(dtype=float)


def secs_of(hms: str) -> int:
    v = parse_hms(pd.Series([hms]))[0]
    if np.isnan(v):
        raise ValueError(f"bad time {hms!r}")
    return int(v)


def sched_utc(d: date, secs) -> np.ndarray | int:
    """Scheduled UTC epoch for the GTFS times of one trip on service date ``d``.

    Noon-minus-12h rule, plus an hour for trips that start at or after 01:00 on the night
    the clocks go back: observed delays (~ +3550 s) show they run by the new wall clock, so 25:30 is the
    second 01:30. The whole trip shifts together, which keeps its runtimes intact.
    """
    base = noon_minus_12h(d)
    first = secs if np.isscalar(secs) else np.min(secs, initial=np.inf, where=~np.isnan(secs))
    if 86400 <= first < np.inf:
        midnight = datetime(d.year, d.month, d.day)
        noon, start = (
            (midnight + timedelta(seconds=float(s))).replace(tzinfo=TZ, fold=1).utcoffset() for s in (43200, first)
        )
        # shortcut: only the autumn change is handled, add spring once there is data to check it against
        base += max(0, int((noon - start).total_seconds()))
    if np.isscalar(secs):
        return base + int(secs)
    return base + np.asarray(secs, dtype=float)


def _slices(keys: np.ndarray) -> dict:
    """{key: (start, end)} for runs of equal keys in a sorted array."""
    if not len(keys):
        return {}
    b = np.flatnonzero(np.r_[True, keys[1:] != keys[:-1], True])
    return {keys[a]: (int(a), int(c)) for a, c in zip(b[:-1], b[1:])}


@dataclass
class TripStops:
    seq: np.ndarray  # int64, ascending
    stop_ids: list[str]
    secs: np.ndarray  # float, NaN when blank


class StaticFeed:
    def __init__(self, path: Path, proj: Projection, stop_radius_m: float, max_candidates: int):
        self.path = path
        self.proj = proj
        self.stop_radius_m = stop_radius_m
        self.max_candidates = max_candidates
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            fi = _read_csv(zf, "feed_info.txt")
            self.version = fi.iloc[0].get("feed_version", "") if not fi.empty else ""
            self.feed_start = fi.iloc[0].get("feed_start_date", "") if not fi.empty else ""
            self.feed_end = fi.iloc[0].get("feed_end_date", "") if not fi.empty else ""
            stops = _read_csv(zf, "stops.txt")
            trips = _read_csv(zf, "trips.txt")
            self.calendar = _read_csv(zf, "calendar.txt") if "calendar.txt" in names else pd.DataFrame()
            self.calendar_dates = (
                _read_csv(zf, "calendar_dates.txt") if "calendar_dates.txt" in names else pd.DataFrame()
            )
            st = _read_csv(zf, "stop_times.txt", usecols=["trip_id", "arrival_time", "stop_id", "stop_sequence"])
            shp = _read_csv(zf, "shapes.txt", usecols=["shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"])

        for c in ("stop_code", "stop_name"):
            if c not in stops:
                stops[c] = ""
        self.stops = stops[["stop_id", "stop_code", "stop_name", "stop_lat", "stop_lon"]].copy()
        lat = pd.to_numeric(self.stops["stop_lat"], errors="coerce").to_numpy()
        lon = pd.to_numeric(self.stops["stop_lon"], errors="coerce").to_numpy()
        x, y = project(lat, lon, proj)
        self._stop_xy = {sid: (float(a), float(b)) for sid, a, b in zip(self.stops["stop_id"], x, y)}

        for c in ("direction_id", "shape_id", "route_id"):
            if c not in trips:
                trips[c] = ""
        self.trips = trips.set_index("trip_id")[["route_id", "service_id", "direction_id", "shape_id"]]
        self.trips = self.trips[~self.trips.index.duplicated(keep="first")]

        st["seq"] = pd.to_numeric(st["stop_sequence"], errors="coerce")
        st = st.dropna(subset=["seq"])
        st["secs"] = parse_hms(st["arrival_time"])
        st = st.sort_values(["trip_id", "seq"], kind="stable").reset_index(drop=True)
        self._st_trip = st["trip_id"].to_numpy()
        self._st_seq = st["seq"].to_numpy(dtype=np.int64)
        self._st_stop = st["stop_id"].to_numpy()
        self._st_secs = st["secs"].to_numpy(dtype=float)
        self._trip_slice = _slices(self._st_trip)

        shp["seqn"] = pd.to_numeric(shp["shape_pt_sequence"], errors="coerce")
        shp = shp.sort_values(["shape_id", "seqn"], kind="stable").reset_index(drop=True)
        sx, sy = project(
            pd.to_numeric(shp["shape_pt_lat"], errors="coerce").to_numpy(),
            pd.to_numeric(shp["shape_pt_lon"], errors="coerce").to_numpy(),
            proj,
        )
        self._shp_xy = np.column_stack([sx, sy])
        self._shape_slice = _slices(shp["shape_id"].to_numpy())
        self._shape_cache: dict[str, Shape | None] = {}
        self._pattern_cache: dict[tuple, np.ndarray] = {}

    # -- calendar
    def active_services(self, d: date) -> set[str]:
        ds = gtfs_date(d)
        wd = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")[d.weekday()]
        active: set[str] = set()
        cal = self.calendar
        if not cal.empty:
            m = (cal[wd] == "1") & (cal["start_date"] <= ds) & (ds <= cal["end_date"])
            active |= set(cal.loc[m, "service_id"])
        cd = self.calendar_dates
        if not cd.empty:
            today = cd[cd["date"] == ds]
            active |= set(today.loc[today["exception_type"] == "1", "service_id"])
            active -= set(today.loc[today["exception_type"] == "2", "service_id"])
        return active

    def active_trips(self, d: date) -> list[str]:
        svc = self.active_services(d)
        return sorted(self.trips.index[self.trips["service_id"].isin(svc)])

    # -- lookups
    def has_trip(self, trip_id: str) -> bool:
        return trip_id in self.trips.index

    def trip_info(self, trip_id: str) -> dict:
        r = self.trips.loc[trip_id]
        return {"route_id": r["route_id"], "direction_id": r["direction_id"], "shape_id": r["shape_id"]}

    def trip_stops(self, trip_id: str) -> TripStops | None:
        sl = self._trip_slice.get(trip_id)
        if sl is None:
            return None
        a, b = sl
        return TripStops(self._st_seq[a:b].copy(), list(self._st_stop[a:b]), self._st_secs[a:b].copy())

    def stop_xy(self, stop_ids) -> tuple[np.ndarray, np.ndarray]:
        xy = np.array([self._stop_xy.get(s, (np.nan, np.nan)) for s in stop_ids], dtype=float).reshape(-1, 2)
        return xy[:, 0], xy[:, 1]

    def shape(self, shape_id: str) -> Shape | None:
        if shape_id in self._shape_cache:
            return self._shape_cache[shape_id]
        sl = self._shape_slice.get(shape_id)
        shape = None
        if sl is not None:
            xy = self._shp_xy[sl[0] : sl[1]]
            xy = xy[~np.isnan(xy).any(axis=1)]
            if len(xy):
                shape = Shape(xy)
        self._shape_cache[shape_id] = shape
        return shape

    def place(self, shape_id: str, stop_ids: list[str]) -> np.ndarray:
        """Cached stop positions ``d_stop`` for a (shape, ordered stop list) pattern."""
        key = (shape_id, tuple(stop_ids))
        d = self._pattern_cache.get(key)
        if d is None:
            shape = self.shape(shape_id)
            if shape is None:
                d = np.full(len(stop_ids), np.nan)
            else:
                xs, ys = self.stop_xy(stop_ids)
                d = place_stops(shape, xs, ys, self.stop_radius_m, self.max_candidates)
            self._pattern_cache[key] = d
        return d

    def nodes(self):
        """Rows for ``nodes_stops.csv``."""
        for r in self.stops.itertuples(index=False):
            yield {
                "stop_id": r.stop_id,
                "stop_code": r.stop_code,
                "stop_name": r.stop_name,
                "stop_lat": r.stop_lat,
                "stop_lon": r.stop_lon,
                "schedule_version": self.version,
            }
