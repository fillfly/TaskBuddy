from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.coding import CodingSession, CodingError, digest, MAX_FILE_BYTES
from app.coding_schema import CODING_TOOLS
from app.agent import run_agent
from app.state import TaskStore
from app.workspace import Workspace


@pytest.fixture
def coding(tmp_path):
    root = tmp_path / 'synthetic'
    root.mkdir()
    (root / 'logic.py').write_bytes(b'def calculate(x):\n    return x - 1\n')
    (root / 'adapter.py').write_bytes(b'from logic import calculate\n\ndef display(x):\n    return str(calculate(x))\n')
    return CodingSession(root, tmp_path / 'state')


def call(coding, name, **args):
    return coding.dispatch(name, args)


def stage(coding, path='logic.py', old='x - 1', new='x + 1'):
    read = call(coding, 'read_file', path=path)
    assert read['ok'], read
    result = call(coding, 'edit_file', path=path, expected_sha256=read['sha256'], old_string=old, new_string=new)
    assert result['ok'], result
    return read


def error(result, code):
    assert result['ok'] is False, result
    assert result['error']['code'] == code, result
    assert isinstance(result['error']['retryable'], bool)
    assert result['error']['next_action']


def test_cross_file_exact_review_and_approval(coding):
    original = {p.name: p.read_bytes() for p in coding.root.iterdir()}
    stage(coding)
    stage(coding, 'adapter.py', 'str(calculate(x))', 'f"Value: {calculate(x)}"')
    review = coding.prepare_review()
    assert len(review['files']) == 2 and not review['approved'] and not review['conflict']
    assert '--- a/adapter.py' in review['diff'] and '--- a/logic.py' in review['diff']
    assert '-    return x - 1' in review['diff'] and '+    return x + 1' in review['diff']
    assert all((coding.root / p).read_bytes() == raw for p, raw in original.items())
    with pytest.raises(CodingError, match='人工批准'):
        coding.approve_and_apply(review['review_id'])
    result = coding.approve_and_apply(review['review_id'], approved=True)
    assert result['status'] == 'completed'
    assert coding.public_preview()['approved'] and not coding.public_preview()['conflict']
    for file in review['files']:
        assert digest((coding.root / file['path']).read_bytes()) == file['new_sha256']
    journal = json.loads(next(coding.state_dir.glob('transaction-*/journal.json')).read_text(encoding='utf-8'))
    assert journal['status'] == 'completed'


@pytest.mark.parametrize('path', ['../escape.py', '/etc/passwd', 'C:/Windows/a.py', 'a\\b.py',
                                  'a/../../b', 'a//b', 'a/./b', 'file.py:stream', 'NUL.py',
                                  'COM1', 'bad. /x', 'bad\n.py', '.git/config', '.env',
                                  '.env.local', '.ssh/config', 'id_rsa', 'credentials.json',
                                  'secrets.yaml', 'server.pem', 'node_modules/a.js'])
def test_unsafe_paths(coding, path):
    result = call(coding, 'write_file', path=path, expected_sha256=None, content='x')
    assert not result['ok'] and result['error']['code'] in {'UNSAFE_PATH', 'SENSITIVE_PATH'}
    assert len(coding.snapshots) == 0


@pytest.mark.parametrize('name,args', [
    ('read_file', {'path':'logic.py', 'start_line':True}),
    ('read_file', {'path':'logic.py', 'max_lines':'20'}),
    ('read_file', {'path':'logic.py', 'unknown':1}),
    ('read_file', {'path':123}),
    ('read_file', {'path':'logic.py', 'max_lines':301}),
    ('edit_file', {'path':'logic.py', 'old_string':'x', 'new_string':'y', 'expected_sha256':'bad'}),
    ('write_file', {'path':'logic.py', 'content':'missing hash'}),
    ('preview_diff', {'approved':True}),
    ('grep_code', {'query':'', 'limit':0}),
])
def test_strict_schemas(coding, name, args):
    error(coding.dispatch(name, args), 'INVALID_ARGUMENTS')


def test_failure_feedback_and_reread(coding):
    error(call(coding, 'read_file', path='missing.py'), 'FILE_NOT_FOUND')
    error(call(coding, 'write_file', path='logic.py', expected_sha256=None, content='x'), 'READ_REQUIRED')
    read = call(coding, 'read_file', path='logic.py')
    error(call(coding, 'edit_file', path='logic.py', expected_sha256=read['sha256'], old_string='xxx', new_string='y'), 'MATCH_NOT_FOUND')
    (coding.root / 'logic.py').write_bytes(b'def calculate(x):\n    return x - 2\n')
    error(call(coding, 'edit_file', path='logic.py', expected_sha256=read['sha256'], old_string='x - 1', new_string='x + 1'), 'VERSION_CONFLICT')
    stage(coding, old='x - 2')
    assert b'x - 2' in (coding.root / 'logic.py').read_bytes()


@pytest.mark.parametrize('text,old', [('repeat repeat', 'repeat'), ('aaa', 'aa')])
def test_ambiguity_including_overlap(coding, text, old):
    (coding.root / 'amb.txt').write_text(text, encoding='utf-8')
    read = call(coding, 'read_file', path='amb.txt')
    error(call(coding, 'edit_file', path='amb.txt', expected_sha256=read['sha256'], old_string=old, new_string='new'), 'AMBIGUOUS_MATCH')
    assert (coding.root / 'amb.txt').read_text() == text


def test_each_edit_requires_new_read(coding):
    old = stage(coding)
    error(call(coding, 'edit_file', path='logic.py', expected_sha256=old['sha256'], old_string='x + 1', new_string='x + 2'), 'READ_REQUIRED')
    read = call(coding, 'read_file', path='logic.py')
    error(call(coding, 'edit_file', path='logic.py', expected_sha256=old['sha256'], old_string='x + 1', new_string='x + 2'), 'STALE_HASH')
    assert read['sha256'] != old['sha256']


def test_ide_edit_after_review_rejected(coding):
    stage(coding)
    review = coding.prepare_review()
    ide = b'# changed in IDE\n'
    (coding.root / 'logic.py').write_bytes(ide)
    assert coding.public_preview()['conflict']
    with pytest.raises(CodingError) as exc:
        coding.approve_and_apply(review['review_id'], approved=True)
    assert exc.value.code == 'VERSION_CONFLICT'
    assert (coding.root / 'logic.py').read_bytes() == ide
    error(call(coding, 'read_file', path='logic.py'), 'REBASE_REQUIRED')
    assert not list(coding.state_dir.glob('transaction-*'))


def test_stale_review_and_reject(coding):
    stage(coding)
    old = coding.prepare_review()
    stage(coding, old='x + 1', new='x + 2')
    with pytest.raises(CodingError) as exc:
        coding.approve_and_apply(old['review_id'], approved=True)
    assert exc.value.code == 'STALE_REVIEW'
    coding.prepare_review()
    coding.reject()
    error(call(coding, 'write_file', path='new.txt', expected_sha256=None, content='x'), 'SESSION_CLOSED')
    assert b'x - 1' in (coding.root / 'logic.py').read_bytes()


def test_two_file_failure_rolls_back(coding, monkeypatch):
    original = {p.name:p.read_bytes() for p in coding.root.iterdir()}
    stage(coding)
    stage(coding, 'adapter.py', 'str(calculate(x))', 'repr(calculate(x))')
    review = coding.prepare_review()
    publish = coding._publish_one
    calls = []
    def fail_second(path, raw, expected):
        calls.append(path)
        if len(calls) == 2:
            raise OSError('injected disk failure')
        return publish(path, raw, expected)
    monkeypatch.setattr(coding, '_publish_one', fail_second)
    with pytest.raises(CodingError) as exc:
        coding.approve_and_apply(review['review_id'], approved=True)
    assert exc.value.code == 'APPLY_ROLLED_BACK'
    assert all((coding.root / p).read_bytes() == raw for p, raw in original.items())
    journal = json.loads(next(coding.state_dir.glob('transaction-*/journal.json')).read_text(encoding='utf-8'))
    assert journal['status'] == 'rolled_back' and len(journal['restored']) == 1
    assert len(list(coding.state_dir.glob('transaction-*/*.backup'))) == 2


def test_recovery_does_not_overwrite_new_ide_change(coding, monkeypatch):
    stage(coding)
    stage(coding, 'adapter.py', 'str(calculate(x))', 'repr(calculate(x))')
    review = coding.prepare_review()
    publish = coding._publish_one
    def conflict(path, raw, expected):
        if path == 'logic.py':
            (coding.root / 'adapter.py').write_bytes(b'# IDE during recovery\n')
            raise OSError('injected')
        publish(path, raw, expected)
    monkeypatch.setattr(coding, '_publish_one', conflict)
    with pytest.raises(CodingError) as exc:
        coding.approve_and_apply(review['review_id'], approved=True)
    assert exc.value.code == 'RECOVERY_REQUIRED'
    assert (coding.root / 'adapter.py').read_bytes() == b'# IDE during recovery\n'
    assert coding.status == 'recovery_required'


def test_validation_does_not_execute_target(coding):
    marker = coding.root / 'executed.txt'
    raw = f'from pathlib import Path\nPath({str(marker)!r}).write_text("oops")\n'
    assert call(coding, 'write_file', path='new.py', expected_sha256=None, content=raw)['ok']
    review = coding.prepare_review()
    coding.approve_and_apply(review['review_id'], approved=True)
    assert not marker.exists()


def test_invalid_python_is_not_published(coding):
    read = call(coding, 'read_file', path='logic.py')
    assert call(coding, 'write_file', path='logic.py', expected_sha256=read['sha256'], content='def broken(')['ok']
    review = coding.prepare_review()
    with pytest.raises(CodingError) as exc:
        coding.approve_and_apply(review['review_id'], approved=True)
    assert exc.value.code == 'VALIDATION_FAILED' and not coding.approved
    assert b'def calculate' in (coding.root / 'logic.py').read_bytes()


def test_create_race_and_new_file_overlay(coding):
    assert call(coding, 'write_file', path='new.txt', expected_sha256=None, content='needle')['ok']
    assert 'new.txt' in call(coding, 'glob_files', pattern='*.txt')['files']
    assert call(coding, 'grep_code', query='needle')['matches'][0]['path'] == 'new.txt'
    assert call(coding, 'read_file', path='new.txt')['content'] == 'needle'
    review = coding.prepare_review()
    (coding.root / 'new.txt').write_bytes(b'IDE')
    with pytest.raises(CodingError) as exc:
        coding.approve_and_apply(review['review_id'], approved=True)
    assert exc.value.code == 'VERSION_CONFLICT'


def test_size_scan_output_and_binary_limits(coding, monkeypatch):
    (coding.root / 'huge.txt').write_bytes(b'x' * (MAX_FILE_BYTES + 1))
    (coding.root / 'binary.dat').write_bytes(b'\x00data')
    error(call(coding, 'read_file', path='huge.txt'), 'FILE_TOO_LARGE')
    error(call(coding, 'read_file', path='binary.dat'), 'BINARY_FILE')
    (coding.root / 'long.txt').write_text('a' * 20000, encoding='utf-8')
    read = call(coding, 'read_file', path='long.txt')
    assert read['truncated'] and len(read['content']) == 16000
    monkeypatch.setattr('app.coding.MAX_SCAN_ENTRIES', 2)
    assert call(coding, 'glob_files')['truncated']


def test_budget_and_tampered_copy(coding, monkeypatch):
    monkeypatch.setattr('app.coding.MAX_LOADED_FILES', 1)
    assert call(coding, 'read_file', path='logic.py')['ok']
    error(call(coding, 'read_file', path='adapter.py'), 'WORKSPACE_LIMIT')
    (coding.work_dir / 'logic.py').write_bytes(b'# tamper')
    error(call(coding, 'read_file', path='logic.py'), 'WORK_COPY_CHANGED')


def test_links_reparse_and_hardlinks(coding, monkeypatch):
    from app import workspace as workspace_module
    original = workspace_module._has_link
    monkeypatch.setattr(workspace_module, '_has_link', lambda p: p.name == 'adapter.py' or original(p))
    error(call(coding, 'read_file', path='adapter.py'), 'UNSAFE_PATH')
    assert 'adapter.py' not in call(coding, 'glob_files')['files']


def test_actual_symlink_escape(coding, tmp_path):
    outside = tmp_path / 'outside.txt'
    outside.write_bytes(b'private')
    try:
        (coding.root / 'link.txt').symlink_to(outside)
    except OSError:
        pytest.skip('Windows account cannot create symbolic links')
    error(call(coding, 'read_file', path='link.txt'), 'UNSAFE_PATH')


def test_no_approval_or_shell_tool_and_github_requires_outbound_approval(coding):
    names = {t['function']['name'] for t in CODING_TOOLS}
    expected = {'glob_files', 'grep_code', 'repo_map', 'find_symbol', 'find_references',
                'read_file', 'edit_file', 'write_file', 'preview_diff', 'run_tests',
                'github_solution_search', 'get_plan', 'delegate_subtask'}
    assert names == expected
    # No tool may be a shell, approval, or write-back escape hatch.
    assert not any(n in names for n in ('shell', 'exec', 'bash', 'approve_and_apply', 'commit', 'git'))
    # Subagents are scheduled by the server, never launched from a tool argument.
    assert 'delegate_subtask' in names and 'approve' not in names
    error(call(coding, 'approve_and_apply', approved=True), 'UNKNOWN_TOOL')
    # The tool never transmits by itself: a human must approve the exact fields.
    error(call(coding, 'github_solution_search', repository='x/y', query='public bug term', dependency_version='1.2.3'), 'OUTBOUND_APPROVAL_REQUIRED')


def test_copy_directory_overlap_rejected(coding):
    with pytest.raises(CodingError) as exc:
        CodingSession(coding.root, coding.root / 'state')
    assert exc.value.code == 'OVERLAPPING_STATE'


class FeedbackClient:
    """Deterministic test double driven by actual tool feedback, not an LLM."""
    def __init__(self):
        self.chat = SimpleNamespace(completions=self)
        self.requests = []

    def create(self, **kwargs):
        self.requests.append(kwargs)
        messages = kwargs['messages']
        results = [json.loads(m['content']) for m in messages if m['role'] == 'tool']
        if not results:
            calls = [('grep_code', {'query':'def calculate'})]
        elif 'matches' in results[-1]:
            self.path = results[-1]['matches'][0]['path']
            calls = [('read_file', {'path':self.path})]
        elif 'content' in results[-1]:
            self.read = results[-1]
            calls = [('edit_file', {'path':self.path, 'expected_sha256':self.read['sha256'],
                                    'old_string':'wrong old code' if len(results) == 2 else 'x - 1', 'new_string':'x + 1'})]
        elif results[-1].get('error'):
            assert results[-1]['error']['code'] == 'MATCH_NOT_FOUND'
            calls = [('read_file', {'path':self.path})]
        else:
            calls = [('preview_diff', {})]
        tool_calls = [SimpleNamespace(id=f'call-{len(results)}-{i}', function=SimpleNamespace(
            name=name, arguments=json.dumps(args))) for i, (name, args) in enumerate(calls)]
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=None, tool_calls=tool_calls))])


def test_existing_loop_recovers_from_tool_error(coding, tmp_path):
    # Rename target; the double must follow the search result rather than know the path.
    (coding.root / 'logic.py').rename(coding.root / 'unknown_location.py')
    task = TaskStore().create('找到 calculate 函数并修正计算行为，先审核')
    task.coding, task.max_tool_calls = coding, 32
    client = FeedbackClient()
    run_agent(task, Workspace(tmp_path / 'in', tmp_path / 'out'), client=client, model='offline-double')
    assert task.status == 'awaiting_approval', task.error
    assert any(not ev['ok'] and 'MATCH_NOT_FOUND' in ev['message'] for ev in task.events)
    assert 'unknown_location.py' in coding.review['diff']
    names = [event['details']['tool'] for event in task.events if event['kind'] == 'tool']
    assert names == ['grep_code', 'read_file', 'edit_file', 'read_file', 'edit_file', 'preview_diff']
    assert b'x - 1' in (coding.root / 'unknown_location.py').read_bytes()


def test_api_approval_bound_to_review_and_same_origin(coding, monkeypatch):
    import app.main as api
    monkeypatch.setattr(api, 'store', TaskStore())
    task = api.store.create('代码修复等待批准')
    task.coding = coding
    stage(coding)
    review = coding.prepare_review()
    task.status = 'awaiting_approval'
    client = TestClient(api.app)
    url = f'/api/coding/tasks/{task.task_id}/approve'
    assert client.post(f'/api/tasks/{task.task_id}/approve').status_code == 409
    assert client.post(url, json={'review_id':review['review_id'], 'approved':True}, headers={'Origin':'https://evil.example'}).status_code == 403
    assert client.post(url, json={'review_id':'0'*64, 'approved':True}).status_code == 409
    assert client.post(url, json={'review_id':review['review_id'], 'approved':False}).status_code == 422
    assert client.post(url, json={'review_id':review['review_id'], 'approved':1}).status_code == 422
    assert client.get(f'/api/tasks/{task.task_id}').json()['preview']['approved'] is False
    assert client.post(url, json={'review_id':review['review_id'], 'approved':True}).status_code == 200
    assert client.post(url, json={'review_id':review['review_id'], 'approved':True}).status_code == 409


def test_api_requires_explicit_directory_and_disclosure(coding, tmp_path, monkeypatch):
    import app.main as api
    monkeypatch.setattr(api, 'store', TaskStore())
    monkeypatch.setattr(api, 'CODING_STATE_DIR', tmp_path / 'api-state')
    monkeypatch.setattr(api, 'llm_settings', lambda: ('fake-key','fake-model',''))
    monkeypatch.setattr(api, 'run_agent', lambda *args: None)
    client = TestClient(api.app)
    data = {'goal':'修复这个项目的计算问题', 'authorized_directory':str(coding.root), 'allow_model_code_context':True}
    assert client.post('/api/coding/tasks', json={**data, 'allow_model_code_context':False}).status_code == 422
    assert client.post('/api/coding/tasks', json={**data, 'allow_model_code_context':1}).status_code == 422
    assert client.post('/api/coding/tasks', json={**data, 'authorized_directory':'relative'}).status_code == 422
    response = client.post('/api/coding/tasks', json=data)
    assert response.status_code == 202
    task = api.store.get(response.json()['task_id'])
    assert task.coding.root == coding.root and task.max_tool_calls == 32


def test_new_file_creation_no_newline_and_crlf_preservation(coding):
    (coding.root / 'crlf.txt').write_bytes(b'first\r\nold\r\nlast')
    read = call(coding, 'read_file', path='crlf.txt')
    assert '\r\n' in read['content']
    assert call(coding, 'edit_file', path='crlf.txt', expected_sha256=read['sha256'], old_string='old', new_string='new')['ok']
    assert call(coding, 'write_file', path='created.txt', expected_sha256=None, content='without newline')['ok']
    review = coding.prepare_review()
    assert '\\ No newline at end of file' in review['diff'] and '--- /dev/null' in review['diff']
    coding.approve_and_apply(review['review_id'], approved=True)
    assert (coding.root / 'created.txt').read_bytes() == b'without newline'
    assert (coding.root / 'created.txt').stat().st_nlink == 1
    assert (coding.root / 'crlf.txt').read_bytes() == b'first\r\nnew\r\nlast'


def test_change_and_diff_limits(coding, monkeypatch):
    monkeypatch.setattr('app.coding.MAX_CHANGED_FILES', 1)
    stage(coding)
    read = call(coding, 'read_file', path='adapter.py')
    error(call(coding, 'edit_file', path='adapter.py', expected_sha256=read['sha256'], old_string='str(', new_string='repr('), 'CHANGE_LIMIT')
    monkeypatch.setattr('app.coding.MAX_DIFF_CHARS', 20)
    error(call(coding, 'preview_diff'), 'DIFF_TOO_LARGE')
    assert coding.review is None


def test_grep_byte_budget_counts_binary(coding, monkeypatch):
    for path in list(coding.root.iterdir()):
        path.unlink()
    (coding.root / 'a.dat').write_bytes(b'\x00' * 20)
    (coding.root / 'b.txt').write_bytes(b'needle' * 5)
    monkeypatch.setattr('app.coding.MAX_SCAN_BYTES', 25)
    result = call(coding, 'grep_code', query='needle')
    assert result['truncated'] and not result['matches'] and result['skipped_files'] == 1


def test_serialized_output_cap_includes_json_escapes(coding):
    (coding.root / 'escaped.txt').write_text('"\\' * 10000, encoding='utf-8')
    result = call(coding, 'read_file', path='escaped.txt')
    assert result['ok'] and result['truncated']
    assert len(json.dumps(result, ensure_ascii=False)) <= 24000


def test_two_sessions_cannot_overwrite_first_approved_edit(coding, tmp_path):
    second = CodingSession(coding.root, tmp_path / 'second-state')
    stage(coding)
    stage(second, new='x + 2')
    first_review, second_review = coding.prepare_review(), second.prepare_review()
    coding.approve_and_apply(first_review['review_id'], approved=True)
    with pytest.raises(CodingError) as exc:
        second.approve_and_apply(second_review['review_id'], approved=True)
    assert exc.value.code == 'VERSION_CONFLICT'
    assert b'x + 1' in (coding.root / 'logic.py').read_bytes()


def test_mid_apply_ide_conflict_rolls_back_previous_file(coding, monkeypatch):
    stage(coding)
    stage(coding, 'adapter.py', 'str(calculate(x))', 'repr(calculate(x))')
    review = coding.prepare_review()
    original_adapter = (coding.root / 'adapter.py').read_bytes()
    publish = coding._publish_one
    def ide_race(path, raw, expected):
        if path == 'logic.py':
            (coding.root / path).write_bytes(b'# IDE changed before second publish\n')
        return publish(path, raw, expected)
    monkeypatch.setattr(coding, '_publish_one', ide_race)
    with pytest.raises(CodingError) as exc:
        coding.approve_and_apply(review['review_id'], approved=True)
    assert exc.value.code == 'RECOVERY_REQUIRED'
    assert (coding.root / 'adapter.py').read_bytes() == original_adapter
    assert (coding.root / 'logic.py').read_bytes() == b'# IDE changed before second publish\n'


def test_real_hardlink_refused(coding):
    import os
    os.link(coding.root / 'logic.py', coding.root / 'alias.py')
    error(call(coding, 'read_file', path='alias.py'), 'UNSAFE_FILE')
    error(call(coding, 'read_file', path='logic.py'), 'UNSAFE_FILE')


def test_new_file_rolled_back_to_absence(coding, monkeypatch):
    assert call(coding, 'write_file', path='aaa-new.txt', expected_sha256=None, content='new')['ok']
    stage(coding)
    review = coding.prepare_review()
    publish = coding._publish_one
    def fail_existing(path, raw, expected):
        if path == 'logic.py':
            raise OSError('injected')
        return publish(path, raw, expected)
    monkeypatch.setattr(coding, '_publish_one', fail_existing)
    with pytest.raises(CodingError) as exc:
        coding.approve_and_apply(review['review_id'], approved=True)
    assert exc.value.code == 'APPLY_ROLLED_BACK' and not (coding.root / 'aaa-new.txt').exists()


def test_tamper_after_review_rejected(coding):
    stage(coding)
    review = coding.prepare_review()
    (coding.work_dir / 'logic.py').write_bytes(b'# changed')
    with pytest.raises(CodingError) as exc:
        coding.approve_and_apply(review['review_id'], approved=True)
    assert exc.value.code == 'WORK_COPY_CHANGED'


def test_root_replaced_with_different_directory(coding, tmp_path):
    saved = tmp_path / 'old-root'
    coding.root.rename(saved)
    coding.root.mkdir()
    (coding.root / 'logic.py').write_bytes(b'# different project')
    error(call(coding, 'read_file', path='logic.py'), 'ROOT_CHANGED')


def test_error_after_publish_still_recovers_attempted_file(coding, monkeypatch):
    original = (coding.root / 'logic.py').read_bytes()
    stage(coding)
    review = coding.prepare_review()
    publish = coding._publish_one
    count = [0]
    def post_publish_failure(path, raw, expected):
        publish(path, raw, expected)
        count[0] += 1
        if count[0] == 1:
            raise OSError('failure after file committed but before success journal')
    monkeypatch.setattr(coding, '_publish_one', post_publish_failure)
    with pytest.raises(CodingError) as exc:
        coding.approve_and_apply(review['review_id'], approved=True)
    assert exc.value.code == 'APPLY_ROLLED_BACK'
    assert (coding.root / 'logic.py').read_bytes() == original


def test_glob_stars_respect_directory_boundaries(coding):
    (coding.root / 'src' / 'nested').mkdir(parents=True)
    (coding.root / 'src' / 'one.py').write_bytes(b'# one')
    (coding.root / 'src' / 'nested' / 'two.py').write_bytes(b'# two')
    assert call(coding, 'glob_files', pattern='src/*.py')['files'] == ['src/one.py']
    assert call(coding, 'glob_files', pattern='src/**/*.py')['files'] == ['src/nested/two.py', 'src/one.py']
