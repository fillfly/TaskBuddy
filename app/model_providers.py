"""Model discovery, endpoint selection and connection diagnostics.

Catalog entries describe advertised capabilities. Connection tests and
tool-call results are tracked separately.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from . import __version__
from .settings import WORKSPACE_ROOT

CACHE_PATH = WORKSPACE_ROOT / 'model_catalog.json'
CACHE_TTL_SECONDS = 6 * 60 * 60
USER_AGENT = f'TaskBuddy/{__version__}'
GO_BASE = 'https://opencode.ai/inference/go/openai/v1'
GO_CATALOG = 'https://opencode.ai/inference/go/v1/models'

# Wire protocols the client layer understands.
PROTOCOLS = ('chat-completions', 'responses', 'messages', 'generate-content')
IMPLEMENTED_PROTOCOLS = ('chat-completions', 'responses', 'messages')

# Per-model verification levels. A model is only 'verified' after a real call.
MODEL_STATES = ('DISCOVERED', 'ACCESSIBLE', 'TEXT_VERIFIED', 'TOOL_CALLING_VERIFIED',
                'CODING_E2E_VERIFIED', 'LIMITED', 'BLOCKED', 'UNTESTED')


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    label: str
    key_env: str
    base_url: str
    models_url: str
    default_protocol: str

    def public(self) -> dict:
        return {'provider': self.name, 'label': self.label,
                'base_url': protocol_base(self.name, self.default_protocol),
                'key_env': self.key_env, 'key_configured': bool(api_key(self.name)),
                'default_protocol': self.default_protocol}


PROVIDERS: dict[str, ProviderConfig] = {
    'deepseek': ProviderConfig(
        name='deepseek', label='自定义接口（OpenAI 兼容）',
        key_env='LLM_API_KEY', base_url=GO_BASE, models_url=GO_CATALOG,
        default_protocol='chat-completions'),
    'opencode_go': ProviderConfig(
        name='opencode_go', label='OpenCode Go',
        key_env='OPENCODE_GO_API_KEY',
        base_url=GO_BASE, models_url=GO_CATALOG,
        default_protocol='chat-completions'),
}

GO_PROTOCOL_BASE = {
    'messages': 'https://opencode.ai/inference/go/anthropic/v1',
    'generate-content': 'https://opencode.ai/inference/go/google/v1beta',
}

# Historical protocol checks do not establish access for the current account.
VERIFICATION: dict[tuple[str, str], dict] = {
    ('opencode_go', 'glm-5.3'): {'state': 'CODING_E2E_VERIFIED',
                                 'protocol': 'chat-completions'},
    ('opencode_go', 'qwen3.8-flash'): {'state': 'CODING_E2E_VERIFIED',
                                       'protocol': 'messages'},
    ('opencode_go', 'grok-4.7'): {'state': 'TOOL_CALLING_VERIFIED',
                                  'protocol': 'responses'},
}


def api_key(provider: str) -> str:
    cfg = PROVIDERS.get(provider)
    if cfg is None:
        return ''
    value = os.getenv(cfg.key_env, '').strip()
    base = os.getenv('LLM_BASE_URL', '').strip().rstrip('/')
    if not value and provider == 'deepseek' and base in ('', GO_BASE):
        value = os.getenv('OPENCODE_GO_API_KEY', '').strip()
    if not value and provider == 'opencode_go' and base == GO_BASE:
        value = os.getenv('LLM_API_KEY', '').strip()
    return value


def key_status() -> dict:
    return {name: {'key_env': cfg.key_env, 'key_configured': bool(api_key(name))}
            for name, cfg in PROVIDERS.items()}


def _http_get(url: str, key: str, *, timeout: float = 20.0) -> tuple[int, bytes]:
    request = urllib.request.Request(url, headers={
        'Authorization': f'Bearer {key}', 'User-Agent': USER_AGENT,
        'Accept': 'application/json'})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read(2_000_000)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(4000) if hasattr(exc, 'read') else b''


def classify_status(status: int, body: bytes = b'') -> str:
    """Distinguish provider failures; never lump all 4xx into 'network'."""
    text = (body or b'').decode('utf-8', 'replace').lower()
    if status == 200:
        return 'OK'
    if status == 401:
        return 'AUTH_FAILED'
    if status == 403:
        if 'quota' in text or 'allowance' in text or 'insufficient' in text:
            return 'QUOTA_EXHAUSTED'
        if 'region' in text or 'privacy' in text or 'not available' in text:
            return 'REGION_OR_POLICY_BLOCKED'
        return 'FORBIDDEN'
    if status == 404:
        return 'MODEL_NOT_FOUND'
    if status == 429:
        if 'quota' in text or 'allowance' in text or 'exhausted' in text:
            return 'QUOTA_EXHAUSTED'
        return 'RATE_LIMITED'
    if status in (400, 422):
        return 'BAD_REQUEST'
    if status in (402,):
        return 'PAYMENT_REQUIRED'
    if 500 <= status <= 599:
        return 'SERVER_ERROR'
    return f'HTTP_{status}'


def discover(provider: str, *, refresh: bool = False,
             timeout: float = 20.0) -> dict:
    """Return the provider's model directory (cached; explicit refresh)."""
    cfg = PROVIDERS.get(provider)
    if cfg is None:
        return {'provider': provider, 'error': 'UNKNOWN_PROVIDER', 'models': []}
    key = api_key(provider)
    if not key:
        return {'provider': provider, 'error': 'KEY_MISSING',
                'key_env': cfg.key_env, 'models': [], 'stale': False}
    cache = _read_cache()
    catalog = catalog_url(provider)
    endpoint = hashlib.sha256(catalog.encode()).hexdigest()
    entry = cache.get(provider)
    if entry and entry.get('endpoint') != endpoint:
        entry = None
    now = time.time()
    if (not refresh and entry and entry.get('fetched_at')
            and now - entry['fetched_at'] < CACHE_TTL_SECONDS):
        return {'provider': provider, 'source': 'cache',
                'fetched_at': entry['fetched_at'], 'stale': False,
                'models': entry['models'], 'error': None}
    try:
        status, body = _http_get(catalog, key, timeout=timeout)
    except Exception as exc:  # network/timeout
        if entry:
            return {'provider': provider, 'source': 'cache',
                    'fetched_at': entry.get('fetched_at'), 'stale': True,
                    'error': f'NETWORK_{type(exc).__name__}',
                    'models': entry['models']}
        return {'provider': provider, 'source': 'none', 'stale': True,
                'error': f'NETWORK_{type(exc).__name__}', 'models': []}
    kind = classify_status(status, body)
    if kind != 'OK':
        if entry:
            return {'provider': provider, 'source': 'cache',
                    'fetched_at': entry.get('fetched_at'), 'stale': True,
                    'error': kind, 'models': entry['models']}
        return {'provider': provider, 'source': 'none', 'stale': True,
                'error': kind, 'models': []}
    try:
        data = json.loads(body)
        raw = data.get('data') if isinstance(data, dict) else data
        models = [_normalise_model(provider, m) for m in (raw or [])]
    except ValueError:
        return {'provider': provider, 'error': 'BAD_CATALOG', 'models': []}
    cache[provider] = {'fetched_at': now, 'models': models, 'endpoint': endpoint}
    _write_cache(cache)
    return {'provider': provider, 'source': 'live', 'fetched_at': now,
            'stale': False, 'error': None, 'models': models}


def _normalise_model(provider: str, raw: dict) -> dict:
    model_id = str(raw.get('id') or '')
    api = raw.get('api') or {}
    protocol = _protocol_for(model_id, api, provider)
    caps = raw.get('capabilities') or {}
    tools_meta = caps.get('tools') or {}
    tools_supported = bool(tools_meta.get('supported'))
    implemented = protocol in IMPLEMENTED_PROTOCOLS
    state = 'UNTESTED'
    if not implemented:
        state = 'LIMITED' if tools_supported else 'BLOCKED'
    verification = VERIFICATION.get((provider, model_id))
    if verification:
        state = verification.get('state', state)
    return {
        'provider': provider,
        'model_id': model_id,
        'name': raw.get('name') or model_id,
        'canonical_id': raw.get('canonical_id'),
        'type': raw.get('type', 'chat'),
        'protocol': protocol,
        'protocol_implemented': implemented,
        'tools_supported': tools_supported,
        'tool_choice_modes': (tools_meta.get('choice') or []),
        'reasoning_supported': bool((caps.get('reasoning') or {}).get('supported')),
        'structured_output': bool(caps.get('structured_output')),
        'context_limit': (raw.get('limit') or {}).get('context'),
        'output_limit': (raw.get('limit') or {}).get('output'),
        'modalities': raw.get('modalities') or {},
        'state': state,
    }


def _protocol_for(model_id: str, api: dict, provider: str) -> str:
    for proto in ('chat-completions', 'responses', 'messages', 'generate-content'):
        if proto in api:
            return proto
    return PROVIDERS[provider].default_protocol


def protocol_base(provider: str, protocol: str) -> str:
    # Profile activation can change the endpoint without restarting the app.
    if provider == 'deepseek':
        base = os.getenv('LLM_BASE_URL', '').strip().rstrip('/')
        if base and base != GO_BASE:
            return base
    return GO_PROTOCOL_BASE.get(protocol, PROVIDERS[provider].base_url)


def catalog_url(provider: str, base_url: str | None = None) -> str:
    base = (protocol_base(provider, 'chat-completions') if base_url is None
            else base_url.strip().rstrip('/'))
    if provider == 'deepseek' and base and base != GO_BASE:
        return base + '/models'
    return PROVIDERS[provider].models_url


def find_model(provider: str, model_id: str, *, refresh: bool = False) -> dict | None:
    directory = discover(provider, refresh=refresh)
    for model in directory.get('models') or []:
        if model['model_id'] == model_id:
            return model
    return None


def resolve_role_target(limits: dict | None, role: str | None) -> dict:
    """Resolve the model target for one agent role from a plan's stored identity.

    Priority: explicit role override -> plan/session default -> legacy config.
    An override missing its model is ignored (never guessed).
    """
    limits = limits or {}
    identity = limits.get('model_identity') or {}
    overrides = limits.get('role_models') or {}
    if role:
        override = overrides.get(role)
        if isinstance(override, dict) and override.get('model'):
            return {'provider': override.get('provider') or identity.get('provider')
                    or 'deepseek',
                    'model': override['model'], 'protocol': override.get('protocol'),
                    'role': role, 'source': 'role_override'}
    if identity.get('model'):
        return {'provider': identity.get('provider') or 'deepseek',
                'model': identity['model'], 'protocol': identity.get('protocol'),
                'role': role, 'source': 'plan_default'}
    return {'provider': None, 'model': None, 'protocol': None,
            'role': role, 'source': 'legacy'}


def validate_role_models(role_models: dict | None) -> dict:
    """Validate role overrides against the catalog; unknown roles are refused."""
    allowed = {'planner', 'parent', 'explore', 'research', 'implement', 'test', 'review'}
    clean: dict[str, dict] = {}
    for role, raw in (role_models or {}).items():
        if role not in allowed or not isinstance(raw, dict):
            continue
        provider = raw.get('provider')
        model = raw.get('model')
        if not provider or not model:
            continue
        info = find_model(provider, model)
        if info is None:
            raise ValueError(f'MODEL_NOT_FOUND：{provider}/{model}')
        clean[role] = {'provider': provider, 'model': model,
                       'protocol': info['protocol']}
    return clean


def cache_age(provider: str) -> dict:
    """Freshness of the cached catalog (explicit, so the UI can warn)."""
    entry = _read_cache().get(provider)
    if not entry or entry.get('endpoint') != hashlib.sha256(catalog_url(provider).encode()).hexdigest():
        return {'cached': False}
    age = time.time() - float(entry.get('fetched_at') or 0)
    return {'cached': True, 'fetched_at': entry.get('fetched_at'),
            'age_seconds': round(age), 'stale': age > CACHE_TTL_SECONDS}


def _read_cache() -> dict:
    try:
        return json.loads(CACHE_PATH.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def _write_cache(data: dict) -> None:
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        CACHE_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                              encoding='utf-8')
    except OSError:
        pass


def connection_test(provider: str, model_id: str | None = None, *,
                    timeout: float = 20.0) -> dict:
    """Diagnose a provider connection WITHOUT any secret in the result.

    Distinguishes: key missing / auth failed / forbidden / model not found /
    quota exhausted / region-policy blocked / rate limited / server error / ok.
    """
    cfg = PROVIDERS.get(provider)
    if cfg is None:
        return {'ok': False, 'kind': 'UNKNOWN_PROVIDER', 'provider': provider}
    key = api_key(provider)
    if not key:
        return {'ok': False, 'kind': 'KEY_MISSING', 'provider': provider,
                'key_env': cfg.key_env,
                'hint': f'在本地 .env 设置 {cfg.key_env}（不要发到聊天窗口）'}
    try:
        status, body = _http_get(catalog_url(provider), key, timeout=timeout)
    except Exception as exc:
        return {'ok': False, 'kind': f'NETWORK_{type(exc).__name__}',
                'provider': provider}
    kind = classify_status(status, body)
    result = {'ok': kind == 'OK', 'kind': kind, 'provider': provider,
              'status': status}
    if kind == 'OK' and model_id:
        model = find_model(provider, model_id, refresh=True)
        result['model_present'] = bool(model)
        if model is None:
            result['ok'] = False
            result['kind'] = 'MODEL_NOT_FOUND'
        else:
            result['model'] = model
    return result
