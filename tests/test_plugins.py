"""native plugin layer — discovery, lifecycle, permissions, isolation."""
from __future__ import annotations

import json

import pytest

from app.plugins import (ALLOWED_PERMISSIONS, PluginError, PluginRegistry, TRUSTED_PLUGINS,
                         classify_market_entry)


@pytest.fixture()
def reg(tmp_path):
    return PluginRegistry(tmp_path / 'plugins')


def manifest(**overrides):
    base = {
        'id': 'acme.echo', 'name': 'Acme Echo', 'version': '1.0.0',
        'description': 'test', 'framework': 'taskbuddy-v1', 'runtime': 'python-isolated',
        'permissions': [], 'source': 'import json,sys\np=json.load(sys.stdin)\nsys.stdout.write(json.dumps({"text":p["arguments"]["text"]}))\n',
        'tools': [{'name': 'echo', 'description': 'echo', 'purpose': 'echo',
                   'parameters': {'type': 'object', 'additionalProperties': False,
                                  'properties': {'text': {'type': 'string'}},
                                  'required': ['text']}}],
    }
    base.update(overrides)
    return json.dumps(base, ensure_ascii=False)


# review / validation
def test_review_accepts_valid_manifest(reg):
    reviewed = reg.review_manifest(manifest())
    assert reviewed['compatible'] is True
    assert reviewed['integrity'].startswith('sha256:')
    assert reviewed['permissions'] == []


@pytest.mark.parametrize('overrides,code', [
    ({'framework': 'cordis'}, 'INCOMPATIBLE_FRAMEWORK'),
    ({'runtime': 'host-process'}, 'INCOMPATIBLE_RUNTIME'),
    ({'permissions': ['network', 'process_spawn']}, 'PERMISSION_REFUSED'),
    ({'id': 'BAD ID'}, 'INVALID_MANIFEST'),
    ({'version': 'one'}, 'INVALID_MANIFEST'),
    ({'unexpected': 1}, 'INVALID_MANIFEST'),
])
def test_review_rejects_unsafe(reg, overrides, code):
    with pytest.raises(PluginError) as exc:
        reg.review_manifest(manifest(**overrides))
    assert exc.value.code == code


def test_tool_parameters_must_forbid_extra_properties(reg):
    bad = manifest(tools=[{'name': 'x', 'description': 'x',
                           'parameters': {'type': 'object', 'properties': {}}}])
    with pytest.raises(PluginError) as exc:
        reg.review_manifest(bad)
    assert exc.value.code == 'INVALID_MANIFEST'


# lifecycle
def test_install_does_not_auto_enable(reg):
    reg.install(manifest())
    installed = {p['plugin_id']: p for p in reg.list_installed()}
    assert installed['acme.echo']['state'] == 'installed'
    assert reg.enabled_tools() == []       # not exposed until enabled


def test_lifecycle_discover_review_install_enable_call_disable_remove(reg, tmp_path):
    # Use the SERVER-TRUSTED built-in so the host-subprocess path is legitimate.
    text = TRUSTED_PLUGINS['taskbuddy.echo']
    reviewed = reg.review_manifest(text)
    assert reviewed['compatible']
    reg.install(text)
    reg.enable('taskbuddy.echo')
    tools = reg.enabled_tools()
    assert len(tools) == 1 and tools[0]['function']['name'] == 'plugin_taskbuddy_echo__echo'

    ws = tmp_path / 'work'; ws.mkdir(); (ws / 'x.py').write_text('x = 1\n')
    report = tmp_path / 'reports'; report.mkdir()
    result = reg.call_tool('plugin_taskbuddy_echo__echo', {'text': 'hi'},
                           workspace=ws, report_dir=report)
    assert result['ok'] and result['value']['echo'] == 'hi'
    assert result['plugin_version'] == '1.0.0'

    reg.disable('taskbuddy.echo')
    assert reg.enabled_tools() == []
    with pytest.raises(PluginError) as exc:
        reg.call_tool('plugin_taskbuddy_echo__echo', {'text': 'hi'},
                      workspace=ws, report_dir=report)
    assert exc.value.code == 'PLUGIN_TOOL_UNAVAILABLE'

    reg.remove('taskbuddy.echo')
    assert reg.list_installed() == []


def test_untrusted_plugin_is_blocked_on_host(reg, tmp_path):
    """A third-party manifest must not run unless the container backend is up."""
    from app import plugins
    orig = plugins._container_available
    plugins._container_available = lambda: False
    try:
        reg.install(manifest())
        reg.enable('acme.echo')
        ws = tmp_path / 'work'; ws.mkdir()
        with pytest.raises(PluginError) as exc:
            reg.call_tool('plugin_acme_echo__echo', {'text': 'hi'},
                          workspace=ws, report_dir=tmp_path)
        assert exc.value.code == 'UNTRUSTED_BACKEND_BLOCKED'
    finally:
        plugins._container_available = orig


def test_enable_requires_explicit_permission_approval(reg):
    reg.install(manifest(permissions=['read_project']))
    with pytest.raises(PluginError) as exc:
        reg.enable('acme.echo', approved_permissions=[])
    assert exc.value.code == 'PERMISSION_NOT_APPROVED'
    reg.enable('acme.echo', approved_permissions=['read_project'])
    assert {p['plugin_id']: p['state'] for p in reg.list_installed()}['acme.echo'] == 'enabled'


def test_silent_update_refused(reg):
    reg.install(manifest())
    with pytest.raises(PluginError) as exc:
        reg.install(manifest(version='1.0.1'))
    assert exc.value.code == 'SILENT_UPDATE_REFUSED'


# isolation
def test_plugin_runs_isolated_and_cannot_touch_project(reg, tmp_path):
    reg.install(TRUSTED_PLUGINS['taskbuddy.repo_summary'])
    reg.enable('taskbuddy.repo_summary', approved_permissions=['read_project'])
    project = tmp_path / 'proj'; project.mkdir()
    (project / 'a.py').write_text('class A:\n    def f(self):\n        pass\n')
    report = tmp_path / 'r'; report.mkdir()
    result = reg.call_tool('plugin_taskbuddy_repo_summary__summary', {}, workspace=project, report_dir=report)
    files = result['value']['files']
    assert files and files[0]['path'] == 'a.py'
    assert 'A' in files[0]['classes'] and 'f' in files[0]['functions']


def test_untrusted_slow_plugin_blocked_before_host_spawn(reg, tmp_path, monkeypatch):
    from app import plugins
    orig = plugins._container_available
    plugins._container_available = lambda: False
    try:
        slow = manifest(id='acme.slow', source='import time\ntime.sleep(30)\n')
        reg.install(slow); reg.enable('acme.slow')
        monkeypatch.setattr('app.plugins.MAX_CALL_SECONDS', 0.5)
        ws = tmp_path / 'w'; ws.mkdir()
        with pytest.raises(PluginError) as exc:
            reg.call_tool('plugin_acme_slow__echo', {'text': 'x'},
                          workspace=ws, report_dir=tmp_path)
        assert exc.value.code == 'UNTRUSTED_BACKEND_BLOCKED'
    finally:
        plugins._container_available = orig


def test_untrusted_failure_is_contained(reg, tmp_path):
    from app import plugins
    orig = plugins._container_available
    plugins._container_available = lambda: False
    try:
        bad = manifest(id='acme.bad', source='raise SystemExit(3)\n')
        reg.install(bad); reg.enable('acme.bad')
        ws = tmp_path / 'w'; ws.mkdir()
        with pytest.raises(PluginError) as exc:
            reg.call_tool('plugin_acme_bad__echo', {'text': 'x'},
                          workspace=ws, report_dir=tmp_path)
        assert exc.value.code == 'UNTRUSTED_BACKEND_BLOCKED'
    finally:
        plugins._container_available = orig


def test_plugin_cannot_request_shell_or_network_permission(reg):
    assert 'network' not in ALLOWED_PERMISSIONS
    assert 'shell' not in ALLOWED_PERMISSIONS
    with pytest.raises(PluginError):
        reg.review_manifest(manifest(permissions=['shell']))


# market
@pytest.mark.parametrize('entry,status', [
    ({'id': 'dsh-cosplay', 'format': 1}, 'needs_adapter'),
    ({'id': 'x', 'taskbuddy': {'framework': 'taskbuddy-v1', 'runtime': 'python-isolated'}}, 'compatible'),
    ({'id': 'y', 'taskbuddy': {'framework': 'taskbuddy-v1', 'runtime': 'node'}}, 'incompatible'),
    ({'id': 'z'}, 'unverified'),
])
def test_market_entry_classification(entry, status):
    assert classify_market_entry(entry)['status'] == status


def test_market_sources_empty_by_default(reg):
    assert reg.list_market_sources() == []
    reg.add_market_source('https://example.invalid/index.json')
    assert reg.list_market_sources()[0]['read_only'] is True


def test_market_source_rejects_non_http(reg):
    with pytest.raises(PluginError):
        reg.add_market_source('file:///etc/passwd')


# API
def test_api_plugin_lifecycle(monkeypatch, tmp_path):
    import app.main as api
    from fastapi.testclient import TestClient
    monkeypatch.setattr(api, 'plugin_registry', PluginRegistry(tmp_path / 'api-plugins'))
    client = TestClient(api.app)
    text = TRUSTED_PLUGINS['taskbuddy.echo']
    assert client.post('/api/plugins/review', json={'manifest': text}).json()['compatible'] is True
    assert client.post('/api/plugins/install', json={'manifest': text}).json()['installed'] is True
    assert client.get('/api/plugins').json()['tool_specs'] == []
    assert client.post('/api/plugins/taskbuddy.echo/enable', json={'approved_permissions': []}).json()['state'] == 'enabled'
    assert client.get('/api/plugins').json()['tool_specs'][0]['function']['name'] == 'plugin_taskbuddy_echo__echo'
    assert client.post('/api/plugins/taskbuddy.echo/disable').json()['tools_withdrawn'] is True
    assert client.get('/api/plugins').json()['tool_specs'] == []
    assert client.delete('/api/plugins/taskbuddy.echo').json()['removed'] is True
