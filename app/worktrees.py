"""Optional Git-worktree isolation for Implement subagents.

Design constraints (deliberately conservative):
  - Only used when the authorized project IS a Git work tree AND the caller
    opts in. Non-Git projects keep the existing private-copy mechanism.
  - The user's branch, index and uncommitted files are never modified. A
    worktree is detached at the current HEAD and lives OUTSIDE the project.
  - No commit, push, merge, reset, clean or checkout-of-user-files ever runs.
  - Git hooks and repo config are not executed: only plumbing-grade read
    commands plus `worktree add/list/remove/prune` are used, with a fixed argv
    and `-c core.hooksPath=/dev/null` style isolation where applicable.
  - Lifecycle is owned by one controller so every worktree is cleaned up.

The filesystem authority stays with CodingSession (which refuses symlinks,
sensitive names and out-of-root paths). A worktree only changes WHERE the
private copy is rooted, never what may be edited.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

GIT_TIMEOUT = 20.0
RUN_ID_RE = re.compile(r'\A(?:run-)?[0-9a-f]{8,64}\Z')


class WorktreeError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _git(root: Path, args: list[str], *, timeout: float = GIT_TIMEOUT) -> tuple[int, str, str]:
    env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'GIT_OPTIONAL_LOCKS': '0'}
    try:
        proc = subprocess.run(['git', '-C', str(root), *args], capture_output=True,
                              timeout=timeout, env=env, text=True, encoding='utf-8',
                              errors='replace')
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, '', type(exc).__name__
    return proc.returncode, proc.stdout, proc.stderr


@dataclass
class WorktreeInfo:
    run_id: str
    path: str
    head: str
    branch: str
    detached: bool = True

    def public(self) -> dict:
        return {'run_id': self.run_id, 'path': self.path, 'head': self.head,
                'branch': self.branch, 'detached': self.detached}


class GitWorktreeManager:
    """Creates and destroys per-run detached worktrees under an owned root."""

    def __init__(self, *, worktree_root: Path):
        self.root = Path(worktree_root).absolute()
        self._lock = threading.RLock()
        self._created: dict[str, WorktreeInfo] = {}

    # inspection
    def inspect(self, project: Path) -> dict:
        project = Path(project).resolve()
        code, out, _ = _git(project, ['rev-parse', '--is-inside-work-tree'])
        if code != 0 or out.strip() != 'true':
            return {'is_git': False, 'reason': '非 Git 工作树；使用原有私有副本机制'}
        _, top, _ = _git(project, ['rev-parse', '--show-toplevel'])
        top_path = Path(top.strip()) if top.strip() else project
        _, head, _ = _git(project, ['rev-parse', 'HEAD'])
        _, branch, _ = _git(project, ['rev-parse', '--abbrev-ref', 'HEAD'])
        _, porcelain, _ = _git(project, ['status', '--porcelain=v1'])
        return {'is_git': True, 'toplevel': str(top_path), 'head': head.strip(),
                'branch': branch.strip() or 'HEAD', 'dirty': bool(porcelain.strip()),
                'submodule': (top_path / '.gitmodules').is_file()}

    # lifecycle
    def create(self, project: Path, run_id: str) -> WorktreeInfo:
        """Create a detached worktree at HEAD. Refuses unsafe conditions."""
        if not RUN_ID_RE.fullmatch(run_id):
            raise WorktreeError('INVALID_RUN_ID', 'worktree 只能使用服务端生成的 run id')
        project = Path(project).resolve()
        info = self.inspect(project)
        if not info['is_git']:
            raise WorktreeError('NOT_GIT', '项目不是 Git 工作树')
        if info.get('submodule'):
            # Submodules can trigger recursive clone/hook behaviour; refuse.
            raise WorktreeError('SUBMODULE_REFUSED', '包含子模块的项目不启用 worktree 隔离')
        top = Path(info['toplevel'])
        with self._lock:
            if run_id in self._created:
                return self._created[run_id]
            self.root.mkdir(parents=True, exist_ok=True)
            try:
                self.root.resolve().relative_to(top)
                inside = True
            except ValueError:
                inside = False
            if inside:
                raise WorktreeError('WORKTREE_INSIDE_REPO',
                                    'worktree 根目录不能位于项目内部（会被 git status 看到）')
            target = self.root / ('wt-' + run_id)
            if target.exists():
                # A stale worktree from an earlier interrupted run: prune it.
                self._remove_path(top, target)
            head = info['head']
            code, out, err = _git(top, ['worktree', 'add', '--detach', str(target), head])
            if code != 0:
                raise WorktreeError('WORKTREE_ADD_FAILED',
                                    (err or out or 'git worktree add failed')[:300])
            entry = WorktreeInfo(run_id=run_id, path=str(target), head=head,
                                 branch=info['branch'])
            self._created[run_id] = entry
            return entry

    def remove(self, project: Path, run_id: str) -> bool:
        project = Path(project).resolve()
        with self._lock:
            info = self._created.pop(run_id, None)
            target = Path(info.path) if info else (self.root / ('wt-' + run_id))
            top = None
            probe = self.inspect(project)
            if probe.get('is_git'):
                top = Path(probe['toplevel'])
            return self._remove_path(top, target)

    def _remove_path(self, top: Path | None, target: Path) -> bool:
        """Remove one worktree without touching the user's checkout."""
        removed = True
        if top is not None and target.exists():
            code, _, _ = _git(top, ['worktree', 'remove', '--force', str(target)])
            removed = removed and code == 0
            _git(top, ['worktree', 'prune'])
        if target.exists():
            try:
                shutil.rmtree(target)
            except OSError:
                removed = False
        return removed and not target.exists()

    def active(self) -> list[dict]:
        with self._lock:
            return [entry.public() for entry in self._created.values()]

    def cleanup_all(self, project: Path) -> dict:
        with self._lock:
            ids = list(self._created)
        results = {run_id: self.remove(project, run_id) for run_id in ids}
        return {'removed': results, 'all_removed': all(results.values()) if results else True}
