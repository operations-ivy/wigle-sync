"""Everything the wardriving Pis have scanned, in one searchable SQLite file.

One row per drive file, per device (an address and its type) and per sighting,
filled from the same .wiglecsv files wigle-sync uploads, but whole: the
friendly networks and the drives that never moved are in it too, as nothing
here goes to WiGLE. wigle-scans (scans_api.py) is the file's only user; the
sync sends it drives (scans_client.py) and the console's Search tab asks it.

A device's totals are kept on its own row, so a search sorts without adding up
its sightings. Kismet writes no Bluetooth signal (an RSSI of 0), so 0 is
stored as unknown.
"""

from __future__ import annotations

import csv
import re
import sqlite3
from collections.abc import Iterator
from collections.abc import Mapping
from contextlib import closing
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import wiglecsv
from wiglecsv_rules import utc

SCHEMA = """
CREATE TABLE IF NOT EXISTS drives (
    id INTEGER PRIMARY KEY,
    pi TEXT NOT NULL,
    file TEXT NOT NULL,
    bytes INTEGER NOT NULL,
    rows INTEGER NOT NULL,
    started REAL,
    ended REAL,
    problems TEXT,               -- why the format check refused it; NULL when it was read
    indexed_at REAL NOT NULL DEFAULT (unixepoch()),
    UNIQUE (pi, file)
);
CREATE TABLE IF NOT EXISTS devices (
    id INTEGER PRIMARY KEY,
    mac TEXT NOT NULL,           -- upper case; a cell tower's network id
    type TEXT NOT NULL,
    name TEXT,                   -- the last one heard
    auth TEXT,
    first_seen REAL,
    last_seen REAL,
    sightings INTEGER NOT NULL DEFAULT 0,
    drives INTEGER NOT NULL DEFAULT 0,
    best_rssi INTEGER,
    UNIQUE (mac, type)
);
CREATE INDEX IF NOT EXISTS devices_last_seen ON devices (last_seen);
CREATE TABLE IF NOT EXISTS names (
    device_id INTEGER NOT NULL REFERENCES devices (id),
    name TEXT NOT NULL,
    PRIMARY KEY (device_id, name)
) WITHOUT ROWID;
-- Which Pis have heard a device: a search by Pi without reading its sightings.
CREATE TABLE IF NOT EXISTS heard_by (
    pi TEXT NOT NULL,
    device_id INTEGER NOT NULL REFERENCES devices (id),
    PRIMARY KEY (pi, device_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS sightings (
    device_id INTEGER NOT NULL REFERENCES devices (id),
    drive_id INTEGER NOT NULL REFERENCES drives (id),
    seen REAL NOT NULL,
    channel INTEGER,
    rssi INTEGER,
    lat REAL,
    lon REAL,
    altitude REAL,
    accuracy REAL
);
CREATE INDEX IF NOT EXISTS sightings_device ON sightings (device_id, seen);
CREATE INDEX IF NOT EXISTS sightings_drive ON sightings (drive_id, device_id);
"""

# The devices a drive touched, their totals and last name worked out again.
REFRESH_DEVICES = """
UPDATE devices SET
    first_seen = totals.first_seen, last_seen = totals.last_seen, sightings = totals.sightings,
    drives = totals.drives, best_rssi = totals.best_rssi
FROM (
    SELECT device_id, min(seen) AS first_seen, max(seen) AS last_seen, count(*) AS sightings,
           count(DISTINCT drive_id) AS drives, max(rssi) AS best_rssi
    FROM sightings
    WHERE device_id IN (SELECT device_id FROM sightings WHERE drive_id = ?)
    GROUP BY device_id
) AS totals
WHERE devices.id = totals.device_id
"""

SORTS = {
    "last_seen": "devices.last_seen DESC",
    "first_seen": "devices.first_seen DESC",
    "sightings": "devices.sightings DESC",
    "drives": "devices.drives DESC, devices.sightings DESC",
    "signal": "devices.best_rssi IS NULL, devices.best_rssi DESC",
    "name": "devices.name IS NULL, devices.name COLLATE NOCASE",
}
TYPES = {"wifi": ("WIFI",), "ble": ("BLE",), "bt": ("BT",), "cell": ("GSM", "CDMA", "WCDMA", "LTE", "NR")}
MAX_LIMIT = 200
# A device's newest sightings on its details; a parked neighbour can have thousands.
MAX_SIGHTINGS = 500
MAC_TEXT = re.compile(r"^[0-9A-Fa-f]{2}([:\-. ]?[0-9A-Fa-f]{1,2})+$")


@dataclass(frozen=True)
class Search:
    """What to look for. `text` is part of a name or of an address; times are epoch seconds."""

    text: str = ""
    type: str = ""
    pi: str = ""
    since: float | None = None
    until: float | None = None
    sort: str = "last_seen"
    limit: int = 50
    offset: int = 0

    @classmethod
    def from_args(cls, args: Mapping[str, str]) -> Search:
        """A request's query string as a Search; ValueError, in words, for one that isn't."""
        try:
            search = cls(
                text=args.get("text", "").strip(),
                type=args.get("type", ""),
                pi=args.get("pi", ""),
                since=_number(args.get("since")),
                until=_number(args.get("until")),
                sort=args.get("sort") or "last_seen",
                limit=min(max(int(args.get("limit") or 50), 1), MAX_LIMIT),
                offset=max(int(args.get("offset") or 0), 0),
            )
        except ValueError as error:
            raise ValueError("since, until, limit and offset are numbers") from error
        if search.type and search.type not in TYPES:
            raise ValueError(f"type is one of {', '.join(TYPES)}")
        if search.sort not in SORTS:
            raise ValueError(f"sort is one of {', '.join(SORTS)}")
        return search


def _like(text: str) -> str:
    """A LIKE pattern for text anywhere in a value, its own % and _ taken literally."""
    escaped = re.sub(r"([\\%_])", r"\\\1", text)
    return f"%{escaped}%"


def mac_part(text: str) -> str | None:
    """The text as part of an address, written the way they're stored, or None
    when it can't be one: aabbcc, AA-BB-CC and aa:bb:cc are all AA:BB:CC.
    Under four digits it's only taken for one when it has a colon."""
    if not MAC_TEXT.match(text):
        return None
    digits = re.sub(r"[^0-9A-Fa-f]", "", text).upper()
    if len(digits) > 12 or (len(digits) < 4 and ":" not in text):
        return None
    return ":".join(digits[start : start + 2] for start in range(0, len(digits), 2))


def _where(search: Search) -> tuple[str, list]:
    clauses, params = [], []
    if search.text:
        named = "devices.id IN (SELECT device_id FROM names WHERE name LIKE ? ESCAPE '\\')"
        params.append(_like(search.text))
        address = mac_part(search.text) or (search.text if search.text.isdigit() else None)
        if address:
            clauses.append(f"({named} OR devices.mac LIKE ? ESCAPE '\\')")
            params.append(_like(address))
        else:
            clauses.append(named)
    if search.type:
        kinds = TYPES[search.type]
        clauses.append(f"devices.type IN ({', '.join('?' * len(kinds))})")
        params.extend(kinds)
    # Which Pi and when are one question: heard by this Pi, in these days.
    heard, heard_params = [], []
    if search.since is not None:
        clauses.append("devices.last_seen >= ?")
        params.append(search.since)
        heard.append("sightings.seen >= ?")
        heard_params.append(search.since)
    if search.until is not None:
        clauses.append("devices.first_seen < ?")
        params.append(search.until)
        heard.append("sightings.seen < ?")
        heard_params.append(search.until)
    if search.pi:
        clauses.append("devices.id IN (SELECT device_id FROM heard_by WHERE pi = ?)")
        params.append(search.pi)
        if heard:
            heard.append("sightings.drive_id IN (SELECT id FROM drives WHERE pi = ?)")
            heard_params.append(search.pi)
    if heard:
        clauses.append(
            f"EXISTS (SELECT 1 FROM sightings WHERE sightings.device_id = devices.id AND {' AND '.join(heard)})"
        )
        params.extend(heard_params)
    return (f"WHERE {' AND '.join(clauses)}" if clauses else ""), params


def _number(value: str | None) -> float | None:
    return float(value) if value else None


def _name(value: str) -> str:
    """An SSID that isn't UTF-8 was read byte for byte; SQLite takes only real text."""
    return value.encode("utf-8", "surrogateescape").decode("utf-8", "replace").replace("\0", "").strip()


def read_rows(path: Path) -> Iterator[dict[str, str]]:
    """The rows of a .wiglecsv that passed wiglecsv.check(), one line at a time as it reads them."""
    lines = path.read_text(encoding="utf-8", errors="surrogateescape").splitlines()
    header = [name.strip() for name in next(csv.reader(lines[1:2]), [])]
    for line in lines[2:]:
        yield dict(zip(header, next(csv.reader([line])), strict=True))


class ScanDB:
    """The SQLite file. Each call opens its own connection, so any thread can ask."""

    def __init__(self, path: Path) -> None:
        self.path = path
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")  # searches go on while a drive is added
            conn.executescript(SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """A connection, committed at the end, rolled back on an error and closed either way."""
        with closing(sqlite3.connect(self.path, timeout=60)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA synchronous = NORMAL")
            yield conn

    def files(self, pi: str) -> list[str]:
        """The drive files already here from one Pi, refused ones included."""
        with self._connect() as conn:
            return [row["file"] for row in conn.execute("SELECT file FROM drives WHERE pi = ? ORDER BY file", (pi,))]

    def add(self, pi: str, file: str, path: Path) -> dict:
        """One drive's .wiglecsv, all of it or none. Adding it again changes
        nothing. One the format check refuses is noted with its problems, so
        the sync doesn't send it every hour. May trim or fill `path` in place."""
        size = path.stat().st_size
        verdict = wiglecsv.check(path)
        if verdict.accepted:
            wiglecsv.trim(path, verdict.cut_off)
            if verdict.omitted:
                wiglecsv.fill_omitted(path)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            drive = conn.execute(
                "INSERT INTO drives (pi, file, bytes, rows, problems) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT DO NOTHING RETURNING id",
                (pi, file, size, verdict.rows, None if verdict.accepted else "; ".join(verdict.problems)),
            ).fetchone()
            if drive is None:
                return {"added": False}
            if verdict.accepted and verdict.rows:
                self._add_sightings(conn, pi, drive["id"], path)
        return {"added": True, "rows": verdict.rows, "problems": list(verdict.problems)}

    def _add_sightings(self, conn: sqlite3.Connection, pi: str, drive_id: int, path: Path) -> None:
        device_ids: dict[tuple[str, str], int] = {}
        latest: dict[int, tuple[float, str]] = {}  # each device's last name on this drive
        auths: dict[int, str] = {}
        names, sightings = set(), []
        for row in read_rows(path):
            key = (row["MAC"].strip().upper(), row["Type"])
            if key not in device_ids:
                conn.execute("INSERT INTO devices (mac, type) VALUES (?, ?) ON CONFLICT DO NOTHING", key)
                found = conn.execute("SELECT id FROM devices WHERE mac = ? AND type = ?", key).fetchone()
                device_ids[key] = found["id"]
            device_id, seen, name = device_ids[key], utc(row["FirstSeen"]), _name(row["SSID"])
            if name:
                names.add((device_id, name))
                if seen >= latest.get(device_id, (0.0, ""))[0]:
                    latest[device_id] = (seen, name)
            if row["AuthMode"]:
                auths[device_id] = row["AuthMode"]
            lat, lon = _number(row["CurrentLatitude"]), _number(row["CurrentLongitude"])
            if not (lat or lon):
                lat = lon = None  # 0,0: no fix
            sightings.append(
                (
                    device_id,
                    drive_id,
                    seen,
                    int(row["Channel"]),
                    int(row["RSSI"]) or None,
                    lat,
                    lon,
                    _number(row["AltitudeMeters"]),
                    _number(row["AccuracyMeters"]),
                )
            )
        conn.executemany("INSERT INTO sightings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", sightings)
        conn.executemany("INSERT INTO names VALUES (?, ?) ON CONFLICT DO NOTHING", names)
        conn.executemany(
            "INSERT INTO heard_by VALUES (?, ?) ON CONFLICT DO NOTHING",
            [(pi, device_id) for device_id in device_ids.values()],
        )
        # An older drive added late (a Pi's backfill) doesn't rename a device heard since.
        conn.executemany(
            "UPDATE devices SET name = ? WHERE id = ? AND (name IS NULL OR last_seen IS NULL OR last_seen <= ?)",
            [(name, device_id, seen) for device_id, (seen, name) in latest.items()],
        )
        conn.executemany(
            "UPDATE devices SET auth = ? WHERE id = ?", [(auth, device_id) for device_id, auth in auths.items()]
        )
        conn.execute(REFRESH_DEVICES, (drive_id,))
        conn.execute(
            "UPDATE drives SET (started, ended) = (SELECT min(seen), max(seen) FROM sightings WHERE drive_id = ?) "
            "WHERE id = ?",
            (drive_id, drive_id),
        )

    def search(self, search: Search) -> dict:
        """One page of the devices that match, and how many there are in all."""
        where, params = _where(search)
        with self._connect() as conn:
            total = conn.execute(f"SELECT count(*) FROM devices {where}", params).fetchone()[0]
            rows = conn.execute(
                f"SELECT devices.* FROM devices {where} ORDER BY {SORTS[search.sort]}, devices.id LIMIT ? OFFSET ?",
                [*params, search.limit, search.offset],
            ).fetchall()
        return {"total": total, "offset": search.offset, "devices": [dict(row) for row in rows]}

    def device(self, device_id: int) -> dict | None:
        """One device: every name it has used, and its newest sightings."""
        with self._connect() as conn:
            device = conn.execute("SELECT * FROM devices WHERE id = ?", (device_id,)).fetchone()
            if device is None:
                return None
            names = conn.execute("SELECT name FROM names WHERE device_id = ? ORDER BY name", (device_id,)).fetchall()
            sightings = conn.execute(
                "SELECT seen, channel, rssi, lat, lon, altitude, accuracy, pi, file FROM sightings "
                "JOIN drives ON drives.id = drive_id WHERE device_id = ? ORDER BY seen DESC LIMIT ?",
                (device_id, MAX_SIGHTINGS),
            ).fetchall()
        return {**dict(device), "names": [row["name"] for row in names], "heard": [dict(row) for row in sightings]}

    def summary(self) -> dict:
        """What's in here: devices and sightings in all, and each Pi's drives."""
        with self._connect() as conn:
            pis = conn.execute(
                "SELECT pi, count(*) AS drives, sum(problems IS NOT NULL) AS refused, sum(rows) AS sightings, "
                "max(ended) AS last_heard FROM drives GROUP BY pi ORDER BY pi"
            ).fetchall()
            devices = conn.execute("SELECT count(*) FROM devices").fetchone()[0]
            sightings = conn.execute("SELECT coalesce(sum(sightings), 0) FROM devices").fetchone()[0]
        return {"devices": devices, "sightings": sightings, "pis": [dict(row) for row in pis]}
