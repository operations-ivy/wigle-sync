"""pi/ragnarexport/ragnar_export.py: which sessions it writes, and how."""

from __future__ import annotations

import sys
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


def test_writes_the_csv_whole_under_its_session_name(tmp_path):
    out, tmp = tmp_path / "out", tmp_path / "tmp"
    out.mkdir()
    tmp.mkdir()
    target = ragnar_export.write_csv("20261215_113506", b"WigleWifi-1.4\nMAC,SSID\n", out, tmp)
    assert target == out / "Ragnar-20261215_113506.wiglecsv"
    assert target.read_bytes() == b"WigleWifi-1.4\nMAC,SSID\n"
    assert target.stat().st_mode & 0o777 == 0o644
    assert list(tmp.iterdir()) == []


def test_refuses_what_isnt_a_wigle_csv(tmp_path):
    with pytest.raises(ValueError, match="not a WiGLE CSV"):
        ragnar_export.write_csv("x", b'{"error": "boom"}', tmp_path, tmp_path)
    assert list(tmp_path.iterdir()) == []
