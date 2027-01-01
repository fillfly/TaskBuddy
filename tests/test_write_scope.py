"""evidence-based dynamic write-scope resolution.

All tests use a synthetic multi-file project. None encode pathspec's real
filenames, functions or expected patch.
"""
from __future__ import annotations

import hashlib
import json

import pytest

from app.orchestration import AgentOrchestrationService, _evidence_from_tool
from app.plans import PlanError, PlanStore, scope_covers
from app.subagents import SubagentRunner, SubagentSpec


def _t(cid, name, args):
    return type('T', (), {'id': cid, 'function': type(
        'F', (), {'name': name, 'arguments': json.dumps(args)})()})


def _r(content, calls, finish='stop'):
    msg = type('M', (), {'content': content, 'tool_calls': calls})()
    return type('R', (), {'choices': [type('C', (), {'message': msg,
                                                     'finish_reason': finish})()]})()


@pytest.fixture()
def project(tmp_path):
    root = tmp_path / 'proj'
    (root / 'pkg').mkdir(parents=True)
    (root / 'pkg' / 'a.py').write_text('def f(x):\n    return x - 1\n', encoding='utf-8')
    (root / 'pkg' / 'b.py').write_text('def g():\n    return 1\n', encoding='utf-8')
    (root / 'other').mkdir()
    (root / 'other' / 'c.py').write_text('def h():\n    return 2\n', encoding='utf-8')
    return root


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _setup(tmp_path, project, scope, *, evidence_paths=None, writable_roots=None):
    store = PlanStore(tmp_path / 'p.db')
    pid = store.create_plan('g', limits={'project_root': str(project)})['plan_id']
    step = store.add_step(pid, title='fix', role='implement', file_scope=scope)
    store.set_plan_state(pid, 'AWAITING_APPROVAL')
    store.set_plan_state(pid, 'ACTIVE')
    store.mark_ready(pid)
    svc = AgentOrchestrationService(plan_store=store, client_factory=None, model='m',
                                    project_root=project, coding_state_root=tmp_path / 'sub')
    return store, pid, step, svc


def _run(store, svc, pid, step, client, *, scope, evidence=None, roots=None,
         project=None, budget=None):
    runner = SubagentRunner(store, client_factory=lambda _r: client, model='m',
                            dispatch_factory=svc._make_dispatcher)
    return runner.run(pid, SubagentSpec(
        role='implement', task='fix', step_id=step['step_id'], file_scope=list(scope),
        evidence_paths=list(evidence or []), writable_roots=list(roots or []),
        project_root=str(project) if project else None, budget=budget or {}))


class EvidenceEdits:
    """Reads a real evidence file, then edits it; decision ends exploration."""

    def __init__(self, target, old='x - 1', new='x + 1'):
        self.target, self.old, self.new = target, old, new
        self.calls = 0
        self.decision_turns = 0
        self.chat = type('C', (), {'completions': self})()

    def create(self, **kw):
        self.calls += 1
        if not kw.get('tools'):
            self.decision_turns += 1
            return _r(json.dumps({'decision': 'IMPLEMENT', 'plan': 'edit',
                                  'files': [self.target], 'missing': []}), None)
        last = kw['messages'][-1]
        if last.get('role') == 'tool':
            body = json.loads(last['content'])
            if body.get('sha256'):
                return _r('', [_t(f'e{self.calls}', 'edit_file', {
                    'path': self.target, 'expected_sha256': body['sha256'],
                    'old_string': self.old, 'new_string': self.new})], 'tool_calls')
        return _r('', [_t(f'r{self.calls}', 'read_file', {'path': self.target})],
                  'tool_calls')

    def close(self):
        pass


# 1. Planner invents a file; the real file is found via evidence and becomes
#    an allowed write target (dynamic grant), producing a real diff.
def test_planner_fake_explore_real_dynamic_grant(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project, ['src/pkg/does_not_exist.py'])
    store.record_file_evidence(pid, 'explore-run', 'explore-step',
                               [{'path': 'pkg/a.py', 'sha256': _sha(project / 'pkg' / 'a.py'),
                                 'tool': 'read_file'}])
    client = EvidenceEdits('pkg/a.py')
    out = _run(store, svc, pid, step, client, scope=['src/pkg/does_not_exist.py'],
               evidence=['pkg/a.py'], roots=[str(project)], project=project,
               budget={'max_tool_calls': 12})
    assert out['ok'] is True, out
    assert out['result']['touched_paths'] == ['pkg/a.py']
    assert out['result']['patch']['diff'].strip()
    adj = out['result'].get('scope_adjustment')
    assert adj and 'pkg/a.py' in adj['granted']


# 2. Explore returns files=[] but the server kept a real read evidence record;
#    the implementer still gets a valid target from that evidence.
def test_empty_explore_but_evidence_present(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project, ['src/fake.py'])
    store.record_file_evidence(pid, 'explore-run', 'explore-step',
                               [{'path': 'pkg/b.py', 'sha256': _sha(project / 'pkg' / 'b.py'),
                                 'tool': 'read_file'}])
    client = EvidenceEdits('pkg/b.py', 'return 1', 'return 11')
    out = _run(store, svc, pid, step, client, scope=['src/fake.py'],
               evidence=['pkg/b.py'], roots=[str(project)], project=project,
               budget={'max_tool_calls': 12})
    assert out['ok'] is True, out
    assert out['result']['touched_paths'] == ['pkg/b.py']


# 3. Planner and discovered file disagree; the resolved target is the real one.
def test_planner_disagrees_with_discovery(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project, ['pkg/b.py'])
    store.record_file_evidence(pid, 'explore-run', 'explore-step',
                               [{'path': 'pkg/a.py', 'sha256': _sha(project / 'pkg' / 'a.py'),
                                 'tool': 'read_file'}])
    client = EvidenceEdits('pkg/a.py')
    out = _run(store, svc, pid, step, client, scope=['pkg/b.py'],
               evidence=['pkg/a.py'], roots=[str(project)], project=project,
               budget={'max_tool_calls': 12})
    # pkg/b.py exists, so it is the initial granted scope; a.py is added by
    # evidence only if writable_roots authorises the project.
    assert out['ok'] is True, out
    assert out['result']['touched_paths'] == ['pkg/a.py']


# 4. Real file lies OUTSIDE the user-authorised roots → not granted.
def test_file_outside_authorised_roots_blocked(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project, ['src/fake.py'])
    # User authorised ONLY pkg/, not other/.
    client = EvidenceEdits('other/c.py', 'return 2', 'return 22')
    out = _run(store, svc, pid, step, client, scope=['src/fake.py'],
               evidence=['other/c.py'], roots=['pkg'], project=project,
               budget={'max_tool_calls': 10})
    assert out['ok'] is False
    res = store.get_run(out['agent_run_id'])['result']
    assert res.get('scope_adjustment') is None
    assert not res.get('touched_paths')


# 5. The file exists, but reading it is NOT write permission.
def test_existence_is_not_permission(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project, ['pkg/a.py'])
    store.record_file_evidence(pid, 'explore-run', 'explore-step',
                               [{'path': 'other/c.py', 'sha256': _sha(project / 'other' / 'c.py'),
                                 'tool': 'read_file'}])
    # No writable roots and only pkg/a.py granted → other/c.py must be refused.
    client = EvidenceEdits('other/c.py', 'return 2', 'return 22')
    out = _run(store, svc, pid, step, client, scope=['pkg/a.py'],
               evidence=['other/c.py'], roots=[], project=project,
               budget={'max_tool_calls': 10})
    assert out['ok'] is False
    res = store.get_run(out['agent_run_id'])['result']
    assert res.get('scope_adjustment') is None


# 6. Dynamic adjustment re-issues the atomic claim (scope grows, audited).
def test_dynamic_adjustment_reissues_claim(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project, ['pkg/a.py'])
    claim = store.acquire_write_scope(pid, step['step_id'], 'run-x', ['pkg/a.py'])
    store.record_file_evidence(pid, 'explore-run', 'explore-step',
                               [{'path': 'pkg/b.py', 'sha256': _sha(project / 'pkg' / 'b.py'),
                                 'tool': 'read_file'}])
    runner = SubagentRunner(store, client_factory=None, model='m',
                            dispatch_factory=lambda *a: (lambda n, x: {'ok': False}))
    spec = SubagentSpec(role='implement', task='fix', step_id=step['step_id'],
                        file_scope=['pkg/a.py'], writable_roots=[str(project)],
                        project_root=str(project))
    adj = runner._dynamic_scope_adjustment(
        store.get_plan(pid), spec, 'run-x', None,
        type('D', (), {'facts': {}})(), project)
    assert adj is not None
    active = store.active_write_scopes(pid)
    assert any(scope_covers(c['scope'], 'pkg/b.py') for c in active)
    events = [e['kind'] for e in store.events(pid)]
    assert 'WRITE_SCOPE_UPDATED' in events


# 7. Two implement agents competing for one file: only the claim owner wins.
def test_two_agents_compete_for_same_file(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project, ['pkg/a.py'])
    step2 = store.add_step(pid, title='fix2', role='implement', file_scope=['pkg/a.py'],
                           allow_active=True)
    store.acquire_write_scope(pid, step['step_id'], 'run-a', ['pkg/a.py'])
    with pytest.raises(PlanError) as exc:
        store.acquire_write_scope(pid, step2['step_id'], 'run-b', ['pkg/a.py'])
    assert exc.value.code == 'WRITE_SCOPE_CONFLICT'


# 8. Windows path aliasing / traversal / symlink cannot bypass authorisation.
@pytest.mark.parametrize('bad', ['../pkg/a.py', '/abs/pkg/a.py', 'pkg\\a.py',
                                 'C:/pkg/a.py', 'pkg/../../a.py'])
def test_unsafe_paths_cannot_resolve(project, tmp_path, bad):
    from app.plans import normalize_scope_path
    assert normalize_scope_path(bad) is None
    store, pid, step, svc = _setup(tmp_path, project, ['pkg/a.py'])
    store.record_file_evidence(pid, 'explore-run', 'explore-step',
                               [{'path': bad, 'tool': 'read_file'}])
    # Evidence with an unsafe path is filtered at record time.
    assert all(ev['path'] != bad for ev in store.file_evidence(pid))


# 9. Version changed since evidence was recorded → refuse to grant.
def test_stale_version_refused(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project, ['src/fake.py'])
    stale = hashlib.sha256(b'old contents').hexdigest()
    store.record_file_evidence(pid, 'explore-run', 'explore-step',
                               [{'path': 'pkg/a.py', 'sha256': stale, 'tool': 'read_file'}])
    runner = SubagentRunner(store, client_factory=None, model='m',
                            dispatch_factory=lambda *a: (lambda n, x: {'ok': False}))
    spec = SubagentSpec(role='implement', task='fix', step_id=step['step_id'],
                        file_scope=['src/fake.py'], writable_roots=[str(project)],
                        project_root=str(project))
    adj = runner._dynamic_scope_adjustment(
        store.get_plan(pid), spec, 'run-x', None,
        type('D', (), {'facts': {}})(), project)
    assert adj is None


# 10. A legitimate real target gets a valid scope and produces a non-empty diff.
def test_legit_target_produces_diff(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project, ['pkg/a.py'])
    client = EvidenceEdits('pkg/a.py')
    out = _run(store, svc, pid, step, client, scope=['pkg/a.py'], project=project,
               budget={'max_tool_calls': 8})
    assert out['ok'] is True, out
    assert out['result']['delivery_status'] == 'PATCH_PRODUCED'
    assert '+    return x + 1' in out['result']['patch']['diff']


# 11. An existing valid patch is not wrongly blocked by the resolver.
def test_existing_valid_patch_not_blocked(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project, ['pkg/a.py'])
    store.record_file_evidence(pid, 'explore-run', 'explore-step',
                               [{'path': 'pkg/b.py', 'sha256': _sha(project / 'pkg' / 'b.py'),
                                 'tool': 'read_file'}])
    client = EvidenceEdits('pkg/a.py')
    out = _run(store, svc, pid, step, client, scope=['pkg/a.py'],
               evidence=['pkg/b.py'], roots=[str(project)], project=project,
               budget={'max_tool_calls': 8})
    assert out['ok'] is True, out
    assert out['result']['touched_paths'] == ['pkg/a.py']


# 12. No matching target at all → UNRESOLVABLE_WRITE_SCOPE before a run starts.
def test_no_target_is_unresolvable(tmp_path):
    root = tmp_path / 'proj'
    (root / 'pkg').mkdir(parents=True)
    (root / 'pkg' / 'a.py').write_text('x = 1\n', encoding='utf-8')
    store = PlanStore(tmp_path / 'p.db')
    pid = store.create_plan('g', limits={'project_root': str(root)})['plan_id']
    step = store.add_step(pid, title='fix', role='implement',
                          file_scope=['src/nope/does_not_exist.py'])
    store.set_plan_state(pid, 'AWAITING_APPROVAL')
    store.set_plan_state(pid, 'ACTIVE')
    store.mark_ready(pid)
    svc = AgentOrchestrationService(plan_store=store, client_factory=None, model='m',
                                    project_root=root, coding_state_root=tmp_path / 'sub')
    out = svc.run_ready_steps(pid)
    assert out['ran'] == 0
    assert 'UNRESOLVABLE_WRITE_SCOPE' in (store.get_step(step['step_id'])['error'] or '')


# 14. Two steps must never both write one file (patch conflict is unmergeable).
def test_second_step_cannot_rewrite_owned_file(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project, ['pkg/a.py'])
    # Step 1 already produced a patch for pkg/a.py.
    store.claim_step(step['step_id'], 'run-a')
    store.finish_step(step['step_id'], 'COMPLETED',
                      result={'patch': {'files': ['pkg/a.py'], 'diff': 'x'}})
    step2 = store.add_step(pid, title='fix2', role='implement',
                           file_scope=['pkg/a.py'], allow_active=True)
    store.mark_ready(pid)
    # The dispatcher refuses a second write to the owned file.
    dispatch = svc._make_dispatcher('run-b', ['read_file', 'edit_file'],
                                    SubagentSpec(role='implement', task='t',
                                                 file_scope=['pkg/a.py'],
                                                 foreign_claims={'pkg/a.py'}))
    out = dispatch('edit_file', {'path': 'pkg/a.py', 'expected_sha256': 'x',
                                 'old_string': 'a', 'new_string': 'b'})
    assert out['ok'] is False
    assert out['error']['code'] == 'OWNED_BY_OTHER_STEP'


# 15. A dynamic adjustment never grants a file another step already owns.
def test_dynamic_adjustment_skips_foreign_claims(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project, ['src/fake.py'])
    claim = store.acquire_write_scope(pid, step['step_id'], 'run-x', ['src/fake.py'])
    store.record_file_evidence(pid, 'explore-run', 'explore-step',
                               [{'path': 'pkg/a.py', 'sha256': _sha(project / 'pkg' / 'a.py'),
                                 'tool': 'read_file'},
                                {'path': 'pkg/b.py', 'sha256': _sha(project / 'pkg' / 'b.py'),
                                 'tool': 'read_file'}])
    runner = SubagentRunner(store, client_factory=None, model='m',
                            dispatch_factory=lambda *a: (lambda n, x: {'ok': False}))
    spec = SubagentSpec(role='implement', task='fix', step_id=step['step_id'],
                        file_scope=['src/fake.py'], writable_roots=[str(project)],
                        project_root=str(project), foreign_claims={'pkg/a.py'})
    adj = runner._dynamic_scope_adjustment(
        store.get_plan(pid), spec, 'run-x', None,
        type('D', (), {'facts': {}})(), project)
    assert adj is not None
    added = {c['path'] for c in adj['evidence']}
    assert 'pkg/a.py' not in added
    assert 'pkg/b.py' in added
    assert not any(scope_covers(adj['granted'], p) and p == 'pkg/a.py'
                   for p in adj['added'])
    facts = _evidence_from_tool('read_file', {'path': 'pkg/a.py', 'sha256': 'abc',
                                              'start_line': 1, 'end_line': 10})
    assert facts and facts[0]['path'] == 'pkg/a.py'
    assert _evidence_from_tool('read_file', {'path': '../evil.py'}) == []
    # Enumeration-only tools (glob/repo_map) are NOT evidence of a fix target.
    assert _evidence_from_tool('glob_files', {'files': ['pkg/a.py', '../x']}) == []
    assert _evidence_from_tool('repo_map', {'modules': [{'path': 'pkg/a.py'}]}) == []
    assert _evidence_from_tool('grep_code', {'matches': [{'path': 'pkg/b.py', 'line': 3}]})[0]['path'] == 'pkg/b.py'
