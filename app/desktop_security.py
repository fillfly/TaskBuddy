"""Desktop instance security and runtime bootstrap.

Browsers cannot set a custom header on a cross-origin request without a CORS
preflight, and this app never grants cross-origin access. So a per-process
random token, required as ``X-TaskBuddy-Instance`` on every ``/api`` request,
is sufficient to stop an arbitrary web page from driving the local backend.

The token is only ever delivered to the WebView that the launcher itself
created (injected at window creation). It is never written to logs, URLs,
databases or responses.
"""
from __future__ import annotations

import secrets
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path


def new_instance_token() -> str:
    return secrets.token_urlsafe(32)


@dataclass(frozen=True)
class DesktopConfig:
    data_dir: Path
    resource_dir: Path
    instance_token: str | None = None


def install_instance_guard(app, token: str | None) -> None:
    """Require the desktop instance token on /api.

    The launcher sets the token as an HttpOnly=False, SameSite=Strict cookie
    scoped to 127.0.0.1 so it survives navigations and cannot be read by a
    cross-site page; the header form is also accepted. Source-mode browser use
    installs no token and keeps its existing loopback/same-origin policy.
    """
    if not token:
        return
    from fastapi import Request
    from fastapi.responses import JSONResponse

    cookie_name = INSTANCE_COOKIE

    @app.middleware("http")
    async def require_instance_token(request: Request, call_next):
        path = request.url.path
        if path.startswith("/api/") and request.method != "OPTIONS":
            supplied = request.headers.get("x-taskbuddy-instance") \
                or request.cookies.get(cookie_name)
            if not supplied or not secrets.compare_digest(supplied, token):
                return JSONResponse(status_code=403,
                                    content={"detail": "桌面实例凭据无效"})
        return await call_next(request)


INSTANCE_COOKIE = "taskbuddy_instance"


def frontend_headers(token: str | None) -> dict:
    """Headers/JS injected into the launcher-created window only."""
    if not token:
        return {}
    return {
        "X-TaskBuddy-Instance": token,
        "X-TaskBuddy-Desktop": "1",
    }


@asynccontextmanager
async def noop_lifespan(app):
    yield
