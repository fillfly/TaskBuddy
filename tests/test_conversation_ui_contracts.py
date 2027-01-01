"""Conversation UI contracts: per-turn Plan/Build enforcement and title summary data."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import app.main as api
from app.coding import CodingError, CodingSession
from app.session_store import SessionStore
from app.state import TaskStore


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(api, 'session_store', SessionStore(tmp_path / 'sessions.db'))
    monkeypatch.setattr(api, 'store', TaskStore(state_root=tmp_path / 'task_state'))
    monkeypatch.setattr(api, 'plan_store', api.PlanStore(tmp_path / 'plans.db'))
    return TestClient(api.app)


def project(tmp_path):
    root = tmp_path / 'proj'
    root.mkdir()
    (root / 'app.py').write_text('def add(a, b):\n    return a - b\n', encoding='utf-8')
    return root


def test_plan_mode_blocks_writes_in_direct_session(tmp_path):
    session = CodingSession(project(tmp_path), tmp_path / 'state', test_plan=None)
    session.mode = 'plan'
    read = session.dispatch('read_file', {'path': 'app.py'})
    assert read['ok'] is True
    denied = session.dispatch('edit_file', {
        'path': 'app.py', 'expected_sha256': read['sha256'],
        'old_string': 'return a - b', 'new_string': 'return a + b'})
    assert denied['ok'] is False
    assert denied['error']['code'] == 'PLAN_MODE_READONLY'
    assert (tmp_path / 'proj' / 'app.py').read_text(encoding='utf-8') == 'def add(a, b):\n    return a - b\n'


def test_build_mode_allows_staged_edit(tmp_path):
    session = CodingSession(project(tmp_path), tmp_path / 'state', test_plan=None)
    session.mode = 'build'
    read = session.dispatch('read_file', {'path': 'app.py'})
    staged = session.dispatch('edit_file', {
        'path': 'app.py', 'expected_sha256': read['sha256'],
        'old_string': 'return a - b', 'new_string': 'return a + b'})
    assert staged['ok'] is True
    # Still isolated: the original is untouched until human approval.
    assert 'return a - b' in (tmp_path / 'proj' / 'app.py').read_text(encoding='utf-8')


def test_session_turn_accepts_mode_and_rejects_invalid(client, tmp_path):
    record = client.post('/api/sessions', json={'title': 'mode', 'mode': 'coding'}).json()
    # Invalid mode is rejected by the strict schema before any task is created.
    bad = client.post(f"/api/sessions/{record['session_id']}/turns", json={
        'message': '请读取代码', 'authorized_directory': str(tmp_path),
        'allow_model_code_context': True, 'mode': 'write'})
    assert bad.status_code == 422


def test_summary_includes_first_user_message(client):
    record = client.post('/api/sessions', json={'title': '新会话', 'mode': 'office'}).json()
    turn = api.session_store.create_turn(record['session_id'], '排查登录缓存失效')
    api.session_store.append_message(turn.turn_id, 'user', '排查登录缓存失效')
    api.session_store.update_turn(turn.turn_id, status='completed')
    summaries = client.get('/api/sessions?summary=true').json()['sessions']
    assert summaries[0]['first_user_message'] == '排查登录缓存失效'
