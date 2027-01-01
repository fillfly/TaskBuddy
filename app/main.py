"""Local-only FastAPI UI and approval gate. Run with --host 127.0.0.1."""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ConfigDict, field_validator
from typing import Literal
from urllib.parse import urlsplit

from . import __version__
from .agent import run_agent
from .desktop_security import install_instance_guard
from .plans import PlanError, PlanStore
from .project_profiles import ProjectProfileRegistry
from .settings import (INPUT_DIR, OUTPUT_DIR, PROJECT_ROOT, STATIC_DIR, WORKSPACE_ROOT,
                       ensure_data_dirs, llm_settings)
from .state import TaskStore
from .session_store import SessionStore, SessionStoreError
from .plugins import (PluginError, PluginRegistry, TRUSTED_PLUGINS, classify_market_entry,
                      fetch_market_index)
from .workspace import Workspace, WorkspaceError
from .coding import CodingSession, CodingError
from .verification import VerificationPlan
from .execution import DisabledExecutor


@asynccontextmanager
async def lifespan(app: FastAPI):
    recover_persisted_tasks()
    yield


ensure_data_dirs()
app = FastAPI(title="TaskBuddy", version=__version__, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
workspace = Workspace(INPUT_DIR, OUTPUT_DIR)
CODING_STATE_DIR = WORKSPACE_ROOT / 'coding_sessions'
TASK_STATE_DIR = WORKSPACE_ROOT / 'task_state'
SESSION_DB_PATH = WORKSPACE_ROOT / 'sessions.db'
PLUGIN_ROOT = WORKSPACE_ROOT / 'plugins'
TRUSTED_PROJECTS_FILE = WORKSPACE_ROOT / 'trusted_projects.json'
store = TaskStore(state_root=TASK_STATE_DIR)
session_store = SessionStore(SESSION_DB_PATH)
plugin_registry = PluginRegistry(PLUGIN_ROOT)
project_profiles = ProjectProfileRegistry(TRUSTED_PROJECTS_FILE)
PLAN_DB_PATH = WORKSPACE_ROOT / 'plans.db'
PLAN_SUBAGENT_STATE_DIR = WORKSPACE_ROOT / 'subagent_sessions'
PLAN_PROJECT_ROOT = None
plan_store = PlanStore(PLAN_DB_PATH)

# Desktop mode sets TASKBUDDY_INSTANCE_TOKEN before importing this module.
install_instance_guard(app, os.getenv('TASKBUDDY_INSTANCE_TOKEN') or None)


def _profile_allows_execution(directory: str) -> bool:
    """Third gate: the project must have an operator-registered TRUSTED_EXECUTION
    profile. Being on the directory allowlist is no longer sufficient by itself."""
    try:
        project_profiles.require_executable(directory)
        return True
    except Exception:
        return False


def _recovery_executor(record):
    # Reopened sessions never re-enable real execution automatically; the
    # human must start a fresh task to run containers again.
    return None


def recover_persisted_tasks():
    summary = store.recover(coding_state_root=CODING_STATE_DIR)
    app.state.recovery_summary = summary
    for record in store.all():
        store.persist(record)
    # Cross-store consistency is reported, never auto-repaired.
    app.state.session_consistency = session_store.find_orphans(
        lambda tid: store.get(tid) is not None)


@app.get('/api/recovery')
def recovery_status():
    base = dict(getattr(app.state, 'recovery_summary', {'loaded': [], 'recovery_required': []}))
    base['session_consistency'] = getattr(app.state, 'session_consistency', {'consistent': True, 'orphans': []})
    return base


# Multi-turn sessions
class SessionInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    title: str = Field(min_length=1, max_length=120)
    project_root: str | None = Field(default=None, max_length=500)
    mode: Literal['coding', 'office'] = 'coding'
    provider: str | None = Field(default=None, max_length=40)
    model: str | None = Field(default=None, max_length=120)
    role_models: dict[str, dict] = Field(default_factory=dict)


class VerificationInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    target_tests: list[str] = Field(min_length=1, max_length=8)
    regression_tests: list[str] = Field(min_length=1, max_length=8)


class SessionMessageInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    message: str = Field(min_length=1, max_length=2000)
    authorized_directory: str | None = Field(default=None, max_length=500)
    allow_model_code_context: Literal[True] | None = None
    verification: VerificationInput | None = None
    references: list[str] = Field(default_factory=list, max_length=5)
    mode: Literal['plan', 'build'] = 'build'


class SessionModelInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    provider: str | None = Field(default=None, max_length=40)
    model: str | None = Field(default=None, max_length=120)
    role_models: dict[str, dict] | None = None


class SessionUpdateInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    title: str | None = Field(default=None, min_length=1, max_length=120)
    project_root: str | None = Field(default=None, max_length=500)
    mode: Literal['coding', 'office'] | None = None


def _get_session_or_404(session_id: str):
    try:
        return session_store.get_session(session_id)
    except SessionStoreError as exc:
        raise HTTPException(status_code=404, detail='会话不存在') from exc


@app.post('/api/sessions', status_code=201)
def create_session(body: SessionInput):
    meta = {}
    if body.provider and body.model:
        from . import model_providers as mp
        info = mp.find_model(body.provider, body.model)
        if info is None:
            raise HTTPException(status_code=422,
                                detail={'code': 'MODEL_NOT_FOUND',
                                        'message': f'{body.provider}/{body.model}'})
        meta['model_identity'] = {'provider': body.provider, 'model': body.model,
                                  'protocol': info['protocol']}
        try:
            meta['role_models'] = mp.validate_role_models(body.role_models)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    return session_store.create_session(body.title, project_root=body.project_root,
                                        mode=body.mode, meta=meta).public()


@app.post('/api/sessions/{session_id}/model')
def set_session_model(session_id: str, body: SessionModelInput):
    """Set the model for FUTURE turns of a session. Running tasks are unaffected."""
    record = _get_session_or_404(session_id)
    from . import model_providers as mp
    meta = dict(record.meta or {})
    if body.provider is None and body.model is None:
        meta.pop('model_identity', None)
    else:
        info = mp.find_model(body.provider, body.model)
        if info is None:
            raise HTTPException(status_code=422,
                                detail={'code': 'MODEL_NOT_FOUND',
                                        'message': f'{body.provider}/{body.model}'})
        meta['model_identity'] = {'provider': body.provider, 'model': body.model,
                                  'protocol': info['protocol']}
    if body.role_models is not None:
        try:
            meta['role_models'] = mp.validate_role_models(body.role_models)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    session_store.set_session_meta(session_id, meta)
    return session_store.get_session(session_id).public()


@app.get('/api/sessions')
def list_sessions(summary: bool = False):
    if summary:
        return {'sessions': session_store.list_session_summaries()}
    return {'sessions': [s.public() for s in session_store.list_sessions()]}


@app.patch('/api/sessions/{session_id}')
def update_session(session_id: str, body: SessionUpdateInput):
    record = _get_session_or_404(session_id)
    if body.title is not None:
        try:
            session_store.rename_session(session_id, body.title)
        except SessionStoreError as exc:
            raise HTTPException(status_code=422, detail='会话标题不能为空') from exc
    if body.project_root is not None or body.mode is not None:
        project_root = record.project_root
        mode = body.mode or record.mode
        if body.project_root is not None:
            if body.project_root == '':
                project_root = None
            else:
                if not Path(body.project_root).is_absolute():
                    raise HTTPException(status_code=422, detail='Workspace 必须是绝对路径')
                project_root = body.project_root
        session_store.set_project_root(session_id, project_root, mode=mode)
    return session_store.get_session(session_id).public()


@app.delete('/api/sessions/{session_id}')
def delete_session(session_id: str):
    """Delete a session only when it has no unresolved work."""
    _get_session_or_404(session_id)
    blockers = []
    for turn in session_store.list_turns(session_id):
        if turn.status in {'queued', 'running'}:
            blockers.append({'turn_id': turn.turn_id, 'reason': turn.status})
            continue
        if turn.task_id:
            task = store.get(turn.task_id)
            if task is not None and task.status in {'queued', 'running', 'awaiting_approval',
                                                    'applying', 'RECOVERY_REQUIRED'}:
                blockers.append({'task_id': turn.task_id, 'reason': task.status})
    for plan in plan_store.list_plans(session_id):
        if plan['state'] in {'ACTIVE', 'PAUSED', 'BLOCKED', 'AWAITING_APPROVAL'}:
            blockers.append({'plan_id': plan['plan_id'], 'reason': plan['state']})
    if blockers:
        raise HTTPException(status_code=409,
                            detail={'code': 'SESSION_BUSY', 'blockers': blockers[:10],
                                    'message': '会话仍有运行中任务、待审批 Diff 或未结束计划，拒绝删除'})
    session_store.delete_session(session_id)
    return {'deleted': True, 'session_id': session_id}


@app.get('/api/sessions/{session_id}')
def get_session(session_id: str):
    record = _get_session_or_404(session_id)
    turns = [t.public() for t in session_store.list_turns(session_id)]
    messages = session_store.list_messages(session_id)
    tasks = []
    for turn in turns:
        if turn['task_id']:
            task = store.get(turn['task_id'])
            tasks.append({'turn_id': turn['turn_id'], 'task_id': turn['task_id'],
                          'status': task.status if task else 'MISSING',
                          'mode': task.mode if task else None,
                          'preview': (task.coding.public_preview() if task and task.coding else None)})
    plans = plan_store.list_plans(session_id)
    return {'session': record.public(), 'turns': turns, 'messages': messages,
            'tasks': tasks, 'plans': plans,
            'references': session_store.references_for(session_id)}


@app.post('/api/sessions/{session_id}/turns', status_code=202)
def send_session_message(session_id: str, body: SessionMessageInput, background: BackgroundTasks):
    record = _get_session_or_404(session_id)
    key, model, _ = llm_settings()
    if not (key and model):
        raise HTTPException(status_code=400, detail='请先配置现有模型服务')
    references = []
    for source in body.references:
        if source not in session_store.references_for(session_id):
            raise HTTPException(status_code=403, detail={'code': 'CROSS_SESSION_NOT_AUTHORIZED',
                                                         'message': f'会话 {source} 未被授权引用'})
        try:
            references.extend(session_store.search_referenced_history(session_id, source, body.message, limit=4))
        except SessionStoreError as exc:
            if str(exc) == 'EMPTY_KEYWORD':
                raise HTTPException(status_code=422, detail='引用检索词不能为空') from exc
            raise HTTPException(status_code=403, detail={'code': str(exc)}) from exc
    turn = session_store.create_turn(session_id, body.message)
    if record.mode == 'office':
        task = store.create(body.message)
        task.mode = 'office'
        session_store.update_turn(turn.turn_id, status='running', task_id=task.task_id)
        ident = (record.meta or {}).get('model_identity') or {}
        background.add_task(run_agent, task, workspace,
                            session_context={'store': session_store, 'session_id': session_id,
                                             'turn_id': turn.turn_id, 'references': references},
                            provider=ident.get('provider'), model=ident.get('model'),
                            protocol=ident.get('protocol'))
        return {'turn_id': turn.turn_id, 'task_id': task.task_id, 'session_id': session_id, 'status': 'queued'}
    if not body.authorized_directory or body.allow_model_code_context is not True:
        session_store.update_turn(turn.turn_id, status='failed', error='缺少目录授权')
        raise HTTPException(status_code=422, detail='编程会话需要授权目录并明确同意发送有限代码片段')
    if not Path(body.authorized_directory).is_absolute():
        session_store.update_turn(turn.turn_id, status='failed', error='目录必须是绝对路径')
        raise HTTPException(status_code=422, detail='授权目录必须是绝对路径')
    try:
        plan = (VerificationPlan(tuple(body.verification.target_tests), tuple(body.verification.regression_tests))
                if body.verification else None)
    except ValueError as exc:
        session_store.update_turn(turn.turn_id, status='failed', error=str(exc))
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        executor = None
        from .execution import real_execution_accepted
        from .real_executor import RealContainerExecutor, trusted_directory_allowed
        if (plan is not None and real_execution_accepted()
                and trusted_directory_allowed(body.authorized_directory)
                and _profile_allows_execution(body.authorized_directory)):
            executor = RealContainerExecutor()
        task = store.create(body.message)
        task.mode = 'coding'
        task.coding = CodingSession(Path(body.authorized_directory), CODING_STATE_DIR / task.task_id,
                                    test_plan=plan, executor=executor)
        # The Composer's Plan/Build choice is a server-enforced per-turn mode.
        task.coding.mode = body.mode
    except CodingError as exc:
        session_store.update_turn(turn.turn_id, status='failed', error=str(exc))
        raise HTTPException(status_code=422, detail=exc.result()) from exc
    except ValueError as exc:
        session_store.update_turn(turn.turn_id, status='failed', error=str(exc))
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except OSError as exc:
        session_store.update_turn(turn.turn_id, status='failed', error='无法建立隔离目录')
        raise HTTPException(status_code=422, detail='无法建立隔离目录或读取授权目录') from exc
    task.max_tool_calls = 32
    task.timeout_seconds = 300
    task.plugin_registry = plugin_registry
    task.add_event('authorization', '用户授权项目目录；本轮沿用会话授权，但不继承历史审批或执行结果',
                   details={'root': str(task.coding.root), 'session_id': session_id})
    session_store.update_turn(turn.turn_id, status='running', task_id=task.task_id)
    ident = (record.meta or {}).get('model_identity') or {}
    background.add_task(run_agent, task, workspace,
                        session_context={'store': session_store, 'session_id': session_id,
                                         'turn_id': turn.turn_id, 'references': references},
                        provider=ident.get('provider'), model=ident.get('model'),
                        protocol=ident.get('protocol'))
    return {'turn_id': turn.turn_id, 'task_id': task.task_id, 'session_id': session_id, 'status': 'queued'}


class ReferenceGrant(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    source_session: str = Field(pattern=r'^[0-9a-f]{32}$')
    approved: Literal[True]


@app.post('/api/sessions/{session_id}/references')
def grant_reference(session_id: str, body: ReferenceGrant):
    _get_session_or_404(session_id)
    _get_session_or_404(body.source_session)
    try:
        ref_id = session_store.grant_reference(body.source_session, session_id)
    except SessionStoreError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {'granted': True, 'ref_id': ref_id, 'source_session': body.source_session}


@app.delete('/api/sessions/{session_id}/references/{source_session}')
def revoke_reference(session_id: str, source_session: str):
    session_store.revoke_reference(session_id, source_session)
    return {'revoked': True}


@app.get('/api/sessions/{session_id}/references/{source_session}/search')
def search_reference(session_id: str, source_session: str, q: str = ''):
    try:
        hits = session_store.search_referenced_history(session_id, source_session, q)
    except SessionStoreError as exc:
        code = str(exc)
        raise HTTPException(status_code=403 if code == 'CROSS_SESSION_NOT_AUTHORIZED' else 422,
                            detail={'code': code}) from exc
    return {'hits': hits}


@app.delete('/api/tasks/{task_id}')
def delete_task(task_id: str):
    get_task_or_404(task_id)
    try:
        result = store.delete(task_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail='任务不存在') from exc
    if not result['deleted']:
        raise HTTPException(status_code=409,
                            detail={'message': '任务存在未解决事务或待审核修改，拒绝删除',
                                    'blockers': result['blockers']})
    return result


@app.middleware('http')
async def protect_coding_routes(request: Request, call_next):
    # No cross-origin authorization/approval of arbitrary local directories.
    protected = request.url.path.startswith('/api/coding/')
    if not protected and request.url.path.startswith('/api/tasks/'):
        task_id = request.url.path.split('/')[3]
        record = store.get(task_id)
        protected = record is not None and record.coding is not None
    if protected:
        from fastapi.responses import JSONResponse
        host = request.url.hostname
        origin = request.headers.get('origin')
        peer = request.client.host if request.client else ''
        if (host not in {'127.0.0.1', 'localhost', '::1', 'testserver'}
                or peer not in {'127.0.0.1', '::1', 'testclient'}
                or (origin and (urlsplit(origin).netloc != request.url.netloc or urlsplit(origin).scheme != request.url.scheme))
                or request.headers.get('sec-fetch-site') == 'cross-site'):
            return JSONResponse(status_code=403, content={'detail': '编程授权与审批仅允许本机同源请求'})
    return await call_next(request)


class CodingInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    goal: str = Field(min_length=8, max_length=600)
    authorized_directory: str = Field(min_length=3, max_length=500)
    allow_model_code_context: Literal[True]
    verification: VerificationInput | None = None

    @field_validator('allow_model_code_context', mode='before')
    @classmethod
    def require_boolean_authorization(cls, value):
        if value is not True:
            raise ValueError('必须明确授权发送有限代码片段')
        return value


class CodingApproval(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    review_id: str = Field(pattern=r'^[0-9a-f]{64}$')
    approved: Literal[True]
    allow_unverified_tests: bool = False

    @field_validator('approved', mode='before')
    @classmethod
    def require_boolean_approval(cls, value):
        if value is not True:
            raise ValueError('批准字段必须是布尔 true')
        return value


@app.post('/api/coding/tasks', status_code=202)
def create_coding_task(body: CodingInput, background: BackgroundTasks):
    key, model, _ = llm_settings()
    if not (key and model):
        raise HTTPException(status_code=400, detail='请先配置现有模型服务')
    if not Path(body.authorized_directory).is_absolute() or len(body.goal.strip()) < 8:
        raise HTTPException(status_code=422, detail='需要明确的绝对项目目录与有效目标')
    try:
        plan = VerificationPlan(tuple(body.verification.target_tests), tuple(body.verification.regression_tests)) if body.verification else None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        # Allocate session only after TaskStore capacity has been checked.
        executor = None
        from .execution import real_execution_accepted
        from .real_executor import RealContainerExecutor, trusted_directory_allowed
        if (plan is not None and real_execution_accepted()
                and trusted_directory_allowed(body.authorized_directory)
                and _profile_allows_execution(body.authorized_directory)):
            # REAL container execution needs ALL THREE gates: operator token,
            # directory allowlist, and a reviewed TRUSTED_EXECUTION profile.
            executor = RealContainerExecutor()
        task = store.create(body.goal.strip())
        task.mode = 'coding'
        task.coding = CodingSession(Path(body.authorized_directory), CODING_STATE_DIR / task.task_id,
                                    test_plan=plan, executor=executor)
    except CodingError as exc:
        if 'task' in locals():
            task.set_status('failed', str(exc))
        raise HTTPException(status_code=422, detail=exc.result()) from exc
    except ValueError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except OSError as exc:
        if 'task' in locals():
            task.set_status('failed', '无法建立隔离目录')
        raise HTTPException(status_code=422, detail='无法建立隔离目录或读取授权目录') from exc
    task.max_tool_calls = 32
    task.timeout_seconds = 300
    task.plugin_registry = plugin_registry
    task.add_event('authorization', '用户授权项目目录与向现有模型发送有限代码片段；GitHub 外发需逐次人工批准',
                   details={'root': str(task.coding.root)})
    background.add_task(run_agent, task, workspace)
    return {'task_id': task.task_id, 'status': task.status}


@app.post('/api/coding/tasks/{task_id}/approve')
def approve_coding_task(task_id: str, body: CodingApproval):
    task = get_task_or_404(task_id)
    with task.lock:
        if task.coding is None or task.status != 'awaiting_approval':
            raise HTTPException(status_code=409, detail='没有待批准的编程变更')
        try:
            result = task.coding.approve_and_apply(body.review_id, approved=body.approved,
                                                  allow_unverified_tests=body.allow_unverified_tests)
        except CodingError as exc:
            task.add_event('write', str(exc), ok=False, details=exc.result())
            if task.coding.status in {'recovery_required', 'rolled_back'}:
                task.set_status('failed', str(exc))
            raise HTTPException(status_code=409, detail=exc.result()) from exc
        task.set_status('completed')
        task.add_event('write', '已按人工批准的 Diff 写回并核验所有文件哈希', details=result)
        return result


@app.get('/api/coding/execution-status')
def execution_status():
    from .execution import real_execution_accepted, TRUSTED_TEST_IMAGE_ID
    accepted = real_execution_accepted()
    return {'real_code_execution': 'TRUSTED-SYNTHETIC-ACCEPTED' if accepted else 'BLOCKED',
            'reason': (None if accepted else
                       '真实容器执行仅对受信任合成项目开放；需 TASKBUDDY_REAL_EXECUTION 验收令牌与 trusted_projects.json 授权目录'),
            'trusted_image_id': TRUSTED_TEST_IMAGE_ID if accepted else None,
            'host_fallback': False, 'max_batches': 3, 'max_repairs': 2}


@app.get('/api/coding/verification-config')
def verification_config(directory: str):
    """Auditable, read-only view of WHICH verification config applies.

    Everything here is server-owned. A model cannot supply a command, image,
    mount, limit or network flag; this endpoint only reports the resolved config
    (and why it is blocked when it is).
    """
    from .execution import real_execution_accepted, TRUSTED_TEST_IMAGE_ID
    from .real_executor import trusted_directory_allowed
    from .project_profiles import VerificationProfileError, describe_status
    root = Path(directory)
    if not root.is_absolute():
        raise HTTPException(status_code=422, detail='需要绝对项目目录')
    gates = {'operator_token': real_execution_accepted(),
             'directory_allowlisted': trusted_directory_allowed(directory)}
    status = describe_status(project_profiles, directory)
    profile = project_profiles.profile_for(directory)
    try:
        resolved = project_profiles.require_executable(directory)
        profile_ok, reason = True, None
        gates['verification_profile'] = profile_ok
    except VerificationProfileError as exc:
        resolved, profile_ok, reason = None, False, exc.code
        gates['verification_profile'] = False
    return {'directory': directory, 'gates': gates,
            'profile_allowed': profile_ok, 'blocked_reason': reason,
            'trust': {'trust_level': status.get('trust_level'),
                      'executable': bool(profile_ok and all(gates.values()))},
            'resolved': resolved.public() if resolved else None,
            'image': TRUSTED_TEST_IMAGE_ID,
            'fixed_command': list(__import__('app.execution', fromlist=['RUNNER_ARGV']).RUNNER_ARGV),
            'model_can_override': False,
            'note': '执行参数完全由服务端与操作员配置决定；模型只能选择已登记配置，不能修改命令、镜像、挂载或资源上限'}


@app.post('/api/coding/tasks/{task_id}/cancel', status_code=202)
def cancel_coding_execution(task_id: str):
    task = get_task_or_404(task_id)
    if task.coding is None or task.status not in {'queued', 'running'}:
        raise HTTPException(status_code=409, detail='没有运行中的编程任务')
    task.coding.cancel_tests()
    task.request_cancel()
    return {'cancellation_requested':True, 'cleanup_confirmed':False,
            'note':'收到取消请求；终止与清理结果另行记录，未确认前不宣称已清理'}


@app.post('/api/tasks/{task_id}/cancel', status_code=202)
def cancel_task(task_id: str):
    """Cooperative stop for a running task. Never approves or writes anything."""
    task = get_task_or_404(task_id)
    if task.status not in {'queued', 'running'}:
        raise HTTPException(status_code=409, detail='没有运行中的任务')
    if task.coding is not None:
        task.coding.cancel_tests()
    requested = task.request_cancel()
    return {'cancellation_requested': requested, 'cleanup_confirmed': False,
            'note': '已请求在下一个安全边界停止；未自动批准或写回任何文件'}


# GitHub Solution Discovery: human-approved, read-only outbound
class GitHubSearchProposal(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    repository: str = Field(min_length=3, max_length=140, pattern=r'^[A-Za-z0-9][A-Za-z0-9-]{0,37}/[A-Za-z0-9_.-]{1,100}$')
    query: str = Field(min_length=1, max_length=240)
    dependency_version: str = Field(min_length=1, max_length=40)
    approved: Literal[True]


# Single-use approvals bound to one task's exact outbound fields + nonce.
_github_authorizations: dict[str, dict] = {}


@app.post('/api/coding/tasks/{task_id}/github/search', status_code=200)
def github_search(task_id: str, body: GitHubSearchProposal):
    from .github_solution import GitHubSearchError, build_authorization, HttpGitHubProvider
    task = get_task_or_404(task_id)
    if task.coding is None:
        raise HTTPException(status_code=409, detail='该任务不是本地编程任务')
    try:
        authorization = build_authorization(body.repository, body.query, body.dependency_version)
    except GitHubSearchError as exc:
        raise HTTPException(status_code=422, detail={'code': exc.code, 'message': str(exc)}) from exc
    # Idempotent single-use: the same exact fields may not be replayed from the
    # same nonce; a new human approval creates a new authorization.
    if authorization.nonce in _github_authorizations:
        raise HTTPException(status_code=409, detail='该外发检索授权已被使用，请重新确认')
    _github_authorizations[authorization.nonce] = {'task_id': task_id, 'used': False}
    task.add_event('github_authorization',
                   '人类已批准精确外发字段（repository/query/version），执行只读检索',
                   details={'repository': body.repository, 'query': body.query,
                            'dependency_version': body.dependency_version})
    try:
        evidence = HttpGitHubProvider().search(authorization)
    except GitHubSearchError as exc:
        # Network/rate-limit failures must not block the local coding task.
        task.add_event('github_search', f'GitHub 检索未完成：{exc.code}', ok=False,
                       details={'code': exc.code, 'retryable': exc.retryable})
        return {'ok': False, 'error': {'code': exc.code, 'message': str(exc), 'retryable': exc.retryable},
                'task_continues': True}
    finally:
        _github_authorizations[authorization.nonce]['used'] = True
    public = evidence.public()
    task.add_event('github_search', f'GitHub 调查完成：{evidence.verdict}', ok=True,
                   details={'verdict': evidence.verdict, 'sources': len(evidence.sources)})
    return {'ok': True, 'evidence': public}


class TaskInput(BaseModel):
    goal: str = Field(min_length=8, max_length=600)


def get_task_or_404(task_id: str):
    record = store.get(task_id)
    if record is None:
        raise HTTPException(status_code=404, detail="任务不存在或服务已经重启")
    return record


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/legacy", include_in_schema=False)
def legacy_index():
    return FileResponse(STATIC_DIR / "legacy.html")


@app.get("/api/health")
def health():
    key, model, _ = llm_settings()
    from . import model_providers as mp
    return {"status": "ok", "model_configured": bool(key and model), "model": model or None,
            "providers": mp.key_status(), "intended_for_localhost": True}


# Multi-model providers
@app.get('/api/models/providers')
def list_model_providers():
    """Providers and whether each has a key. NEVER returns a key value."""
    from . import model_providers as mp
    return {'providers': [cfg.public() for cfg in mp.PROVIDERS.values()],
            'implemented_protocols': list(mp.IMPLEMENTED_PROTOCOLS),
            'cache': {name: mp.cache_age(name) for name in mp.PROVIDERS}}


@app.get('/api/models')
def list_models(provider: str, refresh: bool = False):
    from . import model_providers as mp
    if provider not in mp.PROVIDERS:
        raise HTTPException(status_code=422, detail={'code': 'UNKNOWN_PROVIDER',
                                                     'provider': provider})
    directory = mp.discover(provider, refresh=refresh)
    directory.pop('_', None)
    return directory


class ModelTestInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    provider: str = Field(min_length=1, max_length=40)
    model: str | None = Field(default=None, max_length=120)


@app.post('/api/models/test')
def test_model_connection(body: ModelTestInput):
    from . import model_providers as mp
    result = mp.connection_test(body.provider, body.model)
    # The result never contains a key; only status/kind/metadata.
    return result


@app.get("/api/files")
def list_files():
    return {"files": workspace.list_files()}


# Workspace file browsing (read-only)
@app.get('/api/workspace/tree')
def workspace_tree(directory: str, path: str = ''):
    from .project_files import ProjectFileError, list_tree
    try:
        return list_tree(directory, path)
    except ProjectFileError as exc:
        raise HTTPException(status_code=403 if exc.code in
                            {'UNSAFE_PATH', 'SENSITIVE_PATH', 'UNAUTHORIZED_ROOT'}
                            else 422, detail=exc.result()['error']) from exc


@app.get('/api/workspace/file')
def workspace_file(directory: str, path: str):
    from .project_files import ProjectFileError, read_text_file
    try:
        return read_text_file(directory, path)
    except ProjectFileError as exc:
        raise HTTPException(status_code=403 if exc.code in
                            {'UNSAFE_PATH', 'SENSITIVE_PATH', 'UNAUTHORIZED_ROOT'}
                            else 422, detail=exc.result()['error']) from exc


# Provider credentials
class CredentialInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    label: str = Field(default='', max_length=60)
    provider: Literal['deepseek', 'opencode_go'] = 'deepseek'
    key: str = Field(min_length=1, max_length=400)
    model: str = Field(default='', max_length=120)
    base_url: str = Field(default='', max_length=300)


class CredentialPatch(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    label: str | None = Field(default=None, max_length=60)
    provider: Literal['deepseek', 'opencode_go'] | None = None
    model: str | None = Field(default=None, max_length=120)
    base_url: str | None = Field(default=None, max_length=300)
    # Omitting `key` keeps the stored key; sending it replaces it.
    key: str | None = Field(default=None, min_length=1, max_length=400)


def _credential_store():
    from .credentials import CredentialStore
    from .settings import DATA_ROOT
    return CredentialStore(DATA_ROOT)


def _credential_http_error(exc) -> HTTPException:
    status = 404 if exc.code == 'PROFILE_NOT_FOUND' else 422
    return HTTPException(status_code=status, detail=exc.result())


@app.get('/api/credentials')
def list_credentials():
    """Profiles and the effective (provider -> configured) state. Never keys."""
    return _credential_store().list_profiles()


@app.post('/api/credentials', status_code=201)
def create_credential(body: CredentialInput):
    from .credentials import CredentialError
    try:
        return _credential_store().create(label=body.label, provider=body.provider,
                                          key=body.key, model=body.model,
                                          base_url=body.base_url)
    except CredentialError as exc:
        raise _credential_http_error(exc) from exc


@app.patch('/api/credentials/{profile_id}')
def update_credential(profile_id: str, body: CredentialPatch):
    from .credentials import CredentialError
    try:
        return _credential_store().update(
            profile_id, label=body.label, provider=body.provider, model=body.model,
            base_url=body.base_url, key=body.key)
    except CredentialError as exc:
        raise _credential_http_error(exc) from exc


@app.delete('/api/credentials/{profile_id}')
def delete_credential(profile_id: str):
    from .credentials import CredentialError
    try:
        return _credential_store().delete(profile_id)
    except CredentialError as exc:
        raise _credential_http_error(exc) from exc


@app.post('/api/credentials/{profile_id}/activate')
def activate_credential(profile_id: str):
    """Apply a profile to .env and the running process. Explicit user action."""
    from .credentials import CredentialError
    try:
        return _credential_store().activate(profile_id)
    except CredentialError as exc:
        raise _credential_http_error(exc) from exc


@app.post('/api/credentials/none/deactivate')
def deactivate_credential():
    """Clear provider keys. The literal 'none' segment cannot collide with a
    profile id (32 lowercase hex), so routing stays unambiguous."""
    return _credential_store().deactivate()


@app.post('/api/credentials/{profile_id}/test')
def test_credential(profile_id: str):
    from .credentials import CredentialError
    try:
        return _credential_store().test_profile(profile_id)
    except CredentialError as exc:
        raise _credential_http_error(exc) from exc


# Multi-agent plans
class PlanDraftInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    goal: str = Field(min_length=8, max_length=2000)
    session_id: str | None = Field(default=None, max_length=64)
    authorized_directory: str = Field(min_length=3, max_length=500)
    steps: list[dict] = Field(default_factory=list, max_length=24)
    max_concurrent: int = Field(default=2, ge=1, le=3)
    mode: Literal['plan', 'build'] = 'plan'


class PlanRunInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    parallel: bool = True


class PlanReplanInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    reason: str = Field(min_length=3, max_length=300)
    expected_revision: int = Field(ge=1)
    add_steps: list[dict] = Field(default_factory=list, max_length=12)


class AutoPlanInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    goal: str = Field(min_length=8, max_length=2000)
    authorized_directory: str = Field(min_length=3, max_length=500)
    session_id: str | None = Field(default=None, max_length=64)
    max_concurrent: int = Field(default=2, ge=1, le=3)
    max_steps: int = Field(default=8, ge=1, le=12)
    mode: Literal['plan', 'build'] = 'plan'


class IntegrateInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    target_tests: list[str] = Field(default_factory=list, max_length=8)
    regression_tests: list[str] = Field(default_factory=list, max_length=8)
    run_tests: bool = False


class IntegrationApproval(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    review_id: str = Field(pattern=r'^[0-9a-f]{64}$')
    approved: bool
    allow_unverified_tests: bool = False


def _session_model_identity(session_id: str | None) -> dict:
    """Plan model identity inherited from a session (empty when none/legacy)."""
    if not session_id:
        return {}
    try:
        record = session_store.get_session(session_id)
    except Exception:
        return {}
    meta = record.meta or {}
    identity = dict(meta.get('model_identity') or {})
    if meta.get('role_models'):
        identity['role_models'] = meta['role_models']
    return identity


def _plan_limits(project_root: str, max_concurrent: int, session_id: str | None) -> dict:
    limits = {'max_concurrent': max_concurrent, 'project_root': str(Path(project_root))}
    inherited = _session_model_identity(session_id)
    if inherited.get('provider') and inherited.get('model'):
        limits['model_identity'] = {'provider': inherited['provider'],
                                    'model': inherited['model'],
                                    'protocol': inherited.get('protocol')}
    if inherited.get('role_models'):
        limits['role_models'] = inherited['role_models']
    return limits


def _plan_service(project_root: Path | None = None, model_identity: dict | None = None,
                  role_models: dict | None = None):
    from .orchestration import AgentOrchestrationService
    from . import agent as agent_mod
    from . import model_providers as mp

    identity = model_identity or {}
    overrides = role_models or {}
    default_model = identity.get('model') or llm_settings()[1]

    def _target_for(run_id: str) -> dict:
        # Planner runs have no AgentRun row yet; they always use the plan default.
        if run_id.startswith('planner-'):
            return {'provider': identity.get('provider'),
                    'model': identity.get('model'), 'protocol': identity.get('protocol')}
        try:
            run = plan_store.get_run(run_id)
        except Exception:
            return {'provider': identity.get('provider'),
                    'model': identity.get('model'), 'protocol': identity.get('protocol')}
        target = mp.resolve_role_target({'model_identity': identity,
                                         'role_models': overrides}, run.get('role'))
        return {'provider': target['provider'], 'model': target['model'],
                'protocol': target['protocol']}

    def factory(run_id: str):
        target = _target_for(run_id)
        return agent_mod.new_llm_client(
            run_id, provider=target.get('provider'), model=target.get('model') or None,
            protocol=target.get('protocol'))

    return AgentOrchestrationService(
        plan_store=plan_store,
        client_factory=factory,
        model=default_model,
        project_root=project_root or PLAN_PROJECT_ROOT,
        coding_state_root=PLAN_SUBAGENT_STATE_DIR,
        max_concurrent=2)


def _service_for_plan(plan_id: str):
    """Resolve the project root and model identity recorded at creation."""
    plan = plan_store.get_plan(plan_id)
    limits = plan.get('limits') or {}
    root = limits.get('project_root')
    identity = limits.get('model_identity') or {}
    role_models = limits.get('role_models') or {}
    return _plan_service(Path(root) if root else None, model_identity=identity,
                         role_models=role_models)


@app.post('/api/plans', status_code=201)
def create_plan(body: PlanDraftInput):
    if not Path(body.authorized_directory).is_absolute():
        raise HTTPException(status_code=422, detail='授权目录必须是绝对路径')
    service = _plan_service(Path(body.authorized_directory))
    try:
        view = service.create_draft_plan(body.goal, session_id=body.session_id,
                                         steps=body.steps,
                                         limits=_plan_limits(body.authorized_directory,
                                                             body.max_concurrent,
                                                             body.session_id),
                                         mode=body.mode)
    except PlanError as exc:
        raise HTTPException(status_code=422, detail=exc.result()['error']) from exc
    return view


@app.get('/api/plans')
def list_plans(session_id: str | None = None):
    return {'plans': plan_store.list_plans(session_id)}


@app.get('/api/plans/{plan_id}')
def get_plan_view(plan_id: str):
    try:
        return plan_store.plan_view(plan_id)
    except PlanError as exc:
        raise HTTPException(status_code=404, detail=exc.result()['error']) from exc


@app.post('/api/plans/{plan_id}/approve')
def approve_plan(plan_id: str):
    service = _service_for_plan(plan_id)
    try:
        return service.approve_plan(plan_id, actor='operator')
    except PlanError as exc:
        raise HTTPException(status_code=409, detail=exc.result()['error']) from exc


@app.post('/api/plans/{plan_id}/run')
def run_plan(plan_id: str, body: PlanRunInput, background: BackgroundTasks):
    service = _service_for_plan(plan_id)
    try:
        plan = plan_store.get_plan(plan_id)
    except PlanError as exc:
        raise HTTPException(status_code=404, detail=exc.result()['error']) from exc
    if plan['state'] not in ('ACTIVE', 'BLOCKED'):
        raise HTTPException(status_code=409, detail=f'计划状态 {plan["state"]} 不能执行')
    background.add_task(_run_plan_background, service, plan_id, body.parallel)
    return {'started': True, 'plan_id': plan_id, 'parallel': body.parallel}


def _run_plan_background(service, plan_id: str, parallel: bool):
    try:
        service.execute_plan(plan_id, parallel=parallel)
        # After execution, assemble any successful patches into one reviewable
        # Diff. This never writes to the original project.
        try:
            service.integrate(plan_id)
        except PlanError:
            pass
    except Exception as exc:  # keep the failure visible in plan state, never silent
        try:
            plan_store.set_plan_state(plan_id, 'BLOCKED', error=f'{type(exc).__name__}: {exc}'[:300])
        except Exception:
            pass


@app.post('/api/plans/{plan_id}/pause')
def pause_plan(plan_id: str):
    try:
        return _service_for_plan(plan_id).pause(plan_id, actor='operator')
    except PlanError as exc:
        raise HTTPException(status_code=409, detail=exc.result()['error']) from exc


@app.post('/api/plans/{plan_id}/resume')
def resume_plan(plan_id: str):
    try:
        return _service_for_plan(plan_id).resume(plan_id, actor='operator')
    except PlanError as exc:
        raise HTTPException(status_code=409, detail=exc.result()['error']) from exc


@app.post('/api/plans/{plan_id}/cancel')
def cancel_plan(plan_id: str):
    try:
        return _service_for_plan(plan_id).cancel(plan_id, actor='operator')
    except PlanError as exc:
        raise HTTPException(status_code=409, detail=exc.result()['error']) from exc


@app.post('/api/plans/{plan_id}/replan')
def replan(plan_id: str, body: PlanReplanInput):
    try:
        return _service_for_plan(plan_id).replan(plan_id, reason=body.reason,
                                      add_steps=body.add_steps,
                                      expected_revision=body.expected_revision,
                                      actor='operator')
    except PlanError as exc:
        raise HTTPException(status_code=409, detail=exc.result()['error']) from exc


@app.post('/api/plans/{plan_id}/mode/{mode}')
def set_plan_mode(plan_id: str, mode: str):
    if mode not in ('plan', 'build'):
        raise HTTPException(status_code=422, detail='mode 只能是 plan 或 build')
    try:
        plan_store.get_plan(plan_id)
    except PlanError as exc:
        raise HTTPException(status_code=404, detail=exc.result()['error']) from exc
    plan_store.set_plan_mode(plan_id, mode)
    return plan_store.get_plan(plan_id)


@app.post('/api/plans/recover')
def recover_plans():
    """Explicit human-triggered recovery; never auto-resumes execution."""
    recovered = []
    for plan in plan_store.list_plans():
        if plan['state'] in ('ACTIVE', 'PAUSED', 'BLOCKED'):
            recovered.append({'plan_id': plan['plan_id'],
                              **_service_for_plan(plan['plan_id']).recover(plan['plan_id'], actor='operator')['recovery']})
    return {'recovered': recovered}


@app.post('/api/plans/auto', status_code=201)
def auto_plan(body: AutoPlanInput):
    """Draft a plan for user approval."""
    if not Path(body.authorized_directory).is_absolute():
        raise HTTPException(status_code=422, detail='授权目录必须是绝对路径')
    key, model, _ = llm_settings()
    if not (key and model):
        raise HTTPException(status_code=400, detail='请先配置现有模型服务')
    service = _plan_service(Path(body.authorized_directory))
    try:
        view = service.plan_from_goal(body.goal, session_id=body.session_id,
                                      max_steps=body.max_steps,
                                      limits=_plan_limits(body.authorized_directory,
                                                          body.max_concurrent,
                                                          body.session_id),
                                      mode=body.mode)
    except PlanError as exc:
        raise HTTPException(status_code=422, detail=exc.result()['error']) from exc
    return view


@app.post('/api/plans/{plan_id}/integrate')
def integrate_plan(plan_id: str, body: IntegrateInput):
    """Assemble candidate patches into ONE reviewable Diff (never auto-writes)."""
    service = _service_for_plan(plan_id)
    try:
        return service.integrate(plan_id, target_tests=body.target_tests or None,
                                 regression_tests=body.regression_tests or None,
                                 run_tests=body.run_tests)
    except PlanError as exc:
        raise HTTPException(status_code=409, detail=exc.result()['error']) from exc


@app.post('/api/plans/{plan_id}/integration/approve')
def approve_integration(plan_id: str, body: IntegrationApproval):
    service = _service_for_plan(plan_id)
    try:
        return service.approve_integration(plan_id, review_id=body.review_id,
                                           approved=body.approved,
                                           allow_unverified_tests=body.allow_unverified_tests,
                                           actor='operator')
    except PlanError as exc:
        raise HTTPException(status_code=409, detail=exc.result()['error']) from exc
    except CodingError as exc:
        raise HTTPException(status_code=409, detail=exc.result()) from exc


@app.get('/api/plans/{plan_id}/review')
def get_plan_integration_review(plan_id: str):
    """Display the pending integrated Diff; never writes back."""
    try:
        plan = plan_store.get_plan(plan_id)
    except PlanError as exc:
        raise HTTPException(status_code=404, detail=exc.result()['error']) from exc
    delivery = plan.get('delivery') or {}
    state_dir = delivery.get('integration_state')
    root = (plan.get('limits') or {}).get('project_root')
    if not state_dir or not root or plan.get('delivery_stage') not in {'AWAITING_APPROVAL', 'TESTS_PASSED'}:
        raise HTTPException(status_code=404, detail='该计划没有待审核的整合 Diff')
    from .coding import CodingSession
    try:
        session = CodingSession.reopen(Path(root), Path(state_dir))
    except (CodingError, OSError) as exc:
        raise HTTPException(status_code=409, detail=f'整合工作副本不可用：{type(exc).__name__}') from exc
    if session.review is None:
        raise HTTPException(status_code=404, detail='该计划没有待审核的整合 Diff')
    review = session.public_preview()
    review['review_id'] = delivery.get('review_id') or review.get('review_id')
    review['delivery_stage'] = plan.get('delivery_stage')
    review['applied_to_original'] = False
    return review


# Plugins
class PluginReviewInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    manifest: str = Field(min_length=2, max_length=65536)
    source: str = Field(default='local', max_length=200)


class PluginInstallInput(PluginReviewInput):
    pass


class PluginEnableInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    approved_permissions: list[str] = Field(default_factory=list, max_length=10)


class MarketSourceInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    url: str = Field(min_length=8, max_length=500)


def _plugin_error(exc: PluginError) -> HTTPException:
    return HTTPException(status_code=422, detail=exc.result()['error'])


@app.get('/api/plugins')
def list_plugins():
    return {'installed': plugin_registry.list_installed(),
            'trusted_available': sorted(TRUSTED_PLUGINS),
            'tool_specs': plugin_registry.enabled_tools()}


@app.post('/api/plugins/review')
def review_plugin(body: PluginReviewInput):
    try:
        return plugin_registry.review_manifest(body.manifest, source=body.source)
    except PluginError as exc:
        raise _plugin_error(exc) from exc


@app.post('/api/plugins/install')
def install_plugin(body: PluginInstallInput):
    try:
        return plugin_registry.install(body.manifest, source=body.source)
    except PluginError as exc:
        raise _plugin_error(exc) from exc


@app.post('/api/plugins/{plugin_id}/enable')
def enable_plugin(plugin_id: str, body: PluginEnableInput):
    try:
        return plugin_registry.enable(plugin_id, approved_permissions=body.approved_permissions)
    except PluginError as exc:
        raise _plugin_error(exc) from exc


@app.post('/api/plugins/{plugin_id}/disable')
def disable_plugin(plugin_id: str):
    try:
        return plugin_registry.disable(plugin_id)
    except PluginError as exc:
        raise _plugin_error(exc) from exc


@app.delete('/api/plugins/{plugin_id}')
def remove_plugin(plugin_id: str):
    try:
        return plugin_registry.remove(plugin_id)
    except PluginError as exc:
        raise _plugin_error(exc) from exc


@app.get('/api/plugins/{plugin_id}/trusted-manifest')
def trusted_manifest(plugin_id: str):
    manifest = TRUSTED_PLUGINS.get(plugin_id)
    if manifest is None:
        raise HTTPException(status_code=404, detail='没有该可信内置插件')
    return {'manifest': manifest}


@app.get('/api/plugins/market/sources')
def market_sources():
    return {'sources': plugin_registry.list_market_sources()}


@app.post('/api/plugins/market/sources')
def add_market_source(body: MarketSourceInput):
    try:
        return plugin_registry.add_market_source(body.url)
    except PluginError as exc:
        raise _plugin_error(exc) from exc


@app.delete('/api/plugins/market/sources')
def remove_market_source(body: MarketSourceInput):
    return plugin_registry.remove_market_source(body.url)


@app.get('/api/plugins/market/browse')
def browse_market(url: str, q: str = ''):
    """Read-only view of a user-configured source with honest compatibility."""
    if url not in {s['url'] for s in plugin_registry.list_market_sources()}:
        raise HTTPException(status_code=403, detail='该市场源未被用户添加')
    try:
        index = fetch_market_index(url)
    except PluginError as exc:
        raise _plugin_error(exc) from exc
    entries = index.get('plugins') or index.get('entries') or []
    if not isinstance(entries, list):
        raise HTTPException(status_code=422, detail='市场索引结构无法识别')
    out = []
    for entry in entries[:200]:
        classified = classify_market_entry(entry if isinstance(entry, dict) else {})
        name = str((entry or {}).get('id') or (entry or {}).get('name') or '') if isinstance(entry, dict) else ''
        if q and q.lower() not in (name + ' ' + str((entry or {}).get('description', ''))).lower():
            continue
        out.append({'name': name, **(entry if isinstance(entry, dict) else {}),
                    'compatibility': classified})
    return {'source': url, 'count': len(out), 'entries': out,
            'note': '市场条目是第三方元数据，不代表已安装或可运行'}


@app.post("/api/tasks", status_code=202)
def create_task(body: TaskInput, background: BackgroundTasks):
    key, model, _ = llm_settings()
    if not (key and model):
        raise HTTPException(status_code=400, detail="请先在 .env 中配置 LLM_API_KEY 和 LLM_MODEL")
    if len(body.goal.strip()) < 8:
        raise HTTPException(status_code=422, detail="任务描述不能全部为空白")
    try:
        task = store.create(body.goal.strip())
    except ValueError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    background.add_task(run_agent, task, workspace)
    return {"task_id": task.task_id, "status": task.status}


@app.get('/api/project/intel')
def project_intel(directory: str):
    """Read-only repo map + git status for an authorized project."""
    from .project_profiles import describe_status
    from .repo_map import RepositoryIndex, git_status
    from .real_executor import trusted_directory_allowed
    root = Path(directory)
    if not root.is_absolute() or not root.is_dir():
        raise HTTPException(status_code=422, detail='需要已存在的绝对项目目录')
    if not trusted_directory_allowed(directory):
        # Non-allowlisted projects may still be read via an existing session only.
        raise HTTPException(status_code=403, detail='该目录未获授权读取')
    try:
        index = RepositoryIndex(root).build()
        overview = index.overview(max_files=40)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f'仓库索引失败：{type(exc).__name__}') from exc
    return {'overview': overview, 'git': git_status(root),
            'trust': describe_status(project_profiles, directory)}


@app.get("/api/tasks/{task_id}")
def get_task(task_id: str):
    return get_task_or_404(task_id).public()


@app.post("/api/tasks/{task_id}/approve")
def approve_task(task_id: str):
    task = get_task_or_404(task_id)
    with task.lock:
        if task.coding is not None:
            raise HTTPException(status_code=409, detail='编程变更必须携带 review_id 通过专用审批接口')
        if task.status != "awaiting_approval" or task.prepared is None:
            raise HTTPException(status_code=409, detail="任务没有待批准的报告，不能写入文件")
        try:
            paths = workspace.save(task.task_id, task.prepared)
        except WorkspaceError as exc:
            task.add_event("write", f"保存失败：{exc}", ok=False)
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except OSError as exc:
            task.add_event("write", f"保存失败：{type(exc).__name__}；未发布正式成果，可重试", ok=False)
            raise HTTPException(status_code=500, detail="保存失败，未发布正式成果；请检查磁盘权限或空间后重试") from exc
        task.status = "completed"
        task.add_event("write", "用户批准后已写入 " + "、".join(paths))
    return {"status": "completed", "files": list(paths)}


@app.post("/api/tasks/{task_id}/reject")
def reject_task(task_id: str):
    task = get_task_or_404(task_id)
    with task.lock:
        if task.status != "awaiting_approval":
            raise HTTPException(status_code=409, detail="仅能拒绝等待审批的草稿")
        task.status = "rejected"
        if task.coding is not None:
            task.coding.reject()
        task.prepared = None
        task.add_event("review", "用户拒绝草稿，未写入任何文件")
    return {"status": "rejected"}


@app.get("/api/tasks/{task_id}/files/{filename}")
def get_file(task_id: str, filename: str):
    task = get_task_or_404(task_id)
    if filename not in {"report.md", "summary.csv"}:
        raise HTTPException(status_code=404, detail="不支持下载此文件")
    with task.lock:
        if task.status != "completed":
            raise HTTPException(status_code=403, detail="文件尚未通过用户审批")
        if task.prepared is None or filename not in task.prepared.artifacts():
            raise HTTPException(status_code=404, detail="当前任务没有此成果")
    try:
        output = workspace.output_file(task.task_id, filename)
    except (WorkspaceError, OSError) as exc:
        raise HTTPException(status_code=404, detail="输出文件不存在或不在授权目录") from exc
    return FileResponse(output, filename=filename, media_type="text/markdown" if filename == "report.md" else "text/csv")
