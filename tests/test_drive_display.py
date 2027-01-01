"""pi/display: the touchscreen dashboard, its data and its taps, without a
screen (pygame draws on a plain surface)."""

from __future__ import annotations

import dataclasses
import os
import re
import threading
from datetime import datetime
from unittest.mock import Mock

import drive_data as data
import pytest

pygame = pytest.importorskip("pygame")

import drive_art as art  # noqa: E402

from tests.conftest import load_script  # noqa: E402
from tests.conftest import PI  # noqa: E402

display = load_script("drive_display", PI / "display" / "drive-display.py")


def record(**changes):
    """A Kismet device record, as /devices/last-time gives one."""
    return {
        "kismet.device.base.macaddr": "02:00:00:00:00:01",
        "kismet.device.base.commonname": "DemoNet",
        "kismet.device.base.phyname": "IEEE802.11",
        "kismet.device.base.first_time": 1000,
        "kismet.device.base.channel": "149",
        "kismet.device.base.frequency": 5745000,
        "kismet.device.base.crypt": "WPA2 WPA2-PSK AES-CCMP",
        "kismet.device.base.manuf": "Example Corp",
        "signal": -61,
        "ssid": "DemoNet",
        "services": 0,
        "company": 0,
    } | changes


def test_a_network():
    assert data.parse_device(record()) == data.Device("DemoNet", "wifi", 1000.0, -61, "149", "5", "WPA2")


def test_fields_kismet_lacks_are_zero():
    device = data.parse_device(record(ssid=0, signal=0))
    assert (device.name, device.signal) == ("[hidden]", None)


def test_a_nameless_bluetooth_device_shows_its_maker():
    mac = "02:00:00:00:00:02"
    device = data.parse_device(
        record(
            **{
                "kismet.device.base.phyname": "Bluetooth",
                "kismet.device.base.macaddr": mac,
                "kismet.device.base.commonname": mac,
            },
            ssid=0,
        )
    )
    assert (device.name, device.band, device.security) == ("[Example Corp]", "BT", "")


def test_alerts():
    flock = data.parse_device(record(**{"kismet.device.base.macaddr": "B4:1E:52:00:00:01"}))
    follows = data.parse_device(record(), frozenset({"02:00:00:00:00:01"}))
    assert (flock.alert, follows.alert, data.parse_device(record()).alert) == ("flock", "follows", None)


def test_other_phys_are_left_out():
    assert data.parse_device(record(**{"kismet.device.base.phyname": "RTL433"})) is None


@pytest.mark.parametrize(
    "crypt, word",
    [
        ("Open", "OPEN"),
        ("WPA3 WPA3-PSK WPA3-SAE AES-CCMP", "WPA3"),
        ("WEP", "WEP"),
        ("WPA WPA-PSK TKIP", "WPA"),
        ("", "?"),
    ],
)
def test_security(crypt, word):
    assert data.security_of(crypt) == word


@pytest.mark.parametrize("khz, band", [(2412000, "2.4"), (5180000, "5"), (5955000, "6"), (0, "")])
def test_band(khz, band):
    assert data.band_of(khz) == band


def test_minutes_count_what_is_new():
    minutes = data.Minutes(length=4)
    for total, now in ((100, 0), (105, 30), (112, 61), (None, 125), (115, 190)):
        minutes.add(total, now)
    assert list(minutes.counts) == [5, 7, 0, 3]


def test_minutes_after_kismet_restarts():
    minutes = data.Minutes(length=4)
    for total, now in ((100, 0), (3, 10), (5, 20)):
        minutes.add(total, now)
    assert list(minutes.counts) == [2]


def test_minutes_after_a_long_gap():
    minutes = data.Minutes(length=3)
    minutes.add(1, 0)
    minutes.add(9, 6000)
    assert list(minutes.counts) == [0, 0, 8]


def source(name, packets=0, running=1, error=0):
    values = {"name": name, "num_packets": packets, "running": running, "error": error}
    return {f"kismet.datasource.{key}": value for key, value in values.items()}


def test_radios():
    rates = data.Rates()
    rates.radios([source("wlan_mon1", 100)], now=0)
    radios = rates.radios([source("wlan_mon1", 160), source("usb_bt", running=0)], now=3)
    assert [(radio.label, radio.state, radio.rate) for radio in radios] == [
        ("2.4 GHz", "ok", 20.0),
        ("5 GHz", "missing", None),
        ("Bluetooth", "off", None),
    ]


def test_a_source_kismet_has_twice_counts_as_the_running_one():
    radios = data.Rates().radios([source("wlan_mon1"), source("wlan_mon1", running=0)], now=0)
    assert radios[0].state == "ok"


def test_a_hopping_radio_has_no_channel():
    """Kismet still names the last one it was locked to."""
    hopping = source("wlan_mon1") | {"kismet.datasource.hopping": 1, "kismet.datasource.channel": "6"}
    assert data.Rates().radios([hopping], now=0)[0].channel == ""


def test_unroll_turns_kismets_ring():
    ring = list(range(60))  # each slot holds its own second
    rrd = {"kismet.common.rrd.minute_vec": ring, "kismet.common.rrd.last_time": 130}
    assert data.unroll(rrd, 130) == [*range(11, 60), *range(0, 11)]
    assert data.unroll(rrd, 132)[-3:] == [10, 0, 0], "seconds since its last packet are empty"
    assert set(data.unroll(rrd, 500)) == {0}


@pytest.mark.parametrize(
    "khz, channel",
    [(2412000, 1), (2462000, 11), (2484000, 14), (5745000, 149), (5955000, 1), (2400000, None), (0, None)],
)
def test_channel_at(khz, channel):
    assert data.channel_at(khz) == channel


def test_channels_by_frequency():
    """As this Kismet gives them: Wi-Fi only in the map by frequency."""

    def heard(frequency):
        ring = {"kismet.common.rrd.minute_vec": [1] * 60, "kismet.common.rrd.last_time": 600}
        return {"kismet.channelrec.frequency": frequency, "kismet.channelrec.packets_rrd": ring}

    answer = {
        "kismet.channeltracker.channel_map": {"FHSS": heard(2400000)},
        "kismet.channeltracker.frequency_map": {str(khz): heard(khz) for khz in (5745000, 2437000, 2400000)},
    }
    devices = [data.parse_device(record())]
    assert data.parse_channels(answer, devices, 600) == (
        data.Channel(6, "2.4", 60, 0),
        data.Channel(149, "5", 60, 1),
    )


def test_config_lines_fit_the_firmwares_98_characters():
    """A longer one is cut: the touch panel lost its calibration to that."""
    script = (PI / "display" / "setup-display.sh").read_text()
    lines = re.findall(r'^    "(dt\w+=.*)"$', script, flags=re.M)
    assert len(lines) == 5 and max(map(len, lines)) <= 98


def test_alerts_leave_out_the_startup_notice():
    def alert(header, when):
        return {"kismet.alert.header": header, "kismet.alert.timestamp": when, "kismet.alert.severity": 10}

    events = data.parse_alerts([alert("WARDRIVING", 1), alert("DEAUTHFLOOD", 2), alert("BSSTIMESTAMP", 3)])
    assert [event.title for event in events] == ["BSSTIMESTAMP", "DEAUTHFLOOD"]


def test_definitions(tmp_path):
    conf = tmp_path / "kismet_site.conf"
    conf.write_text("# source=old\nsource=hci0:name=usb_bt\nsource=wlan_mon0:band5ghz=true\n")
    assert data.definitions([conf, tmp_path / "none"]) == {
        "usb_bt": "hci0:name=usb_bt",
        "wlan_mon0": "wlan_mon0:band5ghz=true",
    }


@pytest.fixture
def collector(tmp_path, monkeypatch):
    """A collector on an open device's page, whose commands are only noted."""
    monkeypatch.setattr(data, "definitions", lambda: {"wlan_mon0": "wlan_mon0:band5ghz=true"})
    it = data.Collector(("user", "x"), Mock(), threading.Event(), tmp_path / "hunting")
    it.sent = []
    it.ask = lambda path, body=None: it.sent.append((path.rsplit("/", 1)[-1], body))
    it.latest = display.demo_snapshot()
    it.page, it.key = "DEVICE", "key"
    return it


def test_a_hunt_locks_the_right_radio_and_leaving_lets_go(collector):
    collector.run("hunt", "")
    assert collector.sent == [("set_channel.cmd", {"channel": "6"})]
    assert (collector.hunting, collector.marker.read_text()) == ("wlan_mon1", "wlan_mon1")
    collector.focus("DRIVE")
    collector.obey()
    assert collector.sent[-1] == ("set_hop.cmd", {})
    assert collector.hunting == "" and not collector.marker.exists()


def test_a_hunt_left_by_a_crash_is_let_go(collector):
    collector.marker.write_text("wlan_mon1")
    collector.recover()
    collector.obey()
    assert collector.sent == [("set_hop.cmd", {})]


def test_no_hunt_on_a_channel_the_radio_does_not_list(collector):
    odd = dataclasses.replace(collector.latest.detail.device, channel="999")
    collector.latest = display.demo_snapshot(detail=data.Detail(odd))
    collector.run("hunt", "")
    assert collector.sent == [] and collector.hunting == ""


def test_connect_only_what_kismet_lacks(collector):
    collector.run("connect", "wlan_mon0")
    assert collector.sent == [], "it has this one: Kismet would add it twice"
    missing = data.Radio("5 GHz", name="wlan_mon0")
    collector.latest = display.demo_snapshot(radios=(missing,))
    collector.run("connect", "wlan_mon0")
    assert collector.sent == [("add_source.cmd", {"definition": "wlan_mon0:band5ghz=true"})]


def test_a_refused_command_says_so(collector):
    def refuse(*_):
        raise OSError("down")

    collector.ask = refuse
    collector.run("pause", "wlan_mon1")
    assert collector.notice == "Kismet refused to pause: down"


def test_gps_fix_and_its_loss():
    gps = data.update_gps(data.Gps(), {"class": "TPV", "mode": 3, "speed": 10, "track": 90.0, "altMSL": 100})
    assert (round(gps.speed), gps.heading, round(gps.altitude)) == (22, 90.0, 328)
    lost = data.update_gps(gps, {"class": "TPV", "mode": 1})
    assert (lost.mode, lost.speed, lost.heading) == (1, None, None)


def test_sky_with_only_dops_keeps_the_satellites():
    sat = {"az": 90.0, "el": 45.0, "ss": 30.0, "used": True}
    gps = data.update_gps(data.Gps(), {"class": "SKY", "nSat": 1, "uSat": 1, "satellites": [sat]})
    gps = data.update_gps(gps, {"class": "SKY", "hdop": 1.2})
    assert (gps.seen, gps.hdop, gps.satellites) == (1, 1.2, (data.Satellite(90.0, 45.0, 30.0, True),))


def test_metrics_skip_labels_and_stale_files(tmp_path):
    (tmp_path / "fresh.prom").write_text('# HELP x\npi_home_wifi 1\npi_source{source="a"} 1\n')
    stale = tmp_path / "stale.prom"
    stale.write_text("pi_battery_percent 50\n")
    os.utime(stale, (0, 0))
    assert data.read_metrics(tmp_path) == {"pi_home_wifi": 1.0}


def test_troubles():
    drive = display.demo_snapshot(kismet_alerts=())
    parked = data.Snapshot(system=data.System(home=True))
    away = data.Snapshot(system=data.System(home=False))
    assert art.troubles(drive) == art.troubles(parked) == []
    assert art.troubles(away) == ["Kismet isn't answering"]
    missing = dataclasses.replace(drive, radios=(data.Radio("2.4 GHz"), *drive.radios[1:]))
    assert art.troubles(missing) == ["2.4 GHz radio missing"]
    assert art.troubles(display.demo_snapshot()) == ["Kismet alert DEAUTHFLOOD"]


def test_nearby_puts_alerts_first():
    drive = display.demo_snapshot()
    alert = dataclasses.replace(drive.devices[-1], alert="axon", signal=None, first=0)
    for strongest in (True, False):
        assert art.ordered((*drive.devices, alert), strongest)[0] == alert


def test_satellites_on_the_plot():
    def at(azimuth, elevation):
        return art.sky_point(data.Satellite(azimuth, elevation, 0, True), (100, 100), 90)

    assert [at(0, 90), at(0, 0), at(90, 0), at(180, 45)] == [(100, 100), (100, 10), (190, 100), (100, 145)]


@pytest.fixture
def screen():
    pygame.font.init()
    return pygame.Surface(art.SIZE)


HOSTILE = data.Device("\0\n\x1b[31m" + "W" * 300 + "\u202e\U0001f600", "wifi", 0.0)


@pytest.mark.parametrize("page", art.DRAW)
@pytest.mark.parametrize(
    "snap",
    [data.Snapshot(), display.demo_snapshot(), display.demo_snapshot(devices=(HOSTILE,))],
    ids=["nothing", "driving", "odd name"],
)
def test_every_page_draws_and_can_be_left(screen, page, snap):
    buttons = art.draw(screen, snap, art.View(page=page), "brick69")
    if page == "GLANCE":
        assert buttons == [(screen.get_rect(), "page:DRIVE")], "a tap anywhere opens the details"
        return
    assert {f"page:{name}" for name in art.PAGES} <= {action for _, action in buttons}
    assert all(screen.get_rect().contains(box) for box, _ in buttons)
    assert all(min(box.size) >= 42 for box, _ in buttons), "too small for a finger"


def test_paging_stops_at_both_ends():
    view = art.View(page="NEARBY")
    assert display.press(view, "rows:up", 20).offset == 0
    for _ in range(5):
        view = display.press(view, "rows:down", 20)
    assert view.offset == 14
    assert display.press(view, "sort:strongest", 20) == art.View("NEARBY", True, 0)


def test_back_from_a_device_keeps_the_rows():
    view = art.View(page="NEARBY", strongest=True, offset=7)
    opened = display.press(view, "open:key", 20)
    assert (opened.page, opened.key) == ("DEVICE", "key")
    assert display.press(opened, "page:NEARBY", 20) == view


def test_taps():
    finger = pygame.event.Event(pygame.FINGERDOWN, x=1.02, y=-0.01)
    assert display.tapped(finger) == (799, 0)
    assert display.tapped(pygame.event.Event(pygame.MOUSEBUTTONDOWN, pos=(5, 6), touch=True)) is None
    assert display.tapped(pygame.event.Event(pygame.MOUSEBUTTONDOWN, pos=(5, 6), touch=False)) == (5, 6)


def test_rests_only_parked_and_left_alone():
    parked = data.Snapshot(system=data.System(home=True))
    assert display.resting(parked, display.REST)
    assert not display.resting(parked, 5)
    assert not display.resting(display.demo_snapshot(), display.REST)
    assert not display.resting(data.Snapshot(), display.REST), "not knowing isn't being home"


def test_the_unit_picks_the_renderer_that_shows_something():
    """SDL's default one leaves brick69's screen black without an error."""
    unit = (PI / "display" / "drive-display.service").read_text()
    assert "SDL_RENDER_DRIVER=opengles2" in unit and "SDL_FRAMEBUFFER_ACCELERATION=opengles2" in unit


def test_the_headline_is_the_worst_thing():
    calm = display.demo_snapshot(kismet_alerts=())
    lost = dataclasses.replace(calm, gps=data.Gps(mode=1))
    broken = dataclasses.replace(lost, radios=(data.Radio("2.4 GHz"), *calm.radios[1:]))
    flock = dataclasses.replace(calm.devices[0], alert="flock")
    near = dataclasses.replace(broken, devices=(flock,))
    parked = data.Snapshot(system=data.System(home=True))
    words = [art.headline(snap)[0] for snap in (calm, lost, broken, near, parked)]
    assert words == ["CAPTURING", "NO GPS FIX", "2.4 GHZ RADIO MISSING", "FLOCK NEARBY", "PARKED"]


def test_every_alert_has_glance_words():
    assert set(art.NEARBY) == data.LED2_KINDS | {"follows"}


def test_glance_comes_back_on_the_move():
    drive, details = display.demo_snapshot(), art.View(page="SKY")
    still = dataclasses.replace(drive, gps=data.Gps(3, speed=0.4))
    hunting = dataclasses.replace(drive, hunting="wlan_mon1")
    assert display.glance_again(drive, details, display.GLANCE_AFTER)
    assert not display.glance_again(drive, details, 5)
    assert not display.glance_again(still, details, 999)
    assert not display.glance_again(hunting, details, 999)
    assert not display.glance_again(drive, art.View(), 999)


@pytest.mark.parametrize("hour, text", [(0, "12:05 AM"), (9, "9:05 AM"), (12, "12:05 PM"), (16, "4:05 PM")])
def test_a_12_hour_clock(hour, text):
    assert art.clock_text(datetime(2027, 1, 1, hour, 5).timestamp()) == text


def test_the_switches_on_glance():
    drive = display.demo_snapshot()

    def red(**changes):
        return [name for name, good in art.switches(dataclasses.replace(drive, **changes)) if not good]

    def system(**changes):
        return dataclasses.replace(drive.system, **changes)

    two, five, bluetooth = drive.radios
    assert [name for name, _ in art.switches(drive)] == ["GPS", "KISMET", "WI-FI", "PWR 78%"]
    assert red() == []
    assert red(gps=data.Gps(mode=1)) == ["GPS"]
    assert red(kismet_up=False) == ["KISMET", "WI-FI"]
    assert red(radios=(two, data.Radio("5 GHz", "error"), bluetooth)) == ["WI-FI"]
    assert red(radios=(two, five, data.Radio("Bluetooth"))) == [], "the band at the top says so"
    assert red(system=system(under_voltage=True)) == ["PWR 78%"]
    assert red(system=system(battery=20.0)) == ["PWR 20%"]
    assert red(system=system(battery=None, under_voltage=None)) == ["POWER"]
