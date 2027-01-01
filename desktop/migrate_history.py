"""Safe, explicit migration of existing TaskBuddy history into desktop data.

Never deletes or moves the source. Copies databases + coding/plan state into
%LOCALAPPDATA%\TaskBuddy\workspace, refuses to overwrite non-empty targets,
and writes a manifest so the operation is auditable and reversible by hand.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import time
from pathlib import Path

COPY_ITEMS = ("sessions.db", "plans.db", "task_state", "coding_sessions",
              "subagent_sessions", "plugins", "trusted_projects.json",
              "model_catalog.json", "input", "output")


def _db_integrity(path: Path) -> str:
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            return conn.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            conn.close()
    except Exception as exc:
        return f"ERROR: {type(exc).__name__}"


def migrate(source_root: Path, data_root: Path) -> dict:
    source_ws = source_root / "workspace"
    target_ws = data_root / "workspace"
    if not source_ws.is_dir():
        raise SystemExit("source workspace not found")
    if target_ws.exists() and any(target_ws.iterdir()):
        raise SystemExit("target is not empty; refusing to overwrite existing history")
    target_ws.mkdir(parents=True, exist_ok=True)
    copied = []
    for name in COPY_ITEMS:
        src = source_ws / name
        if not src.exists():
            continue
        dst = target_ws / name
        if src.is_dir():
            shutil.copytree(src, dst)
        else:
            shutil.copy2(src, dst)
        copied.append(name)
    integrity = {name: _db_integrity(target_ws / name)
                 for name in ("sessions.db", "plans.db")
                 if (target_ws / name).is_file()}
    manifest = {"source": str(source_ws), "target": str(target_ws),
                "copied": copied, "integrity": integrity,
                "source_unchanged": True, "created_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    (data_root / "desktop-migration.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", required=True)
    parser.add_argument("--data", required=True)
    args = parser.parse_args()
    print(json.dumps(migrate(Path(args.source), Path(args.data)), ensure_ascii=False, indent=2))
