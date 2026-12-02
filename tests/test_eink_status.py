"""pi/eink/eink-status.py: the screen and when it's redrawn, without a panel
(loaded by path: the script has a dash in its name)."""

from __future__ import annotations

import dataclasses
import json
from datetime import datetime
from datetime import timedelta
from pathlib import Path

import pytest

from tests.conftest import load_script
from tests.conftest import PI

eink = load_script("eink_status", PI / "eink" / "eink-status.py")

NOON = datetime(2026, 11, 16, 12, 34)
NAME = "scootypuffsr"


DRIVING = eink.Status(
    home=False,
    gps_mode=3,
    satellites=9,
    seen=14,
    kismet_up=True,
    sources={"usb_bt": "ok", "wlan_mon0": "ok", "wlan_mon1": "ok"},
    configured=("wlan_mon0", "wlan_mon1", "usb_bt"),
    recent={"wifi": 247, "bluetooth": 31},
    totals={"wifi": 12045, "bluetooth": 412},
    battery_percent=78.4,
    charging=False,
    to_send=2,
    clock_synced=True,
    uptime=5025,
    now=NOON,
)


def driving(**changes):
    return dataclasses.replace(DRIVING, **changes)


def test_on_the_road():
    assert eink.screen(driving(), NAME) == eink.Screen(
        name=NAME,
        face="cool",
        status="Wardriving ... 247 networks in the last minute.",
        gps="3D",
        aps="247 (12045)",
        clock="12:34",
        uptime="01:23:45",
        friend="▌▌▌│ 31 (412)",
        sats="9 (14)",
        battery="78%",
        mode="WARD",
    )


def test_waiting_for_a_fix_without_the_real_time():
    sc = eink.screen(driving(gps_mode=1, satellites=0, seen=0, clock_synced=False), NAME)
    assert (sc.gps, sc.clock, sc.sats, sc.face) == ("--", "12:34?", "0 (0)", "look_l")
    assert sc.status == "Looking for satellites ..."


def test_at_home_with_kismet_stopped():
    sc = eink.screen(driving(home=True, kismet_up=False, sources={}, recent=None, totals=None, charging=True), NAME)
    assert (sc.mode, sc.aps, sc.friend, sc.battery) == ("HOME", "0 (0)", None, "78%+")
    assert sc.status == "Home! 2 sessions waiting for wigle-sync ..."


def test_unknowns():
    sc = eink.screen(eink.Status(now=NOON), NAME)
    assert (sc.gps, sc.battery, sc.clock, sc.face, sc.mode) == ("--", "--", "12:34?", "sleep", "WARD")


@pytest.mark.parametrize(
    "changes, said",
    [
        ({"sources": {}, "configured": ()}, "Something's wrong: NO SOURCES ..."),
        (
            {"sources": {"usb_bt": "ERR", "wlan_mon0": "off", "wlan_mon1": "ok"}},
            "Something's wrong: BT ERR, 5G OFF ...",
        ),
        ({"battery_percent": 20.0}, "Battery at 20% ... plug me in!"),
        (
            {"battery_percent": 15.0, "sources": {"usb_bt": "ok", "wlan_mon0": "ERR", "wlan_mon1": "ok"}},
            "Battery at 15% ... plug me in! Also 5G ERR.",
        ),
        (
            {"home": False, "kismet_up": False, "sources": {}},
            "Kismet is down and we're not home. I'm not logging anything ...",
        ),
        ({"home": True, "kismet_up": False, "sources": {}, "to_send": 0}, "ZzzzZZzzzzZzzz"),
        ({"home": True, "kismet_up": False, "sources": {}, "to_send": 1}, "Home! 1 session waiting for wigle-sync ..."),
        ({"gps_mode": 1, "satellites": 0, "seen": 4}, "I can see 4 satellites. Waiting for a fix ..."),
        ({"gps_mode": 2, "satellites": 1}, "2D fix on 1 satellite. Almost there ..."),
        ({"gps_mode": 0}, "Where's my GPS?! gpsd isn't answering ..."),
        ({"recent": {"wifi": 450, "bluetooth": 0}}, "So many networks! 450 in the last minute!"),
    ],
)
def test_the_voice_says_what_the_face_means_and_whats_wrong(changes, said):
    assert eink.screen(driving(**changes), NAME).status == said


def test_the_first_screen_says_hi():
    sc = eink.screen(driving(), NAME, face="awake")
    assert (sc.face, sc.status) == ("awake", "Hi, I'm scootypuffsr! Starting ...")


@pytest.mark.parametrize(
    "sources, shown",
    [
        ({"usb_bt": "ok", "wlan_mon0": "ok", "wlan_mon1": "ok"}, []),
        ({"usb_bt": "ok", "wlan_mon0": "ok", "wlan_mon1": "ERR"}, ["2G ERR"]),
        ({"usb_bt": "ok", "wlan_mon0": "off", "wlan_mon1": "ok"}, ["5G OFF"]),
        ({"usb_bt": "off", "wlan_mon0": "ERR", "wlan_mon1": "off"}, ["BT OFF", "5G ERR", "2G OFF"]),
        ({"usb_bt": "ok", "wlan_mon0": "ERR"}, ["WIFI ERR"]),
        ({"wlan_mon0": "ok", "wlan_mon2": "off"}, ["wlan_mon2 OFF"]),
    ],
)
def test_source_errors_name_wifi_radios_by_band(sources, shown):
    assert eink.source_errors(sources) == shown


NO_HUB = {"gps_mode": 0, "sources": {"usb_bt": "ok"}, "recent": {"wifi": 0, "bluetooth": 20}}


@pytest.mark.parametrize("kismet_up", [True, False])
def test_at_home_without_the_hub_nothing_is_wrong(kismet_up):
    at_home = driving(home=True, kismet_up=kismet_up, **NO_HUB)
    assert eink.errors(at_home) == []
    assert eink.emotion(at_home) == "upload"
    assert eink.emotion(dataclasses.replace(at_home, to_send=0)) == "sleep"


def test_at_home_a_low_battery_still_counts():
    low = driving(home=True, battery_percent=10.0, **NO_HUB)
    assert (eink.errors(low), eink.emotion(low)) == (["BATT 10%"], "demotivated")


@pytest.mark.parametrize(
    "sources, shown",
    [
        ({"usb_bt": "ok"}, ["5G MISSING", "2G MISSING"]),
        ({"usb_bt": "ok", "wlan_mon0": "ok"}, ["2G MISSING"]),
        ({"wlan_mon0": "ok", "wlan_mon1": "ERR"}, ["BT MISSING", "2G ERR"]),
        ({}, ["BT MISSING", "5G MISSING", "2G MISSING"]),
    ],
)
def test_a_configured_source_kismet_doesnt_report_is_missing_away_from_home(sources, shown):
    away = driving(sources=sources)
    assert eink.errors(away) == shown
    assert eink.emotion(away) == "broken"
    assert eink.screen(away, NAME).status == f"Something's wrong: {', '.join(shown)} ..."


def test_with_one_radio_a_missing_one_is_wifi():
    assert eink.errors(driving(sources={"usb_bt": "ok"}, configured=("wlan_mon0", "usb_bt"))) == ["WIFI MISSING"]


def test_configured_sources(tmp_path):
    site, wifi = tmp_path / "kismet_site.conf", tmp_path / "kismet_wifi.conf"
    site.write_text("# a comment\nsource_hop=true\ngps=gpsd:host=localhost\nsource=hci0:name=usb_bt\n")
    wifi.write_text("source=wlan_mon0:band5ghz=true\nsource=wlan_mon1:band24ghz=true,name=two\nsource=wlan_mon2:hop\n")
    assert eink.configured_sources((site, wifi, tmp_path / "missing")) == ("usb_bt", "wlan_mon0", "two", "wlan_mon2")


def test_kismet_stopped_is_an_error_only_away_from_home():
    stopped = {"kismet_up": False, "sources": {}, "recent": None}
    assert eink.errors(driving(home=True, **stopped)) == []
    assert eink.errors(driving(home=False, **stopped)) == ["KISMET DOWN"]
    assert eink.errors(driving(home=None, **stopped)) == ["KISMET DOWN"]


@pytest.mark.parametrize("near, shown", [(0, "││││"), (1, "▌│││"), (12, "▌▌││"), (31, "▌▌▌│"), (60, "▌▌▌▌")])
def test_the_friends_bars(near, shown):
    assert eink.bars(near) == shown


@pytest.mark.parametrize("secs, shown", [(0, "00:00:00"), (5025, "01:23:45"), (90061, "25:01:01")])
def test_uptime_as_pwnagotchi_shows_it(secs, shown):
    assert eink.hhmmss(secs) == shown


def test_uptime_from_proc(tmp_path):
    (tmp_path / "uptime").write_text("5025.43 18000.00\n")
    assert eink.uptime(tmp_path / "uptime") == 5025.43
    assert eink.uptime(tmp_path / "missing") == 0.0


def test_status_wraps_as_pwnagotchi_does():
    assert eink.status_text("Home! 2 sessions waiting for wigle-sync ...") == (
        "Home! 2 sessions\nwaiting for\nwigle-sync ..."
    )
    long = eink.status_text("word " * 40)
    assert long.count("\n") == eink.STATUS_LINES - 1
    assert long.endswith("...")
    assert all(len(line) <= eink.STATUS_CHARS for line in long.splitlines())


def test_source_state_and_label():
    assert eink.source_state({"kismet.datasource.running": 1, "kismet.datasource.error": 0}) == "ok"
    assert eink.source_state({"kismet.datasource.running": 1, "kismet.datasource.error": 1}) == "ERR"
    assert eink.source_state({"kismet.datasource.running": 0}) == "off"
    assert eink.source_label("usb_bt") == "bt"
    assert eink.source_label("hci0") == "bt"
    assert eink.source_label("wlan_mon0") == "wifi"


@pytest.mark.parametrize(
    "changes, face",
    [
        ({}, "cool"),
        ({"recent": {"wifi": 350, "bluetooth": 60}}, "excited"),
        ({"gps_mode": 1, "satellites": 0, "seen": 0}, "look_l"),
        ({"gps_mode": 1, "satellites": 0, "seen": 4}, "look_r"),
        ({"gps_mode": 2}, "look_r_happy"),
        ({"gps_mode": 0}, "lonely"),
        ({"home": True, "kismet_up": False, "sources": {}, "to_send": 0}, "sleep"),
        ({"home": True, "gps_mode": 0, "sources": {"usb_bt": "ok"}}, "upload"),
        ({"home": None, "kismet_up": False, "sources": {}}, "sleep"),
        ({"home": True, "kismet_up": False, "sources": {}}, "upload"),
        ({"home": True, "kismet_up": False, "sources": {}, "now": NOON + timedelta(minutes=11)}, "upload"),
        ({"home": False, "kismet_up": False, "sources": {}}, "sad"),
        ({"sources": {"usb_bt": "ok", "wlan_mon0": "ERR"}}, "broken"),
        ({"sources": {}}, "broken"),
        ({"battery_percent": 20.0}, "demotivated"),
        ({"battery_percent": 20.0, "charging": True}, "cool"),
        ({"battery_percent": None}, "cool"),
    ],
)
def test_emotion(changes, face):
    assert eink.emotion(driving(**changes)) == face


def test_to_send(tmp_path):
    assert eink.to_send(tmp_path) == 0
    (tmp_path / "Kismet-20261116-12-00-00-1.wiglecsv").write_text("x")
    (tmp_path / "Kismet-20261116-12-00-00-1.kismet").write_text("x")
    (tmp_path / "uploaded").mkdir()
    (tmp_path / "uploaded" / "Kismet-20261116-10-00-00-1.wiglecsv").write_text("x")
    assert eink.to_send(tmp_path) == 1


def test_count_recent():
    devices = [
        {"kismet.device.base.phyname": "IEEE802.11"},
        {"kismet.device.base.phyname": "BTLE"},
        {"kismet.device.base.phyname": "Bluetooth"},
        {"kismet.device.base.phyname": "RTL433"},
    ]
    assert eink.count_recent(devices) == {"wifi": 1, "bluetooth": 2}


def test_count_totals():
    phys = [
        {"kismet.phy.phy_name": "IEEE802.11", "kismet.phy.device_count": 12045},
        {"kismet.phy.phy_name": "Bluetooth", "kismet.phy.device_count": 400},
        {"kismet.phy.phy_name": "BTLE", "kismet.phy.device_count": 12},
        {"kismet.phy.phy_name": "RTL433", "kismet.phy.device_count": 3},
    ]
    assert eink.count_totals(phys) == {"wifi": 12045, "bluetooth": 412}


def test_battery_state_file(tmp_path):
    state = tmp_path / "battery.json"
    assert eink.battery(state, 1000.0) == (None, None)
    state.write_text(json.dumps({"percent": 55.0, "volts": 3.8, "charging": True, "at": 1000.0}))
    assert eink.battery(state, 1100.0) == (55.0, True)
    assert eink.battery(state, 1000.0 + eink.BATTERY_STALE + 1) == (None, None)
    state.write_text("{not json")
    assert eink.battery(state, 1000.0) == (None, None)


# The last screen, left while the Pi is off: the last readings, and why.


@pytest.mark.parametrize(
    ("reason", "stopping", "crashed", "face", "said"),
    [
        (None, True, False, "sleep", "Good night. Off 11-16 12:34."),
        ("battery 9%", True, False, "demotivated", "Battery 9%. Good night. Off 11-16 12:34."),
        (None, False, False, "sleep", "Display stopped 11-16 12:34. The Pi may still be on."),
        (None, True, True, "broken", "Oops, something went wrong ... display stopped 11-16 12:34."),
        ("battery 9%", True, True, "broken", "Oops, something went wrong ... display stopped 11-16 12:34."),
    ],
)
def test_the_last_screen_says_why(reason, stopping, crashed, face, said):
    last = eink.screen(driving(), NAME)
    sc = eink.off_screen(last, NAME, reason=reason, stopping=stopping, crashed=crashed, now=NOON, synced=True)
    assert (sc.face, sc.status, sc.mode) == (face, said, "OFF")
    assert (sc.aps, sc.sats) == (last.aps, last.sats)  # the last readings stay


def test_the_last_screen_without_a_first_one():
    sc = eink.off_screen(None, NAME, reason=None, stopping=True, crashed=False, now=NOON, synced=False)
    assert (sc.name, sc.face, sc.mode, sc.clock) == (NAME, "sleep", "OFF", "12:34?")


class FakeLog:
    def __init__(self):
        self.errors = []

    def exception(self, event, **kw):
        self.errors.append(event)


def test_a_collect_error_shows_debug_and_keeps_the_last_readings():
    def broken():
        raise KeyError("kismet.device.base.phyname")

    log = FakeLog()
    last = eink.screen(driving(), NAME)
    sc = eink.status_screen(broken, NAME, last, log)
    assert sc.face == "debug"
    assert "KeyError" in sc.status
    assert sc.aps == last.aps
    assert log.errors == ["collect failed"]
    assert eink.status_screen(broken, NAME, None, log).name == NAME


def test_a_good_poll_shows_the_status_and_its_mood():
    assert eink.status_screen(driving, NAME, None, FakeLog()) == eink.screen(driving(), NAME)


def test_the_first_poll_wakes_up():
    sc = eink.status_screen(driving, NAME, None, FakeLog(), "awake")
    assert (sc.face, sc.status) == ("awake", "Hi, I'm scootypuffsr! Starting ...")


@pytest.fixture
def policy():
    return eink.RefreshPolicy(min_interval=30, full_every=3, full_interval=1800)


@pytest.fixture
def shown(policy):
    """A policy that has drawn ["a"] with a full refresh at time 0."""
    policy.done(["a"], "full", 0)
    return policy


def test_first_draw_is_full(policy):
    assert policy.decide(["a"], 0) == "full"


def test_unchanged_is_left_alone(shown):
    assert shown.decide(["a"], 100) is None


def test_changes_wait_for_the_min_interval(shown):
    assert shown.decide(["b"], 10) is None
    assert shown.decide(["b"], 30) == "partial"


def test_full_after_full_every_partials(shown):
    t = 0
    for i in range(3):
        t += 30
        assert shown.decide([str(i)], t) == "partial"
        shown.done([str(i)], "partial", t)
    assert shown.decide(["x"], t + 30) == "full"
    shown.done(["x"], "full", t + 30)
    assert shown.partials == 0


def test_full_after_full_interval(shown):
    assert shown.decide(["b"], 1800) == "full"


def test_equal_screens_are_left_alone(policy):
    policy.done(eink.screen(driving(), NAME), "full", 0)
    assert policy.decide(eink.screen(driving(), NAME), 100) is None
    assert policy.decide(eink.screen(driving(uptime=5100), NAME), 100) == "partial"


def test_config(tmp_path):
    conf = tmp_path / "handheld.yaml"
    conf.write_text("display:\n  model: epd2in13_V3\n  min_interval: 60\n")
    config = eink.load_config(conf)
    assert config["model"] == "epd2in13_V3"
    assert config["min_interval"] == 60
    assert config["full_every"] == eink.DEFAULTS["full_every"]
    assert eink.load_config(tmp_path / "missing") == eink.DEFAULTS


def test_config_rejects_an_unknown_panel(tmp_path):
    conf = tmp_path / "handheld.yaml"
    conf.write_text("display:\n  model: epd7in5\n")
    with pytest.raises(ValueError, match="epd7in5"):
        eink.load_config(conf)


def test_example_config_loads():
    example = PI / "handheld.example.yaml"
    assert eink.load_config(example)["model"] == "epd2in13_V4"


def test_credentials(tmp_path):
    conf = tmp_path / "kismet_httpd.conf"
    conf.write_text("httpd_username=wigle\nhttpd_password=a=b\n")
    assert eink.credentials(conf) == ("wigle", "a=b")
    assert eink.credentials(tmp_path / "missing") is None


@pytest.fixture
def fonts():
    """A skip where Pillow or DejaVu Sans Mono isn't installed."""
    pytest.importorskip("PIL.ImageFont")
    if not Path(eink.FONT_DIR, "DejaVuSansMono.ttf").exists():
        pytest.skip("no DejaVu Sans Mono (fonts-dejavu-core)")


def test_draw_fits_the_panel(fonts):
    image = eink.draw(eink.screen(driving(), NAME))
    assert image.size == (eink.WIDTH, eink.HEIGHT)
    assert image.mode == "1"


def test_the_top_bar_slots_dont_overlap(fonts):
    """Each top-bar slot, at its widest, ends before the next one starts."""
    widest = eink.screen(
        driving(recent={"wifi": 999, "bluetooth": 99}, totals={"wifi": 99999, "bluetooth": 9999}), NAME
    )
    bold, medium = eink.font(eink.BOLD, bold=True), eink.font(eink.MEDIUM)

    def end(slot, label, value):
        x = eink.LAYOUT[slot][0]
        return x + eink.LABEL_SPACING + 5 * len(label) + medium.getlength(value)

    assert end("gps", "GPS", "3D") < eink.LAYOUT["aps"][0]
    assert end("aps", "APS", widest.aps) < eink.LAYOUT["clock"][0]
    assert eink.LAYOUT["clock"][0] + bold.getlength("23:59?") < eink.LAYOUT["uptime"][0]
    assert end("uptime", "UP", "99:59:59") <= eink.WIDTH
    assert end("sats", "SAT ", "12 (24)") < eink.LAYOUT["battery"][0]
    assert end("battery", "BAT", "100%+") < eink.LAYOUT["mode"][0]
