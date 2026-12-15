"""pi/ragnarkey/ragnar_key.py: the face for each wardriving status, and the toggle."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pi" / "ragnarkey"))
pytest.importorskip("serial")
import ragnar_key  # noqa: E402

STOPPED = {"enabled": True, "running": False, "starting": False, "error": None, "gps": {"has_fix": False}}


@pytest.mark.parametrize(
    "status, face",
    [
        (None, "E"),
        ({"error": "boom", "http_status": 500}, "E"),
        ({"enabled": False, "running": False}, "R"),
        (STOPPED, "R"),
        (STOPPED | {"starting": True}, "Y"),
        (STOPPED | {"running": True}, "Y"),
        (STOPPED | {"running": True, "gps": {"has_fix": True}}, "G"),
    ],
    ids=["api down", "api error", "disabled", "stopped", "starting", "no fix", "fix"],
)
def test_face_for(status, face):
    assert ragnar_key.face_for(status) == face


WITH_IFACES = {"interfaces": ["wlan2", "wlan1"]}


@pytest.mark.parametrize(
    "status, calls, started_with",
    [
        (STOPPED | {"running": True}, ["/api/wardriving/status", "/api/wardriving/stop"], []),
        (
            STOPPED,
            ["/api/wardriving/status", "/api/wifidef/interfaces", "/api/config", "/api/wardriving/start"],
            [WITH_IFACES],
        ),
        (
            {"enabled": False, "running": False},
            [
                "/api/wardriving/status",
                "/api/wifidef/interfaces",
                "/api/config",
                "/api/config",
                "/api/wardriving/start",
            ],
            [WITH_IFACES],
        ),
    ],
    ids=["running stops", "stopped starts", "disabled enables then starts"],
)
def test_toggle(monkeypatch, status, calls, started_with):
    seen = []
    started = []

    def fake_api(path, body=None, timeout=10.0):
        seen.append(path)
        if path.endswith("/status"):
            return status
        if path == "/api/config" and body is None:
            return {"wardriving_interfaces": ["wlan2", "wlan1"]}
        if path.endswith("/start"):
            started.append(body)
        return {"success": True}

    monkeypatch.setattr(ragnar_key, "api", fake_api)
    ragnar_key.toggle()
    assert seen == calls
    assert started == started_with


@pytest.mark.parametrize(
    "watch, stopped",
    [
        ({"active_monitor": None, "base_iface": None}, False),
        ({"active_monitor": "ragmon0", "base_iface": "wlan1"}, True),
        ({"active_monitor": "ragmon0", "base_iface": "wlan2"}, False),
        (None, False),
    ],
    ids=["no watch", "watch on wlan1", "watch on wlan2 kept", "api down"],
)
def test_start_reclaims_wlan1(monkeypatch, watch, stopped):
    posted = []

    def fake_api(path, body=None, timeout=10.0):
        if path.endswith("/status"):
            return STOPPED
        if path == "/api/wifidef/interfaces":
            return watch
        if path == "/api/wifidef/monitor":
            posted.append(body)
        return {"ok": True}

    monkeypatch.setattr(ragnar_key, "api", fake_api)
    ragnar_key.toggle()
    assert posted == ([{"action": "disable"}] if stopped else [])
