"""multi-agent: plan state, DAG, permissions, concurrency, recovery."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from app.plans import (AGENT_ROLES, PLAN_STATES, ROLE_TOOLS, RUN_STATES,
                       STEP_STATES, PlanError, PlanStore)
from app.subagents import (Orchestrator, SubagentRunner, SubagentSpec, _has_overlap,
                           resolve_tools)


@pytest.fixture()
def store(tmp_path):
    return PlanStore(tmp_path / 'plans.db')


def active_plan(store, steps=None, limits=None):
    plan = store.create_plan('修复登录问题', session_id='s1', limits=limits)
    pid = plan['plan_id']
    for idx, raw in enumerate(steps or [
            {'title': '探索认证模块', 'role': 'explore'},
            {'title': '探索登录接口', 'role': 'explore'}]):
        store.add_step(pid, title=raw['title'], role=raw.get('role', 'explore'),
                       depends_on=raw.get('depends_on', ()))
    store.set_plan_state(pid, 'AWAITING_APPROVAL')
    store.set_plan_state(pid, 'ACTIVE')
    return pid


# 1. persistence / objects
def test_objects_are_distinct(store):
    pid = active_plan(store)
    step = store.list_steps(pid)[0]
    run = store.create_run(pid, role='explore', task='t', step_id=step['step_id'])
    assert pid.startswith('plan-')
    assert step['step_id'].startswith('step-')
    assert run['agent_run_id'].startswith('run-')
    assert len({pid, step['step_id'], run['agent_run_id']}) == 3


def test_plan_and_step_persist_across_reopen(tmp_path):
    path = tmp_path / 'p.db'
    store = PlanStore(path)
    pid = active_plan(store)
    reopened = PlanStore(path)
    assert reopened.get_plan(pid)['state'] == 'ACTIVE'
    assert len(reopened.list_steps(pid)) == 2


# 2. DAG
def test_cycle_rejected(store):
    plan = store.create_plan('x')
    a = store.add_step(plan['plan_id'], title='a')
    b = store.add_step(plan['plan_id'], title='b', depends_on=[a['step_id']])
    store._set_dependencies(a['step_id'], [b['step_id']])
    with pytest.raises(PlanError) as exc:
        store.validate_dag(plan['plan_id'])
    assert exc.value.code == 'CYCLIC_DEPENDENCY'


def test_unknown_dependency_rejected(store):
    plan = store.create_plan('x')
    with pytest.raises(PlanError) as exc:
        store.add_step(plan['plan_id'], title='a', depends_on=['step-missing'])
    assert exc.value.code == 'UNKNOWN_DEPENDENCY'


def test_dependency_gates_readiness(store):
    plan = store.create_plan('x')
    a = store.add_step(plan['plan_id'], title='a')
    b = store.add_step(plan['plan_id'], title='b', depends_on=[a['step_id']])
    store.set_plan_state(plan['plan_id'], 'AWAITING_APPROVAL')
    store.set_plan_state(plan['plan_id'], 'ACTIVE')
    ready = store.mark_ready(plan['plan_id'])
    assert ready == [a['step_id']]
    store.claim_step(a['step_id'], 'run-1')
    store.finish_step(a['step_id'], 'COMPLETED')
    assert store.mark_ready(plan['plan_id']) == [b['step_id']]


# 3. state machine
@pytest.mark.parametrize('sequence', [
    ('DRAFT', 'ACTIVE'),
    ('COMPLETED', 'ACTIVE'),
])
def test_illegal_plan_transitions(store, sequence):
    pid = store.create_plan('x')['plan_id']
    if sequence[0] == 'COMPLETED':
        store.set_plan_state(pid, 'AWAITING_APPROVAL')
        store.set_plan_state(pid, 'ACTIVE')
        store.set_plan_state(pid, 'COMPLETED')
    with pytest.raises(PlanError) as exc:
        store.set_plan_state(pid, sequence[1])
    assert exc.value.code == 'INVALID_TRANSITION'


def test_illegal_step_transition(store):
    pid = active_plan(store)
    step = store.list_steps(pid)[0]
    with pytest.raises(PlanError) as exc:
        store.finish_step(step['step_id'], 'COMPLETED')  # PENDING -> COMPLETED
    assert exc.value.code == 'INVALID_TRANSITION'


def test_state_vocabularies_are_fixed():
    assert 'RUNNING' in STEP_STATES and 'INTERRUPTED' in RUN_STATES
    assert 'AWAITING_APPROVAL' in PLAN_STATES
    assert set(AGENT_ROLES) == {'explore', 'research', 'implement', 'test', 'review'}


# 4. atomic claim / no duplicate
def test_atomic_claim_exactly_once(store):
    pid = active_plan(store)
    step = store.mark_ready(pid)[0]
    results = []
    lock = threading.Lock()

    def attempt(run_id):
        ok = store.claim_step(step, run_id)
        with lock:
            results.append(ok)

    threads = [threading.Thread(target=attempt, args=(f'run-{i}',)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 1


def test_revision_conflict_blocks_overwrite(store):
    pid = store.create_plan('x')['plan_id']
    store.revise_plan(pid, 'first', expected_revision=1)
    with pytest.raises(PlanError) as exc:
        store.revise_plan(pid, 'stale', expected_revision=1)
    assert exc.value.code == 'REVISION_CONFLICT'


# 5. permissions
def test_plan_mode_strips_write_tools():
    tools = resolve_tools('implement', [], plan_mode=True)
    assert not ({'edit_file', 'write_file', 'preview_diff'} & set(tools))


def test_readonly_roles_cannot_get_write_tools():
    for role in ('explore', 'research', 'test', 'review'):
        with pytest.raises(PlanError) as exc:
            resolve_tools(role, ['edit_file'], plan_mode=False)
        assert exc.value.code == 'TOOL_NOT_PERMITTED'


def test_role_cannot_escalate_to_test_or_delegate():
    for role in AGENT_ROLES:
        with pytest.raises(PlanError):
            resolve_tools(role, ['run_tests'], plan_mode=False)
        with pytest.raises(PlanError):
            resolve_tools(role, ['delegate_subtask'], plan_mode=False)


def test_role_tool_intersection_is_subset():
    for role, allowed in ROLE_TOOLS.items():
        assert set(resolve_tools(role, [], plan_mode=False)) <= allowed


def test_plan_mode_dispatch_rejects_implement(tmp_path):
    from app.coding import CodingError, CodingSession
    project = tmp_path / 'proj'; project.mkdir()
    (project / 'a.py').write_text('x=1\n')
    session = CodingSession(project, tmp_path / 'state')
    store = PlanStore(tmp_path / 'p.db')
    pid = store.create_plan('x')['plan_id']
    session.store = store
    session.plan_id = pid
    session.mode = 'plan'
    from app.orchestration import AgentOrchestrationService
    session.orchestration = AgentOrchestrationService(
        plan_store=store, client_factory=None, model='m',
        project_root=project, coding_state_root=tmp_path / 'sub')
    with pytest.raises(CodingError) as exc:
        session._dispatch_plan_tool('delegate_subtask',
                                    {'goal': 'implement fix', 'role': 'implement'})
    assert exc.value.code == 'PLAN_MODE_READONLY'


def test_subagent_cannot_delegate_further(tmp_path):
    from app.coding import CodingError, CodingSession
    project = tmp_path / 'proj'; project.mkdir()
    (project / 'a.py').write_text('x=1\n')
    session = CodingSession(project, tmp_path / 'state')
    store = PlanStore(tmp_path / 'p.db')
    pid = store.create_plan('x')['plan_id']
    session.plan_id = pid
    session.mode = 'build'
    session.depth = 1
    session.orchestration = __import__('types').SimpleNamespace(store=store)
    with pytest.raises(CodingError) as exc:
        session._dispatch_plan_tool('delegate_subtask',
                                    {'goal': 'nested', 'role': 'explore'})
    assert exc.value.code == 'DELEGATION_DEPTH_EXCEEDED'


# 6. subagent runtime
def test_subagent_gets_isolated_context(tmp_path):
    store = PlanStore(tmp_path / 'p.db')
    pid = active_plan(store)
    seen = []

    class FakeClient:
        def __init__(self):
            self.chat = type('C', (), {'completions': self})()

        def create(self, **kw):
            seen.append(kw['messages'])
            msg = type('M', (), {'content': '{"summary":"done","findings":["f1"]}',
                                 'tool_calls': None})()
            return type('R', (), {'choices': [type('C', (), {'message': msg})()]})()

        def close(self):
            pass

    runner = SubagentRunner(store, client_factory=lambda _r: FakeClient(), model='m',
                            dispatch_factory=lambda *a: (lambda n, x: {'ok': True}))
    result = runner.run(pid, SubagentSpec(role='explore', task='分析 auth 模块'),
                        plan_mode=True)
    assert result['ok'] and result['result']['summary'] == 'done'
    # The subagent's first user message is ONLY the delegated task, not parent chat.
    assert seen[0][-1]['content'] == '分析 auth 模块'
    assert all('父' not in m['content'] for m in seen[0])


def test_subagent_failure_does_not_lose_other_results(tmp_path):
    store = PlanStore(tmp_path / 'p.db')
    pid = active_plan(store)

    def factory(run_id):
        class C:
            def __init__(self):
                self.chat = type('X', (), {'completions': self})()

            def create(self, **kw):
                if 'FAIL' in json.dumps(kw['messages'], ensure_ascii=False):
                    raise RuntimeError('boom')
                msg = type('M', (), {'content': '{"summary":"ok"}', 'tool_calls': None})()
                return type('R', (), {'choices': [type('C2', (), {'message': msg})()]})()

            def close(self):
                pass
        return C()

    runner = SubagentRunner(store, client_factory=factory, model='m',
                            dispatch_factory=lambda *a: (lambda n, x: {'ok': True}))
    ok = runner.run(pid, SubagentSpec(role='explore', task='good task'), plan_mode=True)
    bad = runner.run(pid, SubagentSpec(role='explore', task='FAIL task'), plan_mode=True)
    assert ok['ok'] is True and bad['ok'] is False


# 7. concurrency
def test_parallel_batch_has_real_overlap(tmp_path):
    store = PlanStore(tmp_path / 'p.db')
    pid = active_plan(store)

    def factory(run_id):
        class C:
            def __init__(self):
                self.chat = type('X', (), {'completions': self})()

            def create(self, **kw):
                time.sleep(0.35)  # force overlap
                msg = type('M', (), {'content': '{"summary":"ok"}', 'tool_calls': None})()
                return type('R', (), {'choices': [type('C2', (), {'message': msg})()]})()

            def close(self):
                pass
        return C()

    runner = SubagentRunner(store, client_factory=factory, model='m',
                            dispatch_factory=lambda *a: (lambda n, x: {'ok': True}))
    orch = Orchestrator(store, runner, max_concurrent=2)
    specs = [SubagentSpec(role='explore', task=f'task {i}') for i in range(2)]
    batch = orch.run_batch(pid, specs, plan_mode=True)
    assert batch.max_concurrent == 2
    assert batch.overlap_detected is True
    assert len({r['agent_run_id'] for r in batch.runs}) == 2
    assert batch.elapsed_seconds < 0.7  # parallel, not 2 * 0.35 serial


def test_concurrency_cap_respected(tmp_path):
    store = PlanStore(tmp_path / 'p.db')
    pid = active_plan(store)
    active = {'now': 0, 'max': 0}
    lock = threading.Lock()

    def factory(run_id):
        class C:
            def __init__(self):
                self.chat = type('X', (), {'completions': self})()

            def create(self, **kw):
                with lock:
                    active['now'] += 1
                    active['max'] = max(active['max'], active['now'])
                time.sleep(0.2)
                with lock:
                    active['now'] -= 1
                msg = type('M', (), {'content': '{"summary":"ok"}', 'tool_calls': None})()
                return type('R', (), {'choices': [type('C2', (), {'message': msg})()]})()

            def close(self):
                pass
        return C()

    runner = SubagentRunner(store, client_factory=factory, model='m',
                            dispatch_factory=lambda *a: (lambda n, x: {'ok': True}))
    orch = Orchestrator(store, runner, max_concurrent=2)
    specs = [SubagentSpec(role='explore', task=f'task {i}') for i in range(5)]
    orch.run_batch(pid, specs, plan_mode=True)
    assert active['max'] <= 2


def test_serial_when_max_concurrent_is_one():
    assert _has_overlap([(0, 1), (1, 2)]) is False
    assert _has_overlap([(0, 2), (1, 3)]) is True


# 8. pause / cancel / restart
def test_cancel_propagates_to_subagent(tmp_path):
    store = PlanStore(tmp_path / 'p.db')
    pid = active_plan(store)
    cancel = threading.Event()
    cancel.set()

    class C:
        def __init__(self):
            self.chat = type('X', (), {'completions': self})()

        def create(self, **kw):
            raise RuntimeError('should not be called')

        def close(self):
            pass

    runner = SubagentRunner(store, client_factory=lambda _r: C(), model='m',
                            dispatch_factory=lambda *a: (lambda n, x: {'ok': True}))
    result = runner.run(pid, SubagentSpec(role='explore', task='x'), cancel=cancel)
    assert result['ok'] is False and result['state'] == 'FAILED'


def test_restart_marks_runs_interrupted_and_pauses(tmp_path):
    store = PlanStore(tmp_path / 'p.db')
    pid = active_plan(store)
    step = store.mark_ready(pid)[0]
    run = store.create_run(pid, role='explore', task='t', step_id=step)
    store.claim_step(step, run['agent_run_id'])
    store.set_run_state(run['agent_run_id'], 'STARTING')
    store.set_run_state(run['agent_run_id'], 'RUNNING')

    outcome = store.recover_after_restart(pid)
    assert run['agent_run_id'] in outcome['interrupted_runs']
    assert store.get_run(run['agent_run_id'])['state'] == 'INTERRUPTED'
    assert store.get_step(step)['state'] == 'READY'
    assert store.get_plan(pid)['state'] == 'PAUSED'


def test_recovery_never_replays_tools(tmp_path):
    store = PlanStore(tmp_path / 'p.db')
    pid = active_plan(store)
    before = len(store.events(pid))
    store.recover_after_restart(pid)
    events = store.events(pid)
    assert not any(e['kind'] == 'STEP_STARTED' for e in events[before:])


# 9. replanning / budgets
def test_replan_creates_revision_and_records_reason(tmp_path):
    from app.orchestration import AgentOrchestrationService
    store = PlanStore(tmp_path / 'p.db')
    pid = active_plan(store)
    service = AgentOrchestrationService(plan_store=store, client_factory=None, model='m')
    service.replan(pid, reason='两个 Agent 根因矛盾', expected_revision=1, actor='operator',
                   add_steps=[{'title': '补充调查', 'role': 'explore'}])
    plan = store.get_plan(pid)
    assert plan['revision'] == 2
    revisions = store.revisions(pid)
    assert revisions and revisions[0]['reason'] == '两个 Agent 根因矛盾'
    assert len(store.list_steps(pid)) == 3


def test_replan_budget_exhausted(tmp_path):
    from app.orchestration import AgentOrchestrationService
    store = PlanStore(tmp_path / 'p.db')
    pid = active_plan(store)
    service = AgentOrchestrationService(plan_store=store, client_factory=None, model='m')
    for i in range(3):
        plan = store.get_plan(pid)
        service.replan(pid, reason=f'r{i}', expected_revision=plan['revision'], actor='operator')
    with pytest.raises(PlanError) as exc:
        service.replan(pid, reason='too many', expected_revision=store.get_plan(pid)['revision'], actor='operator')
    assert exc.value.code == 'REPLAN_BUDGET_EXCEEDED'


def test_agent_budget_exhausted(tmp_path):
    from app.orchestration import AgentOrchestrationService
    store = PlanStore(tmp_path / 'p.db')
    pid = active_plan(store, limits={'max_subagents': 1})
    service = AgentOrchestrationService(plan_store=store, client_factory=None, model='m')
    with pytest.raises(PlanError) as exc:
        service.run_ready_steps(pid, parallel=True)
    assert exc.value.code == 'AGENT_BUDGET_EXCEEDED'


# 10. API
def test_api_plan_lifecycle(monkeypatch, tmp_path):
    import app.main as api
    from fastapi.testclient import TestClient
    monkeypatch.setattr(api, 'plan_store', PlanStore(tmp_path / 'api.db'))
    monkeypatch.setattr(api, 'PLAN_SUBAGENT_STATE_DIR', tmp_path / 'sub')
    project = tmp_path / 'proj'; project.mkdir()
    (project / 'a.py').write_text('x=1\n')
    client = TestClient(api.app)
    created = client.post('/api/plans', json={
        'goal': '修复登录模块缺陷并补充验证',
        'authorized_directory': str(project),
        'steps': [{'title': '探索认证', 'role': 'explore'},
                  {'title': '实现修复', 'role': 'implement', 'depends_on_index': [0]}]})
    assert created.status_code == 201, created.text
    pid = created.json()['plan']['plan_id']
    assert client.get(f'/api/plans/{pid}').json()['plan']['state'] == 'DRAFT'
    approved = client.post(f'/api/plans/{pid}/approve')
    assert approved.status_code == 200
    assert approved.json()['plan']['state'] == 'ACTIVE'
    paused = client.post(f'/api/plans/{pid}/pause')
    assert paused.json()['state'] == 'PAUSED'
    assert client.post(f'/api/plans/{pid}/resume').json()['state'] == 'ACTIVE'
    replanned = client.post(f'/api/plans/{pid}/replan',
                            json={'reason': '需要补充步骤', 'expected_revision': 1,
                                  'add_steps': [{'title': '补充', 'role': 'explore'}]})
    assert replanned.status_code == 200
    assert client.post(f'/api/plans/{pid}/mode/build').json()['mode'] == 'build'
    assert client.post(f'/api/plans/{pid}/cancel').json()['state'] == 'CANCELLED'


def test_api_rejects_cycle(monkeypatch, tmp_path):
    import app.main as api
    from fastapi.testclient import TestClient
    monkeypatch.setattr(api, 'plan_store', PlanStore(tmp_path / 'api.db'))
    project = tmp_path / 'proj'; project.mkdir()
    client = TestClient(api.app)
    resp = client.post('/api/plans', json={
        'goal': '循环依赖测试用例',
        'authorized_directory': str(project),
        'steps': [{'title': 'a', 'depends_on_index': [1]},
                  {'title': 'b', 'depends_on_index': [0]}]})
    assert resp.status_code == 422


# 11. real restart recovery (API)
def test_api_recovery_marks_interrupted_and_pauses(tmp_path, monkeypatch):
    import app.main as api
    from fastapi.testclient import TestClient
    store = PlanStore(tmp_path / 'rec.db')
    monkeypatch.setattr(api, 'plan_store', store)
    pid = store.create_plan('恢复测试')['plan_id']
    step = store.add_step(pid, title='探索', role='explore')
    store.add_step(pid, title='第二个探索', role='explore')
    store.set_plan_state(pid, 'AWAITING_APPROVAL')
    store.set_plan_state(pid, 'ACTIVE')
    store.mark_ready(pid)
    run = store.create_run(pid, role='explore', task='t', step_id=step['step_id'])
    store.claim_step(step['step_id'], run['agent_run_id'])
    store.set_run_state(run['agent_run_id'], 'STARTING')
    store.set_run_state(run['agent_run_id'], 'RUNNING')

    client = TestClient(api.app)
    resp = client.post('/api/plans/recover')
    assert resp.status_code == 200
    recovered = resp.json()['recovered']
    assert recovered and run['agent_run_id'] in recovered[0]['interrupted_runs']
    after = store.get_plan(pid)
    assert after['state'] == 'PAUSED'
    assert store.get_run(run['agent_run_id'])['state'] == 'INTERRUPTED'
    # Recovery must not have started any new run.
    assert store.count_runs(pid) == 1
