"""Classify model errors and retry transient requests within a bounded budget.

Retrying at the request boundary avoids replaying completed tool calls.
"""
from __future__ import annotations

import random
import time
from dataclasses import dataclass, field
from typing import Callable

try:  # the openai SDK is a hard dependency, but keep offline imports working
    import openai as _openai
except Exception:  # pragma: no cover
    _openai = None

MAX_ATTEMPTS = 3
BACKOFF_BASE = 0.6
BACKOFF_CAP = 6.0
RETRYABLE = {'TIMEOUT', 'CONNECTION', 'RATE_LIMIT', 'SERVER_ERROR'}


@dataclass
class ModelCallError(RuntimeError):
    kind: str
    message: str
    attempts: int
    retry_after: float | None = None
    usage: list[dict] = field(default_factory=list)

    def __str__(self) -> str:  # keep the original detail visible
        return f'{self.kind}: {self.message}'


@dataclass
class ModelCallStats:
    attempts: int = 0
    classifications: list[str] = field(default_factory=list)
    waited_seconds: float = 0.0

    def public(self) -> dict:
        return {'attempts': self.attempts,
                'classifications': self.classifications,
                'waited_seconds': round(self.waited_seconds, 3)}


def classify_exception(exc: BaseException) -> str:
    if _openai is not None:
        if isinstance(exc, getattr(_openai, 'APITimeoutError', ())):
            return 'TIMEOUT'
        if isinstance(exc, getattr(_openai, 'RateLimitError', ())):
            return 'RATE_LIMIT'
        if isinstance(exc, getattr(_openai, 'APIConnectionError', ())):
            return 'CONNECTION'
        if isinstance(exc, getattr(_openai, 'InternalServerError', ())):
            return 'SERVER_ERROR'
        if isinstance(exc, getattr(_openai, 'BadRequestError', ())):
            return 'BAD_REQUEST'
        status = getattr(exc, 'status_code', None)
        if status == 429:
            return 'RATE_LIMIT'
        if isinstance(status, int) and 500 <= status <= 599:
            return 'SERVER_ERROR'
        if isinstance(status, int) and 400 <= status < 500:
            return 'BAD_REQUEST'
    return 'UNKNOWN'


def _retry_after(exc: BaseException) -> float | None:
    response = getattr(exc, 'response', None)
    headers = getattr(response, 'headers', None)
    if headers:
        try:
            value = headers.get('retry-after') or headers.get('Retry-After')
        except Exception:
            value = None
        if value is not None:
            try:
                return max(0.0, min(float(value), BACKOFF_CAP))
            except (TypeError, ValueError):
                return None
    return None


def call_with_retry(create: Callable[[], object], *, deadline: float | None = None,
                    max_attempts: int = MAX_ATTEMPTS, sleep=time.sleep,
                    rng: Callable[[], float] = random.random,
                    stats: ModelCallStats | None = None) -> object:
    """Call `create()` with bounded retries. Raises ModelCallError on final failure.

    Only the model request is retried. No retry happens after the caller has
    produced a tool result for this turn (the caller passes a fresh `create`).
    """
    stats = stats or ModelCallStats()
    last_kind, last_msg, last_retry = None, '', None
    for attempt in range(1, max_attempts + 1):
        stats.attempts = attempt
        if deadline is not None and time.monotonic() >= deadline:
            raise ModelCallError('DEADLINE', '总截止时间已到，停止请求', attempt)
        try:
            return create()
        except BaseException as exc:  # noqa: BLE001 - classification decides
            kind = classify_exception(exc)
            stats.classifications.append(kind)
            if kind not in RETRYABLE or attempt >= max_attempts:
                # Classification is exposed; the raw exception text is NOT put
                # into the message (it may contain provider/secret detail).
                detail = type(exc).__name__ if kind == 'UNKNOWN' else kind
                raise ModelCallError(kind, detail[:300], attempt) from exc
            last_kind, last_msg = kind, str(exc)[:300]
            last_retry = _retry_after(exc)
            delay = last_retry if last_retry is not None else min(
                BACKOFF_CAP, BACKOFF_BASE * (2 ** (attempt - 1)) + rng() * 0.4)
            if deadline is not None and time.monotonic() + delay >= deadline:
                # No room left to retry within the caller's total deadline:
                # surface the original classification rather than a generic one.
                raise ModelCallError(kind, f'{kind} (no time left to retry)',
                                     attempt) from exc
            stats.waited_seconds += delay
            sleep(delay)
    raise ModelCallError(last_kind or 'UNKNOWN', last_msg, max_attempts, last_retry)
