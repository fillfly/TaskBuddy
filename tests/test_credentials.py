"""Provider credential profiles: write-only secrets, atomic .env updates.

The central invariant is that NO API response ever contains the key. These tests
assert that directly, plus the .env merge semantics and provider exclusivity.
"""
from __future__ import annotations

import json
import os

import pytest
from fastapi.testclient import TestClient

import app.main as api
from app.credentials import CredentialError, CredentialStore, mask_key
from app.session_store import SessionStore
from app.state import TaskStore

SECRET = 'dummy-test-credential-1234'


@pytest.fixture()
def store(tmp_path):
    return CredentialStore(tmp_path)


def test_profile_probe_uses_saved_url_and_switch_resets_endpoint(store, monkeypatch):
    from app import model_providers as providers
    from app.credentials import MANAGED_ENV

    for name in MANAGED_ENV:
        monkeypatch.setenv(name, "")
    urls = []

    def get(url, key, timeout):
        urls.append(url)
        return 200, b"{}"

    monkeypatch.setattr(providers, "_http_get", get)
    custom = store.create(label="custom", provider="deepseek", key=SECRET,
                          base_url="https://example.invalid/v1")
    go = store.create(label="go", provider="opencode_go", key="dummy-go")
    assert store.test_profile(custom["id"])["ok"]
    assert urls == ["https://example.invalid/v1/models"]
    store.activate(custom["id"])
    assert providers.protocol_base("deepseek", "chat-completions") == "https://example.invalid/v1"
    store.activate(go["id"])
    assert providers.protocol_base("deepseek", "chat-completions") == providers.GO_BASE


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(api, 'session_store', SessionStore(tmp_path / 'sessions.db'))
    monkeypatch.setattr(api, 'store', TaskStore(state_root=tmp_path / 'task_state'))
    monkeypatch.setattr(api, 'plan_store', api.PlanStore(tmp_path / 'plans.db'))
    from app import credentials as cred_mod
    monkeypatch.setattr(api, '_credential_store',
                        lambda: CredentialStore(tmp_path / 'data'))
    return TestClient(api.app)


# masking
def test_mask_never_returns_the_key():
    masked = mask_key(SECRET)
    assert SECRET not in masked
    assert masked.endswith(SECRET[-4:])
    assert mask_key('') == ''
    assert SECRET not in mask_key('short')  # short keys are fully masked


# store
def test_create_persists_and_returns_no_key(store):
    profile = store.create(label='主账号', provider='deepseek', key=SECRET,
                           model='deepseek-v4.1-flash')
    assert SECRET not in json.dumps(profile, ensure_ascii=False)
    assert profile['has_key'] is True
    assert profile['key_hint'].endswith('1234')
    on_disk = store.path.read_text(encoding='utf-8')
    assert SECRET in on_disk          # the secret IS stored locally
    listed = store.list_profiles()
    assert SECRET not in json.dumps(listed, ensure_ascii=False)


def test_activate_writes_env_and_process_environment(store, monkeypatch):
    monkeypatch.setenv('UNRELATED_SETTING', 'keep-me')
    store.env_path.write_text('# my notes\nUNRELATED_SETTING=keep-me\n', encoding='utf-8')
    profile = store.create(label='p', provider='opencode_go', key=SECRET,
                           model='glm-5.3', base_url='https://opencode.ai/inference/go/openai/v1')
    store.activate(profile['id'])

    env_text = store.env_path.read_text(encoding='utf-8')
    assert '# my notes' in env_text
    assert 'UNRELATED_SETTING=keep-me' in env_text
    assert f'OPENCODE_GO_API_KEY={SECRET}' in env_text
    assert f'LLM_API_KEY={SECRET}' in env_text
    assert 'LLM_MODEL=glm-5.3' in env_text
    assert os.environ.get('OPENCODE_GO_API_KEY') == SECRET
    assert os.environ.get('LLM_API_KEY') == SECRET
    for name in ('LLM_API_KEY', 'OPENCODE_GO_API_KEY', 'LLM_MODEL', 'LLM_BASE_URL'):
        os.environ.pop(name, None)


def test_switching_provider_clears_the_other_key(store, monkeypatch):
    a = store.create(label='a', provider='opencode_go', key='go-key-aaaa1111')
    b = store.create(label='b', provider='deepseek', key='ds-key-bbbb2222')
    store.activate(a['id'])
    assert os.environ.get('OPENCODE_GO_API_KEY') == 'go-key-aaaa1111'
    store.activate(b['id'])
    # The inactive provider must not keep a stale key that could silently mix.
    assert os.environ.get('OPENCODE_GO_API_KEY') is None
    assert os.environ.get('LLM_API_KEY') == 'ds-key-bbbb2222'
    env_text = store.env_path.read_text(encoding='utf-8')
    assert 'OPENCODE_GO_API_KEY=' not in env_text
    for name in ('LLM_API_KEY', 'OPENCODE_GO_API_KEY', 'LLM_MODEL', 'LLM_BASE_URL'):
        os.environ.pop(name, None)


def test_deactivate_removes_keys_but_keeps_other_env_lines(store, monkeypatch):
    store.env_path.write_text('UNRELATED=1\nLLM_MODEL=x\n', encoding='utf-8')
    profile = store.create(label='p', provider='deepseek', key=SECRET)
    store.activate(profile['id'])
    store.deactivate()
    env_text = store.env_path.read_text(encoding='utf-8')
    assert 'UNRELATED=1' in env_text
    assert SECRET not in env_text
    assert 'LLM_MODEL' not in env_text
    assert os.environ.get('LLM_API_KEY') is None


def test_update_without_key_keeps_stored_key(store):
    profile = store.create(label='p', provider='deepseek', key=SECRET)
    store.update(profile['id'], label='改个名字')
    reloaded = store.list_profiles()['profiles'][0]
    assert reloaded['label'] == '改个名字'
    assert reloaded['has_key'] is True
    assert SECRET in store.path.read_text(encoding='utf-8')


def test_delete_removes_profile_and_clears_active(store):
    profile = store.create(label='p', provider='deepseek', key=SECRET)
    store.activate(profile['id'])
    store.delete(profile['id'])
    assert store.list_profiles()['profiles'] == []
    assert store.list_profiles()['active_id'] is None
    for name in ('LLM_API_KEY', 'OPENCODE_GO_API_KEY', 'LLM_MODEL', 'LLM_BASE_URL'):
        os.environ.pop(name, None)


# validation
@pytest.mark.parametrize('kwargs,code', [
    ({'provider': 'nope', 'key': 'x'}, 'UNKNOWN_PROVIDER'),
    ({'provider': 'deepseek', 'key': ''}, 'KEY_REQUIRED'),
    ({'provider': 'deepseek', 'key': 'bad\nkey'}, 'INVALID_KEY'),
    ({'provider': 'deepseek', 'key': 'x', 'base_url': 'ftp://x'}, 'INVALID_BASE_URL'),
])
def test_invalid_inputs_are_rejected(store, kwargs, code):
    with pytest.raises(CredentialError) as exc:
        store.create(label='p', **kwargs)
    assert exc.value.code == code


def test_oversized_key_rejected(store):
    with pytest.raises(CredentialError) as exc:
        store.create(label='p', provider='deepseek', key='k' * 500)
    assert exc.value.code == 'KEY_TOO_LONG'


# HTTP
def test_api_never_returns_key(client):
    created = client.post('/api/credentials', json={
        'label': '工作', 'provider': 'deepseek', 'key': SECRET,
        'model': 'deepseek-v4.1-flash'})
    assert created.status_code == 201, created.text
    assert SECRET not in created.text
    listed = client.get('/api/credentials')
    assert listed.status_code == 200
    assert SECRET not in listed.text
    profile_id = created.json()['id']
    patched = client.patch(f'/api/credentials/{profile_id}', json={'label': '改名'})
    assert SECRET not in patched.text
    activated = client.post(f'/api/credentials/{profile_id}/activate')
    assert activated.status_code == 200
    assert SECRET not in activated.text
    for name in ('LLM_API_KEY', 'OPENCODE_GO_API_KEY', 'LLM_MODEL', 'LLM_BASE_URL'):
        os.environ.pop(name, None)


def test_api_rejects_extra_fields(client):
    """A client cannot smuggle unknown keys into the credential record."""
    response = client.post('/api/credentials', json={
        'label': 'x', 'provider': 'deepseek', 'key': SECRET, 'admin': True})
    assert response.status_code == 422


def test_api_404_for_unknown_profile(client):
    assert client.delete('/api/credentials/' + 'a' * 32).status_code == 404
    assert client.post('/api/credentials/' + 'a' * 32 + '/activate').status_code == 404


def test_deactivate_route_does_not_shadow_profile_ids(client):
    """'none' is not a valid id, so the literal route stays unambiguous."""
    response = client.post('/api/credentials/none/deactivate')
    assert response.status_code == 200


def test_effective_state_reports_booleans_only(client, monkeypatch):
    monkeypatch.setenv('LLM_API_KEY', SECRET)
    monkeypatch.setenv('LLM_MODEL', 'deepseek-v4.1-flash')
    state = client.get('/api/credentials').json()['effective']
    assert SECRET not in json.dumps(state, ensure_ascii=False)
    assert state['providers']['deepseek']['key_configured'] is True
    monkeypatch.delenv('LLM_API_KEY', raising=False)
