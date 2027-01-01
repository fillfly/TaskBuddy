"""Normalized model client: one OpenAI-shaped surface over multiple protocols.

The agent loop and the subagent runner already speak the OpenAI Chat Completions
shape (`response.choices[0].message.content`, `.tool_calls`, `.finish_reason`,
`usage.prompt_tokens/completion_tokens`). Rather than rewrite those stable
loops, this module adapts other protocols to that shape:

  chat-completions -> the official OpenAI SDK (unchanged path)
  responses        -> OpenAI Responses API, adapted
  messages         -> Anthropic Messages API, adapted
  generate-content -> NOT IMPLEMENTED (reported, never silently downgraded)

The adapter never invents tool calls, never drops them, honours the caller's
timeout, and normalises usage. It is provider-agnostic: routing is chosen by the
catalog's per-model protocol, so adding a model needs no code change.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from .model_providers import PROTOCOLS, classify_status, protocol_base, USER_AGENT


class AdapterError(RuntimeError):
    def __init__(self, kind: str, message: str, *, status: int | None = None):
        super().__init__(message)
        self.kind = kind
        self.status = status


# OpenAI-shaped result objects
@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str

    @property
    def function(self) -> Any:
        # OpenAI-SDK-compatible view so existing loops can read
        # `call.function.name` / `call.function.arguments` unchanged.
        return _Function(name=self.name, arguments=self.arguments)


@dataclass
class _Function:
    name: str
    arguments: str


@dataclass
class Message:
    content: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    reasoning: str | None = None


@dataclass
class Choice:
    message: Message
    finish_reason: str | None = None


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    allowance: float | None = None
    raw: dict | None = None


@dataclass
class ModelResponse:
    choices: list[Choice]
    usage: Usage | None = None
    model: str | None = None
    protocol: str | None = None


# helpers
def _http_post(url: str, key: str, payload: dict, *, headers: dict | None = None,
               timeout: float = 60.0) -> tuple[int, dict | str]:
    body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    all_headers = {'Authorization': f'Bearer {key}', 'Content-Type': 'application/json',
                   'Accept': 'application/json', 'User-Agent': USER_AGENT}
    if headers:
        all_headers.update(headers)
    request = urllib.request.Request(url, data=body, headers=all_headers, method='POST')
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read(4_000_000))
    except urllib.error.HTTPError as exc:
        raw = exc.read(8000) if hasattr(exc, 'read') else b''
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = raw.decode('utf-8', 'replace')
        return exc.code, parsed
    except urllib.error.URLError as exc:
        raise AdapterError('CONNECTION', str(getattr(exc, 'reason', exc))) from exc
    except TimeoutError as exc:
        raise AdapterError('TIMEOUT', 'request timed out') from exc


def _raise_for(status: int, body: Any) -> None:
    kind = classify_status(status, json.dumps(body).encode() if isinstance(body, dict)
                           else (body or b''))
    if kind != 'OK':
        message = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)[:400]
        raise AdapterError(kind, message, status=status)


def _tool_schema_to_openai(tools: list[dict] | None) -> list[dict]:
    return list(tools or [])


def _tool_schema_to_anthropic(tools: list[dict] | None) -> list[dict]:
    out = []
    for tool in tools or []:
        fn = (tool or {}).get('function') or {}
        if not fn.get('name'):
            continue
        out.append({'name': fn['name'],
                    'description': fn.get('description', ''),
                    'input_schema': fn.get('parameters') or {'type': 'object',
                                                              'properties': {}}})
    return out


def _tool_schema_to_responses(tools: list[dict] | None) -> list[dict]:
    out = []
    for tool in tools or []:
        fn = (tool or {}).get('function') or {}
        if not fn.get('name'):
            continue
        out.append({'type': 'function', 'name': fn['name'],
                    'description': fn.get('description', ''),
                    'parameters': fn.get('parameters') or {'type': 'object',
                                                           'properties': {}}})
    return out


# protocol: Chat Completions (SDK, unchanged behaviour)
def _chat_completions(*, client, model: str, messages: list[dict],
                      tools: list[dict] | None, tool_choice: str | None,
                      max_tokens: int, timeout: float) -> ModelResponse:
    kwargs = dict(model=model, messages=messages, max_tokens=max_tokens, timeout=timeout)
    if tools:
        kwargs['tools'] = tools
        kwargs['tool_choice'] = tool_choice or 'auto'
    response = client.chat.completions.create(**kwargs)
    usage = getattr(response, 'usage', None)
    norm_usage = Usage(
        prompt_tokens=int(getattr(usage, 'prompt_tokens', 0) or 0) if usage else 0,
        completion_tokens=int(getattr(usage, 'completion_tokens', 0) or 0) if usage else 0,
        reasoning_tokens=int(getattr(getattr(usage, 'completion_tokens_details', None),
                                     'reasoning_tokens', 0) or 0) if usage else 0,
        raw=(usage.model_dump() if usage is not None and hasattr(usage, 'model_dump') else None))
    choices = []
    for choice in getattr(response, 'choices', []) or []:
        msg = getattr(choice, 'message', None)
        calls = []
        for call in getattr(msg, 'tool_calls', []) or []:
            fn = getattr(call, 'function', None)
            calls.append(ToolCall(id=getattr(call, 'id', '') or '',
                                  name=getattr(fn, 'name', '') if fn else '',
                                  arguments=getattr(fn, 'arguments', '') if fn else '{}'))
        choices.append(Choice(message=Message(content=getattr(msg, 'content', None),
                                              tool_calls=calls,
                                              reasoning=getattr(msg, 'reasoning_content', None)),
                              finish_reason=getattr(choice, 'finish_reason', None)))
    return ModelResponse(choices=choices, usage=norm_usage,
                         model=getattr(response, 'model', model),
                         protocol='chat-completions')


# protocol: OpenAI Responses
def _to_responses_input(messages: list[dict]) -> tuple[str | None, list[dict]]:
    instructions = None
    items: list[dict] = []
    for msg in messages:
        role = msg.get('role')
        if role == 'system':
            instructions = (instructions + '\n' + (msg.get('content') or '')) \
                if instructions else (msg.get('content') or '')
        elif role == 'user':
            items.append({'role': 'user', 'content': [{'type': 'input_text',
                                                       'text': msg.get('content') or ''}]})
        elif role == 'assistant':
            if msg.get('content'):
                items.append({'role': 'assistant',
                              'content': [{'type': 'output_text',
                                           'text': msg.get('content')}]})
            for call in msg.get('tool_calls') or []:
                fn = call.get('function') or {}
                items.append({'type': 'function_call', 'call_id': call.get('id') or '',
                              'name': fn.get('name') or '',
                              'arguments': fn.get('arguments') or '{}'})
        elif role == 'tool':
            items.append({'type': 'function_call_output',
                          'call_id': msg.get('tool_call_id') or '',
                          'output': msg.get('content') or ''})
    return instructions, items


def _responses(*, key: str, provider: str, model: str, messages: list[dict],
               tools: list[dict] | None, tool_choice: str | None,
               max_tokens: int, timeout: float, session_id: str) -> ModelResponse:
    instructions, items = _to_responses_input(messages)
    payload: dict = {'model': model, 'input': items,
                     'max_output_tokens': max_tokens}
    if instructions:
        payload['instructions'] = instructions
    if tools:
        payload['tools'] = _tool_schema_to_responses(tools)
        payload['tool_choice'] = tool_choice or 'auto'
    url = protocol_base(provider, 'responses').rstrip('/') + '/responses'
    status, body = _http_post(url, key, payload,
                              headers={'x-opencode-session': session_id},
                              timeout=timeout)
    _raise_for(status, body)
    calls, texts = [], []
    for item in (body.get('output') or []):
        if item.get('type') == 'function_call':
            calls.append(ToolCall(id=item.get('call_id') or item.get('id') or '',
                                  name=item.get('name') or '',
                                  arguments=item.get('arguments') or '{}'))
        elif item.get('type') == 'message':
            for part in item.get('content') or []:
                if part.get('type') in ('output_text', 'text'):
                    texts.append(part.get('text') or '')
    usage_raw = body.get('usage') or {}
    usage = Usage(prompt_tokens=int(usage_raw.get('input_tokens', 0) or 0),
                  completion_tokens=int(usage_raw.get('output_tokens', 0) or 0),
                  reasoning_tokens=int((usage_raw.get('output_tokens_details') or {})
                                       .get('reasoning_tokens', 0) or 0),
                  raw=usage_raw)
    finish = 'tool_calls' if calls else (body.get('status') or 'stop')
    if body.get('status') == 'incomplete':
        finish = 'length'
    return ModelResponse(choices=[Choice(message=Message(content=''.join(texts) or None,
                                                         tool_calls=calls),
                                         finish_reason=finish)],
                         usage=usage, model=body.get('model', model), protocol='responses')


# protocol: Anthropic Messages
def _to_anthropic(messages: list[dict]) -> tuple[str | None, list[dict]]:
    system = []
    out: list[dict] = []
    for msg in messages:
        role = msg.get('role')
        if role == 'system':
            system.append(msg.get('content') or '')
        elif role == 'user':
            out.append({'role': 'user', 'content': msg.get('content') or ''})
        elif role == 'assistant':
            blocks = []
            if msg.get('content'):
                blocks.append({'type': 'text', 'text': msg['content']})
            for call in msg.get('tool_calls') or []:
                fn = call.get('function') or {}
                try:
                    parsed = json.loads(fn.get('arguments') or '{}')
                except ValueError:
                    parsed = {}
                blocks.append({'type': 'tool_use', 'id': call.get('id') or '',
                               'name': fn.get('name') or '', 'input': parsed})
            if blocks:
                out.append({'role': 'assistant', 'content': blocks})
        elif role == 'tool':
            out.append({'role': 'user', 'content': [
                {'type': 'tool_result', 'tool_use_id': msg.get('tool_call_id') or '',
                 'content': msg.get('content') or ''}]})
    return ('\n'.join(system) or None), out


def _messages(*, key: str, provider: str, model: str, messages: list[dict],
              tools: list[dict] | None, tool_choice: str | None,
              max_tokens: int, timeout: float, session_id: str) -> ModelResponse:
    system, payload_messages = _to_anthropic(messages)
    payload: dict = {'model': model, 'max_tokens': max_tokens, 'messages': payload_messages}
    if system:
        payload['system'] = system
    if tools:
        payload['tools'] = _tool_schema_to_anthropic(tools)
        if tool_choice and tool_choice != 'auto':
            payload['tool_choice'] = {'type': 'auto'}
    url = protocol_base(provider, 'messages').rstrip('/') + '/messages'
    status, body = _http_post(url, key, payload,
                              headers={'x-opencode-session': session_id,
                                       'anthropic-version': '2023-06-01'},
                              timeout=timeout)
    _raise_for(status, body)
    texts, calls = [], []
    for block in (body.get('content') or []):
        if block.get('type') == 'text':
            texts.append(block.get('text') or '')
        elif block.get('type') == 'tool_use':
            calls.append(ToolCall(id=block.get('id') or '',
                                  name=block.get('name') or '',
                                  arguments=json.dumps(block.get('input') or {},
                                                       ensure_ascii=False)))
    usage_raw = body.get('usage') or {}
    usage = Usage(prompt_tokens=int(usage_raw.get('input_tokens', 0) or 0),
                  completion_tokens=int(usage_raw.get('output_tokens', 0) or 0),
                  reasoning_tokens=0, raw=usage_raw)
    stop = body.get('stop_reason')
    finish = {'tool_use': 'tool_calls', 'max_tokens': 'length',
              'end_turn': 'stop', 'stop_sequence': 'stop'}.get(stop, stop or 'stop')
    return ModelResponse(choices=[Choice(message=Message(content=''.join(texts) or None,
                                                         tool_calls=calls),
                                         finish_reason=finish)],
                         usage=usage, model=body.get('model', model), protocol='messages')


# the normalized client
class NormalizedClient:
    """OpenAI-shaped facade. Routes by protocol; never hides incompatibility."""

    def __init__(self, *, provider: str, model: str, protocol: str, key: str,
                 session_id: str, sdk_client=None):
        if protocol not in PROTOCOLS:
            raise AdapterError('UNKNOWN_PROTOCOL', f'未知协议：{protocol}')
        if protocol not in ('chat-completions', 'responses', 'messages'):
            raise AdapterError('PROTOCOL_NOT_IMPLEMENTED',
                               f'协议 {protocol} 尚未实现；不会静默降级')
        self.provider = provider
        self.model = model
        self.protocol = protocol
        self.identity = {'provider': provider, 'model': model, 'protocol': protocol}
        self._key = key
        self.session_id = session_id
        self.chat = type('ChatNamespace', (), {
            'completions': type('Completions', (), {'create': self._create})()})()

        self._sdk = sdk_client

    def _create(self, **kwargs) -> ModelResponse:
        # The client is authoritative for its model: a role override builds a
        # client bound to that model, and the caller's `model=` (which is the
        # service default) must not silently override it.
        model = self.model or kwargs.get('model')
        messages = kwargs.get('messages') or []
        tools = kwargs.get('tools')
        tool_choice = kwargs.get('tool_choice')
        max_tokens = int(kwargs.get('max_tokens') or 12000)
        timeout = float(kwargs.get('timeout') or 60.0)
        started = time.time()
        if self.protocol == 'chat-completions':
            if self._sdk is None:
                raise AdapterError('NO_SDK', 'chat-completions 需要 OpenAI SDK')
            return _chat_completions(client=self._sdk, model=model, messages=messages,
                                     tools=tools, tool_choice=tool_choice,
                                     max_tokens=max_tokens, timeout=timeout)
        if not self._key:
            raise AdapterError('KEY_MISSING', '该 Provider 未配置 API Key')
        if self.protocol == 'responses':
            return _responses(key=self._key, provider=self.provider, model=model,
                              messages=messages, tools=tools, tool_choice=tool_choice,
                              max_tokens=max_tokens, timeout=timeout,
                              session_id=self.session_id)
        if self.protocol == 'messages':
            return _messages(key=self._key, provider=self.provider, model=model,
                             messages=messages, tools=tools, tool_choice=tool_choice,
                             max_tokens=max_tokens, timeout=timeout,
                             session_id=self.session_id)
        raise AdapterError('PROTOCOL_NOT_IMPLEMENTED', self.protocol)

    def close(self) -> None:
        try:
            if self._sdk is not None:
                self._sdk.close()
        except Exception:
            pass


def build_client(*, provider: str, model: str, protocol: str, key: str,
                 session_id: str):
    """Factory used by the app. chat-completions keeps the existing SDK client."""
    sdk = None
    if protocol == 'chat-completions':
        from .agent import _openai_sdk_client
        sdk = _openai_sdk_client(provider=provider, key=key, session_id=session_id)
    return NormalizedClient(provider=provider, model=model, protocol=protocol,
                            key=key, session_id=session_id, sdk_client=sdk)
