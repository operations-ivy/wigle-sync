from __future__ import annotations

import shutil
import socket
import sqlite3
from unittest import mock

import pytest

from config import load_friendly
from config import Settings
from observability import RunStats
from pi_client import RemoteFile
from sync import drop_networks
from sync import has_observations
from sync import pi_is_online
from sync import recover_kismet_db
from sync import run
from sync import span_attributes
from sync import stationary
from sync import sync_file
from wigle_client import WigleUnreachable


def test_has_observations(tmp_path):
    header = "WigleWifi-1.4,appRelease=Kismet\nMAC,SSID,AuthMode,FirstSeen\n"
    header_only = tmp_path / "a.wiglecsv"
    header_only.write_text(header)
    with_data = tmp_path / "b.wiglecsv"
    with_data.write_text(header + "aa:bb:cc:dd:ee:ff,home,[WPA2],2026-09-22\n")
    empty_db = tmp_path / "c.kismet"
    empty_db.touch()

    assert not has_observations(header_only)
    assert has_observations(with_data)
    assert not has_observations(empty_db)


def test_recover_kismet_db_rolls_back_hot_journal(tmp_path):
    db = tmp_path / "Kismet-1.kismet"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE devices (mac TEXT)")
    conn.execute("INSERT INTO devices VALUES ('committed')")
    conn.commit()

    # Simulate Kismet dying mid-transaction: snapshot db + hot journal while a write is in flight.
    conn.execute("PRAGMA cache_size=1")
    conn.execute("BEGIN")
    conn.executemany("INSERT INTO devices VALUES (?)", [("uncommitted" * 50,)] * 500)
    crashed = tmp_path / "crashed"
    crashed.mkdir()
    shutil.copy(db, crashed / db.name)
    shutil.copy(f"{db}-journal", crashed / f"{db.name}-journal")
    conn.rollback()
    conn.close()

    recover_kismet_db(crashed / db.name)

    rows = sqlite3.connect(crashed / db.name).execute("SELECT mac FROM devices").fetchall()
    assert rows == [("committed",)]


def test_pi_is_online():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]
        assert pi_is_online("127.0.0.1", port, timeout=1)
    assert not pi_is_online("127.0.0.1", port, timeout=1)
    # PI_HOST is a name: away from home it may not resolve at all.
    assert not pi_is_online("brick69.invalid", port, timeout=1)


def test_wigle_unreachable_defers_the_rest_of_the_run():
    files = [mock.Mock(name=f"f{i}") for i in range(3)]
    stats = RunStats()
    with (
        mock.patch("sync.pi_is_online", return_value=True),
        mock.patch("sync.WigleClient"),
        mock.patch("sync.PiClient") as pi_client,
        mock.patch("sync.sync_file", side_effect=[None, WigleUnreachable("no internet"), None]) as sync_file,
    ):
        pi_client.return_value.list_ready_files.return_value = files
        run(_settings(), stats)

    assert sync_file.call_count == 2  # stopped at the first unreachable upload
    assert stats.deferred == 2
    assert stats.failed == 0
    assert stats.succeeded


def _settings(**over):
    base = dict(
        wigle_api_name="n",
        wigle_api_token="t",
        wigle_donate=False,
        pi_host="pi",
        pi_port=22,
        pi_user="u",
        pi_ssh_key_path="k",
        pi_known_hosts_path=None,
        pi_remote_dir="/r",
        pi_archive_dir="/r/uploaded",
        pi_connect_timeout=1.0,
        pi_probe_timeout=1.0,
        min_file_age_seconds=300,
        file_extensions=(".kismet", ".wiglecsv"),
        compress=False,
    )
    return Settings(**{**base, **over})


def test_kismet_dbs_are_archived_on_the_pi_without_download_or_upload():
    pi, wigle, stats = mock.Mock(), mock.Mock(), RunStats()
    db = RemoteFile("Kismet-1.kismet", "/r/Kismet-1.kismet", 150_000_000, 0, journal_name="Kismet-1.kismet-journal")
    sync_file(pi, wigle, db, _settings(), stats)
    pi.download.assert_not_called()
    wigle.upload.assert_not_called()
    pi.archive.assert_called_once_with(db)
    assert (stats.archived_kept, stats.uploaded) == (1, 0)


# A full header, and rows that pass the format check (wiglecsv.py).
FULL_HEADER = (
    "WigleWifi-1.4,appRelease=Kismet\n"
    "MAC,SSID,AuthMode,FirstSeen,Channel,RSSI,CurrentLatitude,CurrentLongitude,AltitudeMeters,AccuracyMeters,Type\n"
)


def _row(mac, ssid, lat=40.0):
    return f"{mac},{ssid},[ESS],2026-10-23 00:00:00,6,-60,{lat},-75.0,0,0,WIFI\n"


def test_wiglecsv_is_still_uploaded(tmp_path):
    csv = tmp_path / "Kismet-1.wiglecsv"
    csv.write_text(FULL_HEADER + _row("aa:bb:cc:dd:ee:ff", "x") + _row("aa:bb:cc:dd:ee:fe", "y", lat=40.01))
    pi, wigle, stats = mock.Mock(), mock.Mock(), RunStats()
    pi.download.return_value = csv
    wigle.upload.return_value = {"results": []}
    remote = RemoteFile("Kismet-1.wiglecsv", "/r/Kismet-1.wiglecsv", csv.stat().st_size, 0)
    sync_file(pi, wigle, remote, _settings(), stats)
    wigle.upload.assert_called_once()
    pi.archive.assert_called_once_with(remote)
    assert (stats.uploaded, stats.archived_kept) == (1, 0)


def test_span_attributes_are_plain_values():
    # A span drops a Counter with a warning ("Invalid type Counter"), as the
    # 0.1.9 trial showed: detections go one attribute per kind instead.
    stats = RunStats(uploaded=2)
    stats.detections.update({"flock": 3})
    attrs = span_attributes(stats)
    assert attrs["sync.uploaded"] == 2 and attrs["sync.detections.flock"] == 3
    assert "sync.detections" not in attrs
    assert all(isinstance(v, (bool, str, bytes, int, float)) for v in attrs.values())


def _wiglecsv(tmp_path, fixes, name="Kismet-1.wiglecsv"):
    header = (
        "WigleWifi-1.4,appRelease=Kismet\n"
        "MAC,SSID,AuthMode,FirstSeen,Channel,RSSI,CurrentLatitude,CurrentLongitude,AltitudeMeters,AccuracyMeters,Type\n"
    )
    rows = "".join(
        f"aa:00:00:00:00:{i:02x},x,[ESS],2026-10-23 00:00:{i % 60:02d},6,-60,{lat},{lon},0,0,WIFI\n"
        for i, (lat, lon) in enumerate(fixes)
    )
    path = tmp_path / name
    path.write_text(header + rows)
    return path


def test_a_session_that_never_moved_is_stationary(tmp_path):
    # GPS wandering indoors: tens of metres around one spot (made-up coordinates).
    assert stationary(_wiglecsv(tmp_path, [(40.0, -75.0), (40.0003, -75.0004), (39.9998, -75.0002)]))


def test_a_drive_is_not_stationary(tmp_path):
    assert not stationary(_wiglecsv(tmp_path, [(40.0, -75.0), (40.0, -75.0), (40.01, -75.0)]))


def test_no_fixes_is_not_judged(tmp_path):
    assert not stationary(_wiglecsv(tmp_path, [(0.0, 0.0)]))
    db = tmp_path / "Kismet-1.kismet"
    db.write_bytes(b"SQLite format 3\0")
    assert not stationary(db)


def test_stationary_sessions_are_archived_without_upload(tmp_path):
    csv = _wiglecsv(tmp_path, [(40.0, -75.0), (40.0001, -75.0001)])
    pi, wigle, stats = mock.Mock(), mock.Mock(), RunStats()
    pi.download.return_value = csv
    remote = RemoteFile(csv.name, f"/r/{csv.name}", csv.stat().st_size, 0)
    sync_file(pi, wigle, remote, _settings(), stats)
    wigle.upload.assert_not_called()
    pi.archive.assert_called_once_with(remote)
    assert (stats.archived_stationary, stats.uploaded) == (1, 0)


def test_the_pis_own_radios_are_left_out_of_the_upload(tmp_path):
    csv = tmp_path / "Kismet-1.wiglecsv"
    csv.write_text("WigleWifi-1.4\nMAC,SSID\nB8:27:EB:00:00:01,car\naa:bb:cc:dd:ee:ff,x\n")
    assert drop_networks(csv, frozenset({"b8:27:eb:00:00:01"})) == 1
    assert csv.read_text() == "WigleWifi-1.4\nMAC,SSID\naa:bb:cc:dd:ee:ff,x\n"


def test_no_own_radios_leaves_the_file_alone(tmp_path):
    csv = tmp_path / "Kismet-1.wiglecsv"
    csv.write_text("WigleWifi-1.4\nMAC,SSID\naa:bb:cc:dd:ee:ff,x\n")
    assert drop_networks(csv, frozenset()) == 0
    assert csv.read_text() == "WigleWifi-1.4\nMAC,SSID\naa:bb:cc:dd:ee:ff,x\n"


def test_an_ssid_that_isnt_utf8_survives_the_rewrite(tmp_path):
    csv = tmp_path / "Kismet-1.wiglecsv"
    csv.write_bytes(b"WigleWifi-1.4\nMAC,SSID\nb8:27:eb:00:00:01,car\naa:bb:cc:dd:ee:ff,caf\xe9\n")
    assert drop_networks(csv, frozenset({"b8:27:eb:00:00:01"})) == 1
    assert csv.read_bytes() == b"WigleWifi-1.4\nMAC,SSID\naa:bb:cc:dd:ee:ff,caf\xe9\n"


def test_sync_file_uploads_without_the_own_radios(tmp_path):
    csv = tmp_path / "Kismet-1.wiglecsv"
    kept = _row("aa:bb:cc:dd:ee:ff", "x") + _row("aa:bb:cc:dd:ee:fe", "y", lat=40.01)
    csv.write_text(FULL_HEADER + _row("b8:27:eb:00:00:01", "car") + kept)
    pi, wigle, stats = mock.Mock(), mock.Mock(), RunStats()
    pi.download.return_value = csv
    uploaded = []

    def fake_upload(path):
        uploaded.append(path.read_text())
        return {"results": []}

    wigle.upload.side_effect = fake_upload
    remote = RemoteFile(csv.name, f"/r/{csv.name}", csv.stat().st_size, 0)
    sync_file(pi, wigle, remote, _settings(), stats, own_radios=frozenset({"b8:27:eb:00:00:01"}))
    assert uploaded == [FULL_HEADER + kept]


def test_every_pi_is_synced_and_one_failing_does_not_stop_the_next():
    stats = RunStats()
    synced = []

    def sync_pi(settings, stats, dry_run):
        synced.append(settings.pi_host)
        if settings.pi_host == "a":
            raise OSError("no log dir")
        stats.pis[settings.pi_host] = stats.pi_online = True

    with mock.patch("sync.sync_pi", side_effect=sync_pi):
        run(_settings(pi_hosts=("a", "b")), stats)
    assert synced == ["a", "b"]
    assert (stats.failed, stats.pis, stats.pi_online) == (1, {"b": True}, True)


@pytest.mark.parametrize(
    ("pi_hosts", "expected"),
    [(None, ("brick69",)), ("", ("brick69",)), (" brick69, scootypuffsr ,", ("brick69", "scootypuffsr"))],
)
def test_pi_hosts_or_else_pi_host(monkeypatch, pi_hosts, expected):
    monkeypatch.setenv("WIGLE_API_NAME", "n")
    monkeypatch.setenv("WIGLE_API_TOKEN", "t")
    monkeypatch.setenv("PI_HOST", "brick69")
    if pi_hosts is None:
        monkeypatch.delenv("PI_HOSTS", raising=False)
    else:
        monkeypatch.setenv("PI_HOSTS", pi_hosts)
    s = Settings.from_env()
    assert s.hosts == expected
    assert s.pi_host == "brick69"


def test_each_pis_settings_are_its_own(monkeypatch):
    monkeypatch.setenv("WIGLE_API_NAME", "n")
    monkeypatch.setenv("WIGLE_API_TOKEN", "t")
    monkeypatch.setenv("PI_HOSTS", "brick69,scootypuffsr")
    one = Settings.from_env().for_host("scootypuffsr")
    assert one.pi_host == "scootypuffsr"
    assert one.hosts == ("scootypuffsr",)


def test_a_pi_can_have_its_own_log_dir(monkeypatch):
    monkeypatch.setenv("WIGLE_API_NAME", "n")
    monkeypatch.setenv("WIGLE_API_TOKEN", "t")
    monkeypatch.setenv("PI_HOSTS", "brick69,bigragnar")
    monkeypatch.setenv("PI_REMOTE_DIRS", "bigragnar=/var/log/wardrive/")
    monkeypatch.delenv("PI_REMOTE_DIR", raising=False)
    monkeypatch.delenv("PI_ARCHIVE_DIR", raising=False)
    s = Settings.from_env()
    ragnar, brick69 = s.for_host("bigragnar"), s.for_host("brick69")
    assert (ragnar.pi_remote_dir, ragnar.pi_archive_dir) == ("/var/log/wardrive/", "/var/log/wardrive/uploaded")
    assert (brick69.pi_remote_dir, brick69.pi_archive_dir) == ("/var/log/kismet", "/var/log/kismet/uploaded")


@pytest.mark.parametrize("value", ["bigragnar", "bigragnar=", "=/x"])
def test_pi_remote_dirs_must_be_pairs(monkeypatch, value):
    monkeypatch.setenv("WIGLE_API_NAME", "n")
    monkeypatch.setenv("WIGLE_API_TOKEN", "t")
    monkeypatch.setenv("PI_HOST", "brick69")
    monkeypatch.setenv("PI_REMOTE_DIRS", value)
    with pytest.raises(ValueError, match="key=value"):
        Settings.from_env()


def test_friendly_networks_go_by_mac_or_exact_ssid(tmp_path):
    csv = tmp_path / "Ragnar-1.wiglecsv"
    csv.write_text(
        "WigleWifi-1.4\nMAC,SSID\n"
        "02:00:00:00:00:01,anything\n"
        "02:00:00:00:00:02,Next Door\n"
        '02:00:00:00:00:03,"Next Door, upstairs"\n'
        "02:00:00:00:00:04,next door\n"
    )
    assert drop_networks(csv, frozenset({"02:00:00:00:00:01"}), frozenset({"Next Door", "Next Door, upstairs"})) == 3
    assert csv.read_text() == "WigleWifi-1.4\nMAC,SSID\n02:00:00:00:00:04,next door\n"


def test_friendly_list_loads_from_yaml(tmp_path):
    path = tmp_path / "friendly.yaml"
    path.write_text('macs:\n  - "02:00:00:00:00:AA"\nssids:\n  - "Next Door"\n')
    assert load_friendly(str(path)) == (frozenset({"02:00:00:00:00:aa"}), frozenset({"Next Door"}))
    assert load_friendly(None) == (frozenset(), frozenset())


def test_a_friendly_list_that_cant_be_read_stops_the_run(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_friendly(str(tmp_path / "missing.yaml"))
    bad = tmp_path / "bad.yaml"
    bad.write_text("- just a list\n")
    with pytest.raises(ValueError, match="mapping"):
        load_friendly(str(bad))


def test_sync_file_leaves_friendly_networks_out(tmp_path):
    csv = tmp_path / "Ragnar-1.wiglecsv"
    kept = _row("aa:bb:cc:dd:ee:ff", "x") + _row("aa:bb:cc:dd:ee:fe", "y", lat=40.01)
    csv.write_text(FULL_HEADER + _row("02:00:00:00:00:01", "Next Door") + kept)
    pi, wigle, stats = mock.Mock(), mock.Mock(), RunStats()
    pi.download.return_value = csv
    uploaded = []

    def fake_upload(path):
        uploaded.append(path.read_text())
        return {"results": []}

    wigle.upload.side_effect = fake_upload
    remote = RemoteFile(csv.name, f"/r/{csv.name}", csv.stat().st_size, 0)
    sync_file(pi, wigle, remote, _settings(compress=False, friendly_ssids=frozenset({"Next Door"})), stats)
    assert uploaded == [FULL_HEADER + kept]
