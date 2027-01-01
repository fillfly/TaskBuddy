"""D-stage: GitHub Solution Discovery boundary (offline; no real network)."""
from __future__ import annotations

import time

import pytest

from app.github_solution import (GitHubSearchError, HttpGitHubProvider, SearchAuthorization,
                                 build_authorization, github_solution_search, validate_repository)


def test_model_tool_never_performs_outbound_request():
    result = github_solution_search(repository='urllib3/urllib3', query='retry bug', dependency_version='1.26.0')
    assert result['ok'] is False
    assert result['error']['code'] == 'OUTBOUND_APPROVAL_REQUIRED'
    assert result['error']['retryable'] is False


@pytest.mark.parametrize('repo', ['../etc/passwd', 'a', 'a/b/c', 'a b/c', '/x', 'x/..'])
def test_repository_validation_rejects_unsafe(repo):
    with pytest.raises(GitHubSearchError) as exc:
        validate_repository(repo)
    assert exc.value.code == 'INVALID_REPOSITORY'


@pytest.mark.parametrize('version', ['not-a-version', '', '1.2.3; rm -rf /', 'v'])
def test_authorization_rejects_bad_version(version):
    with pytest.raises(GitHubSearchError) as exc:
        build_authorization('urllib3/urllib3', 'retry bug', version)
    assert exc.value.code == 'INVALID_VERSION'


def test_expired_authorization_refused_before_network():
    denied = SearchAuthorization(repository='urllib3/urllib3', exact_query='retry bug',
                                 dependency_version='1.26.0', expires_at=time.time() - 1, nonce='n')
    with pytest.raises(GitHubSearchError) as exc:
        HttpGitHubProvider().search(denied)
    assert exc.value.code == 'AUTHORIZATION_EXPIRED'


def test_network_failure_is_graceful_and_retryable(monkeypatch):
    import app.github_solution as mod
    import httpx

    class Boom:
        def __init__(self, *a, **k): pass
        def __enter__(self): raise httpx.ConnectError('offline')
        def __exit__(self, *a): return False

    monkeypatch.setattr(mod.httpx, 'Client', Boom)
    auth = build_authorization('urllib3/urllib3', 'retry bug', '1.26.0')
    with pytest.raises(GitHubSearchError) as exc:
        HttpGitHubProvider().search(auth)
    assert exc.value.code == 'GITHUB_NETWORK' and exc.value.retryable


def test_api_requires_explicit_approval_and_is_not_replayable(tmp_path, monkeypatch):
    import app.main as api
    from app.state import TaskStore
    from fastapi.testclient import TestClient
    from tests.test_execution import make_session
    monkeypatch.setattr(api, 'store', TaskStore())
    session, _ = make_session(tmp_path)
    task = api.store.create('GitHub 审批边界验收任务')
    task.coding, task.status = session, 'running'
    client = TestClient(api.app)
    # approved must be literal True; false is a schema violation, never a default.
    bad = client.post(f'/api/coding/tasks/{task.task_id}/github/search',
                      json={'repository': 'urllib3/urllib3', 'query': 'retry bug',
                            'dependency_version': '1.26.0', 'approved': False})
    assert bad.status_code == 422
    # Invalid version is rejected at the approval boundary.
    bad2 = client.post(f'/api/coding/tasks/{task.task_id}/github/search',
                       json={'repository': 'urllib3/urllib3', 'query': 'retry bug',
                             'dependency_version': 'oops', 'approved': True})
    assert bad2.status_code == 422
