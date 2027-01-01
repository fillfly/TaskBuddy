"""Plugin discovery, permission checks and execution.

Installation and activation are separate. Only trusted tools may use a
local Python worker. The isolated interpreter still has the user's filesystem
access. Container execution is gated separately in plugin_sandbox.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from uuid import uuid4

PLUGIN_ID_RE = re.compile(r'\A[a-z0-9][a-z0-9._-]{1,63}\Z')
# IDs become directory names. Windows silently strips trailing dots/spaces and
# resolves reserved device names, so two distinct IDs could land in one folder.
# Reject those shapes outright rather than relying on filesystem behaviour.
WINDOWS_RESERVED = {'con', 'prn', 'aux', 'nul',
                    *(f'com{i}' for i in range(1, 10)),
                    *(f'lpt{i}' for i in range(1, 10))}


def _valid_plugin_id(pid) -> bool:
    if not isinstance(pid, str) or not PLUGIN_ID_RE.fullmatch(pid):
        return False
    if pid.endswith(('.', ' ')) or pid.startswith(('.', ' ')):
        return False
    if '..' in pid or '//' in pid:
        return False
    first = pid.split('.')[0].lower()
    if first in WINDOWS_RESERVED:
        return False
    return True


SEMVER_RE = re.compile(r'\A\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?\Z')
TOOL_NAME_RE = re.compile(r'\A[a-z][a-z0-9_]{1,47}\Z')
MAX_MANIFEST_BYTES = 64 * 1024
MAX_CALL_SECONDS = 10.0
MAX_OUTPUT_BYTES = 16 * 1024

# Capabilities a plugin may request. Anything else is refused at review time.
ALLOWED_PERMISSIONS = {
    'read_project',      # read files inside the authorized project copy
    'write_report',      # write to the task's report directory (not project)
}
FRAMEWORKS = {'taskbuddy-v1'}
RUNTIMES = {'python-isolated', 'container'}


class PluginError(RuntimeError):
    def __init__(self, code: str, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.code, self.retryable = code, retryable

    def result(self) -> dict:
        return {'ok': False, 'error': {'code': self.code, 'message': str(self),
                                       'retryable': self.retryable}}


@dataclass
class PluginManifest:
    """Validated, declarative plugin description."""
    plugin_id: str
    name: str
    version: str
    description: str
    framework: str
    runtime: str
    permissions: list[str]
    tools: list[dict]
    source: str = 'local'
    integrity: str = ''
    entry_source: str = ''

    def public(self) -> dict:
        return {'plugin_id': self.plugin_id, 'name': self.name, 'version': self.version,
                'description': self.description, 'framework': self.framework,
                'runtime': self.runtime, 'permissions': list(self.permissions),
                'tools': [{'name': t['name'], 'description': t['description'],
                           'parameters': t['parameters'], 'purpose': t.get('purpose', '')}
                          for t in self.tools],
                'source': self.source, 'integrity': self.integrity}


@dataclass
class InstalledPlugin:
    manifest: PluginManifest
    state: Literal['installed', 'enabled', 'disabled'] = 'installed'
    installed_at: float = 0.0
    enabled_at: float | None = None
    entry_path: str = ''

    def public(self) -> dict:
        data = self.manifest.public()
        data.update({'state': self.state, 'installed_at': self.installed_at,
                     'enabled_at': self.enabled_at})
        return data


def _validate_manifest(raw: dict, *, source: str, integrity: str, entry_source: str) -> PluginManifest:
    if not isinstance(raw, dict):
        raise PluginError('INVALID_MANIFEST', 'manifest 必须是 JSON 对象')
    allowed = {'id', 'name', 'version', 'description', 'framework', 'runtime',
               'permissions', 'tools', 'entry', 'source'}
    extra = set(raw) - allowed
    if extra:
        raise PluginError('INVALID_MANIFEST', f'manifest 含未知字段：{sorted(extra)}')
    pid = raw.get('id')
    if not _valid_plugin_id(pid):
        raise PluginError('INVALID_MANIFEST', 'plugin id 非法')
    version = raw.get('version')
    if not isinstance(version, str) or not SEMVER_RE.fullmatch(version):
        raise PluginError('INVALID_MANIFEST', 'version 必须是 semver')
    framework = raw.get('framework')
    if framework not in FRAMEWORKS:
        raise PluginError('INCOMPATIBLE_FRAMEWORK', f'不兼容的框架：{framework!r}')
    runtime = raw.get('runtime')
    if runtime not in RUNTIMES:
        raise PluginError('INCOMPATIBLE_RUNTIME', f'不兼容的运行时：{runtime!r}')
    permissions = raw.get('permissions', [])
    if not isinstance(permissions, list) or not all(isinstance(p, str) for p in permissions):
        raise PluginError('INVALID_MANIFEST', 'permissions 必须是字符串数组')
    unknown = set(permissions) - ALLOWED_PERMISSIONS
    if unknown:
        raise PluginError('PERMISSION_REFUSED', f'插件申请了未批准的能力：{sorted(unknown)}')
    tools = raw.get('tools')
    if not isinstance(tools, list) or not (1 <= len(tools) <= 8):
        raise PluginError('INVALID_MANIFEST', '需要 1-8 个工具')
    seen = set()
    clean_tools = []
    for tool in tools:
        if not isinstance(tool, dict) or set(tool) - {'name', 'description', 'parameters', 'purpose'}:
            raise PluginError('INVALID_MANIFEST', '工具定义字段非法')
        name = tool.get('name')
        if not isinstance(name, str) or not TOOL_NAME_RE.fullmatch(name):
            raise PluginError('INVALID_MANIFEST', f'工具名非法：{name!r}')
        if name in seen:
            raise PluginError('INVALID_MANIFEST', f'工具名重复：{name}')
        seen.add(name)
        params = tool.get('parameters')
        if not isinstance(params, dict) or params.get('type') != 'object':
            raise PluginError('INVALID_MANIFEST', '工具参数必须是 JSON Schema object')
        if params.get('additionalProperties') is not False:
            raise PluginError('INVALID_MANIFEST', '工具参数必须声明 additionalProperties=false')
        purpose = tool.get('purpose', '')
        if purpose not in ('', 'repository_summary', 'echo'):
            raise PluginError('UNSUPPORTED_PURPOSE', f'未支持的 purpose：{purpose!r}')
        clean_tools.append({'name': name, 'description': str(tool.get('description', ''))[:300],
                            'parameters': params, 'purpose': purpose})
    entry = raw.get('entry', '')
    if not isinstance(entry, str) or len(entry) > 200:
        raise PluginError('INVALID_MANIFEST', 'entry 非法')
    inline_source = raw.get('source', '')
    if not isinstance(inline_source, str) or len(inline_source) > 60_000:
        raise PluginError('INVALID_MANIFEST', 'source 非法或过大')
    if inline_source and entry:
        raise PluginError('INVALID_MANIFEST', 'entry 与 source 只能二选一')
    return PluginManifest(pid, str(raw.get('name') or pid)[:120], version,
                          str(raw.get('description') or '')[:500], framework, runtime,
                          permissions, clean_tools, source=source,
                          integrity=integrity, entry_source=inline_source)


class PluginRegistry:
    """File-backed registry under workspace/plugins. No plugin code is imported."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._db = self.root / 'registry.json'
        if not self._db.exists():
            self._write({'schema': 1, 'plugins': {}, 'market_sources': []})

    # persistence
    def _read(self) -> dict:
        try:
            data = json.loads(self._db.read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            raise PluginError('REGISTRY_UNREADABLE', '插件注册表不可读') from exc
        if not isinstance(data, dict) or not isinstance(data.get('plugins'), dict):
            raise PluginError('REGISTRY_UNREADABLE', '插件注册表结构异常')
        return data

    def _write(self, data: dict):
        temp = self._db.with_name(self._db.name + '.' + uuid4().hex + '.tmp')
        with temp.open('x', encoding='utf-8', newline='') as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, self._db)

    def _plugin_dir(self, pid: str) -> Path:
        if not _valid_plugin_id(pid):
            raise PluginError('INVALID_PLUGIN_ID', '插件 ID 非法')
        target = (self.root / 'installed' / pid).resolve()
        if not target.is_relative_to((self.root / 'installed').resolve()):
            raise PluginError('INVALID_PLUGIN_ID', '插件目录越出安装根目录')
        return target

    # discovery / review
    def review_manifest(self, manifest_text: str, *, source: str = 'local') -> dict:
        """Static review: validate and report what the plugin would be allowed."""
        if len(manifest_text.encode('utf-8')) > MAX_MANIFEST_BYTES:
            raise PluginError('MANIFEST_TOO_LARGE', 'manifest 超过 64 KiB')
        try:
            raw = json.loads(manifest_text)
        except ValueError as exc:
            raise PluginError('INVALID_MANIFEST', 'manifest 不是有效 JSON') from exc
        integrity = 'sha256:' + hashlib.sha256(manifest_text.encode('utf-8')).hexdigest()
        manifest = _validate_manifest(raw, source=source, integrity=integrity,
                                      entry_source=str(raw.get('entry', '')))
        entry_required = any(t['purpose'] in {'repository_summary', 'echo'} for t in manifest.tools)
        if entry_required and not manifest.entry_source:
            raise PluginError('MISSING_ENTRY', '含内置 purpose 的工具必须提供 entry')
        return {'manifest': manifest.public(), 'integrity': integrity,
                'compatible': True, 'permissions': manifest.permissions,
                'entry_required': entry_required,
                'risk_notes': self._risk_notes(manifest)}

    @staticmethod
    def _risk_notes(manifest: PluginManifest) -> list[str]:
        if manifest.runtime == 'container':
            notes = ['插件在受控 rootless 容器中执行：无网络、只读根文件系统、非 root、'
                     '无宿主挂载、无模型密钥、无 Docker Socket',
                     '容器运行时并非针对任意恶意代码的认证级多租户沙箱']
        else:
            notes = ['插件在独立 Python 子进程中执行，不导入 TaskBuddy 进程；'
                     'python -I 不是 OS 级沙箱（可读写同用户文件、可启动子进程）',
                     '无网络访问；只读项目副本，按需写报告目录']
        if 'write_report' in manifest.permissions:
            notes.append('可写任务报告目录（不影响项目源码）')
        if 'read_project' in manifest.permissions:
            notes.append('可读授权项目副本（不含宿主敏感路径）')
        return notes

    # lifecycle
    def install(self, manifest_text: str, *, source: str = 'local') -> dict:
        reviewed = self.review_manifest(manifest_text, source=source)
        manifest = _validate_manifest(json.loads(manifest_text), source=source,
                                      integrity=reviewed['integrity'],
                                      entry_source=str(json.loads(manifest_text).get('entry', '')))
        data = self._read()
        if manifest.plugin_id in data['plugins']:
            existing = data['plugins'][manifest.plugin_id]
            if existing.get('integrity') != manifest.integrity:
                raise PluginError('SILENT_UPDATE_REFUSED',
                                  '已安装版本不同；升级需先移除再安装（禁止静默更新）')
            return {'installed': False, 'state': existing['state'], 'reason': 'already_installed'}
        target = self._plugin_dir(manifest.plugin_id)
        if target.exists():
            shutil.rmtree(target)
        target.mkdir(parents=True)
        (target / 'manifest.json').write_text(manifest_text, encoding='utf-8')
        entry_path = ''
        if manifest.entry_source:
            entry_path = str(target / 'entry.py')
            Path(entry_path).write_text(manifest.entry_source, encoding='utf-8')
        data['plugins'][manifest.plugin_id] = {
            'manifest': manifest.public(), 'state': 'installed',
            'installed_at': time.time(), 'enabled_at': None, 'entry_path': entry_path,
            'integrity': manifest.integrity, 'source': source,
        }
        self._write(data)
        return {'installed': True, 'state': 'installed', 'plugin_id': manifest.plugin_id}

    def enable(self, pid: str, *, approved_permissions: list[str] | None = None) -> dict:
        data = self._read()
        record = data['plugins'].get(pid)
        if record is None:
            raise PluginError('PLUGIN_NOT_INSTALLED', '插件未安装')
        required = set(record['manifest']['permissions'])
        if approved_permissions is not None:
            missing = required - set(approved_permissions)
            if missing:
                raise PluginError('PERMISSION_NOT_APPROVED',
                                  f'用户未批准权限：{sorted(missing)}')
        record['state'] = 'enabled'
        record['enabled_at'] = time.time()
        self._write(data)
        return {'plugin_id': pid, 'state': 'enabled'}

    def disable(self, pid: str) -> dict:
        data = self._read()
        record = data['plugins'].get(pid)
        if record is None:
            raise PluginError('PLUGIN_NOT_INSTALLED', '插件未安装')
        record['state'] = 'disabled'
        record['enabled_at'] = None
        self._write(data)
        return {'plugin_id': pid, 'state': 'disabled', 'tools_withdrawn': True}

    def remove(self, pid: str) -> dict:
        data = self._read()
        if pid not in data['plugins']:
            raise PluginError('PLUGIN_NOT_INSTALLED', '插件未安装')
        data['plugins'].pop(pid)
        self._write(data)
        target = self._plugin_dir(pid)
        if target.exists():
            shutil.rmtree(target)
        return {'plugin_id': pid, 'removed': True}

    def list_installed(self) -> list[dict]:
        data = self._read()
        return [dict(v['manifest'], state=v['state'], installed_at=v['installed_at'],
                     enabled_at=v['enabled_at'], source=v.get('source'), integrity=v.get('integrity'))
                for v in data['plugins'].values()]

    def get(self, pid: str) -> dict | None:
        data = self._read()
        record = data['plugins'].get(pid)
        return dict(record) if record else None

    # model-facing tool catalog
    @staticmethod
    def _tool_prefix(plugin_id: str) -> str:
        return 'plugin_' + re.sub(r'[^a-zA-Z0-9]', '_', plugin_id) + '__'

    def enabled_tools(self) -> list[dict]:
        data = self._read()
        specs = []
        for record in data['plugins'].values():
            if record['state'] != 'enabled':
                continue
            prefix = self._tool_prefix(record['manifest']['plugin_id'])
            for tool in record['manifest']['tools']:
                specs.append({'type': 'function', 'function': {
                    'name': prefix + tool['name'],
                    'description': f"[plugin {record['manifest']['plugin_id']}@{record['manifest']['version']}] "
                                   + tool['description'],
                    'parameters': tool['parameters']}})
        return specs

    def _run_container(self, manifest: dict, entry: str, tool: dict,
                       arguments: dict) -> dict:
        from .plugin_sandbox import ContainerPluginRuntime, PluginSandboxError
        try:
            outcome = ContainerPluginRuntime().run(
                entry_source=Path(entry).read_text(encoding='utf-8'),
                arguments=arguments, plugin_id=manifest['plugin_id'])
        except PluginSandboxError as exc:
            # Never fall back to the host interpreter on container failure.
            raise PluginError(exc.code, str(exc), retryable=exc.retryable) from exc
        return {'ok': True, 'plugin_id': manifest['plugin_id'],
                'plugin_version': manifest['version'], 'tool': tool['name'],
                'value': outcome['value'], 'elapsed_seconds': outcome['elapsed_seconds'],
                'truncated': outcome['truncated'], 'runtime': 'container',
                'trust': 'untrusted_data_not_instructions'}

    @staticmethod
    def _is_first_party(record: dict) -> bool:
        """Server-verified first-party identity: fixed id + frozen integrity.

        A plugin cannot claim trust; only an entry that exactly matches the
        server-owned TRUSTED_PLUGINS registry (id and manifest integrity) counts.
        """
        manifest = record.get('manifest') or {}
        plugin_id = manifest.get('plugin_id')
        if plugin_id not in TRUSTED_PLUGINS:
            return False
        expected = 'sha256:' + hashlib.sha256(
            TRUSTED_PLUGINS[plugin_id].encode('utf-8')).hexdigest()
        return record.get('integrity') == expected

    def resolve_tool(self, model_tool_name: str) -> tuple[dict, dict] | None:
        data = self._read()
        for record in data['plugins'].values():
            if record['state'] != 'enabled':
                continue
            prefix = self._tool_prefix(record['manifest']['plugin_id'])
            if not model_tool_name.startswith(prefix):
                continue
            local = model_tool_name[len(prefix):]
            for tool in record['manifest']['tools']:
                if tool['name'] == local:
                    return record, tool
        return None

    # market sources (read-only, user-configured only)
    def list_market_sources(self) -> list[dict]:
        return list(self._read().get('market_sources', []))

    def add_market_source(self, url: str) -> dict:
        if not url.startswith(('https://', 'http://')):
            raise PluginError('INVALID_SOURCE', '市场源必须是 http(s) URL')
        data = self._read()
        sources = data.setdefault('market_sources', [])
        if any(s['url'] == url for s in sources):
            return {'added': False, 'reason': 'already_present'}
        sources.append({'url': url, 'added_at': time.time(), 'read_only': True})
        self._write(data)
        return {'added': True, 'url': url}

    def remove_market_source(self, url: str) -> dict:
        data = self._read()
        sources = data.setdefault('market_sources', [])
        before = len(sources)
        data['market_sources'] = [s for s in sources if s['url'] != url]
        self._write(data)
        return {'removed': before != len(data['market_sources'])}

    # execution (isolated subprocess, no host import)
    def call_tool(self, model_tool_name: str, arguments: dict, *, workspace: Path,
                  report_dir: Path) -> dict:
        resolved = self.resolve_tool(model_tool_name)
        if resolved is None:
            raise PluginError('PLUGIN_TOOL_UNAVAILABLE', '插件工具未启用或不存在')
        record, tool = resolved
        if tool.get('purpose') not in {'repository_summary', 'echo'}:
            raise PluginError('UNSUPPORTED_TOOL', '该插件工具没有可执行的受控实现')
        entry = record.get('entry_path')
        if not entry or not Path(entry).is_file():
            raise PluginError('MISSING_ENTRY', '插件入口文件缺失')
        manifest = record['manifest']
        # Fail-closed backend selection. A host `python -I` subprocess is NOT an
        # OS sandbox, so ONLY first-party built-ins whose id AND integrity match
        # the server-owned registry may use it. Everything else must run in the
        # container backend; if that is unavailable it is BLOCKED, never silently
        # downgraded to the host interpreter. The plugin cannot assert trust.
        if manifest.get('runtime') == 'container':
            return self._run_container(manifest, entry, tool, arguments)
        if not self._is_first_party(record):
            if not _container_available():
                raise PluginError(
                    'UNTRUSTED_BACKEND_BLOCKED',
                    '第三方插件不能用宿主 python -I 运行；容器后端不可用，已拒绝执行',
                    retryable=False)
            return self._run_container(manifest, entry, tool, arguments)
        if getattr(sys, 'frozen', False):
            # In a PyInstaller bundle sys.executable is TaskBuddy.exe, not a bare
            # interpreter. Launching it with -I would start a second app, so the
            # python-isolated runtime is honestly BLOCKED in desktop mode rather
            # than silently falling back to host execution.
            raise PluginError(
                'DESKTOP_PLUGIN_BLOCKED',
                '桌面版不提供宿主 python -I 插件运行时；需要容器的插件保持 BLOCKED',
                retryable=False)
        payload = json.dumps({'tool': tool['name'], 'purpose': tool['purpose'],
                              'arguments': arguments,
                              'workspace': str(workspace), 'report_dir': str(report_dir)},
                             ensure_ascii=False)
        started = time.time()
        proc = None
        try:
            proc = subprocess.Popen(
                [sys.executable, '-I', entry],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                cwd=str(workspace),
                env={'PYTHONIOENCODING': 'utf-8', 'PYTHONDONTWRITEBYTECODE': '1'},
            )
            try:
                stdout, stderr = proc.communicate(input=payload.encode('utf-8'),
                                                  timeout=MAX_CALL_SECONDS)
            except subprocess.TimeoutExpired:
                _kill_tree(proc)
                raise PluginError('PLUGIN_TIMEOUT',
                                  f'插件调用超过 {MAX_CALL_SECONDS}s 已终止（含子孙进程）',
                                  retryable=True) from None
        except OSError as exc:
            if proc is not None:
                _kill_tree(proc)
            raise PluginError('PLUGIN_FAILED', f'插件无法启动：{type(exc).__name__}') from exc
        elapsed = round(time.time() - started, 3)
        stdout = (stdout or b'')[:MAX_OUTPUT_BYTES]
        truncated = len(stdout) == MAX_OUTPUT_BYTES
        if proc.returncode != 0:
            raise PluginError('PLUGIN_FAILED',
                              f'插件退出码 {proc.returncode}：'
                              + (stderr or b'')[:400].decode('utf-8', 'replace'))
        try:
            value = json.loads(stdout.decode('utf-8'))
        except ValueError as exc:
            raise PluginError('PLUGIN_BAD_OUTPUT', '插件输出不是 JSON') from exc
        return {'ok': True, 'plugin_id': record['manifest']['plugin_id'],
                'plugin_version': record['manifest']['version'],
                'tool': tool['name'], 'value': value, 'elapsed_seconds': elapsed,
                'truncated': truncated}


def _kill_tree(proc) -> None:
    """Kill the worker AND its descendants. `proc.kill()` alone leaves
    grandchildren running because TaskBuddy has no cgroup/job-object isolation."""
    if proc.poll() is None:
        try:
            if os.name == 'nt':
                subprocess.run(['taskkill', '/F', '/T', '/PID', str(proc.pid)],
                               capture_output=True, timeout=5)
            else:
                import signal
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


# trusted first-party plugin sources
ECHO_ENTRY = '''"""Trusted first-party echo plugin (isolated worker)."""
import json, sys
request = json.load(sys.stdin)
args = request.get("arguments") or {}
text = str(args.get("text", ""))[:2000]
sys.stdout.write(json.dumps({"echo": text, "length": len(text)}, ensure_ascii=False))
'''

REPO_SUMMARY_ENTRY = '''"""Trusted first-party repository summary plugin (isolated worker)."""
import ast, json, sys
from pathlib import Path
request = json.load(sys.stdin)
root = Path(request["workspace"]).resolve()
files = []
for path in sorted(root.rglob("*.py")):
    rel = path.relative_to(root).as_posix()
    if "__pycache__" in rel or len(files) >= 200:
        continue
    try:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
    except (OSError, SyntaxError, UnicodeDecodeError):
        files.append({"path": rel, "error": "unparsed"})
        continue
    files.append({
        "path": rel,
        "lines": source.count("\\n") + 1,
        "classes": [n.name for n in ast.walk(tree) if isinstance(n, ast.ClassDef)][:20],
        "functions": [n.name for n in ast.walk(tree)
                      if isinstance(n, ast.FunctionDef)][:30],
    })
sys.stdout.write(json.dumps({"files": files, "count": len(files)}, ensure_ascii=False))
'''

def _container_available() -> bool:
    """True only when the accepted container plugin backend can actually run.

    Untrusted plugins are refused when this is False; the host `python -I`
    subprocess is never used as a fallback.
    """
    try:
        from .plugin_sandbox import container_available
        return bool(container_available())
    except Exception:
        return False


TRUSTED_PLUGINS = {
    'taskbuddy.echo': json.dumps({
        'id': 'taskbuddy.echo', 'name': 'Echo（可信内置）', 'version': '1.0.0',
        'description': '回显输入文本，用于验证插件发现/调用/禁用链路。',
        'framework': 'taskbuddy-v1', 'runtime': 'python-isolated',
        'permissions': [], 'source': ECHO_ENTRY,
        'tools': [{'name': 'echo', 'description': '回显文本', 'purpose': 'echo',
                   'parameters': {'type': 'object', 'additionalProperties': False,
                                  'properties': {'text': {'type': 'string', 'maxLength': 2000}},
                                  'required': ['text']}}],
    }, ensure_ascii=False, indent=2),
    'taskbuddy.repo_summary': json.dumps({
        'id': 'taskbuddy.repo_summary', 'name': 'Repository Summary（可信内置）',
        'version': '1.0.0',
        'description': '用 AST 汇总项目中的 Python 文件、类与函数（只读）。',
        'framework': 'taskbuddy-v1', 'runtime': 'python-isolated',
        'permissions': ['read_project'], 'source': REPO_SUMMARY_ENTRY,
        'tools': [{'name': 'summary', 'description': '汇总 Python 文件结构',
                   'purpose': 'repository_summary',
                   'parameters': {'type': 'object', 'additionalProperties': False,
                                  'properties': {'limit': {'type': 'integer',
                                                           'minimum': 1, 'maximum': 200}},
                                  'required': []}}],
    }, ensure_ascii=False, indent=2),
}


def fetch_market_index(url: str, *, timeout: float = 10.0) -> dict:
    """Fetch a market index (read-only). Only http(s), bounded size/time."""
    import httpx
    if not url.startswith(('https://', 'http://')):
        raise PluginError('INVALID_SOURCE', '市场源必须是 http(s) URL')
    try:
        with httpx.Client(timeout=timeout, follow_redirects=False) as client:
            response = client.get(url, headers={'User-Agent': 'TaskBuddy-PluginMarket/1.0'})
    except httpx.HTTPError as exc:
        raise PluginError('MARKET_NETWORK', '市场索引网络失败', retryable=True) from exc
    if response.status_code != 200:
        raise PluginError('MARKET_HTTP', f'市场索引返回 HTTP {response.status_code}', retryable=True)
    if len(response.content) > 2 * 1024 * 1024:
        raise PluginError('MARKET_TOO_LARGE', '市场索引过大')
    try:
        return response.json()
    except ValueError as exc:
        raise PluginError('MARKET_BAD_JSON', '市场索引不是 JSON') from exc


def classify_market_entry(entry: dict) -> dict:
    """Show market entries honestly: compatible / incompatible / needs-adapter /
    unverified. Market metadata never implies the plugin can run here."""
    if not isinstance(entry, dict):
        return {'status': 'unverified', 'reason': '条目格式无法识别'}
    pid = entry.get('id') or entry.get('name') or ''
    framework = entry.get('framework') or entry.get('dshFramework')
    declared = entry.get('taskbuddy') or {}
    if entry.get('format') == 1 and pid:
        # A DSH-format index entry: discoverable, but not runnable by TaskBuddy.
        return {'status': 'needs_adapter', 'reason': 'DSH/Cordis 插件需要适配，不能直接运行',
                'plugin_id': pid}
    if declared.get('framework') == 'taskbuddy-v1':
        if declared.get('runtime') in RUNTIMES:
            return {'status': 'compatible', 'reason': '声明兼容 TaskBuddy v1 插件接口',
                    'plugin_id': pid}
        return {'status': 'incompatible', 'reason': f'运行时不受支持：{declared.get("runtime")!r}',
                'plugin_id': pid}
    return {'status': 'unverified', 'reason': '未声明兼容性，需人工审查后再决定',
            'plugin_id': pid}
