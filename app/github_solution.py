"""Search GitHub after approval of the repository, query and dependency version.

The server builds the request. Issue, pull request and release text is
untrusted evidence and cannot invoke local tools.
"""
from __future__ import annotations

import hashlib
import os
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Literal, Protocol

import httpx

API_ORIGIN = 'https://api.github.com'
MAX_ISSUE_NUMBER = 10_000_000
MAX_ITEMS = 8
MAX_BODY_CHARS = 2000
AUTHORIZATION_TTL_SECONDS = 900
VERSION_RE = re.compile(r'\A\d+(?:\.\d+){0,3}(?:[-+][A-Za-z0-9.]+)?\Z')
OWNER_RE = re.compile(r'\A[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?\Z')
REPO_RE = re.compile(r'\A[A-Za-z0-9_.-]{1,100}\Z')


class GitHubSearchError(RuntimeError):
    def __init__(self, code: str, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.code, self.retryable = code, retryable


@dataclass(frozen=True)
class SearchAuthorization:
    """Server-created, human-approved exact outbound request."""
    repository: str
    exact_query: str
    dependency_version: str
    expires_at: float
    nonce: str

    def expired(self) -> bool:
        return time.time() > self.expires_at


@dataclass(frozen=True)
class SourceEvidence:
    url: str
    source_type: Literal['issue', 'pull_request', 'release', 'commit']
    retrieved_at: str
    claim: str
    verified: bool = False


@dataclass
class IssueEvidence:
    repository: str
    number: int
    url: str
    title: str
    state: Literal['open', 'closed', 'unknown'] = 'unknown'
    same_root_cause: Literal['unknown', 'supported', 'contradicted'] = 'unknown'
    matched_terms: list[str] = field(default_factory=list)


@dataclass
class PullRequestEvidence:
    repository: str
    number: int
    url: str
    title: str
    merged: bool | None = None
    merge_commit_sha: str | None = None
    release_contains_fix: bool | None = None
    linked_issue_numbers: list[int] = field(default_factory=list)


@dataclass
class VersionApplicability:
    dependency: str
    local_version: str
    affected_range: str | None = None
    fixed_version: str | None = None
    local_contains_fix: bool | None = None
    evidence_urls: tuple[str, ...] = ()


@dataclass
class SolutionEvidence:
    repository: str
    similar_problem: bool = False
    same_root_cause: Literal['unknown', 'supported', 'contradicted'] = 'unknown'
    issue_state: str = 'unknown'
    fix_pr_merged: bool | None = None
    fix_released: bool | None = None
    fix_released_reason: str = ''
    local_version_contains_fix: bool | None = None
    locally_verified: bool = False
    verdict: str = 'INCONCLUSIVE'
    reason: str = ''
    sources: list[dict] = field(default_factory=list)
    issues: list[IssueEvidence] = field(default_factory=list)
    pull_requests: list[PullRequestEvidence] = field(default_factory=list)
    applicable_versions: list[VersionApplicability] = field(default_factory=list)
    truncated: bool = False
    retrieved_at: str = ''

    def public(self) -> dict:
        return asdict(self)


class SolutionSearchProvider(Protocol):
    def search(self, authorization: SearchAuthorization) -> SolutionEvidence: ...


def validate_repository(repository: str) -> str:
    if not isinstance(repository, str) or repository.count('/') != 1:
        raise GitHubSearchError('INVALID_REPOSITORY', '仓库必须是 owner/repo 形式')
    owner, repo = repository.split('/')
    if not OWNER_RE.fullmatch(owner) or not REPO_RE.fullmatch(repo) or repo in {'.', '..'}:
        raise GitHubSearchError('INVALID_REPOSITORY', '仓库标识不合法')
    return f'{owner}/{repo}'


def _github_headers() -> dict:
    headers = {'Accept': 'application/vnd.github+json', 'User-Agent': 'TaskBuddy-SolutionDiscovery',
               'X-GitHub-Api-Version': '2022-11-28'}
    token = os.environ.get('GITHUB_TOKEN', '').strip()
    if token:
        headers['Authorization'] = f'Bearer {token}'
    return headers


def _get(path: str, timeout: float = 12.0):
    try:
        with httpx.Client(timeout=timeout, follow_redirects=False) as client:
            response = client.get(API_ORIGIN + path, headers=_github_headers())
    except httpx.HTTPError as exc:
        raise GitHubSearchError('GITHUB_NETWORK', 'GitHub 网络异常，已跳过外发调查', retryable=True) from exc
    if response.status_code == 404:
        raise GitHubSearchError('GITHUB_NOT_FOUND', '公开资源不存在')
    if response.status_code in {401, 403, 429}:
        raise GitHubSearchError('GITHUB_RATE_LIMITED', 'GitHub 拒绝请求或触发限流', retryable=True)
    if response.status_code >= 400:
        raise GitHubSearchError('GITHUB_HTTP_ERROR', f'GitHub 返回 HTTP {response.status_code}', retryable=True)
    try:
        return response.json()
    except ValueError as exc:
        raise GitHubSearchError('GITHUB_BAD_JSON', 'GitHub 返回了无效 JSON') from exc


class HttpGitHubProvider:
    """Fixed-origin read-only provider. Paths are built here, never by the model."""

    def search(self, authorization: SearchAuthorization) -> SolutionEvidence:
        if authorization.expired():
            raise GitHubSearchError('AUTHORIZATION_EXPIRED', '外发检索授权已过期，需要重新人工批准')
        repository = validate_repository(authorization.repository)
        if not (1 <= len(authorization.exact_query) <= 240):
            raise GitHubSearchError('INVALID_QUERY', '检索词长度必须在 1-240 字符')
        if not VERSION_RE.fullmatch(authorization.dependency_version):
            raise GitHubSearchError('INVALID_VERSION', '依赖版本格式不合法')
        evidence = SolutionEvidence(repository=repository, retrieved_at=_now())
        owned_query = f'repo:{repository} {authorization.exact_query}'.strip()
        results = _get(f'/search/issues?q={_quote(owned_query)}&per_page={MAX_ITEMS}')
        items = results.get('items') if isinstance(results, dict) else None
        if not isinstance(items, list):
            raise GitHubSearchError('GITHUB_SHAPE', 'GitHub 搜索返回结构异常')
        evidence.truncated = bool(results.get('incomplete_results'))
        terms = [t for t in re.split(r'\s+', authorization.exact_query) if len(t) > 2]
        for item in items[:MAX_ITEMS]:
            if not isinstance(item, dict):
                continue
            number = item.get('number')
            if not isinstance(number, int) or isinstance(number, bool) or not (1 <= number <= MAX_ISSUE_NUMBER):
                continue
            url = item.get('html_url') if isinstance(item.get('html_url'), str) else ''
            if not url.startswith(f'https://github.com/{repository}/'):
                continue
            title = str(item.get('title', ''))[:240]
            body = str(item.get('body') or '')[:MAX_BODY_CHARS]
            matched = [t for t in terms if t.lower() in (title + ' ' + body).lower()]
            if item.get('pull_request'):
                pr = PullRequestEvidence(repository=repository, number=number, url=url, title=title)
                detail = _get(f'/repos/{repository}/pulls/{number}')
                if isinstance(detail, dict):
                    pr.merged = bool(detail.get('merged'))
                    sha = detail.get('merge_commit_sha')
                    pr.merge_commit_sha = sha if isinstance(sha, str) else None
                    pr.linked_issue_numbers = sorted({int(n) for n in
                                                      re.findall(r'(?:#|/issues/)(\d{1,7})', title + ' ' + body)})
                evidence.pull_requests.append(pr)
                evidence.sources.append({'url': url, 'source_type': 'pull_request',
                                         'retrieved_at': evidence.retrieved_at, 'claim': title,
                                         'verified': pr.merged is True, 'matched_terms': matched})
            else:
                issue = IssueEvidence(repository=repository, number=number, url=url, title=title,
                                      state='closed' if item.get('state') == 'closed' else 'open',
                                      matched_terms=matched)
                evidence.issues.append(issue)
                evidence.sources.append({'url': url, 'source_type': 'issue',
                                         'retrieved_at': evidence.retrieved_at, 'claim': title,
                                         'verified': False, 'matched_terms': matched})
        evidence.similar_problem = bool(evidence.issues or evidence.pull_requests)
        evidence.issue_state = ('closed' if evidence.issues and all(i.state == 'closed' for i in evidence.issues)
                                else ('open' if evidence.issues else 'unknown'))
        merged_pr = next((p for p in evidence.pull_requests if p.merged is True), None)
        evidence.fix_pr_merged = True if merged_pr else (False if evidence.pull_requests else None)
        if merged_pr:
            releases = _get(f'/repos/{repository}/releases?per_page={MAX_ITEMS}')
            if isinstance(releases, list):
                local = _parse_version(authorization.dependency_version)
                released = [(_parse_version(str(r.get('tag_name', ''))),
                             r.get('html_url')) for r in releases if isinstance(r, dict)]
                newer = [(v, u) for v, u in released if v is not None and local is not None and v > local]
                evidence.fix_released = bool(newer)
                evidence.fix_released_reason = (
                    '存在比本地版本更新的 Release，但未证明其包含该修复（不得据版本号推断已修复）'
                    if newer else '未发现比本地版本更新的官方 Release')
                evidence.applicable_versions.append(VersionApplicability(
                    dependency=repository, local_version=authorization.dependency_version,
                    fixed_version=(_format_version(max(newer)[0]) if newer else None),
                    local_contains_fix=False if newer else None,
                    evidence_urls=tuple(u for _, u in newer if isinstance(u, str))[:3]))
        evidence.same_root_cause = ('unknown' if evidence.similar_problem else 'unknown')
        evidence.local_version_contains_fix = False if evidence.fix_released else None
        evidence.verdict, evidence.reason = _verdict(evidence)
        return evidence


def _quote(text: str) -> str:
    from urllib.parse import quote
    return quote(text, safe='')


def _now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _parse_version(text: str):
    match = re.match(r'\A[vV]?(\d+(?:\.\d+){0,3})', text.strip())
    if not match:
        return None
    parts = [int(p) for p in match.group(1).split('.')]
    while len(parts) < 4:
        parts.append(0)
    return tuple(parts)


def _format_version(parts) -> str:
    return '.'.join(str(p) for p in parts)


def _verdict(evidence: SolutionEvidence) -> tuple[str, str]:
    if not evidence.similar_problem:
        return 'NO_TRUSTWORTHY_FIX', '未检索到相关 Issue/PR；继续本地代码分析'
    if evidence.fix_pr_merged is True and evidence.fix_released:
        return 'POSSIBLE_UPSTREAM_FIX', ('上游存在已合并修复且发布了更新版本；需人工核对根因与版本适用性，'
                                         '不得直接执行 PR 代码')
    if evidence.fix_pr_merged is True:
        return 'SIMILAR_ISSUE_ONLY', '存在相似 Issue/已合并 PR，但未能证明修复已发布且适用于本地版本'
    return 'SIMILAR_ISSUE_ONLY', '仅存在相似 Issue 或未合并 PR，不能据此判定本地 Bug 已有可信修复'


def build_authorization(repository: str, exact_query: str, dependency_version: str) -> SearchAuthorization:
    """Called ONLY after a human approves the exact outbound fields."""
    repository = validate_repository(repository)
    if not isinstance(exact_query, str) or not (1 <= len(exact_query) <= 240):
        raise GitHubSearchError('INVALID_QUERY', '检索词长度必须在 1-240 字符')
    if not isinstance(dependency_version, str) or not VERSION_RE.fullmatch(dependency_version):
        raise GitHubSearchError('INVALID_VERSION', '依赖版本格式不合法')
    return SearchAuthorization(
        repository=repository, exact_query=exact_query,
        dependency_version=dependency_version,
        expires_at=time.time() + AUTHORIZATION_TTL_SECONDS,
        nonce=hashlib.sha256(f'{repository}|{exact_query}|{dependency_version}|{time.time_ns()}'
                             .encode()).hexdigest()[:16])


def github_solution_search(repository: str, query: str, dependency_version: str) -> dict:
    """Model-facing tool. Never performs a network call: outbound requires a
    separate human approval of the exact fields (see /api/coding/github/...)."""
    return {'ok': False, 'error': {
        'code': 'OUTBOUND_APPROVAL_REQUIRED',
        'message': 'GitHub 外发检索必须由人类批准精确的 repository/query/dependency_version；本工具不会自行发送。',
        'retryable': False,
        'next_action': '将建议的检索词提交给用户；获批后再通过服务端授权执行只读检索；同时继续本地代码分析。'}}
