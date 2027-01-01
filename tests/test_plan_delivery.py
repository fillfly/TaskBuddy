"""delivery-stage semantics and autonomous planning/delegation."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.orchestration import AgentOrchestrationService, compute_plan_waves
from app.plans import DELIVERY_STAGES, PlanError, PlanStore


def _store(tmp_path):
    return PlanStore(tmp_path / 'p.db')


def _project(tmp_path):
    root = tmp_path / 'proj'
    (root / 'pkg').mkdir(parents=True)
    (root / 'pkg' / 'core.py').write_text('def f():\n    return 1\n', encoding='utf-8')
    (root / 'pkg' / 'util.py').write_text('def g():\n    return 2\n', encoding='utf-8')
    return root


class PlannerClient:
    """Returns a fixed plan JSON, framed differently per test."""

    def __init__(self, payload: str):
        self.payload = payload
        self.chat = type('C', (), {'completions': self})()
        self.calls = []

    def create(self, **kw):
        self.calls.append(kw)
        msg = type('M', (), {'content': self.payload, 'tool_calls': None})()
        return type('R', (), {'choices': [type('C', (), {'message': msg})()]})()

    def close(self):
        pass


# delivery semantics
def test_delivery_stages_are_distinct_from_plan_state(tmp_path):
    store = _store(tmp_path)
    pid = store.create_plan('g')['plan_id']
    store.set_delivery(pid, 'PATCH_READY', note='x')
    plan = store.get_plan(pid)
    assert plan['state'] == 'DRAFT'
    assert plan['delivery_stage'] == 'PATCH_READY'
    assert plan['delivery']['history'][-1]['stage'] == 'PATCH_READY'


def test_invalid_delivery_stage_rejected(tmp_path):
    store = _store(tmp_path)
    pid = store.create_plan('g')['plan_id']
    with pytest.raises(PlanError) as exc:
        store.set_delivery(pid, 'MADE_UP')
    assert exc.value.code == 'INVALID_DELIVERY_STAGE'
    assert set(DELIVERY_STAGES) >= {'APPLIED', 'AWAITING_APPROVAL', 'REJECTED'}


def test_completed_plan_is_not_marked_applied(tmp_path):
    store = _store(tmp_path)
    pid = store.create_plan('g')['plan_id']
    store.add_step(pid, title='only', role='explore')
    store.set_plan_state(pid, 'AWAITING_APPROVAL')
    store.set_plan_state(pid, 'ACTIVE')
    store.mark_ready(pid)
    step = store.list_steps(pid)[0]
    store.claim_step(step['step_id'], 'run-1')
    store.finish_step(step['step_id'], 'COMPLETED')
    service = AgentOrchestrationService(plan_store=store, client_factory=None, model='m')
    service._maybe_complete_plan(pid)
    plan = store.get_plan(pid)
    assert plan['state'] == 'COMPLETED'
    # Execution completion must NOT imply the patch was applied.
    assert plan['delivery_stage'] == 'EXECUTION_COMPLETE'
    assert plan['delivery_stage'] != 'APPLIED'


# autonomous planning
def test_plan_from_goal_parses_and_persists(tmp_path):
    project = _project(tmp_path)
    store = _store(tmp_path)
    payload = json.dumps([
        {'title': '定位 core.py', 'role': 'explore', 'file_scope': ['pkg/core.py'],
         'depends_on_index': [], 'parallel_safe': True},
        {'title': '定位 util.py', 'role': 'explore', 'file_scope': ['pkg/util.py'],
         'depends_on_index': [], 'parallel_safe': True},
        {'title': '修复 core.py', 'role': 'implement', 'file_scope': ['pkg/core.py'],
         'depends_on_index': [0], 'parallel_safe': False},
    ])
    client = PlannerClient(payload)
    service = AgentOrchestrationService(plan_store=store, client_factory=lambda _r: client,
                                        model='m', project_root=project,
                                        coding_state_root=tmp_path / 'sub')
    view = service.plan_from_goal('修复 core.py 与 util.py 的返回值', max_steps=8)
    steps = view['steps']
    assert [s['role'] for s in steps] == ['explore', 'explore', 'implement']
    assert steps[2]['depends_on'] == [steps[0]['step_id']]
    assert view['plan']['delivery']['planner'] == 'model'
    # The repo map really was offered to the planner.
    assert 'pkg/core.py' in json.dumps(client.calls[0]['messages'][1]['content']) or \
        'repo map unavailable' in json.dumps(client.calls[0]['messages'][1]['content'])


def test_planner_rejects_bad_output(tmp_path):
    store = _store(tmp_path)
    service = AgentOrchestrationService(plan_store=store,
                                        client_factory=lambda _r: PlannerClient('not json'),
                                        model='m')
    with pytest.raises(PlanError) as exc:
        service.plan_from_goal('do something useful')
    assert exc.value.code == 'PLAN_PARSE_FAILED'


def test_planner_rejects_unknown_roles(tmp_path):
    store = _store(tmp_path)
    payload = json.dumps([{'title': 'x', 'role': 'admin'}, {'title': 'y', 'role': 'explore'}])
    service = AgentOrchestrationService(plan_store=store,
                                        client_factory=lambda _r: PlannerClient(payload),
                                        model='m')
    view = service.plan_from_goal('do something useful')
    assert [s['role'] for s in view['steps']] == ['explore']


def test_plan_waves_group_parallel_steps(tmp_path):
    store = _store(tmp_path)
    pid = store.create_plan('g')['plan_id']
    a = store.add_step(pid, title='a', role='explore')
    b = store.add_step(pid, title='b', role='explore')
    c = store.add_step(pid, title='c', role='implement', depends_on=[a['step_id'], b['step_id']])
    waves = compute_plan_waves(store, pid)
    assert waves[0] == [a['step_id'], b['step_id']]
    assert waves[1] == [c['step_id']]


def test_plan_without_model_is_refused(tmp_path):
    store = _store(tmp_path)
    service = AgentOrchestrationService(plan_store=store, client_factory=None, model='m')
    with pytest.raises(PlanError) as exc:
        service.plan_from_goal('do something useful')
    assert exc.value.code == 'NO_MODEL'


# API wiring
def test_api_auto_plan_and_delivery_fields(monkeypatch, tmp_path):
    monkeypatch.setattr('app.main.llm_settings', lambda: ('test-key', 'mock', ''))
    import app.main as api
    from fastapi.testclient import TestClient
    project = _project(tmp_path)
    store = _store(tmp_path)
    monkeypatch.setattr(api, 'plan_store', store)
    monkeypatch.setattr(api, 'PLAN_SUBAGENT_STATE_DIR', tmp_path / 'sub')
    payload = json.dumps([{'title': 'a', 'role': 'explore', 'file_scope': ['pkg/core.py']}])
    monkeypatch.setattr(api, '_plan_service',
                        lambda root=None: AgentOrchestrationService(
                            plan_store=store, client_factory=lambda _r: PlannerClient(payload),
                            model='m', project_root=project,
                            coding_state_root=tmp_path / 'sub'))
    client = TestClient(api.app)
    resp = client.post('/api/plans/auto', json={
        'goal': '让我理解并修复 core.py 的返回值问题',
        'authorized_directory': str(project)})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body['plan']['delivery']['planner'] == 'model'
    assert body['steps'][0]['role'] == 'explore'


def test_plan_parser_recovers_truncated_output():
    from app.orchestration import _parse_plan_steps
    valid = json.dumps([
        {'title': 'a', 'role': 'explore'},
        {'title': 'b', 'role': 'implement', 'file_scope': ['x.py'], 'depends_on_index': [0]},
        {'title': 'c', 'role': 'review'},
    ])
    # A reasoning model that hits the token cap mid-array still yields complete
    # leading steps instead of throwing the whole plan away.
    assert len(_parse_plan_steps(valid, 8)) == 3
    assert len(_parse_plan_steps(valid[:-20], 8)) == 2
    assert _parse_plan_steps('not json at all', 8) == []


def test_execute_plan_drives_all_waves(tmp_path):
    """A dependency chain must not need a manual second click to progress."""
    import json as _json
    from app.orchestration import AgentOrchestrationService
    from app.subagents import Orchestrator, SubagentRunner, SubagentSpec

    project = _project(tmp_path)
    store = _store(tmp_path)
    payload = _json.dumps([
        {'title': 'explore a', 'role': 'explore', 'file_scope': ['pkg/core.py']},
        {'title': 'impl core', 'role': 'implement', 'file_scope': ['pkg/core.py'],
         'depends_on_index': [0]},
    ])
    service = AgentOrchestrationService(plan_store=store,
                                        client_factory=lambda _r: PlannerClient(payload),
                                        model='m', project_root=project,
                                        coding_state_root=tmp_path / 'sub')
    view = service.plan_from_goal('修复 core.py', max_steps=4)
    pid = view['plan']['plan_id']
    store.set_plan_mode(pid, 'build')   # writing needs Build Mode
    service.approve_plan(pid, actor='operator')
    outcome = service.execute_plan(pid)
    steps = store.list_steps(pid)
    # The point of this test is wave propagation: the dependent implement step
    # must actually be attempted (not stuck at READY/PENDING). Its outcome
    # depends on the client, which here returns plan JSON rather than edits.
    assert steps[0]['state'] == 'COMPLETED'
    assert steps[1]['state'] != 'READY' and steps[1]['state'] != 'PENDING', steps
    assert len(outcome['waves']) >= 2


def test_plan_mode_blocks_implement_instead_of_silent_noop(tmp_path):
    """Plan Mode must not let an implement step 'succeed' with zero writes."""
    import json as _json
    from app.orchestration import AgentOrchestrationService
    project = _project(tmp_path)
    store = _store(tmp_path)
    payload = _json.dumps([
        {'title': 'impl core', 'role': 'implement', 'file_scope': ['pkg/core.py']},
    ])
    service = AgentOrchestrationService(plan_store=store,
                                        client_factory=lambda _r: PlannerClient(payload),
                                        model='m', project_root=project,
                                        coding_state_root=tmp_path / 'sub')
    view = service.plan_from_goal('修复 core.py', max_steps=4)
    pid = view['plan']['plan_id']
    assert store.get_plan(pid)['mode'] == 'plan'
    service.approve_plan(pid, actor='operator')
    service.execute_plan(pid)
    steps = store.list_steps(pid)
    assert steps[0]['state'] == 'BLOCKED'
    assert 'PLAN_MODE_READONLY' in (steps[0]['error'] or '')


def test_dependency_findings_are_passed_to_downstream_step(tmp_path):
    """An implement step must receive its explores' findings, not start cold."""
    from app.orchestration import _dependency_digest
    a = {'step_id': 'a', 'title': '探索', 'state': 'COMPLETED', 'result': {
        'summary': '根因在 pkg/core.py 第 3 行', 'findings': ['f1', 'f2'],
        'files': ['pkg/core.py']}}
    b = {'step_id': 'b', 'title': '实现', 'state': 'READY', 'depends_on': ['a']}
    text = _dependency_digest(b, {'a': a, 'b': b})
    assert 'pkg/core.py' in text and '根因' in text
    # Pending dependencies contribute nothing.
    a2 = dict(a, state='RUNNING')
    assert _dependency_digest(b, {'a': a2, 'b': b}) == ''


# evidenced failure-mode regressions
class _TruncatingClient:
    """First response is truncated (finish=length, empty); then a valid tool call."""

    def __init__(self, then_edit=None):
        self.calls = 0
        self.then_edit = then_edit
        self.chat = type('C', (), {'completions': self})()

    def create(self, **kw):
        self.calls += 1
        if self.calls == 1:
            return _resp_with_finish('', [], 'length')
        # Second call: after the recovery nudge, act (or finish normally).
        if self.then_edit:
            return _resp_with_finish('', [self.then_edit], 'tool_calls')
        return _resp_with_finish('{"summary":"recovered"}', [], 'stop')

    def close(self):
        pass


def _resp_with_finish(content, tool_calls, finish):
    msg = type('M', (), {'content': content, 'tool_calls': tool_calls})()
    return type('R', (), {'choices': [type('C', (), {'message': msg, 'finish_reason': finish})()]})()


def _tool(cid, name, args):
    return type('T', (), {'id': cid, 'function': type(
        'F', (), {'name': name, 'arguments': json.dumps(args)})()})


def test_subagent_recovers_from_truncated_empty_response(tmp_path):
    """A reasoning model that returns finish=length/empty must be nudged, not accepted."""
    from app.plans import PlanStore
    from app.subagents import SubagentRunner, SubagentSpec
    from app.orchestration import AgentOrchestrationService
    project = _project(tmp_path)
    store = PlanStore(tmp_path / 'p.db')
    pid = store.create_plan('g')['plan_id']
    step = store.add_step(pid, title='impl', role='implement', file_scope=['pkg/core.py'])
    store.set_plan_state(pid, 'AWAITING_APPROVAL')
    store.set_plan_state(pid, 'ACTIVE')
    store.mark_ready(pid)
    read = _tool('r', 'read_file', {'path': 'pkg/core.py'})
    client = _TruncatingClient(then_edit=read)
    service = AgentOrchestrationService(plan_store=store, client_factory=None, model='m',
                                        project_root=project, coding_state_root=tmp_path / 'sub')
    runner = SubagentRunner(store, client_factory=lambda _r: client, model='m',
                            dispatch_factory=service._make_dispatcher)
    out = runner.run(pid, SubagentSpec(role='implement', task='edit', step_id=step['step_id'],
                                       file_scope=['pkg/core.py']))
    # The truncated reply was NOT accepted as final; the loop continued.
    assert client.calls >= 2
    assert out['state'] in ('COMPLETED', 'FAILED')


def test_subagent_gives_up_honestly_after_repeated_truncation(tmp_path):
    from app.plans import PlanStore
    from app.subagents import SubagentRunner, SubagentSpec

    class AlwaysTruncated:
        def __init__(self):
            self.chat = type('C', (), {'completions': self})()

        def create(self, **kw):
            return _resp_with_finish('', [], 'length')

        def close(self):
            pass

    store = PlanStore(tmp_path / 'p.db')
    pid = store.create_plan('g')['plan_id']
    store.set_plan_state(pid, 'AWAITING_APPROVAL')
    store.set_plan_state(pid, 'ACTIVE')
    runner = SubagentRunner(store, client_factory=lambda _r: AlwaysTruncated(), model='m',
                            dispatch_factory=lambda *a: (lambda n, x: {'ok': True}))
    out = runner.run(pid, SubagentSpec(role='explore', task='x'), plan_mode=True)
    assert out['ok'] is False
    # Honest failure, not a fabricated success with an empty summary.
    assert 'MODEL_TRUNCATED' in (out.get('error') or '') or '截断' in (out.get('error') or '')


def test_implement_can_read_out_of_scope_file(tmp_path):
    """Write scope bounds writes only; reading the true root-cause file is allowed."""
    from app.plans import PlanStore
    from app.orchestration import AgentOrchestrationService
    from app.subagents import SubagentSpec
    project = _project(tmp_path)
    service = AgentOrchestrationService(plan_store=PlanStore(tmp_path / 'p.db'),
                                        client_factory=None, model='m',
                                        project_root=project, coding_state_root=tmp_path / 'sub')
    dispatch = service._make_dispatcher('run-1', ['read_file', 'edit_file'],
                                        SubagentSpec(role='implement', task='t',
                                                     file_scope=['pkg/core.py']))
    assert dispatch('read_file', {'path': 'pkg/util.py'})['ok'] is True
    # But writing outside the declared scope is still refused.
    write = dispatch('edit_file', {'path': 'pkg/util.py', 'expected_sha256': 'x' * 64,
                                   'old_string': 'g', 'new_string': 'h'})
    assert write['ok'] is False and write['error']['code'] == 'OUT_OF_SCOPE'


def test_implement_scope_widens_to_dependency_reported_files(tmp_path):
    """If explore reports the real root-cause file, implement may write it too."""
    from app.orchestration import _effective_write_scope
    step = {'role': 'implement', 'file_scope': ['a.py'], 'depends_on': ['d1']}
    deps = {'d1': {'state': 'COMPLETED', 'result': {'files': ['a.py', 'b.py']}},
            'd2': {'state': 'COMPLETED', 'result': {'files': ['c.py']}}}
    scope = _effective_write_scope(step, deps)
    assert 'a.py' in scope and 'b.py' in scope
    assert 'c.py' not in scope  # only completed dependencies count
