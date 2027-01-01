"""persistence backup/restore must be consistent, complete and safe."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from app.backup import (BackupError, create_backup, restore_to_scratch,
                        verify_backup)
from app.plans import PlanStore
from app.session_store import SessionStore
from app.state import TaskStore


@pytest.fixture()
def workspace(tmp_path):
    root = tmp_path / 'workspace'
    root.mkdir()
    sessions = SessionStore(root / 'sessions.db')
    plan_store = PlanStore(root / 'plans.db')
    tasks = TaskStore(state_root=root / 'task_state')
    session = sessions.create_session('备份会话', project_root='/tmp/proj')
    turn = sessions.create_turn(session.session_id, '修复一个真实缺陷')
    sessions.append_message(turn.turn_id, 'user', '修复一个真实缺陷')
    sessions.append_message(turn.turn_id, 'assistant', '已定位到 pkg/core.py')
    sessions.update_turn(turn.turn_id, status='completed', task_id='a' * 32)

    plan = plan_store.create_plan('计划备份', session_id=session.session_id)
    step = plan_store.add_step(plan['plan_id'], title='探索', role='explore')
    plan_store.set_plan_state(plan['plan_id'], 'AWAITING_APPROVAL')
    plan_store.set_plan_state(plan['plan_id'], 'ACTIVE')
    plan_store.mark_ready(plan['plan_id'])
    run = plan_store.create_run(plan['plan_id'], role='explore', task='t',
                                step_id=step['step_id'])
    plan_store.claim_step(step['step_id'], run['agent_run_id'])
    plan_store.set_run_state(run['agent_run_id'], 'STARTING')
    plan_store.set_run_state(run['agent_run_id'], 'RUNNING')

    task = tasks.create('办公任务')
    task.set_status('completed')

    coding = root / 'coding_sessions' / task.task_id
    coding.mkdir(parents=True)
    (coding / 'session.json').write_text(json.dumps({'root': '/tmp/proj', 'status': 'editing'}),
                                         encoding='utf-8')
    # A secret that must never be exported.
    (root / '.env').write_text('LLM_API_KEY=supersecret\n', encoding='utf-8')
    return {'root': root, 'session': session, 'plan': plan, 'step': step, 'run': run,
            'task': task}


def test_backup_captures_wal_consistent_state(workspace, tmp_path):
    dest = tmp_path / 'backup'
    manifest = create_backup(workspace['root'], dest)
    assert manifest['json_tasks'] == 1
    assert manifest['coding_sessions'] == [workspace['task'].task_id]
    report = verify_backup(dest)
    assert report['ok'] is True
    for entry in report['sqlite']:
        assert entry['integrity'] == 'ok' and entry['matches_manifest']
    # The live session really was written (WAL content captured, not stale).
    sessions = report['sqlite'][0]
    assert sessions['counts']['messages'] == 2


def test_backup_excludes_secrets(workspace, tmp_path):
    dest = tmp_path / 'backup'
    create_backup(workspace['root'], dest)
    everything = [p for p in dest.rglob('*') if p.is_file()]
    assert not any(p.name == '.env' for p in everything)
    blob = b''.join(p.read_bytes() for p in everything if p.suffix in ('.json', '.db'))
    assert b'supersecret' not in blob


def test_restore_into_scratch_preserves_rows(workspace, tmp_path):
    dest = tmp_path / 'backup'
    create_backup(workspace['root'], dest)
    scratch = tmp_path / 'restore'
    outcome = restore_to_scratch(dest, scratch)
    assert outcome['verified'] is True
    plans = PlanStore(scratch / 'plans.db')
    plan_id = workspace['plan']['plan_id']
    assert plans.get_plan(plan_id)['state'] == 'ACTIVE'
    assert plans.get_run(workspace['run']['agent_run_id'])['state'] == 'RUNNING'
    sessions = SessionStore(scratch / 'sessions.db')
    assert len(sessions.list_sessions()) == 1
    assert len(sessions.list_messages(workspace['session'].session_id)) == 2
    # The restored coding-session directory is present and readable.
    assert (scratch / 'coding_sessions' / workspace['task'].task_id / 'session.json').is_file()


def test_restore_refuses_to_overwrite_live_data(workspace, tmp_path):
    dest = tmp_path / 'backup'
    create_backup(workspace['root'], dest)
    live = tmp_path / 'live'
    live.mkdir()
    (live / 'keep.txt').write_text('do not overwrite', encoding='utf-8')
    with pytest.raises(BackupError) as exc:
        restore_to_scratch(dest, live)
    assert exc.value.code == 'SCRATCH_NOT_EMPTY'
    assert (live / 'keep.txt').read_text(encoding='utf-8') == 'do not overwrite'


def test_corrupt_backup_is_rejected(workspace, tmp_path):
    dest = tmp_path / 'backup'
    create_backup(workspace['root'], dest)
    # Corrupt one table's contents on disk.
    db = dest / 'sqlite' / 'plans.db'
    conn = sqlite3.connect(db)
    conn.execute('DELETE FROM plans')
    conn.commit()
    conn.close()
    report = verify_backup(dest)
    assert report['ok'] is False
    with pytest.raises(BackupError) as exc:
        restore_to_scratch(dest, tmp_path / 'restore')
    assert exc.value.code == 'BACKUP_INVALID'


def test_live_store_not_modified_by_backup(workspace, tmp_path):
    db = workspace['root'] / 'plans.db'
    before = db.read_bytes()
    create_backup(workspace['root'], tmp_path / 'backup')
    # Online backup opens read-only; the live DB bytes stay identical.
    assert db.read_bytes() == before
