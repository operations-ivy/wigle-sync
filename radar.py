"""Data for the drive replay and the console's Almanac: where and when recent
drives found networks.

Data comes from WiGLE, not the Pi: each finished upload has a KML of the
networks it located (/file/kml/<transid>). An upload never changes once
processed, so each KML is fetched once and kept.

- The newest RADAR_UPLOADS local uploads ("drives") are kept in full: position,
  time and type for each network, plus whether this is the first drive (of
  those held here) that saw it.
- Uploads that reach more than TRIP_KM from home are trips (a road trip
  splits into many uploads). Those among the newest RADAR_UPLOADS +
  TRIP_UPLOADS are kept in full too, so a trip doesn't push the local
  drives out, and the page joins each run of them into one trip with its
  stops. Older trips are dropped: far from home, they'd draw no streets.
- Up to GHOST_UPLOADS older local uploads are kept only as coarse positions,
  for the faint streets under the replay: networks line the roads, so years
  of drives draw the street grid without a map. They're fetched a few
  per refresh, to go easy on WiGLE's API.

Wi-Fi network names (SSIDs) reach the page, for its journal of what a drive
heard: the page is internal (*.brick resolves to a LAN address), and each name
is sent once, as an entry in the page's name table. Other kinds' names (BLE
and Bluetooth: mostly device models) never leave parse_kml. Network IDs are
only used to tell repeat sightings from first ones, as an in-memory hash, and
never leave this module. Positions leave as metres from the centre, never as
coordinates.

The centre is home: RADAR_CENTER ("lat,lon", from the wigle-sync Secret) when
set, otherwise estimated from where the uploads' middles cluster (drives
start and end at home, trips are spread far apart).

The page's JSON is built once per refresh and kept gzipped: building it on
request OOM-killed a 192Mi pod (2026-10-30).
"""

from __future__ import annotations

import gzip
import hashlib
import html
import itertools
import json
import math
import os
import re
import statistics
import sys
import threading
import time
from collections import Counter
from datetime import datetime
from typing import Any

import brick_observe
import requests

import console_metrics
from wigle_client import WIGLE_API_URL

log = brick_observe.get_logger(__name__)

RADAR_UPLOADS = int(os.environ.get("RADAR_UPLOADS", "12"))
GHOST_UPLOADS = int(os.environ.get("GHOST_UPLOADS", "60"))
# Newer trip uploads than this many are kept in full on top of RADAR_UPLOADS.
TRIP_UPLOADS = int(os.environ.get("RADAR_TRIP_UPLOADS", "16"))
# An upload is a trip when most of it lies farther than this from home.
TRIP_KM = float(os.environ.get("RADAR_TRIP_KM", "50"))
# A gap between a trip's uploads longer than this is a stop, and plays as
# STOP_PAUSE_S instead of its real length.
STOP_S = 1800
STOP_PAUSE_S = 60
# Home is estimated on a grid this many degrees wide (about 5 km).
HOME_CELL_DEG = 0.05
# New KMLs fetched per refresh beyond the recent drives, so filling the ghost
# layer takes a few refreshes instead of one burst against WiGLE.
FETCHES_PER_REFRESH = int(os.environ.get("RADAR_FETCHES_PER_REFRESH", "5"))
# The page's first view holds this share of the contacts.
VIEW_SHARE = 0.95
# How far an upload reaches is this share of its positions' distances, so a
# stray far fix doesn't make a trip.
REACH_SHARE = 0.98
# The ghost layer is quantised to cells this wide.
GHOST_CELL_M = 25
# A gap this long in a drive's timestamps is a clock step, not a stop: brick69
# has no RTC and has started days behind (wigle-sync#44 fixed that for new
# drives). The drive's time is its largest unbroken run.
CLOCK_GAP_S = 6 * 3600
KINDS = ("wifi", "ble", "bt")
EARTH_M = 6371000

_PLACEMARK = re.compile(r"<Placemark>(.*?)</Placemark>", re.S)
_COORDS = re.compile(r"<coordinates>\s*([-\d.]+),([-\d.]+)")
_TIME = re.compile(r"Time:\s*(?:</b>)?\s*([0-9T:.+-]+)")
_TYPE = re.compile(r"Type:\s*(?:</b>)?\s*([A-Za-z]+)")
_NETID = re.compile(r"Network ID:\s*(?:<b>)?\s*([^<\s]+)")
_NAME = re.compile(r"<name>(.*?)</name>", re.S)
_TRANSID_DATE = re.compile(r"^(\d{4})(\d{2})(\d{2})-")


def _key(netid: str) -> int:
    """A network's identity for spotting repeats, without keeping the ID."""
    return int.from_bytes(hashlib.blake2b(netid.lower().encode(), digest_size=8).digest(), "big")


def parse_kml(text: str) -> list[tuple[float, float, float, str, int, str]]:
    """(lat, lon, seen epoch seconds, type, key, name) for each located
    network. The name is kept for Wi-Fi only ("" for other kinds), interned:
    one name is shared by many networks and drives."""
    out = []
    for body in _PLACEMARK.findall(text):
        coords = _COORDS.search(body)
        if not coords:
            continue
        desc = html.unescape(body)
        seen, kind, netid = _TIME.search(desc), _TYPE.search(desc), _NETID.search(desc)
        try:
            lon, lat = float(coords.group(1)), float(coords.group(2))
            when = datetime.fromisoformat(seen.group(1)).timestamp() if seen else 0.0
        except ValueError:
            continue
        key = _key(netid.group(1)) if netid else _key(f"{lat:.5f},{lon:.5f}")
        kind_name = (kind.group(1) if kind else "wifi").lower()
        name = ""
        if kind_name == "wifi" and (m := _NAME.search(body)):
            name = sys.intern(html.unescape(m.group(1)).strip())
        out.append((round(lat, 5), round(lon, 5), when, kind_name, key, name))
    return out


def parse_center(text: str) -> tuple[float, float] | None:
    try:
        lat, lon = (float(v) for v in text.split(","))
    except ValueError:
        return None
    return (lat, lon) if -90 <= lat <= 90 and -180 <= lon <= 180 else None


def drive_date(transid: str) -> str:
    """WiGLE's transids start with the upload date: 20261009-01234 -> 2026-10-09."""
    m = _TRANSID_DATE.match(transid)
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else ""


def _metres(lat: float, lon: float, lat0: float, lon0: float) -> tuple[int, int]:
    """East and north of the centre (radians), in whole metres."""
    la, lo = math.radians(lat), math.radians(lon)
    return round((lo - lon0) * math.cos((la + lat0) / 2) * EARTH_M), round((la - lat0) * EARTH_M)


def main_run(times: list[float]) -> tuple[float, float]:
    """The first and last of the largest run of sorted times with no clock gap."""
    if not times:
        return 0.0, 0.0
    runs, first = [], 0
    for i in range(1, len(times)):
        if times[i] - times[i - 1] > CLOCK_GAP_S:
            runs.append((i - first, first, i - 1))
            first = i
    runs.append((len(times) - first, first, len(times) - 1))
    _, a, b = max(runs)
    return times[a], times[b]


def drive_columns(
    points, firsts: set[int], center: tuple[float, float], names: dict[str, int] | None = None
) -> tuple[dict[str, Any], dict[str, list]]:
    """One drive's summary and its points as columns: x, y (metres from the
    centre), t (seconds from the drive's start), k (index into KINDS), n (new),
    s (the Wi-Fi name's index in `names`, which grows as new names turn up;
    -1 for other kinds and unnamed points)."""
    names = {} if names is None else names
    lat0, lon0 = map(math.radians, center)
    start, end = main_run(sorted(p[2] for p in points if p[2]))
    cols: dict[str, list] = {"x": [], "y": [], "t": [], "k": [], "n": [], "s": []}
    kinds = dict.fromkeys(KINDS, 0)
    # Clamped times included, so the page can bisect on t.
    for lat, lon, seen, kind, key, name in sorted(points, key=lambda p: min(max(p[2], start), end)):
        x, y = _metres(lat, lon, lat0, lon0)
        kind = kind if kind in kinds else "wifi"
        kinds[kind] += 1
        cols["x"].append(x)
        cols["y"].append(y)
        cols["t"].append(round(min(max(0.0, seen - start), end - start)) if seen else 0)
        cols["k"].append(KINDS.index(kind))
        cols["n"].append(int(key in firsts))
        cols["s"].append(names.setdefault(name, len(names)) if name and kind == "wifi" else -1)
    return {"start": round(start), "end": round(end), "kinds": kinds}, cols


def ghost_cells(cells, center: tuple[float, float]) -> list[int]:
    """Older drives' positions as unique cells, flat: [x, y, x, y, ...] metres."""
    lat0, lon0 = map(math.radians, center)
    seen = set()
    for lat, lon in cells:
        x, y = _metres(lat, lon, lat0, lon0)
        seen.add((round(x / GHOST_CELL_M) * GHOST_CELL_M, round(y / GHOST_CELL_M) * GHOST_CELL_M))
    return [v for cell in sorted(seen) for v in cell]


def _cells(points) -> set[tuple[float, float]]:
    """An upload's positions at about 11 m, as the ghost layer keeps them."""
    return {(round(p[0], 4), round(p[1], 4)) for p in points}


def _middle(positions) -> tuple[float, float]:
    """The median latitude and longitude of (lat, lon) pairs."""
    lats, lons = zip(*positions, strict=True)
    return statistics.median(lats), statistics.median(lons)


def reach_m(positions, center: tuple[float, float]) -> float:
    """How far an upload reaches from the centre, in metres: the REACH_SHARE
    percentile of its positions' distances."""
    lat0, lon0 = map(math.radians, center)
    dists = sorted(math.hypot(*_metres(p[0], p[1], lat0, lon0)) for p in positions)
    return dists[int(REACH_SHARE * (len(dists) - 1))] if dists else 0.0


def is_trip(positions, center: tuple[float, float]) -> bool:
    return reach_m(positions, center) > TRIP_KM * 1000


def home_estimate(middles: list[tuple[float, float]]) -> tuple[float, float] | None:
    """Home, from each upload's middle: local drives cluster around it and a
    trip's uploads spread out, so take the busiest grid cell (with its
    neighbours, so a home on a cell edge isn't split) and the median there."""
    if not middles:
        return None

    def cell(p):
        return math.floor(p[0] / HOME_CELL_DEG), math.floor(p[1] / HOME_CELL_DEG)

    def near(a, b):
        return abs(a[0] - b[0]) <= 1 and abs(a[1] - b[1]) <= 1

    votes = Counter(cell(p) for p in middles)
    best = max(votes, key=lambda c: (sum(n for o, n in votes.items() if near(c, o)), votes[c]))
    return _middle(p for p in middles if near(cell(p), best))


def trip_timeline(spans: list[tuple[int, int]]) -> tuple[list[int], list[dict[str, int]], int]:
    """A trip's uploads (start, end), oldest first, on one clock: where each
    starts, the stops (a gap over STOP_S plays as STOP_PAUSE_S; "at" is where
    it starts, "s" its real length), and the whole length, in seconds."""
    offsets, stops, at, last_end = [], [], 0, None
    for start, end in spans:
        if last_end is not None:
            gap = max(0, start - last_end)
            if gap > STOP_S:
                stops.append({"at": at, "s": gap})
                gap = STOP_PAUSE_S
            at += gap
        offsets.append(at)
        at += max(0, end - start)
        last_end = end
    return offsets, stops, at


def trip_runs(chron: list[str], trips: set[str], spans: dict[str, tuple[int, int]]) -> list[list[str]]:
    """The trips: each run of trip uploads in `chron` (every kept upload,
    oldest first). A local upload in between ends a trip (home again),
    unless it carries on from the trip with no stop, like the last miles
    home: then it's part of it. `spans` has (start, end) of the uploads
    held in full; ghosts never join. Each pass extends from uploads it has
    just joined, so a chain of them (setting off, or arriving) joins whole."""

    def joined(a: str, b: str) -> bool:
        return a in spans and b in spans and abs(spans[b][0] - spans[a][1]) <= STOP_S

    member = set(trips)
    for a, b in itertools.pairwise(chron):  # onwards from a trip
        if a in member and b not in member and joined(a, b):
            member.add(b)
    for b, a in itertools.pairwise(reversed(chron)):  # back from a trip
        if b in member and a not in member and joined(a, b):
            member.add(a)
    runs, run = [], []
    for t in chron:
        if t in member:
            run.append(t)
        elif run:
            runs.append(run)
            run = []
    if run:
        runs.append(run)
    return runs


def trip_summary(members: list[int], drives: list[dict[str, Any]]) -> dict[str, Any]:
    """A trip's entry on the page, from its drives' indices, oldest first."""
    legs = [drives[i] for i in members]
    offsets, stops, duration = trip_timeline([(d["start"], d["end"]) for d in legs])
    return {
        "drives": members,
        "offsets": offsets,
        "stops": stops,
        "duration": duration,
        "start": legs[0]["start"],
        "end": legs[-1]["end"],
        "contacts": sum(d["contacts"] for d in legs),
        "new": sum(d["new"] for d in legs),
        "kinds": {k: sum(d["kinds"][k] for d in legs) for k in KINDS},
    }


def empty_page() -> dict[str, Any]:
    return {
        "at": 0,
        "centered": "none",
        "view_m": 1000,
        "kinds": KINDS,
        "drives": [],
        "points": [],
        "trips": [],
        "names": [],
        "ghost": [],
        "ghost_drives": 0,
    }


class Radar:
    def __init__(self, auth: tuple[str, str], center: tuple[float, float] | None = None) -> None:
        self.auth = auth
        self.center = center
        self._lock = threading.Lock()
        self._recent: dict[str, list] = {}  # transid -> parse_kml points, newest drives and trips
        self._ghost: dict[str, set] = {}  # transid -> {(lat, lon) at ~11 m}, older local drives
        self._trips: set[str] = set()  # the uploads in _recent that are trips
        self._far: set[str] = set()  # older trips, dropped: not fetched again as ghosts
        self._home = center  # RADAR_CENTER, or estimated by _settle()
        self._keys: dict[str, set] = {}  # transid -> network keys, for first sightings
        self._order: list[str] = []  # every kept transid, newest first
        self._page = gzip.compress(json.dumps(empty_page()).encode())  # gzipped JSON, see build_page()
        # Set once the first refresh has finished, whether or not WiGLE
        # answered: the pod's readiness waits for it (console.py /ready).
        self.first_load_done = threading.Event()

    def _get(self, path: str, accept: str = "application/json", **params) -> requests.Response:
        # The KML endpoint answers 406 to "Accept: application/json".
        r = requests.get(
            f"{WIGLE_API_URL}{path}", params=params, auth=self.auth, headers={"Accept": accept}, timeout=60
        )
        r.raise_for_status()
        return r

    def refresh(self) -> None:
        uploads = self._get("/file/transactions", pagestart=0, pageend=100).json().get("results", [])
        done = [u["transid"] for u in uploads if u.get("status") == "D" and (u.get("totalGps") or 0) > 0]
        # Uploads in the window are fetched in full; _settle() then keeps the
        # newest RADAR_UPLOADS local ones and every trip, and makes ghosts of
        # the other local ones.
        window = done[: RADAR_UPLOADS + TRIP_UPLOADS]
        older = done[len(window) : len(window) + GHOST_UPLOADS]
        recent = set(window)
        budget = FETCHES_PER_REFRESH
        try:
            for transid in window + older:
                if transid in self._recent or transid in self._ghost or transid in self._far:
                    continue
                if transid not in recent:
                    if budget <= 0:
                        continue
                    budget -= 1
                points = parse_kml(self._get(f"/file/kml/{transid}", accept="*/*").text)
                console_metrics.KML_FETCHES.inc()
                with self._lock:
                    self._keys[transid] = {p[4] for p in points}
                    if transid in recent:
                        self._recent[transid] = points
                    else:
                        self._ghost[transid] = _cells(points)
                log.info(
                    "Radar loaded an upload",
                    transid=transid,
                    contacts=len(points),
                    layer="recent" if transid in recent else "ghost",
                )
        finally:
            # Even when a fetch fails partway, show what did load: otherwise a
            # pod holds every recent drive and shows none until the next refresh.
            self._settle(done, window, older)

    def _settle(self, done: list[str], window: list[str], older: list[str]) -> None:
        recent, kept = set(window), set(window) | set(older)
        with self._lock:
            for store in (self._recent, self._ghost, self._keys):
                for transid in [t for t in store if t not in kept]:
                    del store[transid]
            self._far &= set(older)
            middles = [_middle(p[:2] for p in pts) for pts in self._recent.values() if pts]
            middles += [_middle(cells) for cells in self._ghost.values() if cells]
            self._home = self.center or home_estimate(middles)
            trips, local = set(), 0
            for t in [t for t in done if t in self._recent or t in self._ghost]:
                match self._place(t, t in recent, local):
                    case "trip":
                        trips.add(t)
                    case "local":
                        local += 1
                    case "ghost" if t in self._recent:
                        self._ghost[t] = _cells(self._recent.pop(t))
                    case "far":
                        self._forget(t)
                        self._far.add(t)
                    case "refetch":
                        self._forget(t)
            self._trips = trips
            self._order = [t for t in done if t in self._recent or t in self._ghost]

    def _place(self, transid: str, in_window: bool, locals_kept: int) -> str:
        """Where a loaded upload belongs now (the caller holds _lock):
        - "trip", or "local" for the newest RADAR_UPLOADS local drives: in full;
        - "ghost": an older local drive, kept as streets;
        - "far": a trip that has aged out of the window: dropped, and not
          fetched again (far from home, it would draw no streets);
        - "refetch": a trip in the window held as streets (home was guessed
          wrong when it loaded): dropped, so the next refresh fetches it in full."""
        home = self._home
        if transid in self._recent:
            if home and is_trip(self._recent[transid], home):
                return "trip" if in_window else "far"
            return "local" if in_window and locals_kept < RADAR_UPLOADS else "ghost"
        if home and is_trip(self._ghost[transid], home):
            return "refetch" if in_window else "far"
        return "ghost"

    def _forget(self, transid: str) -> None:
        """Drop an upload from every store (the caller holds _lock)."""
        for store in (self._recent, self._ghost, self._keys):
            store.pop(transid, None)

    def refresh_safely(self) -> None:
        """refresh(), logging instead of raising (WiGLE down or rate limited
        keeps what's already loaded), and marking the first attempt done."""
        started = time.monotonic()
        try:
            self.refresh()
            console_metrics.RADAR_REFRESHES.labels("ok").inc()
            console_metrics.RADAR_LAST_SUCCESS.set_to_current_time()
        except Exception as e:
            log.warning("Radar refresh failed", error=str(e))
            console_metrics.RADAR_REFRESHES.labels("error").inc()
        finally:
            # Whatever did load before a failure still reaches the page.
            try:
                self.publish()
            except Exception as e:
                log.warning("Radar page build failed", error=str(e))
            console_metrics.RADAR_REFRESH_SECONDS.observe(time.monotonic() - started)
            self.first_load_done.set()

    def counts(self) -> dict[str, int]:
        """How many drives each layer holds, and the recent drives' contacts."""
        with self._lock:
            return {
                "recent": len(self._recent),
                "ghost": len(self._ghost),
                "contacts": sum(len(p) for p in self._recent.values()),
            }

    def build_page(self, now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else now
        with self._lock:
            order = [t for t in self._order if t in self._recent]
            recent = {t: self._recent[t] for t in order}
            cells = {c for layer in self._ghost.values() for c in layer}
            ghost_drives = len(self._ghost)
            trip_ids, home, chron = set(self._trips), self._home, list(reversed(self._order))
            # Oldest first, so a network counts as new on the first drive that saw it.
            known: set[int] = set()
            for t in reversed(self._order):
                if t not in self._recent:
                    known |= self._keys.get(t, set())
            firsts: dict[str, set] = {}
            for t in reversed(order):
                keys = self._keys.get(t, set())
                firsts[t] = keys - known
                known |= keys
        if not recent:
            return empty_page()
        center = home or _middle(p[:2] for t in order for p in recent[t])
        drives, columns, names = [], [], {}
        for t in order:
            summary, cols = drive_columns(recent[t], firsts[t], center, names)
            drives.append(
                {"date": drive_date(t), "contacts": len(recent[t]), "new": len(firsts[t]), **summary, "trip": None}
            )
            columns.append(cols)
        index = {t: i for i, t in enumerate(order)}
        spans = {t: (d["start"], d["end"]) for t, d in zip(order, drives, strict=True)}
        runs = trip_runs(chron, trip_ids, spans)
        trip_ids = {t for run in runs for t in run}
        trips = []
        for run in reversed(runs):  # newest first, like the drives
            members = [index[t] for t in run]
            for i in members:
                drives[i]["trip"] = len(trips)
            trips.append(trip_summary(members, drives))
        lat0, lon0 = map(math.radians, center)
        local = [p for t in order if t not in trip_ids for p in recent[t]] or [p for t in order for p in recent[t]]
        dists = sorted(math.hypot(*_metres(p[0], p[1], lat0, lon0)) for p in local)
        return {
            "at": round(now),
            "centered": "home" if self.center else "estimated" if home else "median",
            "view_m": round(dists[int(VIEW_SHARE * (len(dists) - 1))]),
            "kinds": KINDS,
            "drives": drives,
            "points": columns,
            "trips": trips,
            "names": list(names),
            "ghost": ghost_cells(cells, center),
            "ghost_drives": ghost_drives,
        }

    def publish(self) -> None:
        page = gzip.compress(json.dumps(self.build_page(), separators=(",", ":")).encode())
        self._page = page

    def page_gz(self) -> bytes:
        return self._page
