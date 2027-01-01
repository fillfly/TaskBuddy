"""Task-owned fixed-suite verification and at most TWO failure-driven repairs."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING
from uuid import uuid4

from .execution import DisabledExecutor, Executor, ExecutionSupervisor, ExecutionRequest

if TYPE_CHECKING:
    from .coding import CodingSession

MAX_BATCHES = 3  # Original baseline, then at most two repaired candidate revisions.
MAX_REPAIRS = 2


@dataclass(frozen=True)
class VerificationPlan:
    target_tests: tuple[str, ...]
    regression_tests: tuple[str, ...]

    def __post_init__(self):
        all_paths = self.target_tests + self.regression_tests
        if not (1 <= len(self.target_tests) <= 8 and 1 <= len(self.regression_tests) <= 8
                and len(set(all_paths)) == len(all_paths)):
            raise ValueError('Need distinct target and regression tests, 1-8 each')
        for name in all_paths:
            parts = name.split('/')
            if (len(name) > 240 or len(parts) < 2 or any(p in ('', '.', '..') or p.startswith('.') for p in parts)
                    or any(c in name for c in '\\:*?<>"|') or any(ord(c) < 32 for c in name)
                    or not name.endswith('.py')):
                raise ValueError('Tests must be explicit relative Python file paths inside a test directory')


def _identity(files: dict[str, bytes]) -> str:
    return hashlib.sha256(json.dumps({p:hashlib.sha256(raw).hexdigest() for p, raw in sorted(files.items())},
                                    sort_keys=True).encode()).hexdigest()


class VerificationController:
    def __init__(self, session: CodingSession, plan: VerificationPlan | None = None,
                 executor: Executor | None = None, supervisor: ExecutionSupervisor | None = None):
        self.session, self.plan = session, plan
        self.executor = executor or DisabledExecutor()
        self.supervisor = supervisor or ExecutionSupervisor()
        self.cancel = Event()
        self.original_files: dict[str, bytes] = {}
        self.suite_files: dict[str, bytes] = {}
        self.history: list[dict] = []
        self.baseline_ready = False
        self.pending_failure = False
        self.repairs_started = 0
        self.batches = 0
        self.terminal = False
        self.quarantined = False
        self.last_revision: str | None = None
        self.code_changed_since_test = False
        if plan is not None:
            self._capture()

    def _error(self, code, message):
        from .coding import CodingError
        raise CodingError(code, message, '查看验证记录；环境不可用时停止测试，不能降级到宿主机', False)

    def _capture(self):
        from .coding import Snapshot
        paths, truncated, _ = self.session._scan('**/*')
        if truncated:
            self._error('TEST_SNAPSHOT_LIMIT', '项目扫描不完整，不能测试不完整副本')
        if any(s.original != s.current for s in self.session.snapshots.values()):
            self._error('BASELINE_TOO_LATE', '必须在任何修改前固定原始项目和测试')
        for path in paths:
            raw = self.session._raw(path)
            self.session._budget(path, raw)
            self.session._save_work(path, raw)
            self.session.snapshots[path] = Snapshot(raw, raw, None)
            self.original_files[path] = raw
        for path in self.plan.target_tests + self.plan.regression_tests:
            if path not in self.original_files:
                self._error('TEST_FILE_NOT_FOUND', '授权测试文件不存在或被安全策略拒绝')
        prefixes = {p.split('/')[0] + '/' for p in self.plan.target_tests + self.plan.regression_tests}
        self.suite_files = {p:raw for p, raw in self.original_files.items()
                            if any(p.startswith(prefix) for prefix in prefixes) or Path(p).name == 'conftest.py'}
        self.session._audit('verification_plan', {'target_tests':self.plan.target_tests,
                           'regression_tests':self.plan.regression_tests, 'suite_sha256':_identity(self.suite_files),
                           'baseline_sha256':_identity(self.original_files), 'max_batches':MAX_BATCHES, 'max_repairs':MAX_REPAIRS})

    def before_edit(self, path):
        if self.plan is None:
            return
        if path in self.suite_files or any(path.startswith(p.split('/')[0] + '/')
                                           for p in self.plan.target_tests + self.plan.regression_tests):
            self._error('FIXED_TESTS_PROTECTED', '不能修改本任务预先固定的测试或测试辅助文件')
        if not self.baseline_ready:
            self._error('BASELINE_REQUIRED', '必须先执行原始版本，并证明目标测试确实失败')
        if self.terminal or self.quarantined or self.cancel.is_set():
            self._error('VERIFICATION_STOPPED', '验证已停止或修复预算耗尽，不能继续自动修复')
        if self.pending_failure and self.repairs_started >= MAX_REPAIRS:
            self._error('REPAIR_LIMIT', '最多两次失败驱动的修复，禁止继续重试')

    def after_edit(self):
        if self.plan is None:
            return
        if self.pending_failure:
            self.repairs_started += 1
            self.pending_failure = False
        self.code_changed_since_test = True

    def _export(self, files: dict[str, bytes], directory: Path):
        from .coding import _safe_chain
        _safe_chain(directory)
        directory.mkdir(parents=True, exist_ok=False)
        for name, raw in files.items():
            path = directory.joinpath(*name.split('/'))
            _safe_chain(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('xb') as stream:
                stream.write(raw)

    def run(self, phase: str) -> dict:
        from .coding import _json_write
        if self.plan is None:
            return {'ok':False, 'status':'BLOCKED', 'evidence':'NONE', 'executed':False,
                    'error':{'code':'EXECUTION_BLOCKED', 'message':DisabledExecutor.reason + '；尚无人工固定的测试计划',
                             'retryable':False, 'next_action':'保留 Diff，明确标为未验证，等待单独授权部署与验收'}}
        files = self.original_files if phase == 'baseline' else {p:s.current for p, s in self.session.snapshots.items()}
        revision = _identity(files)
        # Repetition returns the prior result without consuming resources or resetting any counter.
        cached = next((r for r in self.history if r['phase'] == phase and r['revision_sha256'] == revision), None)
        if cached is not None:
            return {**cached, 'cached':True}
        if self.cancel.is_set() or self.quarantined or self.terminal:
            self._error('VERIFICATION_STOPPED', '验证已终止；新工具调用不能绕过预算或清理失败')
        if self.batches >= MAX_BATCHES:
            self._error('EXECUTION_LIMIT', '原始执行加两次修复验证已达到上限')
        if phase == 'candidate' and (not self.baseline_ready or self.repairs_started == 0 or not self.code_changed_since_test):
            self._error('BASELINE_REQUIRED', '先验证原始失败，再修改副本，然后验证候选版本')
        if phase == 'baseline' and self.batches:
            self._error('BASELINE_LOCKED', '原始执行基线不可重置')
        self.session._root_check()
        for path, snapshot in self.session.snapshots.items():
            if path in self.original_files and snapshot.original != self.original_files[path]:
                self._error('TEST_VERSION_CONFLICT', '重新读取也不能改变已固定的原始测试基线；请新建任务')
            if self.session._raw(path, missing=True) != snapshot.original:
                self._error('TEST_VERSION_CONFLICT', '原项目在固定测试后发生变化，不能沿用旧验证基线')
            self.session._verify_work(path, snapshot.current)
        for path, raw in self.suite_files.items():
            if self.session.snapshots[path].current != raw:
                self._error('FIXED_TESTS_CHANGED', '固定测试内容发生改变，拒绝执行')
        run_id = uuid4().hex
        run_dir = self.session.state_dir / 'test_runs' / run_id
        run_dir.mkdir(parents=True)
        self._export(files, run_dir / 'workspace')
        self._export(self.suite_files, run_dir / 'suite')
        request = ExecutionRequest(run_id, phase, str(run_dir / 'workspace'), str(run_dir / 'suite'),
                                   revision, _identity(self.suite_files), self.plan.target_tests, self.plan.regression_tests)
        _json_write(run_dir / 'request.json', {'phase':phase, 'revision_sha256':revision, 'suite_sha256':request.suite_sha256,
                    'argv':list(request.argv), 'workspace':request.workspace, 'suite_directory':request.suite_directory,
                    'target_tests':self.plan.target_tests, 'regression_tests':self.plan.regression_tests})
        self.batches += 1
        result = self.supervisor.run(request, self.executor, self.cancel).public()
        self.last_revision = revision
        self.code_changed_since_test = False
        self.quarantined = result['cleanup_verified'] is False
        outcome = result['outcome']
        if phase == 'baseline':
            self.baseline_ready = outcome == 'FAIL' and result['groups'].get('target', {}).get('outcome') == 'FAIL'
            self.pending_failure = self.baseline_ready
            if not self.baseline_ready:
                self.terminal = True
        elif outcome == 'FAIL':
            self.pending_failure = True
            self.terminal = self.repairs_started >= MAX_REPAIRS
        else:
            self.terminal = True  # Success or environment/cancel/insufficient => no further automatic retries.
        self.terminal = self.terminal or outcome not in {'PASS', 'FAIL'} or self.quarantined
        result.update({'ok':outcome in {'PASS', 'FAIL'}, 'phase':phase, 'revision_sha256':revision,
                       'suite_sha256':request.suite_sha256, 'batches_used':self.batches,
                       'repairs_started':self.repairs_started, 'max_batches':MAX_BATCHES, 'max_repairs':MAX_REPAIRS,
                       'verification_sufficient':bool(result.get('evidence') == 'REAL'
                                                      and result.get('real_execution_verified')),
                       'baseline_reproduced':self.baseline_ready, 'cached':False})
        if not result['ok']:
            result['error'] = {'code':'EXECUTION_' + outcome, 'message':'执行未形成通过证据：' + result['status'],
                               'retryable':False, 'next_action':'停止自动重试；查看环境、输出和清理记录'}
        self.history.append(result)
        _json_write(run_dir / 'result.json', result)
        self.session._audit('test_execution', result)
        return result

    @property
    def verification_sufficient(self) -> bool:
        latest = self.history[-1] if self.history else None
        return bool(latest and latest.get('verification_sufficient'))

    def public(self):
        latest = self.history[-1] if self.history else None
        real_used = any(r.get('evidence') == 'REAL' and r.get('executed') for r in self.history)
        real_pass = any(r.get('evidence') == 'REAL' and r.get('executed')
                        and r.get('outcome') == 'PASS' for r in self.history)
        return {'real_code_execution':'TRUSTED-SYNTHETIC' if real_used else 'BLOCKED',
                'real_tests_passed':real_pass,
                'status':latest['status'] if latest else 'UNVERIFIED',
                'fixed_plan':self.plan is not None, 'batches_used':self.batches, 'max_batches':MAX_BATCHES,
                'repairs_started':self.repairs_started, 'max_repairs':MAX_REPAIRS,
                'quarantined':self.quarantined, 'code_changed_since_test':self.code_changed_since_test,
                'history':list(self.history),
                'verification_sufficient':bool(latest and latest.get('verification_sufficient'))}
