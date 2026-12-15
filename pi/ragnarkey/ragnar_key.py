#!/usr/bin/env python3
"""The Pi end of the Ragnar key (pi/ragnarkey/atom/main.py on an AtomS3R).

Reads "TOGGLE" lines from the Atom's USB serial port and starts or stops
Ragnar's wardriving through its web API; once a second it sends the Atom
the state to show ("S G", "S Y", "S R", "S E", or "S W" while a
start or stop is under way). Reconnects when the Atom
is unplugged and plugged back in, so systemd can leave it running.

Settings come from the environment (the unit's EnvironmentFile):
  RAGNAR_URL       Ragnar's web UI, default http://127.0.0.1:8000
  RAGNAR_KEY_PORT  the Atom's port, default the first Espressif by-id link
  RAGNAR_KEY_RECLAIM  radios a WiFi Defense watch is taken off before a
                   start, comma separated, default wlan1 (the 5 GHz radio)
"""

from __future__ import annotations

import glob
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request

import serial

log = logging.getLogger("ragnar-key")

RAGNAR_URL = os.environ.get("RAGNAR_URL", "http://127.0.0.1:8000").rstrip("/")
PORT_GLOB = "/dev/serial/by-id/*Espressif*"
RECLAIM = {i.strip() for i in os.environ.get("RAGNAR_KEY_RECLAIM", "wlan1").split(",") if i.strip()}
STATUS_EVERY_S = 1.0
FAILS_BEFORE_ERROR = 3  # a busy Pi Zero misses the odd status call


def face_for(status: dict | None) -> str:
    """The Atom's face letter for a /api/wardriving/status answer (None: API down)."""
    if status is None or status.get("http_status"):
        return "E"
    if status.get("running"):
        return "G" if (status.get("gps") or {}).get("has_fix") else "Y"
    if status.get("starting"):
        return "Y"
    return "R"


def api(path: str, body: dict | None = None, timeout: float = 10.0) -> dict | None:
    """GET (body None) or POST JSON to Ragnar; the decoded answer, or None on failure."""
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        RAGNAR_URL + path, data=data, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as err:
        try:
            return json.loads(err.read() or b"{}") | {"http_status": err.code}
        except ValueError:
            return {"error": f"HTTP {err.code}", "http_status": err.code}
    except (OSError, ValueError) as err:
        log.warning("%s: %s", path, err)
        return None


def toggle() -> None:
    """One press: stop wardriving if it's on, else start it. Runs in a thread."""
    try:
        _toggle()
    except Exception:  # a thread's traceback would vanish; log it, the face recovers
        log.exception("button: toggle failed")


def _toggle() -> None:
    status = api("/api/wardriving/status")
    if status and (status.get("running") or status.get("starting")):
        log.info("button: stopping wardriving: %s", api("/api/wardriving/stop", {}))
        return
    reclaim_radio()
    if status is not None and not status.get("enabled"):
        # /start refuses while wardriving is off in Ragnar's config
        log.info("button: enabling wardriving: %s", api("/api/config", {"wardriving_enabled": True}))
    # /start with no list scans on every radio; the web UI sends the configured
    # one (wardriving_interfaces, which sets the 2.4/5 GHz split), so do the same.
    config = api("/api/config") or {}
    body = {"interfaces": ifaces} if (ifaces := config.get("wardriving_interfaces")) else {}
    log.info("button: starting wardriving: %s", api("/api/wardriving/start", body, timeout=30))


def reclaim_radio() -> None:
    """Stop a WiFi Defense watch that holds a radio wardriving needs.

    The watch's monitor vif pins its radio to one channel, and the wardrive
    engine leaves such a radio alone, so a watch left on wlan1 silently costs
    the whole drive its 5 GHz. Stopping it hands the radio straight back.
    """
    watch = api("/api/wifidef/interfaces") or {}
    if watch.get("active_monitor") and watch.get("base_iface") in RECLAIM:
        log.info(
            "button: stopping the WiFi Defense watch on %s: %s",
            watch["base_iface"],
            api("/api/wifidef/monitor", {"action": "disable"}, timeout=30),
        )


def find_port() -> str | None:
    if port := os.environ.get("RAGNAR_KEY_PORT"):
        return port if os.path.exists(port) else None
    return next(iter(sorted(glob.glob(PORT_GLOB))), None)


def open_port(port: str) -> serial.Serial:
    ser = serial.Serial()
    ser.port = port
    ser.baudrate = 115200
    ser.timeout = 0.1
    # Keep DTR and RTS down: on the ESP32-S3's USB serial they drive reset and
    # boot mode, and pyserial raises both by default on open.
    ser.dtr = False
    ser.rts = False
    ser.open()
    return ser


def session(ser: serial.Serial) -> None:
    buf = b""
    next_status = 0.0
    worker: threading.Thread | None = None
    fails = 0
    last_face = "R"
    while True:
        buf += ser.read(64)
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            if line.strip() == b"TOGGLE" and not (worker and worker.is_alive()):
                # start can take many seconds; keep the Atom fed meanwhile
                worker = threading.Thread(target=toggle, name="toggle", daemon=True)
                worker.start()
                next_status = 0.0
        if len(buf) > 256:  # REPL chatter or a boot banner, not ours
            buf = b""
        if time.monotonic() >= next_status:
            if worker is not None and worker.is_alive():
                face = "W"
            elif (status := api("/api/wardriving/status", timeout=5)) is None:
                fails += 1
                face = "E" if fails >= FAILS_BEFORE_ERROR else last_face
            else:
                fails = 0
                face = face_for(status)
            last_face = face
            ser.write(f"S {face}\n".encode())
            next_status = time.monotonic() + STATUS_EVERY_S


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    log.info("Ragnar at %s", RAGNAR_URL)
    waiting = False
    while True:
        port = find_port()
        if port is None:
            if not waiting:
                log.info("waiting for the Atom (%s)", os.environ.get("RAGNAR_KEY_PORT", PORT_GLOB))
                waiting = True
            time.sleep(2)
            continue
        waiting = False
        try:
            with open_port(port) as ser:
                log.info("Atom on %s", port)
                session(ser)
        except (OSError, serial.SerialException) as err:
            log.warning("Atom link lost: %s", err)
            time.sleep(2)


if __name__ == "__main__":
    main()
