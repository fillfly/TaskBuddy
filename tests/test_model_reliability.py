"""model error classification and bounded retry."""
from __future__ import annotations

import pytest

from app.model_reliability import (ModelCallError, ModelCallStats, call_with_retry,
                                   classify_exception)

openai = pytest.importorskip('openai')


class _Resp:
    def __init__(self, value='ok'):
        self.value = value


def test_classifies_timeout_and_retries_then_succeeds():
    calls = {'n': 0}

    def create():
        calls['n'] += 1
        if calls['n'] < 3:
            raise openai.APITimeoutError(request=None)
        return _Resp()

    stats = ModelCallStats()
    out = call_with_retry(create, max_attempts=3, sleep=lambda s: None, stats=stats)
    assert out.value == 'ok'
    assert calls['n'] == 3
    assert stats.classifications == ['TIMEOUT', 'TIMEOUT']


def test_rate_limit_is_retried_and_exhaustion_reported():
    def create():
        raise openai.RateLimitError('429', response=_fake_response(429), body=None)

    with pytest.raises(ModelCallError) as exc:
        call_with_retry(create, max_attempts=2, sleep=lambda s: None)
    assert exc.value.kind == 'RATE_LIMIT'
    assert exc.value.attempts == 2


def test_bad_request_is_not_retried():
    attempts = {'n': 0}

    def create():
        attempts['n'] += 1
        raise openai.BadRequestError('bad', response=_fake_response(400), body=None)

    with pytest.raises(ModelCallError) as exc:
        call_with_retry(create, max_attempts=3, sleep=lambda s: None)
    assert exc.value.kind == 'BAD_REQUEST'
    assert attempts['n'] == 1  # no retry for a client error


def test_retry_after_is_respected_and_capped():
    waits = []
    state = {'n': 0}

    def create():
        state['n'] += 1
        if state['n'] == 1:
            raise openai.RateLimitError('429', response=_fake_response(429, retry_after='2'), body=None)
        return _Resp()

    call_with_retry(create, max_attempts=2, sleep=lambda s: waits.append(s))
    assert waits and waits[0] == 2.0


def test_deadline_stops_further_retries():
    import time

    def create():
        raise openai.APITimeoutError(request=None)

    with pytest.raises(ModelCallError) as exc:
        call_with_retry(create, max_attempts=5, deadline=time.monotonic() - 1,
                        sleep=lambda s: None)
    assert exc.value.kind == 'DEADLINE'


def test_unknown_error_not_retried():
    def create():
        raise ValueError('boom')

    with pytest.raises(ModelCallError) as exc:
        call_with_retry(create, max_attempts=3, sleep=lambda s: None)
    assert exc.value.kind == 'UNKNOWN'


def test_classify_exception_mapping():
    assert classify_exception(openai.APIConnectionError(request=None)) == 'CONNECTION'
    assert classify_exception(openai.InternalServerError('x', response=_fake_response(500), body=None)) == 'SERVER_ERROR'
    assert classify_exception(ValueError('x')) == 'UNKNOWN'


class _FakeResponse:
    def __init__(self, status, retry_after=None):
        self.status_code = status
        self.headers = {'retry-after': retry_after} if retry_after else {}
        self.request = None


def _fake_response(status, retry_after=None):
    return _FakeResponse(status, retry_after)
