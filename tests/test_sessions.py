"""session persistence, context builder and cross-session references (offline)."""
from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.agent import run_agent
from app.session_store import SessionStore, SessionStoreError
from app.state import TaskRecord, TaskStore
from app.workspace import Workspace


@pytest.fixture()
def db(tmp_path):
    return SessionStore(tmp_path / 'sessions.db')


@pytest.fixture()
def ws(tmp_path):
    (tmp_path / 'input').mkdir()
    (tmp_path / 'output').mkdir()
    return Workspace(tmp_path / 'input', tmp_path / 'output')


def add_turn(store, session_id, user_text, messages=()):
    turn = store.create_turn(session_id, user_text)
    store.append_message(turn.turn_id, 'user', user_text)
    for role, content, kw in messages:
        store.append_message(turn.turn_id, role, content, **kw)
    return turn


# 1/2. sessions persist and two turns keep order -----------------------------
def test_new_session_and_message_order(db):
    sess = db.create_session('会话 A', project_root=r'T:\proj')
    add_turn(db, sess.session_id, '第一轮', [('assistant', '回答一', {})])
    add_turn(db, sess.session_id, '第二轮', [('assistant', '回答二', {})])
    rows = db.list_messages(sess.session_id)
    assert [r['content'] for r in rows] == ['第一轮', '回答一', '第二轮', '回答二']
    assert [t.sequence for t in db.list_turns(sess.session_id)] == [1, 2]


# 3. tool_call / tool_result pairing survives rebuild ------------------------
def test_tool_call_and_result_paired(db):
    sess = db.create_session('pv')
    calls = [{'id': 'c1', 'type': 'function', 'function': {'name': 'read_file', 'arguments': '{"path":"a.py"}'}}]
    add_turn(db, sess.session_id, '读文件', [('assistant', '', {'tool_calls': calls}),
                                            ('tool', '{"ok":true}', {'tool_call_id': 'c1', 'name': 'read_file'})])
    built = db.build_model_messages(sess.session_id, current_user_message='继续')['messages']
    assistants = [m for m in built if m['role'] == 'assistant']
    tools = [m for m in built if m['role'] == 'tool']
    assert assistants[0]['tool_calls'][0]['id'] == 'c1'
    assert tools[0]['tool_call_id'] == 'c1'
    assert built[-1] == {'role': 'user', 'content': '继续'}


# 4. incomplete tool calls are never faked as completed ----------------------
def test_incomplete_tool_call_skipped(db):
    sess = db.create_session('inc')
    calls = [{'id': 'c9', 'type': 'function', 'function': {'name': 'x', 'arguments': '{}'}}]
    turn = db.create_turn(sess.session_id, '中断')
    db.append_message(turn.turn_id, 'assistant', '', tool_calls=calls, complete=False)
    db.append_message(turn.turn_id, 'tool', 'orphan-result', tool_call_id='c9')
    built = db.build_model_messages(sess.session_id, current_user_message='')
    assert built['messages'] == []
    assert built['skipped_incomplete'] >= 1


# 5. sessions are isolated ---------------------------------------------------
def test_sessions_isolated(db):
    a = db.create_session('A'); b = db.create_session('B')
    add_turn(db, a.session_id, 'A-only', [('assistant', 'A-answer', {})])
    add_turn(db, b.session_id, 'B-only', [('assistant', 'B-answer', {})])
    a_ctx = db.build_model_messages(a.session_id, current_user_message='')['messages']
    assert all('B-' not in m['content'] for m in a_ctx)


# 6/7. cross-session reference authorization and provenance -----------------
def test_cross_session_reference_requires_authorization(db):
    a = db.create_session('A'); b = db.create_session('B')
    add_turn(db, a.session_id, 'FastAPI 异常定位结果 XQ-42', [('assistant', '根因是依赖注入顺序', {})])
    with pytest.raises(SessionStoreError):
        db.search_referenced_history(b.session_id, a.session_id, 'XQ-42')
    db.grant_reference(a.session_id, b.session_id)
    hits = db.search_referenced_history(b.session_id, a.session_id, 'XQ-42')
    assert hits and hits[0]['source_session_id'] == a.session_id
    assert hits[0]['message_id'] and hits[0]['created_at']
    db.revoke_reference(b.session_id, a.session_id)
    with pytest.raises(SessionStoreError):
        db.search_referenced_history(b.session_id, a.session_id, 'XQ-42')


# 8. context budget trims oldest turns but keeps the current turn -----------
def test_context_budget_trims_whole_turns(db):
    sess = db.create_session('budget')
    for i in range(6):
        add_turn(db, sess.session_id, f'第{i}轮 ' + 'x' * 400, [('assistant', 'ans ' + 'y' * 400, {})])
    built = db.build_model_messages(sess.session_id, current_user_message='当前问题', budget_chars=1200)
    assert built['trimmed'] > 0
    assert built['messages'][-1] == {'role': 'user', 'content': '当前问题'}
    # No dangling tool message may appear without its assistant call.
    roles = [m['role'] for m in built['messages']]
    for i, role in enumerate(roles):
        if role == 'tool':
            assert any(m.get('tool_calls') for m in built['messages'][:i])


# 9. legacy tasks are summary-only, never fabricated ------------------------
def test_legacy_task_is_summary_only(tmp_path):
    state = tmp_path / 'task_state'
    store = TaskStore(state_root=state)
    legacy = {'task_id': 'c' * 32, 'goal': '旧任务', 'status': 'completed',
              'created_at': '2026-01-01T00:00:00+00:00', 'mode': 'office',
              'events': [{'kind': 'review', 'message': '旧摘要', 'ok': True, 'time': 'x'}]}
    (state / f'{"c"*32}.json').write_text(json.dumps(legacy), encoding='utf-8')
    new = TaskStore(state_root=state)
    new.recover(coding_state_root=None)
    rec = new.get('c' * 32)
    assert rec.status == 'completed'
    # There is no message history to rebuild; the session layer never invents it.
    assert not (tmp_path / 'sessions.db').exists()


# 10. SQLite survives interruption / reopen ---------------------------------
def test_sqlite_reopen_preserves_data(db, tmp_path):
    sess = db.create_session('持久化')
    add_turn(db, sess.session_id, 'hello')
    reopened = SessionStore(tmp_path / 'sessions.db')
    assert reopened.get_session(sess.session_id).title == '持久化'
    assert reopened.list_messages(sess.session_id)[0]['content'] == 'hello'


def test_sqlite_atomic_rollback_on_error(db):
    sess = db.create_session('tx')
    with pytest.raises(sqlite3.IntegrityError):
        with db._transaction() as conn:
            conn.execute("INSERT INTO turns(turn_id,session_id,sequence,user_message,created_at,updated_at) "
                         "VALUES('t-x',?,1,'ok',1,1)", (sess.session_id,))
            conn.execute("INSERT INTO turns(turn_id,session_id,sequence,user_message,created_at,updated_at) "
                         "VALUES('t-x',?,2,'dup',1,1)", (sess.session_id,))
    assert db.list_turns(sess.session_id) == []


# 11. JSON TaskStore <-> SessionStore link anomalies are reported ------------
def test_orphan_task_link_detected(db):
    sess = db.create_session('orphan')
    turn = db.create_turn(sess.session_id, 'x')
    db.update_turn(turn.turn_id, task_id='f' * 32)
    result = db.find_orphans(lambda tid: False)
    assert result['consistent'] is False
    assert result['orphans'][0]['reason'] == 'TASK_MISSING'


# 12. history does not grant approval or execution --------------------------
def test_reference_does_not_grant_approval(db):
    a = db.create_session('A'); b = db.create_session('B')
    add_turn(db, a.session_id, '旧审批已完成', [('assistant', 'approved', {})])
    db.grant_reference(a.session_id, b.session_id)
    hits = db.search_referenced_history(b.session_id, a.session_id, '旧审批')
    assert hits
    for hit in hits:
        assert hit['source_session_id'] == a.session_id
        assert {'approved', 'review_id', 'allow_unverified_tests'}.isdisjoint(hit)


# agent integration: real persisted messages become model context
class _FakeCompletions:
    def __init__(self, sink):
        self.sink = sink

    def create(self, **kwargs):
        self.sink.append([dict(m) for m in kwargs['messages']])
        msg = SimpleNamespace(content='', tool_calls=[
            SimpleNamespace(id='tw1', function=SimpleNamespace(name='list_files', arguments='{}'))])
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


class _FakeClient:
    def __init__(self, sink):
        self.chat = SimpleNamespace(completions=_FakeCompletions(sink))
        self.sink = sink

    def close(self):
        pass


def test_agent_persists_turn_and_second_turn_sees_history(db, ws, monkeypatch):
    monkeypatch.setattr('app.agent.llm_settings', lambda: ('k', 'm', ''))
    sess = db.create_session('agent')
    sink = []

    def run_one(text):
        turn = db.create_turn(sess.session_id, text)
        task = TaskRecord(task_id='t' + turn.turn_id[:8], goal=text, max_tool_calls=2, timeout_seconds=5)
        client = _FakeClient(sink)
        monkeypatch.setattr('app.agent.new_llm_client', lambda _sid: client)
        run_agent(task, ws, client=client, model='m',
                  session_context={'store': db, 'session_id': sess.session_id,
                                   'turn_id': turn.turn_id, 'references': []})
        return turn

    run_one('第一轮任务 XQ-42')
    sink.clear()
    run_one('第二轮任务')
    # The second model request must include the first turn's user text.
    assert any('XQ-42' in m.get('content', '') for m in sink[0])
    persisted = db.list_messages(sess.session_id)
    assert [m['role'] for m in persisted].count('user') == 2


def test_restart_rebuild_does_not_auto_execute(db, ws):
    """Reopening a store rebuilds context only; nothing runs or approves."""
    sess = db.create_session('restart')
    add_turn(db, sess.session_id, '历史消息', [('assistant', '历史回复', {})])
    reopened = SessionStore(db.path)
    built = reopened.build_model_messages(sess.session_id, current_user_message='新问题')
    assert built['messages'][-1] == {'role': 'user', 'content': '新问题'}
    assert any('历史消息' in m.get('content', '') for m in built['messages'])
    assert reopened.stats()['messages'] == 2  # nothing added by rebuilding


# API smoke
def test_api_session_crud_and_unauthorized_reference(monkeypatch, tmp_path):
    monkeypatch.setattr('app.main.llm_settings', lambda: ('test-key', 'mock', ''))
    import app.main as api
    monkeypatch.setattr(api, 'session_store', SessionStore(tmp_path / 'api.db'))
    monkeypatch.setattr(api, 'store', TaskStore(state_root=tmp_path / 'task_state'))
    client = TestClient(api.app)
    a = client.post('/api/sessions', json={'title': 'A'}).json()
    b = client.post('/api/sessions', json={'title': 'B'}).json()
    assert client.get('/api/sessions').json()['sessions']
    denied = client.post(f'/api/sessions/{b["session_id"]}/turns',
                         json={'message': '引用 A', 'references': [a['session_id']],
                               'authorized_directory': str(tmp_path), 'allow_model_code_context': True})
    assert denied.status_code == 403
    granted = client.post(f'/api/sessions/{b["session_id"]}/references',
                          json={'source_session': a['session_id'], 'approved': True})
    assert granted.status_code == 200
    detail = client.get(f'/api/sessions/{a["session_id"]}').json()
    assert detail['session']['session_id'] == a['session_id']
