from __future__ import annotations

import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.coding import CodingSession, CodingError, digest
from app.coding_schema import CODING_TOOLS
from app.execution import (DisabledExecutor, ExecutionPolicy, ExecutionRequest, ExecutionSupervisor,
                           PollFrame, RUNNER_ARGV, classify_group, planned_docker_argv)
from app.verification import VerificationPlan
from tests.execution_support import MockExecutor, MockHandle, FakeClock, finished, group

FIXTURE = Path(__file__).parent / 'execution_fixtures' / 'bug_project'
PLAN = VerificationPlan(('checks/target_case.py',), ('checks/regression_case.py',))


def make_session(tmp_path, frames=None, **executor_options):
    root = tmp_path / 'project'
    root.mkdir()
    for source in FIXTURE.rglob('*.py'):
        dest = root / source.relative_to(FIXTURE)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(source.read_bytes())
    executor = MockExecutor([MockHandle([f]) for f in frames], **executor_options) if frames is not None else DisabledExecutor()
    clock = FakeClock()
    supervisor = ExecutionSupervisor(ExecutionPolicy(wall_seconds=0.05), clock=clock.clock, sleep=clock.sleep)
    session = CodingSession(root, tmp_path / 'state', test_plan=PLAN, executor=executor, supervisor=supervisor)
    return session, executor


def request(tmp_path, **kwargs):
    return ExecutionRequest('a'*32, 'baseline', str(tmp_path / 'task-copy'), str(tmp_path / 'suite'),
                            'b'*64, 'c'*64, PLAN.target_tests, PLAN.regression_tests, **kwargs)


def edit(session, path, before, after):
    read = session.dispatch('read_file', {'path':path})
    assert read['ok'], read
    return session.dispatch('edit_file', {'path':path, 'expected_sha256':read['sha256'],
                                         'old_string':before, 'new_string':after})


def run(session, phase='baseline'):
    return session.dispatch('run_tests', {'phase':phase})


def test_default_executor_never_calls_open_or_any_fallback(tmp_path):
    class Spy(DisabledExecutor):
        def open(self, *args):
            raise AssertionError('must not reach a transport')
    result = ExecutionSupervisor().run(request(tmp_path), Spy(), Event()).public()
    assert result['status'] == 'BLOCKED' and result['evidence'] == 'NONE'
    assert not result['executed'] and result['actual_command'] is None


def test_real_label_or_config_cannot_enable_runtime(tmp_path):
    executor = MockExecutor()
    executor.evidence = 'REAL'
    result = ExecutionSupervisor().run(request(tmp_path), executor, Event()).public()
    assert result['status'] == 'BLOCKED' and not executor.requests


@pytest.mark.parametrize('args', [{'phase':'baseline', 'command':'pytest; whoami'}, {'phase':'candidate', 'timeout':999},
                                 {'phase':'baseline', 'image':'evil'}, {'phase':'baseline', 'cwd':'C:/'},
                                 {'phase':'baseline', 'executor':'mock'}, {'phase':'shell'}, {}])
def test_tool_schema_has_no_command_or_policy_override(tmp_path, args):
    session, _ = make_session(tmp_path)
    result = session.dispatch('run_tests', args)
    assert result['error']['code'] == 'INVALID_ARGUMENTS'
    assert session.verification.batches == 0


def test_command_contract_and_unattested_controls_rejected(tmp_path):
    executor = MockExecutor()
    result = ExecutionSupervisor().run(request(tmp_path, argv=('powershell', '-Command', 'anything')), executor, Event())
    assert result.outcome == 'BLOCKED' and not executor.requests
    executor.controls = frozenset()
    assert ExecutionSupervisor().run(request(tmp_path), executor, Event()).outcome == 'BLOCKED'


def test_mock_pass_cannot_become_real_pass(tmp_path):
    handle = MockHandle([finished()])
    result = ExecutionSupervisor().run(request(tmp_path), MockExecutor([handle]), Event()).public()
    assert result['status'] == 'SIMULATED_PASS' and not result['real_execution_verified']
    assert result['actual_command'] is None and result['simulated_command'] == list(RUNNER_ARGV)
    assert not result['executed'] and handle.cleaned


def test_timeout_terminates_and_cleans(tmp_path):
    handle = MockHandle([])
    clock = FakeClock()
    result = ExecutionSupervisor(ExecutionPolicy(wall_seconds=0.03), clock=clock.clock, sleep=clock.sleep).run(
        request(tmp_path), MockExecutor([handle]), Event())
    assert result.outcome == 'TIMEOUT' and handle.terminated and handle.cleaned and result.cleanup_verified
    assert result.duration_seconds >= 0.03


def test_cancel_running_and_prestart(tmp_path):
    cancel = Event()
    handle = MockHandle([], on_poll=cancel.set)
    executor = MockExecutor([handle])
    result = ExecutionSupervisor().run(request(tmp_path), executor, cancel)
    assert result.outcome == 'CANCELLED' and handle.terminated and handle.cleaned
    unopened = MockExecutor()
    result = ExecutionSupervisor().run(request(tmp_path), unopened, cancel)
    assert result.outcome == 'CANCELLED' and not unopened.requests


def test_execution_failure_terminates_and_cleans(tmp_path):
    handle = MockHandle([], poll_error=True)
    result = ExecutionSupervisor().run(request(tmp_path), MockExecutor([handle]), Event())
    assert result.outcome == 'EXECUTION_ERROR' and result.exception == 'OSError'
    assert handle.terminated and handle.cleaned


def test_prepare_failure_cleans_orphans(tmp_path):
    executor = MockExecutor(open_error=True)
    result = ExecutionSupervisor().run(request(tmp_path), executor, Event())
    assert result.outcome == 'EXECUTION_ERROR' and executor.orphan_cleanups == ['a'*32]


@pytest.mark.parametrize('cleanup_options', [{'cleanup_ok':False}, {'cleanup_error':True}])
def test_cleanup_failure_never_reports_pass(tmp_path, cleanup_options):
    handle = MockHandle([finished()], **cleanup_options)
    result = ExecutionSupervisor().run(request(tmp_path), MockExecutor([handle]), Event())
    assert result.outcome == 'CLEANUP_ERROR' and result.cleanup_verified is False


def test_shared_output_cap_kills_and_bounds_both_streams(tmp_path):
    handle = MockHandle([PollFrame(stdout=b'a'*12, stderr=b'b'*12)])
    result = ExecutionSupervisor(ExecutionPolicy(max_output_bytes=20)).run(request(tmp_path), MockExecutor([handle]), Event())
    assert result.outcome == 'OUTPUT_LIMIT' and result.truncated and handle.terminated and handle.cleaned
    assert len(result.stdout.encode()) + len(result.stderr.encode()) == 20


@pytest.mark.parametrize('summary,expected', [(group(), 'PASS'), (group(failed=1, passed=0), 'FAIL'),
    (group(passed=0), 'INSUFFICIENT'), (group(skipped=1), 'INSUFFICIENT'),
    (group(errors=1, exit_code=2), 'ENVIRONMENT_ERROR'), ({'exit_code':0}, 'ENVIRONMENT_ERROR'),
    (group(failed=1, exit_code=0), 'ENVIRONMENT_ERROR'), (group(exit_code=True), 'ENVIRONMENT_ERROR')])
def test_outcomes_require_actual_counts_and_distinguish_environment(summary, expected):
    assert classify_group(summary) == expected


def test_disabled_run_blocks_edits_and_no_pass(tmp_path):
    session, _ = make_session(tmp_path)
    result = run(session)
    assert result['status'] == 'BLOCKED' and result['error']['code'] == 'EXECUTION_BLOCKED'
    assert not session.verification.baseline_ready and not result['verification_sufficient']
    assert edit(session, 'pricing.py', '+ discount', '- discount')['error']['code'] == 'BASELINE_REQUIRED'
    assert run(session)['cached'] and session.verification.batches == 1


def test_fixed_tests_and_helpers_cannot_be_edited(tmp_path):
    session, _ = make_session(tmp_path, [finished(target_fail=True)])
    assert run(session)['status'] == 'SIMULATED_FAIL'
    assert edit(session, 'checks/target_case.py', '== expected', '== 0')['error']['code'] == 'FIXED_TESTS_PROTECTED'
    result = session.dispatch('write_file', {'path':'checks/helper.py', 'expected_sha256':None, 'content':'pass'})
    assert result['error']['code'] == 'FIXED_TESTS_PROTECTED'


def test_cross_file_mock_flow_and_unverified_approval(tmp_path):
    session, executor = make_session(tmp_path, [finished(target_fail=True), finished()])
    originals = {p:s.original for p,s in session.snapshots.items()}
    assert run(session)['groups']['target']['outcome'] == 'FAIL'
    assert edit(session, 'pricing.py', '+ discount', '- discount')['ok']
    assert edit(session, 'presenter.py', 'Subtotal:', 'Total:')['ok']
    result = run(session, 'candidate')
    assert result['status'] == 'SIMULATED_PASS' and result['repairs_started'] == 1
    assert result['groups']['regression']['outcome'] == 'PASS'
    assert all((session.root / p).read_bytes() == raw for p,raw in originals.items())
    req = executor.requests[-1][0]
    assert Path(req.workspace).is_relative_to(session.state_dir) and not Path(req.workspace).is_relative_to(session.root)
    assert (Path(req.suite_directory) / 'checks/target_case.py').read_bytes() == originals['checks/target_case.py']
    review = session.prepare_review()
    assert len(review['files']) == 2 and review['verification']['status'] == 'SIMULATED_PASS'
    with pytest.raises(CodingError) as exc:
        session.approve_and_apply(review['review_id'], approved=True)
    assert exc.value.code == 'TESTS_UNVERIFIED'
    # Synthetic test actor explicitly approves unverified content; never a real test PASS.
    session.approve_and_apply(review['review_id'], approved=True, allow_unverified_tests=True)
    assert all(digest((session.root / f['path']).read_bytes()) == f['new_sha256'] for f in review['files'])
    assert session.public_preview()['verification']['real_tests_passed'] is False


def test_failed_first_patch_then_correction_has_two_repairs_and_three_batches(tmp_path):
    session, executor = make_session(tmp_path, [finished(target_fail=True), finished(target_fail=True), finished()])
    run(session)
    assert edit(session, 'pricing.py', '+ discount', '- discount / 2')['ok']
    assert run(session, 'candidate')['outcome'] == 'FAIL'
    assert edit(session, 'pricing.py', '- discount / 2', '- discount')['ok']
    assert edit(session, 'presenter.py', 'Subtotal:', 'Total:')['ok']
    final = run(session, 'candidate')
    assert final['status'] == 'SIMULATED_PASS' and final['batches_used'] == 3 and final['repairs_started'] == 2
    assert len(executor.requests) == 3


def test_third_repair_and_repeated_calls_cannot_reset_budget(tmp_path):
    session, executor = make_session(tmp_path, [finished(target_fail=True)]*3)
    run(session)
    for old,new in [('+ discount','- discount / 2'), ('- discount / 2','- discount / 3')]:
        assert edit(session, 'pricing.py', old, new)['ok']
        result = run(session, 'candidate')
        assert not result['cached']
        assert run(session, 'candidate')['cached']
        assert run(session, 'baseline')['cached']
    result = edit(session, 'pricing.py', '/ 3', '/ 4')
    assert result['error']['code'] in {'VERIFICATION_STOPPED','REPAIR_LIMIT'}
    assert session.verification.batches == 3 and len(executor.requests) == 3


def test_environment_error_cannot_start_repair_or_retry(tmp_path):
    frame = PollFrame(finished=True, exit_code=2, stderr=b'MOCK ModuleNotFoundError', report={
        'target':group(errors=1, exit_code=2), 'regression':group()})
    session, executor = make_session(tmp_path, [frame])
    result = run(session)
    assert result['outcome'] == 'ENVIRONMENT_ERROR' and result['error']['retryable'] is False
    assert not session.verification.baseline_ready and len(executor.requests) == 1


def test_cleanup_failure_quarantines_and_blocks_publication(tmp_path):
    session, _ = make_session(tmp_path, [finished(target_fail=True)])
    run(session)
    assert edit(session, 'pricing.py', '+ discount', '- discount')['ok']
    session.verification.executor = MockExecutor([MockHandle([finished()], cleanup_ok=False)])
    assert run(session, 'candidate')['outcome'] == 'CLEANUP_ERROR'
    review = session.prepare_review()
    with pytest.raises(CodingError) as exc:
        session.approve_and_apply(review['review_id'], approved=True, allow_unverified_tests=True)
    assert exc.value.code == 'EXECUTION_CLEANUP_REQUIRED'


def test_original_ide_change_rejects_testing_old_basis(tmp_path):
    session, executor = make_session(tmp_path, [finished(target_fail=True)])
    (session.root / 'pricing.py').write_bytes(b'# IDE')
    result = run(session)
    assert result['error']['code'] == 'TEST_VERSION_CONFLICT' and not executor.requests


def test_candidate_cannot_be_tested_before_baseline(tmp_path):
    session, executor = make_session(tmp_path, [finished()])
    assert run(session, 'candidate')['error']['code'] == 'BASELINE_REQUIRED' and not executor.requests


def test_docker_plan_has_safety_flags_no_mounts_and_is_never_executed():
    argv = planned_docker_argv('a'*32, 'sha256:' + 'b'*64, ExecutionPolicy())
    for flag in ('--pull=never','--network=none','--read-only','--cap-drop=ALL','--security-opt=no-new-privileges:true','--pids-limit'):
        assert flag in argv
    assert not any(x in argv for x in ('--privileged','--volume','-v','--mount','--pid=host','--network=host'))
    assert '65532:65532' in argv and argv[-len(RUNNER_ARGV[1:]):] == list(RUNNER_ARGV[1:])
    with pytest.raises(ValueError):
        planned_docker_argv('a'*32, 'python:latest', ExecutionPolicy())


@pytest.mark.parametrize('kwargs', [{'network':'host'}, {'user':'0:0'}, {'read_only_root':False},
                                  {'pids_limit':0}, {'wall_seconds':600}, {'max_output_bytes':1000000}])
def test_policy_cannot_be_weakened(kwargs):
    with pytest.raises(ValueError):
        ExecutionPolicy(**kwargs)


def test_status_and_cancel_api_do_not_claim_cleanup(tmp_path, monkeypatch):
    import app.main as api
    from app.state import TaskStore
    session, _ = make_session(tmp_path)
    monkeypatch.setattr(api, 'store', TaskStore())
    task = api.store.create('受控测试执行取消验收')
    task.coding, task.status = session, 'running'
    client = TestClient(api.app)
    assert client.get('/api/coding/execution-status').json()['real_code_execution'] == 'BLOCKED'
    response = client.post(f'/api/coding/tasks/{task.task_id}/cancel')
    assert response.status_code == 202 and response.json()['cleanup_confirmed'] is False
    assert session.verification.cancel.is_set()


def test_no_plan_preserves_existing_editing_but_reports_unverified(tmp_path):
    session, _ = make_session(tmp_path)
    # Fresh legacy coding session has no fixed verification plan.
    legacy = CodingSession(session.root, tmp_path / 'legacy-state')
    assert run(legacy)['status'] == 'BLOCKED'
    assert edit(legacy, 'pricing.py', '+ discount', '- discount')['ok']
    assert legacy.prepare_review()['verification']['status'] == 'UNVERIFIED'


class FeedbackModelDouble:
    """Scripted model substitute. Assertions prove feedback delivery, not LLM competence."""
    def __init__(self, steps):
        self.steps = iter(steps)
        self.requests = []
        self.chat = SimpleNamespace(completions=self)

    def create(self, **payload):
        self.requests.append(payload)
        feedback = [json.loads(m['content']) for m in payload['messages'] if m['role'] == 'tool']
        calls = next(self.steps)(feedback)
        tool_calls = [SimpleNamespace(id=f'mock-call-{len(self.requests)}-{i}',
            function=SimpleNamespace(name=name, arguments=json.dumps(args))) for i,(name,args) in enumerate(calls)]
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=None, tool_calls=tool_calls))])


def feedback_steps():
    def see_baseline(feedback):
        assert feedback[-1]['status'] == 'SIMULATED_FAIL' and 'MOCK baseline assertion failure' in feedback[-1]['stdout']
        return [('grep_code', {'query':'total_after_discount'})]
    def discover(feedback):
        path = next(m['path'] for m in feedback[-1]['matches'] if m['text'].startswith('def '))
        return [('read_file', {'path':path})]
    def first_patch(feedback):
        read = feedback[-1]
        return [('edit_file', {'path':read['path'], 'expected_sha256':read['sha256'],
                 'old_string':'+ discount', 'new_string':'- discount / 2'}), ('run_tests', {'phase':'candidate'})]
    def see_failed_patch(feedback):
        assert feedback[-1]['status'] == 'SIMULATED_FAIL' and 'MOCK first patch assertion failure' in feedback[-1]['stdout']
        return [('read_file', {'path':next(f['path'] for f in feedback if 'content' in f)}),
                ('grep_code', {'query':'Subtotal:'})]
    def read_other(feedback):
        return [('read_file', {'path':feedback[-1]['matches'][0]['path']})]
    def fix_both(feedback):
        pricing = next(f for f in reversed(feedback) if 'content' in f and 'discount / 2' in f['content'])
        view = feedback[-1]
        return [('edit_file', {'path':pricing['path'], 'expected_sha256':pricing['sha256'],
                  'old_string':'- discount / 2', 'new_string':'- discount'}),
                ('edit_file', {'path':view['path'], 'expected_sha256':view['sha256'],
                  'old_string':'Subtotal:', 'new_string':'Total:'}), ('run_tests', {'phase':'candidate'})]
    def see_mock_pass(feedback):
        assert feedback[-1]['status'] == 'SIMULATED_PASS' and not feedback[-1]['executed']
        return [('preview_diff', {})]
    return [lambda _: [('run_tests', {'phase':'baseline'})], see_baseline, discover, first_patch,
            see_failed_patch, read_other, fix_both, see_mock_pass]


def test_existing_agent_receives_mock_failure_and_repairs_twice(tmp_path):
    from app.agent import run_agent
    from app.state import TaskStore
    from app.workspace import Workspace
    session, executor = make_session(tmp_path, [finished(True, stdout=b'MOCK baseline assertion failure'),
        finished(True, stdout=b'MOCK first patch assertion failure'), finished(stdout=b'MOCK two suites passed')])
    client = FeedbackModelDouble(feedback_steps())
    task = TaskStore().create('先验证原始失败，再找计算函数及标签，最多修复两轮，展示 Diff')
    task.coding, task.max_tool_calls = session, 32
    run_agent(task, Workspace(tmp_path / 'in', tmp_path / 'out'), client=client, model='offline-model-double')
    assert task.status == 'awaiting_approval', task.error
    assert len(executor.requests) == 3 and session.verification.repairs_started == 2
    assert len(session.review['files']) == 2
    assert session.review['verification']['status'] == 'SIMULATED_PASS'
    assert b'+ discount' in (session.root / 'pricing.py').read_bytes()


@pytest.mark.parametrize('frame,expected', [(None,'blocked'), (finished(),'blocked')])
def test_agent_stops_without_extra_model_cost_on_environment_or_nonreproduction(tmp_path, frame, expected):
    from app.agent import run_agent
    from app.state import TaskStore
    from app.workspace import Workspace
    session, _ = make_session(tmp_path, [frame] if frame else None)
    client = FeedbackModelDouble([lambda _: [('run_tests', {'phase':'baseline'})]])
    task = TaskStore().create('执行原始项目测试，不允许未复现就开始改动')
    task.coding, task.max_tool_calls = session, 32
    run_agent(task, Workspace(tmp_path / 'in', tmp_path / 'out'), client=client, model='offline-double')
    assert task.status == expected and len(client.requests) == 1


def test_overall_report_cannot_lie_about_group_exit_codes(tmp_path):
    frame = finished(target_fail=True)
    frame.exit_code = 0
    result = ExecutionSupervisor().run(request(tmp_path), MockExecutor([MockHandle([frame])]), Event())
    assert result.outcome == 'ENVIRONMENT_ERROR'


def test_stdout_json_escape_budget_preserves_failure_feedback(tmp_path):
    session, _ = make_session(tmp_path, [finished(target_fail=True, stdout=b'\x01'*10000)])
    result = run(session)
    assert result['outcome'] == 'FAIL' and result['model_output_truncated']
    assert len(json.dumps(result, ensure_ascii=False)) <= 24000
    disk = json.loads(next((session.state_dir / 'test_runs').glob('*/result.json')).read_text(encoding='utf-8'))
    assert len(disk['stdout']) == 10000


@pytest.mark.parametrize('paths', [('checks/a.py','checks/a.py'), ('../a.py','checks/b.py'),
                                 ('checks/a.py::test_x','checks/b.py'), ('checks/-x.py','/tmp/b.py')])
def test_test_plan_cannot_escape_or_change_into_cli_flags(paths):
    with pytest.raises(ValueError):
        VerificationPlan((paths[0],), (paths[1],))


def test_github_structures_keep_closed_and_merged_independent():
    from app.github_solution import IssueEvidence, SolutionEvidence, PullRequestEvidence, VersionApplicability
    solution = SolutionEvidence(repository='a/b',
                                issues=[IssueEvidence('a/b', 1, 'https://github.com/a/b/issues/1', 'crash on load', state='closed')],
                                pull_requests=[PullRequestEvidence('a/b', 2, 'https://github.com/a/b/pull/2', 'fix crash', merged=True)],
                                applicable_versions=[VersionApplicability('example','1.0')])
    assert solution.fix_released is None and solution.local_version_contains_fix is None and not solution.locally_verified
    assert solution.pull_requests[0].release_contains_fix is None


def test_reread_cannot_silently_rebase_fixed_original_project(tmp_path):
    session, executor = make_session(tmp_path, [finished(target_fail=True)])
    (session.root / 'pricing.py').write_bytes(b'def total_after_discount(prices, discount):\n    return 1\n')
    assert session.dispatch('read_file', {'path':'pricing.py'})['ok']
    result = run(session)
    assert result['error']['code'] == 'TEST_VERSION_CONFLICT' and not executor.requests


def test_plan_no_tests_pass_or_skips_do_not_enable_edits(tmp_path):
    frame = finished()
    frame.report['target'] = group(passed=0, skipped=1)
    session, _ = make_session(tmp_path, [frame])
    assert run(session)['outcome'] == 'INSUFFICIENT'
    assert not session.verification.baseline_ready


def test_api_does_not_allow_executor_injection_or_unverified_boolean_coercion(tmp_path, monkeypatch):
    import app.main as api
    from app.state import TaskStore
    session, _ = make_session(tmp_path)
    monkeypatch.setattr(api, 'store', TaskStore())
    monkeypatch.setattr(api, 'llm_settings', lambda: ('fake-key','fake-model',''))
    client = TestClient(api.app)
    data = {'goal':'固定目标与回归测试', 'authorized_directory':str(session.root), 'allow_model_code_context':True,
            'verification':{'target_tests':['checks/target_case.py'], 'regression_tests':['checks/regression_case.py']}}
    assert client.post('/api/coding/tasks', json={**data,'executor':'mock'}).status_code == 422
    assert client.post('/api/coding/tasks', json={**data,'verification':{**data['verification'],'command':'anything'}}).status_code == 422
    assert client.post('/api/coding/tasks', json={**data,'verification':{'target_tests':['../x.py'],'regression_tests':['checks/a.py']}}).status_code == 422
    task = api.store.create('审批不能接受隐式授权')
    task.coding = session
    task.status = 'awaiting_approval'
    assert client.post(f'/api/coding/tasks/{task.task_id}/approve', json={
        'review_id':'a'*64, 'approved':True, 'allow_unverified_tests':1}).status_code == 422
