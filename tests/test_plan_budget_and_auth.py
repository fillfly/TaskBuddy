"""plan wall-clock budget + internal plan authorization.

These test the REAL service boundary (AgentOrchestrationService / PlanStore),
not test-only helpers.
"""
from __future__ import annotations

import json
import threading
import time

import pytest

from app.orchestration import AgentOrchestrationService
from app.plans import (AuthorizationError, PlanStore, authorize_actor,
                       current_actor, require_actor)


def _store(tmp_path):
    return PlanStore(tmp_path / 'p.db')


def _plan(store, steps=1):
    pid = store.create_plan('g')['plan_id']
    for i in range(steps):
        store.add_step(pid, title=f's{i}', role='explore', file_scope=[])
    return pid


# Wall-clock budget
def test_budget_starts_once_and_is_persisted(tmp_path):
    store = _store(tmp_path)
    pid = _plan(store)
    first = store.start_plan_budget(pid, 30)
    second = store.start_plan_budget(pid, 30)
    assert first['deadline_wall'] == second['deadline_wall']
    assert second['limit_seconds'] == 30


def test_expired_budget_blocks_new_dispatch(tmp_path):
    store = _store(tmp_path)
    pid = _plan(store, 2)
    store.set_plan_state(pid, 'AWAITING_APPROVAL')
    store.set_plan_state(pid, 'ACTIVE')
    store.start_plan_budget(pid, 10)
    # Force expiry in the persisted ledger (simulated elapsed time).
    with store._tx() as conn:
        conn.execute("UPDATE plan_budget SET deadline_wall=? WHERE plan_id=?",
                     (time.time() - 1, pid))
    svc = AgentOrchestrationService(plan_store=store, client_factory=None, model='m',
                                    project_root=tmp_path,
                                    coding_state_root=tmp_path / 'sub')
    out = svc.run_ready_steps(pid)
    assert out['ran'] == 0
    assert out['deferred'] == 'PLAN_DEADLINE_EXCEEDED'
    assert store.plan_budget(pid)['state'] == 'EXPIRED'
    # No step may be left runnable/executed.
    assert all(s['state'] in ('BLOCKED', 'PENDING', 'COMPLETED', 'SKIPPED')
               for s in store.list_steps(pid))


def test_execute_plan_stops_on_expired_budget(tmp_path):
    store = _store(tmp_path)
    pid = _plan(store, 2)
    store.set_plan_state(pid, 'AWAITING_APPROVAL')
    store.set_plan_state(pid, 'ACTIVE')
    store.start_plan_budget(pid, 10)
    with store._tx() as conn:
        conn.execute("UPDATE plan_budget SET deadline_wall=? WHERE plan_id=?",
                     (time.time() - 1, pid))
    svc = AgentOrchestrationService(plan_store=store, client_factory=None, model='m',
                                    project_root=tmp_path,
                                    coding_state_root=tmp_path / 'sub')
    out = svc.execute_plan(pid)
    assert out['ran'] == 0
    assert out['plan_deadline_exceeded'] is True


def test_budget_survives_recovery_not_reset(tmp_path):
    store = _store(tmp_path)
    pid = _plan(store)
    store.set_plan_state(pid, 'AWAITING_APPROVAL')
    store.set_plan_state(pid, 'ACTIVE')
    first = store.start_plan_budget(pid, 30)
    # Simulate a service restart + recovery; the clock must NOT restart.
    store.recover_after_restart(pid)
    again = store.start_plan_budget(pid, 30)
    assert again['deadline_wall'] == first['deadline_wall']
    assert again['started_wall'] == first['started_wall']


def test_subagent_inherits_plan_deadline(tmp_path):
    """A spec with an elapsed plan deadline must not create a live run."""
    from app.subagents import SubagentRunner, SubagentSpec
    store = _store(tmp_path)
    pid = store.create_plan('g')['plan_id']
    step = store.add_step(pid, title='impl', role='implement', file_scope=['a.py'])
    store.set_plan_state(pid, 'AWAITING_APPROVAL')
    store.set_plan_state(pid, 'ACTIVE')
    store.mark_ready(pid)
    runner = SubagentRunner(store, client_factory=None, model='m',
                            dispatch_factory=lambda *a: (lambda n, x: {'ok': False}))
    out = runner.run(pid, SubagentSpec(role='implement', task='t', step_id=step['step_id'],
                                       file_scope=['a.py'],
                                       deadline_monotonic=time.monotonic() - 1))
    assert out['ok'] is False
    assert out['code'] == 'PLAN_DEADLINE_EXCEEDED'
    assert store.get_step(step['step_id'])['state'] == 'BLOCKED'


# Internal authorization
def test_service_approval_requires_operator_principal(tmp_path):
    store = _store(tmp_path)
    pid = _plan(store)
    store.set_plan_state(pid, 'AWAITING_APPROVAL')
    svc = AgentOrchestrationService(plan_store=store, client_factory=None, model='m',
                                    project_root=tmp_path,
                                    coding_state_root=tmp_path / 'sub')
    # No actor -> refused (bypassing the API must not mutate).
    with pytest.raises(AuthorizationError) as exc:
        svc.approve_plan(pid)
    assert exc.value.code == 'NO_AUTHORIZATION_CONTEXT'
    assert store.get_plan(pid)['state'] == 'AWAITING_APPROVAL'
    # A model/subagent principal cannot approve.
    with pytest.raises(AuthorizationError):
        svc.approve_plan(pid, actor='subagent')
    assert store.get_plan(pid)['state'] == 'AWAITING_APPROVAL'
    # The operator path works.
    svc.approve_plan(pid, actor='operator')
    assert store.get_plan(pid)['state'] == 'ACTIVE'


@pytest.mark.parametrize('method', ['pause', 'resume', 'cancel', 'recover'])
def test_service_lifecycle_requires_operator(tmp_path, method):
    store = _store(tmp_path)
    pid = _plan(store)
    store.set_plan_state(pid, 'AWAITING_APPROVAL')
    store.set_plan_state(pid, 'ACTIVE')
    if method == 'resume':
        store.set_plan_state(pid, 'PAUSED')
    svc = AgentOrchestrationService(plan_store=store, client_factory=None, model='m',
                                    project_root=tmp_path,
                                    coding_state_root=tmp_path / 'sub')
    with pytest.raises(AuthorizationError):
        getattr(svc, method)(pid)
    # With the operator principal the call is allowed to proceed.
    getattr(svc, method)(pid, actor='operator')


def test_cross_plan_operator_is_refused(tmp_path):
    store = _store(tmp_path)
    pid = _plan(store)
    with authorize_actor('operator', plan_id='plan-other'):
        with pytest.raises(AuthorizationError) as exc:
            require_actor(pid, allow=('operator',))
    assert exc.value.code == 'PLAN_SCOPE_VIOLATION'


def test_replan_requires_operator(tmp_path):
    store = _store(tmp_path)
    pid = _plan(store)
    store.set_plan_state(pid, 'AWAITING_APPROVAL')
    store.set_plan_state(pid, 'ACTIVE')
    svc = AgentOrchestrationService(plan_store=store, client_factory=None, model='m',
                                    project_root=tmp_path,
                                    coding_state_root=tmp_path / 'sub')
    with pytest.raises(AuthorizationError):
        svc.replan(pid, reason='x', expected_revision=store.get_plan(pid)['revision'])
    view = svc.replan(pid, reason='x', expected_revision=store.get_plan(pid)['revision'],
                      actor='operator')
    assert view['plan']['revision'] >= 2


def test_authorization_is_thread_local(tmp_path):
    store = _store(tmp_path)
    pid = _plan(store)
    seen = {}

    def worker():
        seen['ctx'] = current_actor()

    with authorize_actor('operator', plan_id=pid):
        t = threading.Thread(target=worker)
        t.start()
        t.join()
    assert seen['ctx'] is None                 # not inherited across threads
    with authorize_actor('operator', plan_id=pid):
        assert current_actor()['principal'] == 'operator'
    assert current_actor() is None             # cleared after the block
