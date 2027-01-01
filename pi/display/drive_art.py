"""drive-display's screens, drawn with pygame in neon (the user, 2027-01-01):
brick-panel's palette, glowing edges and text, a grid running to the horizon.

Green, amber and red only ever mean good, careful and trouble; what's just
decoration is cyan, magenta, violet or blue. Nothing moves that the data
doesn't move, and every glow is drawn once and kept, so the look costs the
battery next to nothing: this is a backlit panel, as hungry black as lit.

draw() paints one of PAGES for a Snapshot and returns what can be tapped.
Terminus is a bitmap design: it's sharp only at the sizes in the font
(12 to 32) and their multiples, drawn without antialiasing."""

from __future__ import annotations

import functools
import math
import time
from dataclasses import dataclass

import pygame
from drive_data import alert_label
from drive_data import Channel
from drive_data import Device
from drive_data import Event
from drive_data import hunter
from drive_data import MEDIUM
from drive_data import MINUTES
from drive_data import Radio
from drive_data import Satellite
from drive_data import Snapshot

SIZE = WIDTH, HEIGHT = 800, 480
FONT = "/usr/share/fonts/truetype/terminus/TerminusTTF-4.46.0.ttf"
PAGES = ("GLANCE", "DRIVE", "NEARBY", "CHANNELS", "RADIOS", "ALERTS", "SKY", "SYSTEM")

BACKGROUND = "#05040c"
PANEL = "#0d0b20"
RAISED = "#15112e"
LINE = "#241f4d"
LINE_BRIGHT = "#443b86"
TEXT = "#dff6ff"
BRIGHT = "#ffffff"  # what's read at a glance
DIM = "#a5aede"
FAINT = "#7880b4"
CYAN = "#00eaff"  # Wi-Fi
MAGENTA = "#ff2bd6"  # Bluetooth
VIOLET = "#a960ff"
BLUE = "#4d8dff"
OK = "#39ff6a"
WARN = "#ffb300"
ERROR = "#ff3355"
ERROR_DIM = "#7a1630"  # the other half of an alert's flash

MARGIN = 10
HEADER = 46
TABS = pygame.Rect(0, 426, WIDTH, 54)
BODY = pygame.Rect(MARGIN, HEADER + 8, WIDTH - 2 * MARGIN, TABS.top - HEADER - 16)
ROWS = 7  # on NEARBY, each tall enough to tap
LOW_BATTERY = 20  # percent, as the handheld's screen
HOT = 65  # degrees C, as LED3's orange
# The darker neons, lifted for small text.
TINTS = {VIOLET: "#cba3ff", BLUE: "#8fb8ff", MAGENTA: "#ff7ae6"}
CUT = 10  # a panel's two cut corners
HALO = 18  # how far a glow reaches
# Each page's own color, on its tab and its title.
ACCENTS = {
    "GLANCE": CYAN,
    "DRIVE": CYAN,
    "NEARBY": MAGENTA,
    "DEVICE": MAGENTA,
    "CHANNELS": VIOLET,
    "RADIOS": BLUE,
    "ALERTS": MAGENTA,
    "SKY": BLUE,
    "SYSTEM": VIOLET,
}


@dataclass(frozen=True)
class View:
    """What the taps have chosen."""

    page: str = "GLANCE"
    strongest: bool = False  # NEARBY: by signal, not the newest first
    offset: int = 0  # NEARBY: rows paged past
    key: str = ""  # DEVICE: the one opened


Buttons = list[tuple[pygame.Rect, str]]


@functools.cache
def font(size: int) -> pygame.font.Font:
    try:
        return pygame.font.Font(FONT, size)
    except FileNotFoundError:  # not on a Pi: the tests
        return pygame.font.Font(None, size)


@functools.lru_cache(maxsize=512)
def words(text: str, size: int, color: str) -> pygame.Surface:
    return font(size).render(text, False, color)


@functools.cache
def mix(color: str, other: str, share: float) -> pygame.Color:
    """A color with a share of another in it."""
    return pygame.Color(color).lerp(other, share)


def blurred(shape: pygame.Surface, strength: int = 2) -> pygame.Surface:
    """A shape's glow: itself, shrunk and grown back, laid over itself to brighten."""
    width, height = shape.get_size()
    small = pygame.transform.smoothscale(shape, (max(1, width // 6), max(1, height // 6)))
    soft = pygame.transform.smoothscale(small, (width, height))
    glowing = soft.copy()
    for _ in range(strength - 1):
        glowing.blit(soft, (0, 0))
    return glowing


@functools.lru_cache(maxsize=64)
def glow(text: str, size: int, color: str) -> pygame.Surface:
    """The text's halo, as a neon tube's."""
    lit = words(text, size, color)
    halo = pygame.Surface((lit.get_width() + 2 * HALO, lit.get_height() + 2 * HALO), pygame.SRCALPHA)
    halo.blit(lit, (HALO, HALO))
    return blurred(halo)


@functools.lru_cache(maxsize=256)
def fade(size: tuple[int, int], top: str, bottom: str, share: float) -> pygame.Surface:
    """A block that runs from one color down to a share of another."""
    ends = pygame.Surface((1, 2))
    ends.set_at((0, 0), pygame.Color(top))
    ends.set_at((0, 1), mix(top, bottom, share))
    return pygame.transform.smoothscale(ends, size)


def neon_bar(screen: pygame.Surface, box: pygame.Rect, color: str) -> None:
    """A chart's bar: bright at the top, with a white-hot cap."""
    if box.width > 0 and box.height > 0:
        screen.blit(fade(box.size, color, BACKGROUND, 0.65), box)
        pygame.draw.rect(screen, mix(color, BRIGHT, 0.6), (box.left, box.top, box.width, min(2, box.height)))


@functools.cache
def backdrop() -> pygame.Surface:
    """Night over a grid that runs to the horizon."""
    scene = fade(SIZE, BACKGROUND, VIOLET, 0.16).copy()
    horizon = HEIGHT // 2 + 20
    line = mix(BACKGROUND, VIOLET, 0.34)
    for across in range(-1400, 1401, 100):
        pygame.draw.aaline(scene, line, (WIDTH // 2 + across // 8, horizon), (WIDTH // 2 + across, HEIGHT))
    for step in range(9):
        down = horizon + round((HEIGHT - horizon) * (step / 8) ** 2)
        pygame.draw.line(scene, line, (0, down), (WIDTH, down))
    return scene


@functools.cache
def scanlines() -> pygame.Surface:
    lines = pygame.Surface(SIZE, pygame.SRCALPHA)
    for top in range(0, HEIGHT, 3):
        pygame.draw.line(lines, (0, 0, 0, 40), (0, top), (WIDTH, top))
    return lines


@functools.cache
def rainbow() -> pygame.Surface:
    """The strip of neon along the top."""
    strip = pygame.Surface((5, 1))
    for left, color in enumerate((MAGENTA, VIOLET, CYAN, BLUE, MAGENTA)):
        strip.set_at((left, 0), color)
    return pygame.transform.smoothscale(strip, (WIDTH, 3))


def write(
    screen: pygame.Surface,
    text: str,
    at: tuple[float, float],
    size: int = 20,
    color: str = TEXT,
    *,
    anchor: str = "topleft",
    halo: str = "",
) -> pygame.Rect:
    """Text with the named corner (or side) of its box at a point, and a glow
    of the halo's color around it."""
    lit = words(text, size, color)
    box = lit.get_rect(**{anchor: at})
    if halo:
        screen.blit(glow(text, size, halo), (box.left - HALO, box.top - HALO))
    screen.blit(lit, box)
    return box


def glitched(screen: pygame.Surface, text: str, at: tuple[float, float], size: int, halo: str) -> pygame.Rect:
    """Text with its magenta and cyan slipped apart, from the middle of its left side."""
    write(screen, text, (at[0] - 2, at[1]), size, MAGENTA, anchor="midleft", halo=halo)
    write(screen, text, (at[0] + 2, at[1]), size, CYAN, anchor="midleft")
    return write(screen, text, at, size, BRIGHT, anchor="midleft")


def fit(text: str, size: int, width: int) -> str:
    """The text, cut with ".." to a width in pixels. What a stranger named a
    network can hold anything, so unprintable characters become dots."""
    text = "".join(char if char.isprintable() else "." for char in text)
    if font(size).size(text)[0] <= width:
        return text
    while text and font(size).size(text + "..")[0] > width:
        text = text[:-1]
    return text + ".."


@functools.lru_cache(maxsize=128)
def frame(size: tuple[int, int], edge: str) -> pygame.Surface:
    """A panel's box: two corners cut, its edge glowing inwards, two corners lit."""
    width, height = size
    right, bottom = width - 1, height - 1
    outline = ((CUT, 0), (right, 0), (right, bottom - CUT), (right - CUT, bottom), (0, bottom), (0, CUT))
    box = pygame.Surface(size, pygame.SRCALPHA)
    pygame.draw.polygon(box, PANEL, outline)
    light = pygame.Surface(size, pygame.SRCALPHA)
    pygame.draw.polygon(light, edge, outline, width=3)
    light = blurred(light, 1)
    light.set_alpha(150)
    inside = pygame.mask.from_surface(box).to_surface(setcolor=(255, 255, 255, 255), unsetcolor=(0, 0, 0, 0))
    box.blit(light, (0, 0))
    box.blit(inside, (0, 0), special_flags=pygame.BLEND_RGBA_MIN)
    pygame.draw.polygon(box, mix(PANEL, edge, 0.6), outline, width=1)
    reach = min(26, width // 4, height // 3)
    pygame.draw.lines(box, edge, False, ((0, CUT + reach), (0, CUT), (CUT, 0), (CUT + reach, 0)), width=2)
    low = ((right, bottom - CUT - reach), (right, bottom - CUT), (right - CUT, bottom), (right - CUT - reach, bottom))
    pygame.draw.lines(box, edge, False, low, width=2)
    return box


def panel(screen: pygame.Surface, box: pygame.Rect, title: str = "", note: str = "", edge: str = VIOLET) -> None:
    screen.blit(frame(box.size, edge), box)
    if title:
        write(screen, title, (box.left + 14, box.top + 8), 18, TINTS.get(edge, edge))
    if note:
        write(screen, note, (box.right - 12, box.top + 8), 18, DIM, anchor="topright")


def tile(
    screen: pygame.Surface, box: pygame.Rect, label: str, value: str, note: str, color: str, size: int = 56
) -> None:
    edge = VIOLET if color in (TEXT, FAINT) else color
    panel(screen, box, label, edge=edge)
    while size > 32 and font(size).size(value)[0] > box.width - 20:
        size -= 8
    write(screen, value, (box.left + 12, box.centery + 2), size, color, anchor="midleft", halo=edge)
    write(screen, fit(note, 18, box.width - 20), (box.left + 12, box.bottom - 8), 18, DIM, anchor="bottomleft")


def clock_text(now: float) -> str:
    """The time on a 12-hour clock: 4:05 PM."""
    return time.strftime("%-I:%M %p", time.localtime(now))


def parked(snap: Snapshot) -> bool:
    """At home with Kismet stopped, as it's meant to be there."""
    return bool(snap.system.home) and not snap.kismet_up


def mode(snap: Snapshot) -> tuple[str, str]:
    """What the Pi is doing, in a word, and its color."""
    if snap.kismet_up:
        return ("HOME", WARN) if snap.system.home else ("WARDRIVING", OK)
    return ("PARKED", DIM) if parked(snap) else ("KISMET DOWN", ERROR)


def troubles(snap: Snapshot) -> list[str]:
    """What's wrong with what a drive needs. Parked at home, Kismet and the
    radios are off on purpose, and the GPS hears nothing indoors."""
    found = []
    battery = snap.system.battery
    if battery is not None and battery <= LOW_BATTERY:
        found.append(f"battery at {battery:.0f}%")
    if snap.system.under_voltage:
        found.append("under-voltage")
    if not snap.kismet_up:
        return found if snap.system.home else [*found, "Kismet isn't answering"]
    found += [f"{radio.label} radio {radio.state}" for radio in snap.radios if radio.state != "ok"]
    if snap.gps.mode == 0:
        found.append("GPS not answering")
    found += [f"Kismet alert {event.title}" for event in snap.kismet_alerts if serious(event, snap.now)][:1]
    return found


def serious(event: Event, now: float) -> bool:
    """One of Kismet's alerts bad and recent enough to bring up on DRIVE."""
    return (event.severity or 0) >= MEDIUM and now - event.when < 120


def header(screen: pygame.Surface, snap: Snapshot, name: str, accent: str) -> None:
    pygame.draw.rect(screen, RAISED, (0, 0, WIDTH, HEADER))
    pygame.draw.line(screen, accent, (0, HEADER), (WIDTH, HEADER))
    screen.blit(rainbow(), (0, 0))
    title = glitched(screen, name, (MARGIN + 4, 25), 32, accent)
    label, color = mode(snap)
    chip = words(label, 18, color).get_rect(midleft=(title.right + 26, 25))
    pygame.draw.rect(screen, color, chip.inflate(16, 8), width=1, border_radius=3)
    write(screen, label, chip.topleft, 18, color, halo=color)

    synced = snap.system.clock_synced
    clock = clock_text(snap.now) + ("" if synced else "?")
    left = write(screen, clock, (WIDTH - MARGIN - 2, 25), 32, TEXT if synced else WARN, anchor="midright").left
    battery, heat = snap.system.battery, snap.system.temperature
    if battery is not None:
        color = ERROR if battery <= LOW_BATTERY else DIM
        left = write(screen, f"BAT {battery:.0f}%", (left - 22, 25), 20, color, anchor="midright").left
    if heat is not None:
        write(screen, f"{heat:.0f}°C", (left - 22, 25), 20, ERROR if heat >= HOT else DIM, anchor="midright")


def tabs(screen: pygame.Surface, page: str) -> Buttons:
    """The pages along the bottom, each a finger wide."""
    width = WIDTH // len(PAGES)
    buttons = []
    for index, name in enumerate(PAGES):
        box = pygame.Rect(index * width, TABS.top, width, TABS.height)
        here = name == page or (name, page) == ("NEARBY", "DEVICE")
        accent = ACCENTS[name]
        if here:
            screen.blit(fade(box.size, LINE_BRIGHT, BACKGROUND, 1), box)
        else:
            pygame.draw.rect(screen, BACKGROUND, box)
        pygame.draw.line(screen, accent if here else LINE_BRIGHT, box.topleft, box.topright, 3 if here else 1)
        ink = BRIGHT if here else TINTS.get(accent, accent)
        write(screen, name, box.center, 20, ink, anchor="center", halo=accent if here else "")
        buttons.append((box, f"page:{name}"))
    return buttons


def minute_bars(screen: pygame.Surface, box: pygame.Rect, title: str, counts: tuple[int, ...], color: str) -> None:
    """New devices per minute, now on the right, on a scale of its own."""
    panel(screen, box, title, f"{counts[-1] if counts else 0} this minute", edge=color)
    plot = pygame.Rect(box.left + 12, box.top + 32, box.width - 62, box.height - 42)
    top = max(5, *counts) if counts else 5
    pygame.draw.line(screen, LINE, plot.topleft, plot.topright)
    pygame.draw.line(screen, LINE_BRIGHT, plot.bottomleft, plot.bottomright)
    write(screen, str(top), (box.right - 12, plot.top + 2), 18, FAINT, anchor="topright")
    step = plot.width / MINUTES
    for back, count in enumerate(reversed(counts)):
        if count:
            height = max(2, round(count / top * plot.height))
            left = plot.right - round((back + 1) * step)
            bar = pygame.Rect(left, plot.bottom - height, round(step) - 2, height)
            neon_bar(screen, bar, color)


def radio_rows(screen: pygame.Surface, box: pygame.Rect, radios: tuple[Radio, ...], off: bool) -> None:
    """Each capture radio, green and its packets a second or red and what's
    wrong; all plain "off" when parked, as Kismet is stopped on purpose."""
    panel(screen, box, "RADIOS", "packets/s")
    height = (box.height - 38) // len(radios)
    for index, radio in enumerate(radios):
        middle = box.top + 34 + index * height + height // 2
        good = radio.state == "ok"
        color = OK if good else (FAINT if off else ERROR)
        pygame.draw.circle(screen, color, (box.left + 20, middle), 6, width=0 if good else 2)
        write(screen, radio.label, (box.left + 36, middle), 20, TEXT, anchor="midleft")
        rate = "--" if radio.rate is None else f"{radio.rate:.0f}"
        if radio.channel:
            rate = f"ch {radio.channel}  {rate}"
        value = rate if good else ("off" if off else radio.state.upper())
        write(screen, value, (box.right - 12, middle), 20, DIM if good else color, anchor="midright")


def strip(screen: pygame.Surface, box: pygame.Rect, snap: Snapshot) -> None:
    """One line under DRIVE: an alert, then trouble, then the newest network."""
    alerts, wrong = snap.alerts, troubles(snap)
    if alerts:
        flash = int(snap.now) % 2 == 0
        pygame.draw.rect(screen, ERROR if flash else ERROR_DIM, box, border_radius=5)
        more = f"  +{len(alerts) - 1} more" if len(alerts) > 1 else ""
        signal = f"  {alerts[0].signal} dBm" if alerts[0].signal else ""
        text = fit(alert_label(alerts[0].alert) + signal + more, 24, box.width - 24)
        write(screen, text, (box.left + 12, box.centery), 24, BACKGROUND if flash else TEXT, anchor="midleft")
        return
    if wrong:
        panel(screen, box, edge=ERROR)
        text = fit("CHECK: " + ", ".join(wrong), 20, box.width - 24)
        write(screen, text, (box.left + 12, box.centery), 20, ERROR, anchor="midleft")
        return
    panel(screen, box)
    newest = max(
        (device for device in snap.devices if device.phy == "wifi"), key=lambda device: device.first, default=None
    )
    if newest is None:
        idle = "Parked at home, Kismet stopped." if not snap.kismet_up else "Listening ..."
        write(screen, idle, (box.left + 12, box.centery), 20, DIM, anchor="midleft")
        return
    label = write(screen, "NEWEST", (box.left + 12, box.centery), 18, FAINT, anchor="midleft")
    detail = f"{newest.band} GHz  {newest.security}  {age(snap.now - newest.first)}"
    right = write(screen, detail, (box.right - 12, box.centery), 18, DIM, anchor="midright").left
    name = fit(newest.name, 20, right - label.right - 28)
    write(screen, name, (label.right + 14, box.centery), 20, TEXT, anchor="midleft")


def age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    return f"{seconds // 60}m" if seconds < 3600 else f"{seconds // 3600}h"


def fix(snap: Snapshot) -> tuple[str, str]:
    """The GPS fix in a word, and its color."""
    return {3: ("3D", OK), 2: ("2D", WARN), 1: ("NO FIX", WARN)}.get(snap.gps.mode, ("--", ERROR))


def draw_drive(screen: pygame.Surface, snap: Snapshot, view: View) -> Buttons:
    gap, height = 8, 132
    width = (BODY.width - 3 * gap) // 4
    boxes = [pygame.Rect(BODY.left + index * (width + gap), BODY.top, width, height) for index in range(4)]
    tile(screen, boxes[0], "WI-FI", f"{snap.wifi_total:,}", f"{snap.heard('wifi')} last minute", CYAN)
    tile(screen, boxes[1], "BLUETOOTH", f"{snap.bluetooth_total:,}", f"{snap.heard('bluetooth')} last minute", MAGENTA)
    word, color = fix(snap)
    tile(screen, boxes[2], "GPS", word, f"{snap.gps.used} of {snap.gps.seen} sats", color)
    speed = "--" if snap.gps.speed is None else f"{snap.gps.speed:.0f}"
    tile(screen, boxes[3], "SPEED", speed, f"mph {compass(snap.gps.heading)}".strip(), TEXT)

    foot = pygame.Rect(BODY.left, BODY.bottom - 44, BODY.width, 44)
    middle = pygame.Rect(BODY.left, BODY.top + height + gap, BODY.width, foot.top - BODY.top - height - 2 * gap)
    chart_width = 2 * width + gap + 60
    half = (middle.height - gap) // 2
    upper = pygame.Rect(middle.left, middle.top, chart_width, half)
    minute_bars(screen, upper, "NEW WI-FI, 30 MIN", snap.wifi_minutes, CYAN)
    minute_bars(screen, upper.move(0, half + gap), "NEW BLUETOOTH, 30 MIN", snap.bluetooth_minutes, MAGENTA)
    left = middle.left + chart_width + gap
    radio_rows(
        screen,
        pygame.Rect(left, middle.top, middle.right - left, 2 * half + gap),
        snap.radios,
        parked(snap),
    )
    strip(screen, foot, snap)
    if snap.alerts:
        page = "NEARBY"
    elif snap.kismet_up and any(radio.state != "ok" for radio in snap.radios):
        page = "RADIOS"
    else:
        page = "SYSTEM" if troubles(snap) else "NEARBY"
    return [(foot, f"page:{page}")]


def compass(heading: float | None) -> str:
    if heading is None:
        return ""
    return ("N", "NE", "E", "SE", "S", "SW", "W", "NW")[round(heading / 45) % 8]


# Weak to strong, for a signal's bars.
RAMP = (VIOLET, VIOLET, BLUE, CYAN, CYAN)


def ramp_step(signal: int) -> int:
    """A signal's place on RAMP: under -80 dBm is the first, -50 and up the last."""
    return min(len(RAMP) - 1, max(0, (signal + 90) // 10))


def signal_bars(screen: pygame.Surface, at: tuple[int, int], signal: int | None) -> None:
    """Five bars from -90 to -50 dBm, from their bottom left corner."""
    full = 0 if signal is None else ramp_step(signal) + 1
    for index in range(5):
        height = 5 + 4 * index
        bar = pygame.Rect(at[0] + index * 8, at[1] - height, 6, height)
        pygame.draw.rect(screen, RAMP[full - 1] if index < full else LINE_BRIGHT, bar)


def button(screen: pygame.Surface, box: pygame.Rect, text: str, on: bool = False) -> None:
    screen.blit(frame(box.size, CYAN if on else LINE_BRIGHT), box)
    write(screen, text, box.center, 20, BRIGHT if on else DIM, anchor="center", halo=CYAN if on else "")


def ordered(devices: tuple[Device, ...], strongest: bool) -> list[Device]:
    """NEARBY's order: alerts first, then the strongest or the newest."""
    return sorted(
        devices, key=lambda device: (not device.alert, -(device.strength if strongest else device.first), device.name)
    )


def draw_nearby(screen: pygame.Surface, snap: Snapshot, view: View) -> Buttons:
    bar = pygame.Rect(BODY.left, BODY.top, BODY.width, 46)
    newest = pygame.Rect(bar.left, bar.top, 130, bar.height)
    strongest = pygame.Rect(bar.left + 138, bar.top, 150, bar.height)
    down = pygame.Rect(bar.right - 84, bar.top, 84, bar.height)
    up = down.move(-92, 0)
    button(screen, newest, "NEWEST", not view.strongest)
    button(screen, strongest, "STRONGEST", view.strongest)
    button(screen, up, "UP")
    button(screen, down, "DOWN")
    devices = ordered(snap.devices, view.strongest)
    offset = min(view.offset, max(0, (len(devices) - 1) // ROWS * ROWS))
    shown = devices[offset : offset + ROWS]
    place = f"{offset + 1}-{offset + len(shown)} of {len(devices)}" if shown else "none"
    write(screen, place, (up.left - 16, bar.centery), 20, DIM, anchor="midright")

    table = pygame.Rect(BODY.left, bar.bottom + 8, BODY.width, BODY.bottom - bar.bottom - 8)
    panel(screen, table)
    if not shown:
        text = "Nothing heard in the last minute." if snap.kismet_up else "Kismet isn't running."
        write(screen, text, table.center, 20, DIM, anchor="center")
    height = (table.height - 8) // ROWS
    rows: Buttons = []
    for index, device in enumerate(shown):
        top = table.top + 4 + index * height
        middle = top + height // 2
        if index:
            pygame.draw.line(screen, LINE, (table.left + 8, top), (table.right - 8, top))
        color = ERROR if device.alert else (CYAN if device.phy == "wifi" else MAGENTA)
        pygame.draw.rect(screen, color, (table.left + 8, top + 6, 4, height - 11))
        rows.append((pygame.Rect(table.left, top, table.width, height), f"open:{device.key}"))
        name = f"! {alert_label(device.alert)}" if device.alert else device.name
        write(
            screen, fit(name, 20, 350), (table.left + 22, middle), 20, ERROR if device.alert else TEXT, anchor="midleft"
        )
        where = f"{device.band} GHz {device.channel}" if device.phy == "wifi" else "Bluetooth"
        write(screen, fit(where, 18, 130), (table.left + 388, middle), 18, DIM, anchor="midleft")
        color = WARN if device.security in ("OPEN", "WEP") else DIM
        write(screen, device.security, (table.left + 528, middle), 18, color, anchor="midleft")
        signal_bars(screen, (table.left + 592, middle + 10), device.signal)
        level = "--" if device.signal is None else str(device.signal)
        write(screen, level, (table.left + 684, middle), 18, DIM, anchor="midright")
        write(screen, age(snap.now - device.first), (table.right - 12, middle), 18, DIM, anchor="midright")
    return [(newest, "sort:newest"), (strongest, "sort:strongest"), (up, "rows:up"), (down, "rows:down")] + rows


@functools.cache
def orb(color: str) -> pygame.Surface:
    """A lit dot, 8 pixels across its radius, in its glow."""
    lamp = pygame.Surface((48, 48), pygame.SRCALPHA)
    pygame.draw.circle(lamp, color, (24, 24), 11)
    lamp = blurred(lamp)
    pygame.draw.circle(lamp, color, (24, 24), 8)
    pygame.draw.circle(lamp, mix(color, BRIGHT, 0.7), (22, 22), 3)
    return lamp


def sky_point(sat: Satellite, center: tuple[int, int], radius: int) -> tuple[int, int]:
    """Where a satellite is on the plot: north up, overhead in the middle."""
    out = radius * (90 - min(90.0, max(0.0, sat.elevation))) / 90
    angle = math.radians(sat.azimuth)
    return round(center[0] + out * math.sin(angle)), round(center[1] - out * math.cos(angle))


def draw_sky(screen: pygame.Surface, snap: Snapshot, view: View) -> Buttons:
    plot = pygame.Rect(BODY.left, BODY.top, BODY.height, BODY.height)
    panel(screen, plot, edge=BLUE)
    center, radius = plot.center, plot.width // 2 - 30
    for part in (1, 2, 3):
        pygame.draw.circle(screen, mix(PANEL, BLUE, 0.3 * part), center, radius * part // 3, width=1)
    pygame.draw.line(screen, LINE, (center[0] - radius, center[1]), (center[0] + radius, center[1]))
    pygame.draw.line(screen, LINE, (center[0], center[1] - radius), (center[0], center[1] + radius))
    for text, across, down in (("N", 0, -1), ("E", 1, 0), ("S", 0, 1), ("W", -1, 0)):
        at = center[0] + across * (radius + 15), center[1] + down * (radius + 15)
        write(
            screen, text, at, 20, BRIGHT if text == "N" else DIM, anchor="center", halo=MAGENTA if text == "N" else ""
        )
    # gpsd gives 0, 0 for a satellite it can't place yet.
    placed = [sat for sat in snap.gps.satellites if sat.azimuth or sat.elevation]
    for sat in placed:
        at = sky_point(sat, center, radius)
        if sat.used:
            lamp = orb(OK)
            screen.blit(lamp, lamp.get_rect(center=at))
        else:
            pygame.draw.circle(screen, PANEL, at, 10)
            pygame.draw.circle(screen, FAINT, at, 8, width=2)
    if not placed:
        write(screen, "Looking for satellites ...", center, 20, WARN, anchor="center")

    side = pygame.Rect(plot.right + 8, BODY.top, BODY.right - plot.right - 8, BODY.height)
    gps = snap.gps
    word, color = fix(snap)
    gap = 8
    width, height = (side.width - gap) // 2, (side.height - 2 * gap) // 3
    cells = (
        ("FIX", word, f"{gps.used} used, {gps.seen} seen", color),
        ("SPEED", "--" if gps.speed is None else f"{gps.speed:.0f}", "mph", TEXT),
        ("HEADING", compass(gps.heading) or "--", "" if gps.heading is None else f"{gps.heading:.0f}°", TEXT),
        ("ALTITUDE", "--" if gps.altitude is None else f"{gps.altitude:,.0f}", "feet", TEXT),
        ("PRECISION", "--" if gps.hdop is None else f"{gps.hdop:.1f}", "HDOP, low is good", TEXT),
        ("SIGNAL", str(round(max((sat.strength for sat in gps.satellites), default=0))), "dBHz, the best one", TEXT),
    )
    for index, (label, value, note, ink) in enumerate(cells):
        at = side.left + index % 2 * (width + gap), side.top + index // 2 * (height + gap)
        tile(screen, pygame.Rect(at, (width, height)), label, value, note, ink, size=40)
    return []


def draw_system(screen: pygame.Surface, snap: Snapshot, view: View) -> Buttons:
    system = snap.system
    wrong = troubles(snap)

    def known(value: float | None, form: str) -> str:
        return "--" if value is None else form.format(value)

    hours, minutes = divmod(int(system.uptime) // 60, 60)
    columns = (
        (
            "THE PI",
            ("Temperature", known(system.temperature, "{:.0f} °C"), (system.temperature or 0) >= HOT),
            ("Battery", known(system.battery, "{:.0f}%"), system.battery is not None and system.battery <= LOW_BATTERY),
            ("Power", {None: "--", False: "good", True: "LOW"}[system.under_voltage], bool(system.under_voltage)),
            ("Load", known(system.load, "{:.2f}"), False),
            (
                "Memory free",
                known(system.memory_free, "{} MB"),
                system.memory_free is not None and system.memory_free < 80,
            ),
            ("Up", f"{hours}h {minutes:02d}m", False),
            ("Card free", known(system.disk_free, "{:.1f} GB"), system.disk_free is not None and system.disk_free < 4),
            ("Clock", "synced" if system.clock_synced else "not synced", not system.clock_synced),
        ),
        (
            "THE CAPTURE",
            ("Kismet", "running" if snap.kismet_up else "stopped", not snap.kismet_up and not system.home),
            ("Version", snap.server.version.partition("-")[0] or "--", False),
            ("Running for", age(snap.now - snap.server.started) if snap.server.started else "--", False),
            ("Its memory", f"{snap.server.memory} MB" if snap.server.memory else "--", False),
            ("Radios", f"{sum(radio.state == 'ok' for radio in snap.radios)} of {len(snap.radios)}", False),
            ("Devices", f"{snap.wifi_total + snap.bluetooth_total:,}", False),
            ("This log", f"{system.log_bytes / 1e6:,.1f} MB", False),
            ("Waiting to sync", str(system.sessions), False),
        ),
    )
    gap, foot = 8, 44
    width = (BODY.width - gap) // 2
    for index, ((title, *rows), edge) in enumerate(zip(columns, (CYAN, MAGENTA), strict=True)):
        box = pygame.Rect(BODY.left + index * (width + gap), BODY.top, width, BODY.height - foot - gap)
        panel(screen, box, title, edge=edge)
        for row, (label, value, bad) in enumerate(rows):
            middle = box.top + 50 + row * 32
            write(screen, label, (box.left + 12, middle), 20, DIM, anchor="midleft")
            write(screen, value, (box.right - 12, middle), 20, ERROR if bad else TEXT, anchor="midright")
    box = pygame.Rect(BODY.left, BODY.bottom - foot, BODY.width, foot)
    panel(screen, box, edge=ERROR if wrong else VIOLET)
    text = fit("CHECK: " + ", ".join(wrong) if wrong else "Nothing needs a look.", 20, box.width - 24)
    write(screen, text, (box.left + 12, box.centery), 20, ERROR if wrong else OK, anchor="midleft")
    return []


def notice(screen: pygame.Surface, box: pygame.Rect, text: str, idle: str) -> None:
    """A line for how the last command went."""
    panel(screen, box)
    shown = fit(text or idle, 20, box.width - 24)
    write(screen, shown, (box.left + 12, box.centery), 20, TEXT if text else FAINT, anchor="midleft")


def signal_history(screen: pygame.Surface, box: pygame.Rect, levels: tuple[int | None, ...]) -> None:
    """A minute of signal, a bar a second from -100 to -30 dBm, now on the
    right; a gap is a second it wasn't heard."""
    panel(screen, box, "SIGNAL, LAST MINUTE", "dBm", edge=CYAN)
    plot = pygame.Rect(box.left + 50, box.top + 40, box.width - 62, box.height - 52)
    for level in (-40, -60, -80):
        height = plot.bottom - round((level + 100) / 70 * plot.height)
        pygame.draw.line(screen, LINE, (plot.left, height), (plot.right, height))
        write(screen, str(level), (plot.left - 8, height), 18, FAINT, anchor="midright")
    pygame.draw.line(screen, LINE_BRIGHT, plot.bottomleft, plot.bottomright)
    step = plot.width / 60
    for back, level in enumerate(reversed(levels)):
        if level is not None:
            height = max(2, round((min(-30, max(-100, level)) + 100) / 70 * plot.height))
            bar = pygame.Rect(plot.right - round((back + 1) * step), plot.bottom - height, round(step) - 2, height)
            neon_bar(screen, bar, RAMP[ramp_step(level)])


def draw_device(screen: pygame.Surface, snap: Snapshot, view: View) -> Buttons:
    """One device. HUNT keeps the radio on its channel, so it's heard all
    the time and the signal can be followed to it; leaving lets go."""
    back = pygame.Rect(BODY.left, BODY.top, 100, 46)
    button(screen, back, "BACK")
    buttons: Buttons = [(back, "page:NEARBY")]
    detail = snap.detail
    if detail is None:
        write(
            screen,
            "Looking it up ..." if snap.kismet_up else "Kismet isn't running.",
            BODY.center,
            20,
            DIM,
            anchor="center",
        )
        return buttons
    device = detail.device
    hunt = pygame.Rect(BODY.right - 130, BODY.top, 130, 46)
    if snap.hunting:
        button(screen, hunt, "STOP", on=True)
        buttons.append((hunt, f"do:release:{snap.hunting}"))
    elif hunter(snap.radios, device):
        button(screen, hunt, "HUNT")
        buttons.append((hunt, "do:hunt:"))
    color = ERROR if device.alert else TEXT
    title = f"! {alert_label(device.alert)}" if device.alert else device.name
    write(
        screen,
        fit(title, 28, hunt.left - back.right - 30),
        (back.right + 16, back.centery),
        28,
        color,
        anchor="midleft",
        halo=ERROR if device.alert else MAGENTA,
    )

    top, gap = back.bottom + 8, 8
    left = pygame.Rect(BODY.left, top, 250, 130)
    signal = "--" if device.signal is None else str(device.signal)
    quiet = snap.now - detail.last
    span = "" if detail.weakest is None else f"{detail.weakest} to {detail.strongest}"
    tile(screen, left, "SIGNAL, dBm", signal, span, TEXT if quiet < 10 else FAINT, size=64)
    chart = pygame.Rect(left.right + gap, top, BODY.right - left.right - gap, 130)
    signal_history(screen, chart, detail.history)

    facts = pygame.Rect(BODY.left, left.bottom + gap, BODY.width, BODY.bottom - left.bottom - 2 * gap - 44)
    panel(screen, facts)
    wifi = device.phy == "wifi"
    rows = (
        ("Address", detail.mac),
        ("Maker", detail.maker or "--"),
        ("Channel", f"{device.channel}, {device.band} GHz" if wifi else "Bluetooth"),
        ("Security", device.security or "--"),
        ("Last heard", age(quiet) + " ago"),
        ("First heard", age(snap.now - device.first) + " ago"),
        ("Packets", f"{detail.packets:,}"),
        ("Alerts", str(detail.alerts)),
    )
    column = facts.width // 2
    for index, (label, value) in enumerate(rows):
        across = facts.left + 12 + index // 4 * column
        middle = facts.top + 18 + index % 4 * ((facts.height - 12) // 4)
        write(screen, label, (across, middle), 18, DIM, anchor="midleft")
        write(screen, fit(value, 20, column - 150), (across + 126, middle), 20, TEXT, anchor="midleft")
    idle = (
        "HUNT holds a radio on its channel until you leave."
        if wifi
        else "A Bluetooth device has no one channel to hunt on."
    )
    notice(screen, pygame.Rect(BODY.left, BODY.bottom - 44, BODY.width, 44), snap.notice, idle)
    return buttons


def band_bars(
    screen: pygame.Surface, box: pygame.Rect, title: str, channels: list[Channel], locked: set[int], color: str
) -> None:
    """A band's traffic by channel, with the networks heard on each above its
    bar. A channel a radio is locked to is in the theme's warning color."""
    networks = sum(channel.networks for channel in channels)
    panel(screen, box, title, f"{networks} networks", edge=color)
    plot = pygame.Rect(box.left + 12, box.top + 54, box.width - 24, box.height - 80)
    pygame.draw.line(screen, LINE_BRIGHT, plot.bottomleft, plot.bottomright)
    if not channels:
        write(screen, "Nothing heard yet.", plot.center, 20, DIM, anchor="center")
        return
    top = max(1, *(channel.packets for channel in channels))
    step = min(64, plot.width / len(channels))
    for index, channel in enumerate(channels):
        middle = round(plot.left + (index + 0.5) * step)
        height = max(2, round(channel.packets / top * plot.height)) if channel.packets else 0
        bar = pygame.Rect(0, 0, min(24, round(step) - 2), height)
        bar.midbottom = middle, plot.bottom
        held = channel.number in locked
        if height:
            neon_bar(screen, bar, WARN if held else color)
        if channel.networks:
            write(screen, str(channel.networks), (middle, plot.bottom - height - 3), 16, TEXT, anchor="midbottom")
        write(screen, str(channel.number), (middle, plot.bottom + 4), 16, WARN if held else DIM, anchor="midtop")


def draw_channels(screen: pygame.Surface, snap: Snapshot, view: View) -> Buttons:
    height = (BODY.height - 8 - 22) // 2
    low = [channel for channel in snap.channels if channel.band == "2.4"]
    high = [channel for channel in snap.channels if channel.band != "2.4"]
    locked = {int(radio.channel) for radio in snap.radios if radio.channel.isdigit()}
    upper = pygame.Rect(BODY.left, BODY.top, BODY.width, height)
    band_bars(screen, upper, "2.4 GHz", low, locked, CYAN)
    band_bars(screen, upper.move(0, height + 8), "5 GHz", high, locked, VIOLET)
    key = "Bar: packets in the last minute, each band to its own scale. Number: networks heard."
    write(screen, key, (BODY.left + 2, BODY.bottom), 16, FAINT, anchor="bottomleft")
    return []


# What a radio in each state can be told, and the button that tells it.
ORDERS = {
    "ok": ("PAUSE", "pause"),
    "paused": ("RESUME", "resume"),
    "error": ("REOPEN", "open"),
    "off": ("REOPEN", "open"),
    "missing": ("CONNECT", "connect"),
}


def draw_radios(screen: pygame.Surface, snap: Snapshot, view: View) -> Buttons:
    gap, foot = 8, 44
    height = (BODY.height - foot - gap) // len(snap.radios) - gap
    buttons: Buttons = []
    off = parked(snap)
    for index, radio in enumerate(snap.radios):
        box = pygame.Rect(BODY.left, BODY.top + index * (height + gap), BODY.width, height)
        good = radio.state == "ok"
        color = OK if good else (FAINT if off else WARN if radio.state == "paused" else ERROR)
        panel(screen, box, edge=BLUE if good or off else color)
        pygame.draw.circle(screen, color, (box.left + 20, box.top + 26), 6, width=0 if good else 2)
        label = write(screen, radio.label, (box.left + 38, box.top + 26), 28, TEXT, anchor="midleft")
        state = "off" if off else radio.state
        write(screen, state, (label.right + 16, box.top + 27), 20, color, anchor="midleft")
        if radio.hopping:
            tuning = f"hopping {len(radio.channels)} channels, {radio.hop_rate:g} a second"
        else:
            tuning = f"locked to channel {radio.channel}" if radio.channel else ""
        rate = "" if radio.rate is None else f"{radio.rate:.0f} packets/s, "
        counts = (
            f"{rate}{radio.packets:,} in all, {radio.dropped:,} dropped"
            if radio.uuid
            else "Kismet doesn't have this one"
        )
        first = radio.reason or "  ".join(filter(None, (radio.hardware, tuning)))
        write(screen, fit(first, 18, box.width - 190), (box.left + 38, box.top + 54), 18, DIM, anchor="midleft")
        write(screen, fit(counts, 18, box.width - 190), (box.left + 38, box.top + 76), 18, DIM, anchor="midleft")
        if snap.kismet_up:
            text, verb = ("HOP", "release") if radio.channel and good else ORDERS[radio.state]
            press = pygame.Rect(box.right - 132, box.centery - 24, 120, 48)
            button(screen, press, text, on=not good or verb == "release")
            buttons.append((press, f"do:{verb}:{radio.name}"))
    idle = "CONNECT adds a radio plugged in after Kismet started." if snap.kismet_up else "Kismet isn't running."
    notice(screen, pygame.Rect(BODY.left, BODY.bottom - foot, BODY.width, foot), snap.notice, idle)
    return buttons


def event_rows(
    screen: pygame.Surface, box: pygame.Rect, title: str, note: str, events: tuple[Event, ...], now: float, idle: str
) -> None:
    panel(screen, box, title, note, edge=MAGENTA)
    rows = (box.height - 36) // 25
    if not events:
        write(screen, idle, (box.left + 12, box.top + 48), 18, FAINT, anchor="midleft")
    for index, event in enumerate(events[:rows]):
        middle = box.top + 46 + index * 25
        color = ERROR if event.error or (event.severity or 0) >= MEDIUM else DIM
        write(screen, age(now - event.when), (box.left + 48, middle), 18, FAINT, anchor="midright")
        text = f"{event.title}: {event.text}" if event.title else event.text
        write(screen, fit(text, 18, box.width - 74), (box.left + 62, middle), 18, color, anchor="midleft")


def draw_alerts(screen: pygame.Surface, snap: Snapshot, view: View) -> Buttons:
    """What Kismet makes of the air (its own intrusion rules: floods, spoofed
    networks, known exploits), and its log."""
    upper = pygame.Rect(BODY.left, BODY.top, BODY.width, 166)
    lower = pygame.Rect(BODY.left, upper.bottom + 8, BODY.width, BODY.bottom - upper.bottom - 8)
    count = len(snap.kismet_alerts)
    calm = "None in the last hour." if snap.kismet_up else "Kismet isn't running."
    event_rows(screen, upper, "KISMET'S ALERTS", f"{count} in the last hour", snap.kismet_alerts, snap.now, calm)
    event_rows(screen, lower, "KISMET'S LOG", "", snap.messages, snap.now, "Nothing yet.")
    return []


# GLANCE's words for a device worth a look.
NEARBY = {
    "flock": "FLOCK NEARBY",
    "raven": "RAVEN NEARBY",
    "shotspotter": "SHOTSPOTTER",
    "axon": "AXON NEARBY",
    "follows": "FOLLOWING YOU",
}


def headline(snap: Snapshot) -> tuple[str, str]:
    """The one thing to know now, and its color: an alert, what's broken,
    no fix yet (nothing heard counts without one), or that all is well."""
    if snap.alerts:
        return NEARBY[snap.alerts[0].alert], ERROR
    if wrong := troubles(snap):
        return wrong[0].upper(), ERROR
    if parked(snap):
        return "PARKED", LINE_BRIGHT
    if snap.gps.mode < 2:
        return "NO GPS FIX", WARN
    return "CAPTURING", OK


def switches(snap: Snapshot) -> tuple[tuple[str, bool], ...]:
    """What a drive needs, each simply good or not. Kismet and its radios are
    off when parked at home, and show it."""
    wifi = [radio for radio in snap.radios if radio.label != "Bluetooth"]
    battery = snap.system.battery
    low = battery is not None and battery <= LOW_BATTERY
    return (
        ("GPS", snap.gps.mode >= 2),
        ("KISMET", snap.kismet_up),
        ("WI-FI", snap.kismet_up and all(radio.state == "ok" for radio in wifi)),
        # Unknown isn't stable: under_voltage is None when nothing reports it.
        ("POWER" if battery is None else f"PWR {battery:.0f}%", snap.system.under_voltage is False and not low),
    )


def switch(screen: pygame.Surface, box: pygame.Rect, text: str, good: bool) -> None:
    """Green with its knob on the right, or red with it on the left: told
    apart without the color too."""
    color = OK if good else ERROR
    shine = box.inflate(8, 8)
    pygame.draw.rect(screen, mix(BACKGROUND, color, 0.35), shine, border_radius=11)
    pygame.draw.rect(screen, color, box, border_radius=8)
    knob = pygame.Rect(0, box.top + 6, 30, box.height - 12)
    if good:
        knob.right = box.right - 6
    else:
        knob.left = box.left + 6
    pygame.draw.rect(screen, BRIGHT, knob, border_radius=5)
    middle = (box.left + knob.left) // 2 if good else (knob.right + box.right) // 2
    write(screen, text, (middle, box.centery), 32, BACKGROUND if good else BRIGHT, anchor="center")


def draw_glance(screen: pygame.Surface, snap: Snapshot, view: View) -> Buttons:
    """For a second's look while driving: color, then a few big words. All of
    it is one button, to the detailed pages."""
    text, color = headline(snap)
    if snap.alerts and int(snap.now) % 2:
        color = ERROR_DIM
    band = pygame.Rect(0, 0, WIDTH, 100)
    pygame.draw.rect(screen, color, band)
    for below, share in enumerate((0.6, 0.42, 0.28, 0.17, 0.08)):  # its light on what's under it
        pygame.draw.rect(screen, mix(BACKGROUND, color, share), (0, band.bottom + 2 * below, WIDTH, 2))
    ink = BACKGROUND if color in (OK, WARN, ERROR) else BRIGHT
    clock = clock_text(snap.now)
    left = write(screen, clock, (WIDTH - 16, band.centery), 48, ink, anchor="midright").left
    size = next((size for size in (64, 48, 32) if font(size).size(text)[0] <= left - 40), 32)
    write(screen, fit(text, size, left - 40), (16, band.centery), size, ink, anchor="midleft")

    off = parked(snap)
    counters = (
        ("WI-FI", snap.wifi_total, snap.wifi_minutes, CYAN, 16, 440),
        ("BLUETOOTH", snap.bluetooth_total, snap.bluetooth_minutes, MAGENTA, 500, 284),
    )
    for label, total, minutes, mark, across, width in counters:
        pygame.draw.rect(screen, mark, (across, 122, 10, 32))
        write(screen, label, (across + 22, 138), 32, mark, anchor="midleft", halo=mark)
        value = f"{total:,}"
        size = next((size for size in (160, 128, 96, 64) if font(size).size(value)[0] <= width), 64)
        write(screen, value, (across, 242), size, DIM if off else BRIGHT, anchor="midleft", halo="" if off else mark)
        fresh = sum(minutes[-2:])  # the last one to two minutes: steadier than a minute just begun
        if not off:
            write(screen, f"+{fresh:,} just now", (across, 346), 32, TEXT, anchor="midleft")

    states = switches(snap)
    gap = 8
    width = (WIDTH - 2 * MARGIN - gap * (len(states) - 1)) // len(states)
    for index, (name, good) in enumerate(states):
        switch(screen, pygame.Rect(MARGIN + index * (width + gap), 384, width, 60), name, good)
    write(screen, "tap for details", (WIDTH // 2, 462), 20, FAINT, anchor="center")
    return [(screen.get_rect(), "page:DRIVE")]


DRAW = {
    "GLANCE": draw_glance,
    "DRIVE": draw_drive,
    "NEARBY": draw_nearby,
    "DEVICE": draw_device,
    "CHANNELS": draw_channels,
    "RADIOS": draw_radios,
    "ALERTS": draw_alerts,
    "SKY": draw_sky,
    "SYSTEM": draw_system,
}


def draw(screen: pygame.Surface, snap: Snapshot, view: View, name: str) -> Buttons:
    """One page, and what on it can be tapped."""
    screen.blit(backdrop(), (0, 0))
    buttons = DRAW[view.page](screen, snap, view)
    if view.page == "GLANCE":  # the whole screen, without the bars
        return buttons
    header(screen, snap, name, ACCENTS[view.page])
    buttons += tabs(screen, view.page)
    screen.blit(scanlines(), (0, 0))
    return buttons


def draw_resting(screen: pygame.Surface, snap: Snapshot) -> None:
    """Parked at home and left alone: a dim clock that moves every minute,
    so the panel doesn't hold one picture for days."""
    screen.fill("#000000")
    minute = int(snap.now // 60)
    at = 130 + minute * 97 % (WIDTH - 260), 70 + minute * 61 % (HEIGHT - 140)
    write(screen, clock_text(snap.now), at, 64, DIM, anchor="center")
    write(screen, "parked, tap to wake", (at[0], at[1] + 46), 18, DIM, anchor="center")
