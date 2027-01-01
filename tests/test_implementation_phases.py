"""bounded EXPLORE → PATCH_DECISION → IMPLEMENT for implement agents."""
from __future__ import annotations

import json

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


@pytest.fixture()
def project(tmp_path):
    root = tmp_path / 'proj'
    (root / 'pkg').mkdir(parents=True)
    (root / 'pkg' / 'a.py').write_text('def f(x):\n    return x - 1\n', encoding='utf-8')
    (root / 'pkg' / 'b.py').write_text('def g():\n    return 1\n', encoding='utf-8')
    return root


def _setup(tmp_path, project, tools_meta=None):
    store = PlanStore(tmp_path / 'p.db')
    pid = store.create_plan('g')['plan_id']
    step = store.add_step(pid, title='fix', role='implement', file_scope=['pkg/a.py'])
    store.set_plan_state(pid, 'AWAITING_APPROVAL')
    store.set_plan_state(pid, 'ACTIVE')
    store.mark_ready(pid)
    svc = AgentOrchestrationService(plan_store=store, client_factory=None, model='m',
                                    project_root=project, coding_state_root=tmp_path / 'sub')
    return store, pid, step, svc


def _run(store, svc, pid, step, client, scope=('pkg/a.py',), budget=None):
    runner = SubagentRunner(store, client_factory=lambda _r: client, model='m',
                            dispatch_factory=svc._make_dispatcher)
    return runner.run(pid, SubagentSpec(role='implement', task='fix', step_id=step['step_id'],
                                        file_scope=list(scope),
                                        budget=budget or {}))


class ReaderThenDecide:
    """Reads forever until tools are withheld, then returns a decision.

    This reproduces the observed stall: the model never stops exploring on its
    own. The server must force a decision and then hand control back.
    """

    def __init__(self, decision='IMPLEMENT', edit_after=True):
        self.decision = decision
        self.edit_after = edit_after
        self.calls = 0
        self.decision_turns = 0
        self.saw_no_tools = False
        self.chat = type('C', (), {'completions': self})()

    def create(self, **kw):
        self.calls += 1
        tools = kw.get('tools')
        if not tools:
            # Forced PATCH_DECISION turn.
            self.saw_no_tools = True
            self.decision_turns += 1
            return _r(json.dumps({'decision': self.decision,
                                  'plan': 'change return x - 1 to x + 1',
                                  'files': ['pkg/a.py'], 'missing': []}), None)
        if self.decision_turns == 0:
            # Before the gate opens: keep reading (explore phase).
            return _r('', [_t(f'r{self.calls}', 'read_file', {'path': 'pkg/a.py'})], 'tool_calls')
        if self.edit_after:
            # After an IMPLEMENT decision: read once for sha then edit.
            last = kw['messages'][-1].get('content', '')
            try:
                sha = json.loads(last).get('sha256')
            except ValueError:
                sha = None
            if sha:
                return _r('', [_t(f'e{self.calls}', 'edit_file', {
                    'path': 'pkg/a.py', 'expected_sha256': sha,
                    'old_string': 'x - 1', 'new_string': 'x + 1'})], 'tool_calls')
            return _r('', [_t(f'r{self.calls}', 'read_file', {'path': 'pkg/a.py'})], 'tool_calls')
        return _r('{"summary":"still not enough"}', None)


    def close(self):
        pass


# 1. Must explore before locating; then transition and edit.
def test_explore_then_decision_then_edit(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project)
    client = _Member(project)
    out = _run(store, svc, pid, step, client, budget={'max_tool_calls': 8})
    assert out['ok'] is True, out
    assert out['result'].get('touched_paths') == ['pkg/a.py']
    assert out['result'].get('delivery_status') == 'PATCH_PRODUCED'
    # The server forced a decision turn (tools withheld) before the edit.
    assert client.decision_turns >= 1
    assert client.reads_after_decision >= 1


class _Member:
    """Reads repeatedly, then on the forced (no-tools) turn decides IMPLEMENT,
    then reads once for the sha and edits."""

    def __init__(self, project):
        self.calls = 0
        self.decision_turns = 0
        self.reads_after_decision = 0
        self.chat = type('C', (), {'completions': self})()

    def create(self, **kw):
        self.calls += 1
        tools = kw.get('tools')
        if not tools:
            self.decision_turns += 1
            return _r(json.dumps({'decision': 'IMPLEMENT',
                                  'plan': 'x-1 -> x+1', 'files': ['pkg/a.py'],
                                  'missing': []}), None)
        last = kw['messages'][-1]
        if last.get('role') == 'tool':
            try:
                body = json.loads(last['content'])
            except ValueError:
                body = {}
            if self.decision_turns >= 1 and body.get('sha256'):
                return _r('', [_t(f'e{self.calls}', 'edit_file', {
                    'path': 'pkg/a.py', 'expected_sha256': body['sha256'],
                    'old_string': 'x - 1', 'new_string': 'x + 1'})], 'tool_calls')
        if self.decision_turns >= 1:
            self.reads_after_decision += 1
        return _r('', [_t(f'r{self.calls}', 'read_file', {'path': 'pkg/a.py'})], 'tool_calls')

    def close(self):
        pass


# 2. Repeated reads of the same file must not continue forever.
def test_repeated_reads_are_bounded(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project)

    class AlwaysRead:
        def __init__(self): self.calls = 0; self.chat = type('C', (), {'completions': self})()
        def create(self, **kw):
            self.calls += 1
            if not kw.get('tools'):
                return _r(json.dumps({'decision': 'BLOCKED', 'missing': ['cannot decide']}), None)
            return _r('', [_t(f'r{self.calls}', 'read_file', {'path': 'pkg/a.py'})], 'tool_calls')
        def close(self): pass
    client = AlwaysRead()
    out = _run(store, svc, pid, step, client, budget={'max_tool_calls': 12})
    # Bounded: the decision gate stops unbounded reading; no false success.
    assert out['ok'] is False
    assert client.calls <= 8
    assert store.get_run(out['agent_run_id'])['result'].get('decision') == 'BLOCKED'


# 3. Insufficient evidence → BLOCKED (no forced patch).
def test_insufficient_evidence_blocks(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project)
    client = ReaderThenDecide(decision='BLOCKED', edit_after=False)
    out = _run(store, svc, pid, step, client, budget={'max_tool_calls': 6})
    assert out['ok'] is False
    res = store.get_run(out['agent_run_id'])['result']
    assert res.get('decision') == 'BLOCKED'
    assert not res.get('touched_paths')


# 4. NEED_MORE gets exactly one extra window then must decide.
def test_need_more_is_bounded_to_one(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project)

    class NeedMoreForever:
        def __init__(self): self.calls = 0; self.decisions = 0
    # Build a client that always answers NEED_MORE on forced turns.
    class C:
        def __init__(self): self.calls = 0; self.decisions = 0; self.chat = type('C', (), {'completions': self})()
        def create(self, **kw):
            self.calls += 1
            if not kw.get('tools'):
                self.decisions += 1
                return _r(json.dumps({'decision': 'NEED_MORE', 'missing': ['more']}), None)
            return _r('', [_t(f'r{self.calls}', 'read_file', {'path': 'pkg/a.py'})], 'tool_calls')
        def close(self): pass
    client = C()
    out = _run(store, svc, pid, step, client, budget={'max_tool_calls': 10})
    assert out['ok'] is False
    # At most one NEED_MORE grant; then it must stop.
    assert client.decisions <= 2


# 5. No-op edit still rejected (empty diff guard preserved).
def test_noop_edit_still_rejected(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project)

    class Noop:
        def __init__(self): self.calls = 0; self.chat = type('C', (), {'completions': self})()
        def create(self, **kw):
            self.calls += 1
            if not kw.get('tools'):
                return _r(json.dumps({'decision': 'IMPLEMENT', 'files': ['pkg/a.py']}), None)
            last = kw['messages'][-1]
            if last.get('role') == 'tool':
                body = json.loads(last['content'])
                return _r('', [_t(f'w{self.calls}', 'write_file', {
                    'path': 'pkg/a.py', 'expected_sha256': body.get('sha256'),
                    'content': body.get('content', '')})], 'tool_calls')
            return _r('', [_t(f'r{self.calls}', 'read_file', {'path': 'pkg/a.py'})], 'tool_calls')
        def close(self): pass
    out = _run(store, svc, pid, step, Noop(), budget={'max_tool_calls': 6})
    assert out['ok'] is False


# 6. Edit outside scope still refused even after a decision.
def test_out_of_scope_still_refused(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project)

    class OutOfScope:
        def __init__(self): self.calls = 0; self.chat = type('C', (), {'completions': self})()
        def create(self, **kw):
            self.calls += 1
            if not kw.get('tools'):
                return _r(json.dumps({'decision': 'IMPLEMENT', 'files': ['pkg/b.py']}), None)
            last = kw['messages'][-1]
            if last.get('role') == 'tool':
                try: body = json.loads(last['content'])
                except ValueError: body = {}
                return _r('', [_t(f'e{self.calls}', 'edit_file', {
                    'path': 'pkg/b.py', 'expected_sha256': body.get('sha256') or '0' * 64,
                    'old_string': 'x', 'new_string': 'y'})], 'tool_calls')
            return _r('', [_t(f'r{self.calls}', 'read_file', {'path': 'pkg/a.py'})], 'tool_calls')
        def close(self): pass
    out = _run(store, svc, pid, step, OutOfScope(), scope=('pkg/a.py',), budget={'max_tool_calls': 6})
    assert out['ok'] is False


# 7. Transition is observable even when no write is produced (decision persists).
def test_decision_survives_no_write(project, tmp_path):
    store, pid, step, svc = _setup(tmp_path, project)

    class DecideThenFail:
        """Transitions to IMPLEMENT, then never calls a write tool."""
        def __init__(self):
            self.calls = 0
            self.decision_turns = 0
            self.chat = type('C', (), {'completions': self})()
        def create(self, **kw):
            self.calls += 1
            if not kw.get('tools'):
                self.decision_turns += 1
                return _r(json.dumps({'decision': 'IMPLEMENT',
                                      'plan': 'x-1 -> x+1', 'files': ['pkg/a.py'],
                                      'missing': []}), None)
            return _r('', [_t(f'r{self.calls}', 'read_file', {'path': 'pkg/a.py'})],
                      'tool_calls')
        def close(self): pass

    client = DecideThenFail()
    out = _run(store, svc, pid, step, client, budget={'max_tool_calls': 8})
    assert out['ok'] is False
    res = store.get_run(out['agent_run_id'])['result']
    # The server forced the gate and the model's verdict is not lost.
    assert res.get('decision') == 'IMPLEMENT'
    assert res.get('decision_at_calls') is not None
    assert client.decision_turns >= 1


# 8. A fabricated write scope with no real upstream files is refused honestly.
def test_unresolvable_scope_refused_before_launch(tmp_path):
    root = tmp_path / 'proj'
    (root / 'pkg').mkdir(parents=True)
    (root / 'pkg' / 'a.py').write_text('x = 1\n', encoding='utf-8')
    store = PlanStore(tmp_path / 'p.db')
    pid = store.create_plan('g')['plan_id']
    # Planner invented a path that does not exist and there is no explore dep.
    step = store.add_step(pid, title='fix', role='implement',
                          file_scope=['src/pkg/does_not_exist.py'])
    store.set_plan_state(pid, 'AWAITING_APPROVAL')
    store.set_plan_state(pid, 'ACTIVE')
    store.mark_ready(pid)
    svc = AgentOrchestrationService(plan_store=store, client_factory=None, model='m',
                                    project_root=root, coding_state_root=tmp_path / 'sub')
    out = svc.run_ready_steps(pid)
    assert out['ran'] == 0
    assert store.get_step(step['step_id'])['state'] == 'BLOCKED'
    assert 'UNRESOLVABLE_WRITE_SCOPE' in (store.get_step(step['step_id'])['error'] or '')
