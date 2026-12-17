from __future__ import annotations

import functools
import json
import os
import re
import threading
import time
from collections.abc import Callable
from datetime import datetime
from datetime import timezone
from typing import Any

import brick_observe
import requests

import console_metrics
import detect
import ledger
from observability import DETECTIONS
from observability import PI_HOST_PREFIX
from sync import pi_is_online
from sync import REPORT_EVENT
from wigle_client import WIGLE_API_URL

log = brick_observe.get_logger(__name__)

PROMETHEUS_URL = os.environ.get(
    "PROMETHEUS_URL", "http://kube-prometheus-stack-prometheus.monitoring.svc.cluster.local:9090"
)
LOKI_URL = os.environ.get("LOKI_URL", "http://loki.monitoring.svc.cluster.local:3100")
NAMESPACE = os.environ.get("SYNC_NAMESPACE", "wigle")
# The ledger the console reads capture times from (ledger.captured_times).
KAFKA_BOOTSTRAP = os.environ.get("KAFKA_BOOTSTRAP")
CRONJOB = os.environ.get("SYNC_CRONJOB", "wigle-sync")
# The sync job's container. Faults come only from it: the console's own hiccups
# (a slow Loki, say) are not worth showing on the console.
SYNC_CONTAINER = os.environ.get("SYNC_CONTAINER", "wigle-sync")
# Loki (and so run history / errors) keeps 4 days.
HISTORY_WINDOW_SECONDS = 4 * 24 * 3600
# After-action reports the console can switch between (one per drive file).
AFTER_ACTION_REPORTS = 6

# WiGLE's API is rate limited per day; the numbers only move when an upload
# finishes processing, so there's no point asking more often than this.
WIGLE_TTL_SECONDS = 600
PI_PROBE_TTL_SECONDS = 30
STATUS_TTL_SECONDS = 15


class _Cache:
    """Thread-safe TTL cache with stale-while-revalidate.

    Past its TTL an entry is still returned at once, while one background thread
    per key refreshes it, so a viewer never waits on a slow upstream (a cold
    status build is ~10s, mostly Loki's 96h queries). Only a key's very first
    request, with nothing cached yet, waits for the value.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[float, Any]] = {}
        self._refreshing: set[str] = set()

    def get(self, key: str, ttl: float, fn: Callable[[], Any]) -> Any:
        with self._lock:
            hit = self._entries.get(key)
            if hit:
                if time.time() - hit[0] >= ttl and key not in self._refreshing:
                    self._refreshing.add(key)
                    threading.Thread(
                        target=self._refresh, args=(key, fn), name=f"cache-refresh-{key}", daemon=True
                    ).start()
                return hit[1]
        value = fn()
        with self._lock:
            self._entries[key] = (time.time(), value)
        return value

    def peek(self, key: str) -> Any:
        """The cached value, however old, or None; never fetches."""
        with self._lock:
            hit = self._entries.get(key)
        return hit[1] if hit else None

    def _refresh(self, key: str, fn: Callable[[], Any]) -> None:
        try:
            value = fn()
        except Exception as e:
            # Keep serving the stale value; the next request past the TTL tries again.
            log.warning("Cache refresh failed", key=key, error=str(e))
        else:
            with self._lock:
                self._entries[key] = (time.time(), value)
        finally:
            with self._lock:
                self._refreshing.discard(key)


_cache = _Cache()


def _section(name: str, fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    # One dead upstream (WiGLE down, Loki restarting) shouldn't blank the whole console.
    try:
        return fn()
    except Exception as e:
        log.warning("Status section failed", section=name, error=str(e))
        console_metrics.SECTION_FAILURES.labels(name).inc()
        return {"error": f"{type(e).__name__}: {e}"}


def _prom(query: str) -> list[dict[str, Any]]:
    resp = requests.get(f"{PROMETHEUS_URL}/api/v1/query", params={"query": query}, timeout=5)
    resp.raise_for_status()
    return resp.json()["data"]["result"]


def _prom_values(query: str) -> dict[str, float]:
    return {r["metric"]["__name__"]: float(r["value"][1]) for r in _prom(query)}


def _loki_lines(query: str, limit: int) -> list[dict[str, Any]]:
    now = time.time()
    resp = requests.get(
        f"{LOKI_URL}/loki/api/v1/query_range",
        params={
            "query": query,
            "limit": limit,
            "start": int((now - HISTORY_WINDOW_SECONDS) * 1e9),
            "end": int(now * 1e9),
            "direction": "backward",
        },
        # Refreshes run in the background (see _Cache), so a slow 96h query costs
        # no one a wait; 5s used to cut it off and blank the panel.
        timeout=20,
    )
    resp.raise_for_status()
    lines = []
    for stream in resp.json()["data"]["result"]:
        for ts, line in stream["values"]:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            entry["_ts"] = int(ts) / 1e9
            lines.append(entry)
    return sorted(lines, key=lambda e: e["_ts"], reverse=True)[:limit]


def schedule() -> dict[str, Any]:
    v = _prom_values(
        f'{{__name__=~"kube_cronjob_(next_schedule_time|status_last_schedule_time|spec_suspend|status_active)",'
        f'namespace="{NAMESPACE}",cronjob="{CRONJOB}"}}'
    )
    failed = _prom(f'sum(increase(kube_job_status_failed{{namespace="{NAMESPACE}"}}[24h]))')
    return {
        "next_run": v.get("kube_cronjob_next_schedule_time"),
        "last_scheduled": v.get("kube_cronjob_status_last_schedule_time"),
        "suspended": bool(v.get("kube_cronjob_spec_suspend")),
        "running": bool(v.get("kube_cronjob_status_active")),
        "failed_jobs_24h": round(float(failed[0]["value"][1])) if failed else 0,
    }


def last_run() -> dict[str, Any]:
    # Labelled series would collapse into one value by name: detections() reads those.
    # Each Pi's own gauges (PI_HOST_PREFIX) are read by pi().
    v = _prom_values(f'{{__name__=~"wigle_sync_.+", __name__!="{DETECTIONS}", __name__!~"{PI_HOST_PREFIX}.+"}}')
    if not v:
        return {"error": "no wigle_sync metrics in Prometheus yet"}
    return {k.removeprefix("wigle_sync_"): val for k, val in v.items()}


def detections() -> dict[str, Any]:
    """Surveillance and tracking devices on the drives the last sync with the
    Pi brought in, by kind (detect.py): counts only."""
    found = {}
    for r in _prom(DETECTIONS):
        kind = r["metric"].get("kind")
        if kind in detect.KINDS:
            k = detect.KINDS[kind]
            found[kind] = {"label": k.label, "confidence": k.confidence, "count": int(float(r["value"][1]))}
    alerting = sum(v["count"] for v in found.values() if v["confidence"] != "low")
    return {"kinds": found, "alerting": alerting}


def pi_hosts() -> tuple[str, ...]:
    """Every wardriving Pi (#88): PI_HOSTS, or PI_HOST alone."""
    hosts = tuple(h.strip() for h in os.environ.get("PI_HOSTS", "").split(",") if h.strip())
    return hosts or (os.environ.get("PI_HOST", ""),)


def _pi_last_seen() -> dict[str, float]:
    """When the sync last found each Pi, by host; empty without Prometheus
    (the probes still answer)."""
    try:
        found = _prom(f"{PI_HOST_PREFIX}last_seen_timestamp_seconds")
    except (requests.RequestException, ValueError, KeyError) as e:
        log.warning("Can't read when each Pi was last seen", error=str(e))
        return {}
    return {r["metric"]["pi"]: float(r["value"][1]) for r in found if "pi" in r["metric"]}


def pi() -> dict[str, Any]:
    """Each Pi home or away right now, and when the sync last found it.
    host and online_now are the first Pi and any Pi, for older pages."""
    port = int(os.environ.get("PI_PORT", "22"))
    seen = _pi_last_seen()
    hosts = [
        {
            "host": host,
            "online_now": _cache.get(
                f"pi:{host}", PI_PROBE_TTL_SECONDS, functools.partial(pi_is_online, host, port, timeout=1.5)
            ),
            "seen": seen.get(host),
        }
        for host in pi_hosts()
    ]
    return {"host": hosts[0]["host"], "online_now": any(h["online_now"] for h in hosts), "hosts": hosts}


def history() -> dict[str, Any]:
    runs = _loki_lines(f'{{namespace="{NAMESPACE}"}} |= "Sync complete"', limit=120)
    keys = (
        "pi_online",
        "files_found",
        "uploaded",
        "archived_empty",
        "archived_stationary",
        "already_uploaded",
        "archived_kept",
        "failed",
        "rejected",
        "deferred",
        "bytes_uploaded",
        "duration_seconds",
    )
    return {"runs": [{"at": r["_ts"], **{k: r.get(k) for k in keys}} for r in runs]}


def errors() -> dict[str, Any]:
    lines = _loki_lines(
        f'{{namespace="{NAMESPACE}",container="{SYNC_CONTAINER}"}} | json | level=~"error|warning"', limit=30
    )
    out = []
    for e in lines:
        exc = (e.get("exception") or "").strip().splitlines()
        out.append(
            {
                "at": e["_ts"],
                "level": e.get("level"),
                "event": e.get("event"),
                "file": e.get("file"),
                "detail": exc[-1] if exc else e.get("error"),
                "trace_id": e.get("trace_id"),
            }
        )
    return {"items": out}


def after_action() -> dict[str, Any]:
    """The newest drives' after-action reports (report.py), newest drive first.
    One per file; Loki keeps 4 days, so a Pi left home longer has none."""
    lines = _loki_lines(f'{{namespace="{NAMESPACE}",container="{SYNC_CONTAINER}"}} |= "{REPORT_EVENT}"', limit=20)
    by_file: dict[str, dict[str, Any]] = {}
    for e in lines:  # newest line first: a re-upload's report replaces the old one
        r = e.get("report")
        if e.get("event") == REPORT_EVENT and isinstance(r, dict) and r.get("file") not in by_file:
            by_file[r["file"]] = {**r, "logged_at": e["_ts"]}
    reports = sorted(by_file.values(), key=lambda r: r.get("start") or 0, reverse=True)
    return {"reports": reports[:AFTER_ACTION_REPORTS]}


_UPLOAD_NAME = re.compile(r"^\d+_(.+?\.(?:kismet|wiglecsv))")
# Before the ledger carried capture times, the console read them from Kismet's
# names (its session's start, in UTC); kept for those older uploads only.
_KISMET_START = re.compile(r"^Kismet-(\d{8}-\d{2}-\d{2}-\d{2})")


def _iso_to_epoch(value: str | None) -> float | None:
    """WiGLE's timestamps ("2026-10-07T22:56:42.000Z") as epoch seconds."""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() if value else None
    except ValueError:
        return None


def _captured_times() -> dict[str, float]:
    """The ledger's capture times by transaction id; none without Kafka. A
    Kafka that can't be read only leaves the Captured column blank."""
    if not KAFKA_BOOTSTRAP:
        return {}
    try:
        return ledger.captured_times(KAFKA_BOOTSTRAP)
    except Exception as error:  # any Kafka failure: WiGLE's panel must still render
        log.warning("Capture times unreadable from the ledger", error=str(error))
        return {}


def _captured_at(name: str | None) -> float | None:
    """When an upload from before the ledger's capture times was captured, from
    a Kismet name; None for any other name."""
    match = _KISMET_START.match(name or "")
    if not match:
        return None
    return datetime.strptime(match.group(1), "%Y%m%d-%H-%M-%S").replace(tzinfo=timezone.utc).timestamp()


def _wigle() -> dict[str, Any]:
    auth = (os.environ["WIGLE_API_NAME"], os.environ["WIGLE_API_TOKEN"])
    headers = {"Accept": "application/json"}
    stats = requests.get(f"{WIGLE_API_URL}/stats/user", auth=auth, headers=headers, timeout=10)
    stats.raise_for_status()
    trans = requests.get(
        f"{WIGLE_API_URL}/file/transactions",
        params={"pagestart": 0, "pageend": 50},
        auth=auth,
        headers=headers,
        timeout=10,
    )
    trans.raise_for_status()

    totals = stats.json()["statistics"]
    captured = _captured_times()
    uploads = []
    for transaction in trans.json().get("results", []):
        match = _UPLOAD_NAME.match(transaction.get("fileName") or "")
        name = match.group(1) if match else transaction.get("fileName")
        uploads.append(
            {
                "transid": transaction["transid"],
                "file": name,
                "size": transaction.get("fileSize"),
                "status": transaction.get("status"),
                "percent_done": transaction.get("percentDone"),
                "new_gps": transaction.get("discoveredGps"),
                "total_gps": transaction.get("totalGps"),
                "queued_at": _iso_to_epoch(transaction.get("firstTime")),
                "captured_at": captured.get(transaction["transid"]) or _captured_at(name),
            }
        )
    return {
        "user": totals.get("userName"),
        "rank": totals.get("rank"),
        "prev_rank": totals.get("prevRank"),
        "month_rank": totals.get("monthRank"),
        "prev_month_rank": totals.get("prevMonthRank"),
        "wifi_gps": totals.get("discoveredWiFiGPS"),
        "wifi": totals.get("discoveredWiFi"),
        "bt": totals.get("discoveredBt"),
        "locations": totals.get("totalWiFiLocations"),
        "month_events": totals.get("eventMonthCount"),
        "uploads": uploads,
        "fetched_at": time.time(),
    }


def wigle() -> dict[str, Any]:
    return _cache.get("wigle", WIGLE_TTL_SECONDS, _wigle)


def wigle_cached() -> dict[str, Any] | None:
    """WiGLE's stats as last fetched, for /metrics; None before the first fetch."""
    return _cache.peek("wigle")


def collect() -> dict[str, Any]:
    def build() -> dict[str, Any]:
        return {
            "generated_at": time.time(),
            "schedule": _section("schedule", schedule),
            "last_run": _section("last_run", last_run),
            "pi": _section("pi", pi),
            "history": _section("history", history),
            "errors": _section("errors", errors),
            "detections": _section("detections", detections),
            "after_action": _section("after_action", after_action),
            "wigle": _section("wigle", wigle),
        }

    return _cache.get("status", STATUS_TTL_SECONDS, build)
