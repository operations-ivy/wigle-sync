"""The console app end to end: the real Flask app, with its background
threads, against one stub server playing Prometheus, Loki and WiGLE."""

from __future__ import annotations

import gzip
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from unittest import mock
from urllib.parse import urlsplit

import pytest
import structlog

KML = (
    "<kml><Document><Placemark><name>Corner Cafe</name><description>Network ID: AA:BB:CC:DD:EE:FF"
    "&lt;br/&gt;Time: 2026-10-09T21:15:02.000-04:00&lt;br/&gt;Type: WIFI</description>"
    "<Point><coordinates>-75.0,40.0</coordinates></Point></Placemark></Document></kml>"
)
SYNC_LINE = json.dumps(
    {
        "event": "Sync complete",
        "pi_online": True,
        "files_found": 2,
        "uploaded": 1,
        "archived_empty": 0,
        "archived_kept": 1,
        "failed": 0,
        "deferred": 0,
    }
)


class Upstreams(BaseHTTPRequestHandler):
    def do_GET(self):
        path = urlsplit(self.path).path
        if path.startswith("/api/v2/file/kml/"):
            # Like WiGLE: a KML request that only accepts JSON gets a 406.
            if self.headers.get("Accept") == "application/json":
                return self.reply(406, b"{}")
            return self.reply(200, KML.encode(), "application/vnd.google-earth.kml+xml")
        body = {
            "/api/v1/query": {"status": "success", "data": {"resultType": "vector", "result": []}},
            "/loki/api/v1/query_range": {
                "data": {"result": [{"stream": {}, "values": [[str(time.time_ns()), SYNC_LINE]]}]}
            },
            "/api/v2/stats/user": {"statistics": {"userName": "tester", "rank": 1}},
            "/api/v2/file/transactions": {
                "results": [
                    {"transid": "20261009-00001", "status": "D", "totalGps": 1, "fileName": "Kismet-1.wiglecsv.tar.gz"}
                ]
            },
        }.get(path)
        self.reply(200 if body else 404, json.dumps(body or {}).encode())

    def reply(self, code, body, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def client():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Upstreams)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    env = {
        "WIGLE_API_NAME": "n",
        "WIGLE_API_TOKEN": "t",
        "PROMETHEUS_URL": base,
        "LOKI_URL": base,
        "PI_HOST": "127.0.0.1",
        "PI_PORT": "1",
    }
    with mock.patch.dict(os.environ, env):
        import radar
        import stats

        # stats and radar bind WiGLE's URL at import; point both at the stub
        # before console starts their background threads.
        with (
            mock.patch.object(radar, "WIGLE_API_URL", f"{base}/api/v2"),
            mock.patch.object(stats, "WIGLE_API_URL", f"{base}/api/v2"),
            mock.patch.object(stats, "PROMETHEUS_URL", base),
            mock.patch.object(stats, "LOKI_URL", base),
        ):
            import console

            yield console.app.test_client()
    server.shutdown()


def wait_for(fn, seconds=15):
    end = time.time() + seconds
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.1)
    return False


def test_health_and_readiness(client):
    assert client.get("/health").status_code == 200
    assert wait_for(lambda: client.get("/ready").status_code == 200), "never became ready"


def test_atlas_api_has_the_drive_and_its_wifi_names_but_no_ids(client):
    assert wait_for(lambda: client.get("/api/atlas").get_json()["drives"])
    snap = client.get("/api/atlas").get_json()
    assert [(d["date"], d["contacts"], d["new"]) for d in snap["drives"]] == [("2026-10-09", 1, 1)]
    body = client.get("/api/atlas").get_data(as_text=True)
    assert snap["names"] == ["Corner Cafe"] and snap["points"][0]["s"] == [0]
    assert "AA:BB" not in body


def test_the_replay_is_served_on_its_own_name_with_d3_from_here(client):
    page = client.get("/", headers={"Host": "radar.brick.nozdormu.cloud"}).data
    assert b"DRIVE REPLAY" in page
    assert b"DRIVE REPLAY" in client.get("/radar").data
    assert b"DRIVE REPLAY" not in client.get("/", headers={"Host": "wigle.brick.nozdormu.cloud"}).data
    assert b"//cdn" not in page and b"https://" not in page  # nothing loads from the internet
    assert client.get("/static/d3.v7.9.0.min.js").status_code == 200


def test_the_almanac_is_a_panel_on_the_console(client):
    page = client.get("/", headers={"Host": "wigle.brick.nozdormu.cloud"}).data
    assert b'id="alm-panel"' in page
    assert b"/static/d3.v7.9.0.min.js" in page and b"/static/almanac.js" in page
    assert client.get("/static/almanac.js").status_code == 200


def test_the_console_runs_almanac_after_action_wigle_logs(client):
    page = client.get("/", headers={"Host": "wigle.brick.nozdormu.cloud"}).get_data(as_text=True)
    order = [page.index(f'id="{panel}"') for panel in ("alm-panel", "aa-panel", "q-body", "lg-panel")]
    assert order == sorted(order)


def test_the_run_strip_is_disabled_not_deleted(client):
    page = client.get("/", headers={"Host": "wigle.brick.nozdormu.cloud"}).get_data(as_text=True)
    assert '<section class="panel" id="rl-panel" hidden>' in page
    assert "var RUN_STRIP = false;" in page and "function renderRunLog" in page


def test_atlas_is_sent_gzipped_when_the_browser_takes_it(client):
    assert wait_for(lambda: client.get("/api/atlas").get_json()["drives"])
    zipped = client.get("/api/atlas", headers={"Accept-Encoding": "gzip"})
    assert zipped.headers["Content-Encoding"] == "gzip"
    assert gzip.decompress(zipped.data) == client.get("/api/atlas").data


def test_status_api_reads_loki_and_wigle(client):
    assert wait_for(lambda: (client.get("/api/status").get_json().get("history") or {}).get("runs"))
    status = client.get("/api/status").get_json()
    [run] = status["history"]["runs"]
    assert (run["uploaded"], run["archived_kept"]) == (1, 1)
    assert status["wigle"]["user"] == "tester"


def test_metrics_count_requests_radar_and_wigle_without_names(client):
    assert wait_for(lambda: client.get("/api/atlas").get_json()["drives"])
    client.get("/api/status")
    client.get("/no-such-page")
    assert wait_for(lambda: "wigle_account_rank 1.0" in client.get("/metrics").get_data(as_text=True))
    text = client.get("/metrics").get_data(as_text=True)
    assert 'http_server_requests_total{code="200",method="GET",route="/api/atlas"}' in text
    assert 'http_server_requests_total{code="404",method="GET",route="other"}' in text
    assert 'wigle_console_radar_refreshes_total{result="ok"} 1.0' in text
    assert 'wigle_console_radar_drives{layer="recent"} 1.0' in text
    assert "wigle_console_radar_contacts 1.0" in text
    assert "SecretNet" not in text and "AA:BB" not in text


def test_console_logs_each_request_as_fields(client):
    with structlog.testing.capture_logs() as logs:
        client.get("/api/status")
        client.get("/health")
    requests = [e for e in logs if e["event"] == "request"]
    # /health is a probe: logged at debug, so at the INFO level it never appears.
    assert [(e["path"], e["status"], e["log_level"]) for e in requests] == [
        ("/api/status", 200, "info"),
        ("/health", 200, "debug"),
    ]
    assert requests[0]["method"] == "GET" and requests[0]["duration_ms"] >= 0


def test_follows_me_is_a_panel_and_off_without_kafka(client):
    page = client.get("/", headers={"Host": "wigle.brick.nozdormu.cloud"}).get_data(as_text=True)
    order = [page.index(f'id="{panel}"') for panel in ("aa-panel", "fm-panel", "q-body")]
    assert order == sorted(order)
    assert client.get("/api/status").get_json()["follows"] is None


def test_follows_me_shows_the_syncs_newest_list(client):
    import console

    latest = {"at": 1.0, "candidates": [{"mac": "0C:11:22:33:44:55"}]}
    with mock.patch.object(console, "_follows", latest):
        assert client.get("/api/status").get_json()["follows"] == latest


def test_the_search_is_a_tab_beside_the_status(client):
    page = client.get("/", headers={"Host": "wigle.brick.nozdormu.cloud"}).get_data(as_text=True)
    order = [page.index(part) for part in ('href="#status"', 'href="#search"', 'id="tab-status"', 'id="tab-search"')]
    assert order == sorted(order)
    assert client.get("/static/search.js").status_code == 200


def test_the_search_says_when_its_database_is_off_or_away(client):
    import console

    with mock.patch.object(console, "SCANS_URL", ""):
        assert client.get("/api/scans/search?text=cafe").status_code == 503
    with mock.patch.object(console, "SCANS_URL", "http://127.0.0.1:1"):
        answer = client.get("/api/scans/summary")
    assert answer.status_code == 502 and "isn't answering" in answer.get_json()["error"]


def test_the_console_passes_searches_on_but_never_drives(client):
    import console

    with (
        mock.patch.object(console, "SCANS_URL", "http://scans"),
        mock.patch.object(console.requests, "get") as get,
    ):
        get.return_value = mock.Mock(content=b'{"total": 0}', status_code=200)
        assert client.get("/api/scans/search?text=cafe&type=wifi").get_json() == {"total": 0}
    assert get.call_args.args == ("http://scans/search",)
    assert dict(get.call_args.kwargs["params"]) == {"text": "cafe", "type": "wifi"}
    assert client.put("/api/scans/drives/brick69/A.wiglecsv", data=b"").status_code == 404
