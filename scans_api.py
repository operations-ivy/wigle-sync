"""wigle-scans: the one pod that holds the scans database (scandb.py).

Its own service because the console runs as two pods on two nodes, and a
SQLite file belongs to one. Inside the cluster only, with no Ingress: the sync
sends drives here (PUT), and the console passes its Search tab's questions on.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path

import brick_observe
from flask import Flask
from flask import jsonify
from flask import request
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector
from prometheus_client.registry import REGISTRY

from scandb import ScanDB
from scandb import Search

# A drive's .wiglecsv is about 5 MB at most so far (Kismet restarts at 150 MiB of .kismet).
MAX_DRIVE_BYTES = 64 * 1024 * 1024

log = brick_observe.get_logger(__name__)


class ScansCollector(Collector):
    """What the database holds, read at scrape time. Counts only."""

    def __init__(self, scans: ScanDB) -> None:
        self.scans = scans

    def describe(self) -> list[GaugeMetricFamily]:
        return []  # registering must not read the database

    def collect(self) -> Iterator[GaugeMetricFamily]:
        summary = self.scans.summary()
        yield GaugeMetricFamily("wigle_scans_devices", "Devices in the scans database.", value=summary["devices"])
        drives = GaugeMetricFamily("wigle_scans_drives", "Drive files in the scans database.", labels=["pi"])
        for row in summary["pis"]:
            drives.add_metric([row["pi"]], row["drives"])
        yield drives


def create_app(scans: ScanDB) -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = MAX_DRIVE_BYTES

    @app.get("/health")
    def health():
        return "OK"

    @app.get("/summary")
    def summary():
        return jsonify(scans.summary())

    @app.get("/drives/<pi>")
    def drives(pi: str):
        return jsonify(scans.files(pi))

    @app.put("/drives/<pi>/<file>")
    def add_drive(pi: str, file: str):
        with tempfile.NamedTemporaryFile(suffix=".wiglecsv") as received:
            shutil.copyfileobj(request.stream, received)
            received.flush()
            result = scans.add(pi, file, Path(received.name))
        log.info("Drive indexed", pi=pi, file=file, **result)
        return jsonify(result), 201 if result["added"] else 200

    @app.get("/search")
    def search():
        try:
            wanted = Search.from_args(request.args)
        except ValueError as error:
            return jsonify(error=str(error)), 400
        return jsonify(scans.search(wanted))

    @app.get("/devices/<int:device_id>")
    def device(device_id: int):
        found = scans.device(device_id)
        return (jsonify(found), 200) if found else (jsonify(error="no such device"), 404)

    return app


def main() -> None:
    brick_observe.init("wigle-scans")
    scans = ScanDB(Path(os.environ.get("SCANS_DB", "/data/scans.db")))
    REGISTRY.register(ScansCollector(scans))
    app = create_app(scans)
    brick_observe.flask.instrument(app)
    app.run(host="0.0.0.0", port=5000)


if __name__ == "__main__":
    main()
