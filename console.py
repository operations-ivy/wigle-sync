from __future__ import annotations

import gzip
import os
import threading
import time
from collections.abc import Mapping
from urllib.parse import urlsplit

import brick_observe
import requests
from flask import Flask
from flask import jsonify
from flask import render_template
from flask import request
from flask import Response

import console_metrics
import follows
import radar
import stats

brick_observe.init("wigle-console")
log = brick_observe.get_logger(__name__)
# The scans database's service (scans_api.py), for the Search tab; unset, the tab says it's off.
SCANS_URL = os.environ.get("SCANS_URL", "").rstrip("/")
SCANS_TIMEOUT_S = 30
brick_observe.instrument_requests(
    {
        "wigle.net": "wigle",
        urlsplit(stats.LOKI_URL).hostname: "loki",
        urlsplit(stats.PROMETHEUS_URL).hostname: "prometheus",
    }
    | ({urlsplit(SCANS_URL).hostname: "scans"} if SCANS_URL else {})
)

app = Flask(__name__)
# Build the first status in the background at start-up, so even the first
# visitor after a deploy gets a cached answer instead of waiting on Loki.
threading.Thread(target=stats.collect, daemon=True).start()
brick_observe.flask.instrument(app)

# The drive replay (radar.brick.nozdormu.cloud) and the Almanac panel: each finished upload's KML is fetched
# once, so after the first load a refresh is one cheap transactions call.
RADAR_REFRESH_SECONDS = 1800
_radar = radar.Radar(
    (os.environ.get("WIGLE_API_NAME", ""), os.environ.get("WIGLE_API_TOKEN", "")),
    radar.parse_center(os.environ.get("RADAR_CENTER", "")),
)


def _refresh_radar() -> None:
    while True:
        _radar.refresh_safely()
        time.sleep(RADAR_REFRESH_SECONDS)


threading.Thread(target=_refresh_radar, daemon=True).start()

# The follows-me candidates (#83): the sync's newest list on wigle-sync.follows.
# None without KAFKA_BOOTSTRAP (the panel says "off").
FOLLOWS_REFRESH_SECONDS = 300
KAFKA_BOOTSTRAP = os.environ.get("KAFKA_BOOTSTRAP")
_follows: dict | None = {"error": "loading"} if KAFKA_BOOTSTRAP else None


def _refresh_follows() -> None:
    global _follows
    while True:
        try:
            _follows = follows.latest_candidates(KAFKA_BOOTSTRAP) or {}
        except Exception as e:  # any Kafka or parse failure: the thread must keep going
            log.warning("Follows-me candidates unreadable", error=str(e), exc_info=True)
            _follows = {"error": str(e)}
        time.sleep(FOLLOWS_REFRESH_SECONDS)


if KAFKA_BOOTSTRAP:
    threading.Thread(target=_refresh_follows, daemon=True).start()
console_metrics.register_live(_radar, stats.wigle_cached)


@app.route("/")
def console():
    if request.host.startswith("radar."):
        return render_template("replay.html")
    return render_template("console.html")


@app.route("/radar")
def replay_page():
    return render_template("replay.html")


@app.route("/api/atlas")
def api_atlas():
    page = _radar.page_gz()
    if "gzip" in request.headers.get("Accept-Encoding", ""):
        return Response(
            page, mimetype="application/json", headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding"}
        )
    return Response(gzip.decompress(page), mimetype="application/json", headers={"Vary": "Accept-Encoding"})


@app.route("/api/status")
def api_status():
    return jsonify({**stats.collect(), "follows": _follows})


def _ask_scans(path: str, params: Mapping[str, str] | None = None) -> Response | tuple[Response, int]:
    """wigle-scans' answer, passed on. Only what the Search tab needs has a
    route here: adding drives stays inside the cluster."""
    if not SCANS_URL:
        return jsonify(error="the scans database isn't set up"), 503
    try:
        answer = requests.get(f"{SCANS_URL}{path}", params=params, timeout=SCANS_TIMEOUT_S)
    except requests.RequestException as error:
        log.warning("The scans database didn't answer", error=type(error).__name__)
        return jsonify(error="the scans database isn't answering"), 502
    return Response(answer.content, status=answer.status_code, mimetype="application/json")


@app.get("/api/scans/summary")
def api_scans_summary():
    return _ask_scans("/summary")


@app.get("/api/scans/search")
def api_scans_search():
    return _ask_scans("/search", params=request.args)


@app.get("/api/scans/devices/<int:device_id>")
def api_scans_device(device_id: int):
    return _ask_scans(f"/devices/{device_id}")


@app.route("/health")
def health_check():
    return "OK"


# The readiness probe: not ready until the radar's first load has finished, so
# a new pod doesn't take traffic with an empty radar. A failed load counts as
# finished, so a WiGLE outage doesn't take the whole console down.
@app.route("/ready")
def ready_check():
    if _radar.first_load_done.is_set():
        return "OK"
    return "loading the radar", 503


if __name__ == "__main__":
    app.run(debug=False, host="0.0.0.0")
