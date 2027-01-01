"""Workspace redesign contracts: session summaries/rename/delete, safe project
browsing, cooperative cancel, and plan-mode creation.

These tests are HTTP-level (TestClient) and filesystem-level; they do not call
a real model or container runtime.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.main as api
from app.session_store import SessionStore
from app.state import TaskStore


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(api, 'session_store', SessionStore(tmp_path / 'sessions.db'))
    monkeypatch.setattr(api, 'store', TaskStore(state_root=tmp_path / 'task_state'))
    monkeypatch.setattr(api, 'plan_store', api.PlanStore(tmp_path / 'plans.db'))
    return TestClient(api.app)


def make_session(client, **extra):
    body = {'title': '工作台会话', 'mode': 'office', **extra}
    response = client.post('/api/sessions', json=body)
    assert response.status_code == 201, response.text
    return response.json()


# session summary / rename / delete
def test_summary_lists_runtime_fields_without_transcript(client):
    record = make_session(client, title='待整理')
    turn = api.session_store.create_turn(record['session_id'], '检查本地项目')
    api.session_store.append_message(turn.turn_id, 'user', '检查本地项目')
    api.session_store.update_turn(turn.turn_id, status='completed')

    response = client.get('/api/sessions?summary=true')
    assert response.status_code == 200
    session = response.json()['sessions'][0]
    assert session['session_id'] == record['session_id']
    assert session['turn_count'] == 1
    assert session['message_count'] == 1
    assert session['last_turn_status'] == 'completed'
    assert session['last_user_message'] == '检查本地项目'
    # The list endpoint must stay lightweight: no transcript payload.
    assert 'messages' not in session


def test_rename_session_persists_and_trims(client):
    record = make_session(client)
    response = client.patch(f"/api/sessions/{record['session_id']}",
                            json={'title': '  修复  空格  问题  '})
    assert response.status_code == 200
    assert response.json()['title'] == '修复 空格 问题'
    listed = client.get('/api/sessions').json()['sessions'][0]
    assert listed['title'] == '修复 空格 问题'


def test_rename_requires_nonempty_title(client):
    record = make_session(client)
    response = client.patch(f"/api/sessions/{record['session_id']}", json={'title': '   '})
    assert response.status_code == 422


@pytest.mark.parametrize('value', ['relative/path', ''])
def test_update_workspace_rejects_non_absolute_paths(client, value):
    record = make_session(client)
    if value:
        response = client.patch(f"/api/sessions/{record['session_id']}",
                                json={'project_root': value})
        assert response.status_code == 422


def test_update_workspace_and_mode(client, tmp_path):
    record = make_session(client)
    response = client.patch(f"/api/sessions/{record['session_id']}",
                            json={'project_root': str(tmp_path), 'mode': 'coding'})
    assert response.status_code == 200
    body = response.json()
    assert body['project_root'] == str(tmp_path)
    assert body['mode'] == 'coding'


def test_delete_session_blocked_by_running_turn(client):
    record = make_session(client)
    turn = api.session_store.create_turn(record['session_id'], '运行中的任务')
    api.session_store.update_turn(turn.turn_id, status='running')
    response = client.delete(f"/api/sessions/{record['session_id']}")
    assert response.status_code == 409
    assert response.json()['detail']['code'] == 'SESSION_BUSY'
    # The session is still there.
    assert client.get(f"/api/sessions/{record['session_id']}").status_code == 200


def test_delete_idle_session(client):
    record = make_session(client)
    response = client.delete(f"/api/sessions/{record['session_id']}")
    assert response.status_code == 200
    assert response.json()['deleted'] is True
    assert client.get(f"/api/sessions/{record['session_id']}").status_code == 404


# workspace file panel
def test_workspace_tree_and_preview_are_read_only(tmp_path):
    project = tmp_path / 'proj'
    (project / 'src').mkdir(parents=True)
    (project / 'src' / 'main.py').write_text('print("hi")\n', encoding='utf-8')
    (project / '.env').write_text('SECRET=1', encoding='utf-8')
    (project / 'secrets.json').write_text('{}', encoding='utf-8')
    client = TestClient(api.app)

    tree = client.get('/api/workspace/tree', params={'directory': str(project)})
    assert tree.status_code == 200
    names = [entry['name'] for entry in tree.json()['entries']]
    assert 'src' in names
    assert '.env' not in names
    assert 'secrets.json' not in names

    preview = client.get('/api/workspace/file', params={'directory': str(project),
                                                        'path': 'src/main.py'})
    assert preview.status_code == 200
    assert preview.json()['content'].replace('\r\n', '\n') == 'print("hi")\n'
    assert (project / 'src' / 'main.py').read_text(encoding='utf-8') == 'print("hi")\n'


def test_workspace_rejects_sensitive_and_traversal_paths(tmp_path):
    project = tmp_path / 'proj'
    project.mkdir()
    (project / '.env').write_text('SECRET=1', encoding='utf-8')
    client = TestClient(api.app)
    for path in ('.env', '../outside.txt', 'src/../../outside.txt'):
        response = client.get('/api/workspace/file', params={'directory': str(project), 'path': path})
        assert response.status_code in {403, 422}, (path, response.status_code, response.text)


def test_workspace_rejects_file_outside_root(tmp_path):
    project = tmp_path / 'proj'
    project.mkdir()
    outside = tmp_path / 'outside.txt'
    outside.write_text('no', encoding='utf-8')
    client = TestClient(api.app)
    response = client.get('/api/workspace/file', params={'directory': str(project), 'path': '..'})
    assert response.status_code in {403, 422}


def test_workspace_tree_rejects_relative_root():
    client = TestClient(api.app)
    response = client.get('/api/workspace/tree', params={'directory': 'relative/path'})
    assert response.status_code == 422


# cancellation
def test_cancel_running_task_sets_flag_without_claiming_cleanup():
    store = TaskStore()
    task = store.create('执行一个较长的任务')
    task.set_status('running')
    result = task.request_cancel()
    assert result is True
    assert task.cancel_requested is True
    # Cancellation is cooperative: status is not flipped to a terminal state
    # until the runner observes it at a safe boundary.
    assert task.status == 'running'
    assert task.public()['cancel_requested'] is True
    assert task.events[-1]['kind'] == 'cancel'


def test_cancel_is_refused_for_finished_task():
    store = TaskStore()
    task = store.create('已经完成的任务')
    task.set_status('completed')
    assert task.request_cancel() is False
    assert task.cancel_requested is False


def test_cancel_endpoint_refuses_completed_task(client, monkeypatch):
    task = api.store.create('已经完成的任务')
    task.set_status('completed')
    response = client.post(f'/api/tasks/{task.task_id}/cancel')
    assert response.status_code == 409


# plan mode creation
def test_plan_draft_uses_requested_mode(client, monkeypatch, tmp_path):
    monkeypatch.setattr(api, 'llm_settings', lambda: ('key', 'model', {}))
    monkeypatch.setattr(api, '_plan_service', lambda *a, **k: _FakePlanService())
    response = client.post('/api/plans', json={
        'goal': '分析项目结构并给出只读建议', 'authorized_directory': str(tmp_path),
        'mode': 'build', 'steps': [{'title': '探索', 'role': 'explore'}]})
    assert response.status_code == 201, response.text
    assert response.json()['plan']['mode'] == 'build'


class _FakePlanService:
    def __init__(self):
        self.calls = []

    def create_draft_plan(self, goal, *, session_id, steps, limits, mode='plan'):
        self.calls.append({'goal': goal, 'mode': mode, 'steps': steps})
        return {'plan': {'plan_id': 'plan-' + 'a' * 32, 'goal': goal, 'mode': mode,
                         'state': 'DRAFT', 'session_id': session_id, 'limits': limits},
                'steps': [], 'runs': [], 'events': [], 'revisions': [],
                'checkpoints': [], 'code_checkpoints': []}


def test_plan_draft_rejects_invalid_mode(client, tmp_path):
    response = client.post('/api/plans', json={
        'goal': '分析项目结构并给出只读建议', 'authorized_directory': str(tmp_path),
        'mode': 'write'})
    assert response.status_code == 422


# plan review
def test_plan_review_requires_pending_integration(client, monkeypatch):
    plan = api.plan_store.create_plan('分析项目', mode='build')
    response = client.get(f"/api/plans/{plan['plan_id']}/review")
    assert response.status_code == 404


def test_plan_review_retrieves_persisted_diff(tmp_path, monkeypatch):
    # Build a real private coding session review, persist it, and point a plan
    # at it. The endpoint must return the diff without touching the original.
    from app.coding import CodingSession

    project = tmp_path / 'project'
    project.mkdir()
    target = project / 'app.py'
    target.write_text('def add(a, b):\n    return a - b\n', encoding='utf-8')
    state_dir = tmp_path / 'state'
    session = CodingSession(project, state_dir)
    session.dispatch('read_file', {'path': 'app.py'})
    read = session.dispatch('read_file', {'path': 'app.py'})
    session.dispatch('edit_file', {'path': 'app.py', 'expected_sha256': read['sha256'],
                                   'old_string': 'return a - b', 'new_string': 'return a + b'})
    review = session.prepare_review()

    plans = api.PlanStore(tmp_path / 'plans.db')
    monkeypatch.setattr(api, 'plan_store', plans)
    plan = plans.create_plan('修复 add', mode='build', limits={'project_root': str(project)})
    plans.set_delivery(plan['plan_id'], 'AWAITING_APPROVAL',
                       integration_state=str(state_dir), review_id=review['review_id'],
                       files=['app.py'], note='awaiting human approval')

    client = TestClient(api.app)
    response = client.get(f"/api/plans/{plan['plan_id']}/review")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body['conflict'] is False
    assert body['diff'] and '+    return a + b' in body['diff']
    assert target.read_text(encoding='utf-8') == 'def add(a, b):\n    return a - b\n'
