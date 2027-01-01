"""What drive-display shows and does: Kismet, gpsd and the Pi itself.

Nothing here draws. The parsers are pure functions, tested without a Pi. The
drive is read by two threads (Collector): one follows gpsd's stream, one asks
Kismet's REST API every POLL seconds, and snapshot() is the latest of both.
The second also carries out the taps that control Kismet's radios (command()),
so the screen never waits for Kismet. What only one page shows (the channels,
the message log, one device) is asked for while that page is open.

Names and addresses heard are only ever shown on the screen, never logged."""

from __future__ import annotations

import base64
import collections
import functools
import json
import os
import queue
import re
import shutil
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from pathlib import Path
from typing import Any

from handheld_common import chrony_synced
from structlog.typing import FilteringBoundLogger

from detect import kind_of
from detect import KINDS
from detect import LED2_KINDS

KISMET = "http://127.0.0.1:2501"
GPSD = ("127.0.0.1", 2947)
POLL = 3  # seconds between looks at Kismet
RECENT = 60  # seconds: "heard in the last minute", as pi-metrics counts it
MINUTES = 30  # of history in the charts
GPS_STALE = 10  # seconds without a word from gpsd: its last report isn't shown
METRICS_STALE = 300  # seconds: pi-metrics writes every minute
MPH = 2.236936  # per m/s
FEET = 3.28084  # per metre
CAPTURE_DIR = Path(os.environ.get("KISMET_LOG_DIR", "/var/log/kismet"))
FOLLOWS = CAPTURE_DIR / "follows.txt"  # wigle-sync's follows-me candidates (#83)
TEXTFILES = Path("/run/node-exporter-textfile")  # pi-metrics' and pisugar-watch's
THERMAL = Path("/sys/class/thermal/thermal_zone0/temp")
# The radios in the order shown: Kismet's source name and its label here.
RADIOS = (("wlan_mon1", "2.4 GHz"), ("wlan_mon0", "5 GHz"), ("usb_bt", "Bluetooth"))
KISMET_CONFS = (Path("/etc/kismet/kismet_site.conf"), Path("/etc/kismet/kismet_wifi.conf"))
FAST = 1  # seconds between looks while one device is open
ALERT_AGE = 3600  # seconds of Kismet's own alerts kept on ALERTS
MEDIUM = 10  # Kismet's alert severities: 0 info, 5 low, 10 medium, 15 high, 20 critical
STARTUP_NOTICE = "WARDRIVING"  # kismet_site.conf's own load_alert, not something heard
MESSAGE_ERRORS = 4 | 16  # Kismet's message flags: error, fatal
FIELDS = [
    "kismet.device.base.key",
    "kismet.device.base.macaddr",
    "kismet.device.base.commonname",
    "kismet.device.base.phyname",
    "kismet.device.base.first_time",
    "kismet.device.base.channel",
    "kismet.device.base.frequency",
    "kismet.device.base.crypt",
    "kismet.device.base.manuf",
    ["kismet.device.base.signal/kismet.common.signal.last_signal", "signal"],
    ["dot11.device/dot11.device.last_beaconed_ssid_record/dot11.advertisedssid.ssid", "ssid"],
    ["bluetooth.device/bluetooth.device.service_uuid_strs", "services"],
    ["bluetooth.device/bluetooth.device.manuf_company_id", "company"],
]


DETAIL_FIELDS = [
    *FIELDS,
    "kismet.device.base.last_time",
    "kismet.device.base.packets.total",
    "kismet.device.base.num_alerts",
    ["kismet.device.base.signal/kismet.common.signal.min_signal", "weakest"],
    ["kismet.device.base.signal/kismet.common.signal.max_signal", "strongest"],
    ["kismet.device.base.signal/kismet.common.signal.signal_rrd", "history"],
    ["dot11.device/dot11.device.num_associated_clients", "clients"],
]


@dataclass(frozen=True)
class Device:
    """One device Kismet heard in the last minute."""

    name: str  # the network's or device's name; its maker in brackets without one
    phy: str  # wifi or bluetooth
    first: float  # Unix time
    signal: int | None = None  # dBm
    channel: str = ""
    band: str = ""  # 2.4, 5, 6, BT
    security: str = ""  # OPEN, WEP, WPA, WPA2, WPA3; empty for Bluetooth
    alert: str | None = None  # a detect.py kind, or "follows"
    key: str = ""  # Kismet's own

    @property
    def strength(self) -> int:
        """The signal to sort by: unknown is the weakest."""
        return -999 if self.signal is None else self.signal


@dataclass(frozen=True)
class Detail:
    """One device's page."""

    device: Device
    mac: str = ""
    maker: str = ""
    last: float = 0.0  # Unix time
    packets: int = 0
    weakest: int | None = None  # dBm
    strongest: int | None = None
    clients: int = 0
    alerts: int = 0  # Kismet's own, about this device
    history: tuple[int | None, ...] = ()  # dBm each second for a minute, now last


@dataclass(frozen=True)
class Event:
    """One of Kismet's alerts, or a line of its message log (no severity)."""

    when: float
    text: str
    title: str = ""
    severity: int | None = None
    error: bool = False


@dataclass(frozen=True)
class Channel:
    number: int
    band: str
    packets: int  # in the last minute
    networks: int = 0  # heard in the last minute


@dataclass(frozen=True)
class Server:
    """Kismet itself."""

    version: str = ""
    memory: int = 0  # MB
    started: float = 0.0  # Unix time


@dataclass(frozen=True)
class Satellite:
    azimuth: float
    elevation: float
    strength: float  # dBHz
    used: bool


@dataclass(frozen=True)
class Gps:
    mode: int = 0  # gpsd's: 0 unknown, 1 no fix, 2 2D, 3 3D
    speed: float | None = None  # mph
    heading: float | None = None  # degrees
    altitude: float | None = None  # feet
    hdop: float | None = None
    used: int = 0
    seen: int = 0
    satellites: tuple[Satellite, ...] = ()


@dataclass(frozen=True)
class Radio:
    label: str
    state: str = "missing"  # ok, paused, error, off, missing
    rate: float | None = None  # packets a second
    name: str = ""  # Kismet's source
    uuid: str = ""
    hopping: bool = False
    channel: str = ""  # the one it's locked to, when not hopping
    hop_rate: float = 0.0  # channels a second
    channels: tuple[str, ...] = ()  # it can tune to
    packets: int = 0
    dropped: int = 0
    reason: str = ""  # what went wrong
    hardware: str = ""


@dataclass(frozen=True)
class System:
    home: bool | None = None
    battery: float | None = None  # percent
    under_voltage: bool | None = None
    temperature: float | None = None  # degrees C
    load: float | None = None
    memory_free: int | None = None  # MB
    disk_free: float | None = None  # GB
    sessions: int = 0  # captures waiting for wigle-sync, the one being written included
    log_bytes: int = 0  # the newest capture's .kismet
    clock_synced: bool = False
    uptime: float = 0.0  # seconds


@dataclass(frozen=True)
class Snapshot:
    """Everything the screen shows at one moment."""

    now: float = 0.0
    kismet_up: bool = False
    wifi_total: int = 0
    bluetooth_total: int = 0
    devices: tuple[Device, ...] = ()
    radios: tuple[Radio, ...] = tuple(Radio(label, name=name) for name, label in RADIOS)
    wifi_minutes: tuple[int, ...] = ()
    bluetooth_minutes: tuple[int, ...] = ()
    gps: Gps = field(default_factory=Gps)
    system: System = field(default_factory=System)
    server: Server = field(default_factory=Server)
    kismet_alerts: tuple[Event, ...] = ()  # the newest first
    messages: tuple[Event, ...] = ()  # the newest first; only on ALERTS
    channels: tuple[Channel, ...] = ()  # only on CHANNELS
    detail: Detail | None = None  # only on DEVICE
    hunting: str = ""  # the name of the radio locked for a hunt
    notice: str = ""  # how the last command went

    def heard(self, phy: str) -> int:
        return sum(device.phy == phy for device in self.devices)

    @property
    def alerts(self) -> tuple[Device, ...]:
        """What's near and worth a look, the strongest first."""
        found = (device for device in self.devices if device.alert)
        return tuple(sorted(found, key=lambda device: -device.strength))


def channel_number(channel: str) -> int | None:
    """6 for "6", "6HT40" and "6W5"; None for "FHSS"."""
    match = re.match(r"\d+", channel)
    return int(match[0]) if match else None


def channel_at(frequency_khz: float) -> int | None:
    """The Wi-Fi channel centred on a frequency; None between channels (and
    for Bluetooth, which Kismet files at 2400 MHz)."""
    mhz = round(frequency_khz / 1000)
    if mhz == 2484:
        return 14
    base = {"2.4": 2407, "5": 5000, "6": 5950}.get(band_of(frequency_khz))
    if base is None or mhz <= base or (mhz - base) % 5:
        return None
    return (mhz - base) // 5


def hunter(radios: Iterable[Radio], device: Device) -> tuple[Radio, str] | None:
    """The radio that can sit on a network's channel, and that channel as
    the radio lists it. Kismet takes any channel name without a word, so
    only one on the radio's own list is ever asked for."""
    number = channel_number(device.channel)
    if device.phy != "wifi" or number is None:
        return None
    for radio in radios:
        if radio.state == "ok" and str(number) in radio.channels:
            return radio, str(number)
    return None


def unroll(rrd: dict, now: float) -> list[float]:
    """Kismet's per-second ring for the last minute, oldest first. A second's
    slot is its time modulo 60, and slots since last_time hold old values."""
    ring = rrd.get("kismet.common.rrd.minute_vec") or []
    if len(ring) != 60:
        return []
    last, now = int(rrd.get("kismet.common.rrd.last_time") or 0), int(now)
    return [ring[second % 60] if last - 60 < second <= last else 0 for second in range(now - 59, now + 1)]


def parse_detail(record: dict, now: float, follows: frozenset[str] = frozenset()) -> Detail | None:
    device = parse_device(record, follows)
    if device is None:
        return None
    return Detail(
        device=device,
        mac=record.get("kismet.device.base.macaddr") or "",
        maker=record.get("kismet.device.base.manuf") or "",
        last=float(record.get("kismet.device.base.last_time") or 0),
        packets=int(record.get("kismet.device.base.packets.total") or 0),
        weakest=record.get("weakest") or None,
        strongest=record.get("strongest") or None,
        clients=int(record.get("clients") or 0),
        alerts=int(record.get("kismet.device.base.num_alerts") or 0),
        history=tuple(int(level) or None for level in unroll(record.get("history") or {}, now)),
    )


def parse_channels(record: dict, devices: Iterable[Device], now: float) -> tuple[Channel, ...]:
    """Wi-Fi's channels from /channels/channels.json, in order, with the
    networks heard on each. By frequency: Kismet's map by channel name has
    only Bluetooth's "FHSS" here, as it calls these "unknown"."""
    networks = collections.Counter(
        (device.band, channel_number(device.channel)) for device in devices if device.phy == "wifi"
    )
    packets: collections.Counter[tuple[str, int]] = collections.Counter()
    for channel in (record.get("kismet.channeltracker.frequency_map") or {}).values():
        frequency = channel.get("kismet.channelrec.frequency") or 0
        number, band = channel_at(frequency), band_of(frequency)
        if number:
            packets[band, number] += int(sum(unroll(channel.get("kismet.channelrec.packets_rrd") or {}, now)))
    return tuple(
        Channel(number, band, packets[band, number], networks[band, number]) for band, number in sorted(packets)
    )


def parse_alerts(records: Iterable[dict]) -> tuple[Event, ...]:
    events = (
        Event(
            when=float(record.get("kismet.alert.timestamp") or 0),
            text=record.get("kismet.alert.text") or "",
            title=record.get("kismet.alert.header") or "",
            severity=int(record.get("kismet.alert.severity") or 0),
        )
        for record in records
        if record.get("kismet.alert.header") != STARTUP_NOTICE
    )
    return tuple(sorted(events, key=lambda event: -event.when))


def parse_messages(record: dict) -> tuple[Event, ...]:
    events = (
        Event(
            when=float(message.get("kismet.messagebus.message_time") or 0),
            text=message.get("kismet.messagebus.message_string") or "",
            error=bool(int(message.get("kismet.messagebus.message_flags") or 0) & MESSAGE_ERRORS),
        )
        for message in record.get("kismet.messagebus.list") or ()
    )
    return tuple(sorted(events, key=lambda event: -event.when))


def definitions(paths: Iterable[Path] = KISMET_CONFS) -> dict[str, str]:
    """Kismet's configured sources by name, each as its definition: what
    add_source takes for one plugged in after Kismet started."""
    found = {}
    for path in paths:
        try:
            lines = path.read_text().splitlines()
        except OSError:
            continue
        for line in lines:
            key, _, definition = line.strip().partition("=")
            if key == "source" and definition:
                interface, _, options = definition.partition(":")
                named = dict(option.split("=", 1) for option in options.split(",") if "=" in option)
                found[named.get("name", interface)] = definition
    return found


def alert_label(kind: str) -> str:
    return "Follows me: heard on other drives" if kind == "follows" else KINDS[kind].label


def phy_kind(name: str) -> str | None:
    if name == "IEEE802.11":
        return "wifi"
    return "bluetooth" if name in ("Bluetooth", "BTLE") else None


def band_of(frequency_khz: float) -> str:
    """The Wi-Fi band of a frequency as Kismet gives it, in kHz."""
    if frequency_khz >= 5_925_000:
        return "6"
    if frequency_khz >= 5_000_000:
        return "5"
    return "2.4" if frequency_khz >= 2_400_000 else ""


def security_of(crypt: str) -> str:
    """Kismet's crypt string ("WPA2 WPA2-PSK AES-CCMP") as one word."""
    words = crypt.upper().split()
    for name in ("WPA3", "WPA2", "WPA", "WEP"):
        if any(word.startswith(name) for word in words):
            return name
    return "OPEN" if "OPEN" in words else "?"


def parse_device(record: dict, follows: frozenset[str] = frozenset()) -> Device | None:
    """One of Kismet's device records; None for a phy that isn't shown.
    Kismet gives 0 for a field a record doesn't have, whatever its type."""
    phy = phy_kind(record.get("kismet.device.base.phyname") or "")
    if phy is None:
        return None
    mac = record.get("kismet.device.base.macaddr") or ""
    common = record.get("kismet.device.base.commonname") or ""
    services = record.get("services") or ()
    kind = kind_of(
        mac, common, "WIFI" if phy == "wifi" else "BT", services=services, company=record.get("company") or None
    )
    alert = kind if kind in LED2_KINDS else ("follows" if mac.upper() in follows else None)
    name = (record.get("ssid") or "") if phy == "wifi" else ("" if common.upper() == mac.upper() else common)
    if not name.strip("\0 "):
        maker = record.get("kismet.device.base.manuf") or "Unknown"
        name = f"[{maker}]" if phy == "bluetooth" else "[hidden]"
    wifi = phy == "wifi"
    return Device(
        name=name,
        phy=phy,
        first=float(record.get("kismet.device.base.first_time") or 0),
        signal=record.get("signal") or None,
        channel=str(record.get("kismet.device.base.channel") or "") if wifi else "",
        band=band_of(record.get("kismet.device.base.frequency") or 0) if wifi else "BT",
        security=security_of(record.get("kismet.device.base.crypt") or "") if wifi else "",
        alert=alert,
        key=record.get("kismet.device.base.key") or "",
    )


def phy_totals(phys: Iterable[dict]) -> dict[str, int]:
    """Devices this Kismet run, from its per-phy counts (/phy/all_phys)."""
    totals = {"wifi": 0, "bluetooth": 0}
    for phy in phys:
        if kind := phy_kind(phy.get("kismet.phy.phy_name", "")):
            totals[kind] += int(phy.get("kismet.phy.device_count", 0))
    return totals


class Minutes:
    """New devices per minute, from a running total: the last MINUTES, the
    current minute last. The first total is where counting starts, and a
    smaller one is a new Kismet run."""

    def __init__(self, length: int = MINUTES):
        self.counts: collections.deque[int] = collections.deque([0], maxlen=length)
        self.minute: int | None = None
        self.total: int | None = None

    def add(self, total: int | None, now: float) -> None:
        """Now's total, or None while Kismet isn't answering. `now` only
        needs to run forward: a monotonic clock, as the Pi's jumps at a fix."""
        minute = int(now // 60)
        if self.minute is None:
            self.minute = minute
        gone = min(minute - self.minute, self.counts.maxlen or 0)
        self.counts.extend([0] * gone)
        self.minute = minute
        if total is None:
            return
        if self.total is not None and total > self.total:
            self.counts[-1] += total - self.total
        self.total = total


class Rates:
    """Packets a second for each source, between two looks at Kismet."""

    def __init__(self) -> None:
        self.last: dict[str, tuple[int, float]] = {}

    def radios(self, sources: Iterable[dict], now: float) -> tuple[Radio, ...]:
        """RADIOS as Kismet has them. Of two sources with one name (one
        added twice) the running one counts."""
        by_name = {
            source.get("kismet.datasource.name"): source
            for source in sorted(sources, key=lambda source: bool(source.get("kismet.datasource.running")))
        }
        return tuple(self._radio(name, label, by_name.get(name), now) for name, label in RADIOS)

    def _radio(self, name: str, label: str, source: dict | None, now: float) -> Radio:
        if source is None:
            self.last.pop(name, None)
            return Radio(label, name=name)
        values = {key.removeprefix("kismet.datasource."): value for key, value in source.items()}
        packets = int(values.get("num_packets") or 0)
        if values.get("error"):
            state = "error"
        elif not values.get("running"):
            state = "off"
        else:
            state = "paused" if values.get("paused") else "ok"
        before, then = self.last.get(name, (packets, now))
        self.last[name] = packets, now
        rate = (packets - before) / (now - then) if state == "ok" and now > then and packets >= before else None
        hopping = bool(values.get("hopping"))
        return Radio(
            label=label,
            state=state,
            rate=rate,
            name=name,
            uuid=values.get("uuid") or "",
            hopping=hopping,
            # Kismet keeps the last locked channel here while it hops again.
            channel="" if hopping else str(values.get("channel") or ""),
            hop_rate=float(values.get("hop_rate") or 0),
            channels=tuple(values.get("channels") or ()),
            packets=packets,
            dropped=int(values.get("num_dropped_packets") or 0),
            reason=values.get("error_reason") or "",
            hardware=values.get("hardware") or "",
        )


def update_gps(gps: Gps, message: dict) -> Gps:
    """The GPS after one of gpsd's messages: a TPV has the fix, a SKY the
    satellites (or only the DOPs, which keep the satellites as they were)."""
    if message.get("class") == "TPV":
        mode = int(message.get("mode", 0))
        if mode < 2:
            return replace(gps, mode=mode, speed=None, heading=None, altitude=None)
        speed, altitude = message.get("speed"), message.get("altMSL")
        return replace(
            gps,
            mode=mode,
            speed=None if speed is None else speed * MPH,
            heading=message.get("track"),
            altitude=None if altitude is None or mode < 3 else altitude * FEET,
        )
    if message.get("class") == "SKY":
        gps = replace(gps, hdop=message.get("hdop", gps.hdop))
        if "satellites" not in message:
            return gps if message.get("nSat") != 0 else replace(gps, used=0, seen=0, satellites=())
        satellites = tuple(
            Satellite(sat.get("az", 0.0), sat.get("el", 0.0), sat.get("ss", 0.0), bool(sat.get("used")))
            for sat in message["satellites"]
        )
        used = int(message.get("uSat", sum(sat.used for sat in satellites)))
        return replace(gps, used=used, seen=int(message.get("nSat", len(satellites))), satellites=satellites)
    return gps


def read_metrics(folder: Path = TEXTFILES, now: float | None = None) -> dict[str, float]:
    """The unlabelled gauges in node-exporter's text files. This display
    doesn't run as root, and they hold what takes root to find out (whether
    the Wi-Fi is home's). A file not written lately is left out."""
    now = time.time() if now is None else now
    values: dict[str, float] = {}
    for path in folder.glob("*.prom"):
        try:
            if now - path.stat().st_mtime > METRICS_STALE:
                continue
            lines = path.read_text().splitlines()
        except OSError:
            continue
        for line in lines:
            name, _, value = line.partition(" ")
            if line.startswith("#") or "{" in name:
                continue
            try:
                values[name] = float(value)
            except ValueError:
                continue
    return values


def read_number(path: Path, scale: float = 1.0) -> float | None:
    """The first number in a /proc or /sys file."""
    try:
        return float(path.read_text().split()[0]) * scale
    except (OSError, ValueError, IndexError):
        return None


def memory_free(path: Path = Path("/proc/meminfo")) -> int | None:
    """MB available to programs."""
    try:
        for line in path.read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def captures(folder: Path = CAPTURE_DIR) -> tuple[int, int]:
    """Sessions waiting for wigle-sync, and the newest one's .kismet in bytes."""
    try:
        sessions = sum(1 for _ in folder.glob("*.wiglecsv"))
        newest = max((path.stat() for path in folder.glob("*.kismet")), key=lambda stat: stat.st_mtime, default=None)
    except OSError:
        return 0, 0
    return sessions, newest.st_size if newest else 0


def read_system() -> System:
    metrics = read_metrics()

    def flag(name: str) -> bool | None:
        return bool(metrics[name]) if name in metrics else None

    sessions, log_bytes = captures()
    try:
        disk_free = shutil.disk_usage("/").free / 1e9
    except OSError:
        disk_free = None
    return System(
        home=flag("pi_home_wifi"),
        battery=metrics.get("pi_battery_percent"),
        under_voltage=flag("pi_under_voltage"),
        temperature=read_number(THERMAL, 0.001),
        load=read_number(Path("/proc/loadavg")),
        memory_free=memory_free(),
        disk_free=disk_free,
        sessions=sessions,
        log_bytes=log_bytes,
        clock_synced=chrony_synced(),
        uptime=read_number(Path("/proc/uptime")) or 0.0,
    )


def read_follows(path: Path = FOLLOWS) -> frozenset[str]:
    try:
        return frozenset(line.strip().upper() for line in path.read_text().splitlines() if line.strip())
    except OSError:
        return frozenset()


def credentials(path: Path) -> tuple[str, str]:
    """httpd_username and httpd_password from a kismet_httpd.conf."""
    pairs = (line.partition("=") for line in path.read_text().splitlines())
    conf = {key.strip(): value.strip() for key, sep, value in pairs if sep}
    return conf["httpd_username"], conf["httpd_password"]


def ask_kismet(login: tuple[str, str], path: str, body: dict | None = None) -> Any:
    """Kismet's answer: a GET, or a POST when there's a body (even {})."""
    data = None if body is None else urllib.parse.urlencode({"json": json.dumps(body)}).encode()
    request = urllib.request.Request(f"{KISMET}{path}", data=data)
    request.add_header("Authorization", "Basic " + base64.b64encode(":".join(login).encode()).decode())
    with urllib.request.urlopen(request, timeout=5) as reply:
        return json.load(reply)


class Collector:
    """The two threads, and the latest of what they found."""

    def __init__(
        self, login: tuple[str, str], log: FilteringBoundLogger, stop: threading.Event, marker: Path | None = None
    ):
        self.ask = functools.partial(ask_kismet, login)
        self.log, self.stop = log, stop
        self.marker = marker  # names the radio a hunt has locked, should this be killed in one
        self.minutes = {"wifi": Minutes(), "bluetooth": Minutes()}
        self.rates = Rates()
        self.gps, self.gps_at = Gps(), float("-inf")
        self.latest = Snapshot(now=time.time())
        self.page, self.key = "", ""
        self.commands: queue.SimpleQueue[tuple[str, str]] = queue.SimpleQueue()
        self.wake = threading.Event()
        self.hunting, self.notice = "", ""  # the radio's name; how the last command went
        self.poller = threading.Thread(target=self.poll, daemon=True, name="poll")

    def start(self) -> None:
        threading.Thread(target=self.follow_gpsd, daemon=True, name="gpsd").start()
        self.poller.start()

    def close(self) -> None:
        """Wait for the poll thread to end, letting go of a hunt's radio."""
        self.wake.set()
        self.poller.join(8)

    def snapshot(self) -> Snapshot:
        gps = self.gps if time.monotonic() - self.gps_at < GPS_STALE else Gps()
        return replace(self.latest, now=time.time(), gps=gps)

    def focus(self, page: str, key: str = "") -> None:
        """What's on the screen, which decides what else to ask Kismet for.
        Leaving a device's page ends its hunt."""
        if (page, key) == (self.page, self.key):
            return
        self.page, self.key, self.notice = page, key, ""
        if self.hunting:
            self.commands.put(("release", self.hunting))
        self.wake.set()

    def command(self, verb: str, name: str) -> None:
        """Ask for a radio's (by source name) or a hunt's command: done by
        the poll thread, soon."""
        self.commands.put((verb, name))
        self.wake.set()

    def follow_gpsd(self) -> None:
        while not self.stop.is_set():
            try:
                with socket.create_connection(GPSD, timeout=GPS_STALE) as connection:
                    connection.sendall(b'?WATCH={"enable":true,"json":true}\n')
                    for line in connection.makefile("rb"):
                        self.gps = update_gps(self.gps, json.loads(line))
                        self.gps_at = time.monotonic()
                        if self.stop.is_set():
                            return
            except (OSError, ValueError) as error:
                self.log.info("gpsd lost", error=type(error).__name__)
            self.stop.wait(5)

    def poll(self) -> None:
        self.recover()
        while not self.stop.is_set():
            self.wake.clear()
            try:
                self.latest = self.look()
                if self.obey():
                    self.latest = self.look()
            except Exception:  # anything: a screen that stops updating would lie
                self.log.exception("look failed")
                self.latest = Snapshot(now=time.time())
            self.wake.wait(FAST if self.page == "DEVICE" else POLL)
        if self.hunting:
            self.run("release", self.hunting)

    def recover(self) -> None:
        """Let go of a radio the last run was killed hunting with."""
        if self.marker and self.marker.exists():
            self.hunting = self.marker.read_text().strip()
            self.commands.put(("release", self.hunting))

    def obey(self) -> bool:
        """Carry out what was tapped; whether there was anything."""
        done = False
        while True:
            try:
                verb, name = self.commands.get_nowait()
            except queue.Empty:
                return done
            self.run(verb, name)
            done = True

    def run(self, verb: str, name: str) -> None:
        """One command; the notice says how it went."""
        try:
            self.notice = self.control(verb, name)
            self.log.info("command", verb=verb, radio=name, result=self.notice)
        except (OSError, ValueError) as error:
            self.notice = f"Kismet refused to {verb}: {error}"
            self.log.warning("command failed", verb=verb, radio=name, error=str(error))
            if verb == "release" and not isinstance(error, urllib.error.HTTPError):
                self.hunted("")  # Kismet is gone, and it hops again when it's back

    def control(self, verb: str, name: str) -> str:
        """Send one command to Kismet, and say what was done. A hunt names
        the device's radio itself."""
        radios = self.latest.radios
        if verb == "hunt":
            detail = self.latest.detail
            found = hunter(radios, detail.device) if detail and self.page == "DEVICE" else None
            if found is None:
                return "No radio can sit on its channel"
            radio, channel = found
            self.hunted(radio.name)  # first, so a kill right after still lets go
            self.tell(radio, "set_channel", {"channel": channel})
            return f"{radio.label} radio locked to channel {channel}"
        radio = next((radio for radio in radios if radio.name == name), None)
        if radio is None:
            return "No such radio"
        match verb:
            case "connect":
                definition = definitions().get(name)
                # Kismet would add one it already has a second time.
                if radio.state != "missing" or not self.latest.kismet_up or not definition:
                    return f"{radio.label} can't be connected"
                # It can take seconds: the capture helper starts and sets the radio up.
                self.ask("/datasource/add_source.cmd", {"definition": definition})
                return f"{radio.label} radio added"
            case "release":
                if radio.uuid:
                    self.tell(radio, "set_hop")
                self.hunted("")
                return f"{radio.label} radio hopping again"
            case "pause" | "resume" | "open":
                self.tell(radio, f"{verb}_source")
                return f"{radio.label} radio " + {"pause": "paused", "resume": "resumed", "open": "reopened"}[verb]
        raise ValueError(f"no command {verb}")

    def tell(self, radio: Radio, command: str, body: dict | None = None) -> None:
        self.ask(f"/datasource/by-uuid/{radio.uuid}/{command}.cmd", body or {})

    def hunted(self, name: str) -> None:
        self.hunting = name
        if self.marker and name:
            self.marker.write_text(name)
        elif self.marker:
            self.marker.unlink(missing_ok=True)

    def page_extras(self, devices: tuple[Device, ...], follows: frozenset[str], now: float) -> dict[str, Any]:
        """What only the open page shows."""
        match self.page:
            case "CHANNELS":
                return {"channels": parse_channels(self.ask("/channels/channels.json"), devices, now)}
            case "ALERTS":
                return {"messages": parse_messages(self.ask(f"/messagebus/last-time/-{ALERT_AGE}/messages.json"))}
            case "SYSTEM":
                status = {
                    key.removeprefix("kismet.system."): value for key, value in self.ask("/system/status.json").items()
                }
                server = Server(
                    version=status.get("version") or "",
                    memory=int(status.get("memory.rss") or 0) // 1024,
                    started=float(status.get("timestamp.start_sec") or 0),
                )
                return {"server": server}
            case "DEVICE" if self.key:
                try:
                    record = self.ask(
                        f"/devices/by-key/{urllib.parse.quote(self.key)}/device.json", {"fields": DETAIL_FIELDS}
                    )
                except urllib.error.HTTPError:  # Kismet has dropped it (it answers 500)
                    return {}
                return {"detail": parse_detail(record, now, follows)}
        return {}

    def look(self) -> Snapshot:
        system, clock, now = read_system(), time.monotonic(), time.time()
        snap = Snapshot(now=now, system=system)
        totals: dict[str, int] = {}
        try:
            phys = self.ask("/phy/all_phys.json")
            sources = self.ask("/datasource/all_sources.json")
            records = self.ask(f"/devices/last-time/-{RECENT}/devices.json", {"fields": FIELDS})
            alerts = self.ask(f"/alerts/last-time/{now - ALERT_AGE:.0f}/alerts.json")
            follows = read_follows()
            devices = tuple(filter(None, (parse_device(record, follows) for record in records)))
            extras = self.page_extras(devices, follows, now)
        except (OSError, ValueError):  # Kismet stopped (at home) or still starting
            pass
        else:
            totals = phy_totals(phys)
            snap = replace(
                snap,
                kismet_up=True,
                wifi_total=totals["wifi"],
                bluetooth_total=totals["bluetooth"],
                devices=devices,
                radios=self.rates.radios(sources, clock),
                kismet_alerts=parse_alerts(alerts),
                **extras,
            )
        if snap.kismet_up != self.latest.kismet_up:
            self.log.info("kismet answering" if snap.kismet_up else "kismet not answering")
        for phy, minutes in self.minutes.items():
            minutes.add(totals.get(phy), clock)
        return replace(
            snap,
            wifi_minutes=tuple(self.minutes["wifi"].counts),
            bluetooth_minutes=tuple(self.minutes["bluetooth"].counts),
            hunting=self.hunting,
            notice=self.notice,
        )
