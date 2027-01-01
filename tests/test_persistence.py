"""E-stage: persistence and restart-recovery invariants (offline)."""
from __future__ import annotations

import json

import pytest

from app.coding import CodingError, CodingSession
from app.state import TaskRecord, TaskStore


@pytest.fixture()
def project(tmp_path):
    root = tmp_path / 'proj'
    (root / 'pkg').mkdir(parents=True)
    (root / 'pkg' / 'calc.py').write_text('def add(a, b):\n    return a - b\n', encoding='utf-8')
    return root


def _staged_session(project, state):
    session = CodingSession(project, state)
    read = session.dispatch('read_file', {'path': 'pkg/calc.py'})
    session.dispatch('edit_file', {'path': 'pkg/calc.py', 'expected_sha256': read['sha256'],
                                   'old_string': 'return a - b', 'new_string': 'return a + b'})
    return session


def test_store_persists_tasks_and_events(tmp_path, project):
    store = TaskStore(state_root=tmp_path / 'task_state')
    task = store.create('持久化任务')
    task.set_status('running')
    task.add_event('tool', 'read_file ok')
    files = list((tmp_path / 'task_state').glob('*.json'))
    assert len(files) == 1
    payload = json.loads(files[0].read_text(encoding='utf-8'))
    assert payload['status'] == 'running' and payload['events'][-1]['message'] == 'read_file ok'


def test_midflight_task_becomes_recovery_required(tmp_path, project):
    store = TaskStore(state_root=tmp_path / 'task_state')
    task = store.create('中途崩溃任务')
    task.mode = 'office'
    task.set_status('running')
    store.persist(task)
    reopened = TaskStore(state_root=tmp_path / 'task_state')
    summary = reopened.recover(coding_state_root=None)
    assert task.task_id in summary['recovery_required']
    assert reopened.get(task.task_id).status == 'RECOVERY_REQUIRED'


def test_reopen_restores_review_but_never_auto_approves(tmp_path, project):
    state = tmp_path / 'coding'
    session = _staged_session(project, state)
    review = session.prepare_review()
    assert session.status == 'awaiting_approval' and session.approved is False

    # Simulate a restart with a fresh process view.
    reopened = CodingSession.reopen(project, state)
    assert reopened.status == 'awaiting_approval'
    assert reopened.review['review_id'] == review['review_id']
    assert reopened.approved is False
    # Original file is unchanged and a stale review id is refused.
    assert (project / 'pkg' / 'calc.py').read_text(encoding='utf-8').endswith('return a - b\n')
    with pytest.raises(CodingError) as exc:
        reopened.approve_and_apply('f' * 64, approved=True)
    assert exc.value.code == 'STALE_REVIEW'


def test_reopen_detects_external_edit_as_conflict(tmp_path, project):
    state = tmp_path / 'coding'
    session = _staged_session(project, state)
    session.prepare_review()
    (project / 'pkg' / 'calc.py').write_text('def add(a, b):\n    return a * b\n', encoding='utf-8')
    with pytest.raises(CodingError) as exc:
        CodingSession.reopen(project, state)
    assert exc.value.code == 'TEST_VERSION_CONFLICT'


def test_dangling_transaction_requires_recovery(tmp_path, project):
    state = tmp_path / 'coding'
    session = _staged_session(project, state)
    session.prepare_review()
    txn = state / 'transaction-deadbeef'
    txn.mkdir()
    (txn / 'journal.json').write_text(json.dumps({'status': 'applying', 'review_id': 'x'}), encoding='utf-8')
    reopened = CodingSession.reopen(project, state)
    assert reopened.status == 'recovery_required'


def test_delete_refuses_pending_review(tmp_path, project):
    store = TaskStore(state_root=tmp_path / 'task_state')
    task = store.create('待审核删除任务')
    task.mode = 'coding'
    state = tmp_path / 'coding'
    task.coding = _staged_session(project, state)
    task.coding.prepare_review()
    task.persist_hook = store.persist
    task.set_status('awaiting_approval')
    result = store.delete(task.task_id)
    assert result['deleted'] is False and 'awaiting_approval' in result['blockers']


def test_completed_session_reopen_uses_post_write_baseline(tmp_path, project):
    state = tmp_path / 'coding'
    session = _staged_session(project, state)
    review = session.prepare_review()
    session.approve_and_apply(review['review_id'], approved=True)
    assert session.status == 'completed'
    reopened = CodingSession.reopen(project, state)
    assert reopened.status == 'completed'
    assert (project / 'pkg' / 'calc.py').read_text(encoding='utf-8').endswith('return a + b\n')
