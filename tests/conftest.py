"""Prevent tests from connecting to external services, while allowing asyncio's loopback sockets.

On Windows, asyncio's event loop creates a local socket pair via 127.0.0.1.
Blocking *all* socket.connect calls breaks FastAPI's TestClient before the
application receives the request. Only numeric loopback addresses are allowed;
external network connections remain blocked during offline tests.
"""
from __future__ import annotations

import ipaddress
import os
import socket
import tempfile

import pytest


def pytest_configure(config):
    # Settings are read during test collection, before fixtures can run.
    data = tempfile.TemporaryDirectory(prefix="taskbuddy-tests-")
    config.add_cleanup(data.cleanup)
    env = pytest.MonkeyPatch()
    config.add_cleanup(env.undo)
    env.setenv("TASKBUDDY_DATA_DIR", data.name)
    env.setenv("PYTHON_DOTENV_DISABLED", "1")
    for name in ("LLM_API_KEY", "OPENCODE_GO_API_KEY", "LLM_MODEL", "LLM_BASE_URL",
                 "TASKBUDDY_INSTANCE_TOKEN", "TASKBUDDY_REAL_EXECUTION"):
        env.delenv(name, raising=False)


def _is_loopback_address(address: object) -> bool:
    if not isinstance(address, tuple) or not address:
        return False
    host = address[0]
    if not isinstance(host, str):
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@pytest.fixture(autouse=True)
def deny_external_network(monkeypatch):
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def guarded_connect(sock, address):
        if _is_loopback_address(address):
            return original_connect(sock, address)
        raise RuntimeError("测试禁止访问外部网络")

    def guarded_connect_ex(sock, address):
        if _is_loopback_address(address):
            return original_connect_ex(sock, address)
        raise RuntimeError("测试禁止访问外部网络")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
