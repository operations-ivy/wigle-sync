"""pi/ragnarexport/ragnar_export.py: which sessions it writes, and how."""

from __future__ import annotations

import csv
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pi" / "ragnarexport"))
import ragnar_export  # noqa: E402

SESSIONS = [
    {"session_id": "20261215_113506", "end_time": "2026-12-15T17:27:04+00:00"},
    {"session_id": "20261214_220617", "end_time": None},  # cut off by power loss
    {"session_id": "20261216_090000", "end_time": None},  # live
    {"session_id": "20261213_000000", "end_time": "2026-12-13T01:00:00+00:00"},
    {"session_id": "../etc", "end_time": None},
    {},
]


def test_exports_finished_sessions_once_oldest_first():
    done = {"20261213_000000"}
    assert ragnar_export.to_export(SESSIONS, "20261216_090000", done) == ["20261214_220617", "20261215_113506"]


def test_with_nothing_live_a_session_with_no_end_counts_as_finished():
    assert "20261216_090000" in ragnar_export.to_export(SESSIONS, None, set())


def test_state_is_one_id_a_line(tmp_path):
    assert ragnar_export.read_state(tmp_path / "missing") == set()
    (tmp_path / "exported").write_text("a\n\nb\n")
    assert ragnar_export.read_state(tmp_path / "exported") == {"a", "b"}


def test_writes_the_csv_whole_and_with_no_rows_under_its_session_id(tmp_path):
    out, tmp = tmp_path / "out", tmp_path / "tmp"
    out.mkdir()
    tmp.mkdir()
    target = ragnar_export.write_csv("20261215_113506", b"WigleWifi-1.4\nMAC,SSID\n", out, tmp)
    assert target == out / "Ragnar-20261215_113506.wiglecsv"
    assert target.read_bytes() == b"WigleWifi-1.4\nMAC,SSID\n"
    assert target.stat().st_mode & 0o777 == 0o644
    assert list(tmp.iterdir()) == []


COLUMNS = "MAC,SSID,AuthMode,FirstSeen,Channel,RSSI,CurrentLatitude,CurrentLongitude,AltitudeMeters,AccuracyMeters,Type"
ROW = '02:00:00:00:00:01,"a, b",[ESS],{},6,-62,40.0,-75.0,90.3,,WIFI'
LATER, EARLIER = "2026-12-29 15:29:00", "2026-12-29 15:28:35"


def _drive(*times):
    return "\n".join(["WigleWifi-1.4", COLUMNS, *(ROW.format(seen) for seen in times)]).encode() + b"\n"


@pytest.fixture
def new_york(monkeypatch):
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_a_drive_is_named_by_its_first_sighting_not_a_clock_that_was_behind(tmp_path, new_york):
    target = ragnar_export.write_csv("20261220_155352", _drive(LATER, "", EARLIER), tmp_path, tmp_path)
    assert target.name == "Ragnar-20261229_102835.wiglecsv"


def test_rows_that_cant_be_read_leave_the_session_id(tmp_path):
    content = _drive(EARLIER) + b'"' + b"x" * (csv.field_size_limit() + 1)
    target = ragnar_export.write_csv("20261220_155352", content, tmp_path, tmp_path)
    assert target.name == "Ragnar-20261220_155352.wiglecsv"


@pytest.mark.parametrize("folder", ["", "uploaded"])
def test_a_name_already_taken_falls_back_to_the_session_id(tmp_path, new_york, folder):
    (tmp_path / "uploaded").mkdir()
    taken = tmp_path / folder / "Ragnar-20261229_102835.wiglecsv"
    taken.write_bytes(b"another drive")
    target = ragnar_export.write_csv("20261220_155352", _drive(EARLIER), tmp_path, tmp_path)
    assert target.name == "Ragnar-20261220_155352.wiglecsv"
    assert taken.read_bytes() == b"another drive"


def test_refuses_what_isnt_a_wigle_csv(tmp_path):
    with pytest.raises(ValueError, match="not a WiGLE CSV"):
        ragnar_export.write_csv("x", b'{"error": "boom"}', tmp_path, tmp_path)
    assert list(tmp_path.iterdir()) == []


ALL_OFF = {"auto_upload": False, "wigle_api_token": "", "adsb_wardrift_auto": False, "pushover_enabled": False}


def test_nothing_to_turn_off_when_every_upload_is_off():
    assert ragnar_export.uploads_on(ALL_OFF) == {}


def test_finds_each_upload_left_on_by_its_api():
    config = ALL_OFF | {"auto_upload": True, "wigle_api_token": "abc", "pushover_enabled": True}
    assert ragnar_export.uploads_on(config) == {
        "/api/wardriving/upload-config": {"auto_upload": False, "wigle_api_token": ""},
        "/api/config": {"pushover_enabled": False},
    }


def test_turns_uploads_off_and_says_so(monkeypatch):
    config = ALL_OFF | {"auto_upload": True}
    posted = []

    def post(path, body):
        posted.append(path)
        config.update(body)

    monkeypatch.setattr(ragnar_export, "_get", lambda path: json.dumps(config).encode())
    monkeypatch.setattr(ragnar_export, "_post", post)
    assert ragnar_export.keep_uploads_off() is False
    assert posted == ["/api/wardriving/upload-config"]
    assert ragnar_export.keep_uploads_off() is True


def test_an_upload_that_wont_turn_off_is_an_error(monkeypatch):
    stuck = json.dumps(ALL_OFF | {"pushover_enabled": True}).encode()
    monkeypatch.setattr(ragnar_export, "_get", lambda path: stuck)
    monkeypatch.setattr(ragnar_export, "_post", lambda path, body: None)
    with pytest.raises(RuntimeError, match="still on"):
        ragnar_export.keep_uploads_off()


def test_a_failed_write_leaves_no_temp_file(tmp_path, monkeypatch):
    def fail(self, target):
        raise OSError("disk full")

    monkeypatch.setattr(Path, "replace", fail)
    with pytest.raises(OSError, match="disk full"):
        ragnar_export.write_csv("x", b"WigleWifi-1.4\n", tmp_path / "missing", tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_run_exports_once_and_keeps_uploads_off(tmp_path, monkeypatch, new_york):
    api = {
        "/api/wardriving/status": {"session_id": "live"},
        "/api/wardriving/sessions": {"sessions": [{"session_id": "live"}, {"session_id": "done"}]},
        "/api/config": ALL_OFF,
    }

    def get(path):
        if path.startswith("/api/wardriving/export/"):
            return _drive(EARLIER)
        return json.dumps(api[path]).encode()

    monkeypatch.setattr(ragnar_export, "_get", get)
    monkeypatch.setattr(ragnar_export, "OUT_DIR", tmp_path / "out")
    monkeypatch.setattr(ragnar_export, "STATE", tmp_path / "state" / "exported")
    assert ragnar_export.run() == 0
    assert [path.name for path in (tmp_path / "out").iterdir()] == ["Ragnar-20261229_102835.wiglecsv"]
    (tmp_path / "out" / "Ragnar-20261229_102835.wiglecsv").unlink()  # wigle-sync archived it
    assert ragnar_export.run() == 0
    assert list((tmp_path / "out").iterdir()) == []


def test_run_fails_when_ragnar_had_its_uploads_on(tmp_path, monkeypatch):
    config = ALL_OFF | {"auto_upload": True}
    api = {"/api/wardriving/status": {}, "/api/wardriving/sessions": {"sessions": []}}
    monkeypatch.setattr(ragnar_export, "_get", lambda path: json.dumps(api.get(path, config)).encode())
    monkeypatch.setattr(ragnar_export, "_post", lambda path, body: config.update(body))
    monkeypatch.setattr(ragnar_export, "OUT_DIR", tmp_path / "out")
    monkeypatch.setattr(ragnar_export, "STATE", tmp_path / "state" / "exported")
    assert ragnar_export.run() == 1
    assert config["auto_upload"] is False
