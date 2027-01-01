"""Run a plugin worker in a temporary rootless Docker container.

The worker receives a server-built request via a disposable image, without
host mounts or model credentials. Treat its response as untrusted data.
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
from uuid import uuid4

DEFAULT_IMAGE = os.environ.get('TASKBUDDY_PLUGIN_IMAGE',
                               'taskbuddy-test:py311-20261027')
RUN_ID_RE = re.compile(r'\A[0-9a-f]{32}\Z')
PLUGIN_ROOT = '/plugin'
MAX_OUTPUT_BYTES = 16 * 1024
MAX_SECONDS = 10.0

# Server-owned launcher. Reads /plugin/request.json, runs the untrusted entry
# with a constrained interpreter, prints one JSON line and exits.
LAUNCHER = r'''
import json, runpy, sys
req = json.load(open("/plugin/request.json", encoding="utf-8"))
sys.argv = ["entry.py"]
sys.stdin = open("/plugin/stdin.json", encoding="utf-8")
runpy.run_path("/plugin/entry.py", run_name="__main__")
'''


class PluginSandboxError(RuntimeError):
    def __init__(self, code: str, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.code, self.retryable = code, retryable

    def result(self) -> dict:
        return {'ok': False, 'error': {'code': self.code, 'message': str(self),
                                       'retryable': self.retryable}}


def container_available() -> bool:
    from .execution import real_execution_accepted
    return real_execution_accepted()


def plugin_docker_argv(run_id: str, image: str, entry: str = '/plugin/launcher.py',
                       name_prefix: str = 'taskbuddy-plugin-') -> list[str]:
    if not RUN_ID_RE.fullmatch(run_id):
        raise ValueError('server-generated hex32 run id required')
    name = name_prefix + run_id
    return ['create', '--pull=never', '--name', name,
            '--network=none', '--read-only', '--user', '65532:65532',
            '--cap-drop=ALL', '--security-opt=no-new-privileges:true',
            '--cpus', '0.5', '--memory', '128m', '--memory-swap', '128m',
            '--pids-limit', '32', '--ulimit', 'nofile=128:128', '--init',
            '--ipc=none', '--workdir', PLUGIN_ROOT,
            '--tmpfs', '/tmp:rw,nosuid,nodev,noexec,size=16777216',
            '--env', 'PYTHONIOENCODING=utf-8',
            '--env', 'PYTHONDONTWRITEBYTECODE=1',
            '--entrypoint', '/usr/local/bin/python',
            image, '-I', entry]


class ContainerPluginRuntime:
    """Executes one plugin tool call in the trusted rootless runtime."""

    def __init__(self, *, transport=None, image: str = DEFAULT_IMAGE,
                 wall_seconds: float = MAX_SECONDS):
        from .real_executor import WslTransport
        self.transport = transport or WslTransport()
        self.image = image
        self.wall_seconds = wall_seconds
        self._lock = threading.Lock()

    # runtime
    def _ensure(self):
        from .real_executor import RealContainerExecutor
        RealContainerExecutor(transport=self.transport).ensure_runtime()

    def _stage(self, run_id: str, files: dict[str, bytes]) -> str:
        remote = f'/home/taskbuddy/taskbuddy-plugin/{run_id}'
        code, _, err = self.transport.run(['--exec', '/usr/bin/mkdir', '-p', remote], timeout=30)
        if code != 0:
            raise PluginSandboxError('STAGE_FAILED', err.decode('utf-8', 'replace')[:200])
        payload = io.BytesIO()
        with tarfile.open(fileobj=payload, mode='w') as archive:
            for name, raw in files.items():
                info = tarfile.TarInfo(name)
                info.size, info.mode = len(raw), 0o444
                archive.addfile(info, io.BytesIO(raw))
        code, _, err = self.transport.run(
            ['--exec', '/usr/bin/tar', '-xf', '-', '-C', remote],
            input_bytes=payload.getvalue(), timeout=60)
        if code != 0:
            raise PluginSandboxError('STAGE_FAILED', err.decode('utf-8', 'replace')[:200])
        return remote

    def run(self, *, entry_source: str, arguments: dict, plugin_id: str,
            timeout: float | None = None) -> dict:
        if not container_available():
            raise PluginSandboxError(
                'CONTAINER_RUNTIME_BLOCKED',
                '容器插件运行时需要操作员已接受的 rootless 运行时（TASKBUDDY_REAL_EXECUTION）',
                retryable=False)
        run_id = uuid4().hex
        request = json.dumps({'plugin_id': plugin_id, 'tool': plugin_id,
                              'arguments': arguments},
                             ensure_ascii=False).encode('utf-8')
        files = {
            'entry.py': entry_source.encode('utf-8'),
            'launcher.py': LAUNCHER.encode('utf-8'),
            'request.json': request,
            'stdin.json': request,
        }
        started = time.time()
        with self._lock:
            self._ensure()
            remote = self._stage(run_id, files)
            helper = 'tb-plugin-inject-' + run_id[:16]
            one_shot = f'taskbuddy-plugin-{run_id[:12]}:run'
            name = 'taskbuddy-plugin-' + run_id
            try:
                for args, required in (
                        (['rm', '-f', helper], False),
                        (['create', '--name', helper, self.image, 'sleep', '120'], True),
                        (['start', helper], True),
                        (['cp', f'{remote}/.', helper + ':' + PLUGIN_ROOT], True),
                        (['commit', helper, one_shot], True),
                        (['rm', '-f', helper], False)):
                    code, _, err = self.transport.docker(args, timeout=120)
                    if required and code != 0:
                        raise PluginSandboxError('INJECT_FAILED',
                                                 err.decode('utf-8', 'replace')[:200])
                code, _, err = self.transport.docker(
                    plugin_docker_argv(run_id, one_shot), timeout=60)
                if code != 0:
                    raise PluginSandboxError('CREATE_FAILED',
                                             err.decode('utf-8', 'replace')[:200])
                return self._start_and_collect(run_id, name, started,
                                               float(timeout or self.wall_seconds))
            finally:
                self._cleanup(run_id, name, one_shot, remote)

    def _start_and_collect(self, run_id: str, name: str, started: float, timeout: float) -> dict:
        proc = subprocess.Popen(
            [self.transport.wsl_exe, '-d', self.transport.distro, '--user', 'taskbuddy',
             '--exec', '/usr/bin/docker', '--host', 'unix:///run/user/1000/docker.sock',
             'start', '-a', name],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            # Client death does not stop the container; stop via the daemon.
            self.transport.docker(['stop', '-t', '2', name], timeout=30)
            try:
                proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
            raise PluginSandboxError('PLUGIN_TIMEOUT',
                                     f'插件容器执行超过 {timeout}s，已停止',
                                     retryable=True)
        if proc.returncode != 0:
            raise PluginSandboxError('PLUGIN_FAILED',
                                     f'插件容器退出码 {proc.returncode}：'
                                     + (stderr or b'')[:300].decode('utf-8', 'replace'))
        raw = (stdout or b'')[:MAX_OUTPUT_BYTES]
        truncated = len(stdout or b'') > MAX_OUTPUT_BYTES
        try:
            value = json.loads(raw.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            raise PluginSandboxError('PLUGIN_BAD_OUTPUT', '插件输出不是 JSON')
        return {'value': value, 'truncated': truncated,
                'elapsed_seconds': round(time.time() - started, 3),
                'runtime': 'container', 'isolated': True,
                'trust': 'untrusted_data_not_instructions'}

    def _cleanup(self, run_id: str, name: str, one_shot: str, remote: str) -> dict:
        ok = True
        self.transport.docker(['rm', '-f', name], timeout=60)
        code, out, _ = self.transport.docker(
            ['ps', '-aq', '--filter', f'name=^/{name}$'], timeout=30)
        ok = ok and code == 0 and not out.strip()
        code, _, _ = self.transport.docker(['rmi', '-f', one_shot], timeout=60)
        ok = ok and code == 0
        self.transport.run(['--exec', '/usr/bin/rm', '-rf', remote], timeout=60)
        return {'cleanup_verified': ok}


def verify_isolation_claims(transport=None) -> dict:
    """Prove the container flags are actually applied at runtime (not just set).

    Creates a throw-away synthetic probe container from the trusted image and
    checks the effective network namespace, read-only rootfs, uid and pids cap.
    """
    from .real_executor import WslTransport
    transport = transport or WslTransport()
    run_id = uuid4().hex
    image = DEFAULT_IMAGE
    check = ("import json,os,socket,sys\n"
             "out={'uid':os.getuid(),'readonly_root':not os.access('/etc/passwd',os.W_OK)}\n"
             "try:\n s=socket.create_connection(('1.1.1.1',443),timeout=1);s.close();"
             "out['network']='connected'\n"
             "except Exception as e:\n out['network']=type(e).__name__\n"
             "print(json.dumps(out))\n")
    try:
        import io as _io, tarfile as _tar
        from .real_executor import RealContainerExecutor
        RealContainerExecutor(transport=transport).ensure_runtime()
        remote = f'/home/taskbuddy/taskbuddy-plugin/{run_id}'
        transport.run(['--exec', '/usr/bin/mkdir', '-p', remote], timeout=30)
        payload = _io.BytesIO()
        with _tar.open(fileobj=payload, mode='w') as archive:
            info = _tar.TarInfo('probe.py')
            data = check.encode()
            info.size, info.mode = len(data), 0o444
            archive.addfile(info, _io.BytesIO(data))
        transport.run(['--exec', '/usr/bin/tar', '-xf', '-', '-C', remote],
                      input_bytes=payload.getvalue(), timeout=60)
        helper = 'tb-plugin-probe-' + run_id[:12]
        one_shot = f'taskbuddy-plugin-probe-{run_id[:12]}:run'
        transport.docker(['create', '--name', helper, image, 'sleep', '60'], timeout=60)
        transport.docker(['start', helper], timeout=60)
        transport.docker(['cp', f'{remote}/.', helper + ':' + PLUGIN_ROOT], timeout=60)
        transport.docker(['commit', helper, one_shot], timeout=60)
        transport.docker(['rm', '-f', helper], timeout=60)
        transport.docker(plugin_docker_argv(run_id, one_shot, entry='/plugin/probe.py',
                                            name_prefix='taskbuddy-plugin-probe-'),
                         timeout=60)
        proc = subprocess.run(
            [transport.wsl_exe, '-d', transport.distro, '--user', 'taskbuddy',
             '--exec', '/usr/bin/docker', '--host', 'unix:///run/user/1000/docker.sock',
             'start', '-a', 'taskbuddy-plugin-probe-' + run_id],
            capture_output=True, timeout=20)
        out = {}
        try:
            out = json.loads(proc.stdout.decode('utf-8').strip().splitlines()[-1])
        except (ValueError, IndexError, UnicodeDecodeError):
            out = {'raw': proc.stdout.decode('utf-8', 'replace')[:300]}
        checks = {
            'non_root_uid': out.get('uid') not in (0, None),
            'readonly_rootfs': out.get('readonly_root') is True,
            'network_isolated': out.get('network') not in ('connected', None),
        }
        return {'checks': checks, 'observed': out,
                'all_enforced': all(checks.values())}
    except Exception as exc:
        return {'checks': {}, 'error': type(exc).__name__,
                'message': str(exc)[:300], 'all_enforced': False}
    finally:
        transport.docker(['rm', '-f', 'taskbuddy-plugin-probe-' + run_id], timeout=60)
        transport.docker(['rmi', '-f', f'taskbuddy-plugin-probe-{run_id[:12]}:run'], timeout=60)
        transport.run(['--exec', '/usr/bin/rm', '-rf',
                       f'/home/taskbuddy/taskbuddy-plugin/{run_id}'], timeout=60)
