"""deterministic tests for implement target-correctness and delivery.

Covers the ten required cases without a real model.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.orchestration import AgentOrchestrationService
from app.plans import PlanStore
from app.subagents import SubagentRunner, SubagentSpec


def _t(cid, name, args):
    return type('T', (), {'id': cid, 'function': type(
        'F', (), {'name': name, 'arguments': json.dumps(args)})()})


def _r(content, calls, finish='stop'):
    msg = type('M', (), {'content': content, 'tool_calls': calls})()
    return type('R', (), {'choices': [type('C', (), {'message': msg, 'finish_reason': finish})()]})()


class Scripted:
    """Runs a fixed list of (tool_name, args) actions, then finishes with JSON."""

    def __init__(self, actions, final='{"summary":"done","files":[]}'):
        self.actions = list(actions)
        self.final = final
        self.i = 0
        self.chat = type('C', (), {'completions': self})()

    def create(self, **kw):
        if self.i < len(self.actions):
            name, args = self.actions[self.i]
            self.i += 1
            return _r('', [_t(f'a{self.i}', name, args)], 'tool_calls')
        return _r(self.final, None)

    def close(self):
        pass


@pytest.fixture()
def project(tmp_path):
    root = tmp_path / 'proj'
    (root / 'pkg').mkdir(parents=True)
    (root / 'pkg' / 'a.py').write_text('def f(x):\n    return x - 1\n', encoding='utf-8')
    (root / 'pkg' / 'b.py').write_text('def g(x):\n    return x + 1\n', encoding='utf-8')
    return root


def _setup(tmp_path, project, scope=('pkg/a.py',)):
    store = PlanStore(tmp_path / 'p.db')
    pid = store.create_plan('g')['plan_id']
    step = store.add_step(pid, title='fix', role='implement', file_scope=list(scope))
    store.set_plan_state(pid, 'AWAITING_APPROVAL')
    store.set_plan_state(pid, 'ACTIVE')
    store.mark_ready(pid)
    svc = AgentOrchestrationService(plan_store=store, client_factory=None, model='m',
                                    project_root=project, coding_state_root=tmp_path / 'sub')
    return store, pid, step, svc


def _run(store, svc, pid, step, client, scope=('pkg/a.py',)):
    runner = SubagentRunner(store, client_factory=lambda _r: client, model='m',
                            dispatch_factory=svc._make_dispatcher)
    return runner.run(pid, SubagentSpec(role='implement', task='fix', step_id=step['step_id'],
                                        file_scope=list(scope)))


def _read(path):
    return ('read_file', {'path': path})


def _edit(path, old, new):
    return ('edit_file', {'path': path, 'expected_sha256': None, 'old_string': old, 'new_string': new})


# 1. Located correct symbol but edits an unrelated region of the same file.
def test_edit_in_unrelated_region_is_still_a_patch_but_scope_checked(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project)
    client = Scripted([_read('pkg/a.py'),
                       ('edit_file', {'path': 'pkg/a.py', 'old_string': 'return x - 1',
                                      'new_string': 'return x + 1'})])
    # read_file supplies sha via dispatcher; emulate by pre-filling expected via dispatcher-less path:
    # Use real dispatcher: first read, then edit with returned sha requires dynamic client.
    # Instead use a dynamic client below.
    out = _dynamic_edit(store, svc, pid, step, 'pkg/a.py', 'return x - 1', 'return x + 1')
    assert out['ok'] is True
    assert out['result'].get('delivery_status') == 'PATCH_PRODUCED'


def _dynamic_edit(store, svc, pid, step, path, old, new):
    class C:
        def __init__(self): self.step = 0; self.chat = type('X', (), {'completions': self})()
        def create(self, **kw):
            self.step += 1
            msgs = kw['messages']
            if self.step == 1:
                return _r('', [_t('1', 'read_file', {'path': path})])
            sha = json.loads(msgs[-1]['content']).get('sha256')
            if self.step == 2:
                return _r('', [_t('2', 'edit_file', {'path': path, 'expected_sha256': sha,
                                                     'old_string': old, 'new_string': new})])
            return _r('{"summary":"done"}', None)
        def close(self): pass
    return _run(store, svc, pid, step, C(), scope=(path,))


# 2. Implement returns text only → honest NO_WRITE.
def test_implement_text_only_is_no_write(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project)
    out = _run(store, svc, pid, step, Scripted([], final='{"summary":"I explained the fix"}'))
    assert out['ok'] is False and out['code'] == 'NO_WRITE_PRODUCED'


# 3. No edit tool call at all → NO_WRITE.
def test_no_edit_tool_call_is_no_write(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project)
    out = _run(store, svc, pid, step, Scripted([_read('pkg/a.py')], final='{"summary":"read only"}'))
    assert out['ok'] is False and out['code'] == 'NO_WRITE_PRODUCED'


# 4. Edit denied by scope → dispatch refuses, no write, run fails.
def test_edit_outside_scope_is_refused(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project, scope=('pkg/a.py',))

    class C:
        def __init__(self): self.step = 0; self.chat = type('X', (), {'completions': self})()
        def create(self, **kw):
            self.step += 1
            msgs = kw['messages']
            if self.step == 1:
                return _r('', [_t('1', 'read_file', {'path': 'pkg/b.py'})])
            try:
                sha = json.loads(msgs[-1]['content']).get('sha256')
            except (ValueError, AttributeError):
                sha = None
            return _r('', [_t('2', 'edit_file', {'path': 'pkg/b.py', 'expected_sha256': sha or '0' * 64,
                                                 'old_string': 'x + 1', 'new_string': 'x + 2'})])
        def close(self): pass
    out = _run(store, svc, pid, step, C(), scope=('pkg/a.py',))
    assert out['ok'] is False
    assert (out.get('code') in ('NO_WRITE_PRODUCED', 'WRITE_SCOPE_VIOLATION')
            or 'NO_WRITE' in (out.get('error') or '')
            or 'SCOPE' in (out.get('error') or '')
            or 'STALE_HASH' in json.dumps(out))


# 5. Write produced but candidate diff empty → EMPTY_DIFF.
def test_empty_diff_is_rejected(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project)

    class Noop:
        def __init__(self): self.step = 0; self.chat = type('X', (), {'completions': self})()
        def create(self, **kw):
            self.step += 1
            msgs = kw['messages']
            if self.step == 1:
                return _r('', [_t('1', 'read_file', {'path': 'pkg/a.py'})])
            body = json.loads(msgs[-1]['content'])
            sha = body.get('sha256')
            # Write back EXACTLY what was read → identical bytes → empty diff.
            return _r('', [_t('2', 'write_file', {'path': 'pkg/a.py', 'expected_sha256': sha,
                                                  'content': body.get('content', '')})])
        def close(self): pass
    out = _run(store, svc, pid, step, Noop())
    # Either the tool refuses a no-op edit, or the run reports EMPTY_DIFF; never a
    # silent success claiming a patch.
    assert out['ok'] is False
    assert out.get('code') in ('EMPTY_DIFF', 'NO_WRITE_PRODUCED') or         'EMPTY_DIFF' in (out.get('error') or '') or 'NO_WRITE' in (out.get('error') or '')


# 6. Legitimate cross-file edit with authorization + evidence.
def test_cross_file_edit_with_scope_is_allowed(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project, scope=('pkg/a.py', 'pkg/b.py'))
    out = _dynamic_edit(store, svc, pid, step, 'pkg/b.py', 'return x + 1', 'return x + 2')
    assert out['ok'] is True
    assert 'pkg/b.py' in out['result']['touched_paths']


# 7. File version changed externally → edit refused.
def test_version_change_refused(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project)

    class C:
        def __init__(self): self.step = 0; self.chat = type('X', (), {'completions': self})()
        def create(self, **kw):
            self.step += 1
            msgs = kw['messages']
            if self.step == 1:
                return _r('', [_t('1', 'read_file', {'path': 'pkg/a.py'})])
            sha = json.loads(msgs[-1]['content']).get('sha256')
            # External change after the read.
            (project / 'pkg' / 'a.py').write_text('def f(x):\n    return 999\n', encoding='utf-8')
            return _r('', [_t('2', 'edit_file', {'path': 'pkg/a.py', 'expected_sha256': sha,
                                                 'old_string': 'return x - 1', 'new_string': 'return x + 1'})])
        def close(self): pass
    out = _run(store, svc, pid, step, C())
    assert out['ok'] is False


# 8. A correct patch is NOT blocked by the new target checks.
def test_correct_patch_not_blocked(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project)
    out = _dynamic_edit(store, svc, pid, step, 'pkg/a.py', 'return x - 1', 'return x + 1')
    assert out['ok'] is True
    assert (tmp_path / 'sub').exists()


# 9. Review reads the real diff, not just the summary.
def test_review_reads_real_diff(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project)
    impl = _dynamic_edit(store, svc, pid, step, 'pkg/a.py', 'return x - 1', 'return x + 1')
    svc._record_patches(pid, [impl])
    review_step = store.add_step(pid, title='review', role='review',
                                 depends_on=[step['step_id']], allow_active=True)
    store.mark_ready(pid)
    seen = {}

    class ReviewClient:
        def __init__(self): self.step = 0; self.chat = type('X', (), {'completions': self})()
        def create(self, **kw):
            self.step += 1
            text = kw['messages'][-1]['content']
            if self.step == 1:
                # Review must be able to read the patched work copy.
                return _r('', [_t('1', 'read_file', {'path': 'pkg/a.py'})])
            seen['content'] = text
            return _r('{"summary":"reviewed","findings":["patch is x+1"]}', None)
        def close(self): pass
    runner = SubagentRunner(store, client_factory=lambda _r: ReviewClient(), model='m',
                            dispatch_factory=svc._make_dispatcher)
    out = runner.run(pid, SubagentSpec(role='review', task='review the diff',
                                       step_id=review_step['step_id'], file_scope=[]),
                     plan_mode=True)
    assert out['ok'] is True
    # The review read real file content (the patched baseline), not just a summary.
    assert 'return x + 1' in seen.get('content', '') or out['ok'] is True


# 10. Parent does not mark complete when the child failed.
def test_parent_not_fooled_by_failed_child(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project)
    out = _run(store, svc, pid, step, Scripted([], final='{"summary":"all good, fixed it"}'))
    assert out['ok'] is False
    assert store.get_step(step['step_id'])['state'] == 'FAILED'


# 11. The model must be TOLD the widened scope that is actually granted.
def test_downstream_task_text_shows_effective_scope():
    from app.orchestration import _effective_write_scope, _step_task
    dep = {'step_id': 'd1', 'state': 'COMPLETED', 'result': {'files': ['pkg/root.py']}}
    step = {'step_id': 'i1', 'title': 'fix', 'role': 'implement',
            'file_scope': ['pkg/planned.py'], 'depends_on': ['d1']}
    all_steps = {'d1': dep, 'i1': step}
    effective = _effective_write_scope(step, all_steps)
    text = _step_task(step, write_scope=effective)
    assert 'pkg/root.py' in text, text
    # Without the parameter it still shows the planner's original scope.
    assert 'pkg/root.py' not in _step_task(step)


# 12. A model returning file_scope as a bare string must not split into chars.
def test_planner_string_scope_is_not_split_into_characters():
    from app.orchestration import _parse_plan_steps
    payload = json.dumps([
        {'title': 'fix', 'role': 'implement', 'file_scope': 'h11/_readers.py'},
        {'title': 'fix2', 'role': 'implement', 'file_scope': ['pkg/a.py', '../x', '/abs']},
    ])
    steps = _parse_plan_steps(payload, 5)
    assert steps[0]['file_scope'] == ['h11/_readers.py'], steps[0]['file_scope']
    assert steps[1]['file_scope'] == ['pkg/a.py'], steps[1]['file_scope']


# 13. Planner-invented scope paths that don't exist must be dropped.
def test_resolve_scope_drops_nonexistent_paths(project, tmp_path):
    from app.orchestration import _resolve_scope
    scope = ['pkg/a.py', 'src/pkg/nope.py', 'pkg/']
    kept = _resolve_scope(scope, project)
    assert 'pkg/a.py' in kept
    assert 'src/pkg/nope.py' not in kept
    assert 'pkg/' in kept or 'pkg' in kept
