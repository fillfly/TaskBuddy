"""C3-B offline unit tests for the real container executor boundary."""
from __future__ import annotations

import json
import os
from pathlib import Path
from threading import Event

import pytest

from app.execution import (ExecutionRequest, ExecutionSupervisor, ExecutionPolicy,
                           RUNNER_ARGV, TRUSTED_TEST_IMAGE_ID, planned_docker_argv,
                           real_execution_accepted)
from app.real_executor import RealContainerExecutor, RealExecutionError, trusted_directory_allowed
from tests.execution_support import FakeClock


def request(tmp_path, **overrides):
    (tmp_path / 'ws').mkdir(exist_ok=True)
    (tmp_path / 'suite').mkdir(exist_ok=True)
    (tmp_path / 'ws' / 'app.py').write_text('x = 1\n', encoding='utf-8')
    (tmp_path / 'suite' / 'target_case.py').write_text('def test_t(): assert True\n', encoding='utf-8')
    base = dict(run_id='a' * 32, phase='baseline', workspace=str(tmp_path / 'ws'),
                suite_directory=str(tmp_path / 'suite'), revision_sha256='b' * 64,
                suite_sha256='c' * 64, target_tests=('checks/target_case.py',),
                regression_tests=('checks/regression_case.py',), argv=RUNNER_ARGV)
    return ExecutionRequest(**{**base, **overrides})


class FakeTransport:
    """Records docker argv; returns scripted results. Never touches WSL."""

    def __init__(self, results=None):
        self.calls = []
        self.results = results or {}

    def docker(self, args, *, timeout=120):
        self.calls.append(('docker', list(args)))
        verb = args[0]
        for matcher, (code, out) in self.results.items():
            if matcher == verb:
                return code, out, b''
        return 0, b'', b''

    def run(self, argv_tail, *, input_bytes=None, timeout=120, as_user='taskbuddy'):
        self.calls.append(('run', list(argv_tail)))
        return 0, b'', b''

    def popen(self, args, *, stdout, stderr):
        self.calls.append(('popen', list(args)))
        import subprocess
        return subprocess.Popen(['cmd', '/c', 'exit 0'], stdout=stdout, stderr=stderr)


def test_gate_requires_explicit_acceptance_token(monkeypatch):
    monkeypatch.delenv('TASKBUDDY_REAL_EXECUTION', raising=False)
    assert real_execution_accepted() is False
    monkeypatch.setenv('TASKBUDDY_REAL_EXECUTION', 'I-ACCEPT-TRUSTED-SYNTHETIC-ONLY')
    assert real_execution_accepted() is True
    monkeypatch.setenv('TASKBUDDY_REAL_EXECUTION', 'yes')
    assert real_execution_accepted() is False


def test_trusted_directory_allowlist(tmp_path, monkeypatch):
    from app import real_executor
    data = {'authorized_directories': [str(tmp_path / 'trusted')]}
    monkeypatch.setattr(real_executor, 'TRUSTED_PROJECTS_FILE', tmp_path / 'trusted_projects.json')
    real_executor.TRUSTED_PROJECTS_FILE.write_text(json.dumps(data), encoding='utf-8')
    assert trusted_directory_allowed(str(tmp_path / 'trusted')) is True
    assert trusted_directory_allowed(str(tmp_path / 'other')) is False
    assert trusted_directory_allowed(str(tmp_path / 'trusted' / 'sub')) is False
    assert trusted_directory_allowed('T:\\elsewhere') is False
    real_executor.TRUSTED_PROJECTS_FILE.write_text('{broken', encoding='utf-8')
    assert trusted_directory_allowed(str(tmp_path / 'trusted')) is False


def test_planned_docker_argv_matches_verified_c2bv_flag_set():
    argv = planned_docker_argv('a' * 32, TRUSTED_TEST_IMAGE_ID, ExecutionPolicy())
    joined = ' '.join(argv)
    for flag in ('--network=none', '--read-only', '--cap-drop=ALL', 'no-new-privileges',
                 '--user', '65532:65532', '--memory', '256m', '--pids-limit', '64',
                 '--init', '--tmpfs', '/tmp:rw,nosuid,nodev,noexec,size=67108864'):
        assert flag in joined
    assert '--entrypoint' in joined and RUNNER_ARGV[-1] == '/suite/plan.json'
    assert '--pull=never' in joined
    with pytest.raises(ValueError):
        planned_docker_argv('short', TRUSTED_TEST_IMAGE_ID, ExecutionPolicy())
    with pytest.raises(ValueError):
        planned_docker_argv('a' * 32, 'malicious-image:latest', ExecutionPolicy())
    with pytest.raises(ValueError):
        planned_docker_argv('a' * 32, 'ubuntu:22.04', ExecutionPolicy())
    one_shot = planned_docker_argv('a' * 32, 'taskbuddy-run-abc123:run', ExecutionPolicy())
    assert 'taskbuddy-run-abc123:run' in one_shot


def test_supervisor_rejects_real_without_acceptance_token(tmp_path, monkeypatch):
    monkeypatch.delenv('TASKBUDDY_REAL_EXECUTION', raising=False)
    executor = RealContainerExecutor(transport=FakeTransport())
    result = ExecutionSupervisor().run(request(tmp_path), executor, Event())
    assert result.outcome == 'BLOCKED' and result.evidence == 'NONE'
    assert not any(call[0] == 'docker' for call in executor.transport.calls)


def test_supervisor_real_happy_path_marks_executed(tmp_path, monkeypatch):
    monkeypatch.setenv('TASKBUDDY_REAL_EXECUTION', 'I-ACCEPT-TRUSTED-SYNTHETIC-ONLY')
    report_line = b'TASKBUDDY_REPORT:' + json.dumps({
        'target': {'exit_code': 1, 'collected': 2, 'passed': 1, 'failed': 1, 'skipped': 0, 'errors': 0},
        'regression': {'exit_code': 0, 'collected': 2, 'passed': 2, 'failed': 0, 'skipped': 0, 'errors': 0},
    }).encode() + b'\n'

    class ExitingTransport(FakeTransport):
        def popen(self, args, *, stdout, stderr):
            self.calls.append(('popen', list(args)))
            import subprocess, tempfile, os as _os
            script = tempfile.NamedTemporaryFile('wb', suffix='.cmd', delete=False)
            script.write(b'@echo ' + report_line.replace(b'\n', b'') + b'\r\n@exit /b 1\r\n')
            script.close()
            return subprocess.Popen([script.name], stdout=stdout, stderr=stderr)

    executor = RealContainerExecutor(transport=ExitingTransport())
    supervisor = ExecutionSupervisor()
    result = supervisor.run(request(tmp_path), executor, Event())
    assert result.evidence == 'REAL' and result.executed is True
    assert result.outcome == 'FAIL' and result.exit_code == 1
    assert result.groups['target']['outcome'] == 'FAIL'
    assert result.groups['regression']['outcome'] == 'PASS'
    assert result.cleanup_verified is True
    verbs = [call[1][0] for call in executor.transport.calls if call[0] == 'docker']
    assert verbs.count('create') == 2  # helper + execution container
    assert verbs.count('start') == 1   # helper; execution container starts via attached popen
    assert 'rm' in verbs and 'rmi' in verbs  # container and one-shot image cleanup


def test_supervisor_real_cleanup_failure_blocks_pass(tmp_path, monkeypatch):
    monkeypatch.setenv('TASKBUDDY_REAL_EXECUTION', 'I-ACCEPT-TRUSTED-SYNTHETIC-ONLY')

    class DirtyTransport(FakeTransport):
        def docker(self, args, *, timeout=120):
            if args[0] == 'ps':  # pretend the container still exists after rm
                return 0, b'abc123\n', b''
            return super().docker(args, timeout=timeout)

    executor = RealContainerExecutor(transport=DirtyTransport())
    result = ExecutionSupervisor().run(request(tmp_path), executor, Event())
    assert result.outcome == 'CLEANUP_ERROR' and result.cleanup_verified is False
    public = result.public()
    assert public['evidence'] == 'REAL' and public['real_execution_verified'] is False


def test_open_rejects_non_hex_run_id(tmp_path):
    executor = RealContainerExecutor(transport=FakeTransport())
    with pytest.raises(RealExecutionError):
        executor.open(request(tmp_path, run_id='z' * 32), ExecutionPolicy())


def test_stage_input_builds_tar_with_plan(tmp_path, monkeypatch):
    (tmp_path / 'ws').mkdir()
    (tmp_path / 'ws' / 'app.py').write_text('x = 1\n', encoding='utf-8')
    (tmp_path / 'suite').mkdir()
    (tmp_path / 'suite' / 'checks').mkdir()
    (tmp_path / 'suite' / 'checks' / 't.py').write_text('def test_x(): pass\n', encoding='utf-8')
    executor = RealContainerExecutor(transport=FakeTransport())
    captured = {}
    real_run = executor.transport.run

    def spy(argv_tail, **kwargs):
        if any('tar' in part for part in argv_tail):
            captured['tar_input'] = kwargs['input_bytes']
            captured['argv'] = argv_tail
            return 0, b'', b''
        return real_run(argv_tail, **kwargs)

    executor.transport.run = spy
    executor._stage_input(request(tmp_path), '/home/taskbuddy/taskbuddy-runs/x')
    import io, tarfile
    archive = tarfile.open(fileobj=io.BytesIO(captured['tar_input']))
    names = archive.getnames()
    assert 'workspace' in names and 'suite' in names and 'suite/plan.json' in names
    plan = json.load(archive.extractfile('suite/plan.json'))
    assert plan['target_tests'] == ['checks/target_case.py']
    assert plan['regression_tests'] == ['checks/regression_case.py']
    assert '/usr/bin/tar' in captured['argv'] and '-C' in captured['argv']
