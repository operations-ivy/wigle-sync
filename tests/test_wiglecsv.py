from __future__ import annotations

from datetime import datetime
from datetime import timezone
from unittest import mock

import pytest

import wiglecsv
import wiglecsv_rules
from observability import RunStats
from pi_client import RemoteFile
from sync import sync_file
from tests.test_sync import _settings

PRE_HEADER = (
    "WigleWifi-1.4,appRelease=Ragnar,model=RaspberryPi,release=1.0,device=Ragnar,display=EPD,board=RPi,brand=Ragnar\n"
)
COLUMNS = (
    "MAC,SSID,AuthMode,FirstSeen,Channel,RSSI,CurrentLatitude,CurrentLongitude,AltitudeMeters,AccuracyMeters,Type\n"
)
HEADER = PRE_HEADER + COLUMNS
# Made-up networks, in the shapes Kismet and Ragnar write them.
WIFI = "02:00:00:00:00:01,net,[WPA2-PSK-CCMP][ESS],2026-12-16 21:07:15,6,-62,40.0,-75.0,90.3,,WIFI\n"
BT = "02:00:00:00:00:02,,[BT],2026-12-16 21:07:51,0,-93,40.01,-75.0,90.1,,BT\n"
KISMET = "02:00:00:00:00:03,,[WPS][ESS],2026-12-16 21:05:00,6,-85,40.0,-75.01,0.000000,0,WIFI\n"
NOW = datetime(2026, 12, 17, tzinfo=timezone.utc).timestamp()


@pytest.fixture(autouse=True)
def pinned_clock(monkeypatch):
    """The FirstSeen rule's "a day from now", at NOW."""
    monkeypatch.setattr(wiglecsv_rules, "clock", lambda: NOW)


def _check(tmp_path, text, name="any-name-at-all.wiglecsv"):
    path = tmp_path / name
    path.write_bytes(text.encode("utf-8", errors="surrogateescape"))
    return wiglecsv.check(path)


def test_kismet_and_ragnar_rows_are_accepted_whatever_the_name(tmp_path):
    verdict = _check(tmp_path, HEADER + WIFI + BT + KISMET, name="Something-else.wiglecsv")
    assert verdict.accepted and verdict.rows == 3 and verdict.cut_off == 0


def test_captured_at_is_the_earliest_first_seen_in_utc(tmp_path):
    verdict = _check(tmp_path, HEADER + WIFI + BT + KISMET)
    assert verdict.captured_at == datetime(2026, 12, 16, 21, 5, tzinfo=timezone.utc).timestamp()


def test_an_empty_or_header_only_file_is_accepted_with_no_rows(tmp_path):
    assert _check(tmp_path, "").accepted
    verdict = _check(tmp_path, HEADER)
    assert verdict.accepted and verdict.rows == 0 and verdict.captured_at is None


def test_extra_columns_from_a_newer_format_are_fine(tmp_path):
    header = PRE_HEADER.replace("1.4", "1.6") + COLUMNS.rstrip("\n") + ",Frequency\n"
    assert _check(tmp_path, header + WIFI.rstrip("\n") + ",2437\n").accepted


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("MAC,SSID\n" + WIFI, "pre-header"),
        (PRE_HEADER, "no header line"),
        (PRE_HEADER + "MAC,SSID,FirstSeen\n" + WIFI, "the header has no AuthMode"),
        (PRE_HEADER + COLUMNS.rstrip("\n") + ",MAC\n", "names a column twice"),
    ],
)
def test_a_wrong_pre_header_or_header_is_refused(tmp_path, text, problem):
    verdict = _check(tmp_path, text)
    assert not verdict.accepted and problem in verdict.problems[0]


@pytest.mark.parametrize(
    ("row", "problem"),
    [
        (WIFI.replace(",WIFI\n", "\n"), "the wrong number of fields"),
        (WIFI.replace(",WIFI\n", ",WIFIX\n"), "an unknown Type"),
        (WIFI.replace("02:00:00:00:00:01", "02-00-00-00-00-01"), "a malformed MAC"),
        (WIFI.replace("2026-12-16 21:07:15", "1970-01-01 00:00:05"), "FirstSeen"),
        (WIFI.replace("2026-12-16 21:07:15", "2027-06-01 00:00:00"), "FirstSeen"),
        (WIFI.replace("2026-12-16 21:07:15", "16/12/2026 21:07"), "FirstSeen"),
        (WIFI.replace(",6,-62,", ",six,-62,"), "Channel"),
        (WIFI.replace(",-62,", ",-62.5,"), "RSSI"),
        (WIFI.replace("40.0,-75.0", "91.0,-75.0"), "off the globe"),
        (WIFI.replace("40.0,-75.0", "nan,-75.0"), "off the globe"),
        (WIFI.replace(",90.3,", ",high,"), "AltitudeMeters"),
    ],
)
def test_a_bad_row_anywhere_but_the_end_refuses_the_file(tmp_path, row, problem):
    verdict = _check(tmp_path, HEADER + WIFI + row + BT)
    assert not verdict.accepted
    assert problem in verdict.problems[0] and "line 4" in verdict.problems[0]


def test_a_header_refusal_names_every_missing_column(tmp_path):
    verdict = _check(tmp_path, PRE_HEADER + "MAC,SSID,AuthMode,FirstSeen,Channel,RSSI,Type\n")
    assert verdict.problems == tuple(
        f"the header has no {name} column"
        for name in ("CurrentLatitude", "CurrentLongitude", "AltitudeMeters", "AccuracyMeters")
    )


def test_cell_rows_need_no_mac(tmp_path):
    cell = "310260_12345_67890,T-Mobile,LTE;us,2026-12-16 21:07:15,66,-90,40.0,-75.0,90,5,LTE\n"
    assert _check(tmp_path, HEADER + cell).accepted


def test_problems_never_quote_a_value(tmp_path):
    secret = WIFI.replace("net,", "My Home Network,").replace(",WIFI\n", ",NOPE\n")
    verdict = _check(tmp_path, HEADER + secret + WIFI)
    assert not verdict.accepted
    assert "My Home Network" not in " ".join(verdict.problems)
    assert "02:00:00:00:00:01" not in " ".join(verdict.problems)


def test_problems_are_summarised_by_kind(tmp_path):
    bad = WIFI.replace(",WIFI\n", ",NOPE\n")
    verdict = _check(tmp_path, HEADER + bad * 3 + WIFI)
    assert verdict.problems == ("3 rows with an unknown Type (first at line 3)",)


def test_a_write_cut_short_at_the_end_is_accepted_and_trimmed(tmp_path):
    # As Kismet leaves it when the power goes: NUL padding over a half line.
    tail = "\0" * 32 + "][ESS],2026-12-16 21:12:04,1,-106,40.0,-75.0,6\n" + "\0" * 40
    path = tmp_path / "cut.wiglecsv"
    path.write_text(HEADER + WIFI + BT + tail)
    verdict = wiglecsv.check(path)
    assert verdict.accepted and verdict.rows == 2 and verdict.cut_off == 2
    wiglecsv.trim(path, verdict.cut_off)
    assert path.read_text() == HEADER + WIFI + BT


def test_an_unfinished_last_line_is_cut_off(tmp_path):
    verdict = _check(tmp_path, HEADER + WIFI + "02:00:00:00:00:09,x,[ESS],2026-12")
    assert verdict.accepted and verdict.cut_off == 1 and verdict.rows == 1


def test_a_complete_last_line_without_a_newline_is_kept(tmp_path):
    verdict = _check(tmp_path, HEADER + WIFI + BT.rstrip("\n"))
    assert verdict.accepted and verdict.cut_off == 0 and verdict.rows == 2


def test_a_cut_short_line_in_the_middle_still_refuses(tmp_path):
    verdict = _check(tmp_path, HEADER + WIFI + "\0" * 10 + "\n" + BT)
    assert not verdict.accepted


def test_non_utf8_ssids_are_not_a_problem(tmp_path):
    row = WIFI.replace("net,", "caf\udce9,")
    assert _check(tmp_path, HEADER + row).accepted


def test_an_unreadable_file_is_refused_not_raised(tmp_path):
    verdict = wiglecsv.check(tmp_path / "missing.wiglecsv")
    assert not verdict.accepted and verdict.problems[0].startswith("unreadable")


# Kismet 2026-10-R1: 14 columns in the header, 12 fields in a Wi-Fi row, 14 in a Bluetooth one.
KISMET_HEADER = (
    "WigleWifi-1.6,appRelease=Kismet202610R1,model=Kismet,release=2026.10.R1,device=kismet,display=kismet,"
    "board=kismet,brand=Kismet,star=Sol,body=3,subBody=0\n"
    "MAC,SSID,AuthMode,FirstSeen,Channel,Frequency,RSSI,CurrentLatitude,CurrentLongitude,"
    "AltitudeMeters,AccuracyMeters,RCOIs,MfgrId,Type\n"
)
KISMET_WIFI = '02:00:00:00:00:04,"a, b",[ESS],2026-12-16 21:05:00,149,5745000,-48,40.0,-75.0,0.000000,0,WIFI\n'
KISMET_WIFI_FILLED = KISMET_WIFI.replace(",0,WIFI\n", ",0,,,WIFI\n")
KISMET_BLE = "02:00:00:00:00:05,,Misc [LE],2026-12-16 21:06:00,0,,-64,40.01,-75.0,0.000000,0,,,BLE\n"


def test_the_columns_kismet_leaves_out_of_wifi_rows_are_put_back(tmp_path):
    path = tmp_path / "kismet.wiglecsv"
    path.write_text(KISMET_HEADER + KISMET_WIFI + KISMET_BLE)
    verdict = wiglecsv.check(path)
    assert verdict.accepted and verdict.rows == 2 and verdict.omitted == 1
    wiglecsv.fill_omitted(path)
    assert path.read_text() == KISMET_HEADER + KISMET_WIFI_FILLED + KISMET_BLE
    assert wiglecsv.check(path).omitted == 0


@pytest.mark.parametrize(
    ("row", "problem"),
    [
        (KISMET_WIFI.replace(",0,WIFI", ",WIFI"), "the wrong number of fields"),
        (KISMET_WIFI.replace(",0,WIFI", ",0,,WIFI"), "the wrong number of fields"),
        (KISMET_WIFI.replace(",WIFI", ",WIFIX"), "an unknown Type"),
        (KISMET_WIFI.replace(",-48,", ",loud,"), "RSSI"),
    ],
)
def test_a_kismet_row_wrong_in_any_other_way_is_still_refused(tmp_path, row, problem):
    verdict = _check(tmp_path, KISMET_HEADER + KISMET_WIFI + row + KISMET_BLE)
    assert not verdict.accepted and problem in verdict.problems[0]


# The gate in sync_file.


def _sync(tmp_path, text, ledger=None):
    path = tmp_path / "Ragnar-20261216_145821.wiglecsv"
    path.write_text(text)
    pi, wigle, stats = mock.Mock(), mock.Mock(), RunStats()
    pi.download.return_value = path
    uploaded = []

    def fake_upload(upload_path):
        uploaded.append(upload_path.read_text())
        return {"results": {"transids": [{"transId": "20261216-00001"}]}}

    wigle.upload.side_effect = fake_upload
    remote = RemoteFile(path.name, f"/r/{path.name}", path.stat().st_size, 0)
    sync_file(pi, wigle, remote, _settings(compress=False), stats, ledger)
    return pi, wigle, stats, uploaded


def test_a_refused_file_is_left_on_the_pi_untouched(tmp_path):
    pi, wigle, stats, _ = _sync(tmp_path, "MAC,SSID\n" + WIFI)
    wigle.upload.assert_not_called()
    pi.archive.assert_not_called()
    assert (stats.rejected, stats.uploaded, stats.failed) == (1, 0, 0)


def test_a_check_that_breaks_refuses_the_file(tmp_path):
    with mock.patch("wiglecsv.check", side_effect=RuntimeError("boom")):
        pi, wigle, stats, _ = _sync(tmp_path, HEADER + WIFI + BT)
    wigle.upload.assert_not_called()
    pi.archive.assert_not_called()
    assert stats.rejected == 1


def test_a_trim_that_breaks_refuses_the_file(tmp_path):
    with mock.patch("wiglecsv.trim", side_effect=OSError("disk full")):
        pi, wigle, stats, _ = _sync(tmp_path, HEADER + WIFI + BT + "\0" * 20)
    wigle.upload.assert_not_called()
    assert stats.rejected == 1


def test_the_cut_off_tail_never_reaches_wigle(tmp_path):
    _, _, stats, uploaded = _sync(tmp_path, HEADER + WIFI + BT + "\0" * 20)
    assert stats.uploaded == 1 and uploaded == [HEADER + WIFI + BT]


def test_wigle_gets_kismets_rows_whole(tmp_path):
    _, _, stats, uploaded = _sync(tmp_path, KISMET_HEADER + KISMET_WIFI + KISMET_BLE + "\0" * 20)
    assert stats.uploaded == 1 and uploaded == [KISMET_HEADER + KISMET_WIFI_FILLED + KISMET_BLE]


def test_a_fill_that_breaks_refuses_the_file(tmp_path):
    with mock.patch("wiglecsv.fill_omitted", side_effect=OSError("disk full")):
        _, wigle, stats, _ = _sync(tmp_path, KISMET_HEADER + KISMET_WIFI + KISMET_BLE)
    wigle.upload.assert_not_called()
    assert stats.rejected == 1


def test_the_capture_time_from_the_data_goes_in_the_ledger(tmp_path):
    ledger = mock.Mock()
    ledger.uploaded.return_value = None
    _sync(tmp_path, HEADER + WIFI + BT, ledger=ledger)
    fields = ledger.record.call_args.kwargs
    assert fields["captured_at"] == datetime(2026, 12, 16, 21, 7, 15, tzinfo=timezone.utc).timestamp()
