"""reviewed project verification profiles (server-owned, model can't widen)."""
from __future__ import annotations

import json

import pytest

from app.project_profiles import (BLOCKED, PROFILES, STATIC_ONLY, TRUSTED_EXECUTION,
                                  ProjectProfileRegistry, VerificationProfileError,
                                  describe_status)


def make_registry(tmp_path, profiles=None, dirs=None):
    path = tmp_path / 'trusted_projects.json'
    path.write_text(json.dumps({
        'authorized_directories': dirs or [],
        'verification_profiles': profiles or {},
    }), encoding='utf-8')
    return ProjectProfileRegistry(path)


def test_missing_config_means_static_only(tmp_path):
    reg = make_registry(tmp_path)
    assert reg.trust_level(str(tmp_path)) == STATIC_ONLY
    with pytest.raises(VerificationProfileError) as exc:
        reg.require_executable(str(tmp_path))
    assert exc.value.code == 'NO_VERIFICATION_PROFILE'


def test_registered_trusted_profile_allows_execution(tmp_path):
    root = str(tmp_path / 'proj')
    reg = make_registry(tmp_path, {root: {'profile_id': 'pytest-v1',
                                          'trust_level': TRUSTED_EXECUTION}})
    profile = reg.require_executable(root)
    assert profile.profile_id == 'pytest-v1'
    assert profile.allow_network is False


@pytest.mark.parametrize('trust', [STATIC_ONLY, BLOCKED])
def test_non_execution_trust_refused(tmp_path, trust):
    root = str(tmp_path / 'proj')
    reg = make_registry(tmp_path, {root: {'profile_id': 'pytest-v1', 'trust_level': trust}})
    with pytest.raises(VerificationProfileError) as exc:
        reg.require_executable(root)
    assert exc.value.code == 'NOT_TRUSTED_FOR_EXECUTION'


def test_model_cannot_switch_profile(tmp_path):
    root = str(tmp_path / 'proj')
    reg = make_registry(tmp_path, {root: {'profile_id': 'pytest-v1',
                                          'trust_level': TRUSTED_EXECUTION}})
    with pytest.raises(VerificationProfileError) as exc:
        reg.require_executable(root, requested_profile='compileall-v1')
    assert exc.value.code == 'PROFILE_MISMATCH'


def test_network_enabled_profile_refused(tmp_path):
    root = str(tmp_path / 'proj')
    reg = make_registry(tmp_path, {root: {'profile_id': 'pytest-v1',
                                          'trust_level': TRUSTED_EXECUTION,
                                          'allow_network': True}})
    with pytest.raises(VerificationProfileError) as exc:
        reg.require_executable(root)
    assert exc.value.code == 'NETWORK_NOT_ALLOWED'


def test_unknown_profile_id_ignored(tmp_path):
    root = str(tmp_path / 'proj')
    reg = make_registry(tmp_path, {root: {'profile_id': 'evil-custom',
                                          'trust_level': TRUSTED_EXECUTION}})
    assert reg.trust_level(root) == STATIC_ONLY


def test_allowlist_alone_does_not_grant_execution(tmp_path):
    """Being in authorized_directories without a profile must stay STATIC_ONLY."""
    root = str(tmp_path / 'proj')
    path = tmp_path / 'trusted_projects.json'
    path.write_text(json.dumps({'authorized_directories': [root],
                                'verification_profiles': {}}), encoding='utf-8')
    reg = ProjectProfileRegistry(path)
    assert reg.trust_level(root) == STATIC_ONLY


def test_path_is_normalised(tmp_path):
    root = tmp_path / 'proj'
    root.mkdir()
    reg = make_registry(tmp_path, {str(root): {'profile_id': 'pytest-v1',
                                               'trust_level': TRUSTED_EXECUTION}})
    assert reg.require_executable(str(root / '.')) is not None


def test_describe_status_reports_reason(tmp_path):
    reg = make_registry(tmp_path)
    status = describe_status(reg, str(tmp_path))
    assert status['trust_level'] == STATIC_ONLY and status['executable'] is False
    assert 'reason' in status


def test_argv_templates_contain_no_shell():
    for profile in PROFILES.values():
        assert isinstance(profile['argv'], tuple)
        joined = ' '.join(profile['argv'])
        for banned in ('&&', '|', ';', '>', '<', 'sh -c', 'bash -c', 'powershell'):
            assert banned not in joined


def test_api_execution_status_requires_profile(tmp_path, monkeypatch):
    import app.main as api
    from fastapi.testclient import TestClient

    no_profile = ProjectProfileRegistry(tmp_path / 'empty.json')
    monkeypatch.setattr(api, 'project_profiles', no_profile)
    client = TestClient(api.app)
    assert api._profile_allows_execution(str(tmp_path / 'whatever')) is False

    good = tmp_path / 'good.json'
    good.write_text(json.dumps({'authorized_directories': [],
                                'verification_profiles': {
                                    str(tmp_path): {'profile_id': 'pytest-v1',
                                                    'trust_level': TRUSTED_EXECUTION}}}),
                    encoding='utf-8')
    monkeypatch.setattr(api, 'project_profiles', ProjectProfileRegistry(good))
    assert api._profile_allows_execution(str(tmp_path)) is True


def test_unauthorized_profile_refused(tmp_path):
    root = str(tmp_path / 'proj')
    reg = make_registry(tmp_path, {root: {'profile_id': 'pytest-v1',
                                          'trust_level': TRUSTED_EXECUTION,
                                          'authorized': False}})
    with pytest.raises(VerificationProfileError) as exc:
        reg.require_executable(root)
    assert exc.value.code == 'NOT_AUTHORIZED'


@pytest.mark.parametrize('limits', [
    {'cpu_count': 4.0}, {'memory_mib': 4096}, {'pids_limit': 999},
    {'timeout_seconds': 9999}, {'max_output_bytes': 10 ** 9},
])
def test_unsafe_limits_refused(tmp_path, limits):
    root = str(tmp_path / 'proj')
    reg = make_registry(tmp_path, {root: {'profile_id': 'pytest-v1',
                                          'trust_level': TRUSTED_EXECUTION, **limits}})
    with pytest.raises(VerificationProfileError) as exc:
        reg.require_executable(root)
    assert exc.value.code == 'UNSAFE_LIMITS'


def test_public_config_is_auditable(tmp_path):
    root = str(tmp_path / 'proj')
    reg = make_registry(tmp_path, {root: {
        'profile_id': 'pytest-v1', 'trust_level': TRUSTED_EXECUTION,
        'project_identity': 'synthetic-bug-project', 'pinned_version': 'v1.0',
        'image_digest': 'sha256:' + 'a' * 64, 'memory_mib': 256,
        'mount_scope': ['workspace', 'suite']}})
    public = reg.require_executable(root).public()
    assert public['project_identity'] == 'synthetic-bug-project'
    assert public['image_digest'].startswith('sha256:')
    assert public['limits']['memory_mib'] == 256
    assert public['mount_scope'] == ['workspace', 'suite']
    assert public['allow_network'] is False
    assert public['authorized'] is True


def test_api_verification_config_is_read_only_and_explicit(tmp_path, monkeypatch):
    import app.main as api
    from fastapi.testclient import TestClient
    project = tmp_path / 'proj'; project.mkdir()
    trust = tmp_path / 'trusted.json'
    trust.write_text(json.dumps({
        'authorized_directories': [str(project)],
        'verification_profiles': {str(project): {
            'profile_id': 'pytest-v1', 'trust_level': TRUSTED_EXECUTION,
            'project_identity': 'demo', 'image_digest': 'sha256:' + 'b' * 64}}}),
        encoding='utf-8')
    from app.project_profiles import ProjectProfileRegistry
    monkeypatch.setattr(api, 'project_profiles', ProjectProfileRegistry(trust))
    monkeypatch.setattr('app.real_executor.TRUSTED_PROJECTS_FILE', trust)
    client = TestClient(api.app)
    resp = client.get('/api/coding/verification-config', params={'directory': str(project)})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body['model_can_override'] is False
    assert body['gates']['verification_profile'] is True
    assert body['resolved']['project_identity'] == 'demo'
    assert body['fixed_command'][0].endswith('python')


def test_api_verification_config_reports_blocked_reason(tmp_path, monkeypatch):
    import app.main as api
    from fastapi.testclient import TestClient
    project = tmp_path / 'plain'; project.mkdir()
    trust = tmp_path / 'trusted.json'
    trust.write_text(json.dumps({'authorized_directories': [], 'verification_profiles': {}}),
                     encoding='utf-8')
    from app.project_profiles import ProjectProfileRegistry
    monkeypatch.setattr(api, 'project_profiles', ProjectProfileRegistry(trust))
    monkeypatch.setattr('app.real_executor.TRUSTED_PROJECTS_FILE', trust)
    client = TestClient(api.app)
    body = client.get('/api/coding/verification-config', params={'directory': str(project)}).json()
    assert body['profile_allowed'] is False
    assert body['blocked_reason'] == 'NO_VERIFICATION_PROFILE'
    assert body['trust']['executable'] is False
