# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller onedir spec for TaskBuddy.

Build:  .\\build_desktop.ps1
Output: dist\\TaskBuddy\\TaskBuddy.exe (depends on the other files in that dir)

Explicitly excluded: .env, API keys, SQLite databases, user workspaces,
coding sessions, logs, caches, tests, eval repositories and validation data.
"""
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH).resolve()

datas = [
    (str(ROOT / "app" / "static"), "app/static"),
]
# stdlib sqlite3 ships a DLL that must travel with the bundle.
hiddenimports = [
    "app.desktop_security",
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.loops.asyncio",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan.on",
    "webview.platforms.edgechromium",
    "webview.platforms.winforms",
    "pythonnet",
    "clr_loader",
]
hiddenimports += collect_submodules("app")

excludes = [
    "pytest", "_pytest", "tests", "test_agent", "test_api",
    "tkinter", "matplotlib", "numpy", "pandas", "scipy", "IPython",
]

a = Analysis(
    [str(ROOT / "desktop" / "launcher.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="TaskBuddyConsole",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    icon=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="TaskBuddyConsole",
)

