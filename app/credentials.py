"""Manage local provider profiles and activate them through .env.

Profiles store keys in plaintext under DATA_ROOT. Public responses include
only a masked hint. Activation also updates the current process environment.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from uuid import uuid4

from .model_providers import PROVIDERS

MAX_PROFILES = 40
MAX_LABEL = 60
MAX_KEY = 400
MAX_BASE_URL = 300
FILE_NAME = 'credentials.json'
ENV_NAME = '.env'
# Provider -> environment variables that must stay consistent when applying.
MANAGED_ENV = ('LLM_API_KEY', 'LLM_MODEL', 'LLM_BASE_URL', 'OPENCODE_GO_API_KEY')
_ID_RE = re.compile(r'\A[0-9a-f]{32}\Z')


class CredentialError(RuntimeError):
    def __init__(self, code: str, message: str, **extra):
        super().__init__(message)
        self.code = code
        self.extra = extra

    def result(self) -> dict:
        return {'code': self.code, 'message': str(self), **self.extra}


def mask_key(value: str) -> str:
    """Return a non-reversible hint. Never returns the key itself."""
    value = (value or '').strip()
    if not value:
        return ''
    if len(value) <= 8:
        return '•' * len(value)
    return f"{'•' * 6}{value[-4:]}"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


class CredentialStore:
    def __init__(self, data_root: Path):
        self.data_root = Path(data_root)
        self.path = self.data_root / FILE_NAME
        self.env_path = self.data_root / ENV_NAME
        self._lock = RLock()

    # storage
    def _read(self) -> dict:
        try:
            raw = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {'version': 1, 'profiles': [], 'active_id': None}
        if not isinstance(raw, dict):
            return {'version': 1, 'profiles': [], 'active_id': None}
        raw.setdefault('version', 1)
        raw.setdefault('profiles', [])
        raw.setdefault('active_id', None)
        if not isinstance(raw['profiles'], list):
            raw['profiles'] = []
        return raw

    def _write(self, data: dict) -> None:
        self.data_root.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        fd, temp = tempfile.mkstemp(prefix='.credentials-', suffix='.tmp', dir=self.data_root)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8', newline='') as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.chmod(temp, 0o600)
            except OSError:
                pass  # Windows: per-user ACLs already scope %LOCALAPPDATA%
            os.replace(temp, self.path)
        except BaseException:
            try:
                os.unlink(temp)
            except OSError:
                pass
            raise

    # read models
    def _public(self, record: dict, active_id: str | None) -> dict:
        return {
            'id': record.get('id'),
            'label': record.get('label') or '',
            'provider': record.get('provider') or '',
            'key_hint': mask_key(record.get('key') or ''),
            'has_key': bool((record.get('key') or '').strip()),
            'model': record.get('model') or '',
            'base_url': record.get('base_url') or '',
            'active': record.get('id') == active_id,
            'created_at': record.get('created_at'),
            'updated_at': record.get('updated_at'),
        }

    def list_profiles(self) -> dict:
        data = self._read()
        active_id = data.get('active_id')
        return {
            'profiles': [self._public(item, active_id) for item in data['profiles']
                         if isinstance(item, dict)],
            'active_id': active_id,
            'providers': [
                {'provider': cfg.name, 'label': cfg.label, 'key_env': cfg.key_env,
                 'default_protocol': cfg.default_protocol}
                for cfg in PROVIDERS.values()
            ],
            # Environment currently in effect, names only.
            'effective': self.effective_state(),
        }

    def effective_state(self) -> dict:
        """Report which providers currently resolve to a key. No secret value."""
        from .model_providers import api_key
        return {
            'providers': {name: {'key_configured': bool(api_key(name)),
                                 'key_env': cfg.key_env}
                          for name, cfg in PROVIDERS.items()},
            'model': (os.getenv('LLM_MODEL') or '').strip(),
            'base_url_set': bool((os.getenv('LLM_BASE_URL') or '').strip()),
        }

    # mutations
    def create(self, *, label: str, provider: str, key: str,
               model: str = '', base_url: str = '') -> dict:
        label = (label or '').strip()[:MAX_LABEL]
        provider = (provider or '').strip()
        key = (key or '').strip()
        model = (model or '').strip()
        base_url = (base_url or '').strip()[:MAX_BASE_URL]
        if provider not in PROVIDERS:
            raise CredentialError('UNKNOWN_PROVIDER', '未知 Provider')
        if not key:
            raise CredentialError('KEY_REQUIRED', 'API Key 不能为空')
        if len(key) > MAX_KEY:
            raise CredentialError('KEY_TOO_LONG', 'API Key 过长')
        if any(ch in key for ch in '\r\n\t'):
            raise CredentialError('INVALID_KEY', 'API Key 不能包含换行或制表符')
        if base_url and not (base_url.startswith('https://') or base_url.startswith('http://')):
            raise CredentialError('INVALID_BASE_URL', 'Base URL 必须以 http:// 或 https:// 开头')
        if not label:
            label = f"{PROVIDERS[provider].label} · {model or '默认模型'}".strip()
        with self._lock:
            data = self._read()
            if len(data['profiles']) >= MAX_PROFILES:
                raise CredentialError('PROFILE_LIMIT', f'最多保存 {MAX_PROFILES} 个凭据档案')
            now = _now()
            record = {'id': uuid4().hex, 'label': label, 'provider': provider,
                      'key': key, 'model': model, 'base_url': base_url,
                      'created_at': now, 'updated_at': now}
            data['profiles'].append(record)
            self._write(data)
            return self._public(record, data.get('active_id'))

    def update(self, profile_id: str, *, label=None, provider=None, model=None,
               base_url=None, key=None) -> dict:
        with self._lock:
            data = self._read()
            record = self._find(data, profile_id)
            if provider is not None:
                provider = provider.strip()
                if provider not in PROVIDERS:
                    raise CredentialError('UNKNOWN_PROVIDER', '未知 Provider')
                record['provider'] = provider
            if label is not None:
                record['label'] = (label or '').strip()[:MAX_LABEL]
            if model is not None:
                record['model'] = (model or '').strip()
            if base_url is not None:
                base_url = (base_url or '').strip()[:MAX_BASE_URL]
                if base_url and not base_url.startswith(('http://', 'https://')):
                    raise CredentialError('INVALID_BASE_URL',
                                          'Base URL 必须以 http:// 或 https:// 开头')
                record['base_url'] = base_url
            if key is not None:
                key = (key or '').strip()
                if not key:
                    raise CredentialError('KEY_REQUIRED', 'API Key 不能为空')
                if len(key) > MAX_KEY or any(ch in key for ch in '\r\n\t'):
                    raise CredentialError('INVALID_KEY', 'API Key 格式无效')
                record['key'] = key
            record['updated_at'] = _now()
            self._write(data)
            return self._public(record, data.get('active_id'))

    def delete(self, profile_id: str) -> dict:
        with self._lock:
            data = self._read()
            record = self._find(data, profile_id)
            data['profiles'] = [item for item in data['profiles']
                                if item.get('id') != profile_id]
            if data.get('active_id') == profile_id:
                data['active_id'] = None
            self._write(data)
            return {'deleted': True, 'id': record['id']}

    def _find(self, data: dict, profile_id: str) -> dict:
        if not _ID_RE.match(profile_id or ''):
            raise CredentialError('PROFILE_NOT_FOUND', '凭据档案不存在')
        for item in data['profiles']:
            if isinstance(item, dict) and item.get('id') == profile_id:
                return item
        raise CredentialError('PROFILE_NOT_FOUND', '凭据档案不存在')

    # apply
    def activate(self, profile_id: str) -> dict:
        """Write the profile into .env + os.environ. Explicit user action only."""
        with self._lock:
            data = self._read()
            record = self._find(data, profile_id)
            provider = record['provider']
            cfg = PROVIDERS[provider]
            key = record['key'].strip()
            model = (record.get('model') or '').strip()
            base_url = (record.get('base_url') or '').strip()

            env = self._read_env()
            # Clear every managed key slot first, then write exactly one provider.
            # Doing it in this order matters: the legacy LLM_API_KEY is also the
            # `deepseek` key_env, so clearing after writing would erase the key we
            # just set when the active provider is opencode_go.
            for other_cfg in PROVIDERS.values():
                env.pop(other_cfg.key_env, None)
            env[cfg.key_env] = key
            # The legacy slot always mirrors the active profile so the existing
            # single-provider code path keeps working.
            env['LLM_API_KEY'] = key
            if model:
                env['LLM_MODEL'] = model
            if provider == 'opencode_go':
                env['LLM_BASE_URL'] = cfg.base_url
            elif base_url:
                env['LLM_BASE_URL'] = base_url
            else:
                env.pop('LLM_BASE_URL', None)

            self._write_env(env)
            for name in MANAGED_ENV:
                if name in env:
                    os.environ[name] = env[name]
                else:
                    os.environ.pop(name, None)

            data['active_id'] = profile_id
            self._write(data)
            return {'activated': True, 'profile': self._public(record, profile_id),
                    'effective': self.effective_state()}

    def deactivate(self) -> dict:
        """Remove provider keys from .env and the process environment."""
        with self._lock:
            data = self._read()
            data['active_id'] = None
            self._write(data)
            env = self._read_env()
            for name in MANAGED_ENV:
                env.pop(name, None)
                os.environ.pop(name, None)
            self._write_env(env)
            return {'activated': False, 'effective': self.effective_state()}

    # .env handling
    def _read_env(self) -> dict:
        values: dict[str, str] = {}
        try:
            for line in self.env_path.read_text(encoding='utf-8').splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith('#') or '=' not in stripped:
                    continue
                name, _, value = stripped.partition('=')
                name = name.strip()
                if name:
                    values[name] = value.strip()
        except OSError:
            pass
        return values

    def _write_env(self, values: dict) -> None:
        """Rewrite only managed keys; preserve every unrelated line and comment."""
        existing: list[str] = []
        try:
            existing = self.env_path.read_text(encoding='utf-8').splitlines()
        except OSError:
            existing = []
        output: list[str] = []
        seen: set[str] = set()
        for line in existing:
            stripped = line.strip()
            if stripped and not stripped.startswith('#') and '=' in stripped:
                name = stripped.partition('=')[0].strip()
                if name in MANAGED_ENV:
                    if name in values and name not in seen:
                        output.append(f'{name}={values[name]}')
                        seen.add(name)
                    continue
            output.append(line)
        for name in MANAGED_ENV:
            if name in values and name not in seen:
                output.append(f'{name}={values[name]}')
                seen.add(name)
        text = '\n'.join(line for line in output if line is not None).rstrip('\n') + '\n'
        self.data_root.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix='.env-', suffix='.tmp', dir=self.data_root)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.chmod(temp, 0o600)
            except OSError:
                pass
            os.replace(temp, self.env_path)
        except BaseException:
            try:
                os.unlink(temp)
            except OSError:
                pass
            raise

    def test_profile(self, profile_id: str, *, timeout: float = 20.0) -> dict:
        """Validate a SAVED profile without exposing its key."""
        from .model_providers import _http_get, catalog_url, classify_status
        with self._lock:
            data = self._read()
            record = self._find(data, profile_id)
        provider = record['provider']
        url = catalog_url(provider, record.get('base_url') or '')
        key = record['key'].strip()
        if not key:
            return {'ok': False, 'kind': 'KEY_MISSING', 'provider': provider}
        try:
            status, body = _http_get(url, key, timeout=timeout)
        except Exception as exc:
            return {'ok': False, 'kind': f'NETWORK_{type(exc).__name__}',
                    'provider': provider}
        kind = classify_status(status, body)
        return {'ok': kind == 'OK', 'kind': kind, 'provider': provider, 'status': status}
