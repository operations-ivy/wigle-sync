#!/usr/bin/env python3
"""Export Ragnar's finished wardrives as .wiglecsv files for wigle-sync.

Ragnar keeps each wardrive as a SQLite session and makes its WiGLE CSV only
when its web API is asked. This writes each finished session, once, to
OUT_DIR as Ragnar-<when it started>.wiglecsv, where wigle-sync collects it over
SFTP like a Kismet log and moves it to OUT_DIR/uploaded once it's sent. The
start comes from the data (drive_name), not the session id: that's the Pi's
clock when the session began, days behind after a boot with no network. The
sessions already written are listed in STATE by id, so an archived one is never
written again, whatever its file is called. The live session (status's session_id) is left for a later
run. Run by ragnar-export.timer.

Each run also keeps Ragnar's own uploads off (keep_uploads_off): its
wardrive auto-upload (WiGLE, WDGWars, Wardrift), ADS-B uploads and Pushover.
Its web UI has no login, so a click or an update could turn one back on;
uploads go through wigle-sync only, which leaves the friendly networks out.

Settings come from the environment (the unit's EnvironmentFile):
  RAGNAR_URL         Ragnar's web UI, default http://127.0.0.1:8000
  RAGNAR_EXPORT_DIR  where the .wiglecsv files go, default /var/log/wardrive
  RAGNAR_EXPORT_STATE  the list of sessions written, default
                     /var/lib/ragnar-export/exported
"""

from __future__ import annotations

import csv
import json
import logging
import os
import re
import sys
import tempfile
import urllib.request
from collections.abc import Iterable
from datetime import datetime
from datetime import timezone
from pathlib import Path

log = logging.getLogger("ragnar-export")

RAGNAR_URL = os.environ.get("RAGNAR_URL", "http://127.0.0.1:8000").rstrip("/")
OUT_DIR = Path(os.environ.get("RAGNAR_EXPORT_DIR", "/var/log/wardrive"))
STATE = Path(os.environ.get("RAGNAR_EXPORT_STATE", "/var/lib/ragnar-export/exported"))
TIMEOUT_S = 120  # a long drive's CSV takes a Pi Zero a while to build
SESSION_ID = re.compile(r"^[A-Za-z0-9_-]+$")  # what Ragnar's export route accepts


def _get(path: str) -> bytes:
    with urllib.request.urlopen(f"{RAGNAR_URL}{path}", timeout=TIMEOUT_S) as resp:
        return resp.read()


def _post(path: str, body: dict) -> None:
    req = urllib.request.Request(
        f"{RAGNAR_URL}{path}", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
        resp.read()


# Ragnar's settings that send data off the box by themselves, with the value
# that keeps each off, by the API that sets it.
UPLOADS_OFF = {
    "/api/wardriving/upload-config": {
        "auto_upload": False,
        "wigle_api_name": "",
        "wigle_api_token": "",
        "wdg_key": "",
        "wardrift_api_key": "",
    },
    "/api/config": {"adsb_wardrift_auto": False, "pushover_enabled": False},
}


def uploads_on(config: dict) -> dict[str, dict]:
    """Of UPLOADS_OFF, the settings `config` (GET /api/config) has on, by API."""
    return {
        api: wrong
        for api, off in UPLOADS_OFF.items()
        if (wrong := {key: value for key, value in off.items() if bool(config.get(key)) != bool(value)})
    }


def keep_uploads_off() -> bool:
    """Turn off any of Ragnar's own uploads that are on. False if one was."""
    found = uploads_on(json.loads(_get("/api/config")))
    for api, wrong in found.items():
        log.error("Ragnar had its own uploads on (%s), turning them off", ", ".join(sorted(wrong)))
        _post(api, UPLOADS_OFF[api])
    if found and uploads_on(json.loads(_get("/api/config"))):
        raise RuntimeError("Ragnar's own uploads are still on after turning them off")
    return not found


def to_export(sessions: Iterable[dict], active: str | None, done: set[str]) -> list[str]:
    """The session ids to write now: not live, not written before, oldest first.

    A session cut off by power loss has no end_time but isn't live either,
    so it counts as finished.
    """
    ids = (s.get("session_id") for s in sessions)
    return sorted(i for i in ids if i and SESSION_ID.match(i) and i != active and i not in done)


def read_state(path: Path) -> set[str]:
    try:
        return {session for line in path.read_text().splitlines() if (session := line.strip())}
    except FileNotFoundError:
        return set()


def started_at(content: bytes) -> datetime | None:
    """The earliest FirstSeen (UTC) in a WiGLE CSV; None when no row has one,
    or the rows can't be read: a name is never worth holding up a drive for."""
    lines = content.decode("utf-8", errors="replace").splitlines()
    try:
        first_seen = [row.get("FirstSeen") or "" for row in csv.DictReader(lines[1:])]  # after WiGLE's pre-header
    except csv.Error:
        return None
    times = []
    for seen in first_seen:
        try:
            times.append(datetime.strptime(seen, "%Y-%m-%d %H:%M:%S"))
        except ValueError:
            continue
    return min(times).replace(tzinfo=timezone.utc) if times else None


def drive_name(session_id: str, content: bytes, out_dir: Path) -> str:
    """Ragnar-<start>.wiglecsv, the start in local time like Ragnar's own ids.
    The session id instead when no row says when, or when that name is taken
    here or in uploaded/, so one drive never replaces another."""
    start = started_at(content)
    name = f"Ragnar-{start.astimezone():%Y%m%d_%H%M%S}.wiglecsv" if start else None
    if name and not any((folder / name).exists() for folder in (out_dir, out_dir / "uploaded")):
        return name
    return f"Ragnar-{session_id}.wiglecsv"


def write_csv(session_id: str, content: bytes, out_dir: Path, tmp_dir: Path) -> Path:
    """Write the CSV whole and then rename it in, so wigle-sync never sees half a file."""
    if not content.startswith(b"WigleWifi"):
        raise ValueError(f"session {session_id}: not a WiGLE CSV ({content[:40]!r})")
    target = out_dir / drive_name(session_id, content, out_dir)
    with tempfile.NamedTemporaryFile(dir=tmp_dir, delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        tmp_path.write_bytes(content)
        tmp_path.chmod(0o644)
        tmp_path.replace(target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)  # the timer retries: leave no orphans behind
        raise
    return target


def run() -> int:
    try:
        status = json.loads(_get("/api/wardriving/status"))
        sessions = json.loads(_get("/api/wardriving/sessions")).get("sessions", [])
    except (OSError, ValueError) as exc:  # URLError is an OSError
        log.warning("Ragnar's API isn't answering, trying next run: %s", exc)
        return 0
    try:
        uploads_were_off = keep_uploads_off()
    except (OSError, ValueError, RuntimeError) as exc:
        log.error("Couldn't check Ragnar's own uploads are off: %s", exc)
        uploads_were_off = False
    STATE.parent.mkdir(parents=True, exist_ok=True)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    done = read_state(STATE)
    failed = 0
    for session_id in to_export(sessions, status.get("session_id"), done):
        try:
            target = write_csv(session_id, _get(f"/api/wardriving/export/{session_id}"), OUT_DIR, STATE.parent)
        except (OSError, ValueError) as exc:  # URLError is an OSError
            log.error("Couldn't export session %s: %s", session_id, exc)
            failed += 1
            continue
        with STATE.open("a") as state:
            state.write(f"{session_id}\n")
        log.info("Exported session %s to %s", session_id, target)
    return 1 if failed or not uploads_were_off else 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    sys.exit(run())
