"""The scans database: what goes in, what a search finds, its service, and the
sync sending it the drives it lacks. Every name and address is made up."""

from __future__ import annotations

from unittest import mock

import pytest

import scans_client
from pi_client import RemoteFile
from scandb import mac_part
from scandb import ScanDB
from scandb import Search
from scans_api import create_app

HEADER = (
    "WigleWifi-1.4,appRelease=Kismet\n"
    "MAC,SSID,AuthMode,FirstSeen,Channel,RSSI,CurrentLatitude,CurrentLongitude,AltitudeMeters,AccuracyMeters,Type\n"
)


def row(mac, name, seen, type="WIFI", rssi=-70, lat="40.0", lon="-75.0"):
    return f"{mac},{name},[WPA2],{seen},6,{rssi},{lat},{lon},0,0,{type}\n"


FIRST = HEADER + "".join(
    (
        row("aa:bb:cc:dd:ee:01", "Corner Cafe", "2026-10-09 21:15:02"),
        row("aa:bb:cc:dd:ee:01", "Corner Cafe", "2026-10-09 21:15:09", rssi=-50),
        row("aa:bb:cc:dd:ee:02", "100%_real", "2026-10-09 21:16:02"),
        row("12:34:56:00:00:03", "", "2026-10-09 21:17:02", type="BLE", rssi=0, lat="0", lon="0"),
    )
)
SECOND = HEADER + row("AA:BB:CC:DD:EE:01", "New Cafe", "2026-10-20 12:00:00")


@pytest.fixture
def scans(tmp_path):
    return ScanDB(tmp_path / "scans.db")


@pytest.fixture
def add(scans, tmp_path):
    def add_drive(pi, file, text):
        path = tmp_path / file
        path.write_bytes(text if isinstance(text, bytes) else text.encode())
        return scans.add(pi, file, path)

    return add_drive


@pytest.fixture
def filled(scans, add):
    add("brick69", "A.wiglecsv", FIRST)
    add("bigragnar", "B.wiglecsv", SECOND)
    return scans


def names(scans, **wanted):
    return [device["name"] for device in scans.search(Search(**wanted))["devices"]]


def test_a_device_heard_by_both_pis_is_one_device_with_its_totals(filled):
    [device] = filled.search(Search(text="AA:BB:CC:DD:EE:01"))["devices"]
    assert (device["name"], device["sightings"], device["drives"], device["best_rssi"]) == ("New Cafe", 3, 2, -50)
    details = filled.device(device["id"])
    assert details["names"] == ["Corner Cafe", "New Cafe"]
    assert [(heard["pi"], heard["file"]) for heard in details["heard"]] == [
        ("bigragnar", "B.wiglecsv"),
        ("brick69", "A.wiglecsv"),
        ("brick69", "A.wiglecsv"),
    ]


def test_an_older_drive_added_late_doesnt_rename_a_device(scans, add):
    add("bigragnar", "B.wiglecsv", SECOND)
    add("brick69", "A.wiglecsv", FIRST)
    assert names(scans, text="ee:01") == ["New Cafe"]


def test_a_search_finds_a_name_a_device_no_longer_uses(filled):
    assert names(filled, text="corner") == ["New Cafe"]


def test_percent_and_underscore_are_only_characters(filled):
    assert names(filled, text="%_r") == ["100%_real"]
    assert names(filled, text="c_f") == []


@pytest.mark.parametrize(
    "text, part",
    [
        ("aabbcc", "AA:BB:CC"),
        ("AA-BB-CC", "AA:BB:CC"),
        ("aa:b", "AA:B"),
        ("aabb.ccdd.ee01", "AA:BB:CC:DD:EE:01"),
        ("cafe", "CA:FE"),
        ("aa", None),
        ("corner", None),
        ("aabbccddeeff00", None),
    ],
)
def test_an_address_however_its_written(text, part):
    assert mac_part(text) == part


def test_filters_by_type_pi_and_days(filled):
    assert filled.search(Search(type="ble"))["total"] == 1
    assert names(filled, pi="bigragnar") == ["New Cafe"]
    late = Search(since=1792454400.0)  # 2026-10-20 00:00 UTC
    assert filled.search(late)["total"] == 1
    # Both at once: brick69 heard that device, but not in those days.
    assert filled.search(Search(pi="brick69", since=late.since))["total"] == 0


def test_pages_keep_the_whole_count(filled):
    page = filled.search(Search(limit=1, offset=1))
    assert page["total"] == 3
    assert len(page["devices"]) == 1


def test_no_signal_and_no_fix_are_unknown_not_zero(filled):
    [device] = filled.search(Search(type="ble"))["devices"]
    [heard] = filled.device(device["id"])["heard"]
    assert (device["best_rssi"], heard["rssi"], heard["lat"], heard["lon"]) == (None, None, None, None)


def test_adding_a_drive_again_changes_nothing(filled, add):
    before = filled.summary()
    assert add("brick69", "A.wiglecsv", FIRST) == {"added": False}
    assert filled.summary() == before


def test_a_refused_file_is_noted_so_its_not_sent_again(scans, add):
    assert add("brick69", "bad.wiglecsv", "not a csv\n")["problems"]
    assert scans.files("brick69") == ["bad.wiglecsv"]
    summary = scans.summary()
    assert summary["pis"][0]["refused"] == 1
    assert summary["devices"] == 0


def test_empty_files_cut_off_ends_and_odd_bytes(scans, add):
    assert add("brick69", "empty.wiglecsv", "")["added"]
    assert add("brick69", "header.wiglecsv", HEADER)["rows"] == 0
    odd = HEADER.encode() + row("aa:bb:cc:dd:ee:09", "caf", "2026-10-09 21:15:02").encode().replace(b"caf", b"caf\xe9")
    assert add("brick69", "cut.wiglecsv", odd + b"aa:bb:cc:dd")["rows"] == 1
    assert names(scans) == ["caf\ufffd"]


def test_the_service_takes_drives_and_answers_searches(scans):
    client = create_app(scans).test_client()
    assert client.put("/drives/brick69/A.wiglecsv", data=FIRST).status_code == 201
    assert client.put("/drives/brick69/A.wiglecsv", data=FIRST).status_code == 200
    assert client.get("/drives/brick69").get_json() == ["A.wiglecsv"]
    found = client.get("/search?text=corner&type=&since=&until=&limit=50").get_json()
    assert found["total"] == 1
    assert client.get(f"/devices/{found['devices'][0]['id']}").get_json()["names"] == ["Corner Cafe"]
    assert client.get("/devices/999").status_code == 404
    assert client.get("/summary").get_json()["sightings"] == 4


@pytest.mark.parametrize("query", ["sort=mac;drop", "type=radio", "since=yesterday", "limit=x"])
def test_a_search_that_makes_no_sense_is_refused(scans, query):
    assert create_app(scans).test_client().get(f"/search?{query}").status_code == 400


class ArchivedDrives:
    """A Pi with two drives archived, oldest first as PiClient lists them."""

    def __init__(self):
        self.downloaded = []

    def list_archived(self, extension):
        return [RemoteFile(name=name, path=name, size=len(FIRST), mtime=0) for name in ("A.wiglecsv", "B.wiglecsv")]

    def download(self, remote_file, folder):
        self.downloaded.append(remote_file.name)
        path = folder / remote_file.name
        path.write_text(FIRST)
        return path


@pytest.fixture
def service(scans):
    """scans_client's requests, answered by the real service."""
    client = create_app(scans).test_client()

    def answer(method):
        def ask(url, data=None, timeout=None):
            body = data.read() if hasattr(data, "read") else data
            reply = client.open(url.removeprefix("http://scans"), method=method, data=body)
            response = mock.Mock(status_code=reply.status_code)
            response.json = reply.get_json
            return response

        return ask

    with (
        mock.patch.object(scans_client.requests, "get", answer("GET")),
        mock.patch.object(scans_client.requests, "put", answer("PUT")),
    ):
        yield


def test_the_sync_sends_only_the_drives_that_arent_there_yet(scans, add, service):
    add("brick69", "A.wiglecsv", FIRST)
    pi = ArchivedDrives()
    assert scans_client.index_archived(pi, "brick69", "http://scans/") == 1
    assert pi.downloaded == ["B.wiglecsv"]
    assert scans_client.index_archived(pi, "brick69", "http://scans/") == 0
    assert scans.files("brick69") == ["A.wiglecsv", "B.wiglecsv"]


def test_out_of_time_the_rest_waits_for_the_next_run(scans, service):
    assert scans_client.index_archived(ArchivedDrives(), "brick69", "http://scans", budget_s=-1) == 0
