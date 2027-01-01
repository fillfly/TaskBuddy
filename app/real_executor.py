"""Run fixed test suites for trusted synthetic projects in rootless Docker.

The WSL transport copies the suite into a disposable image. Cleanup stops
the container by name and removes the image and staging directory.
"""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
import tarfile
import threading
import time
from pathlib import Path

from .execution import (PollFrame, REQUIRED_CONTROLS, TRUSTED_TEST_IMAGE_ID,
                        planned_docker_argv)

DEFAULT_WSL_EXE = os.environ.get('TASKBUDDY_WSL_EXE', r'C:\Windows\System32\wsl.exe')
DEFAULT_DISTRO = 'TaskBuddy-Sandbox'
RUN_MARKER = b'TASKBUDDY_REPORT:'
STAGING_ROOT = '/home/taskbuddy/taskbuddy-runs'


def _trusted_projects_file() -> Path:
    # Resolved lazily so tests and the desktop launcher can point the data root
    # at a temporary/%LOCALAPPDATA% directory before this module is used.
    from .settings import WORKSPACE_ROOT
    return WORKSPACE_ROOT / 'trusted_projects.json'


TRUSTED_PROJECTS_FILE = _trusted_projects_file()


class RealExecutionError(RuntimeError):
    pass


def trusted_directory_allowed(directory: str) -> bool:
    """Only operator-listed synthetic project roots may use real execution."""
    try:
        entries = json.loads(TRUSTED_PROJECTS_FILE.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    allowed = {os.path.normcase(str(p)) for p in entries.get('authorized_directories', [])
               if isinstance(p, str)}
    return os.path.normcase(os.path.abspath(directory)) in allowed


class WslTransport:
    """Thin wrapper around wsl.exe; injectable for offline unit tests."""

    def __init__(self, wsl_exe: str = DEFAULT_WSL_EXE, distro: str = DEFAULT_DISTRO):
        self.wsl_exe, self.distro = wsl_exe, distro

    def run(self, argv_tail, *, input_bytes=None, timeout=120, as_user='taskbuddy'):
        prefix = [self.wsl_exe, '-d', self.distro]
        if as_user:
            prefix += ['--user', as_user]
        argv = prefix + list(argv_tail)
        proc = subprocess.run(argv, input=input_bytes, capture_output=True, timeout=timeout)
        return proc.returncode, proc.stdout, proc.stderr

    def docker(self, args, *, timeout=120):
        return self.run(['--exec', '/usr/bin/docker', '--host',
                         'unix:///run/user/1000/docker.sock', *args], timeout=timeout)

    def popen(self, args, *, stdout, stderr):
        argv = [self.wsl_exe, '-d', self.distro, '--user', 'taskbuddy', *args]
        return subprocess.Popen(argv, stdout=stdout, stderr=stderr)


class _AttachedHandle:
    """Nonblocking handle over an attached `docker start -a` client."""

    def __init__(self, executor: 'RealContainerExecutor', name: str, run_image: str, process):
        self._executor, self.name, self.run_image = executor, name, run_image
        self._process = process
        self._lock = threading.Lock()
        self._buffers = {'stdout': bytearray(), 'stderr': bytearray()}
        self._sent = {'stdout': 0, 'stderr': 0}
        self._threads = []
        for stream in ('stdout', 'stderr'):
            pipe = getattr(process, stream)
            thread = threading.Thread(target=self._drain, args=(pipe, stream), daemon=True)
            thread.start()
            self._threads.append(thread)

    def _drain(self, pipe, stream):
        try:
            while True:
                chunk = pipe.read1(65536) if hasattr(pipe, 'read1') else pipe.read(65536)
                if not chunk:
                    break
                with self._lock:
                    self._buffers[stream].extend(chunk)
        except (OSError, ValueError):
            pass

    def poll(self) -> PollFrame:
        with self._lock:
            stdout = bytes(self._buffers['stdout'][self._sent['stdout']:])
            stderr = bytes(self._buffers['stderr'][self._sent['stderr']:])
            self._sent['stdout'] = len(self._buffers['stdout'])
            self._sent['stderr'] = len(self._buffers['stderr'])
            whole = bytes(self._buffers['stdout'])
        frame = PollFrame(stdout=stdout, stderr=stderr, finished=False)
        if self._process.poll() is not None:
            frame.finished = True
            frame.exit_code = self._process.returncode
            frame.report = self._parse_report(whole)
        return frame

    @staticmethod
    def _parse_report(whole: bytes):
        for line in reversed(whole.splitlines()):
            if line.startswith(RUN_MARKER):
                try:
                    return json.loads(line[len(RUN_MARKER):].decode('utf-8'))
                except ValueError:
                    return None
        return None

    def terminate(self) -> None:
        # Client death does not stop the container;
        # stop must go through the daemon.
        try:
            self._executor.transport.docker(['stop', '-t', '3', self.name], timeout=30)
        finally:
            if self._process.poll() is None:
                try:
                    self._process.kill()
                except OSError:
                    pass

    def cleanup(self) -> bool:
        return self._executor._cleanup_resources(self.name, self.run_image)


class RealContainerExecutor:
    evidence = 'REAL'
    controls = REQUIRED_CONTROLS

    def __init__(self, image_id: str = TRUSTED_TEST_IMAGE_ID, *, transport=None, sleep=time.sleep):
        self.image_id, self.transport, self._sleep = image_id, transport or WslTransport(), sleep

    # runtime lifecycle
    def ensure_runtime(self) -> None:
        code, _, _ = self.transport.docker(['info', '-f', '{{.ServerVersion}}'], timeout=30)
        if code == 0:
            return
        code, _, err = self.transport.run(
            ['--exec', '/usr/bin/env', 'XDG_RUNTIME_DIR=/run/user/1000',
             '/usr/bin/systemd-run', '--user', '--unit=taskbuddy-docker', '--collect',
             '/usr/bin/dockerd-rootless.sh'], timeout=30)
        if code != 0:
            raise RealExecutionError('rootless daemon start failed: ' + err.decode('utf-8', 'replace')[:200])
        for _ in range(60):
            code, _, _ = self.transport.docker(['info', '-f', '{{.ServerVersion}}'], timeout=30)
            if code == 0:
                return
            self._sleep(1)
        raise RealExecutionError('rootless daemon did not become ready')

    # staging
    def _stage_input(self, request, remote_dir: str) -> None:
        payload = io.BytesIO()
        plan = json.dumps({'target_tests': list(request.target_tests),
                           'regression_tests': list(request.regression_tests)}).encode('utf-8')
        with tarfile.open(fileobj=payload, mode='w') as archive:
            for label, source in (('workspace', request.workspace), ('suite', request.suite_directory)):
                archive.add(source, arcname=label)
            info = tarfile.TarInfo('suite/plan.json')
            info.size = len(plan)
            info.mode = 0o644
            archive.addfile(info, io.BytesIO(plan))
        # Pure argv only: mkdir then tar-from-stdin. remote_dir embeds the
        # hex-validated run id, never model-controlled text.
        code, _, err = self.transport.run(
            ['--exec', '/usr/bin/mkdir', '-p', remote_dir], timeout=30)
        if code != 0:
            raise RealExecutionError('staging mkdir failed: ' + err.decode('utf-8', 'replace')[:200])
        code, _, err = self.transport.run(
            ['--exec', '/usr/bin/tar', '-xf', '-', '-C', remote_dir],
            input_bytes=payload.getvalue(), timeout=120)
        if code != 0:
            raise RealExecutionError('staging tar extract failed: ' + err.decode('utf-8', 'replace')[:200])

    def open(self, request, policy):
        if not re.fullmatch(r'[0-9a-f]{32}', request.run_id):
            raise RealExecutionError('run id must be server-generated hex32')
        self.ensure_runtime()
        name = 'taskbuddy-' + request.run_id
        helper = 'tb-inject-' + request.run_id[:16]
        run_image = f'taskbuddy-run-{request.run_id[:12]}:run'
        remote_dir = f'{STAGING_ROOT}/{request.run_id}'
        self._stage_input(request, remote_dir)
        for step in (
            (['rm', '-f', helper], 30, False),
            (['create', '--name', helper, self.image_id, 'sleep', '300'], 30, True),
            (['start', helper], 30, True),
            (['cp', f'{remote_dir}/workspace', helper + ':/'], 120, True),
            (['cp', f'{remote_dir}/suite', helper + ':/'], 120, True),
            (['commit', helper, run_image], 120, True),
            (['rm', '-f', helper], 30, False),
        ):
            args, timeout, required = step
            code, _, err = self.transport.docker(args, timeout=timeout)
            if required and code != 0:
                self._cleanup_resources(name, run_image)
                raise RealExecutionError('inject step failed ' + ' '.join(args[:2]) + ': '
                                         + err.decode('utf-8', 'replace')[:200])
        argv = planned_docker_argv(request.run_id, run_image, policy)
        code, _, err = self.transport.docker(argv[1:], timeout=60)
        if code != 0:
            self._cleanup_resources(name, run_image)
            raise RealExecutionError('create failed: ' + err.decode('utf-8', 'replace')[:200])
        process = self.transport.popen(
            ['--exec', '/usr/bin/docker', '--host', 'unix:///run/user/1000/docker.sock',
             'start', '-a', name],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return _AttachedHandle(self, name, run_image, process)

    def _cleanup_resources(self, name: str, run_image: str) -> bool:
        ok = True
        code, _, _ = self.transport.docker(['rm', '-f', name], timeout=60)
        ok = ok and code == 0
        code, out, _ = self.transport.docker(
            ['ps', '-aq', '--filter', f'name=^/{name}$'], timeout=30)
        ok = ok and code == 0 and not out.strip()
        if run_image:
            code, _, _ = self.transport.docker(['rmi', '-f', run_image], timeout=60)
            ok = ok and code == 0
        for remote in (f'{STAGING_ROOT}/{name.removeprefix("taskbuddy-")}',):
            self.transport.run(['--exec', '/usr/bin/rm', '-rf', remote], timeout=60)
            code, _, _ = self.transport.run(
                ['--exec', '/usr/bin/bash', '-c', f'test ! -e {remote}'], timeout=30)
            ok = ok and code == 0
        return ok

    def cleanup_orphans(self, run_id: str) -> bool:
        if not re.fullmatch(r'[0-9a-f]{32}', run_id):
            return False
        try:
            self.ensure_runtime()
        except RealExecutionError:
            return False
        return self._cleanup_resources('taskbuddy-' + run_id,
                                       f'taskbuddy-run-{run_id[:12]}:run')
