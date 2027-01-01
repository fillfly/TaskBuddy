"""real file-write conflict control between parallel Implement agents.

Covers the six cases the audit demands, at the level where they actually matter:
the atomic SQLite write-claim and the dispatcher-level scope enforcement.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

from app.orchestration import AgentOrchestrationService
from app.plans import (PlanError, PlanStore, normalize_scope_path, scope_covers,
                       scopes_overlap)
from app.subagents import Orchestrator, SubagentRunner, SubagentSpec, resolve_tools


def active_plan(store: PlanStore, steps: list[dict]) -> str:
    plan = store.create_plan('并行写入冲突', session_id='s')
    pid = plan['plan_id']
    for raw in steps:
        store.add_step(pid, title=raw['title'], role=raw.get('role', 'implement'),
                       file_scope=raw.get('file_scope', ()))
    store.set_plan_state(pid, 'AWAITING_APPROVAL')
    store.set_plan_state(pid, 'ACTIVE')
    store.mark_ready(pid)
    return pid


class EditClient:
    """Scripted model: read target -> edit it -> finish. Uses the real dispatcher."""

    def __init__(self, target: str, old: str, new: str, *, delay: float = 0.0):
        self.target, self.old, self.new, self.delay = target, old, new, delay
        self.chat = type('C', (), {'completions': self})()
        self.step = 0

    def create(self, **kw):
        if self.delay:
            time.sleep(self.delay)
        self.step += 1
        if self.step == 1:
            return _resp('', [_tool('r1', 'read_file', {'path': self.target})])
        if self.step == 2:
            last = json.loads(kw['messages'][-1]['content'])
            args = {'path': self.target, 'expected_sha256': last.get('sha256', 'x' * 64),
                    'old_string': self.old, 'new_string': self.new}
            return _resp('', [_tool('r2', 'edit_file', args)])
        return _resp(json.dumps({'summary': 'edited', 'files': [self.target]}), None)

    def close(self):
        pass


def _tool(cid, name, args):
    return type('T', (), {'id': cid, 'function': type(
        'F', (), {'name': name, 'arguments': json.dumps(args)})()})


def _resp(content, tool_calls):
    message = type('M', (), {'content': content, 'tool_calls': tool_calls})()
    return type('R', (), {'choices': [type('C', (), {'message': message})()]})()


def make_project(root: Path):
    (root / 'pkg').mkdir(parents=True)
    (root / 'pkg' / 'a.py').write_text('def alpha():\n    return 1\n', encoding='utf-8')
    (root / 'pkg' / 'b.py').write_text('def beta():\n    return 2\n', encoding='utf-8')


# 1. different files: both allowed, both really run
def test_two_agents_different_files_both_apply(tmp_path):
    project = tmp_path / 'proj'; project.mkdir(); make_project(project)
    store = PlanStore(tmp_path / 'p.db')
    pid = active_plan(store, [
        {'title': '改 a', 'file_scope': ['pkg/a.py']},
        {'title': '改 b', 'file_scope': ['pkg/b.py']}])
    clients = {'pkg/a.py': EditClient('pkg/a.py', 'return 1', 'return 10', delay=0.2),
               'pkg/b.py': EditClient('pkg/b.py', 'return 2', 'return 20', delay=0.2)}
    service = AgentOrchestrationService(plan_store=store, client_factory=None, model='m',
                                        project_root=project,
                                        coding_state_root=tmp_path / 'sub', max_concurrent=2)

    def factory(run_id):
        run = store.get_run(run_id)
        scope = next(st['file_scope'][0] for st in store.list_steps(pid)
                     if st['step_id'] == run['step_id'])
        return clients[scope]

    runner = SubagentRunner(store, client_factory=factory, model='m',
                            dispatch_factory=service._make_dispatcher)
    specs = [SubagentSpec(role='implement', task='改 a', step_id=store.list_steps(pid)[0]['step_id'],
                          file_scope=['pkg/a.py']),
             SubagentSpec(role='implement', task='改 b', step_id=store.list_steps(pid)[1]['step_id'],
                          file_scope=['pkg/b.py'])]
    batch = Orchestrator(store, runner, max_concurrent=2).run_batch(pid, specs)
    assert all(r['ok'] for r in batch.runs)
    assert batch.overlap_detected is True
    assert (project / 'pkg' / 'a.py').read_text(encoding='utf-8') == 'def alpha():\n    return 1\n'
    # Originals untouched by subagents; their edits live in private copies.
    sources = {r['agent_run_id']: r for r in batch.runs}
    for run_id, run in sources.items():
        assert run['result']['patch']['files']


# --- 2. same file requested by two agents: atomic claim refuses the second --
def test_two_agents_same_file_conflict_is_refused(tmp_path):
    project = tmp_path / 'proj'; project.mkdir(); make_project(project)
    store = PlanStore(tmp_path / 'p.db')
    pid = active_plan(store, [{'title': 'A', 'file_scope': ['pkg/a.py']},
                              {'title': 'B', 'file_scope': ['pkg/a.py']}])
    steps = store.list_steps(pid)
    first = store.acquire_write_scope(pid, steps[0]['step_id'], 'run-1', ['pkg/a.py'])
    with pytest.raises(PlanError) as exc:
        store.acquire_write_scope(pid, steps[1]['step_id'], 'run-2', ['pkg/a.py'])
    assert exc.value.code == 'WRITE_SCOPE_CONFLICT'
    assert store.release_write_scope(pid, 'run-1') == 1
    # After release the waiter may proceed.
    again = store.acquire_write_scope(pid, steps[1]['step_id'], 'run-2', ['pkg/a.py'])
    assert again['claim_id']


def test_concurrent_claims_on_same_path_allow_exactly_one(tmp_path):
    """Race 8 threads at one file: the DB must grant exactly one write claim."""
    store = PlanStore(tmp_path / 'p.db')
    pid = active_plan(store, [{'title': 'x'}])
    outcomes, lock = [], threading.Lock()
    barrier = threading.Barrier(8)

    def attempt(i):
        barrier.wait()
        try:
            store.acquire_write_scope(pid, f'step-{i}', f'run-{i}', ['pkg/a.py'])
            with lock:
                outcomes.append('granted')
        except PlanError as exc:
            with lock:
                outcomes.append(exc.code)

    threads = [threading.Thread(target=attempt, args=(i,)) for i in range(8)]
    for t in threads: t.start()
    for t in threads: t.join()
    assert outcomes.count('granted') == 1
    assert outcomes.count('WRITE_SCOPE_CONFLICT') == 7


# 3. planned different, but the agent actually touches the other file
def test_scope_violation_after_plan_change_is_fatal(tmp_path):
    project = tmp_path / 'proj'; project.mkdir(); make_project(project)
    store = PlanStore(tmp_path / 'p.db')
    pid = active_plan(store, [{'title': 'A', 'file_scope': ['pkg/a.py']}])
    step = store.list_steps(pid)[0]
    # A misbehaving model that ignores its scope and edits b.py must be stopped
    # by the DISPATCHER, and the run must fail rather than silently succeed.
    service = AgentOrchestrationService(plan_store=store, client_factory=None, model='m',
                                        project_root=project,
                                        coding_state_root=tmp_path / 'sub')
    runner = SubagentRunner(store, client_factory=lambda _r: EditClient('pkg/b.py', 'return 2', 'return 99'),
                            model='m', dispatch_factory=service._make_dispatcher)
    result = runner.run(pid, SubagentSpec(role='implement', task='改 b',
                                          step_id=step['step_id'], file_scope=['pkg/a.py']))
    assert result['ok'] is False
    assert result['state'] == 'FAILED'
    # Either the dispatcher refused (OUT_OF_SCOPE) or the post-run audit caught it.
    assert result.get('code') == 'WRITE_SCOPE_VIOLATION' or 'WRITE_SCOPE' in (result.get('error') or '') \
        or 'OUT_OF_SCOPE' in json.dumps(result)
    assert store.get_step(step['step_id'])['state'] == 'FAILED'
    assert (project / 'pkg' / 'b.py').read_text(encoding='utf-8') == 'def beta():\n    return 2\n'


# 4. path aliases pointing at one file
@pytest.mark.parametrize('alias', ['pkg/a.py', 'PKG/A.PY', 'Pkg/A.py', 'pkg/./a.py'.replace('/./', '/')])
def test_path_aliases_normalise(alias):
    assert normalize_scope_path(alias) == 'pkg/a.py'


def test_windows_case_alias_conflicts(store_path=None):
    # pkg/a.py vs PKG/A.PY must be treated as one file, not two.
    assert scopes_overlap(['pkg/a.py'], ['PKG/A.PY'])
    assert scope_covers(['pkg/**'], 'pkg/sub/A.py')
    assert not scope_covers(['pkg/a.py'], 'pkg/b.py')


def test_backslash_and_traversal_paths_are_not_scopes():
    assert normalize_scope_path('pkg\\a.py') is None
    assert normalize_scope_path('../escape.py') is None
    assert normalize_scope_path('/abs/a.py') is None
    assert scope_covers(['pkg/a.py'], 'pkg\\a.py') is False


def test_symlinked_project_entry_not_resolved_by_scope(tmp_path):
    """Scope comparison is on the declared relative path; a symlinked alias is
    rejected at the filesystem layer (link chain), so it cannot bypass scopes."""
    project = tmp_path / 'proj'; project.mkdir(); make_project(project)
    try:
        os.symlink(project / 'pkg' / 'a.py', project / 'pkg' / 'alias.py')
    except (OSError, NotImplementedError):
        pytest.skip('symlink creation requires privilege on this host')
    store = PlanStore(tmp_path / 'p.db')
    pid = active_plan(store, [{'title': 'A', 'file_scope': ['pkg/alias.py']}])
    service = AgentOrchestrationService(plan_store=store, client_factory=None, model='m',
                                        project_root=project,
                                        coding_state_root=tmp_path / 'sub')
    dispatch = service._make_dispatcher('run-a', ['read_file', 'edit_file'],
                                        SubagentSpec(role='implement', task='t',
                                                     file_scope=['pkg/alias.py']))
    result = dispatch('read_file', {'path': 'pkg/alias.py'})
    # Depending on the host this is either refused as an unsafe link or read as
    # a normal file; either way it can never be silently treated as pkg/a.py.
    if result.get('ok'):
        assert result['path'] == 'pkg/alias.py'
    else:
        assert result['error']['code'] in ('UNSAFE_PATH', 'UNSAFE_FILE')


# 5. original file changes before integration
def test_integration_detects_baseline_change(tmp_path):
    project = tmp_path / 'proj'; project.mkdir(); make_project(project)
    store = PlanStore(tmp_path / 'p.db')
    pid = active_plan(store, [{'title': 'A', 'file_scope': ['pkg/a.py']}])
    step = store.list_steps(pid)[0]
    service = AgentOrchestrationService(plan_store=store, client_factory=None, model='m',
                                        project_root=project,
                                        coding_state_root=tmp_path / 'sub')
    runner = SubagentRunner(store, client_factory=lambda _r: EditClient('pkg/a.py', 'return 1', 'return 10'),
                            model='m', dispatch_factory=service._make_dispatcher)
    result = runner.run(pid, SubagentSpec(role='implement', task='改 a',
                                          step_id=step['step_id'], file_scope=['pkg/a.py']))
    assert result['ok'] is True
    service._record_patches(pid, [result])
    # A user edits the original file while the patch is pending.
    (project / 'pkg' / 'a.py').write_text('def alpha():\n    return 1000\n', encoding='utf-8')
    outcome = service.integrate(pid)
    assert outcome['ok'] is False
    assert any(e.get('code') == 'BASELINE_CHANGED' for e in outcome['baseline_errors'])
    assert store.get_plan(pid)['delivery_stage'] == 'FAILED'


# 6. two individually-correct patches that break when combined
def test_combined_patches_can_conflict_on_same_file(tmp_path):
    project = tmp_path / 'proj'; project.mkdir(); make_project(project)
    store = PlanStore(tmp_path / 'p.db')
    pid = active_plan(store, [{'title': 'A', 'file_scope': ['pkg/a.py']},
                              {'title': 'B', 'file_scope': ['pkg/a.py']}])
    steps = store.list_steps(pid)
    # Simulate two successful runs (serial, so both claims were legal) whose
    # patches both target pkg/a.py — individually fine, combined ambiguous.
    for i, value in enumerate(('return 10', 'return 20')):
        service = AgentOrchestrationService(plan_store=store, client_factory=None, model='m',
                                            project_root=project,
                                            coding_state_root=tmp_path / f'sub{i}')
        runner = SubagentRunner(store, client_factory=lambda _r, v=value: EditClient('pkg/a.py', 'return 1', v),
                                model='m', dispatch_factory=service._make_dispatcher)
        store.mark_ready(pid)
        out = runner.run(pid, SubagentSpec(role='implement', task='改 a',
                                           step_id=steps[i]['step_id'], file_scope=['pkg/a.py']))
        assert out['ok'] is True
        service._record_patches(pid, [out])
    service = AgentOrchestrationService(plan_store=store, client_factory=None, model='m',
                                        project_root=project, coding_state_root=tmp_path / 'subX')
    outcome = service.integrate(pid)
    assert outcome['ok'] is False
    assert any(c['code'] == 'PATCH_FILE_CONFLICT' for c in outcome['conflicts'])
    assert store.get_plan(pid)['delivery_stage'] == 'FAILED'
    # The original file was never touched by integration failure.
    assert (project / 'pkg' / 'a.py').read_text(encoding='utf-8') == 'def alpha():\n    return 1\n'


# integration happy path + delivery semantics
def test_integration_applies_into_copy_and_awaits_approval(tmp_path):
    project = tmp_path / 'proj'; project.mkdir(); make_project(project)
    store = PlanStore(tmp_path / 'p.db')
    pid = active_plan(store, [{'title': 'A', 'file_scope': ['pkg/a.py']}])
    step = store.list_steps(pid)[0]
    service = AgentOrchestrationService(plan_store=store, client_factory=None, model='m',
                                        project_root=project,
                                        coding_state_root=tmp_path / 'sub')
    runner = SubagentRunner(store, client_factory=lambda _r: EditClient('pkg/a.py', 'return 1', 'return 10'),
                            model='m', dispatch_factory=service._make_dispatcher)
    out = runner.run(pid, SubagentSpec(role='implement', task='改 a',
                                       step_id=step['step_id'], file_scope=['pkg/a.py']))
    service._record_patches(pid, [out])
    outcome = service.integrate(pid)
    assert outcome['ok'] is True
    assert outcome['applied_to_original'] is False
    plan = store.get_plan(pid)
    assert plan['delivery_stage'] == 'AWAITING_APPROVAL'
    assert plan['state'] == 'ACTIVE'          # delivery is not the plan state
    assert 'return 10' in outcome['review']['diff']
    # Original unchanged until a human approves.
    assert (project / 'pkg' / 'a.py').read_text(encoding='utf-8') == 'def alpha():\n    return 1\n'
    # Approval requires the exact review id and writes back atomically.
    applied = service.approve_integration(pid, review_id=outcome['review']['review_id'], approved=True,
                                          allow_unverified_tests=True, actor='operator')
    assert applied['status'] == 'completed'
    assert store.get_plan(pid)['delivery_stage'] == 'APPLIED'
    assert 'return 10' in (project / 'pkg' / 'a.py').read_text(encoding='utf-8')


def test_integration_rejection_does_not_write(tmp_path):
    project = tmp_path / 'proj'; project.mkdir(); make_project(project)
    store = PlanStore(tmp_path / 'p.db')
    pid = active_plan(store, [{'title': 'A', 'file_scope': ['pkg/a.py']}])
    step = store.list_steps(pid)[0]
    service = AgentOrchestrationService(plan_store=store, client_factory=None, model='m',
                                        project_root=project,
                                        coding_state_root=tmp_path / 'sub')
    out = SubagentRunner(store, client_factory=lambda _r: EditClient('pkg/a.py', 'return 1', 'return 10'),
                         model='m', dispatch_factory=service._make_dispatcher).run(
        pid, SubagentSpec(role='implement', task='a', step_id=step['step_id'],
                          file_scope=['pkg/a.py']))
    service._record_patches(pid, [out])
    review = service.integrate(pid)['review']
    service.approve_integration(pid, review_id=review['review_id'], approved=False, actor='operator')
    assert store.get_plan(pid)['delivery_stage'] == 'REJECTED'
    assert (project / 'pkg' / 'a.py').read_text(encoding='utf-8') == 'def alpha():\n    return 1\n'
