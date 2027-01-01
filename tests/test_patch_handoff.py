"""Check that integration verifies the candidate and leaves the project untouched."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.orchestration import AgentOrchestrationService
from app.plans import PlanStore

# a tiny real project with a genuine pre-fix bug
BUGGY = '''"""tiny click-like echo."""
import io


def echo(message, file, nl=True):
    if message is not None and not isinstance(message, (str, bytes, bytearray)):
        out = str(message)
    else:
        out = message
    if nl:
        out = out or ""
        if isinstance(out, str):
            out += "\\n"
        else:
            out += b"\\n"
    if not out:
        file.flush()
        return
    if isinstance(out, (bytes, bytearray)):
        file.write(out)
    else:
        file.write(out)
'''

def _tool(cid, name, args):
    return type('T', (), {'id': cid, 'function': type(
        'F', (), {'name': name, 'arguments': json.dumps(args)})()})


def _resp(content, calls, finish='stop'):
    msg = type('M', (), {'content': content, 'tool_calls': calls})()
    return type('R', (), {'choices': [type('C', (), {'message': msg, 'finish_reason': finish})()]})()


class EditClient:
    """read → edit (old→new) → done. Real dispatcher, real files."""

    def __init__(self, target, old, new):
        self.target, self.old, self.new = target, old, new
        self.step = 0
        self.chat = type('C', (), {'completions': self})()

    def create(self, **kw):
        self.step += 1
        if self.step == 1:
            return _resp('', [_tool('r1', 'read_file', {'path': self.target})])
        if self.step == 2:
            sha = json.loads(kw['messages'][-1]['content']).get('sha256')
            return _resp('', [_tool('e1', 'edit_file', {
                'path': self.target, 'expected_sha256': sha,
                'old_string': self.old, 'new_string': self.new})])
        return _resp(json.dumps({'summary': 'edited', 'files': [self.target]}), None)

    def close(self):
        pass


@pytest.fixture()
def project(tmp_path):
    root = tmp_path / 'proj'
    src = root / 'src' / 'mylib'
    src.mkdir(parents=True)
    (src / 'utils.py').write_text(BUGGY, encoding='utf-8')
    return root


@pytest.fixture()
def oracle(tmp_path):
    """A project-local oracle mirroring the pinned task's expectation."""
    path = tmp_path / 'oracle_echo.py'
    path.write_text(
        "import io\nfrom mylib.utils import echo\n\n"
        "def test_empty_bytes():\n"
        "    b = io.BytesIO(); echo(b'', file=b, nl=True); assert b.getvalue() == b'\\n'\n\n"
        "def test_empty_str():\n"
        "    s = io.StringIO(); echo('', file=s, nl=True); assert s.getvalue() == '\\n'\n",
        encoding='utf-8')
    return path


def _run_oracle(project: Path, oracle: Path) -> subprocess.CompletedProcess:
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join((str(project / 'src'), str(project))),
           'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1', 'PYTHONDONTWRITEBYTECODE': '1'}
    return subprocess.run([sys.executable, '-m', 'pytest', str(oracle), '-q'],
                          capture_output=True, text=True, cwd=str(project), env=env)


def _plan(store, project):
    pid = store.create_plan('fix echo empty bytes')['plan_id']
    step = store.add_step(pid, title='fix utils.echo', role='implement',
                          file_scope=['src/mylib/utils.py'])
    store.set_plan_state(pid, 'AWAITING_APPROVAL')
    store.set_plan_state(pid, 'ACTIVE')
    store.mark_ready(pid)
    return pid, step


def _service(store, project, tmp_path, client):
    return AgentOrchestrationService(plan_store=store, client_factory=lambda _r: client,
                                     model='mock', project_root=project,
                                     coding_state_root=tmp_path / 'sub', max_concurrent=1)


def test_patch_handoff_to_integration_then_oracle_reads_it(project, oracle, tmp_path):
    from app.subagents import SubagentRunner, SubagentSpec

    before = (project / 'src' / 'mylib' / 'utils.py').read_bytes()
    store = PlanStore(tmp_path / 'p.db')
    pid, step = _plan(store, project)
    service = _service(store, project, tmp_path,
                       EditClient('src/mylib/utils.py', 'out = out or ""', 'out = out if out is not None else ""'))
    runner = SubagentRunner(store, client_factory=lambda _r: service.client_factory(_r),
                            model='mock', dispatch_factory=service._make_dispatcher)
    out = runner.run(pid, SubagentSpec(role='implement', task='fix echo', step_id=step['step_id'],
                                       file_scope=['src/mylib/utils.py']))
    assert out['ok'] is True, out

    # 1. artifact captured with provenance
    patch = out['result']['patch']
    assert 'src/mylib/utils.py' in patch['files']
    assert patch['baseline']['src/mylib/utils.py']
    assert patch['work_copy'] and Path(patch['work_copy']).is_dir()

    # 2. checkpoint recorded
    service._record_patches(pid, [out])
    ckpts = store.code_checkpoints(pid)
    assert ckpts and ckpts[-1]['work_copy']

    # 3. integration applies the real content
    integ = service.integrate(pid)
    assert integ['ok'] is True, integ
    integ_state = Path(integ['state_dir'])
    work = integ_state / 'work' / 'src' / 'mylib' / 'utils.py'
    assert 'out = out if out is not None else ""' in work.read_text(encoding='utf-8')
    assert 'out = out or ""' not in work.read_text(encoding='utf-8')

    result = _run_oracle(integ_state / 'work', oracle)
    assert result.returncode == 0, result.stdout + result.stderr

    assert (project / 'src' / 'mylib' / 'utils.py').read_bytes() == before


def test_integration_does_not_touch_original_project(project, tmp_path):
    from app.subagents import SubagentRunner, SubagentSpec
    before = (project / 'src' / 'mylib' / 'utils.py').read_bytes()
    store = PlanStore(tmp_path / 'p.db')
    pid, step = _plan(store, project)
    service = _service(store, project, tmp_path,
                       EditClient('src/mylib/utils.py', 'out = out or ""', 'out = out if out is not None else ""'))
    runner = SubagentRunner(store, client_factory=lambda _r: service.client_factory(_r),
                            model='mock', dispatch_factory=service._make_dispatcher)
    out = runner.run(pid, SubagentSpec(role='implement', task='fix', step_id=step['step_id'],
                                       file_scope=['src/mylib/utils.py']))
    service._record_patches(pid, [out])
    service.integrate(pid)
    assert (project / 'src' / 'mylib' / 'utils.py').read_bytes() == before


def test_missing_patch_content_fails_integration(project, tmp_path):
    from app.subagents import SubagentRunner, SubagentSpec
    store = PlanStore(tmp_path / 'p.db')
    pid, step = _plan(store, project)
    service = _service(store, project, tmp_path,
                       EditClient('src/mylib/utils.py', 'out = out or ""', 'out = out if out is not None else ""'))
    runner = SubagentRunner(store, client_factory=lambda _r: service.client_factory(_r),
                            model='mock', dispatch_factory=service._make_dispatcher)
    out = runner.run(pid, SubagentSpec(role='implement', task='fix', step_id=step['step_id'],
                                       file_scope=['src/mylib/utils.py']))
    service._record_patches(pid, [out])
    # Simulate the work copy disappearing before integration.
    import shutil
    shutil.rmtree(out['result']['patch']['work_copy'])
    result = service.integrate(pid)
    assert result['ok'] is False
    assert any(e.get('code') == 'PATCH_CONTENT_MISSING' for e in result['baseline_errors'])


def test_baseline_change_blocks_integration(project, tmp_path):
    from app.subagents import SubagentRunner, SubagentSpec
    store = PlanStore(tmp_path / 'p.db')
    pid, step = _plan(store, project)
    service = _service(store, project, tmp_path,
                       EditClient('src/mylib/utils.py', 'out = out or ""', 'out = out if out is not None else ""'))
    runner = SubagentRunner(store, client_factory=lambda _r: service.client_factory(_r),
                            model='mock', dispatch_factory=service._make_dispatcher)
    out = runner.run(pid, SubagentSpec(role='implement', task='fix', step_id=step['step_id'],
                                       file_scope=['src/mylib/utils.py']))
    service._record_patches(pid, [out])
    # User edits the original after the patch was produced.
    (project / 'src' / 'mylib' / 'utils.py').write_text(BUGGY + '\n# user edit\n', encoding='utf-8')
    result = service.integrate(pid)
    assert result['ok'] is False
    assert any(e.get('code') == 'BASELINE_CHANGED' for e in result['baseline_errors'])


# read window + CRLF edit + valid tool envelope
def test_read_file_reports_page_and_full_hash(tmp_path):
    from app.coding import CodingSession
    root = tmp_path / 'p'; root.mkdir()
    body = ''.join(f'line {i}\n' for i in range(1, 700))
    (root / 'big.py').write_text(body, encoding='utf-8')
    s = CodingSession(root, tmp_path / 'state')
    first = s.dispatch('read_file', {'path': 'big.py'})
    assert first['truncated'] is True
    assert first['end_line'] < first['total_lines']
    assert first['next_start_line'] == first['end_line'] + 1
    # The full-file hash is valid for an edit anywhere after one read.
    deep = s.dispatch('read_file', {'path': 'big.py', 'start_line': 500})
    assert deep['sha256'] == first['sha256']
    edit = s.dispatch('edit_file', {'path': 'big.py', 'expected_sha256': first['sha256'],
                                    'old_string': 'line 600\n', 'new_string': 'LINE600\n'})
    assert edit['ok'] is True, edit


def test_edit_matches_lf_old_string_in_crlf_file(tmp_path):
    from app.coding import CodingSession
    root = tmp_path / 'p'; root.mkdir()
    (root / 'w.py').write_bytes(b'a = 1\r\nb = 2\r\nc = 3\r\n')
    s = CodingSession(root, tmp_path / 'state')
    read = s.dispatch('read_file', {'path': 'w.py'})
    res = s.dispatch('edit_file', {'path': 'w.py', 'expected_sha256': read['sha256'],
                                   'old_string': 'b = 2\nc = 3\n',
                                   'new_string': 'b = 20\nc = 30\n'})
    assert res['ok'] is True, res
    raw = (tmp_path / 'state' / 'work' / 'w.py').read_bytes()
    assert raw == b'a = 1\r\nb = 20\r\nc = 30\r\n'  # CRLF preserved


def test_subagent_tool_envelope_is_valid_json_when_truncated():
    from app.subagents import _bounded_json
    big = {'ok': True, 'path': 'x.py', 'sha256': 'a' * 64,
           'content': 'Z' * 50000, 'total_lines': 9000}
    text = _bounded_json(big, 12000)
    assert len(text) <= 12000
    parsed = json.loads(text)  # must not be a broken literal
    assert parsed.get('truncated_fields') or parsed.get('truncated')


# oracle-workspace consistency & failure modes
def test_oracle_reads_integrated_candidate_not_original(project, oracle, tmp_path):
    """The oracle must see the INTEGRATED content, not the untouched original."""
    from app.subagents import SubagentRunner, SubagentSpec
    store = PlanStore(tmp_path / 'p.db')
    pid, step = _plan(store, project)
    service = _service(store, project, tmp_path,
                       EditClient('src/mylib/utils.py', 'out = out or ""', 'out = out if out is not None else ""'))
    runner = SubagentRunner(store, client_factory=lambda _r: service.client_factory(_r),
                            model='mock', dispatch_factory=service._make_dispatcher)
    out = runner.run(pid, SubagentSpec(role='implement', task='fix', step_id=step['step_id'],
                                       file_scope=['src/mylib/utils.py']))
    service._record_patches(pid, [out])
    before = _run_oracle(project, oracle)
    assert before.returncode != 0, 'oracle must fail on the original buggy file'
    integ = service.integrate(pid)
    after = _run_oracle(Path(integ['state_dir']) / 'work', oracle)
    assert after.returncode == 0, after.stdout + after.stderr


def test_conflicting_patches_on_same_file_are_rejected(project, tmp_path):
    store = PlanStore(tmp_path / 'p.db')
    pid = store.create_plan('g')['plan_id']
    import hashlib
    base = hashlib.sha256((project / 'src' / 'mylib' / 'utils.py').read_bytes()).hexdigest()
    # Two checkpoints from two different runs modify the same file.
    for run in ('run-a', 'run-b'):
        store.save_code_checkpoint(
            pid, agent_run_id=run, baseline={'src/mylib/utils.py': base},
            files=[{'path': 'src/mylib/utils.py', 'original_sha256': base,
                    'new_sha256': 'x' * 64, 'operation': 'edit'}],
            work_copy=str(tmp_path))
    service = _service(store, project, tmp_path, EditClient('x', 'a', 'b'))
    result = service.integrate(pid)
    assert result['ok'] is False
    assert any(c['code'] == 'PATCH_FILE_CONFLICT' for c in result['conflicts'])
