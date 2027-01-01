"""Desktop bootstrap and security contracts (no GUI required).

These tests exercise the pieces that must be correct before the native window
is shown: dynamic loopback binding, readiness, instance-token enforcement,
graceful shutdown, user-data path separation, and resource lookup.
"""
from __future__ import annotations

import importlib
import os
import socket
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


def test_settings_separate_resource_and_data_roots(monkeypatch, tmp_path):
    previous = os.environ["TASKBUDDY_DATA_DIR"]
    monkeypatch.setenv("TASKBUDDY_DATA_DIR", str(tmp_path / "data"))
    import app.settings as settings
    reloaded = importlib.reload(settings)
    try:
        assert reloaded.DATA_ROOT == (tmp_path / "data")
        assert reloaded.WORKSPACE_ROOT == (tmp_path / "data") / "workspace"
        assert reloaded.STATIC_DIR.is_dir()
        assert reloaded.STATIC_DIR != reloaded.WORKSPACE_ROOT
    finally:
        monkeypatch.setenv("TASKBUDDY_DATA_DIR", previous)
        importlib.reload(settings)


def test_instance_guard_rejects_missing_and_bad_tokens(monkeypatch, tmp_path):
    monkeypatch.setattr("app.main.session_store", __import__("app.session_store", fromlist=["SessionStore"]).SessionStore(tmp_path / "s.db"))
    from app.desktop_security import install_instance_guard
    from fastapi import FastAPI

    app = FastAPI()

    @app.get("/api/ping")
    def ping():
        return {"ok": True}

    @app.get("/")
    def root():
        return {"page": True}

    install_instance_guard(app, "secret-token")
    client = TestClient(app)
    assert client.get("/api/ping").status_code == 403
    assert client.get("/api/ping", headers={"X-TaskBuddy-Instance": "wrong"}).status_code == 403
    assert client.get("/api/ping", headers={"X-TaskBuddy-Instance": "secret-token"}).status_code == 200
    assert client.get("/").status_code == 200


def test_instance_guard_accepts_cookie(monkeypatch):
    from app.desktop_security import INSTANCE_COOKIE, install_instance_guard
    from fastapi import FastAPI

    app = FastAPI()

    @app.get("/api/ping")
    def ping():
        return {"ok": True}

    install_instance_guard(app, "secret-token")
    client = TestClient(app)
    client.cookies.set(INSTANCE_COOKIE, "secret-token")
    assert client.get("/api/ping").status_code == 200


def test_instance_guard_absent_in_browser_mode():
    from app.desktop_security import install_instance_guard
    from fastapi import FastAPI

    app = FastAPI()

    @app.get("/api/ping")
    def ping():
        return {"ok": True}

    install_instance_guard(app, None)
    assert TestClient(app).get("/api/ping").status_code == 200


def test_backend_binds_os_assigned_loopback_port_and_stops(tmp_path, monkeypatch):
    from desktop.launcher import BackendServer
    token = "test-token"
    backend = BackendServer(token, tmp_path)
    url = backend.start()
    try:
        assert url.startswith("http://127.0.0.1:")
        port = int(url.rsplit(":", 1)[1])
        assert port > 0
    finally:
        backend.stop()
    # The port must be released (no lingering listener in this process).
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        probe.bind(("127.0.0.1", port))
    finally:
        probe.close()


def test_window_state_round_trip(tmp_path):
    from desktop.launcher import load_window_state, save_window_state

    class FakeWindow:
        def __init__(self):
            self.width, self.height, self.x, self.y = 1600, 900, 10, 20
            self.maximized = False

    data = tmp_path / "data"
    save_window_state(data, FakeWindow())
    state = load_window_state(data)
    assert (state["width"], state["height"]) == (1600, 900)
    assert (state["x"], state["y"]) == (10, 20)


def test_window_state_clamps_corrupt_values(tmp_path):
    from desktop.launcher import load_window_state
    data = tmp_path / "data"; data.mkdir()
    (data / "desktop_window.json").write_text('{"width": 10, "height": 999999, "x": null, "y": null}', encoding="utf-8")
    state = load_window_state(data)
    assert state["width"] >= 900
    assert state["height"] <= 2160


def test_frozen_plugin_runtime_is_blocked(monkeypatch, tmp_path):
    from app.plugins import PluginError, PluginRegistry
    # Simulate the packaged runtime: sys.executable is the app EXE.
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    registry = PluginRegistry(tmp_path / "plugins")
    manifest = registry.list_installed()
    # No plugins installed -> resolve returns None; install one first.
    from app.plugins import TRUSTED_PLUGINS
    name = sorted(TRUSTED_PLUGINS)[0]
    registry.install(TRUSTED_PLUGINS[name])
    record = next(p for p in registry.list_installed())
    registry.enable(record["plugin_id"], approved_permissions=record.get("permissions", []))
    tool = (record.get("tools") or [{}])[0].get("name")
    if not tool:
        pytest.skip("trusted plugin exposes no tool")
    with pytest.raises(PluginError) as exc:
        registry.call_tool(tool, {}, workspace=tmp_path, report_dir=tmp_path)
    # The trusted echo plugin is first-party and exposes echo/echo_secure; in a
    # frozen bundle the host python -I backend must be refused, never silently
    # downgraded to running inside the app process.
    assert exc.value.code in {"DESKTOP_PLUGIN_BLOCKED", "UNSUPPORTED_TOOL",
                              "PLUGIN_TOOL_UNAVAILABLE"}


def test_static_assets_present():
    from app.settings import STATIC_DIR
    for name in ("index.html", "app.css", "app.js", "legacy.html"):
        assert (STATIC_DIR / name).is_file(), name
