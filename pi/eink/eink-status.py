#!/usr/bin/env python3
"""The wardriver's status on its e-ink display (a Waveshare 2.13", as on a
pwnagotchi), drawn as pwnagotchi draws it (the user, 2026-12-01: "rip off
the pwnagotchi display as much as possible", for wardriving). The layout,
fonts, faces and widgets are pwnagotchi's waveshare2 ones (pwnagotchi/ui/
hw/waveshare2.py, view.py, components.py), each slot given a wardriving
meaning:

    GPS 3D APS 247 (1204)   14:32  UP 01:23:45      <- CH, APS, UP
    ------------------------------------------------
     scootypuffsr>          Wardriving ... 247
                            networks in the last
     (⌐■_■)                 minute.
    [BT] ▌▌▌│ 31 (412)                               <- the friend
    ------------------------------------------------
    SAT 9 (14)        BAT 78%                 WARD   <- PWND, mode

- GPS (pwnagotchi's CH): gpsd's fix, 3D, 2D, or -- without one.
- APS: Wi-Fi devices heard in the last minute (all this Kismet run).
- The clock (pwnagotchi's clock plugin), with "?" until chrony has the
  real time; UP: the system's uptime, as pwnagotchi shows it.
- The name, the hostname with pwnagotchi's ">", and the face, pwnagotchi's
  stock text faces (eink_art.py), each meaning one thing (the user,
  2026-11-20), picked by emotion(). The wait for a fix reads left to right:
  (☉_☉ ) no satellites seen yet, ( ⚆_⚆) some seen, ( ◕‿◕) a 2D fix, then
  cool with a 3D fix (excited when it hears a lot). lonely: gpsd not
  answering. broken: a source down or missing. sad: Kismet down away from
  home. demotivated: a low battery. At home, whatever Kismet, the GPS and
  the radios are doing: sleep, or upload while sessions wait to go. awake: the first screen. debug: an
  error reading Kismet, gpsd or the battery.
- The status (pwnagotchi's voice): what the face means, in words, and
  anything wrong with what wardriving needs: Kismet down, no capture
  sources, a source in error, off, or missing (configured in Kismet but
  not reported: a radio unplugged; BT, WIFI; two Wi-Fi radios by band, 2G
  and 5G), a low battery. At home only the battery counts (the user,
  2026-12-01): it's there to sync, often without its USB hub, and Kismet
  stops 15 minutes after joining the Wi-Fi.
- The friend row: Bluetooth, with pwnagotchi's signal bars for how many
  are near (heard in the last minute, all this Kismet run).
- SAT (pwnagotchi's PWND): satellites in the fix (seen). BAT: the
  PiSugar's battery (pisugar-watch's state file), "+" while charging.
- The mode: WARD out wardriving, HOME on the home Wi-Fi, OFF on the last
  screen.

The last screen, left on the panel while the Pi is off, keeps the last
readings and says why it stopped: a low-battery shutdown (demotivated),
a shutdown (sleep, "Good night."), or the display crashing (broken).

E-ink wears with refreshes and ghosts with partial ones, so the screen is
redrawn only when it changes, by partial refresh at most every
`min_interval` seconds, and by full refresh after `full_every` partial ones
or `full_interval` seconds, whichever comes first (RefreshPolicy). The
panel stays initialised between draws, as pwnagotchi runs it. On stop
(shutdown, or the service stopping) a last full refresh says why, and the
panel is put to deep sleep: that screen stays while the Pi is off.

Waveshare's own Python driver for the panel (waveshare_epd, fetched pinned by
setup-eink.sh) does the SPI and GPIO. The model is config: /etc/wigle-pi/
handheld.yaml, "display" (pi/handheld.example.yaml).
"""
from __future__ import annotations

import base64
import dataclasses
import functools
import importlib
import json
import os
import socket
import subprocess
import sys
import textwrap
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field
from datetime import datetime
from pathlib import Path
from typing import Literal

from eink_art import draw_face
from eink_art import Emotion
from eink_art import FONT_DIR
from handheld_common import chrony_synced
from handheld_common import init_logging
from handheld_common import stop_on_sigterm

Refresh = Literal["full", "partial"]

CONFIG = Path(os.environ.get("HANDHELD_CONFIG", "/etc/wigle-pi/handheld.yaml"))
STATE_DIR = Path(os.environ.get("WIGLE_PI_STATE", "/run/wigle-pi"))
KISMET = "http://127.0.0.1:2501"
WIFI_BANDS = {"wlan_mon0": "5G", "wlan_mon1": "2G"}  # WIFI_SPLIT's radios, by band
# Where Kismet logs and wigle-sync collects (its PI_REMOTE_DIR, PI_ARCHIVE_DIR).
CAPTURE_DIR = Path(os.environ.get("KISMET_LOG_DIR", "/var/log/kismet"))
# Kismet's capture sources as configured: Bluetooth in kismet_site.conf, the
# one or two Wi-Fi radios in the kismet_wifi.conf it includes (bootstrap.sh).
KISMET_CONFS = (Path("/etc/kismet/kismet_site.conf"), Path("/etc/kismet/kismet_wifi.conf"))
LOW_BATTERY = 20  # percent: the mascot is demotivated at or under this, not charging
EXCITED = 400  # devices heard in the last minute: cool to excited (brick69: median 251, max 601)
RECENT = 60  # seconds: "heard in the last minute", as pi-metrics counts it
BATTERY_STALE = 180  # seconds: an older battery reading isn't shown
BT_BARS = (1, 10, 30, 60)  # Bluetooth devices near for each of the friend's 4 bars
MODELS = ("epd2in13_V2", "epd2in13_V3", "epd2in13_V4")
DEFAULTS = {
    "model": "epd2in13_V4",
    "rotate": 0,
    "poll": 10,
    "min_interval": 30,
    "full_every": 30,
    "full_interval": 1800,
}

# pwnagotchi's layout for the black 2.13" panels (pwnagotchi/ui/hw/
# waveshare2.py), with three slots of ours: the clock, BAT, and APS moved
# right to make room for GPS's longer label in CH's place.
WIDTH, HEIGHT = 250, 122
LAYOUT = {
    "gps": (0, 0),  # pwnagotchi's channel
    "aps": (40, 0),  # pwnagotchi's: (28, 0)
    "clock": (140, 0),
    "uptime": (185, 0),
    "line1": (0, 14, 250, 14),
    "name": (5, 20),
    "status": (125, 20),
    "face": (0, 40),
    "friend_face": (0, 92),
    "friend_name": (40, 94),
    "line2": (0, 108, 250, 108),
    "sats": (0, 109),  # pwnagotchi's shakes
    "battery": (120, 109),
    "mode": (225, 109),
}
STATUS_CHARS = 20  # pwnagotchi's status "max": its wrap width
STATUS_LINES = 6  # as many as fit between the name and line2
# pwnagotchi's fonts.setup(10, 9, 10, 35, 25, 9) for these panels: DejaVu
# Sans Mono, Bold for labels, Medium for values and the status.
BOLD, BOLD_SMALL, MEDIUM = 10, 9, 10
LABEL_SPACING = 5  # pwnagotchi's LabeledValue: the value at x + 5 + 5 per label character


@dataclass
class Status:
    """Everything the screen shows. None where it isn't known."""

    home: bool | None = None
    gps_mode: int = 0  # gpsd: 0 unknown, 1 no fix, 2 2D, 3 3D
    satellites: int = 0  # used in the fix
    seen: int = 0  # in view, used or not
    kismet_up: bool = False
    sources: dict[str, str] = field(default_factory=dict)  # name: ok, ERR, off
    configured: tuple[str, ...] = ()  # the sources Kismet is set to capture from
    recent: dict[str, int] | None = None  # wifi, bluetooth: heard in the last minute
    totals: dict[str, int] | None = None  # wifi, bluetooth: all this Kismet run
    battery_percent: float | None = None
    charging: bool | None = None
    to_send: int = 0  # sessions waiting for wigle-sync (the mascot uploads)
    clock_synced: bool = False
    uptime: float = 0.0  # seconds
    now: datetime = field(default_factory=datetime.now)


@dataclass(frozen=True)
class Screen:
    """What's on the panel, slot by slot (pwnagotchi's widgets). Equal
    screens aren't redrawn."""

    name: str
    face: Emotion
    status: str
    gps: str = "--"
    aps: str = "0 (0)"
    clock: str = "--:--"
    uptime: str = "00:00:00"
    friend: str | None = None  # the friend row's text, None for no friend
    sats: str = "0 (0)"
    battery: str = "--"
    mode: str = "WARD"


def load_config(path: Path = CONFIG) -> dict:
    """The "display" section of the handheld config, over DEFAULTS."""
    try:
        import yaml

        raw = yaml.safe_load(path.read_text()) or {}
    except FileNotFoundError:
        raw = {}
    section = raw.get("display") or {}
    config = {**DEFAULTS, **{k: v for k, v in section.items() if k in DEFAULTS}}
    if config["model"] not in MODELS:
        raise ValueError(f"display model {config['model']!r} isn't one of {', '.join(MODELS)}")
    if config["rotate"] not in (0, 180):
        raise ValueError("display rotate is 0 or 180")
    return config


def source_state(src: dict) -> str:
    """One Kismet datasource record as ok, ERR or off."""
    if src.get("kismet.datasource.error"):
        return "ERR"
    return "ok" if src.get("kismet.datasource.running") else "off"


def source_label(name: str) -> str:
    """Kismet's source names (kismet_site.conf: wlan_mon0, usb_bt) as shown."""
    return "bt" if "bt" in name.lower() or name.startswith("hci") else "wifi"


def source_errors(sources: dict[str, str]) -> list[str]:
    """Kismet's sources that aren't ok, BT first: "BT ERR", "WIFI OFF", or
    by band with two Wi-Fi radios (WIFI_SPLIT): "2G ERR". A radio missing
    from WIFI_BANDS shows by its name."""
    bt, wifi = [], {}
    for name, state in sorted(sources.items()):
        if source_label(name) != "bt":
            wifi[name] = state
        elif state != "ok":
            bt.append(f"BT {state.upper()}")
    if len(wifi) == 1:
        names = {name: "WIFI" for name in wifi}
    else:
        names = {name: WIFI_BANDS.get(name, name) for name in wifi}
    return bt + [f"{names[name]} {state.upper()}" for name, state in wifi.items() if state != "ok"]


def configured_sources(paths: tuple[Path, ...] = KISMET_CONFS) -> tuple[str, ...]:
    """The names of Kismet's configured sources, as it reports them: a
    source line's name= option, else its interface (source=hci0:name=usb_bt
    is usb_bt; source=wlan_mon0:band5ghz=true is wlan_mon0)."""
    names = []
    for path in paths:
        try:
            lines = path.read_text().splitlines()
        except FileNotFoundError:
            continue  # not installed (a Pi without Kismet's config yet): no sources from it
        for line in lines:
            key, sep, value = line.strip().partition("=")
            if key != "source" or not sep:
                continue
            interface, _, options = value.partition(":")
            named = dict(opt.split("=", 1) for opt in options.split(",") if "=" in opt)
            names.append(named.get("name") or interface)
    return tuple(names)


def capture_sources(s: Status) -> dict[str, str]:
    """Kismet's sources with each configured one it doesn't report as
    missing: a radio unplugged (the USB hub left at home) or never found."""
    return dict.fromkeys(s.configured, "missing") | s.sources


def low_battery(s: Status) -> bool:
    return s.battery_percent is not None and s.battery_percent <= LOW_BATTERY and not s.charging


def errors(s: Status) -> list[str]:
    """What's wrong with what wardriving needs, the battery first. At home
    only the battery counts (the user, 2026-12-01: at home it syncs, often
    without its USB hub, and Kismet stops there anyway)."""
    found = []
    if low_battery(s):
        found.append(f"BATT {s.battery_percent:.0f}%")
    if s.home is True:
        return found
    sources = capture_sources(s)
    if not s.kismet_up:
        found.append("KISMET DOWN")
    elif not sources:
        found.append("NO SOURCES")
    else:
        found += source_errors(sources)
    return found


def emotion(s: Status) -> Emotion:
    """The mascot's emotion, one face per meaning, from the worst thing up.
    At home it syncs, so the face is upload or sleep whatever Kismet, the
    GPS and the radios are doing. The wait for a fix: look_l with no
    satellites seen, look_r with some, look_r_happy with a 2D fix, cool (or
    excited) with a 3D one."""
    if low_battery(s):
        return "demotivated"
    if s.home is True:
        return "upload" if s.to_send else "sleep"
    if not s.kismet_up:
        return "sad" if s.home is False else "sleep"
    sources = capture_sources(s)
    if not sources or any(state != "ok" for state in sources.values()):
        return "broken"
    if s.gps_mode == 3:
        return "excited" if sum((s.recent or {}).values()) >= EXCITED else "cool"
    if s.gps_mode == 2:
        return "look_r_happy"
    if s.gps_mode == 1:
        return "look_r" if s.seen else "look_l"
    return "lonely"  # gpsd isn't answering


def plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def voice(s: Status, face: Emotion, name: str) -> str:
    """The status text, pwnagotchi's voice for what the face means. Some
    lines are pwnagotchi's own (voice.py)."""
    wifi = (s.recent or {}).get("wifi", 0)
    match face:
        case "awake":
            return f"Hi, I'm {name}! Starting ..."
        case "demotivated":
            others = [e for e in errors(s) if not e.startswith("BATT")]
            also = f" Also {', '.join(others)}." if others else ""
            return f"Battery at {s.battery_percent:.0f}% ... plug me in!{also}"
        case "sad":
            return "Kismet is down and we're not home. I'm not logging anything ..."
        case "upload":
            return f"Home! {plural(s.to_send, 'session')} waiting for wigle-sync ..."
        case "sleep":
            return "ZzzzZZzzzzZzzz"
        case "broken":
            return f"Something's wrong: {', '.join(errors(s))} ..."
        case "excited":
            return f"So many networks! {wifi} in the last minute!"
        case "cool":
            return f"Wardriving ... {plural(wifi, 'network')} in the last minute."
        case "look_r_happy":
            return f"2D fix on {plural(s.satellites, 'satellite')}. Almost there ..."
        case "look_r":
            return f"I can see {plural(s.seen, 'satellite')}. Waiting for a fix ..."
        case "look_l":
            return "Looking for satellites ..."
        case "lonely":
            return "Where's my GPS?! gpsd isn't answering ..."
    return "..."  # pwnagotchi's on_normal


def hhmmss(seconds: float) -> str:
    """pwnagotchi's uptime (utils.secs_to_hhmmss): hours past 24 keep counting."""
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def clock_text(now: datetime, synced: bool, fmt: str = "%H:%M") -> str:
    return now.strftime(fmt) + ("" if synced else "?")


def bars(near: int) -> str:
    """pwnagotchi's friend signal bars (▌ full, │ empty), by how many are near."""
    full = sum(near >= at for at in BT_BARS)
    return "▌" * full + "│" * (len(BT_BARS) - full)


def screen(s: Status, name: str, face: Emotion | None = None) -> Screen:
    """The screen for a status, its face picked by emotion() unless given
    (awake on the first screen). Pure, so it's tested without a panel."""
    face = face or emotion(s)
    recent, totals = s.recent or {}, s.totals or {}
    friend = None
    if s.kismet_up:
        bt = recent.get("bluetooth", 0)
        friend = f"{bars(bt)} {bt} ({totals.get('bluetooth', 0)})"
    battery = "--"
    if s.battery_percent is not None:
        battery = f"{s.battery_percent:.0f}%" + ("+" if s.charging else "")
    return Screen(
        name=name,
        face=face,
        status=voice(s, face, name),
        gps={2: "2D", 3: "3D"}.get(s.gps_mode, "--"),
        aps=f"{recent.get('wifi', 0)} ({totals.get('wifi', 0)})",
        clock=clock_text(s.now, s.clock_synced),
        uptime=hhmmss(s.uptime),
        friend=friend,
        sats=f"{s.satellites} ({s.seen})",
        battery=battery,
        mode="HOME" if s.home else "WARD",
    )


def off_screen(
    last: Screen | None,
    name: str,
    *,
    reason: str | None,
    stopping: bool,
    crashed: bool,
    now: datetime,
    synced: bool,
) -> Screen:
    """The last screen, left on the panel while the Pi is off: the last
    readings, and why it stopped. `reason` is pisugar-watch's (a low
    battery); otherwise the Pi is shutting down for some other reason, or
    only the display service stopped."""
    at = clock_text(now, synced, "%m-%d %H:%M")
    if crashed:
        face, status = "broken", f"Oops, something went wrong ... display stopped {at}."
    elif reason:
        face, status = "demotivated", f"{reason.capitalize()}. Good night. Off {at}."
    elif stopping:
        face, status = "sleep", f"Good night. Off {at}."
    else:
        face, status = "sleep", f"Display stopped {at}. The Pi may still be on."
    base = last or Screen(name=name, face=face, status=status)
    return dataclasses.replace(base, face=face, status=status, mode="OFF", clock=clock_text(now, synced))


def error_screen(last: Screen | None, name: str, error: Exception, now: datetime, synced: bool) -> Screen:
    """The screen while a look at Kismet, gpsd or the battery fails: debug,
    the last readings, and what failed."""
    status = f"Oops, something went wrong ... {type(error).__name__}. See my journal."
    base = last or Screen(name=name, face="debug", status=status)
    return dataclasses.replace(base, face="debug", status=status, clock=clock_text(now, synced))


def status_screen(
    get_status: Callable[[], Status], name: str, last: Screen | None, log, face: Emotion | None = None
) -> Screen:
    """This poll's screen, with `face` if given (awake): an error screen
    (debug) when collecting fails, so the mascot stays and the loop keeps
    going."""
    try:
        status = get_status()
    except Exception as e:  # anything: the display must outlive it
        log.exception("collect failed")
        return error_screen(last, name, e, datetime.now(), chrony_synced())
    return screen(status, name, face)


@dataclass
class RefreshPolicy:
    """When to redraw: None (leave it), "partial" or "full"."""

    min_interval: float
    full_every: int
    full_interval: float
    shown: object = None
    last: float = float("-inf")
    last_full: float = float("-inf")
    partials: int = 0

    def decide(self, what: object, now: float) -> Refresh | None:
        if self.shown is None:
            return "full"
        if what == self.shown or now - self.last < self.min_interval:
            return None
        if self.partials >= self.full_every or now - self.last_full >= self.full_interval:
            return "full"
        return "partial"

    def done(self, what: object, kind: Refresh, now: float) -> None:
        self.shown, self.last = what, now
        if kind == "full":
            self.last_full, self.partials = now, 0
        else:
            self.partials += 1


def gps(timeout: float = 3.0) -> tuple[int, int, int]:
    """gpsd's fix mode, satellites used (as pi-metrics reads them) and seen."""
    mode, used, seen = 0, 0, 0
    try:
        with socket.create_connection(("127.0.0.1", 2947), timeout=timeout) as s:
            s.sendall(b'?WATCH={"enable":true,"json":true}\n')
            f = s.makefile("rb")
            tpv = sky = False
            for _ in range(40):
                line = f.readline()
                if not line:
                    break
                msg = json.loads(line)
                if msg.get("class") == "TPV":
                    mode = int(msg.get("mode", 0))
                    tpv = True
                elif msg.get("class") == "SKY":
                    sats = msg.get("satellites") or []
                    used = int(msg.get("uSat", sum(1 for x in sats if x.get("used"))))
                    seen = int(msg.get("nSat", len(sats)))
                    sky = True
                if tpv and sky:
                    break
    except (OSError, ValueError):
        pass  # gpsd not running or garbled: shown as no fix, the mascot lonely
    return mode, used, seen


def credentials(path: Path) -> tuple[str, str] | None:
    """httpd_username and httpd_password from a kismet_httpd.conf."""
    conf = {}
    try:
        for line in path.read_text().splitlines():
            key, sep, value = line.partition("=")
            if sep:
                conf[key.strip()] = value.strip()
    except OSError:
        return None
    if "httpd_username" not in conf or "httpd_password" not in conf:
        return None
    return conf["httpd_username"], conf["httpd_password"]


def kismet_get(path: str, login: tuple[str, str], fields: list[str] | None = None):
    body = urllib.parse.urlencode({"json": json.dumps({"fields": fields})}).encode() if fields else None
    req = urllib.request.Request(f"{KISMET}{path}", data=body)
    req.add_header("Authorization", "Basic " + base64.b64encode(":".join(login).encode()).decode())
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.load(resp)


def phy_kind(phy: str) -> str | None:
    if phy == "IEEE802.11":
        return "wifi"
    if phy in ("Bluetooth", "BTLE"):
        return "bluetooth"
    return None


def count_recent(devices: list[dict]) -> dict[str, int]:
    counts = {"wifi": 0, "bluetooth": 0}
    for d in devices:
        if kind := phy_kind(d.get("kismet.device.base.phyname", "")):
            counts[kind] += 1
    return counts


def count_totals(phys: list[dict]) -> dict[str, int]:
    """Kismet's devices this run, from its per-phy counts (/phy/all_phys)."""
    counts = {"wifi": 0, "bluetooth": 0}
    for phy in phys:
        if kind := phy_kind(phy.get("kismet.phy.phy_name", "")):
            counts[kind] += int(phy.get("kismet.phy.device_count", 0))
    return counts


def battery(path: Path, now: float) -> tuple[float | None, bool | None]:
    """pisugar-watch's last reading, if recent."""
    try:
        state = json.loads(path.read_text())
    except (OSError, ValueError):
        return None, None
    if now - float(state.get("at", 0)) > BATTERY_STALE:
        return None, None
    return state.get("percent"), state.get("charging")


def to_send(capture: Path) -> int:
    """Sessions still waiting for wigle-sync, the one being written included."""
    try:
        return sum(1 for _ in capture.glob("*.wiglecsv"))
    except OSError:
        return 0


def uptime(path: Path = Path("/proc/uptime")) -> float:
    try:
        return float(path.read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return 0.0


def run_ok(*cmd: str) -> bool | None:
    try:
        return subprocess.run(cmd, capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return None


def shutting_down() -> bool:
    """Whether systemd is stopping the whole system (not just this service)."""
    try:
        r = subprocess.run(["systemctl", "is-system-running"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.stdout.strip() == "stopping"


def collect(login: tuple[str, str] | None) -> Status:
    mode, sats, seen = gps()
    sources, recent, totals, kismet_up = {}, None, None, False
    if login:
        try:
            all_sources = kismet_get("/datasource/all_sources.json", login)
            devices = kismet_get(f"/devices/last-time/-{RECENT}/devices.json", login, ["kismet.device.base.phyname"])
            phys = kismet_get("/phy/all_phys.json", login)
        except (OSError, ValueError):
            pass  # Kismet stopped (at home) or still starting
        else:
            sources = {
                src["kismet.datasource.name"]: source_state(src)
                for src in all_sources
                if src.get("kismet.datasource.name")
            }
            recent, totals, kismet_up = count_recent(devices), count_totals(phys), True
    percent, charging = battery(STATE_DIR / "battery.json", time.time())
    return Status(
        home=run_ok("/usr/local/sbin/on-home-wifi"),
        gps_mode=mode,
        satellites=sats,
        seen=seen,
        kismet_up=kismet_up,
        sources=sources,
        configured=configured_sources(),
        recent=recent,
        totals=totals,
        battery_percent=percent,
        charging=charging,
        to_send=to_send(CAPTURE_DIR),
        clock_synced=chrony_synced(),
        uptime=uptime(),
        now=datetime.now(),
    )


@functools.cache
def font(size: int, bold: bool = False):
    """pwnagotchi's font, DejaVu Sans Mono, at a size."""
    from PIL import ImageFont

    return ImageFont.truetype(Path(FONT_DIR) / f"DejaVuSansMono{'-Bold' if bold else ''}.ttf", size)


def labeled(pen, xy: tuple[int, int], label: str, value: str) -> None:
    """pwnagotchi's LabeledValue: the label in Bold, the value in Medium
    LABEL_SPACING + 5 px a label character to its right."""
    pen.text(xy, label, font=font(BOLD, bold=True), fill=0)
    pen.text((xy[0] + LABEL_SPACING + 5 * len(label), xy[1]), value, font=font(MEDIUM), fill=0)


def status_text(text: str) -> str:
    """The status as pwnagotchi wraps it (TextWrapper at its "max"), cut
    to the lines that fit."""
    lines = textwrap.wrap(text, STATUS_CHARS, replace_whitespace=False, break_on_hyphens=False)
    if len(lines) > STATUS_LINES:
        lines = lines[:STATUS_LINES]
        lines[-1] = lines[-1][: STATUS_CHARS - 3] + "..."
    return "\n".join(lines)


def draw(sc: Screen, rotate: int = 0):
    """The screen as a 1-bit landscape image for the panel, widget by
    widget as pwnagotchi's view draws it: black on white, 1 px lines."""
    from PIL import Image
    from PIL import ImageDraw

    image = Image.new("1", (WIDTH, HEIGHT), 255)
    pen = ImageDraw.Draw(image)
    bold, bold_small, medium = font(BOLD, bold=True), font(BOLD_SMALL, bold=True), font(MEDIUM)
    labeled(pen, LAYOUT["gps"], "GPS", sc.gps)
    labeled(pen, LAYOUT["aps"], "APS", sc.aps)
    pen.text(LAYOUT["clock"], sc.clock, font=bold, fill=0)
    labeled(pen, LAYOUT["uptime"], "UP", sc.uptime)
    pen.line(LAYOUT["line1"], fill=0)
    pen.text(LAYOUT["name"], f"{sc.name}>", font=bold, fill=0)
    pen.text(LAYOUT["status"], status_text(sc.status), font=medium, fill=0)
    draw_face(pen, sc.face, LAYOUT["face"])
    if sc.friend:
        pen.text(LAYOUT["friend_face"], "[BT]", font=bold, fill=0)
        pen.text(LAYOUT["friend_name"], sc.friend, font=bold_small, fill=0)
    pen.line(LAYOUT["line2"], fill=0)
    labeled(pen, LAYOUT["sats"], "SAT ", sc.sats)  # pwnagotchi's "PWND ", space and all
    labeled(pen, LAYOUT["battery"], "BAT", sc.battery)
    pen.text(LAYOUT["mode"], sc.mode, font=bold, fill=0)
    return image.rotate(180) if rotate == 180 else image


class Panel:
    """One of Waveshare's 2.13" panels. The V2 driver takes the refresh mode
    at init; V3 and V4 reset themselves for each partial refresh. A full
    refresh also stores the image the partial ones are drawn against."""

    def __init__(self, model: str):
        self.module = importlib.import_module(f"waveshare_epd.{model}")
        self.epd = self.module.EPD()
        self.v2 = model == "epd2in13_V2"

    def full(self, image) -> None:
        if self.v2:
            self.epd.init(self.epd.FULL_UPDATE)
        else:
            self.epd.init()
        self.epd.displayPartBaseImage(self.epd.getbuffer(image))
        if self.v2:
            self.epd.init(self.epd.PART_UPDATE)

    def partial(self, image) -> None:
        self.epd.displayPartial(self.epd.getbuffer(image))

    def sleep(self) -> None:
        self.epd.sleep()


def main() -> None:
    log = init_logging("eink-status")
    config = load_config()
    panel = Panel(config["model"])
    policy = RefreshPolicy(config["min_interval"], config["full_every"], config["full_interval"])
    creds = Path(os.environ.get("CREDENTIALS_DIRECTORY", "/nonexistent")) / "kismet-httpd"
    name = socket.gethostname()
    stop = stop_on_sigterm()
    log.info("started", model=config["model"], min_interval=config["min_interval"], full_every=config["full_every"])
    crashed, first, last = False, True, None
    try:
        while not stop.is_set():
            # The mascot wakes up with the display: the first good screen is
            # awake (an error screen keeps its debug, and the next one wakes).
            sc = status_screen(lambda: collect(credentials(creds)), name, last, log, "awake" if first else None)
            first = first and sc.face == "debug"
            now = time.monotonic()
            if kind := policy.decide(sc, now):
                image = draw(sc, config["rotate"])
                if kind == "full":
                    panel.full(image)
                else:
                    panel.partial(image)
                policy.done(sc, kind, now)
            last = sc
            stop.wait(config["poll"])
    except BaseException:
        crashed = True
        raise
    finally:
        try:
            reason = (STATE_DIR / "shutdown-reason").read_text().strip()
        except OSError:
            reason = None
        final = off_screen(
            last,
            name,
            reason=reason,
            stopping=shutting_down(),
            crashed=crashed,
            now=datetime.now(),
            synced=chrony_synced(),
        )
        panel.full(draw(final, config["rotate"]))
        panel.sleep()
        log.info("stopped", reason=reason, crashed=crashed)


if __name__ == "__main__":
    sys.exit(main())
