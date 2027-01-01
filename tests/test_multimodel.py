"""multi-provider model layer — deterministic protocol/regression tests.

These tests never call a real provider. They pin:
  - protocol routing from catalog metadata,
  - OpenAI Chat Completions / Responses / Anthropic Messages request+response
    translation (tool calls, ids, multi-tool, reasoning separation, usage),
  - Gemini is reported NOT implemented (never silently downgraded),
  - error classification (401/403/404/429/quota/timeout),
  - API keys never appear in results/catalogs,
  - per-run model identity is fixed and mid-run switching is refused,
  - role overrides do not widen permissions.
"""
from __future__ import annotations

import json
import sys

import pytest

from app import model_adapters as A
from app import model_providers as P
from app.plans import PlanError, PlanStore


# protocol routing from catalog metadata
def _raw(model_id, api_proto, tools=True):
    return {'id': model_id, 'name': model_id, 'type': 'chat',
            'api': {api_proto: {'base_url': 'x'}},
            'capabilities': {'tools': {'supported': tools}}}


def test_protocol_routing_from_catalog(monkeypatch):
    monkeypatch.setattr(P, '_read_cache', lambda: {})
    monkeypatch.setattr(P, '_write_cache', lambda data: None)
    monkeypatch.setattr(P, '_http_get', lambda url, key, timeout=20: (
        200, json.dumps({'data': [
            _raw('glm-5.3', 'chat-completions'),
            _raw('grok-4.7', 'responses'),
            _raw('qwen3.8-flash', 'messages'),
            _raw('gemini-4-argon', 'generate-content'),
        ]}).encode()))
    monkeypatch.setattr(P, 'api_key', lambda provider: 'k')
    directory = P.discover('opencode_go', refresh=True)
    by_id = {m['model_id']: m for m in directory['models']}
    assert by_id['glm-5.3']['protocol'] == 'chat-completions'
    assert by_id['grok-4.7']['protocol'] == 'responses'
    assert by_id['qwen3.8-flash']['protocol'] == 'messages'
    assert by_id['gemini-4-argon']['protocol'] == 'generate-content'
    assert by_id['gemini-4-argon']['protocol_implemented'] is False
    assert by_id['gemini-4-argon']['state'] == 'LIMITED'
    assert by_id['glm-5.3']['protocol_implemented'] is True


def test_unknown_model_is_not_found(monkeypatch):
    monkeypatch.setattr(P, '_read_cache', lambda: {})
    monkeypatch.setattr(P, '_write_cache', lambda data: None)
    monkeypatch.setattr(P, '_http_get', lambda url, key, timeout=20: (
        200, json.dumps({'data': [_raw('glm-5.3', 'chat-completions')]}).encode()))
    monkeypatch.setattr(P, 'api_key', lambda provider: 'k')
    assert P.find_model('opencode_go', 'does-not-exist', refresh=True) is None


# Chat Completions (SDK path) -> normalized
class _FakeCall:
    def __init__(self, cid, name, args):
        self.id = cid
        self.function = type('F', (), {'name': name, 'arguments': args})()


class _FakeMessage:
    def __init__(self, content, calls, reasoning=None):
        self.content = content
        self.tool_calls = calls
        self.reasoning_content = reasoning


def _fake_sdk(monkeypatch, message, finish='tool_calls',
              usage=(10, 5, 2)):
    class Usage:
        prompt_tokens, completion_tokens = usage[0], usage[1]
        completion_tokens_details = type('D', (), {'reasoning_tokens': usage[2]})()
        def model_dump(self): return {'prompt_tokens': usage[0], 'completion_tokens': usage[1]}
    class Choice:
        def __init__(self): self.message = message; self.finish_reason = finish
    class Resp:
        model = 'glm-5.3'
        choices = [Choice()]
        usage = Usage()
    class Completions:
        def create(self, **kw): self.kw = kw; return Resp()
    class Chat: completions = Completions()
    class Client: chat = Chat()
    client = Client()
    client.chat.completions = Completions()
    return client


def test_chat_completions_normalized(monkeypatch):
    msg = _FakeMessage('thinking', [_FakeCall('call_1', 'read_file',
                                              '{"path": "a.py"}')], reasoning='hmm')
    client = A.NormalizedClient(provider='opencode_go', model='glm-5.3',
                                protocol='chat-completions', key='k',
                                session_id='s', sdk_client=_fake_sdk(monkeypatch, msg))
    result = client.chat.completions.create(model='glm-5.3', messages=[{'role': 'user',
                                                                       'content': 'x'}],
                                            tools=[{'type': 'function', 'function': {
                                                'name': 'read_file'}}])
    assert result.choices[0].message.tool_calls[0].id == 'call_1'
    assert result.choices[0].message.tool_calls[0].name == 'read_file'
    assert result.choices[0].message.reasoning == 'hmm'
    assert result.usage.prompt_tokens == 10 and result.usage.completion_tokens == 5
    assert result.usage.reasoning_tokens == 2


# Responses protocol
def test_responses_protocol_roundtrip(monkeypatch):
    captured = {}

    def fake_post(url, key, payload, *, headers=None, timeout=60.0):
        captured['url'] = url
        captured['payload'] = payload
        captured['headers'] = headers
        body = {
            'status': 'completed', 'model': 'grok-4.7',
            'output': [
                {'type': 'message', 'content': [{'type': 'output_text', 'text': 'hi'}]},
                {'type': 'function_call', 'call_id': 'call_r1', 'name': 'grep_code',
                 'arguments': '{"query": "x"}'},
            ],
            'usage': {'input_tokens': 20, 'output_tokens': 8,
                      'output_tokens_details': {'reasoning_tokens': 3}},
        }
        return 200, body
    monkeypatch.setattr(A, '_http_post', fake_post)
    client = A.NormalizedClient(provider='opencode_go', model='grok-4.7',
                                protocol='responses', key='secret-key', session_id='sess-1')
    messages = [
        {'role': 'system', 'content': 'sys'},
        {'role': 'user', 'content': 'find x'},
        {'role': 'assistant', 'content': '', 'tool_calls': [
            {'id': 'call_prev', 'type': 'function',
             'function': {'name': 'read_file', 'arguments': '{"path":"a.py"}'}}]},
        {'role': 'tool', 'tool_call_id': 'call_prev', 'content': '{"ok": true}'},
    ]
    result = client.chat.completions.create(model='ignored-by-binding', messages=messages,
                                            tools=[{'type': 'function', 'function': {
                                                'name': 'grep_code',
                                                'parameters': {'type': 'object'}}}],
                                            max_tokens=100)
    assert captured['url'].endswith('/responses')
    assert captured['headers']['x-opencode-session'] == 'sess-1'
    assert captured['payload']['instructions'] == 'sys'
    # The tool result round-trips as a function_call_output item.
    assert any(item.get('type') == 'function_call_output'
               and item.get('call_id') == 'call_prev'
               for item in captured['payload']['input'])
    assert result.choices[0].message.tool_calls[0].id == 'call_r1'
    assert result.choices[0].message.content == 'hi'
    assert result.usage.prompt_tokens == 20 and result.usage.completion_tokens == 8
    assert result.usage.reasoning_tokens == 3
    assert result.choices[0].finish_reason == 'tool_calls'


def test_responses_incomplete_maps_to_length(monkeypatch):
    monkeypatch.setattr(A, '_http_post', lambda *a, **k: (
        200, {'status': 'incomplete', 'output': [], 'usage': {}}))
    client = A.NormalizedClient(provider='opencode_go', model='grok-4.7',
                                protocol='responses', key='k', session_id='s')
    result = client.chat.completions.create(model='grok-4.7', messages=[])
    assert result.choices[0].finish_reason == 'length'


# Anthropic Messages protocol
def test_anthropic_messages_roundtrip(monkeypatch):
    captured = {}

    def fake_post(url, key, payload, *, headers=None, timeout=60.0):
        captured['url'] = url
        captured['payload'] = payload
        captured['headers'] = headers
        return 200, {
            'model': 'qwen3.8-flash', 'stop_reason': 'tool_use',
            'content': [
                {'type': 'text', 'text': 'checking'},
                {'type': 'tool_use', 'id': 'toolu_1', 'name': 'read_file',
                 'input': {'path': 'b.py'}},
            ],
            'usage': {'input_tokens': 15, 'output_tokens': 6},
        }
    monkeypatch.setattr(A, '_http_post', fake_post)
    client = A.NormalizedClient(provider='opencode_go', model='qwen3.8-flash',
                                protocol='messages', key='k', session_id='sess-2')
    messages = [
        {'role': 'system', 'content': 'sys'},
        {'role': 'user', 'content': 'go'},
        {'role': 'assistant', 'content': '', 'tool_calls': [
            {'id': 'toolu_prev', 'type': 'function',
             'function': {'name': 'grep_code', 'arguments': '{"query":"y"}'}}]},
        {'role': 'tool', 'tool_call_id': 'toolu_prev', 'content': 'result'},
    ]
    result = client.chat.completions.create(model='qwen3.8-flash', messages=messages,
                                            tools=[{'type': 'function', 'function': {
                                                'name': 'read_file',
                                                'parameters': {'type': 'object'}}}])
    assert captured['url'].endswith('/messages')
    assert captured['headers']['x-opencode-session'] == 'sess-2'
    assert captured['payload']['system'] == 'sys'
    # tool_result must be attached as a user turn referencing the tool_use id.
    tool_turns = [m for m in captured['payload']['messages']
                  if any(isinstance(c, dict) and c.get('type') == 'tool_result'
                         for c in (m['content'] if isinstance(m['content'], list) else []))]
    assert tool_turns and tool_turns[0]['content'][0]['tool_use_id'] == 'toolu_prev'
    assert result.choices[0].message.tool_calls[0].id == 'toolu_1'
    assert result.choices[0].message.tool_calls[0].arguments == '{"path": "b.py"}'
    assert result.choices[0].finish_reason == 'tool_calls'


def test_multi_tool_calls_preserved(monkeypatch):
    monkeypatch.setattr(A, '_http_post', lambda *a, **k: (200, {
        'stop_reason': 'tool_use',
        'content': [
            {'type': 'tool_use', 'id': 't1', 'name': 'a', 'input': {}},
            {'type': 'tool_use', 'id': 't2', 'name': 'b', 'input': {}},
        ], 'usage': {}}))
    client = A.NormalizedClient(provider='opencode_go', model='qwen3.8-flash',
                                protocol='messages', key='k', session_id='s')
    result = client.chat.completions.create(model='qwen3.8-flash', messages=[])
    assert [c.id for c in result.choices[0].message.tool_calls] == ['t1', 't2']


# Gemini: reported, never silently downgraded
def test_gemini_not_implemented(monkeypatch):
    with pytest.raises(A.AdapterError) as exc:
        A.NormalizedClient(provider='opencode_go', model='gemini-4-argon',
                           protocol='generate-content', key='k', session_id='s')
    assert exc.value.kind == 'PROTOCOL_NOT_IMPLEMENTED'


# Error classification
@pytest.mark.parametrize('status,body,kind', [
    (401, b'', 'AUTH_FAILED'),
    (403, b'{"error":"forbidden"}', 'FORBIDDEN'),
    (403, b'{"error":"quota exceeded"}', 'QUOTA_EXHAUSTED'),
    (403, b'{"error":"region not available"}', 'REGION_OR_POLICY_BLOCKED'),
    (404, b'', 'MODEL_NOT_FOUND'),
    (429, b'{"error":"rate"}', 'RATE_LIMITED'),
    (429, b'{"error":"allowance exhausted"}', 'QUOTA_EXHAUSTED'),
    (500, b'', 'SERVER_ERROR'),
])
def test_status_classification(status, body, kind):
    assert P.classify_status(status, body) == kind


def test_http_error_becomes_adapter_error(monkeypatch):
    monkeypatch.setattr(A, '_http_post', lambda *a, **k: (401, {'error': 'bad key'}))
    client = A.NormalizedClient(provider='opencode_go', model='grok-4.7',
                                protocol='responses', key='k', session_id='s')
    with pytest.raises(A.AdapterError) as exc:
        client.chat.completions.create(model='grok-4.7', messages=[])
    assert exc.value.kind == 'AUTH_FAILED' and exc.value.status == 401


# Secret handling
def test_discovery_never_returns_key(monkeypatch):
    monkeypatch.setattr(P, 'api_key', lambda provider: 'super-secret')
    monkeypatch.setattr(P, '_read_cache', lambda: {})
    monkeypatch.setattr(P, '_write_cache', lambda data: None)
    monkeypatch.setattr(P, '_http_get', lambda url, key, timeout=20: (
        200, json.dumps({'data': [_raw('glm-5.3', 'chat-completions')]}).encode()))
    directory = P.discover('opencode_go', refresh=True)
    assert 'super-secret' not in json.dumps(directory)
    assert 'super-secret' not in json.dumps(P.PROVIDERS['opencode_go'].public())
    assert 'super-secret' not in json.dumps(P.key_status())


def test_connection_test_never_returns_key(monkeypatch):
    monkeypatch.setattr(P, 'api_key', lambda provider: 'super-secret')
    monkeypatch.setattr(P, '_http_get', lambda url, key, timeout=20: (401, b''))
    result = P.connection_test('opencode_go')
    assert result['kind'] == 'AUTH_FAILED'
    assert 'super-secret' not in json.dumps(result)


def test_connection_test_key_missing(monkeypatch):
    monkeypatch.setattr(P, 'api_key', lambda provider: '')
    result = P.connection_test('opencode_go')
    assert result['kind'] == 'KEY_MISSING' and result['ok'] is False


# Role target resolution + permissions untouched
def test_role_override_priority():
    limits = {'model_identity': {'provider': 'opencode_go', 'model': 'glm-5.3',
                                 'protocol': 'chat-completions'},
              'role_models': {'implement': {'provider': 'opencode_go',
                                            'model': 'grok-4.7', 'protocol': 'responses'}}}
    base = P.resolve_role_target(limits, 'explore')
    impl = P.resolve_role_target(limits, 'implement')
    assert base['model'] == 'glm-5.3' and base['source'] == 'plan_default'
    assert impl['model'] == 'grok-4.7' and impl['source'] == 'role_override'


def test_role_target_legacy_when_absent():
    assert P.resolve_role_target({}, 'implement')['source'] == 'legacy'


# Run model identity is fixed; mid-run switch refused
def test_run_model_identity_fixed(tmp_path):
    store = PlanStore(tmp_path / 'p.db')
    pid = store.create_plan('g')['plan_id']
    run = store.create_run(pid, role='implement', task='t')
    store.set_run_model_identity(run['agent_run_id'],
                                 {'provider': 'opencode_go', 'model': 'glm-5.3',
                                  'protocol': 'chat-completions'})
    assert store.get_run(run['agent_run_id'])['model_identity']['model'] == 'glm-5.3'
    with pytest.raises(PlanError) as exc:
        store.set_run_model_identity(run['agent_run_id'],
                                     {'provider': 'deepseek', 'model': 'deepseek-v4-pro',
                                      'protocol': 'chat-completions'})
    assert exc.value.code == 'MODEL_SWITCH_REFUSED'
    # Idempotent same value is fine.
    store.set_run_model_identity(run['agent_run_id'],
                                 {'provider': 'opencode_go', 'model': 'glm-5.3',
                                  'protocol': 'chat-completions'})


# Client is authoritative for its model (role override not overridden by caller)
def test_client_binds_its_model(monkeypatch):
    captured = {}

    def fake_post(url, key, payload, *, headers=None, timeout=60.0):
        captured['model'] = payload.get('model')
        return 200, {'status': 'completed', 'output': [], 'usage': {}}
    monkeypatch.setattr(A, '_http_post', fake_post)
    client = A.NormalizedClient(provider='opencode_go', model='grok-4.7',
                                protocol='responses', key='k', session_id='s')
    client.chat.completions.create(model='service-default-model', messages=[])
    assert captured['model'] == 'grok-4.7'


# API endpoints never expose the key; unknown models are refused
def test_api_models_endpoints_never_leak_key(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from app import model_providers as MP
    import app.main as main
    monkeypatch.setattr(MP, 'api_key', lambda provider: 'leak-canary-xyz')
    monkeypatch.setattr(MP, '_read_cache', lambda: {})
    monkeypatch.setattr(MP, '_write_cache', lambda data: None)
    monkeypatch.setattr(MP, '_http_get', lambda url, key, timeout=20: (
        200, json.dumps({'data': [_raw('glm-5.3', 'chat-completions')]}).encode()))
    client = TestClient(main.app)
    providers = client.get('/api/models/providers').json()
    directory = client.get('/api/models?provider=opencode_go&refresh=true').json()
    blob = json.dumps(providers) + json.dumps(directory)
    assert 'leak-canary-xyz' not in blob
    assert client.get('/api/models?provider=nope').status_code == 422


def test_session_model_unknown_rejected(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from app import model_providers as MP
    import app.main as main
    monkeypatch.setattr(MP, 'api_key', lambda provider: 'k')
    monkeypatch.setattr(MP, '_read_cache', lambda: {})
    monkeypatch.setattr(MP, '_write_cache', lambda data: None)
    monkeypatch.setattr(MP, '_http_get', lambda url, key, timeout=20: (
        200, json.dumps({'data': [_raw('glm-5.3', 'chat-completions')]}).encode()))
    client = TestClient(main.app)
    bad = client.post('/api/sessions', json={'title': 't', 'mode': 'coding',
                                             'provider': 'opencode_go',
                                             'model': 'nope'})
    assert bad.status_code == 422
    good = client.post('/api/sessions', json={'title': 't', 'mode': 'coding',
                                              'provider': 'opencode_go',
                                              'model': 'glm-5.3'})
    assert good.status_code == 201
    assert good.json()['meta']['model_identity']['model'] == 'glm-5.3'
    # Setting an unknown model later is also refused.
    sid = good.json()['session_id']
    set_bad = client.post(f'/api/sessions/{sid}/model',
                          json={'provider': 'opencode_go', 'model': 'nope'})
    assert set_bad.status_code == 422


def test_subagent_target_uses_role_override(monkeypatch):
    """The plan factory must resolve a subagent's role model, not the default."""
    from app import model_providers as MP
    monkeypatch.setattr(MP, '_read_cache', lambda: {})
    monkeypatch.setattr(MP, '_http_get', lambda url, key, timeout=20: (
        200, json.dumps({'data': [_raw('glm-5.3', 'chat-completions'),
                                  _raw('grok-4.7', 'responses')]}).encode()))
    monkeypatch.setattr(MP, 'api_key', lambda provider: 'k')
    limits = {'model_identity': {'provider': 'opencode_go', 'model': 'glm-5.3',
                                 'protocol': 'chat-completions'},
              'role_models': {'implement': {'provider': 'opencode_go',
                                            'model': 'grok-4.7',
                                            'protocol': 'responses'}}}
    assert MP.resolve_role_target(limits, 'explore')['model'] == 'glm-5.3'
    assert MP.resolve_role_target(limits, 'implement')['model'] == 'grok-4.7'
    # Tools/permissions are not part of the target — model choice cannot widen them.
    assert set(MP.resolve_role_target(limits, 'implement')) == {
        'provider', 'model', 'protocol', 'role', 'source'}


# Regression for two bugs found during real-browser acceptance
def test_models_test_route_accepts_json_body(monkeypatch):
    """/api/models/test must parse a JSON body (was 422: class defined after route)."""
    from fastapi.testclient import TestClient
    from app import model_providers as MP
    import app.main as main
    monkeypatch.setattr(MP, 'api_key', lambda provider: 'k')
    monkeypatch.setattr(MP, '_read_cache', lambda: {})
    monkeypatch.setattr(MP, '_write_cache', lambda data: None)
    monkeypatch.setattr(MP, '_http_get', lambda url, key, timeout=20: (401, b''))
    client = TestClient(main.app)
    r = client.post('/api/models/test', json={'provider': 'opencode_go',
                                              'model': 'glm-5.3'})
    assert r.status_code == 200, r.text
    assert r.json()['kind'] == 'AUTH_FAILED'


def test_session_turn_dispatches_run_agent(tmp_path, monkeypatch):
    """Dispatch the session's selected model to the background task."""
    import app.main as main
    monkeypatch.setattr(main, 'llm_settings', lambda: ('test-key', 'mock', ''))
    monkeypatch.setattr(P, 'find_model', lambda provider, model: {
        'model_id': model, 'protocol': 'chat-completions', 'protocol_implemented': True})
    captured = {}

    def fake_run_agent(task, workspace, client=None, model=None, session_context=None,
                       provider=None, protocol=None):
        captured.update({'task': task.task_id, 'provider': provider,
                         'model': model, 'protocol': protocol})

    monkeypatch.setattr(main, 'run_agent', fake_run_agent)
    # background.add_task executes immediately in TestClient; run_agent is patched.
    from fastapi.testclient import TestClient
    client = TestClient(main.app)
    s = client.post('/api/sessions', json={'title': 't', 'mode': 'coding'}).json()
    sid = s['session_id']
    selection = client.post(f'/api/sessions/{sid}/model',
                            json={'provider': 'opencode_go', 'model': 'glm-5.3'})
    assert selection.is_success, selection.text
    r = client.post(f'/api/sessions/{sid}/turns', json={
        'message': 'fix the bug please',
        'authorized_directory': str(tmp_path),
        'allow_model_code_context': True})
    assert r.status_code == 202, r.text
    # TestClient runs BackgroundTasks synchronously after the response.
    assert captured.get('provider') == 'opencode_go'
    assert captured.get('model') == 'glm-5.3'
