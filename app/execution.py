"""Execution policy and lifecycle supervision.

DisabledExecutor is the default. The optional WSL transport lives in
real_executor and requires a trusted project and explicit opt-in.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import os
import re
import time
from threading import Event
from typing import Literal, Protocol

EVIDENCE = Literal['NONE', 'MOCK', 'REAL']
RUNNER_ARGV = ('/usr/local/bin/python', '-I', '/opt/taskbuddy/runner.py', '--plan', '/suite/plan.json')
REQUIRED_CONTROLS = frozenset({'isolated_workspace', 'no_external_network', 'non_privileged',
                               'cpu_memory_pids_limits', 'timeout_and_cancel', 'verified_cleanup',
                               'trusted_immutable_environment', 'no_host_secrets_or_socket'})
# The image contains the fixed runner and its offline dependencies.
TRUSTED_TEST_IMAGE_ID = 'sha256:1b7822c412868ff542bd4b76b7831a8ab164c6ea5dc184d22265067d027bffe1'
REAL_ACCEPTANCE_TOKEN = 'I-ACCEPT-TRUSTED-SYNTHETIC-ONLY'


def real_execution_accepted() -> bool:
    """Independent operator gate: real containers run ONLY for trusted
    synthetic projects, never for arbitrary/untrusted repositories."""
    return os.environ.get('TASKBUDDY_REAL_EXECUTION') == REAL_ACCEPTANCE_TOKEN


@dataclass(frozen=True)
class ExecutionPolicy:
    cpu_count: float = 1.0
    memory_mib: int = 256
    pids_limit: int = 64
    wall_seconds: float = 15.0
    max_output_bytes: int = 12000
    network: str = 'none'
    user: str = '65532:65532'
    read_only_root: bool = True

    def __post_init__(self):
        if not (0 < self.cpu_count <= 1 and 32 <= self.memory_mib <= 512 and 1 <= self.pids_limit <= 64
                and 0 < self.wall_seconds <= 30 and 1 <= self.max_output_bytes <= 16000
                and self.network == 'none' and self.user == '65532:65532' and self.read_only_root is True):
            raise ValueError('Unsafe execution policy')


@dataclass(frozen=True)
class ExecutionRequest:
    run_id: str
    phase: Literal['baseline', 'candidate']
    workspace: str  # An immutable task-owned export, never the original root.
    suite_directory: str
    revision_sha256: str
    suite_sha256: str
    target_tests: tuple[str, ...]
    regression_tests: tuple[str, ...]
    argv: tuple[str, ...] = RUNNER_ARGV


@dataclass
class PollFrame:
    stdout: bytes = b''
    stderr: bytes = b''
    finished: bool = False
    exit_code: int | None = None
    report: dict | None = None


class ExecutionHandle(Protocol):
    """poll must be nonblocking; cleanup must verify the whole environment gone."""
    def poll(self) -> PollFrame: ...
    def terminate(self) -> None: ...
    def cleanup(self) -> bool: ...


class Executor(Protocol):
    evidence: EVIDENCE
    controls: frozenset[str]
    def open(self, request: ExecutionRequest, policy: ExecutionPolicy) -> ExecutionHandle: ...
    def cleanup_orphans(self, run_id: str) -> bool: ...


class ExecutionUnavailable(RuntimeError):
    pass


class DisabledExecutor:
    evidence = 'NONE'
    controls = frozenset()
    reason = 'REAL_CODE_EXECUTION=BLOCKED: 无已验收隔离运行时、固定可信 pytest 镜像及真实执行适配器'

    def open(self, request, policy):
        raise ExecutionUnavailable(self.reason)

    def cleanup_orphans(self, run_id):
        return True  # No environment was created.


def classify_group(report: dict | None) -> str:
    if not isinstance(report, dict):
        return 'ENVIRONMENT_ERROR'
    fields = ('exit_code', 'collected', 'passed', 'failed', 'skipped', 'errors')
    if any(type(report.get(k)) is not int or report[k] < 0 for k in fields):
        return 'ENVIRONMENT_ERROR'
    if report['exit_code'] in {2, 3, 4} or report['errors']:
        return 'ENVIRONMENT_ERROR'
    if report['exit_code'] == 5 or report['collected'] == 0 or report['skipped']:
        return 'INSUFFICIENT'
    if report['exit_code'] == 1 and report['failed'] > 0:
        return 'FAIL'
    if (report['exit_code'] == 0 and report['failed'] == 0 and report['passed'] > 0
            and report['passed'] == report['collected']):
        return 'PASS'
    return 'ENVIRONMENT_ERROR'


@dataclass
class ExecutionResult:
    run_id: str
    outcome: str = 'BLOCKED'
    evidence: EVIDENCE = 'NONE'
    executed: bool = False
    actual_command: list[str] | None = None
    simulated_command: list[str] | None = None
    exit_code: int | None = None
    stdout: str = ''
    stderr: str = ''
    duration_seconds: float = 0
    truncated: bool = False
    cleanup_verified: bool | None = None
    exception: str | None = None
    groups: dict = field(default_factory=dict)
    policy: dict = field(default_factory=dict)

    def public(self):
        data = asdict(self)
        data['status'] = ('SIMULATED_' + self.outcome) if self.evidence == 'MOCK' else self.outcome
        if self.evidence == 'MOCK':
            for group_result in data['groups'].values():
                group_result['status'] = 'SIMULATED_' + group_result['outcome']
        data['real_execution_verified'] = self.evidence == 'REAL' and self.executed and self.outcome == 'PASS'
        return data


class ExecutionSupervisor:
    def __init__(self, policy: ExecutionPolicy | None = None, *, clock=time.monotonic, sleep=time.sleep):
        self.policy = policy or ExecutionPolicy()
        self.clock, self.sleep = clock, sleep

    def run(self, request: ExecutionRequest, executor: Executor, cancel: Event) -> ExecutionResult:
        result = ExecutionResult(run_id=request.run_id, policy=asdict(self.policy))
        # No config flag alone enables REAL: an accepted transport must exist AND
        # the independent TASKBUDDY_REAL_EXECUTION operator token must be set
        # AND the directory must be trusted (checked by the session layer).
        if executor.evidence == 'REAL' and not real_execution_accepted():
            result.exception = ('Real execution adapter exists but TASKBUDDY_REAL_EXECUTION '
                                'acceptance token is not set; trusted synthetic execution stays BLOCKED')
            return result
        if executor.evidence not in ('MOCK', 'REAL'):
            result.exception = getattr(executor, 'reason', 'Real execution adapter is not accepted in this release')
            return result
        if request.argv != RUNNER_ARGV or not REQUIRED_CONTROLS.issubset(executor.controls):
            result.exception = 'Executor policy/command contract rejected'
            return result
        result.evidence = executor.evidence
        result.simulated_command = list(request.argv) if executor.evidence == 'MOCK' else None
        result.actual_command = list(request.argv) if executor.evidence == 'REAL' else None
        if cancel.is_set():
            result.outcome = 'CANCELLED'
            return result
        handle = None
        stdout, stderr = bytearray(), bytearray()
        started = self.clock()
        stop = False
        try:
            handle = executor.open(request, self.policy)
            # executed means actual target execution only. Mock never sets it.
            while True:
                if cancel.is_set():
                    result.outcome, stop = 'CANCELLED', True
                    break
                if self.clock() - started >= self.policy.wall_seconds:
                    result.outcome, stop = 'TIMEOUT', True
                    break
                frame = handle.poll()
                for destination, raw in ((stdout, frame.stdout), (stderr, frame.stderr)):
                    available = self.policy.max_output_bytes - len(stdout) - len(stderr)
                    destination.extend(raw[:available])
                    if len(raw) > available:
                        result.truncated = True
                if result.truncated:
                    result.outcome, stop = 'OUTPUT_LIMIT', True
                    break
                if frame.finished:
                    result.exit_code = frame.exit_code
                    if executor.evidence == 'REAL' and frame.exit_code is not None:
                        result.executed = True
                    report = frame.report if isinstance(frame.report, dict) else {}
                    result.groups = {name: {'outcome':classify_group(report.get(name)), 'summary':report.get(name)}
                                     for name in ('target', 'regression')}
                    outcomes = {g['outcome'] for g in result.groups.values()}
                    if 'ENVIRONMENT_ERROR' in outcomes or frame.exit_code not in (0, 1):
                        result.outcome = 'ENVIRONMENT_ERROR'
                    elif 'INSUFFICIENT' in outcomes:
                        result.outcome = 'INSUFFICIENT'
                    elif 'FAIL' in outcomes and frame.exit_code == 1:
                        result.outcome = 'FAIL'
                    elif outcomes == {'PASS'} and frame.exit_code == 0:
                        result.outcome = 'PASS'
                    else:
                        result.outcome = 'ENVIRONMENT_ERROR'
                    break
                self.sleep(0.01)
        except Exception as exc:
            result.outcome, result.exception, stop = 'EXECUTION_ERROR', type(exc).__name__, True
        finally:
            if handle is not None:
                if stop:
                    try:
                        handle.terminate()
                    except Exception as exc:
                        result.exception = 'terminate: ' + type(exc).__name__
                try:
                    result.cleanup_verified = handle.cleanup() is True
                except Exception as exc:
                    result.cleanup_verified = False
                    result.exception = 'cleanup: ' + type(exc).__name__
            else:
                try:
                    result.cleanup_verified = executor.cleanup_orphans(request.run_id) is True
                except Exception:
                    result.cleanup_verified = False
            if result.cleanup_verified is False:
                result.outcome = 'CLEANUP_ERROR'
            result.duration_seconds = round(max(0, self.clock() - started), 6)
            result.stdout = stdout.decode('utf-8', errors='replace')
            result.stderr = stderr.decode('utf-8', errors='replace')
        return result


def planned_docker_argv(run_id: str, image_id: str, policy: ExecutionPolicy) -> list[str]:
    """Container plan for the accepted runtime; never executed with model input.

    image_id is either the immutable trusted base image digest or a locally
    committed one-shot run image (content injected via helper container).
    """
    if not re.fullmatch(r'[0-9a-f]{32}', run_id):
        raise ValueError('Server-generated run ID required')
    if not (re.fullmatch(r'sha256:[0-9a-f]{64}', image_id)
            or re.fullmatch(r'taskbuddy-run-[0-9a-f]+:run', image_id)):
        raise ValueError('Only the trusted base digest or a local one-shot run image allowed')
    return ['docker', 'create', '--pull=never', '--name', 'taskbuddy-' + run_id,
            '--network=none', '--read-only', '--user', policy.user, '--cap-drop=ALL',
            '--security-opt=no-new-privileges:true', '--cpus', str(policy.cpu_count),
            '--memory', f'{policy.memory_mib}m', '--memory-swap', f'{policy.memory_mib}m',
            '--pids-limit', str(policy.pids_limit), '--ulimit', 'nofile=256:256',
            '--init', '--ipc=none', '--workdir=/workspace',
            '--tmpfs', '/tmp:rw,nosuid,nodev,noexec,size=67108864',
            '--env', 'PYTEST_DISABLE_PLUGIN_AUTOLOAD=1', '--env', 'PYTHONDONTWRITEBYTECODE=1',
            '--env', 'PYTEST_ADDOPTS=', '--env', 'HOME=/tmp',
            '--env', 'PYTHONPATH=/workspace',
            '--entrypoint', RUNNER_ARGV[0], image_id, *RUNNER_ARGV[1:]]
