"""Exercise same-file scheduling and patch integration with scripted model calls."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from app.orchestration import AgentOrchestrationService
from app.plans import PlanError, PlanStore
from app.subagents import SubagentRunner, SubagentSpec

SRC = 'def value():\n    return 1\n'


# scripted clients / fixtures
def _tool(cid, name, args):
    return type('T', (), {'id': cid, 'function': type(
        'F', (), {'name': name, 'arguments': json.dumps(args)})()})


def _resp(content, calls, finish='stop'):
    msg = type('M', (), {'content': content, 'tool_calls': calls})()
    return type('R', (), {'choices': [type('C', (), {'message': msg,
                                                     'finish_reason': finish})()]})()


class EditClient:
    """read -> edit (old -> new) -> finish, through the real dispatcher."""

    def __init__(self, path, old, new):
        self.path, self.old, self.new = path, old, new
        self.step = 0
        self.chat = type('C', (), {'completions': self})()

    def create(self, **kw):
        self.step += 1
        if self.step == 1:
            return _resp('', [_tool('r1', 'read_file', {'path': self.path})])
        if self.step == 2:
            for msg in reversed(kw['messages']):
                if msg.get('role') == 'tool':
                    body = json.loads(msg.get('content') or '{}')
                    if body.get('sha256'):
                        return _resp('', [_tool('e1', 'edit_file', {
                            'path': self.path, 'expected_sha256': body['sha256'],
                            'old_string': self.old, 'new_string': self.new})],
                            'tool_calls')
            return _resp('', [_tool('r2', 'read_file', {'path': self.path})],
                         'tool_calls')
        # Newest tool message may be followed by a server-injected hint.
        for msg in reversed(kw['messages']):
            if msg.get('role') == 'tool':
                return _resp(json.dumps({'summary': 'edited',
                                         'files': [self.path]}), None)
        return _resp('', [_tool('r2', 'read_file', {'path': self.path})], 'tool_calls')

    def close(self):
        pass


class Broken:
    """A model client whose transport fails on every call."""

    def __init__(self):
        self.chat = type('C', (), {'completions': self})()

    def create(self, **kw):
        raise RuntimeError('transport down')

    def close(self):
        pass


@pytest.fixture()
def project(tmp_path):
    root = tmp_path / 'proj'
    (root / 'pkg').mkdir(parents=True)
    (root / 'pkg' / 'a.py').write_text(SRC, encoding='utf-8')
    (root / 'pkg' / 'b.py').write_text('def other():\n    return 2\n', encoding='utf-8')
    return root


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _active(store: PlanStore, project: Path, steps: list[dict]) -> str:
    pid = store.create_plan('same-file coordination',
                            limits={'project_root': str(project)})['plan_id']
    for raw in steps:
        store.add_step(pid, title=raw['title'],
                       detail=raw.get('detail', raw['title']),
                       role=raw.get('role', 'implement'),
                       file_scope=raw.get('file_scope', ['pkg/a.py']),
                       completion=raw.get('completion', []),
                       depends_on=raw.get('depends_on', ()))
    store.set_plan_state(pid, 'AWAITING_APPROVAL')
    store.set_plan_state(pid, 'ACTIVE')
    store.mark_ready(pid)
    return pid


def _service(store, project, tmp_path, *, max_concurrent=1, name='sub'):
    return AgentOrchestrationService(plan_store=store, client_factory=None, model='m',
                                     project_root=project,
                                     coding_state_root=tmp_path / name,
                                     max_concurrent=max_concurrent)


def _run(store, service, pid, step_id, client, *, scope, handoff=None,
         foreign=(), budget=None):
    runner = SubagentRunner(store, client_factory=lambda _r: client, model='m',
                            dispatch_factory=service._make_dispatcher)
    return runner.run(pid, SubagentSpec(
        role='implement', task='edit', step_id=step_id, file_scope=list(scope),
        foreign_claims=set(foreign), handoff_from=handoff or {},
        budget=budget or {'max_tool_calls': 8}))


def _first_then_second(project, tmp_path, *, first_new, second_new,
                       first_old='return 1', second_old=None):
    """Run two dependent implement steps on the same file, real path."""
    store = PlanStore(tmp_path / 'p.db')
    pid = _active(store, project, [
        {'title': 'first change', 'detail': 'add first marker',
         'file_scope': ['pkg/a.py']},
        {'title': 'second change', 'detail': 'add second marker',
         'file_scope': ['pkg/a.py']},
    ])
    steps = store.list_steps(pid)
    store.add_dependency(steps[1]['step_id'], steps[0]['step_id'])
    service = _service(store, project, tmp_path)
    first = _run(store, service, pid, steps[0]['step_id'],
                 EditClient('pkg/a.py', first_old, first_new), scope=['pkg/a.py'])
    assert first['ok'] is True, first
    service._record_patches(pid, [first])
    store.mark_ready(pid)
    handoff = service._handoff_for_step(pid, steps[1]['step_id'])
    second = _run(store, service, pid, steps[1]['step_id'],
                  EditClient('pkg/a.py', second_old or first_new, second_new),
                  scope=['pkg/a.py'], handoff=handoff, foreign={'pkg/a.py'})
    assert second['ok'] is True, second
    service._record_patches(pid, [second])
    return store, pid, steps, service, first, second, handoff


# 1. duplicate step: same goal + same file is skipped, never re-executed
def test_duplicate_step_is_skipped_not_re_executed(project, tmp_path):
    store = PlanStore(tmp_path / 'p.db')
    pid = _active(store, project, [
        {'title': 'fix a', 'detail': 'make a correct', 'completion': ['a works'],
         'file_scope': ['pkg/a.py']},
        {'title': 'fix a', 'detail': 'make a correct', 'completion': ['a works'],
         'file_scope': ['pkg/a.py'], 'depends_on': []},
    ])
    steps = store.list_steps(pid)
    store.add_dependency(steps[1]['step_id'], steps[0]['step_id'])
    service = _service(store, project, tmp_path)
    first = _run(store, service, pid, steps[0]['step_id'],
                 EditClient('pkg/a.py', 'return 1', 'return 11'), scope=['pkg/a.py'])
    assert first['ok'] is True
    service._record_patches(pid, [first])
    # Step 2 is the same task on the same file and its ancestor already
    # delivered: it must not be run a second time.
    calls = {'n': 0}

    def factory(_r):
        calls['n'] += 1
        return EditClient('pkg/a.py', 'return 11', 'return 999')

    service.client_factory = factory
    service.orchestrator.runner.client_factory = factory
    outcome = service.run_ready_steps(pid)
    step2 = store.get_step(steps[1]['step_id'])
    assert step2['state'] == 'SKIPPED'
    assert step2['result']['coordination']['reason'] == 'DUPLICATE_OF_COMPLETED_STEP'
    assert step2['result']['coordination']['executed'] is False
    assert calls['n'] == 0
    assert outcome['redundant'] and outcome['redundant'][0]['step_id'] == steps[1]['step_id']
    assert 'return 999' not in (project / 'pkg' / 'a.py').read_text(encoding='utf-8')
    # The coordination keeps an auditable revision record with its reason.
    revisions = store.revisions(pid)
    assert any('duplicate step' in r['reason'] for r in revisions)
    assert store.get_plan(pid)['revision'] >= 2


# 2. different goals on the same file stay two steps and run as a handoff
def test_different_goals_same_file_run_as_serial_handoff(project, tmp_path):
    store, pid, steps, service, first, second, handoff = _first_then_second(
        project, tmp_path,
        first_new='return 1\n# first-marker',
        second_new='return 1\n# first-marker\n# second-marker')
    assert 'pkg/a.py' in handoff
    assert second['result']['patch']['baseline']['pkg/a.py'] == \
        first['result']['patch']['file_meta'][0]['new_sha256']
    assert store.get_step(steps[1]['step_id'])['state'] == 'COMPLETED'
    assert '# second-marker' in second['result']['patch']['diff']


# 3. integration replays the chain, keeps both edits, never writes the project
def test_integration_replays_chain_without_touching_project(project, tmp_path):
    before = (project / 'pkg' / 'a.py').read_bytes()
    store, pid, steps, service, first, second, handoff = _first_then_second(
        project, tmp_path,
        first_new='return 1\n# first-marker',
        second_new='return 1\n# first-marker\n# second-marker')
    outcome = service.integrate(pid)
    assert outcome['ok'] is True, outcome
    diff = outcome['review']['diff']
    assert '# first-marker' in diff and '# second-marker' in diff
    assert outcome['applied_to_original'] is False
    assert (project / 'pkg' / 'a.py').read_bytes() == before
    assert store.get_plan(pid)['delivery_stage'] == 'AWAITING_APPROVAL'


# 4. a stale re-patch of an ancestor's file is blocked by integration
def test_stale_base_rewrite_is_blocked(project, tmp_path):
    store = PlanStore(tmp_path / 'p.db')
    pid = _active(store, project, [
        {'title': 'first', 'detail': 'one', 'file_scope': ['pkg/a.py']},
        {'title': 'second', 'detail': 'two', 'file_scope': ['pkg/a.py']},
    ])
    steps = store.list_steps(pid)
    store.add_dependency(steps[1]['step_id'], steps[0]['step_id'])
    service = _service(store, project, tmp_path)
    first = _run(store, service, pid, steps[0]['step_id'],
                 EditClient('pkg/a.py', 'return 1', 'return 10'), scope=['pkg/a.py'])
    service._record_patches(pid, [first])
    store.mark_ready(pid)
    # Deliberately run WITHOUT the handoff: the successor bases on the original.
    stale = _run(store, service, pid, steps[1]['step_id'],
                 EditClient('pkg/a.py', 'return 1', 'return 20'),
                 scope=['pkg/a.py'])
    assert stale['ok'] is True
    service._record_patches(pid, [stale])
    outcome = service.integrate(pid)
    assert outcome['ok'] is False
    assert any(c['code'] == 'PATCH_FILE_CONFLICT' for c in outcome['conflicts'])
    assert (project / 'pkg' / 'a.py').read_text(encoding='utf-8') == SRC


# 5. dynamic discovery of an overlap is coordinated before the write starts
def test_dynamic_overlap_coordinated_before_write(project, tmp_path):
    store = PlanStore(tmp_path / 'p.db')
    pid = _active(store, project, [
        {'title': 'first', 'detail': 'one', 'file_scope': ['pkg/a.py']},
        {'title': 'second', 'detail': 'two', 'file_scope': ['pkg/a.py']},
    ])
    steps = store.list_steps(pid)
    store.add_dependency(steps[1]['step_id'], steps[0]['step_id'])
    service = _service(store, project, tmp_path)
    first = _run(store, service, pid, steps[0]['step_id'],
                 EditClient('pkg/a.py', 'return 1', 'return 3'), scope=['pkg/a.py'])
    service._record_patches(pid, [first])

    captured = {}

    def factory(_r):
        captured['called'] = True
        return EditClient('pkg/a.py', 'return 3', 'return 4')

    service.client_factory = factory
    service.orchestrator.runner.client_factory = factory
    outcome = service.run_ready_steps(pid)
    runs = [r for r in store.list_runs(pid) if r['role'] == 'implement']
    assert len(runs) == 2
    assert captured.get('called') is True
    assert all(r['state'] == 'COMPLETED' for r in runs)
    # The second write's baseline is the first candidate, not the original.
    ckpts = [c for c in store.code_checkpoints(pid) if c['agent_run_id']]
    assert len(ckpts) == 2
    second_base = ckpts[1]['baseline']['pkg/a.py']
    first_new = [f for f in ckpts[0]['files'] if f['path'] == 'pkg/a.py'][0]['new_sha256']
    assert second_base == first_new
    assert outcome['ran'] == 1


# 5b. an ancestor that already owns the ONLY discovered target is continued,
#     never re-based on the original, via the dynamic resolver
def test_dynamic_resolution_continues_ancestor_candidate(project, tmp_path):
    store = PlanStore(tmp_path / 'p.db')
    pid = _active(store, project, [
        {'title': 'first', 'detail': 'one', 'file_scope': ['pkg/a.py']},
        # The planner names a file that does not exist, so discovery is needed.
        {'title': 'second', 'detail': 'two', 'file_scope': ['pkg/missing.py']},
    ])
    steps = store.list_steps(pid)
    store.add_dependency(steps[1]['step_id'], steps[0]['step_id'])
    service = _service(store, project, tmp_path)
    first = _run(store, service, pid, steps[0]['step_id'],
                 EditClient('pkg/a.py', 'return 1', 'return 3'), scope=['pkg/a.py'])
    service._record_patches(pid, [first])
    store.record_file_evidence(pid, first['agent_run_id'], steps[0]['step_id'],
                               [{'path': 'pkg/a.py', 'tool': 'read_file'}])
    store.mark_ready(pid)

    class DiscoveryClient:
        """Reads the discovered target, then edits the marker the first run added."""
        def __init__(self):
            self.calls = 0
            self.chat = type('C', (), {'completions': self})()

        def _last_tool(self, messages):
            for msg in reversed(messages):
                if msg.get('role') == 'tool':
                    try:
                        return json.loads(msg.get('content') or '{}')
                    except ValueError:
                        return {}
            return {}

        def create(self, **kw):
            self.calls += 1
            body = self._last_tool(kw['messages'])
            if not body:
                return _resp('', [_tool('r1', 'read_file', {'path': 'pkg/a.py'})],
                             'tool_calls')
            if body.get('sha256'):
                return _resp('', [_tool('e1', 'edit_file', {
                    'path': 'pkg/a.py', 'expected_sha256': body['sha256'],
                    'old_string': 'return 3', 'new_string': 'return 4'})], 'tool_calls')
            return _resp(json.dumps({'summary': 'edited', 'files': ['pkg/a.py']}), None)

        def close(self):
            pass

    client = DiscoveryClient()
    service.client_factory = lambda _r: client
    service.orchestrator.runner.client_factory = lambda _r: client
    service.run_ready_steps(pid)
    ckpts = [c for c in store.code_checkpoints(pid) if c['agent_run_id']]
    assert len(ckpts) == 2, ckpts
    first_new = [f for f in ckpts[0]['files'] if f['path'] == 'pkg/a.py'][0]['new_sha256']
    # Step 2 based on step 1's candidate, NOT on the original file.
    assert ckpts[1]['baseline']['pkg/a.py'] == first_new
    outcome = service.integrate(pid)
    assert outcome['ok'] is True, outcome
    # The final candidate contains BOTH edits: the chain was replayed in order.
    assert '+    return 4' in outcome['review']['diff']
    from app.coding import CodingSession
    replay = CodingSession.reopen(project, Path(outcome['state_dir']))
    assert 'return 4' in replay.snapshots['pkg/a.py'].current.decode('utf-8')


# 6. a live writer blocks the other contender; the waiter stays runnable
def test_live_write_claim_defers_other_contender(project, tmp_path):
    store = PlanStore(tmp_path / 'p.db')
    pid = _active(store, project, [
        {'title': 'live writer', 'detail': 'x', 'file_scope': ['pkg/a.py']},
        {'title': 'contender', 'detail': 'y', 'file_scope': ['pkg/a.py']},
    ])
    steps = store.list_steps(pid)
    # Simulate step 1 already running and holding the file.
    store.claim_step(steps[0]['step_id'], 'run-live')
    store.acquire_write_scope(pid, steps[0]['step_id'], 'run-live', ['pkg/a.py'])
    service = _service(store, project, tmp_path)
    outcome = service.run_ready_steps(pid)
    assert outcome['ran'] == 0
    assert store.get_step(steps[1]['step_id'])['state'] == 'READY'
    assert any(d['reason'] == 'LIVE_WRITE_CLAIM' for d in outcome['deferred_steps'])
    # Nothing was stolen or force-merged; exactly one claim is active.
    assert len(store.active_write_scopes(pid)) == 1


def test_contender_runs_after_writer_releases(project, tmp_path):
    store = PlanStore(tmp_path / 'p.db')
    pid = _active(store, project, [
        {'title': 'live writer', 'detail': 'x', 'file_scope': ['pkg/a.py']},
        {'title': 'contender', 'detail': 'y', 'file_scope': ['pkg/a.py']},
    ])
    steps = store.list_steps(pid)
    store.claim_step(steps[0]['step_id'], 'run-live')
    store.acquire_write_scope(pid, steps[0]['step_id'], 'run-live', ['pkg/a.py'])
    service = _service(store, project, tmp_path)
    service.run_ready_steps(pid)
    store.release_write_scope(pid, 'run-live')
    store.finish_step(steps[0]['step_id'], 'COMPLETED',
                      result={'summary': 'live writer finished'})
    service.run_ready_steps(pid)
    active = store.active_write_scopes(pid)
    assert len(active) <= 1


# 7. step 2 fails: the first valid patch survives with its failure on record
def test_second_failure_preserves_first_patch(project, tmp_path):
    store = PlanStore(tmp_path / 'p.db')
    pid = _active(store, project, [
        {'title': 'good first', 'detail': 'one', 'file_scope': ['pkg/a.py']},
        {'title': 'bad second', 'detail': 'two', 'file_scope': ['pkg/a.py']},
    ])
    steps = store.list_steps(pid)
    store.add_dependency(steps[1]['step_id'], steps[0]['step_id'])
    service = _service(store, project, tmp_path)
    first = _run(store, service, pid, steps[0]['step_id'],
                 EditClient('pkg/a.py', 'return 1', 'return 7'), scope=['pkg/a.py'])
    service._record_patches(pid, [first])
    store.mark_ready(pid)
    bad = _run(store, service, pid, steps[1]['step_id'], Broken(),
               scope=['pkg/a.py'],
               handoff=service._handoff_for_step(pid, steps[1]['step_id']),
               foreign={'pkg/a.py'})
    assert bad['ok'] is False
    assert store.get_step(steps[1]['step_id'])['state'] == 'FAILED'
    checkpoints = [c for c in store.code_checkpoints(pid) if c['agent_run_id']]
    assert len(checkpoints) == 1
    assert checkpoints[0]['agent_run_id'] == first['agent_run_id']


# 8. plan revision conflicts are refused; coordination does not bump revision
def test_plan_revision_conflict_rejected(project, tmp_path):
    store = PlanStore(tmp_path / 'p.db')
    pid = _active(store, project, [
        {'title': 'x', 'file_scope': ['pkg/a.py']},
        {'title': 'y', 'file_scope': ['pkg/b.py']},
    ])
    plan = store.get_plan(pid)
    store.revise_plan(pid, 'manual', expected_revision=plan['revision'])
    with pytest.raises(PlanError) as exc:
        store.revise_plan(pid, 'stale', expected_revision=plan['revision'])
    assert exc.value.code == 'REVISION_CONFLICT'
    steps = store.list_steps(pid)
    before = store.get_plan(pid)['revision']
    assert store.add_dependency(steps[1]['step_id'], steps[0]['step_id']) is True
    assert store.add_dependency(steps[1]['step_id'], steps[0]['step_id']) is False
    assert store.get_plan(pid)['revision'] == before
    assert store.get_step(steps[1]['step_id'])['file_scope'] == ['pkg/b.py']


# 9. the handoff never widens permission to other files
def test_handoff_does_not_expand_authorised_scope(project, tmp_path):
    store = PlanStore(tmp_path / 'p.db')
    pid = _active(store, project, [
        {'title': 'first', 'file_scope': ['pkg/a.py']},
        {'title': 'second', 'file_scope': ['pkg/a.py']},
    ])
    steps = store.list_steps(pid)
    store.add_dependency(steps[1]['step_id'], steps[0]['step_id'])
    service = _service(store, project, tmp_path)
    first = _run(store, service, pid, steps[0]['step_id'],
                 EditClient('pkg/a.py', 'return 1', 'return 5'), scope=['pkg/a.py'])
    service._record_patches(pid, [first])
    handoff = service._handoff_for_step(pid, steps[1]['step_id'])
    out = _run(store, service, pid, steps[1]['step_id'],
               EditClient('pkg/b.py', 'return 2', 'return 22'),
               scope=['pkg/a.py'], handoff=handoff, foreign={'pkg/a.py'})
    assert out['ok'] is False
    run = store.get_run(out['agent_run_id'])
    assert 'OUT_OF_SCOPE' in json.dumps(run['result'], ensure_ascii=False)


# 10. restart releases claims: no stale owner, no duplicate execution
def test_restart_releases_handoff_claims(project, tmp_path):
    store = PlanStore(tmp_path / 'p.db')
    pid = _active(store, project, [
        {'title': 'one', 'file_scope': ['pkg/a.py']},
        {'title': 'two', 'file_scope': ['pkg/a.py']},
    ])
    steps = store.list_steps(pid)
    store.claim_step(steps[0]['step_id'], 'run-live')
    # A recoverable interrupted run needs a real run record; without one the
    # claim and step still must be released, never re-executed silently.
    run = store.create_run(pid, role='implement', task='live',
                           step_id=steps[0]['step_id'])
    store.set_run_state(run['agent_run_id'], 'STARTING')
    store.set_run_state(run['agent_run_id'], 'RUNNING')
    store.acquire_write_scope(pid, steps[0]['step_id'],
                              run['agent_run_id'], ['pkg/a.py'])
    outcome = store.recover_after_restart(pid)
    assert run['agent_run_id'] in outcome['interrupted_runs']
    assert steps[0]['step_id'] in outcome['released_steps']
    assert store.active_write_scopes(pid) == []
    assert store.claimed_write_paths(pid) == set()
    assert store.get_step(steps[0]['step_id'])['state'] == 'READY'


# 11. the user's project is byte-identical after a full coordinated run
def test_original_project_untouched_end_to_end(project, tmp_path):
    before = {p: _sha((project / p).read_bytes()) for p in ('pkg/a.py', 'pkg/b.py')}
    store, pid, steps, service, first, second, handoff = _first_then_second(
        project, tmp_path,
        first_new='return 1\n# alpha',
        second_new='return 1\n# alpha\n# beta')
    outcome = service.integrate(pid)
    assert outcome['ok'] is True
    assert outcome['applied_to_original'] is False
    after = {p: _sha((project / p).read_bytes()) for p in ('pkg/a.py', 'pkg/b.py')}
    assert before == after


# 12. final integration still requires a human approval to write back
def test_integration_requires_manual_approval(project, tmp_path):
    store = PlanStore(tmp_path / 'p.db')
    pid = _active(store, project, [{'title': 'one', 'file_scope': ['pkg/a.py']}])
    step = store.list_steps(pid)[0]
    service = _service(store, project, tmp_path)
    out = _run(store, service, pid, step['step_id'],
               EditClient('pkg/a.py', 'return 1', 'return 6'), scope=['pkg/a.py'])
    service._record_patches(pid, [out])
    review = service.integrate(pid)['review']
    assert store.get_plan(pid)['delivery_stage'] == 'AWAITING_APPROVAL'
    assert 'return 6' not in (project / 'pkg' / 'a.py').read_text(encoding='utf-8')
    applied = service.approve_integration(pid, review_id=review['review_id'],
                                          approved=True, allow_unverified_tests=True,
                                          actor='operator')
    assert applied['status'] == 'completed'
    assert 'return 6' in (project / 'pkg' / 'a.py').read_text(encoding='utf-8')


# 13. same-file pair with NO DAG ordering is never auto-merged, even when the
#     hashes happen to chain (path/hash facts alone are not permission)
def test_unordered_same_file_patches_are_not_merged(project, tmp_path):
    store = PlanStore(tmp_path / 'p.db')
    pid = _active(store, project, [
        {'title': 'branch a', 'detail': 'a', 'file_scope': ['pkg/a.py']},
        {'title': 'branch b', 'detail': 'b', 'file_scope': ['pkg/a.py']},
    ])
    steps = store.list_steps(pid)
    base = _sha(SRC.encode())
    store.save_code_checkpoint(
        pid, agent_run_id='run-a', baseline={'pkg/a.py': base},
        files=[{'path': 'pkg/a.py', 'original_sha256': base,
                'new_sha256': 'a' * 64, 'operation': 'edit'}],
        work_copy=str(tmp_path))
    store.save_code_checkpoint(
        pid, agent_run_id='run-b', baseline={'pkg/a.py': base},
        files=[{'path': 'pkg/a.py', 'original_sha256': base,
                'new_sha256': 'b' * 64, 'operation': 'edit'}],
        work_copy=str(tmp_path))
    store.record_file_candidates(pid, step_id=steps[0]['step_id'],
                                 agent_run_id='run-a', work_copy=str(tmp_path),
                                 files=[{'path': 'pkg/a.py', 'operation': 'edit',
                                         'original_sha256': base,
                                         'new_sha256': 'a' * 64}])
    store.record_file_candidates(pid, step_id=steps[1]['step_id'],
                                 agent_run_id='run-b', work_copy=str(tmp_path),
                                 files=[{'path': 'pkg/a.py', 'operation': 'edit',
                                         'original_sha256': 'a' * 64,
                                         'new_sha256': 'b' * 64}])
    service = _service(store, project, tmp_path)
    outcome = service.integrate(pid)
    assert outcome['ok'] is False
    conflict = outcome['conflicts'][0]
    assert conflict['code'] == 'PATCH_FILE_CONFLICT'
    assert conflict['classification'] == 'UNORDERED_SAME_FILE'
    assert outcome['preserved_patches']
    assert (project / 'pkg' / 'a.py').read_text(encoding='utf-8') == SRC


# 14. a DAG successor based on the ORIGINAL is a stale rewrite: refused, never
#     silently re-based or last-writer-won
def test_broken_handoff_chain_refused(project, tmp_path):
    store = PlanStore(tmp_path / 'p.db')
    pid = _active(store, project, [
        {'title': 'one', 'detail': 'one', 'file_scope': ['pkg/a.py']},
        {'title': 'two', 'detail': 'two', 'file_scope': ['pkg/a.py']},
    ])
    steps = store.list_steps(pid)
    store.add_dependency(steps[1]['step_id'], steps[0]['step_id'])
    base = _sha(SRC.encode())
    for run, new in (('run-a', '1' * 64), ('run-b', '2' * 64)):
        store.save_code_checkpoint(
            pid, agent_run_id=run, baseline={'pkg/a.py': base},
            files=[{'path': 'pkg/a.py', 'original_sha256': base,
                    'new_sha256': new, 'operation': 'edit'}],
            work_copy=str(tmp_path))
    store.record_file_candidates(pid, step_id=steps[0]['step_id'],
                                 agent_run_id='run-a', work_copy=str(tmp_path),
                                 files=[{'path': 'pkg/a.py', 'operation': 'edit',
                                         'original_sha256': base,
                                         'new_sha256': '1' * 64}])
    store.record_file_candidates(pid, step_id=steps[1]['step_id'],
                                 agent_run_id='run-b', work_copy=str(tmp_path),
                                 files=[{'path': 'pkg/a.py', 'operation': 'edit',
                                         'original_sha256': base,
                                         'new_sha256': '2' * 64}])
    service = _service(store, project, tmp_path)
    assert 'pkg/a.py' not in service._handoff_for_step(pid, steps[1]['step_id'])
    outcome = service.integrate(pid)
    assert outcome['ok'] is False
    assert outcome['conflicts'][0]['classification'] == 'STALE_BASE_REWRITE'
    assert outcome['conflicts'][0]['kept_run'] == 'run-a'


# 15. a step that depends on an ancestor but targets a DIFFERENT file is not
#     blocked by the ancestor's ownership of another file
def test_unrelated_file_not_blocked_by_ancestor(project, tmp_path):
    store = PlanStore(tmp_path / 'p.db')
    pid = _active(store, project, [
        {'title': 'one', 'detail': 'one', 'file_scope': ['pkg/a.py']},
        {'title': 'two', 'detail': 'two', 'file_scope': ['pkg/b.py']},
    ])
    steps = store.list_steps(pid)
    store.add_dependency(steps[1]['step_id'], steps[0]['step_id'])
    service = _service(store, project, tmp_path)
    first = _run(store, service, pid, steps[0]['step_id'],
                 EditClient('pkg/a.py', 'return 1', 'return 30'), scope=['pkg/a.py'])
    service._record_patches(pid, [first])
    client = EditClient('pkg/b.py', 'return 2', 'return 20')
    service.client_factory = lambda _r: client
    service.orchestrator.runner.client_factory = lambda _r: client
    outcome = service.run_ready_steps(pid)
    assert outcome['ran'] == 1
    assert store.get_step(steps[1]['step_id'])['state'] == 'COMPLETED'
    assert not outcome['deferred_steps']


# 16. worktree-mode integration starts from HEAD and still proves baselines
def _git(cwd, *args):
    import subprocess
    proc = subprocess.run(['git', '-C', str(cwd), *args], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def test_worktree_mode_integration_uses_head_baseline(tmp_path):
    root = tmp_path / 'repo'
    root.mkdir()
    _git(root, 'init', '-q')
    _git(root, 'config', 'user.email', 'test@example.invalid')
    _git(root, 'config', 'user.name', 'Test')
    (root / 'pkg').mkdir()
    (root / 'pkg' / 'a.py').write_text(SRC, encoding='utf-8')
    _git(root, 'add', '.')
    _git(root, 'commit', '-q', '-m', 'initial')
    head_before = _git(root, 'rev-parse', 'HEAD')
    store = PlanStore(tmp_path / 'p.db')
    pid = _active(store, root, [{'title': 'one', 'file_scope': ['pkg/a.py']}])
    step = store.list_steps(pid)[0]
    service = AgentOrchestrationService(
        plan_store=store, client_factory=None, model='m', project_root=root,
        coding_state_root=tmp_path / 'sub', worktree_mode=True,
        worktree_root=tmp_path / 'wts')
    out = _run(store, service, pid, step['step_id'],
               EditClient('pkg/a.py', 'return 1', 'return 12'), scope=['pkg/a.py'])
    assert out['ok'] is True, out
    service._record_patches(pid, [out])
    result = service.integrate(pid)
    assert result['ok'] is True, result
    assert '+    return 12' in result['review']['diff']
    # User's repository is exactly where it started.
    assert _git(root, 'rev-parse', 'HEAD') == head_before
    assert (root / 'pkg' / 'a.py').read_text(encoding='utf-8') == SRC
    assert _git(root, 'status', '--porcelain=v1') == ''
