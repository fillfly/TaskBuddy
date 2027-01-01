"""optional Git worktree isolation must never touch the user's tree."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from app.worktrees import GitWorktreeManager, WorktreeError


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(['git', '-C', str(cwd), *args], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


@pytest.fixture()
def repo(tmp_path):
    root = tmp_path / 'repo'
    root.mkdir()
    git(root, 'init', '-q')
    git(root, 'config', 'user.email', 'test@example.invalid')
    git(root, 'config', 'user.name', 'Test')
    (root / 'pkg').mkdir()
    (root / 'pkg' / 'core.py').write_text('def f():\n    return 1\n', encoding='utf-8')
    (root / 'README.md').write_text('# demo\n', encoding='utf-8')
    git(root, 'add', '.')
    git(root, 'commit', '-q', '-m', 'initial')
    return root


def snapshot_state(root: Path):
    return {
        'head': git(root, 'rev-parse', 'HEAD'),
        'branch': git(root, 'rev-parse', '--abbrev-ref', 'HEAD'),
        'status': git(root, 'status', '--porcelain=v1'),
        'tracked': {p: p.read_bytes() for p in root.rglob('*')
                    if p.is_file() and '.git' not in p.parts},
    }


def test_non_git_project_is_reported_not_forced(tmp_path):
    plain = tmp_path / 'plain'; plain.mkdir()
    manager = GitWorktreeManager(worktree_root=tmp_path / 'wts')
    info = manager.inspect(plain)
    assert info['is_git'] is False
    with pytest.raises(WorktreeError) as exc:
        manager.create(plain, 'run-abcdef12')
    assert exc.value.code == 'NOT_GIT'


def test_worktree_is_detached_and_outside_repo(repo, tmp_path):
    manager = GitWorktreeManager(worktree_root=tmp_path / 'wts')
    before = snapshot_state(repo)
    entry = manager.create(repo, 'run-abcdef12')
    target = Path(entry.path)
    assert target.is_dir()
    assert target.resolve().is_relative_to((tmp_path / 'wts').resolve())
    assert not target.resolve().is_relative_to(repo.resolve())
    assert git(target, 'rev-parse', '--abbrev-ref', 'HEAD') == 'HEAD'  # detached
    assert git(target, 'rev-parse', 'HEAD') == before['head']
    # User's branch/index/working tree untouched.
    after = snapshot_state(repo)
    assert after == before


def test_worktree_edit_does_not_change_user_tree(repo, tmp_path):
    manager = GitWorktreeManager(worktree_root=tmp_path / 'wts')
    before = snapshot_state(repo)
    entry = manager.create(repo, 'run-abcdef12')
    (Path(entry.path) / 'pkg' / 'core.py').write_text('def f():\n    return 99\n', encoding='utf-8')
    assert git(repo, 'status', '--porcelain=v1') == ''
    assert (repo / 'pkg' / 'core.py').read_text(encoding='utf-8') == 'def f():\n    return 1\n'
    assert snapshot_state(repo) == before


def test_cleanup_removes_worktree_and_keeps_user_tree(repo, tmp_path):
    manager = GitWorktreeManager(worktree_root=tmp_path / 'wts')
    before = snapshot_state(repo)
    entry = manager.create(repo, 'run-abcdef12')
    assert Path(entry.path).is_dir()
    result = manager.cleanup_all(repo)
    assert result['all_removed'] is True
    assert not Path(entry.path).exists()
    assert snapshot_state(repo) == before


def test_uncommitted_user_changes_are_preserved(repo, tmp_path):
    (repo / 'pkg' / 'core.py').write_text('def f():\n    return 777\n', encoding='utf-8')
    (repo / 'scratch.txt').write_text('untracked\n', encoding='utf-8')
    dirty = git(repo, 'status', '--porcelain=v1')
    manager = GitWorktreeManager(worktree_root=tmp_path / 'wts')
    entry = manager.create(repo, 'run-abcdef12')
    # Worktree is at HEAD (no uncommitted edits), user's dirtiness is intact.
    assert (Path(entry.path) / 'pkg' / 'core.py').read_text(encoding='utf-8') == 'def f():\n    return 1\n'
    assert git(repo, 'status', '--porcelain=v1') == dirty
    manager.remove(repo, 'run-abcdef12')
    assert git(repo, 'status', '--porcelain=v1') == dirty
    assert (repo / 'pkg' / 'core.py').read_text(encoding='utf-8') == 'def f():\n    return 777\n'
    assert (repo / 'scratch.txt').read_text(encoding='utf-8') == 'untracked\n'


def test_worktree_root_inside_repo_refused(repo):
    manager = GitWorktreeManager(worktree_root=repo / 'wts')
    with pytest.raises(WorktreeError) as exc:
        manager.create(repo, 'run-abcdef12')
    assert exc.value.code == 'WORKTREE_INSIDE_REPO'


def test_invalid_run_id_refused(repo, tmp_path):
    manager = GitWorktreeManager(worktree_root=tmp_path / 'wts')
    with pytest.raises(WorktreeError) as exc:
        manager.create(repo, '../../escape')
    assert exc.value.code == 'INVALID_RUN_ID'


def _orchestration_with_worktrees(repo, tmp_path, client, store):
    from app.orchestration import AgentOrchestrationService
    return AgentOrchestrationService(
        plan_store=store, client_factory=client, model='multm',
        project_root=repo, coding_state_root=tmp_path / 'sub',
        worktree_mode=True, worktree_root=tmp_path / 'wts', max_concurrent=2)


class _EditClient:
    def __init__(self, target, old, new):
        self.target, self.old, self.new = target, old, new
        self.step = 0
        self.chat = type('C', (), {'completions': self})()

    def create(self, **kw):
        self.step += 1
        if self.step == 1:
            return _r('', [_t('r', 'read_file', {'path': self.target})])
        if self.step == 2:
            sha = json.loads(kw['messages'][-1]['content']).get('sha256', 'x' * 64)
            return _r('', [_t('e', 'edit_file', {'path': self.target, 'expected_sha256': sha,
                                                 'old_string': self.old, 'new_string': self.new})])
        return _r(json.dumps({'summary': 'edited', 'files': [self.target]}), None)

    def close(self):
        pass


def _t(cid, name, args):
    return type('T', (), {'id': cid, 'function': type('F', (), {'name': name, 'arguments': json.dumps(args)})()})


def _r(content, calls):
    msg = type('M', (), {'content': content, 'tool_calls': calls})()
    return type('R', (), {'choices': [type('C', (), {'message': msg})()]})()


def test_worktree_mode_isolates_implement_edits(repo, tmp_path):
    """An implement subagent in worktree mode edits a detached worktree, not the user's tree."""
    from app.plans import PlanStore
    from app.subagents import SubagentRunner, SubagentSpec
    store = PlanStore(tmp_path / 'p.db')
    pid = store.create_plan('impl')['plan_id']
    step = store.add_step(pid, title='impl', role='implement', file_scope=['pkg/core.py'])
    store.set_plan_state(pid, 'AWAITING_APPROVAL')
    store.set_plan_state(pid, 'ACTIVE')
    store.mark_ready(pid)
    before = snapshot_state(repo)
    service = _orchestration_with_worktrees(repo, tmp_path, lambda _r: _EditClient(
        'pkg/core.py', 'return 1', 'return 42'), store)
    runner = SubagentRunner(store, client_factory=lambda _r: _EditClient(
        'pkg/core.py', 'return 1', 'return 42'), model='multm',
        dispatch_factory=service._make_dispatcher)
    result = runner.run(pid, SubagentSpec(role='implement', task='edit core',
                                          step_id=step['step_id'], file_scope=['pkg/core.py']))
    assert result['ok'] is True, result
    assert 'pkg/core.py' in result['result']['touched_paths']
    # User's working tree is untouched (branch, index, tracked content).
    assert snapshot_state(repo) == before
    # Edits live in the run's isolated work copy inside the worktree-rooted
    # session; the worktree checkout itself is only the read baseline.
    copies = list((tmp_path / 'sub').glob('*/work/pkg/core.py'))
    assert copies, 'isolated work copy missing'
    assert any('return 42' in c.read_text(encoding='utf-8') for c in copies)
    # The worktree root stayed a pristine detached baseline.
    entry = service.worktrees.active()[0]
    assert 'return 1' in (Path(entry['path']) / 'pkg' / 'core.py').read_text(encoding='utf-8')
    # Cleanup leaves the user's tree intact.
    assert service.worktrees.cleanup_all(repo)['all_removed'] is True
    assert snapshot_state(repo) == before
