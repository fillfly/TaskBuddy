"""container-runtime plugin path (real runtime optional, must fail closed)."""
from __future__ import annotations

import os

import pytest

from app.plugin_sandbox import (ContainerPluginRuntime, PluginSandboxError,
                                plugin_docker_argv, verify_isolation_claims)


def _runtime_ready() -> bool:
    if os.getenv('TASKBUDDY_TEST_CONTAINERS') != '1':
        return False
    try:
        from app.real_executor import RealContainerExecutor
        RealContainerExecutor().ensure_runtime()
        return True
    except Exception:
        return False


def test_container_plugin_argv_is_hardened():
    argv = plugin_docker_argv('a' * 32, 'sha256:' + 'b' * 64)
    joined = ' '.join(argv)
    for expected in ('--network=none', '--read-only', '--cap-drop=ALL',
                     'no-new-privileges', '--pids-limit', '--memory',
                     '--user', '65532:65532'):
        assert expected in joined
    assert '--volume' not in joined and '-v' not in argv
    assert 'docker.sock' not in joined


def test_container_plugin_rejects_bad_run_id():
    with pytest.raises(ValueError):
        plugin_docker_argv('../../etc', 'sha256:' + 'b' * 64)


def test_runtime_requires_operator_acceptance(monkeypatch):
    monkeypatch.delenv('TASKBUDDY_REAL_EXECUTION', raising=False)
    with pytest.raises(PluginSandboxError) as exc:
        ContainerPluginRuntime().run(entry_source='print(1)', arguments={},
                                     plugin_id='x.y')
    assert exc.value.code == 'CONTAINER_RUNTIME_BLOCKED'


@pytest.mark.skipif(not _runtime_ready(), reason='rootless container runtime unavailable')
def test_container_plugin_e2e_and_isolation(monkeypatch):
    monkeypatch.setenv('TASKBUDDY_REAL_EXECUTION', 'I-ACCEPT-TRUSTED-SYNTHETIC-ONLY')
    runtime = ContainerPluginRuntime()
    entry = ('import json,sys\n'
             'req=json.load(sys.stdin)\n'
             'text=str(req.get("arguments",{}).get("text",""))\n'
             'print(json.dumps({"echo":text}))')
    outcome = runtime.run(entry_source=entry, arguments={'text': 'container-ok'},
                          plugin_id='synthetic.echo')
    assert outcome['value'] == {'echo': 'container-ok'}
    assert outcome['runtime'] == 'container'
    # The same hostile probe that leaked on the host subprocess must be contained.
    probe = ('import json,sys,os,socket\n'
             'out={}\n'
             'try:\n open("/etc/tb-plugin-write","w").write("x");out["write"]="ALLOWED"\n'
             'except Exception as e:\n out["write"]=type(e).__name__\n'
             'try:\n socket.create_connection(("1.1.1.1",443),timeout=1);out["net"]="ALLOWED"\n'
             'except Exception as e:\n out["net"]=type(e).__name__\n'
             'out["uid"]=os.getuid()\n'
             'out["secrets"]=any(k in os.environ for k in ("LLM_API_KEY","OPENAI_API_KEY"))\n'
             'print(json.dumps(out))')
    value = runtime.run(entry_source=probe, arguments={}, plugin_id='probe.hostile')['value']
    assert value['write'] != 'ALLOWED'
    assert value['net'] != 'ALLOWED'
    assert value['uid'] != 0
    assert value['secrets'] is False
    # The flags are not just configured; they are observed in the container.
    claims = verify_isolation_claims()
    assert claims['all_enforced'] is True
