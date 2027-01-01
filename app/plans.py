"""Store plan revisions, dependencies, file claims and checkpoints in SQLite.

A conditional update claims each step inside a write transaction. Task IDs
remain separate from plan IDs so completing a plan cannot approve a write.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from typing import Iterable, Literal
from uuid import uuid4

SCHEMA_VERSION = 4

# Delivery stages are deliberately separate from the plan lifecycle state.
# A COMPLETED plan means "all agents finished"; it never means "code applied".
DELIVERY_STAGES = ('EXECUTION_COMPLETE', 'PATCH_READY', 'TESTS_PASSED',
                   'AWAITING_APPROVAL', 'APPLIED', 'REJECTED', 'FAILED')

STEP_STATES = ('PENDING', 'READY', 'RUNNING', 'COMPLETED', 'BLOCKED', 'FAILED',
               'CANCELLED', 'SKIPPED')
PLAN_STATES = ('DRAFT', 'AWAITING_APPROVAL', 'ACTIVE', 'PAUSED', 'BLOCKED',
               'COMPLETED', 'CANCELLED')
RUN_STATES = ('QUEUED', 'STARTING', 'RUNNING', 'WAITING', 'COMPLETED', 'FAILED',
              'CANCELLED', 'INTERRUPTED')

# Server-owned transitions. Anything not listed is refused.
STEP_TRANSITIONS = {
    'PENDING': {'READY', 'CANCELLED', 'SKIPPED'},
    'READY': {'RUNNING', 'CANCELLED', 'SKIPPED', 'BLOCKED'},
    'RUNNING': {'COMPLETED', 'FAILED', 'BLOCKED', 'CANCELLED'},
    'COMPLETED': set(),
    'BLOCKED': {'READY', 'CANCELLED', 'FAILED'},
    'FAILED': {'READY', 'CANCELLED', 'SKIPPED'},
    'CANCELLED': set(),
    'SKIPPED': set(),
}
PLAN_TRANSITIONS = {
    'DRAFT': {'AWAITING_APPROVAL', 'CANCELLED'},
    'AWAITING_APPROVAL': {'ACTIVE', 'DRAFT', 'CANCELLED'},
    'ACTIVE': {'PAUSED', 'BLOCKED', 'COMPLETED', 'CANCELLED'},
    'PAUSED': {'ACTIVE', 'CANCELLED'},
    'BLOCKED': {'ACTIVE', 'CANCELLED'},
    'COMPLETED': set(),
    'CANCELLED': set(),
}
RUN_TRANSITIONS = {
    'QUEUED': {'STARTING', 'CANCELLED'},
    'STARTING': {'RUNNING', 'FAILED', 'CANCELLED'},
    'RUNNING': {'WAITING', 'COMPLETED', 'FAILED', 'CANCELLED', 'INTERRUPTED'},
    'WAITING': {'RUNNING', 'COMPLETED', 'FAILED', 'CANCELLED', 'INTERRUPTED'},
    'COMPLETED': set(),
    'FAILED': set(),
    'CANCELLED': set(),
    'INTERRUPTED': {'STARTING', 'CANCELLED'},
}

AGENT_ROLES = ('explore', 'research', 'implement', 'test', 'review')
# Tool permissions per role. Enforced in the dispatcher, not by prompt text.
ROLE_TOOLS = {
    'explore': {'glob_files', 'grep_code', 'repo_map', 'find_symbol',
                'find_references', 'read_file', 'git_status'},
    'research': {'glob_files', 'grep_code', 'read_file', 'repo_map'},
    'implement': {'glob_files', 'grep_code', 'repo_map', 'find_symbol', 'read_file',
                  'edit_file', 'write_file', 'preview_diff', 'git_status'},
    'test': {'read_file', 'glob_files', 'grep_code'},
    'review': {'glob_files', 'grep_code', 'repo_map', 'find_symbol',
               'find_references', 'read_file', 'git_status'},
}
DEFAULT_LIMITS = {
    'max_subagents': 8,
    'max_concurrent': 2,
    'max_depth': 1,
    'max_tool_calls_per_agent': 24,
    'max_replans': 3,
    'max_plan_seconds': 900,
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS plans (
    plan_id       TEXT PRIMARY KEY,
    session_id    TEXT,
    goal          TEXT NOT NULL,
    mode          TEXT NOT NULL DEFAULT 'plan',
    state         TEXT NOT NULL DEFAULT 'DRAFT',
    revision      INTEGER NOT NULL DEFAULT 1,
    limits_json   TEXT NOT NULL DEFAULT '{}',
    delivery_json TEXT NOT NULL DEFAULT '{}',
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL,
    error         TEXT
);
CREATE TABLE IF NOT EXISTS code_checkpoints (
    checkpoint_id   TEXT PRIMARY KEY,
    plan_id         TEXT NOT NULL,
    agent_run_id    TEXT,
    integration_id  TEXT,
    git_head        TEXT,
    baseline_json   TEXT NOT NULL DEFAULT '{}',
    files_json      TEXT NOT NULL DEFAULT '[]',
    diff_sha256     TEXT,
    test_json       TEXT NOT NULL DEFAULT '{}',
    approval        TEXT NOT NULL DEFAULT 'PENDING',
    work_copy       TEXT,
    created_at      REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_code_ckpt_plan ON code_checkpoints(plan_id, created_at);
CREATE TABLE IF NOT EXISTS write_claims (
    claim_id      TEXT PRIMARY KEY,
    plan_id       TEXT NOT NULL,
    step_id       TEXT NOT NULL,
    agent_run_id  TEXT NOT NULL,
    scope_json    TEXT NOT NULL,
    state         TEXT NOT NULL DEFAULT 'ACTIVE',
    created_at    REAL NOT NULL,
    released_at   REAL
);
CREATE INDEX IF NOT EXISTS idx_write_claims_active ON write_claims(plan_id, state);
CREATE TABLE IF NOT EXISTS file_evidence (
    evidence_id   TEXT PRIMARY KEY,
    plan_id       TEXT NOT NULL,
    agent_run_id  TEXT,
    step_id       TEXT,
    path          TEXT NOT NULL,
    sha256        TEXT,
    tool          TEXT NOT NULL,
    summary       TEXT NOT NULL DEFAULT '',
    created_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_file_evidence_plan ON file_evidence(plan_id, path);
CREATE TABLE IF NOT EXISTS file_candidates (
    candidate_id     TEXT PRIMARY KEY,
    plan_id          TEXT NOT NULL,
    step_id          TEXT,
    agent_run_id     TEXT NOT NULL,
    path             TEXT NOT NULL,
    display_path     TEXT NOT NULL DEFAULT '',
    operation        TEXT NOT NULL DEFAULT 'edit',
    base_sha256      TEXT,
    candidate_sha256 TEXT,
    work_copy        TEXT,
    handoff_from     TEXT NOT NULL DEFAULT '[]',
    created_at       REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_file_candidates_plan ON file_candidates(plan_id, path);
CREATE TABLE IF NOT EXISTS plan_revisions (
    plan_id       TEXT NOT NULL,
    revision      INTEGER NOT NULL,
    reason        TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    created_at    REAL NOT NULL,
    PRIMARY KEY (plan_id, revision)
);
CREATE TABLE IF NOT EXISTS steps (
    step_id       TEXT PRIMARY KEY,
    plan_id       TEXT NOT NULL,
    sequence      INTEGER NOT NULL,
    title         TEXT NOT NULL,
    detail        TEXT NOT NULL DEFAULT '',
    depends_on    TEXT NOT NULL DEFAULT '[]',
    role          TEXT NOT NULL DEFAULT 'explore',
    state         TEXT NOT NULL DEFAULT 'PENDING',
    completion    TEXT NOT NULL DEFAULT '[]',
    file_scope    TEXT NOT NULL DEFAULT '[]',
    result_json   TEXT,
    error         TEXT,
    claimed_by    TEXT,
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL,
    UNIQUE(plan_id, sequence)
);
CREATE INDEX IF NOT EXISTS idx_steps_plan ON steps(plan_id, sequence);
CREATE TABLE IF NOT EXISTS agent_runs (
    agent_run_id   TEXT PRIMARY KEY,
    plan_id        TEXT NOT NULL,
    step_id        TEXT,
    parent_run_id  TEXT,
    role           TEXT NOT NULL,
    state          TEXT NOT NULL DEFAULT 'QUEUED',
    task           TEXT NOT NULL,
    tools_json     TEXT NOT NULL DEFAULT '[]',
    budget_json    TEXT NOT NULL DEFAULT '{}',
    result_json    TEXT,
    error          TEXT,
    model_json     TEXT NOT NULL DEFAULT '{}',
    started_at     REAL,
    finished_at    REAL,
    created_at     REAL NOT NULL,
    updated_at     REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_plan ON agent_runs(plan_id, created_at);
CREATE TABLE IF NOT EXISTS delegations (
    delegation_id  TEXT PRIMARY KEY,
    plan_id        TEXT NOT NULL,
    parent_run_id  TEXT,
    child_run_id   TEXT NOT NULL,
    step_id        TEXT,
    role           TEXT NOT NULL,
    created_at     REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS checkpoints (
    checkpoint_id  TEXT PRIMARY KEY,
    plan_id        TEXT NOT NULL,
    revision       INTEGER NOT NULL,
    reason         TEXT NOT NULL,
    state_json     TEXT NOT NULL,
    created_at     REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS plan_events (
    event_id      TEXT PRIMARY KEY,
    plan_id       TEXT NOT NULL,
    step_id       TEXT,
    agent_run_id  TEXT,
    kind          TEXT NOT NULL,
    detail_json   TEXT NOT NULL DEFAULT '{}',
    created_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_plan ON plan_events(plan_id, created_at);
CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS plan_budget (
    plan_id        TEXT PRIMARY KEY,
    started_wall   REAL NOT NULL,
    deadline_wall  REAL NOT NULL,
    limit_seconds  REAL NOT NULL,
    state          TEXT NOT NULL DEFAULT 'ACTIVE',
    updated_at     REAL NOT NULL
);
"""


class PlanError(RuntimeError):
    def __init__(self, code: str, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.code, self.retryable = code, retryable

    def result(self) -> dict:
        return {'ok': False, 'error': {'code': self.code, 'message': str(self),
                                       'retryable': self.retryable}}


class AuthorizationError(RuntimeError):
    """A sensitive plan mutation was attempted without a valid principal."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# Principals allowed to act on a plan. They are issued by the SERVICE, never by
# request bodies or model output; the model can only ever be an agent role.
PRINCIPALS = ('operator', 'orchestrator', 'subagent')

_ACTOR = threading.local()


def authorize_actor(principal: str, *, plan_id: str | None = None):
    """Context manager binding the current thread to a server-issued principal."""
    if principal not in PRINCIPALS:
        raise AuthorizationError('INVALID_PRINCIPAL', f'未知主体：{principal}')

    class _Ctx:
        def __enter__(self):
            self._prev = getattr(_ACTOR, 'value', None)
            _ACTOR.value = {'principal': principal, 'plan_id': plan_id}
            return self

        def __exit__(self, *exc):
            _ACTOR.value = self._prev
            return False

    return _Ctx()


def current_actor() -> dict | None:
    return getattr(_ACTOR, 'value', None)


def require_actor(plan_id: str, *, allow: tuple[str, ...]) -> dict:
    """Enforce that the caller's server-issued principal may act on this plan."""
    actor = current_actor()
    if actor is None:
        raise AuthorizationError('NO_AUTHORIZATION_CONTEXT',
                                 '缺少服务端授权上下文，拒绝敏感计划操作')
    if actor['principal'] not in allow:
        raise AuthorizationError('FORBIDDEN_PRINCIPAL',
                                 f'主体 {actor["principal"]} 无权执行该操作')
    if actor.get('plan_id') is not None and actor['plan_id'] != plan_id:
        raise AuthorizationError('PLAN_SCOPE_VIOLATION',
                                 '授权上下文与目标计划不匹配')
    return actor


def _now() -> float:
    return time.time()


def _check_transition(table: dict, current: str, target: str, kind: str):
    if target not in table.get(current, set()):
        raise PlanError('INVALID_TRANSITION', f'{kind} 状态非法转移：{current} → {target}')


def normalize_scope_path(path: str) -> str | None:
    """Canonical form used for write-set comparison.

    Windows is case-insensitive and normalises some Unicode forms, so
    `Pkg/A.PY`, `pkg/a.py` and a NFD spelling can all address one file. We
    compare the casefolded NFC form; anything that is not a clean relative
    POSIX path returns None (and is refused, never guessed at).
    """
    if not isinstance(path, str):
        return None
    import unicodedata
    text = unicodedata.normalize('NFC', path.strip())
    if not text or '\\' in text or ':' in text or text.startswith('/'):
        return None
    parts = text.split('/')
    if any(p in ('', '.', '..') for p in parts):
        return None
    if any(ord(c) < 32 for c in text):
        return None
    return '/'.join(parts).casefold()


def scope_covers(scope: Iterable[str], path: str) -> bool:
    """True when `path` (normalised) is inside the declared write scope.

    An empty scope means "no write permission", not "everything". Patterns
    (`*`, `**`, `?`) are supported with the same matcher as the file tools.
    """
    target = normalize_scope_path(path)
    if target is None:
        return False
    for raw in scope:
        pattern = normalize_scope_path(raw)
        if pattern is None:
            continue
        if pattern == target:
            return True
        if any(ch in pattern for ch in '*?['):
            try:
                from .coding import CodingSession
                if CodingSession._matches(target, pattern):
                    return True
            except Exception:
                continue
    return False


def scopes_overlap(left: Iterable[str], right: Iterable[str]) -> list[str]:
    """Return the overlapping normalised paths/patterns between two scopes."""
    lset = {p for p in (normalize_scope_path(x) for x in left) if p}
    rset = {p for p in (normalize_scope_path(x) for x in right) if p}
    hits = sorted(lset & rset)
    for a in lset:
        for b in rset:
            if a == b or not (('*' in a or '?' in a or '[' in a) or ('*' in b or '?' in b or '[' in b)):
                continue
            try:
                from .coding import CodingSession
                if CodingSession._matches(a, b) or CodingSession._matches(b, a):
                    hits.append(f'{a} ~ {b}')
            except Exception:
                continue
    return sorted(set(hits))


class PlanStore:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._init()

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute('PRAGMA foreign_keys = ON')
            conn.execute('PRAGMA busy_timeout = 15000')
            conn.execute('PRAGMA journal_mode = WAL')
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _tx(self):
        with self._lock, self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                yield conn
            except BaseException:
                conn.execute('ROLLBACK')
                raise
            else:
                conn.execute('COMMIT')

    def _init(self):
        with self._lock, self._connect() as conn:
            conn.executescript(_SCHEMA)
            columns = {r['name'] for r in conn.execute('PRAGMA table_info(plans)')}
            if 'delivery_json' not in columns:
                conn.execute("ALTER TABLE plans ADD COLUMN delivery_json TEXT NOT NULL DEFAULT '{}'")
            run_cols = {r['name'] for r in conn.execute('PRAGMA table_info(agent_runs)')}
            if 'model_json' not in run_cols:
                conn.execute("ALTER TABLE agent_runs ADD COLUMN model_json TEXT NOT NULL DEFAULT '{}'")
            conn.execute('INSERT OR IGNORE INTO schema_meta(key,value) VALUES(?,?)',
                         ('schema_version', str(SCHEMA_VERSION)))
            conn.execute('UPDATE schema_meta SET value=? WHERE key=?',
                         (str(SCHEMA_VERSION), 'schema_version'))

    # events
    def _event(self, conn, plan_id, kind, *, step_id=None, agent_run_id=None, detail=None):
        conn.execute('INSERT INTO plan_events(event_id,plan_id,step_id,agent_run_id,kind,'
                     'detail_json,created_at) VALUES(?,?,?,?,?,?,?)',
                     (uuid4().hex, plan_id, step_id, agent_run_id, kind,
                      json.dumps(detail or {}, ensure_ascii=False), _now()))

    def events(self, plan_id: str, limit: int = 200) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute('SELECT * FROM plan_events WHERE plan_id=? '
                                'ORDER BY created_at LIMIT ?', (plan_id, limit)).fetchall()
        return [{'event_id': r['event_id'], 'kind': r['kind'], 'step_id': r['step_id'],
                 'agent_run_id': r['agent_run_id'], 'created_at': r['created_at'],
                 'detail': json.loads(r['detail_json'])} for r in rows]

    # plans
    def create_plan(self, goal: str, *, session_id: str | None = None,
                    limits: dict | None = None, mode: str = 'plan') -> dict:
        if mode not in ('plan', 'build'):
            raise PlanError('INVALID_MODE', 'mode 只能是 plan 或 build')
        plan_id = 'plan-' + uuid4().hex
        merged = {**DEFAULT_LIMITS, **(limits or {})}
        with self._tx() as conn:
            conn.execute('INSERT INTO plans(plan_id,session_id,goal,mode,state,revision,'
                         'limits_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)',
                         (plan_id, session_id, goal, mode, 'DRAFT', 1,
                          json.dumps(merged, ensure_ascii=False), _now(), _now()))
            self._event(conn, plan_id, 'PLAN_CREATED', detail={'goal': goal[:200], 'mode': mode})
        return self.get_plan(plan_id)

    def get_plan(self, plan_id: str) -> dict:
        with self._connect() as conn:
            row = conn.execute('SELECT * FROM plans WHERE plan_id=?', (plan_id,)).fetchone()
        if row is None:
            raise PlanError('PLAN_NOT_FOUND', '计划不存在')
        delivery = json.loads(row['delivery_json'] or '{}')
        return {'plan_id': row['plan_id'], 'session_id': row['session_id'],
                'goal': row['goal'], 'mode': row['mode'], 'state': row['state'],
                'revision': row['revision'], 'limits': json.loads(row['limits_json']),
                'delivery': delivery, 'delivery_stage': delivery.get('stage'),
                'created_at': row['created_at'], 'updated_at': row['updated_at'],
                'error': row['error']}

    def list_plans(self, session_id: str | None = None) -> list[dict]:
        with self._connect() as conn:
            if session_id:
                rows = conn.execute('SELECT plan_id FROM plans WHERE session_id=? '
                                    'ORDER BY created_at DESC', (session_id,)).fetchall()
            else:
                rows = conn.execute('SELECT plan_id FROM plans ORDER BY created_at DESC').fetchall()
        return [self.get_plan(r['plan_id']) for r in rows]

    def set_plan_mode(self, plan_id: str, mode: str) -> dict:
        if mode not in ('plan', 'build'):
            raise PlanError('INVALID_MODE', 'mode 只能是 plan 或 build')
        with self._tx() as conn:
            row = conn.execute('SELECT state FROM plans WHERE plan_id=?', (plan_id,)).fetchone()
            if row is None:
                raise PlanError('PLAN_NOT_FOUND', '计划不存在')
            if row['state'] in ('COMPLETED', 'CANCELLED'):
                raise PlanError('PLAN_CLOSED', '已结束的计划不能切换模式')
            conn.execute('UPDATE plans SET mode=?,updated_at=? WHERE plan_id=?',
                         (mode, _now(), plan_id))
            self._event(conn, plan_id, 'PLAN_MODE_CHANGED', detail={'mode': mode})
        return self.get_plan(plan_id)

    def set_plan_state(self, plan_id: str, target: str, *,
                       expected_revision: int | None = None,
                       error: str | None = None) -> dict:
        with self._tx() as conn:
            row = conn.execute('SELECT state,revision FROM plans WHERE plan_id=?',
                               (plan_id,)).fetchone()
            if row is None:
                raise PlanError('PLAN_NOT_FOUND', '计划不存在')
            if expected_revision is not None and row['revision'] != expected_revision:
                raise PlanError('REVISION_CONFLICT', '计划已被其他执行者修改')
            _check_transition(PLAN_TRANSITIONS, row['state'], target, '计划')
            conn.execute('UPDATE plans SET state=?,error=?,updated_at=? WHERE plan_id=?',
                         (target, error, _now(), plan_id))
            kind = {'AWAITING_APPROVAL': 'PLAN_SUBMITTED', 'ACTIVE': 'PLAN_STARTED',
                    'PAUSED': 'PLAN_PAUSED', 'BLOCKED': 'PLAN_BLOCKED',
                    'COMPLETED': 'PLAN_COMPLETED', 'CANCELLED': 'PLAN_CANCELLED'}.get(target, 'PLAN_UPDATED')
            self._event(conn, plan_id, kind, detail={'state': target})
        return self.get_plan(plan_id)

    # steps
    def add_step(self, plan_id: str, *, title: str, detail: str = '', role: str = 'explore',
                 depends_on: Iterable[str] = (), completion: Iterable[str] = (),
                 file_scope: Iterable[str] = (), expected_revision: int | None = None,
                 allow_active: bool = False) -> dict:
        if role not in AGENT_ROLES:
            raise PlanError('INVALID_ROLE', f'未知 Agent 角色：{role}')
        depends = list(dict.fromkeys(depends_on))
        with self._tx() as conn:
            plan = conn.execute('SELECT revision,state FROM plans WHERE plan_id=?',
                                (plan_id,)).fetchone()
            if plan is None:
                raise PlanError('PLAN_NOT_FOUND', '计划不存在')
            if expected_revision is not None and plan['revision'] != expected_revision:
                raise PlanError('REVISION_CONFLICT', '计划已被其他执行者修改')
            structural = ('DRAFT', 'AWAITING_APPROVAL')
            if plan['state'] not in structural and not (allow_active and plan['state'] in
                                                        ('ACTIVE', 'PAUSED', 'BLOCKED')):
                raise PlanError('PLAN_LOCKED', '计划已激活，结构不可直接修改；请重规划')
            known = {r['step_id'] for r in conn.execute(
                'SELECT step_id FROM steps WHERE plan_id=?', (plan_id,))}
            unknown = set(depends) - known
            if unknown:
                raise PlanError('UNKNOWN_DEPENDENCY', f'依赖不存在：{sorted(unknown)}')
            seq = conn.execute('SELECT COALESCE(MAX(sequence),0)+1 AS n FROM steps '
                               'WHERE plan_id=?', (plan_id,)).fetchone()['n']
            step_id = 'step-' + uuid4().hex[:12]
            conn.execute('INSERT INTO steps(step_id,plan_id,sequence,title,detail,depends_on,'
                         'role,state,completion,file_scope,created_at,updated_at) '
                         'VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                         (step_id, plan_id, seq, title[:200], detail[:1000],
                          json.dumps(depends), role, 'PENDING',
                          json.dumps(list(completion)), json.dumps(list(file_scope)),
                          _now(), _now()))
            conn.execute('UPDATE plans SET updated_at=? WHERE plan_id=?', (_now(), plan_id))
            self._event(conn, plan_id, 'STEP_ADDED', step_id=step_id,
                        detail={'title': title[:120], 'role': role})
        return self.get_step(step_id)

    def get_step(self, step_id: str) -> dict:
        with self._connect() as conn:
            row = conn.execute('SELECT * FROM steps WHERE step_id=?', (step_id,)).fetchone()
        if row is None:
            raise PlanError('STEP_NOT_FOUND', '步骤不存在')
        return self._step_row(row)

    @staticmethod
    def _step_row(row) -> dict:
        return {'step_id': row['step_id'], 'plan_id': row['plan_id'],
                'sequence': row['sequence'], 'title': row['title'], 'detail': row['detail'],
                'depends_on': json.loads(row['depends_on']), 'role': row['role'],
                'state': row['state'], 'completion': json.loads(row['completion']),
                'file_scope': json.loads(row['file_scope']),
                'result': json.loads(row['result_json']) if row['result_json'] else None,
                'error': row['error'], 'claimed_by': row['claimed_by']}

    def list_steps(self, plan_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute('SELECT * FROM steps WHERE plan_id=? ORDER BY sequence',
                                (plan_id,)).fetchall()
        return [self._step_row(r) for r in rows]

    def _set_dependencies(self, step_id: str, depends_on: Iterable[str]) -> None:
        with self._tx() as conn:
            row = conn.execute('SELECT plan_id FROM steps WHERE step_id=?',
                               (step_id,)).fetchone()
            if row is None:
                raise PlanError('STEP_NOT_FOUND', '步骤不存在')
            conn.execute('UPDATE steps SET depends_on=?,updated_at=? WHERE step_id=?',
                         (json.dumps(list(dict.fromkeys(depends_on))), _now(), step_id))

    def add_dependency(self, step_id: str, depends_on: str) -> bool:
        """Add one directed dependency without touching plan STRUCTURE.

        Plan revision guards approve/execute concurrency; adding an ordering
        edge keeps the same steps and the same write scopes, so it is an
        execution-level coordination fact, not a changed work scope. Returns
        False when the edge already exists.
        """
        if step_id == depends_on:
            return False
        with self._tx() as conn:
            row = conn.execute('SELECT plan_id,depends_on FROM steps WHERE step_id=?',
                               (step_id,)).fetchone()
            if row is None:
                raise PlanError('STEP_NOT_FOUND', '步骤不存在')
            exists = conn.execute('SELECT 1 FROM steps WHERE step_id=?',
                                  (depends_on,)).fetchone()
            if exists is None:
                raise PlanError('UNKNOWN_DEPENDENCY', '依赖不存在')
            deps = json.loads(row['depends_on'])
            if depends_on in deps:
                return False
            deps.append(depends_on)
            conn.execute('UPDATE steps SET depends_on=?,updated_at=? WHERE step_id=?',
                         (json.dumps(deps), _now(), step_id))
            self._event(conn, row['plan_id'], 'STEP_DEPENDENCY_ADDED', step_id=step_id,
                        detail={'depends_on': depends_on,
                                'reason': 'same-file serial coordination'})
        return True

    def dependency_closure(self, plan_id: str, step_ids: Iterable[str]) -> set[str]:
        """All transitive dependencies of `step_ids` inside one plan (cycle-safe)."""
        edges = {s['step_id']: list(s['depends_on']) for s in self.list_steps(plan_id)}
        seen: set[str] = set()
        stack = [d for sid in step_ids for d in edges.get(sid, [])]
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            stack.extend(edges.get(node, []))
        return seen

    def validate_dag(self, plan_id: str) -> None:
        """Reject cycles and dangling dependencies before a plan is approved."""
        steps = {s['step_id']: s for s in self.list_steps(plan_id)}
        for step in steps.values():
            for dep in step['depends_on']:
                if dep not in steps:
                    raise PlanError('UNKNOWN_DEPENDENCY', f'{step["step_id"]} 依赖不存在')
        state: dict[str, int] = {}

        def visit(node, stack):
            if state.get(node) == 1:
                raise PlanError('CYCLIC_DEPENDENCY', '计划存在循环依赖：' + ' -> '.join(stack + [node]))
            if state.get(node) == 2:
                return
            state[node] = 1
            for dep in steps[node]['depends_on']:
                visit(dep, stack + [node])
            state[node] = 2

        for node in steps:
            visit(node, [])

    def mark_ready(self, plan_id: str) -> list[str]:
        """Promote PENDING steps whose dependencies are all COMPLETED."""
        promoted = []
        with self._tx() as conn:
            rows = conn.execute('SELECT * FROM steps WHERE plan_id=?', (plan_id,)).fetchall()
            by_id = {r['step_id']: r for r in rows}
            for row in rows:
                if row['state'] != 'PENDING':
                    continue
                deps = json.loads(row['depends_on'])
                if all(by_id.get(d) and by_id[d]['state'] in ('COMPLETED', 'SKIPPED')
                       for d in deps):
                    conn.execute("UPDATE steps SET state='READY',updated_at=? WHERE step_id=?",
                                 (_now(), row['step_id']))
                    conn.execute("UPDATE plans SET updated_at=? WHERE plan_id=?",
                                 (_now(), plan_id))
                    self._event(conn, plan_id, 'STEP_READY', step_id=row['step_id'])
                    promoted.append(row['step_id'])
        return promoted

    def claim_step(self, step_id: str, agent_run_id: str) -> bool:
        """Atomic claim: only READY -> RUNNING succeeds, exactly once."""
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE steps SET state='RUNNING',claimed_by=?,updated_at=? "
                "WHERE step_id=? AND state='READY'",
                (agent_run_id, _now(), step_id))
            if cur.rowcount != 1:
                return False
            row = conn.execute('SELECT plan_id FROM steps WHERE step_id=?', (step_id,)).fetchone()
            self._event(conn, row['plan_id'], 'STEP_STARTED', step_id=step_id,
                        agent_run_id=agent_run_id)
        return True

    def finish_step(self, step_id: str, target: str, *, result: dict | None = None,
                    error: str | None = None) -> dict:
        if target not in ('COMPLETED', 'FAILED', 'BLOCKED', 'CANCELLED', 'SKIPPED'):
            raise PlanError('INVALID_TRANSITION', f'不允许的步骤终态：{target}')
        with self._tx() as conn:
            row = conn.execute('SELECT * FROM steps WHERE step_id=?', (step_id,)).fetchone()
            if row is None:
                raise PlanError('STEP_NOT_FOUND', '步骤不存在')
            _check_transition(STEP_TRANSITIONS, row['state'], target, '步骤')
            conn.execute('UPDATE steps SET state=?,result_json=?,error=?,updated_at=? '
                         'WHERE step_id=?',
                         (target, json.dumps(result, ensure_ascii=False) if result else None,
                          error, _now(), step_id))
            kind = 'STEP_COMPLETED' if target == 'COMPLETED' else f'STEP_{target}'
            self._event(conn, row['plan_id'], kind, step_id=step_id,
                        detail={'state': target, 'error': error})
        return self.get_step(step_id)

    def release_step(self, step_id: str) -> dict:
        """Return a RUNNING step to READY (e.g. after an interrupted run)."""
        with self._tx() as conn:
            row = conn.execute('SELECT plan_id,state FROM steps WHERE step_id=?',
                               (step_id,)).fetchone()
            if row is None:
                raise PlanError('STEP_NOT_FOUND', '步骤不存在')
            if row['state'] != 'RUNNING':
                raise PlanError('INVALID_TRANSITION', '只有 RUNNING 步骤可以释放')
            conn.execute("UPDATE steps SET state='READY',claimed_by=NULL,updated_at=? "
                         "WHERE step_id=?", (_now(), step_id))
            self._event(conn, row['plan_id'], 'STEP_RELEASED', step_id=step_id)
        return self.get_step(step_id)

    # revision / replan
    def revise_plan(self, plan_id: str, reason: str, *,
                    expected_revision: int) -> dict:
        with self._tx() as conn:
            row = conn.execute('SELECT * FROM plans WHERE plan_id=?', (plan_id,)).fetchone()
            if row is None:
                raise PlanError('PLAN_NOT_FOUND', '计划不存在')
            if row['revision'] != expected_revision:
                raise PlanError('REVISION_CONFLICT', 'revision 不匹配，拒绝覆盖')
            snapshot = self._snapshot(conn, plan_id)
            conn.execute('INSERT INTO plan_revisions(plan_id,revision,reason,snapshot_json,'
                         'created_at) VALUES(?,?,?,?,?)',
                         (plan_id, row['revision'], reason[:300],
                          json.dumps(snapshot, ensure_ascii=False), _now()))
            conn.execute('UPDATE plans SET revision=revision+1,updated_at=? WHERE plan_id=?',
                         (_now(), plan_id))
            self._event(conn, plan_id, 'PLAN_REVISED',
                        detail={'from': row['revision'], 'reason': reason[:200]})
        return self.get_plan(plan_id)

    def _snapshot(self, conn, plan_id: str) -> dict:
        plan = conn.execute('SELECT * FROM plans WHERE plan_id=?', (plan_id,)).fetchone()
        steps = conn.execute('SELECT * FROM steps WHERE plan_id=? ORDER BY sequence',
                             (plan_id,)).fetchall()
        return {'plan': {k: plan[k] for k in ('goal', 'state', 'revision', 'mode')},
                'steps': [self._step_row(s) for s in steps]}

    def revisions(self, plan_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute('SELECT * FROM plan_revisions WHERE plan_id=? '
                                'ORDER BY revision', (plan_id,)).fetchall()
        return [{'revision': r['revision'], 'reason': r['reason'],
                 'snapshot': json.loads(r['snapshot_json']), 'created_at': r['created_at']}
                for r in rows]

    # agent runs
    def create_run(self, plan_id: str, *, role: str, task: str, step_id: str | None = None,
                   parent_run_id: str | None = None, tools: Iterable[str] = (),
                   budget: dict | None = None) -> dict:
        if role not in AGENT_ROLES:
            raise PlanError('INVALID_ROLE', f'未知 Agent 角色：{role}')
        run_id = 'run-' + uuid4().hex
        with self._tx() as conn:
            plan = conn.execute('SELECT limits_json FROM plans WHERE plan_id=?',
                                (plan_id,)).fetchone()
            if plan is None:
                raise PlanError('PLAN_NOT_FOUND', '计划不存在')
            conn.execute('INSERT INTO agent_runs(agent_run_id,plan_id,step_id,parent_run_id,'
                         'role,state,task,tools_json,budget_json,created_at,updated_at) '
                         'VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                         (run_id, plan_id, step_id, parent_run_id, role, 'QUEUED',
                          task[:2000], json.dumps(list(tools)),
                          json.dumps(budget or {}), _now(), _now()))
            self._event(conn, plan_id, 'AGENT_QUEUED', step_id=step_id, agent_run_id=run_id,
                        detail={'role': role})
        return self.get_run(run_id)

    def get_run(self, run_id: str) -> dict:
        with self._connect() as conn:
            row = conn.execute('SELECT * FROM agent_runs WHERE agent_run_id=?',
                               (run_id,)).fetchone()
            if row is None:
                raise PlanError('RUN_NOT_FOUND', 'Agent 运行不存在')
            delegation = conn.execute('SELECT delegation_id FROM delegations WHERE '
                                      'child_run_id=?', (run_id,)).fetchone()
        return {'agent_run_id': row['agent_run_id'], 'plan_id': row['plan_id'],
                'step_id': row['step_id'], 'parent_run_id': row['parent_run_id'],
                'role': row['role'], 'state': row['state'], 'task': row['task'],
                'tools': json.loads(row['tools_json']), 'budget': json.loads(row['budget_json']),
                'result': json.loads(row['result_json']) if row['result_json'] else None,
                'error': row['error'], 'started_at': row['started_at'],
                'finished_at': row['finished_at'], 'created_at': row['created_at'],
                'model_identity': json.loads(row['model_json'] or '{}'),
                'delegation_id': delegation['delegation_id'] if delegation else None}

    def set_run_model_identity(self, run_id: str, identity: dict) -> dict:
        """Fix the model identity for a run. It can be set ONCE, before the run
        does any model work, and never changed afterwards (no mid-run switch)."""
        with self._tx() as conn:
            row = conn.execute('SELECT model_json,state FROM agent_runs WHERE '
                               'agent_run_id=?', (run_id,)).fetchone()
            if row is None:
                raise PlanError('RUN_NOT_FOUND', 'Agent 运行不存在')
            existing = json.loads(row['model_json'] or '{}')
            if existing and existing != identity:
                raise PlanError('MODEL_SWITCH_REFUSED',
                                '运行中的 Agent 不允许切换模型')
            if not existing:
                conn.execute('UPDATE agent_runs SET model_json=?,updated_at=? '
                             'WHERE agent_run_id=?',
                             (json.dumps(identity, ensure_ascii=False), _now(), run_id))
                plan_id = self._run_plan_id(conn, run_id)
                if plan_id:
                    self._event(conn, plan_id, 'MODEL_BOUND',
                                agent_run_id=run_id, detail=identity)
        return identity

    def _run_plan_id(self, conn, run_id: str) -> str | None:
        row = conn.execute('SELECT plan_id FROM agent_runs WHERE agent_run_id=?',
                           (run_id,)).fetchone()
        return row['plan_id'] if row else None

    def list_runs(self, plan_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute('SELECT agent_run_id FROM agent_runs WHERE plan_id=? '
                                'ORDER BY created_at', (plan_id,)).fetchall()
        return [self.get_run(r['agent_run_id']) for r in rows]

    def set_run_state(self, run_id: str, target: str, *, result: dict | None = None,
                      error: str | None = None) -> dict:
        with self._tx() as conn:
            row = conn.execute('SELECT * FROM agent_runs WHERE agent_run_id=?',
                               (run_id,)).fetchone()
            if row is None:
                raise PlanError('RUN_NOT_FOUND', 'Agent 运行不存在')
            _check_transition(RUN_TRANSITIONS, row['state'], target, 'AgentRun')
            started = row['started_at']
            finished = row['finished_at']
            if target in ('RUNNING', 'STARTING') and started is None:
                started = _now()
            if target in ('COMPLETED', 'FAILED', 'CANCELLED', 'INTERRUPTED'):
                finished = _now()
            conn.execute('UPDATE agent_runs SET state=?,result_json=?,error=?,started_at=?,'
                         'finished_at=?,updated_at=? WHERE agent_run_id=?',
                         (target, json.dumps(result, ensure_ascii=False) if result else None,
                          error, started, finished, _now(), run_id))
            kinds = {'RUNNING': 'AGENT_STARTED', 'COMPLETED': 'AGENT_COMPLETED',
                     'FAILED': 'AGENT_FAILED', 'CANCELLED': 'AGENT_CANCELLED',
                     'INTERRUPTED': 'AGENT_INTERRUPTED'}
            if target in kinds:
                self._event(conn, row['plan_id'], kinds[target], step_id=row['step_id'],
                            agent_run_id=run_id, detail={'error': error})
        return self.get_run(run_id)

    def record_delegation(self, plan_id: str, *, parent_run_id: str | None,
                          child_run_id: str, step_id: str | None, role: str) -> str:
        delegation_id = 'dlg-' + uuid4().hex
        with self._tx() as conn:
            conn.execute('INSERT INTO delegations(delegation_id,plan_id,parent_run_id,'
                         'child_run_id,step_id,role,created_at) VALUES(?,?,?,?,?,?,?)',
                         (delegation_id, plan_id, parent_run_id, child_run_id, step_id,
                          role, _now()))
            self._event(conn, plan_id, 'AGENT_DELEGATED', step_id=step_id,
                        agent_run_id=child_run_id,
                        detail={'delegation_id': delegation_id, 'role': role})
        return delegation_id

    def count_runs(self, plan_id: str) -> int:
        with self._connect() as conn:
            return conn.execute('SELECT COUNT(*) c FROM agent_runs WHERE plan_id=?',
                                (plan_id,)).fetchone()['c']

    # checkpoints
    def checkpoint(self, plan_id: str, reason: str) -> str:
        checkpoint_id = 'ckpt-' + uuid4().hex
        with self._tx() as conn:
            row = conn.execute('SELECT revision FROM plans WHERE plan_id=?',
                               (plan_id,)).fetchone()
            if row is None:
                raise PlanError('PLAN_NOT_FOUND', '计划不存在')
            state = self._snapshot(conn, plan_id)
            conn.execute('INSERT INTO checkpoints(checkpoint_id,plan_id,revision,reason,'
                         'state_json,created_at) VALUES(?,?,?,?,?,?)',
                         (checkpoint_id, plan_id, row['revision'], reason[:200],
                          json.dumps(state, ensure_ascii=False), _now()))
        return checkpoint_id

    def checkpoints(self, plan_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute('SELECT * FROM checkpoints WHERE plan_id=? ORDER BY created_at',
                                (plan_id,)).fetchall()
        return [{'checkpoint_id': r['checkpoint_id'], 'revision': r['revision'],
                 'reason': r['reason'], 'created_at': r['created_at'],
                 'state': json.loads(r['state_json'])} for r in rows]

    # restart recovery
    def recover_after_restart(self, plan_id: str) -> dict:
        """Mark live runs INTERRUPTED and release their steps. Never auto-resumes
        model calls, edits or test execution."""
        interrupted, released = [], []
        with self._tx() as conn:
            rows = conn.execute("SELECT agent_run_id,step_id,state FROM agent_runs "
                                "WHERE plan_id=? AND state IN ('QUEUED','STARTING','RUNNING',"
                                "'WAITING')", (plan_id,)).fetchall()
            for row in rows:
                conn.execute("UPDATE agent_runs SET state='INTERRUPTED',updated_at=?,"
                             "error='service restart' WHERE agent_run_id=?",
                             (_now(), row['agent_run_id']))
                self._event(conn, plan_id, 'AGENT_INTERRUPTED',
                            agent_run_id=row['agent_run_id'], detail={'reason': 'restart'})
                interrupted.append(row['agent_run_id'])
            steps = conn.execute("SELECT step_id FROM steps WHERE plan_id=? AND state='RUNNING'",
                                 (plan_id,)).fetchall()
            for row in steps:
                conn.execute("UPDATE steps SET state='READY',claimed_by=NULL,updated_at=? "
                             "WHERE step_id=?", (_now(), row['step_id']))
                self._event(conn, plan_id, 'STEP_RELEASED', step_id=row['step_id'],
                            detail={'reason': 'restart'})
                released.append(row['step_id'])
            plan = conn.execute('SELECT state FROM plans WHERE plan_id=?', (plan_id,)).fetchone()
            released_claims = conn.execute(
                "UPDATE write_claims SET state='RELEASED',released_at=? "
                "WHERE plan_id=? AND state='ACTIVE'", (_now(), plan_id)).rowcount
            if released_claims:
                self._event(conn, plan_id, 'WRITE_SCOPE_RELEASED',
                            detail={'count': released_claims, 'reason': 'restart'})
            if plan and plan['state'] == 'ACTIVE' and (interrupted or released):
                conn.execute("UPDATE plans SET state='PAUSED',error=?,updated_at=? "
                             "WHERE plan_id=?", ('服务重启后暂停；需人工恢复', _now(), plan_id))
                self._event(conn, plan_id, 'PLAN_PAUSED', detail={'reason': 'restart'})
        return {'interrupted_runs': interrupted, 'released_steps': released}

    def plan_view(self, plan_id: str) -> dict:
        plan = self.get_plan(plan_id)
        return {'plan': plan, 'steps': self.list_steps(plan_id), 'runs': self.list_runs(plan_id),
                'events': self.events(plan_id), 'revisions': self.revisions(plan_id),
                'checkpoints': [{k: v for k, v in c.items() if k != 'state'}
                                for c in self.checkpoints(plan_id)],
                'code_checkpoints': self.code_checkpoints(plan_id)}

    # delivery stages
    def set_delivery(self, plan_id: str, stage: str, **detail) -> dict:
        """Record a DELIVERY stage without inventing a plan state.

        PLAN COMPLETED == every agent finished. It never means the patch was
        applied. This field says exactly how far delivery actually got.
        """
        if stage not in DELIVERY_STAGES:
            raise PlanError('INVALID_DELIVERY_STAGE', f'未知交付阶段：{stage}')
        with self._tx() as conn:
            row = conn.execute('SELECT delivery_json FROM plans WHERE plan_id=?',
                               (plan_id,)).fetchone()
            if row is None:
                raise PlanError('PLAN_NOT_FOUND', '计划不存在')
            current = json.loads(row['delivery_json'] or '{}')
            history = current.get('history', [])
            history.append({'stage': stage, 'time': _now(),
                            'detail': {k: v for k, v in detail.items() if k != 'history'}})
            current.update({'stage': stage, 'updated_at': _now(), 'history': history[-50:]})
            current.update({k: v for k, v in detail.items() if k != 'history'})
            conn.execute('UPDATE plans SET delivery_json=?,updated_at=? WHERE plan_id=?',
                         (json.dumps(current, ensure_ascii=False), _now(), plan_id))
            self._event(conn, plan_id, 'DELIVERY_' + stage, detail=detail)
        return self.get_plan(plan_id)

    # plan wall-clock budget
    def start_plan_budget(self, plan_id: str, limit_seconds: float) -> dict:
        """Start the plan's wall-clock clock exactly once.

        The deadline is persisted as a WALL timestamp so it survives a service
        restart. A second call is a no-op and returns the existing deadline:
        consuming budget must never be reset by re-running or restarting.
        """
        with self._tx() as conn:
            row = conn.execute('SELECT * FROM plan_budget WHERE plan_id=?',
                               (plan_id,)).fetchone()
            if row is not None:
                return self._budget_row(row)
            now = _now()
            conn.execute('INSERT INTO plan_budget(plan_id,started_wall,deadline_wall,'
                         'limit_seconds,state,updated_at) VALUES(?,?,?,?,?,?)',
                         (plan_id, now, now + float(limit_seconds),
                          float(limit_seconds), 'ACTIVE', now))
            self._event(conn, plan_id, 'PLAN_BUDGET_STARTED',
                        detail={'limit_seconds': float(limit_seconds),
                                'deadline_wall': now + float(limit_seconds)})
            row = conn.execute('SELECT * FROM plan_budget WHERE plan_id=?',
                               (plan_id,)).fetchone()
        return self._budget_row(row)

    @staticmethod
    def _budget_row(row) -> dict:
        return {'plan_id': row['plan_id'],
                'started_wall': row['started_wall'],
                'deadline_wall': row['deadline_wall'],
                'limit_seconds': row['limit_seconds'],
                'state': row['state'],
                'remaining_seconds': max(0.0, row['deadline_wall'] - _now()),
                'expired': _now() >= row['deadline_wall']}

    def plan_budget(self, plan_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute('SELECT * FROM plan_budget WHERE plan_id=?',
                               (plan_id,)).fetchone()
        return self._budget_row(row) if row else None

    def expire_plan_budget(self, plan_id: str) -> dict | None:
        with self._tx() as conn:
            row = conn.execute('SELECT * FROM plan_budget WHERE plan_id=?',
                               (plan_id,)).fetchone()
            if row is None:
                return None
            if row['state'] != 'EXPIRED':
                conn.execute("UPDATE plan_budget SET state='EXPIRED',updated_at=? "
                             "WHERE plan_id=?", (_now(), plan_id))
                self._event(conn, plan_id, 'PLAN_BUDGET_EXPIRED',
                            detail={'deadline_wall': row['deadline_wall']})
            row = conn.execute('SELECT * FROM plan_budget WHERE plan_id=?',
                               (plan_id,)).fetchone()
        return self._budget_row(row)

    # write-scope ownership
    def acquire_write_scope(self, plan_id: str, step_id: str, agent_run_id: str,
                            scope: Iterable[str]) -> dict:
        """Atomically grant an exclusive write scope to one implement run.

        This is enforced HERE, in SQLite, not by DAG ordering. Two overlapping
        scopes can never both be ACTIVE, so two agents cannot silently edit the
        same file in parallel and have one overwrite the other.
        """
        raw = [str(s) for s in scope]
        normalized = {p for p in (normalize_scope_path(s) for s in raw) if p}
        if not normalized:
            raise PlanError('EMPTY_WRITE_SCOPE', '写入型步骤必须声明明确的文件范围')
        claim_id = 'wcl-' + uuid4().hex
        with self._tx() as conn:
            active = conn.execute("SELECT * FROM write_claims WHERE plan_id=? AND state='ACTIVE'",
                                  (plan_id,)).fetchall()
            for row in active:
                if row['step_id'] == step_id:
                    continue
                if row['agent_run_id'] == agent_run_id:
                    continue
                overlap = scopes_overlap(raw, json.loads(row['scope_json']))
                if overlap:
                    raise PlanError('WRITE_SCOPE_CONFLICT',
                                    f'文件写入范围与运行中的 Agent 冲突：{overlap[:3]}',
                                    retryable=True)
            conn.execute('INSERT INTO write_claims(claim_id,plan_id,step_id,agent_run_id,'
                         'scope_json,state,created_at) VALUES(?,?,?,?,?,?,?)',
                         (claim_id, plan_id, step_id, agent_run_id,
                          json.dumps(raw, ensure_ascii=False), 'ACTIVE', _now()))
            self._event(conn, plan_id, 'WRITE_SCOPE_CLAIMED', step_id=step_id,
                        agent_run_id=agent_run_id,
                        detail={'claim_id': claim_id, 'scope': raw[:20]})
        return {'claim_id': claim_id, 'scope': raw}

    def release_write_scope(self, plan_id: str, agent_run_id: str, *,
                            reason: str = 'released') -> int:
        with self._tx() as conn:
            cur = conn.execute("UPDATE write_claims SET state='RELEASED',released_at=? "
                               "WHERE plan_id=? AND agent_run_id=? AND state='ACTIVE'",
                               (_now(), plan_id, agent_run_id))
            if cur.rowcount:
                self._event(conn, plan_id, 'WRITE_SCOPE_RELEASED',
                            agent_run_id=agent_run_id,
                            detail={'count': cur.rowcount, 'reason': reason})
            return cur.rowcount

    def active_write_scopes(self, plan_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM write_claims WHERE plan_id=? AND state='ACTIVE' "
                                "ORDER BY created_at", (plan_id,)).fetchall()
        return [{'claim_id': r['claim_id'], 'step_id': r['step_id'],
                 'agent_run_id': r['agent_run_id'], 'scope': json.loads(r['scope_json']),
                 'created_at': r['created_at']} for r in rows]

    def claimed_write_paths(self, plan_id: str, *, exclude_step_id: str | None = None) -> set[str]:
        """Normalised files currently claimed by any OTHER run (ACTIVE claims).

        Used so a later implementer does not re-patch a file another step already
        owns — two patches to one file cannot be integrated automatically.
        """
        claimed: set[str] = set()
        for claim in self.active_write_scopes(plan_id):
            if exclude_step_id and claim['step_id'] == exclude_step_id:
                continue
            for raw in claim['scope']:
                norm = normalize_scope_path(raw)
                if norm:
                    claimed.add(norm)
        return claimed

    def verify_write_scope(self, plan_id: str, agent_run_id: str,
                           touched_paths: Iterable[str]) -> list[str]:
        """Re-check AFTER the agent ran: every actually-touched path must be in
        its granted scope. Returns violations; callers must treat them as fatal.
        """
        with self._connect() as conn:
            row = conn.execute("SELECT scope_json FROM write_claims WHERE plan_id=? AND "
                               "agent_run_id=? ORDER BY created_at LIMIT 1",
                               (plan_id, agent_run_id)).fetchone()
        if row is None:
            return ['(no write claim recorded)']
        scope = json.loads(row['scope_json'])
        return [p for p in touched_paths if not scope_covers(scope, p)]

    # code checkpoints
    def save_code_checkpoint(self, plan_id: str, *, agent_run_id: str | None = None,
                             integration_id: str | None = None, git_head: str | None = None,
                             baseline: dict | None = None, files: Iterable[dict] = (),
                             diff_sha256: str | None = None, test_result: dict | None = None,
                             approval: str = 'PENDING',
                             work_copy: str | None = None) -> str:
        checkpoint_id = 'ckcode-' + uuid4().hex
        with self._tx() as conn:
            conn.execute('INSERT INTO code_checkpoints(checkpoint_id,plan_id,agent_run_id,'
                         'integration_id,git_head,baseline_json,files_json,diff_sha256,'
                         'test_json,approval,work_copy,created_at) '
                         'VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                         (checkpoint_id, plan_id, agent_run_id, integration_id, git_head,
                          json.dumps(baseline or {}, ensure_ascii=False),
                          json.dumps(list(files), ensure_ascii=False), diff_sha256,
                          json.dumps(test_result or {}, ensure_ascii=False), approval,
                          work_copy, _now()))
            self._event(conn, plan_id, 'CODE_CHECKPOINT', agent_run_id=agent_run_id,
                        detail={'checkpoint_id': checkpoint_id, 'approval': approval,
                                'files': len(list(files))})
        return checkpoint_id

    def code_checkpoints(self, plan_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute('SELECT * FROM code_checkpoints WHERE plan_id=? '
                                'ORDER BY created_at', (plan_id,)).fetchall()
        return [{'checkpoint_id': r['checkpoint_id'], 'plan_id': r['plan_id'],
                 'agent_run_id': r['agent_run_id'], 'integration_id': r['integration_id'],
                 'git_head': r['git_head'], 'baseline': json.loads(r['baseline_json']),
                 'files': json.loads(r['files_json']), 'diff_sha256': r['diff_sha256'],
                 'test_result': json.loads(r['test_json']), 'approval': r['approval'],
                 'work_copy': r['work_copy'], 'created_at': r['created_at']} for r in rows]

    # per-file candidate lineage
    def record_file_candidates(self, plan_id: str, *, step_id: str | None,
                               agent_run_id: str, work_copy: str | None,
                               files: Iterable[dict],
                               handoff_from: Iterable[str] = ()) -> list[str]:
        """Persist the VERSION of each file a write run produced.

        A later serial step reads its base from the newest candidate in this
        chain, so a second legitimate edit continues the first rather than
        overwriting it. `handoff_from` names the runs whose versions this run
        built on, so the parent can prove an ordered chain instead of guessing.
        """
        rows, ids = [], []
        for meta in files:
            if not isinstance(meta, dict):
                continue
            path = normalize_scope_path(str(meta.get('path') or ''))
            if not path:
                continue
            candidate_id = 'cand-' + uuid4().hex
            ids.append(candidate_id)
            rows.append((candidate_id, plan_id, step_id, agent_run_id, path,
                         str(meta.get('path') or ''),
                         str(meta.get('operation') or 'edit'),
                         meta.get('original_sha256'), meta.get('new_sha256'),
                         work_copy, json.dumps(list(handoff_from)),
                         _now()))
        if not rows:
            return []
        with self._tx() as conn:
            conn.executemany('INSERT INTO file_candidates(candidate_id,plan_id,step_id,'
                             'agent_run_id,path,display_path,operation,base_sha256,'
                             'candidate_sha256,work_copy,handoff_from,created_at) '
                             'VALUES(?,?,?,?,?,?,?,?,?,?,?,?)', rows)
            self._event(conn, plan_id, 'FILE_CANDIDATES', step_id=step_id,
                        agent_run_id=agent_run_id,
                        detail={'count': len(rows), 'paths': [r[4] for r in rows[:20]],
                                'handoff_from': list(handoff_from)[:10]})
        return ids

    def file_candidates(self, plan_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute('SELECT * FROM file_candidates WHERE plan_id=? '
                                'ORDER BY created_at, rowid', (plan_id,)).fetchall()
        return [{'candidate_id': r['candidate_id'], 'step_id': r['step_id'],
                 'agent_run_id': r['agent_run_id'], 'path': r['path'],
                 'display_path': r['display_path'] or r['path'],
                 'operation': r['operation'], 'base_sha256': r['base_sha256'],
                 'candidate_sha256': r['candidate_sha256'], 'work_copy': r['work_copy'],
                 'handoff_from': json.loads(r['handoff_from']),
                 'created_at': r['created_at']} for r in rows]

    def handoff_chain(self, plan_id: str, step_id: str,
                      paths: Iterable[str] | None = None) -> dict[str, list[dict]]:
        """Ordered predecessor candidate versions this step may continue.

        A chain exists for a path when every provider is a strict DAG ancestor,
        the first link starts from a recorded baseline, each link's base equals
        the previous link's candidate, and the LAST link is the newest version
        in the plan. That is a proof of version order, not a path-overlap guess.
        """
        wanted = ({normalize_scope_path(str(p)) for p in paths if normalize_scope_path(str(p))}
                  if paths is not None else None)
        steps = {s['step_id']: s for s in self.list_steps(plan_id)}
        ancestors = self.dependency_closure(plan_id, [step_id])
        candidates = self.file_candidates(plan_id)
        by_path: dict[str, list[dict]] = {}
        for cand in candidates:
            if cand['step_id'] == step_id:
                continue
            by_path.setdefault(cand['path'], []).append(cand)
        newest = {path: chain[-1] for path, chain in
                  ((p, sorted(cs, key=lambda c: (c['created_at'], c['candidate_id'])))
                   for p, cs in by_path.items())}
        out: dict[str, list[dict]] = {}
        for path, chain in by_path.items():
            if wanted is not None and path not in wanted:
                continue
            providers = [c for c in chain
                         if c['step_id'] in ancestors
                         and steps.get(c['step_id'], {}).get('state') == 'COMPLETED']
            providers.sort(key=lambda c: (steps.get(c['step_id'], {}).get('sequence', 0),
                                          c['created_at']))
            if not providers:
                continue
            if providers[0]['operation'] == 'edit' and providers[0]['base_sha256'] is None:
                continue
            if any(later['base_sha256'] != prev['candidate_sha256']
                   for prev, later in zip(providers, providers[1:])):
                continue
            if newest.get(path) is not providers[-1]:
                # A newer version exists from another step: not this chain.
                continue
            out[path] = [{'candidate_id': c['candidate_id'], 'step_id': c['step_id'],
                          'agent_run_id': c['agent_run_id'], 'path': c['path'],
                          'display_path': c['display_path'],
                          'base_sha256': c['base_sha256'],
                          'candidate_sha256': c['candidate_sha256'],
                          'work_copy': c['work_copy']} for c in providers]
        return out

    # server-confirmed file evidence
    def record_file_evidence(self, plan_id: str, agent_run_id: str, step_id: str | None,
                             paths: Iterable[dict]) -> int:
        """Persist files the SERVER confirmed exist via a successful tool call.

        Each entry is `{path, sha256?, tool, summary?}`. This is evidence, not
        permission: it can seed a scope-resolution candidate list, but it never
        grants write access on its own.
        """
        rows = []
        for item in paths:
            if not isinstance(item, dict):
                continue
            norm = normalize_scope_path(str(item.get('path') or ''))
            if not norm:
                continue
            rows.append((uuid4().hex, plan_id, agent_run_id, step_id, norm,
                         str(item.get('sha256') or '')[:80] or None,
                         str(item.get('tool') or '')[:40],
                         str(item.get('summary') or '')[:200], _now()))
        if not rows:
            return 0
        with self._tx() as conn:
            conn.executemany('INSERT INTO file_evidence(evidence_id,plan_id,agent_run_id,'
                             'step_id,path,sha256,tool,summary,created_at) '
                             'VALUES(?,?,?,?,?,?,?,?,?)', rows)
            self._event(conn, plan_id, 'FILE_EVIDENCE', agent_run_id=agent_run_id,
                        step_id=step_id, detail={'count': len(rows),
                                                 'paths': [r[4] for r in rows[:20]]})
        return len(rows)

    def file_evidence(self, plan_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute('SELECT * FROM file_evidence WHERE plan_id=? '
                                'ORDER BY created_at', (plan_id,)).fetchall()
        return [{'evidence_id': r['evidence_id'], 'agent_run_id': r['agent_run_id'],
                 'step_id': r['step_id'], 'path': r['path'], 'sha256': r['sha256'],
                 'tool': r['tool'], 'summary': r['summary'],
                 'created_at': r['created_at']} for r in rows]

    def reissue_write_scope(self, plan_id: str, agent_run_id: str,
                            extra_scope: Iterable[str]) -> dict:
        """Atomically widen ONE agent's active write claim to `extra_scope`.

        Re-checks overlap with every OTHER active claim under BEGIN IMMEDIATE,
        so a dynamic scope adjustment cannot race another writer. Records the
        reason and the before/after scope on the plan event log for audit.
        """
        add = [s for s in (str(x) for x in extra_scope) if normalize_scope_path(s)]
        if not add:
            raise PlanError('EMPTY_WRITE_SCOPE', '动态写集为空')
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM write_claims WHERE plan_id=? AND "
                               "agent_run_id=? AND state='ACTIVE' "
                               "ORDER BY created_at LIMIT 1",
                               (plan_id, agent_run_id)).fetchone()
            if row is None:
                raise PlanError('NO_WRITE_CLAIM', '该运行没有有效的写 claim，不能动态调整')
            current = json.loads(row['scope_json'])
            merged = list(current)
            seen = {normalize_scope_path(s) for s in current}
            for path in add:
                norm = normalize_scope_path(path)
                if norm and norm not in seen:
                    merged.append(path)
                    seen.add(norm)
            active = conn.execute("SELECT * FROM write_claims WHERE plan_id=? AND "
                                  "state='ACTIVE'", (plan_id,)).fetchall()
            for other in active:
                if other['claim_id'] == row['claim_id']:
                    continue
                overlap = scopes_overlap(add, json.loads(other['scope_json']))
                if overlap:
                    raise PlanError('WRITE_SCOPE_CONFLICT',
                                    f'动态写集与运行中的 Agent 冲突：{overlap[:3]}',
                                    retryable=True)
            conn.execute("UPDATE write_claims SET scope_json=? WHERE claim_id=?",
                         (json.dumps(merged, ensure_ascii=False), row['claim_id']))
            self._event(conn, plan_id, 'WRITE_SCOPE_UPDATED',
                        step_id=row['step_id'], agent_run_id=agent_run_id,
                        detail={'claim_id': row['claim_id'], 'added': add[:20],
                                'before': current[:20], 'after': merged[:20],
                                'reason': 'evidence-based target resolution'})
        return {'claim_id': row['claim_id'], 'scope': merged, 'added': add}
