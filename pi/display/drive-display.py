#!/usr/bin/env python3
"""The wardriving dashboard on brick69's 5" HDMI touchscreen (an MPI5008,
800x480), and controls for Kismet's radios: a tap along the bottom for each page.

pygame draws straight to the screen over KMS/DRM: no desktop and no browser,
which a Pi 3B+ that's busy capturing has no memory to spare for. drive_data.py
gathers what's shown, drive_art.py draws it. It redraws when the data or the
page changes and at each second, and sleeps in between.

Parked at home (Kismet stopped) and untouched for REST seconds, it shows a dim
clock; a tap, or Kismet starting, brings the dashboard back.

    drive-display.py --demo <folder>   every page as a PNG, from made-up data"""

from __future__ import annotations

import dataclasses
import os
import socket
import sys
import time
from pathlib import Path

import pygame
from drive_art import draw
from drive_art import draw_resting
from drive_art import PAGES
from drive_art import ROWS
from drive_art import SIZE
from drive_art import View
from drive_data import Channel
from drive_data import Collector
from drive_data import credentials
from drive_data import Detail
from drive_data import Device
from drive_data import Event
from drive_data import Gps
from drive_data import MINUTES
from drive_data import Radio
from drive_data import Satellite
from drive_data import Server
from drive_data import Snapshot
from drive_data import System
from handheld_common import init_logging
from handheld_common import stop_on_sigterm

REST = 600  # seconds untouched, parked at home, before the dim clock
TICK = 50  # ms between looks for a tap


def press(view: View, action: str, count: int) -> View:
    """The view after a tap on a button, with `count` devices in the list."""
    verb, _, value = action.partition(":")
    if verb == "page":
        if (view.page, value) == ("DEVICE", "NEARBY"):  # back to the same rows
            return dataclasses.replace(view, page=value, key="")
        return View(page=value, strongest=view.strongest)
    if verb == "open":
        return dataclasses.replace(view, page="DEVICE", key=value)
    if verb == "do":  # the collector's
        return view
    if verb == "sort":
        return dataclasses.replace(view, strongest=value == "strongest", offset=0)
    last = max(0, (count - 1) // ROWS * ROWS)
    step = ROWS if value == "down" else -ROWS
    return dataclasses.replace(view, offset=min(last, max(0, min(view.offset, last) + step)))


def tapped(event: pygame.event.Event) -> tuple[int, int] | None:
    """Where the screen was tapped, or None for any other event. SDL also
    makes a mouse click of each touch: that one is skipped."""
    if event.type == pygame.FINGERDOWN:
        across, down = (min(1.0, max(0.0, part)) for part in (event.x, event.y))
        return round(across * (SIZE[0] - 1)), round(down * (SIZE[1] - 1))
    if event.type == pygame.MOUSEBUTTONDOWN and not getattr(event, "touch", False):
        return event.pos
    return None


def resting(snap: Snapshot, idle: float) -> bool:
    return bool(snap.system.home) and not snap.kismet_up and idle >= REST


def run(log) -> None:
    stop = stop_on_sigterm()
    login = credentials(Path(os.environ["CREDENTIALS_DIRECTORY"]) / "kismet-httpd")
    pygame.display.init()
    pygame.font.init()
    screen = pygame.display.set_mode(SIZE, pygame.FULLSCREEN)
    pygame.mouse.set_visible(False)
    log.info("started", driver=pygame.display.get_driver(), size=list(screen.get_size()))
    marker = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "hunting"
    collector = Collector(login, log, stop, marker)
    collector.start()
    name = socket.gethostname()
    view, buttons, shown, touched = View(), [], None, time.monotonic()
    while not stop.is_set():
        snap = collector.snapshot()
        for event in pygame.event.get():
            at = tapped(event)
            if at is None:
                continue
            was_resting = resting(snap, time.monotonic() - touched)
            touched = time.monotonic()
            hit = next((action for box, action in buttons if box.collidepoint(at)), None)
            # An open's key has the device's address in it: not for the log.
            log.info("tap", at=list(at), action="open" if hit and hit.startswith("open:") else hit)
            if hit and not was_resting:
                view = press(view, hit, len(snap.devices))
                collector.focus(view.page, view.key)
                if hit.startswith("do:"):
                    _, verb, radio = hit.split(":", 2)
                    collector.command(verb, radio)
        rest = resting(snap, time.monotonic() - touched)
        fresh = (snap.notice, snap.hunting, snap.detail, len(snap.channels), len(snap.messages))
        what = (int(snap.now // 60), rest) if rest else (int(snap.now), view, rest, fresh)
        if what != shown:
            if rest:
                draw_resting(screen, snap)
            else:
                buttons = draw(screen, snap, view, name)
            pygame.display.flip()
            shown = what
        pygame.time.wait(TICK)
    collector.wake.set()
    collector.poller.join(8)  # it lets go of a hunt's radio
    pygame.quit()
    log.info("stopped")


def demo_snapshot(**changes) -> Snapshot:
    """A made-up drive, for the pictures and the tests."""
    now = 1_798_823_640.0
    names = ("Linksys-Example", "CoffeeShop Guest", "example-5G", "[hidden]", "DemoNet", "Sample Router 2")
    securities = ("WPA2", "OPEN", "WPA3", "WPA2", "WPA2", "WEP")
    networks = [
        Device(
            name=names[index % 6],
            phy="wifi",
            first=now - 2 - index * 3,
            signal=-48 - index * 2,
            channel="6" if index % 2 else "149",
            band="2.4" if index % 2 else "5",
            security=securities[index % 6],
        )
        for index in range(20)
    ]
    gadgets = [Device("Example Buds", "bluetooth", now - 9 * index, -60 - index, band="BT") for index in range(1, 8)]
    satellites = tuple(
        Satellite(index * 37 % 360, 12 + index * 23 % 75, 20 + index, index % 4 != 0) for index in range(1, 14)
    )
    low, high = tuple(str(number) for number in range(1, 12)), ("36", "40", "44", "48", "100", "149", "153", "157")
    busy = (9, 2, 1, 0, 1, 14, 0, 1, 2, 0, 11)
    drive = Snapshot(
        now=now,
        kismet_up=True,
        wifi_total=3847,
        bluetooth_total=612,
        devices=(*networks, *gadgets),
        radios=(
            Radio("2.4 GHz", "ok", 143.0, "wlan_mon1", "1", True, "", 5, low, 412_880, 0, "", "example_2g"),
            Radio("5 GHz", "ok", 58.0, "wlan_mon0", "2", True, "", 5, high, 96_114, 0, "", "example_5g"),
            Radio("Bluetooth", "ok", 12.0, "usb_bt", "3", packets=8_031, hardware="linuxhci"),
        ),
        wifi_minutes=tuple(40 + index * 53 % 170 for index in range(MINUTES)),
        bluetooth_minutes=tuple(index * 31 % 27 for index in range(MINUTES)),
        gps=Gps(3, 34.2, 48.0, 212.0, 0.9, 10, 13, satellites),
        system=System(False, 78.0, False, 52.0, 0.61, 512, 18.7, 2, 48_200_000, True, 5025.0),
        server=Server("2026.10.R1-example", 74, now - 4900),
        kismet_alerts=(
            Event(now - 40, "Example: a flood of deauthentication frames", "DEAUTHFLOOD", 10),
            Event(now - 900, "Example: a network changed its channel", "CHANCHANGE", 5),
        ),
        messages=tuple(Event(now - 7 * index, f"Example message {index}", error=index == 3) for index in range(12)),
        channels=(
            *(Channel(number, "2.4", 120 + 90 * count, count) for number, count in enumerate(busy, 1)),
            *(Channel(int(name), "5", 60 * index + 20, index) for index, name in enumerate(high)),
        ),
        detail=Detail(
            networks[1],
            "02:00:00:00:00:01",
            "Example Corp",
            now - 1,
            1_204,
            -82,
            -47,
            history=tuple(-80 + index // 2 if index % 5 else None for index in range(60)),
        ),
    )
    return dataclasses.replace(drive, **changes)


def demo(folder: Path) -> None:
    pygame.font.init()
    folder.mkdir(parents=True, exist_ok=True)
    drive = demo_snapshot()
    alert = dataclasses.replace(drive.devices[3], alert="flock")
    parked = Snapshot(now=drive.now, system=dataclasses.replace(drive.system, home=True))
    broken = (
        Radio("2.4 GHz", name="wlan_mon1"),
        Radio("5 GHz", "error", name="wlan_mon0", uuid="2", reason="Example: the interface went away"),
        drive.radios[2],
    )
    pictures = {page.lower(): (drive, page) for page in PAGES} | {
        "alert": (dataclasses.replace(drive, devices=(alert, *drive.devices)), "DRIVE"),
        "trouble": (dataclasses.replace(drive, radios=broken, gps=Gps()), "DRIVE"),
        "parked": (parked, "DRIVE"),
        "device": (drive, "DEVICE"),
        "hunt": (dataclasses.replace(drive, hunting="wlan_mon1", notice="2.4 GHz radio locked to channel 6"), "DEVICE"),
        "radios-trouble": (dataclasses.replace(drive, radios=broken), "RADIOS"),
    }
    screen = pygame.Surface(SIZE)
    for label, (snap, page) in pictures.items():
        draw(screen, snap, View(page=page), "brick69")
        pygame.image.save(screen, str(folder / f"{label}.png"))
    draw_resting(screen, parked)
    pygame.image.save(screen, str(folder / "resting.png"))


def main() -> None:
    if sys.argv[1:2] == ["--demo"]:
        demo(Path(sys.argv[2]))
        return
    run(init_logging("drive-display"))


if __name__ == "__main__":
    main()
