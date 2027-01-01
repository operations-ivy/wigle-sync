"""The sync's side of the scans database: send wigle-scans (scans_api.py) every
archived drive it doesn't have yet.

It compares lists rather than sending each drive as it's uploaded, so one path
covers a new drive, a Pi's whole history the first time, and whatever was
missed while either end was away. Files go as they are on the Pi: the friendly
networks are left out of uploads, not out of this.
"""

from __future__ import annotations

import tempfile
import time
from pathlib import Path
from urllib.parse import quote

import brick_observe
import requests

from pi_client import PiClient

log = brick_observe.get_logger(__name__)
TIMEOUT_S = 120
# Per Pi and run. A long history is finished over the next runs, so the job
# stays well inside its hour.
BUDGET_S = 900


def index_archived(pi: PiClient, host: str, url: str, budget_s: float = BUDGET_S) -> int:
    """Send the drives archived on this Pi that the database lacks, newest
    first. Returns how many went."""
    drives_url = f"{url.rstrip('/')}/drives/{quote(host, safe='')}"
    response = requests.get(drives_url, timeout=TIMEOUT_S)
    response.raise_for_status()
    have = set(response.json())
    missing = [file for file in reversed(pi.list_archived(".wiglecsv")) if file.name not in have]
    deadline = time.monotonic() + budget_s
    sent = 0
    for remote_file in missing:
        if time.monotonic() > deadline:
            log.info("Out of time, the rest of the drives go next run", host=host, left=len(missing) - sent)
            break
        with tempfile.TemporaryDirectory() as tmp:
            local_path = pi.download(remote_file, Path(tmp))
            with local_path.open("rb") as drive:
                # An empty file object would be sent chunked; bytes of none are fine.
                body = drive if remote_file.size else b""
                sending = requests.put(f"{drives_url}/{quote(remote_file.name, safe='')}", data=body, timeout=TIMEOUT_S)
            sending.raise_for_status()
        sent += 1
    if sent:
        log.info("Drives sent to the scans database", host=host, files=sent)
    return sent
