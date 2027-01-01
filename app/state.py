"""Task registry with crash-safe, single-user persistence.

IMPORTANT: this is NOT a distributed store. It is a small JSON-per-task
registry that survives a service restart. Recovery never auto-approves, never
re-runs target code and never replays a write transaction: anything that cannot
be proven consistent becomes RECOVERY_REQUIRED and waits for a human.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from uuid import uuid4
from typing import TYPE_CHECKING

from .workspace import PreparedReport, PreparedDocumentReport

if TYPE_CHECKING:
    from .coding import CodingSession


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class TaskRecord:
    task_id: str
    goal: str
    status: str = "queued"
    created_at: str = field(default_factory=utc_now)
    events: list[dict] = field(default_factory=list)
    error: str | None = None
    prepared: PreparedReport | PreparedDocumentReport | None = None
    coding: CodingSession | None = field(default=None, repr=False)
    max_tool_calls: int = 8
    timeout_seconds: float = 180
    mode: str = "office"
    lock: RLock = field(default_factory=RLock, repr=False)
    persist_hook: object = field(default=None, repr=False, compare=False)
    plugin_registry: object = field(default=None, repr=False, compare=False)
    # Actual model identity used by this run, fixed at start (never switches).
    model_identity: dict = field(default_factory=dict)
    # Cooperative cancellation: the runner checks this between model/tool steps.
    cancel_requested: bool = False

    def _persist(self) -> None:
        hook = self.persist_hook
        if hook is not None:
            try:
                hook(self)
            except OSError:
                pass

    def add_event(self, kind: str, message: str, ok: bool = True, details: dict | None = None) -> None:
        with self.lock:
            event = {"kind": kind, "message": message[:220], "ok": ok, "time": utc_now()}
            if details is not None:
                event["details"] = details
            self.events.append(event)
        self._persist()

    def set_status(self, status: str, error: str | None = None) -> None:
        with self.lock:
            self.status = status
            self.error = error
        self._persist()

    def request_cancel(self) -> bool:
        """Ask the runner to stop at the next safe boundary. Never claims cleanup."""
        with self.lock:
            if self.status not in {'queued', 'running', 'applying'}:
                return False
            self.cancel_requested = True
        self.add_event('cancel', '已请求停止任务；当前步骤完成后终止，不宣称已清理')
        return True

    def public_payload(self) -> dict:
        with self.lock:
            return {
                "task_id": self.task_id,
                "goal": self.goal,
                "status": self.status,
                "created_at": self.created_at,
                "error": self.error,
                "mode": self.mode,
                "max_tool_calls": self.max_tool_calls,
                "timeout_seconds": self.timeout_seconds,
                "model_identity": dict(self.model_identity),
                "cancel_requested": self.cancel_requested,
                "events": list(self.events),
            }

    def public(self) -> dict:
        with self.lock:
            return {
                "task_id": self.task_id,
                "goal": self.goal,
                "status": self.status,
                "created_at": self.created_at,
                "events": list(self.events),
                "error": self.error,
                "limits": {"tool_calls": self.max_tool_calls, "timeout_seconds": self.timeout_seconds},
                "mode": "coding" if self.coding else "office",
                "model_identity": dict(self.model_identity),
                "cancel_requested": self.cancel_requested,
                "verification": self.coding.verification.public() if self.coding else None,
                "preview": self.coding.public_preview() if self.coding else (self.prepared.public_preview() if self.prepared else None),
                "downloads": list(self.prepared.artifacts()) if self.status == "completed" and self.prepared else [],
            }


class TaskStore:
    def __init__(self, maximum: int = 40, state_root: Path | None = None):
        self._records: dict[str, TaskRecord] = {}
        self._lock = RLock()
        self._maximum = maximum
        self._state_root = Path(state_root) if state_root is not None else None
        if self._state_root is not None:
            self._state_root.mkdir(parents=True, exist_ok=True)

    # persistence
    def _task_file(self, task_id: str) -> Path | None:
        if self._state_root is None:
            return None
        if not task_id.isalnum() or len(task_id) != 32:
            return None
        return self._state_root / (task_id + '.json')

    def persist(self, record: TaskRecord) -> None:
        path = self._task_file(record.task_id)
        if path is None:
            return
        payload = record.public_payload()
        temp = path.with_name(path.name + '.' + uuid4().hex + '.tmp')
        with temp.open('x', encoding='utf-8', newline='') as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)

    def create(self, goal: str) -> TaskRecord:
        with self._lock:
            if len(self._records) >= self._maximum:
                raise ValueError("当前演示服务已达到任务容量上限，请重启服务以清空内存任务")
            record = TaskRecord(task_id=uuid4().hex, goal=goal)
            record.persist_hook = self.persist
            self._records[record.task_id] = record
            self.persist(record)
            return record

    def get(self, task_id: str) -> TaskRecord | None:
        with self._lock:
            return self._records.get(task_id)

    def all(self) -> list[TaskRecord]:
        with self._lock:
            return list(self._records.values())

    # restart recovery
    def recover(self, *, coding_state_root: Path | None, real_executor_allowed=None) -> dict:
        """Load persisted tasks. Coding sessions are rebuilt read-only; nothing
        is approved, executed or replayed. Returns an audit summary."""
        summary = {'loaded': [], 'recovery_required': [], 'skipped': [], 'coding_reopened': []}
        if self._state_root is None:
            return summary
        for path in sorted(self._state_root.glob('*.json')):
            if path.name.endswith('.tmp'):
                continue
            try:
                payload = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                summary['skipped'].append({'file': path.name, 'reason': 'unreadable'})
                continue
            task_id = payload.get('task_id')
            if not isinstance(task_id, str) or self._task_file(task_id) != path:
                summary['skipped'].append({'file': path.name, 'reason': 'identity mismatch'})
                continue
            if self._records.get(task_id) is not None:
                continue
            record = TaskRecord(task_id=task_id, goal=str(payload.get('goal', '')),
                                status=str(payload.get('status', 'queued')),
                                created_at=str(payload.get('created_at', utc_now())),
                                error=payload.get('error'),
                                max_tool_calls=int(payload.get('max_tool_calls', 8)),
                                timeout_seconds=float(payload.get('timeout_seconds', 180)),
                                mode=str(payload.get('mode', 'office')))
            record.persist_hook = self.persist
            events = payload.get('events')
            if isinstance(events, list):
                record.events = [e for e in events if isinstance(e, dict)][:400]
            # Anything mid-flight on the old process cannot be trusted to finish.
            if record.status in {'queued', 'running', 'applying'}:
                record.status = 'RECOVERY_REQUIRED'
                record.error = '服务重启时任务未完成；不自动恢复执行或审批'
                record.add_event('recovery', '重启恢复到 RECOVERY_REQUIRED；未自动批准/重放/执行', ok=False)
                summary['recovery_required'].append(task_id)
            if record.mode == 'coding' and coding_state_root is not None:
                state_dir = Path(coding_state_root) / task_id
                if not (state_dir / 'session.json').is_file():
                    record.status = 'RECOVERY_REQUIRED'
                    record.add_event('recovery', '缺少会话状态文件，需人工核查', ok=False)
                    summary['recovery_required'].append(task_id)
                else:
                    try:
                        from .coding import CodingSession
                        record.coding = CodingSession.reopen(
                            self._root_from_session(state_dir), state_dir,
                            executor=real_executor_allowed(record) if real_executor_allowed else None)
                        summary['coding_reopened'].append({'task_id': task_id, 'status': record.coding.status})
                        if record.coding.status == 'recovery_required':
                            record.status = 'RECOVERY_REQUIRED'
                            record.add_event('recovery', '存在未完成写回事务，须人工核查备份与哈希', ok=False)
                    except Exception as exc:
                        record.status = 'RECOVERY_REQUIRED'
                        record.set_status('RECOVERY_REQUIRED', f'恢复失败：{type(exc).__name__}')
                        record.add_event('recovery', f'会话恢复失败：{type(exc).__name__}', ok=False)
                        summary['recovery_required'].append(task_id)
            self._records[task_id] = record
            summary['loaded'].append(task_id)
        summary['recovery_required'] = sorted(set(summary['recovery_required']))
        return summary

    @staticmethod
    def _root_from_session(state_dir: Path) -> Path:
        payload = json.loads((state_dir / 'session.json').read_text(encoding='utf-8'))
        return Path(payload['root'])

    # safe deletion
    def delete(self, task_id: str) -> dict:
        """Refuse to delete a task with unresolved transactions or pending review."""
        with self._lock:
            record = self._records.get(task_id)
            if record is None:
                raise KeyError(task_id)
            blockers = []
            if record.status in {'awaiting_approval', 'RECOVERY_REQUIRED', 'applying'}:
                blockers.append(record.status)
            if record.coding is not None:
                audit = record.coding.audit_transactions()
                if audit['requires_recovery']:
                    blockers.append('unresolved_transaction')
            if blockers:
                return {'deleted': False, 'blockers': blockers}
            self._records.pop(task_id, None)
            path = self._task_file(task_id)
            if path is not None and path.is_file():
                path.unlink()
            return {'deleted': True, 'blockers': []}
