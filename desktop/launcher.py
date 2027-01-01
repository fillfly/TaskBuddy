"""TaskBuddy Windows desktop entry point.

Design:
  * One process. PyWebView owns the main thread and the native window.
  * The FastAPI app runs on a uvicorn Server in a daemon thread bound to
    127.0.0.1 on an OS-assigned port (socket handed to uvicorn, so there is no
    check-then-bind race).
  * A per-process instance token gates /api; it is injected into the
    launcher-created window only and never logged or put in a URL.
  * Data lives in %LOCALAPPDATA%\\TaskBuddy; the bundle is read-only.
  * Closing the window stops only this instance's server.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
import urllib.request
from pathlib import Path

APP_TITLE = "TaskBuddy"
WINDOW_DEFAULTS = {"width": 1440, "height": 900, "x": None, "y": None, "maximized": False}
STARTUP_TIMEOUT_SECONDS = 30.0


def _data_dir() -> Path:
    override = os.getenv("TASKBUDDY_DATA_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    base = os.getenv("LOCALAPPDATA") or os.getenv("APPDATA") or str(Path.home())
    return Path(base) / "TaskBuddy"


def _headless() -> bool:
    return os.getenv("TASKBUDDY_HEADLESS", "").strip() == "1"


def _log_exception(data_dir: Path, context: str) -> None:
    """Persist a traceback next to user data; never contains secrets."""
    try:
        import traceback
        log = data_dir / "desktop-error.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as stream:
            stream.write(f"\n=== {context} ===\n")
            traceback.print_exc(file=stream)
    except Exception:
        pass


def _state_path(data_dir: Path) -> Path:
    return data_dir / "desktop_window.json"


def load_window_state(data_dir: Path) -> dict:
    state = dict(WINDOW_DEFAULTS)
    try:
        raw = json.loads(_state_path(data_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    for key in ("width", "height"):
        if isinstance(raw.get(key), int) and not isinstance(raw.get(key), bool):
            state[key] = raw[key]
    for key in ("x", "y"):
        value = raw.get(key)
        if value is None or (isinstance(value, int) and not isinstance(value, bool)):
            state[key] = value
    if isinstance(raw.get("maximized"), bool):
        state["maximized"] = raw["maximized"]
    # Clamp to a sane usable window so a stale/monitor-removed position cannot
    # open the window off-screen.
    state["width"] = max(900, min(int(state.get("width") or 1440), 3840))
    state["height"] = max(600, min(int(state.get("height") or 900), 2160))
    return state


def save_window_state(data_dir: Path, window) -> None:
    try:
        x = getattr(window, "x", None)
        y = getattr(window, "y", None)
        state = {
            "width": int(window.width), "height": int(window.height),
            "x": int(x) if x is not None else None,
            "y": int(y) if y is not None else None,
            "maximized": bool(getattr(window, "maximized", False)),
        }
        _state_path(data_dir).parent.mkdir(parents=True, exist_ok=True)
        _state_path(data_dir).write_text(json.dumps(state), encoding="utf-8")
    except Exception:
        pass  # window geometry is cosmetic; never fail shutdown over it


class BackendServer:
    """uvicorn in a daemon thread on an OS-assigned loopback port."""

    def __init__(self, token: str, data_dir: Path):
        self.token = token
        self.data_dir = data_dir
        self.server = None
        self.thread = None
        self.port = None
        self.sock = None

    def start(self) -> str:
        # Import after TASKBUDDY_DATA_DIR / TASKBUDDY_INSTANCE_TOKEN are set.
        os.environ["TASKBUDDY_DATA_DIR"] = str(self.data_dir)
        os.environ["TASKBUDDY_INSTANCE_TOKEN"] = self.token
        import uvicorn
        from app.main import app

        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        config = uvicorn.Config(app, host="127.0.0.1", port=self.port,
                                log_level="warning", access_log=False, lifespan="on")
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(
            target=self.server.run, kwargs={"sockets": [self.sock]},
            name="taskbuddy-backend", daemon=True)
        self.thread.start()
        self._wait_ready()
        return f"http://127.0.0.1:{self.port}"

    def _wait_ready(self) -> None:
        deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS
        url = f"http://127.0.0.1:{self.port}/api/health"
        while time.monotonic() < deadline:
            try:
                request = urllib.request.Request(url, headers={
                    "X-TaskBuddy-Instance": self.token})
                with urllib.request.urlopen(request, timeout=2) as response:
                    if response.status == 200:
                        return
            except Exception:
                time.sleep(0.15)
        raise RuntimeError("后端在限定时间内未就绪")

    def stop(self) -> None:
        if self.server is not None:
            self.server.should_exit = True
        if self.thread is not None:
            self.thread.join(timeout=8)
        try:
            if self.sock is not None:
                self.sock.close()
        except OSError:
            pass


def _set_instance_cookie(window, token: str) -> None:
    # A cookie survives load_url (a replaced JS context does not). It is scoped
    # to the loopback origin, SameSite=Strict, and never logged.
    script = (
        "document.cookie = 'taskbuddy_instance=' + encodeURIComponent("
        f"{json.dumps(token)}) + '; Path=/; SameSite=Strict';"
    )
    window.evaluate_js(script)


def _debug_port() -> int | None:
    """Optional WebView2 CDP port, for native-GUI acceptance only."""
    value = os.getenv("TASKBUDDY_WEBVIEW_DEBUG_PORT", "").strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def main() -> int:
    data_dir = _data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    debug_port = _debug_port()
    if debug_port:
        # WebView2 reads this environment variable; it applies only to this
        # instance's browser process and is absent in normal use.
        os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = \
            f"--remote-debugging-port={debug_port}"

    from app.desktop_security import new_instance_token
    import webview

    token = new_instance_token()
    backend = BackendServer(token, data_dir)
    base_url = backend.start()
    geometry = load_window_state(data_dir)
    window_state = {"window": None}

    def on_closed():
        if window_state["window"] is not None:
            save_window_state(data_dir, window_state["window"])
        backend.stop()

    window = webview.create_window(
        APP_TITLE,
        html="<!doctype html><html><body style='background:#0d1017'></body></html>",
        width=geometry["width"], height=geometry["height"],
        x=geometry["x"], y=geometry["y"],
        min_size=(1000, 640),
        background_color="#0d1017",
        text_select=True,
        confirm_close=False,
    )
    window_state["window"] = window
    window.events.closed += on_closed
    if geometry.get("maximized"):
        try:
            window.maximize()
        except Exception:
            pass

    def after_start():
        # Establish the loopback origin, set the instance cookie, then load the
        # app. A JS-context token alone would be discarded by navigation.
        window.load_url(f"{base_url}/")
        time.sleep(0.7)
        _set_instance_cookie(window, token)
        window.load_url(f"{base_url}/")

    try:
        # gui='edgechromium' forces WebView2; pywebview raises if unavailable
        # rather than silently falling back to MSHTML.
        webview.start(after_start, gui="edgechromium", debug=False,
                      private_mode=False, storage_path=str(data_dir / "webview"))
    except Exception as exc:
        _log_exception(data_dir, "desktop start")
        if _headless():
            # CI/automation mode keeps stdout usable and exits non-zero.
            print(f"desktop start failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        else:
            try:
                import ctypes
                ctypes.windll.user32.MessageBoxW(
                    0, f"TaskBuddy 无法启动桌面窗口：\n{type(exc).__name__}: {exc}",
                    "TaskBuddy", 0x10)
            except Exception:
                print(f"desktop start failed: {exc}", file=sys.stderr)
        return 1
    finally:
        backend.stop()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception:
        try:
            _log_exception(_data_dir(), "fatal")
        finally:
            import traceback
            traceback.print_exc()
        raise SystemExit(1)
