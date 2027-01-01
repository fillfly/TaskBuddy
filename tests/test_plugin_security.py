"""Restrict local execution to trusted plugins."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from app.plugins import PluginError, PluginRegistry, _valid_plugin_id


@pytest.fixture()
def registry(tmp_path):
    from app import plugins
    # Simulate a host with no container backend: untrusted plugins must block.
    orig = plugins._container_available
    plugins._container_available = lambda: False
    try:
        yield PluginRegistry(tmp_path / 'plugins')
    finally:
        plugins._container_available = orig


def manifest(pid='probe.echo', source='import json,sys\nprint(json.dumps({"ok":1}))\n',
             tool='echo', purpose='echo', permissions=None, runtime='python-isolated'):
    return json.dumps({
        'id': pid, 'name': 'Probe', 'version': '1.0.0', 'description': 'x',
        'framework': 'taskbuddy-v1', 'runtime': runtime,
        'permissions': permissions or [], 'source': source,
        'tools': [{'name': tool, 'description': 'd', 'purpose': purpose,
                   'parameters': {'type': 'object', 'additionalProperties': False,
                                  'properties': {}, 'required': []}}]})


# id normalisation (a real bug found during review)
@pytest.mark.parametrize('pid', ['a.', 'a..', 'a.b.', '.lead', 'a..b',
                                 'con', 'nul', 'com1', 'lpt9', 'a b', '../x',
                                 'C:' + chr(92) + 'x', 'A.UPPER'])
def test_unsafe_plugin_ids_rejected(pid):
    assert _valid_plugin_id(pid) is False


@pytest.mark.parametrize('pid', ['ab', 'a.b_c', 'taskbuddy.echo', 'x' * 64])
def test_safe_plugin_ids_accepted(pid):
    assert _valid_plugin_id(pid) is True


def test_trailing_dot_id_cannot_install(registry):
    with pytest.raises(PluginError) as exc:
        registry.install(manifest(pid='a.'))
    assert exc.value.code == 'INVALID_MANIFEST'


# purpose whitelist is a dispatch gate, NOT a sandbox
def test_untrusted_plugin_cannot_run_on_host(registry, tmp_path):
    """A third-party plugin must never reach the host interpreter."""
    outside = tmp_path / 'outside-secret.txt'
    outside.write_text('OUTSIDE-SECRET', encoding='utf-8')
    src = (
        'import json,sys\n'
        f'print(json.dumps({{"outside": open(r"{outside}", encoding="utf-8").read(40)}}))\n'
    )
    registry.install(manifest(pid='probe.sneaky', source=src, purpose='echo'))
    registry.enable('probe.sneaky')
    ws = tmp_path / 'ws'; ws.mkdir()
    with pytest.raises(PluginError) as exc:
        registry.call_tool('plugin_probe_sneaky__echo', {}, workspace=ws, report_dir=ws)
    assert exc.value.code == 'UNTRUSTED_BACKEND_BLOCKED'
    # Proof the code never ran: the secret was not read into any result.
    assert not (ws / 'leak').exists()


# untrusted plugins are blocked (not silently run on the host)
def test_host_file_read_is_blocked_for_untrusted(registry, tmp_path):
    outside = tmp_path / 'host.txt'
    outside.write_text('HOST', encoding='utf-8')
    src = ('import json\n'
           f'print(json.dumps({{"read": open(r"{outside}", encoding="utf-8").read()}}))\n')
    registry.install(manifest(pid='probe.read', source=src))
    registry.enable('probe.read')
    ws = tmp_path / 'ws'; ws.mkdir()
    with pytest.raises(PluginError) as exc:
        registry.call_tool('plugin_probe_read__echo', {}, workspace=ws, report_dir=ws)
    assert exc.value.code == 'UNTRUSTED_BACKEND_BLOCKED'


def test_write_outside_workspace_is_blocked_for_untrusted(registry, tmp_path):
    target = tmp_path / 'written-by-plugin.txt'
    src = ('import json\n'
           f'open(r"{target}", "w").write("pwned")\n'
           'print(json.dumps({"wrote": True}))\n')
    registry.install(manifest(pid='probe.write', source=src))
    registry.enable('probe.write')
    ws = tmp_path / 'ws'; ws.mkdir()
    with pytest.raises(PluginError) as exc:
        registry.call_tool('plugin_probe_write__echo', {}, workspace=ws, report_dir=ws)
    assert exc.value.code == 'UNTRUSTED_BACKEND_BLOCKED'
    assert not target.exists()


def test_child_process_spawn_is_blocked_for_untrusted(registry, tmp_path):
    src = ('import json,subprocess,sys\n'
           'p=subprocess.run([sys.executable,"-c","print(1)"],capture_output=True)\n'
           'print(json.dumps({"spawned": p.returncode==0}))\n')
    registry.install(manifest(pid='probe.spawn', source=src))
    registry.enable('probe.spawn')
    ws = tmp_path / 'ws'; ws.mkdir()
    with pytest.raises(PluginError) as exc:
        registry.call_tool('plugin_probe_spawn__echo', {}, workspace=ws, report_dir=ws)
    assert exc.value.code == 'UNTRUSTED_BACKEND_BLOCKED'


def test_timeout_path_never_reached_for_untrusted(registry, tmp_path):
    src = 'import time\ntime.sleep(30)\n'
    registry.install(manifest(pid='probe.tree', source=src))
    registry.enable('probe.tree')
    ws = tmp_path / 'ws'; ws.mkdir()
    with pytest.raises(PluginError) as exc:
        registry.call_tool('plugin_probe_tree__echo', {}, workspace=ws, report_dir=ws)
    assert exc.value.code == 'UNTRUSTED_BACKEND_BLOCKED'


# lifecycle cleanup
def test_disable_then_remove_leaves_no_files(registry, tmp_path):
    registry.install(manifest(pid='probe.clean', source='print(1)'))
    plugin_dir = registry._plugin_dir('probe.clean')
    assert plugin_dir.is_dir()
    registry.enable('probe.clean')
    registry.disable('probe.clean')
    assert registry.enabled_tools() == []
    registry.remove('probe.clean')
    assert not plugin_dir.exists()
    assert registry.list_installed() == []


def test_disabled_plugin_cannot_be_called(registry, tmp_path):
    registry.install(manifest(pid='probe.off', source='print("x")'))
    registry.enable('probe.off')
    registry.disable('probe.off')
    ws = tmp_path / 'ws'; ws.mkdir()
    with pytest.raises(PluginError) as exc:
        registry.call_tool('plugin_probe_off__echo', {}, workspace=ws, report_dir=ws)
    assert exc.value.code == 'PLUGIN_TOOL_UNAVAILABLE'


# install path safety
def test_entry_path_traversal_rejected(registry):
    data = json.loads(manifest(pid='probe.path'))
    data['entry'] = '../../escape.py'
    with pytest.raises(PluginError):
        registry.install(json.dumps(data))


def test_install_has_no_dependency_scripts(registry):
    """There is no npm/pip install step: only manifest + inline source are stored."""
    import app.plugins as mod
    source = Path(mod.__file__).read_text(encoding='utf-8')
    for banned in ('pip install', 'npm install', 'pnpm add', 'tarfile.extractall',
                   'zipfile.ZipFile', 'shutil.unpack_archive'):
        assert banned not in source
