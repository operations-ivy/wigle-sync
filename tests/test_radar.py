from __future__ import annotations

import gzip
import json
from datetime import datetime
from unittest import mock

import radar

# Shaped like WiGLE's /file/kml output: a name, a description with the fields,
# and lon,lat coordinates. The IDs and non-Wi-Fi names here must never reach the
# output; Wi-Fi names do, for the journal. All made up.
KML = """<?xml version="1.0"?><kml><Document>
<Placemark><name>Corner Caf&amp;eacute; &amp; Co </name><open>1</open>
<description><![CDATA[Network ID: <b>AA:BB:CC:DD:EE:FF</b><br/>Encryption: WPA2<br/>Time: 2026-10-09T21:15:02.000-04:00<br/>Signal: -70.0<br/>Accuracy: 4.0<br/>Type: WIFI]]></description>
<styleUrl>#highConfidence</styleUrl><Point><coordinates>-75.000000,40.009000</coordinates></Point></Placemark>
<Placemark><name>SecretHeadphones</name>
<description>Network ID: 11:22:33:44:55:66&lt;br/&gt;Time: 2026-10-09T21:16:00.000-04:00&lt;br/&gt;Type: BT</description>
<Point><coordinates>-74.988260,40.000000</coordinates></Point></Placemark>
<Placemark><name>no position</name><description>Type: WIFI</description></Placemark>
</Document></kml>"""


def kml(*nets, at="2026-10-09T21:15:02.000-04:00"):
    """A KML with one placemark per (netid, lat, lon), all seen at `at`."""
    marks = "".join(
        f"<Placemark><name>n</name><description>Network ID: {n}&lt;br/&gt;Time: {at}"
        f"&lt;br/&gt;Type: WIFI</description><Point><coordinates>{lon},{lat}</coordinates></Point></Placemark>"
        for n, lat, lon in nets
    )
    return f"<kml><Document>{marks}</Document></kml>"


def test_kml_keeps_position_time_type_an_opaque_key_and_wifi_names():
    points = radar.parse_kml(KML)
    assert [(p[0], p[1], p[3]) for p in points] == [(40.009, -75.0, "wifi"), (40.0, -74.98826, "bt")]
    assert points[0][2] == datetime.fromisoformat("2026-10-09T21:15:02-04:00").timestamp()
    assert points[0][4] == radar._key("aa:bb:cc:dd:ee:ff")  # case doesn't matter
    # A Wi-Fi name is unescaped once (the KML escapes it) and trimmed.
    assert points[0][5] == "Corner Caf&eacute; & Co" and points[1][5] == ""
    assert "Secret" not in repr(points) and "AA:BB" not in repr(points)


def test_center_parsing():
    assert radar.parse_center("40.1, -75.2") == (40.1, -75.2)
    assert radar.parse_center("") is None
    assert radar.parse_center("91,0") is None


def test_drive_dates_come_from_the_transid():
    assert radar.drive_date("20261009-01234") == "2026-10-09"
    assert radar.drive_date("weird") == ""


def test_drive_columns_are_metres_from_the_centre_oldest_first():
    points = [
        (40.0, -74.98838, 1100.0, "bt", 2, ""),  # about 990 m east, later
        (40.0089, -75.0, 1000.0, "wifi", 1, "Cafe"),  # about 990 m north, first
    ]
    summary, cols = radar.drive_columns(points, {1}, (40.0, -75.0))
    assert summary == {"start": 1000, "end": 1100, "kinds": {"wifi": 1, "ble": 0, "bt": 1}}
    assert cols["t"] == [0, 100] and cols["k"] == [0, 2] and cols["n"] == [1, 0]
    assert cols["x"][0] == 0 and 980 < cols["y"][0] < 1000
    assert 980 < cols["x"][1] < 1000 and cols["y"][1] == 0
    assert cols["s"] == [0, -1]


def test_names_are_one_table_across_drives():
    names: dict[str, int] = {}
    _, a = radar.drive_columns(
        [
            (40.0, -75.0, 1.0, "wifi", 1, "Cafe"),
            (40.0, -75.0, 2.0, "wifi", 2, "Library"),
            (40.0, -75.0, 3.0, "wifi", 3, ""),
        ],
        set(),
        (40.0, -75.0),
        names,
    )
    _, b = radar.drive_columns([(40.0, -75.0, 1.0, "wifi", 4, "Library")], set(), (40.0, -75.0), names)
    assert list(names) == ["Cafe", "Library"]
    assert a["s"] == [0, 1, -1] and b["s"] == [1]


def test_a_clock_step_doesnt_stretch_the_drive():
    day = 86400.0
    early = [(40.0, -75.0, 5000.0 + i, "wifi", i, "") for i in range(20)]  # before the clock was set
    drive = [(40.0, -75.0, 7 * day + i, "wifi", 100 + i, "") for i in range(200)]
    late = [(40.0, -75.0, 20 * day, "wifi", 999, "")]
    summary, cols = radar.drive_columns(early + drive + late, set(), (40.0, -75.0))
    assert (summary["start"], summary["end"]) == (7 * day, 7 * day + 199)
    assert cols["t"] == sorted(cols["t"]) and cols["t"][0] == 0 and cols["t"][-1] == 199


def test_a_point_with_no_time_starts_the_drive_and_an_unknown_type_counts_as_wifi():
    summary, cols = radar.drive_columns([(40.0, -75.0, 0.0, "gsm", 0, "")], set(), (40.0, -75.0))
    assert summary["kinds"]["wifi"] == 1 and cols["t"] == [0] and cols["k"] == [0]


def test_ghost_cells_merge_neighbours():
    out = radar.ghost_cells({(40.0050, -75.0), (40.00501, -75.0), (40.0, -74.99)}, (40.0, -75.0))
    assert len(out) == 4  # the two neighbours are one cell: two [x, y] pairs, flat
    assert all(v % radar.GHOST_CELL_M == 0 for v in out)


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload
        self.text = payload if isinstance(payload, str) else json.dumps(payload)

    def raise_for_status(self):
        pass

    def json(self):
        return self.payload


def fake_wigle(uploads, kmls, calls):
    def get(url, **kwargs):
        name = url.rsplit("/", 1)[-1]
        calls.append(name)
        if url.endswith("/transactions"):
            return FakeResponse({"results": uploads})
        # WiGLE answers 406 to a KML request that only accepts JSON.
        assert kwargs["headers"]["Accept"] != "application/json"
        return FakeResponse(kmls[name])

    return get


def done(transid):
    return {"transid": transid, "status": "D", "totalGps": 5}


def test_recent_drives_in_full_older_ones_as_ghosts_a_few_at_a_time():
    uploads = [
        done("20261010-3"),
        {"transid": "20261009-x", "status": "W", "totalGps": 5},
        done("20261008-2"),
        done("20261007-1"),
        done("20261006-0"),
    ]
    kmls = {t: kml((t, 40.0, -75.0)) for t in ("20261010-3", "20261008-2", "20261007-1", "20261006-0")}
    calls = []
    r = radar.Radar(("name", "token"))
    with (
        mock.patch.object(radar.requests, "get", side_effect=fake_wigle(uploads, kmls, calls)),
        mock.patch.object(radar, "RADAR_UPLOADS", 2),
        mock.patch.object(radar, "TRIP_UPLOADS", 0),
        mock.patch.object(radar, "FETCHES_PER_REFRESH", 1),
    ):
        r.refresh()
        # Both recent drives, but only one older one this time round.
        assert calls == ["transactions", "20261010-3", "20261008-2", "20261007-1"]
        r.refresh()
        assert calls[4:] == ["transactions", "20261006-0"]  # nothing fetched twice
        assert set(r._recent) == {"20261010-3", "20261008-2"}
        assert set(r._ghost) == {"20261007-1", "20261006-0"}
        # A new drive pushes the oldest recent one down to the ghost layer.
        uploads.insert(0, done("20261011-4"))
        kmls["20261011-4"] = kml(("20261011-4", 40.0, -75.0))
        r.refresh()
    assert set(r._recent) == {"20261011-4", "20261010-3"}
    assert "20261008-2" in r._ghost


def test_a_network_is_new_only_on_the_first_drive_that_saw_it():
    uploads = [done("20261010-2"), done("20261009-1"), done("20261008-0")]
    kmls = {
        "20261008-0": kml(("old", 40.0, -75.0)),  # ghost layer
        "20261009-1": kml(("old", 40.0, -75.0), ("mid", 40.001, -75.0)),
        "20261010-2": kml(("mid", 40.001, -75.0), ("fresh", 40.002, -75.0)),
    }
    r = radar.Radar(("name", "token"))
    with (
        mock.patch.object(radar.requests, "get", side_effect=fake_wigle(uploads, kmls, [])),
        mock.patch.object(radar, "RADAR_UPLOADS", 2),
    ):
        r.refresh()
    snap = r.build_page(now=1791595202.0)
    assert [(d["date"], d["contacts"], d["new"]) for d in snap["drives"]] == [
        ("2026-10-10", 2, 1),
        ("2026-10-09", 2, 1),
    ]
    assert sum(sum(c["n"]) for c in snap["points"]) == 2
    assert snap["names"] == ["n"] and [c["s"] for c in snap["points"]] == [[0, 0], [0, 0]]  # each name once
    assert snap["ghost_drives"] == 1 and snap["ghost"]
    out = json.dumps(snap)
    assert "fresh" not in out and "mid" not in out and str(radar._key("fresh")) not in out
    assert "40.00" not in out and "-75.0" not in out  # metres from the centre, never coordinates


def test_empty_radar_is_still_a_valid_answer():
    r = radar.Radar(("a", "b"))
    assert json.loads(gzip.decompress(r.page_gz()))["drives"] == []
    snap = r.build_page()
    assert (snap["points"], snap["drives"], snap["ghost"]) == ([], [], [])


def test_first_load_counts_as_done_even_when_wigle_fails():
    r = radar.Radar(("a", "b"))
    assert not r.first_load_done.is_set()
    with mock.patch.object(radar.requests, "get", side_effect=ConnectionError("WiGLE down")):
        r.refresh_safely()  # logs, doesn't raise
    assert r.first_load_done.is_set()


def test_a_failed_fetch_partway_still_shows_what_loaded():
    uploads = [done("20261010-2"), done("20261009-1"), done("20261008-0")]
    kmls = {"20261010-2": kml(("a", 40.0, -75.0)), "20261009-1": kml(("b", 40.001, -75.0))}
    get = fake_wigle(uploads, kmls, [])

    def flaky(url, **kwargs):
        if url.endswith("20261008-0"):  # the first ghost drive: WiGLE drops the connection
            raise ConnectionError("Max retries exceeded")
        return get(url, **kwargs)

    r = radar.Radar(("name", "token"))
    with mock.patch.object(radar.requests, "get", side_effect=flaky), mock.patch.object(radar, "RADAR_UPLOADS", 2):
        r.refresh_safely()
    snap = json.loads(gzip.decompress(r.page_gz()))  # published even though the refresh failed
    assert [d["date"] for d in snap["drives"]] == ["2026-10-10", "2026-10-09"]
    assert snap["ghost_drives"] == 0 and r.first_load_done.is_set()


def test_home_is_where_the_local_drives_cluster_not_the_median():
    local = [(40.0 + i * 0.002, -75.0 - i * 0.002) for i in range(5)]
    trip = [(40.5 + i * 0.3, -75.0 + i * 0.2) for i in range(8)]  # more uploads, spread out
    lat, lon = radar.home_estimate(local + trip)
    assert abs(lat - 40.004) < 0.01 and abs(lon + 75.004) < 0.01
    assert radar.home_estimate([]) is None


def test_an_upload_is_a_trip_when_it_reaches_far_from_home():
    home = (40.0, -75.0)
    assert not radar.is_trip([(40.1, -75.0)] * 50, home)  # about 11 km
    assert radar.is_trip([(40.0, -75.0)] * 10 + [(41.0, -75.0)] * 90, home)  # leaving for 111 km
    assert not radar.is_trip([(40.0, -75.0)] * 99 + [(45.0, -75.0)], home)  # one bad fix


def test_a_trips_uploads_share_one_clock_with_long_gaps_cut_to_a_pause():
    offsets, stops, duration = radar.trip_timeline([(1000, 2000), (2010, 3000), (90000, 91000)])
    assert offsets == [0, 1010, 2000 + radar.STOP_PAUSE_S]
    assert stops == [{"at": 2000, "s": 87000}]
    assert duration == 3000 + radar.STOP_PAUSE_S


def test_local_uploads_that_carry_on_from_a_trip_join_it():
    spans = {"a": (0, 100), "t1": (110, 5000), "t2": (5010, 9000), "home": (9020, 9200), "later": (90000, 91000)}
    chron = ["g", "a", "t1", "t2", "home", "later", "t3"]
    runs = radar.trip_runs(chron, {"t1", "t2", "t3"}, spans)
    # "a" (setting off) and "home" run on with no stop; "later" is a day on,
    # and "g", a ghost, never joins.
    assert runs == [["a", "t1", "t2", "home"], ["t3"]]


def test_a_trip_keeps_its_uploads_without_pushing_out_the_local_drives():
    home, away = (40.0, -75.0), (41.0, -75.0)  # away is 111 km north
    uploads = [
        done(t) for t in ("20261012-L3", "20261011-T2", "20261011-T1", "20261010-L2", "20261009-L1", "20261008-L0")
    ]
    kmls = {
        "20261011-T1": kml(("t1a", *away), ("t1b", 41.0, -75.01), at="2026-10-11T10:00:00.000-04:00"),
        "20261011-T2": kml(("t2", *away), at="2026-10-11T13:00:00.000-04:00"),
    }
    for t in ("20261012-L3", "20261010-L2", "20261009-L1", "20261008-L0"):
        kmls[t] = kml((t, *home))
    calls = []
    r = radar.Radar(("name", "token"))
    with (
        mock.patch.object(radar.requests, "get", side_effect=fake_wigle(uploads, kmls, calls)),
        mock.patch.object(radar, "RADAR_UPLOADS", 2),
        mock.patch.object(radar, "TRIP_UPLOADS", 2),
    ):
        r.refresh()
        assert set(r._recent) == {"20261012-L3", "20261011-T2", "20261011-T1", "20261010-L2"}
        assert set(r._ghost) == {"20261009-L1", "20261008-L0"}
        snap = r.build_page()
        assert snap["centered"] == "estimated"
        assert [d["trip"] for d in snap["drives"]] == [None, 0, 0, None]
        (trip,) = snap["trips"]
        assert trip["drives"] == [2, 1]  # oldest first
        assert trip["contacts"] == 3 and trip["stops"] == [{"at": 0, "s": 3 * 3600}]
        assert trip["offsets"] == [0, radar.STOP_PAUSE_S]
        assert 110000 < snap["points"][1]["y"][0] < 112000  # metres north of home
        assert snap["view_m"] < 1000  # framed on the local drives
        # Five new local drives later, the trip has aged out: dropped, not a
        # ghost, and not fetched again.
        for i in range(5):
            t = f"2026101{3 + i}-N{i}"
            uploads.insert(0, done(t))
            kmls[t] = kml((t, *home))
        r.refresh()
        assert not {"20261011-T2", "20261011-T1"} & (set(r._recent) | set(r._ghost))
        assert r._far == {"20261011-T2", "20261011-T1"}
        calls.clear()
        r.refresh()
        assert calls == ["transactions"]
    assert r.build_page()["trips"] == []
