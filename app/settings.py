"""Resolve application assets and writable state for web and desktop launches."""
from __future__ import annotations

import os
import sys
from pathlib import Path

from dotenv import load_dotenv


def _resource_root() -> Path:
    if getattr(sys, "frozen", False):
        bundle = getattr(sys, "_MEIPASS", None)
        if bundle:
            return Path(bundle)
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def _data_root(resource: Path) -> Path:
    override = os.getenv("TASKBUDDY_DATA_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    if getattr(sys, "frozen", False):
        base = os.getenv("LOCALAPPDATA") or os.getenv("APPDATA") or str(Path.home())
        return Path(base) / "TaskBuddy"
    return resource


RESOURCE_ROOT = _resource_root()
PROJECT_ROOT = RESOURCE_ROOT  # backwards-compatible alias for code resources
DATA_ROOT = _data_root(RESOURCE_ROOT)
WORKSPACE_ROOT = DATA_ROOT / "workspace"
STATIC_DIR = RESOURCE_ROOT / "app" / "static"

# Provider credentials come from the user data directory in desktop mode, and
# from the project directory during development. The packaged bundle never
# contains .env.
load_dotenv(DATA_ROOT / ".env", override=True)
if DATA_ROOT != RESOURCE_ROOT:
    load_dotenv(RESOURCE_ROOT / ".env", override=False)

INPUT_DIR = WORKSPACE_ROOT / "input"
OUTPUT_DIR = WORKSPACE_ROOT / "output"


def ensure_data_dirs() -> None:
    for path in (WORKSPACE_ROOT, INPUT_DIR, OUTPUT_DIR):
        path.mkdir(parents=True, exist_ok=True)


def llm_settings() -> tuple[str, str, str]:
    return (
        os.getenv("LLM_API_KEY", "").strip(),
        os.getenv("LLM_MODEL", "").strip(),
        os.getenv("LLM_BASE_URL", "").strip(),
    )
