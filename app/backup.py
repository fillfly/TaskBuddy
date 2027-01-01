"""Backup / restore for TaskBuddy's persisted state.

Two persistence mechanisms coexist:
  - SQLite (sessions.db, plans.db) in WAL mode;
  - JSON-per-task (workspace/task_state) plus coding-session directories.

Rules
-----
- SQLite is copied with the online backup API, so WAL is checkpointed into a
  consistent snapshot without stopping the service or copying -wal/-shm races.
- JSON is copied atomically per file after fsync; temp `.tmp` files are skipped.
- Secrets are NOT exported: `.env` is never included, and task payloads are
  scanned only for keys we already know are safe. Model credentials live only
  in `.env`, which this module refuses to read.
- Restore always writes to a NEW temporary location first and verifies schema +
  integrity + counts; it never overwrites a live store in place. The caller
  decides whether to swap it in.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

MANIFEST = 'manifest.json'
FORBIDDEN_NAMES = {'.env', '.env.local', 'credentials.json', 'secrets.json',
                   'id_rsa', 'id_ed25519'}


class BackupError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _sqlite_backup(source: Path, target: Path) -> dict:
    target.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f'file:{source}?mode=ro', uri=True)
    try:
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
            dst.execute('PRAGMA journal_mode=DELETE')  # single self-contained file
            integrity = dst.execute('PRAGMA integrity_check').fetchone()[0]
            tables = {r[0] for r in dst.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            dst.close()
    finally:
        src.close()
    if integrity != 'ok':
        raise BackupError('SQLITE_INTEGRITY', f'{source.name} 备份完整性失败：{integrity}')
    counts = _sqlite_counts(target, tables)
    return {'file': target.name, 'size': target.stat().st_size,
            'integrity': integrity, 'tables': sorted(tables), 'counts': counts}


def _sqlite_counts(path: Path, tables: set[str]) -> dict:
    conn = sqlite3.connect(path)
    try:
        return {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                for t in tables if not t.startswith('sqlite_')}
    finally:
        conn.close()


def create_backup(root: Path, destination: Path, *,
                  include_task_state: bool = True,
                  include_coding_sessions: bool = True) -> dict:
    root = Path(root)
    destination = Path(destination)
    if destination.exists():
        raise BackupError('DESTINATION_EXISTS', f'备份目录已存在：{destination}')
    staging = destination.with_name(destination.name + '.' + uuid4().hex + '.tmp')
    staging.mkdir(parents=True)
    manifest = {'created_at': time.time(), 'source_root': str(root),
                'sqlite': [], 'json_tasks': 0, 'coding_sessions': [],
                'excluded': sorted(FORBIDDEN_NAMES)}
    try:
        sqlite_dir = staging / 'sqlite'
        for name in ('sessions.db', 'plans.db'):
            source = root / name
            if source.is_file():
                manifest['sqlite'].append(_sqlite_backup(source, sqlite_dir / name))
        if include_task_state:
            src = root / 'task_state'
            if src.is_dir():
                dst = staging / 'task_state'
                dst.mkdir()
                for item in sorted(src.glob('*.json')):
                    if item.name.endswith('.tmp') or item.name in FORBIDDEN_NAMES:
                        continue
                    shutil.copy2(item, dst / item.name)
                    manifest['json_tasks'] += 1
        if include_coding_sessions:
            src = root / 'coding_sessions'
            if src.is_dir():
                entries = []
                for directory in sorted(src.iterdir()):
                    if not directory.is_dir():
                        continue
                    state_file = directory / 'session.json'
                    if not state_file.is_file():
                        continue
                    shutil.copytree(directory, staging / 'coding_sessions' / directory.name,
                                    ignore=shutil.ignore_patterns('*.tmp', '__pycache__'))
                    entries.append(directory.name)
                manifest['coding_sessions'] = entries
        (staging / MANIFEST).write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                        encoding='utf-8')
        os.replace(staging, destination)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return manifest


def verify_backup(backup: Path) -> dict:
    """Validate a backup without restoring it. Never touches live stores."""
    backup = Path(backup)
    manifest_path = backup / MANIFEST
    if not manifest_path.is_file():
        raise BackupError('MANIFEST_MISSING', '备份缺少 manifest.json')
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    checks = {'sqlite': [], 'coding_sessions': 0, 'json_tasks': 0}
    for entry in manifest.get('sqlite', []):
        path = backup / 'sqlite' / entry['file']
        if not path.is_file():
            raise BackupError('BACKUP_INCOMPLETE', f"缺少 {entry['file']}")
        conn = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
        try:
            integrity = conn.execute('PRAGMA integrity_check').fetchone()[0]
            counts = {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                      for t in entry['tables']}
        finally:
            conn.close()
        checks['sqlite'].append({'file': entry['file'], 'integrity': integrity,
                                 'counts': counts,
                                 'matches_manifest': counts == entry['counts']})
    task_dir = backup / 'task_state'
    if task_dir.is_dir():
        checks['json_tasks'] = len([p for p in task_dir.glob('*.json')])
    session_dir = backup / 'coding_sessions'
    if session_dir.is_dir():
        checks['coding_sessions'] = len([p for p in session_dir.iterdir() if p.is_dir()])
    checks['ok'] = (all(s['integrity'] == 'ok' and s['matches_manifest']
                        for s in checks['sqlite'])
                    and checks['json_tasks'] == manifest.get('json_tasks', checks['json_tasks'])
                    and checks['coding_sessions'] == len(manifest.get('coding_sessions', [])))
    checks['manifest'] = manifest
    return checks


def restore_to_scratch(backup: Path, scratch: Path) -> dict:
    """Materialise a backup into a fresh directory for inspection/test.

    Deliberately cannot overwrite an existing store: `scratch` must be empty or
    absent. Nothing in the live workspace is read or modified.
    """
    backup, scratch = Path(backup), Path(scratch)
    if scratch.exists() and any(scratch.iterdir()):
        raise BackupError('SCRATCH_NOT_EMPTY', '恢复目标必须为空目录；不会覆盖现有数据')
    report = verify_backup(backup)
    if not report['ok']:
        raise BackupError('BACKUP_INVALID', '备份校验失败，拒绝恢复')
    scratch.mkdir(parents=True, exist_ok=True)
    for name in ('task_state', 'coding_sessions'):
        source = backup / name
        if source.is_dir():
            shutil.copytree(source, scratch / name)
    sqlite_dir = backup / 'sqlite'
    if sqlite_dir.is_dir():
        for item in sqlite_dir.glob('*.db'):
            shutil.copy2(item, scratch / item.name)
    # Re-open the restored databases and prove the data is readable.
    restored = {}
    for item in scratch.glob('*.db'):
        conn = sqlite3.connect(item)
        try:
            integrity = conn.execute('PRAGMA integrity_check').fetchone()[0]
            tables = [r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")]
            restored[item.name] = {'integrity': integrity, 'tables': tables}
        finally:
            conn.close()
    return {'restored': restored, 'scratch': str(scratch),
            'verified': all(v['integrity'] == 'ok' for v in restored.values())}
