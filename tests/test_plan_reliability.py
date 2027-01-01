"""long-task reliability behaviours that must not silently degrade."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from app.coding import CodingError, CodingSession
from app.orchestration import AgentOrchestrationService
from app.plans import PlanError, PlanStore
from app.session_store import SessionStore
from app.subagents import Orchestrator, SubagentRunner, SubagentSpec


# 1. subagent crash is contained
def test_subagent_crash_marks_run_failed_and_releases_scope(tmp_path):
    store = PlanStore(tmp_path / 'p.db')
    project = tmp_path / 'proj'; project.mkdir()
    (project / 'a.py').write_text('x = 1\n', encoding='utf-8')
    pid = store.create_plan('g')['plan_id']
    step = store.add_step(pid, title='impl', role='implement', file_scope=['a.py'])
    store.set_plan_state(pid, 'AWAITING_APPROVAL')
    store.set_plan_state(pid, 'ACTIVE')
    store.mark_ready(pid)
    service = AgentOrchestrationService(plan_store=store, client_factory=None, model='m',
                                        project_root=project, coding_state_root=tmp_path / 'sub')

    class Boom:
        chat = type('C', (), {'completions': None})()

        def __init__(self):
            self.chat = type('C', (), {'completions': self})()

        def create(self, **kw):
            raise RuntimeError('model exploded')

        def close(self):
            pass

    runner = SubagentRunner(store, client_factory=lambda _r: Boom(), model='m',
                            dispatch_factory=service._make_dispatcher)
    result = runner.run(pid, SubagentSpec(role='implement', task='edit a',
                                          step_id=step['step_id'], file_scope=['a.py']))
    assert result['ok'] is False and result['state'] == 'FAILED'
    assert store.get_step(step['step_id'])['state'] == 'FAILED'
    # The write claim must not stay ACTIVE after a crash.
    assert store.active_write_scopes(pid) == []


# 2. model timeout is bounded
def test_model_timeout_is_bounded(tmp_path, monkeypatch):
    from app import agent as agent_module
    task = type('T', (), {})()
    task.timeout_seconds = 0.2
    task.max_tool_calls = 4

    class HangingClient:
        chat = None

        def __init__(self):
            self.chat = type('C', (), {'completions': self})()

        def create(self, **kw):
            time.sleep(5)
            raise AssertionError('should be abandoned')

        def close(self):
            pass

    monkeypatch.setattr(agent_module, 'llm_settings', lambda: ('k', 'm', ''))
    with pytest.raises(RuntimeError):
        agent_module._model_response(HangingClient(), {'model': 'm'}, 0.2)


# 3. repeated tool calls are bounded
def test_subagent_tool_call_budget_bounds_duplicates(tmp_path):
    store = PlanStore(tmp_path / 'p.db')
    pid = store.create_plan('g')['plan_id']
    store.set_plan_state(pid, 'AWAITING_APPROVAL')
    store.set_plan_state(pid, 'ACTIVE')

    class Looper:
        def __init__(self):
            self.chat = type('C', (), {'completions': self})()
            self.calls = 0

        def create(self, **kw):
            self.calls += 1
            call = type('T', (), {'id': f'c{self.calls}', 'function': type(
                'F', (), {'name': 'glob_files', 'arguments': '{"pattern":"**/*"}'})()})
            msg = type('M', (), {'content': '', 'tool_calls': [call]})
            return type('R', (), {'choices': [type('C', (), {'message': msg})()]})()

        def close(self):
            pass

    client = Looper()
    runner = SubagentRunner(store, client_factory=lambda _r: client, model='m',
                            dispatch_factory=lambda *a: (lambda n, x: {'ok': True, 'files': []}))
    result = runner.run(pid, SubagentSpec(role='explore', task='loop',
                                          budget={'max_tool_calls': 3}), plan_mode=True)
    # The budget stops the loop; partial findings are returned, not an infinite run.
    assert result['ok'] is True
    assert result['result'].get('budget_exhausted') is True
    assert client.calls <= 4


# 4. plan recovery keeps approval pending across restart
def test_pending_approval_survives_plan_reopen(tmp_path):
    path = tmp_path / 'p.db'
    store = PlanStore(path)
    pid = store.create_plan('g')['plan_id']
    store.add_step(pid, title='a', role='explore')
    store.set_plan_state(pid, 'AWAITING_APPROVAL')
    reopened = PlanStore(path)
    assert reopened.get_plan(pid)['state'] == 'AWAITING_APPROVAL'
    # AWAITING_APPROVAL is not an in-flight execution state and must not be
    # converted by restart recovery.
    reopened.recover_after_restart(pid)
    assert reopened.get_plan(pid)['state'] == 'AWAITING_APPROVAL'


# 5. cancel cleans up scheduling state
def test_cancel_prevents_new_runs(tmp_path):
    store = PlanStore(tmp_path / 'p.db')
    pid = store.create_plan('g')['plan_id']
    store.add_step(pid, title='a', role='explore')
    store.set_plan_state(pid, 'AWAITING_APPROVAL')
    store.set_plan_state(pid, 'ACTIVE')
    service = AgentOrchestrationService(plan_store=store, client_factory=None, model='m')
    service.cancel(pid, actor='operator')
    with pytest.raises(PlanError) as exc:
        service.run_ready_steps(pid)
    assert exc.value.code == 'PLAN_NOT_ACTIVE'


# 6. context trimming keeps the current turn and valid tool pairs
def test_context_trimming_is_bounded_and_valid(tmp_path):
    store = SessionStore(tmp_path / 's.db')
    session = store.create_session('long')
    for i in range(40):
        turn = store.create_turn(session.session_id, f'第{i}轮问题')
        store.append_message(turn.turn_id, 'user', f'第{i}轮问题')
        call_id = f'call-{i}'
        store.append_message(turn.turn_id, 'assistant', '', tool_calls=[
            {'id': call_id, 'type': 'function',
             'function': {'name': 'read_file', 'arguments': '{}'}}])
        store.append_message(turn.turn_id, 'tool', 'x' * 400, tool_call_id=call_id, name='read_file')
        store.update_turn(turn.turn_id, status='completed')
    built = store.build_model_messages(session.session_id, budget_chars=3000,
                                       current_user_message='最新问题')
    assert built['trimmed'] > 0
    assert built['messages'][-1] == {'role': 'user', 'content': '最新问题'}
    # Every tool message has a preceding paired assistant call.
    open_calls = set()
    for msg in built['messages']:
        if msg.get('role') == 'assistant' and msg.get('tool_calls'):
            open_calls = {c['id'] for c in msg['tool_calls']}
        elif msg.get('role') == 'tool':
            assert msg['tool_call_id'] in open_calls


# 7. subagent result summary is bounded
def test_subagent_summary_is_bounded(tmp_path):
    store = PlanStore(tmp_path / 'p.db')
    pid = store.create_plan('g')['plan_id']
    store.set_plan_state(pid, 'AWAITING_APPROVAL')
    store.set_plan_state(pid, 'ACTIVE')

    class Verbose:
        def __init__(self):
            self.chat = type('C', (), {'completions': self})()

        def create(self, **kw):
            payload = json.dumps({'summary': 'S' * 50000, 'findings': ['f' * 500] * 100})
            msg = type('M', (), {'content': payload, 'tool_calls': None})
            return type('R', (), {'choices': [type('C', (), {'message': msg})()]})()

        def close(self):
            pass

    runner = SubagentRunner(store, client_factory=lambda _r: Verbose(), model='m',
                            dispatch_factory=lambda *a: (lambda n, x: {'ok': True}))
    result = runner.run(pid, SubagentSpec(role='explore', task='verbose'), plan_mode=True)
    assert len(result['result']['summary']) <= 4000
    assert len(result['result']['findings']) <= 20
