"""Reviewed project verification profiles.

A profile is a server-owned, declarative description of HOW a trusted project may
be verified. The model can only choose among profiles the operator registered for
an allow-listed project; it can never supply a command, image, mount, user or
network flag.

Trust levels:
  STATIC_ONLY        read/analyse the project, never execute it
  TRUSTED_EXECUTION  allowlisted project + operator-reviewed profile
  BLOCKED            unknown project, missing profile, or profile incomplete

The actual run still goes through the existing ExecutionSupervisor +
VerificationController + rootless container; this module only narrows what may be
run, it never widens the sandbox.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

STATIC_ONLY = 'STATIC_ONLY'
TRUSTED_EXECUTION = 'TRUSTED_EXECUTION'
BLOCKED = 'BLOCKED'

# Fixed, reviewed programs. Each maps to an argv template; {tests} is a bounded
# list of validated relative paths. There is no shell anywhere in this mapping.
PROFILES = {
    'pytest-v1': {
        'runtime': 'pytest',
        'argv': ('/usr/local/bin/python', '-I', '-m', 'pytest', '-q', '-p', 'no:cacheprovider'),
        'expects': 'TASKBUDDY_REPORT',
        'description': '固定 pytest 测试计划（目标 + 回归），使用 C3-A 可信镜像',
        'image': 'trusted_test_image',
    },
    'compileall-v1': {
        'runtime': 'compileall',
        'argv': ('/usr/local/bin/python', '-I', '-m', 'compileall', '-q'),
        'expects': 'exit_code',
        'description': '仅做语法编译检查（不运行测试）',
        'image': 'trusted_test_image',
    },
}
RUNTIME_RE = re.compile(r'\A[a-z][a-z0-9-]{1,31}\Z')


class VerificationProfileError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ProjectProfile:
    """Operator-registered verification configuration for one project root."""
    project_root: str
    profile_id: str
    trust_level: str
    dependency_policy: str = 'locked-offline'
    allow_network: bool = False
    timeout_seconds: float = 60.0
    notes: str = ''
    project_identity: str = ''
    pinned_version: str = ''
    image_digest: str = ''
    cpu_count: float = 1.0
    memory_mib: int = 256
    pids_limit: int = 64
    max_output_bytes: int = 12000
    mount_scope: tuple[str, ...] = ()
    authorized: bool = True

    def public(self) -> dict:
        spec = PROFILES[self.profile_id]
        return {'project_root': self.project_root, 'profile_id': self.profile_id,
                'runtime': spec['runtime'], 'argv': list(spec['argv']),
                'expects': spec['expects'], 'image': spec['image'],
                'trust_level': self.trust_level, 'dependency_policy': self.dependency_policy,
                'allow_network': self.allow_network, 'timeout_seconds': self.timeout_seconds,
                'description': spec['description'], 'notes': self.notes,
                'project_identity': self.project_identity,
                'pinned_version': self.pinned_version,
                'image_digest': self.image_digest,
                'limits': {'cpu': self.cpu_count, 'memory_mib': self.memory_mib,
                           'pids': self.pids_limit, 'max_output_bytes': self.max_output_bytes},
                'mount_scope': list(self.mount_scope),
                'authorized': self.authorized}


def _norm(path: str) -> str:
    return str(Path(path).resolve()).casefold()


class ProjectProfileRegistry:
    """Reads workspace/trusted_projects.json (operator-maintained allowlist)."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {'authorized_directories': [], 'verification_profiles': {}}
        if not isinstance(data, dict):
            return {'authorized_directories': [], 'verification_profiles': {}}
        return data

    def list_profiles(self) -> dict[str, ProjectProfile]:
        data = self._load()
        profiles = {}
        for root, cfg in (data.get('verification_profiles') or {}).items():
            if not isinstance(cfg, dict):
                continue
            profile_id = cfg.get('profile_id')
            if profile_id not in PROFILES:
                continue
            trust = cfg.get('trust_level', TRUSTED_EXECUTION)
            if trust not in (STATIC_ONLY, TRUSTED_EXECUTION, BLOCKED):
                continue
            profiles[_norm(root)] = ProjectProfile(
                project_root=root, profile_id=profile_id, trust_level=trust,
                dependency_policy=str(cfg.get('dependency_policy', 'locked-offline')),
                allow_network=bool(cfg.get('allow_network', False)),
                timeout_seconds=float(cfg.get('timeout_seconds', 60.0)),
                notes=str(cfg.get('notes', ''))[:300],
                project_identity=str(cfg.get('project_identity', ''))[:200],
                pinned_version=str(cfg.get('pinned_version', ''))[:80],
                image_digest=str(cfg.get('image_digest', ''))[:100],
                cpu_count=float(cfg.get('cpu_count', 1.0)),
                memory_mib=int(cfg.get('memory_mib', 256)),
                pids_limit=int(cfg.get('pids_limit', 64)),
                max_output_bytes=int(cfg.get('max_output_bytes', 12000)),
                mount_scope=tuple(str(m)[:120] for m in (cfg.get('mount_scope') or [])),
                authorized=bool(cfg.get('authorized', True)))
        return profiles

    def trust_level(self, project_root: str) -> str:
        profiles = self.list_profiles()
        entry = profiles.get(_norm(project_root))
        if entry is None:
            return STATIC_ONLY
        return entry.trust_level

    def profile_for(self, project_root: str) -> ProjectProfile | None:
        return self.list_profiles().get(_norm(project_root))

    def require_executable(self, project_root: str, requested_profile: str | None = None) -> ProjectProfile:
        """Resolve the profile that may actually run, or raise. Model input can
        only *select* among registered profiles, never define one."""
        profile = self.profile_for(project_root)
        if profile is None:
            raise VerificationProfileError(
                'NO_VERIFICATION_PROFILE',
                '该项目没有登记的验证配置；只能做静态分析，不能执行测试')
        if profile.trust_level != TRUSTED_EXECUTION:
            raise VerificationProfileError(
                'NOT_TRUSTED_FOR_EXECUTION',
                f'项目信任级别为 {profile.trust_level}，不能执行代码')
        if requested_profile is not None and requested_profile != profile.profile_id:
            raise VerificationProfileError(
                'PROFILE_MISMATCH', '模型不能更换已登记的执行配置')
        if profile.allow_network:
            raise VerificationProfileError(
                'NETWORK_NOT_ALLOWED', '验证配置不允许启用网络')
        if not profile.authorized:
            raise VerificationProfileError(
                'NOT_AUTHORIZED', '操作员未授权该配置执行（authorized=false）')
        if not (0 < profile.cpu_count <= 1 and 32 <= profile.memory_mib <= 512
                and 1 <= profile.pids_limit <= 64 and 0 < profile.timeout_seconds <= 300
                and 1 <= profile.max_output_bytes <= 16000):
            raise VerificationProfileError(
                'UNSAFE_LIMITS', '验证配置的资源上限超出允许范围')
        return profile


def describe_status(registry: ProjectProfileRegistry, project_root: str) -> dict:
    profile = registry.profile_for(project_root)
    if profile is None:
        return {'trust_level': STATIC_ONLY,
                'executable': False,
                'reason': '未登记验证配置；仅静态分析'}
    return {'trust_level': profile.trust_level,
            'executable': profile.trust_level == TRUSTED_EXECUTION,
            'profile': profile.public()}
