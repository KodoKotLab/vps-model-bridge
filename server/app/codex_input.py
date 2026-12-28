"""Translate the stateless, multimodal Responses subset into a Chat request.

This validates relationships *inside* the provided transcript. A continuation
still needs to match the server's pending calls before it can be resumed.
"""

import hashlib
import json
import re
from typing import NoReturn

from pydantic import ValidationError

from app.errors import OpenAIError
from app.openai_models import ChatCompletionRequest, require_text_format


ToolNames = dict[str, tuple[str | None, str]]


def _fail(param: str, message: str, code: str = 'invalid_request') -> NoReturn:
    raise OpenAIError(message, param=param, code=code)


def _content(value, path: str) -> str | list[dict]:
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        _fail(path, 'Expected text or an array of text parts')
    parts = []
    for i, part in enumerate(value):
        if isinstance(part, dict) and part.get('type') == 'input_file':
            parts.append({'type': 'file', 'file': {k: v for k, v in part.items() if k != 'type'}})
            continue
        if isinstance(part, dict) and part.get('type') == 'input_image':
            if part.get('file_id') is not None or not isinstance(part.get('image_url'), str):
                _fail(f'{path}[{i}]', 'Use inline data for images', 'invalid_image')
            parts.append({'type': 'image_url', 'image_url': {
                'url': part['image_url'], 'detail': part.get('detail')}})
            continue
        if (not isinstance(part, dict) or part.get('type') not in ('input_text', 'output_text')
                or not isinstance(part.get('text'), str)):
            _fail(f'{path}[{i}]', 'Expected text, inline input_file or input_image', 'unsupported_content')
        parts.append({'type': 'text', 'text': part['text']})
    return parts


def _identifier(value, path: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r'[\w.:-]{1,256}', value):
        _fail(path, 'Invalid or missing identifier')
    return value


def _chat_name(namespace: str | None, name: str) -> str:
    # Reserve the prefix even for plain functions. No collisions with a raw
    # name that imitates an alias, no dependency on tool declaration order.
    if namespace is None and not name.startswith('cdx_') and re.fullmatch(r'[\w-]{1,64}', name, re.ASCII):
        return name
    pair = json.dumps([namespace, name]).encode()
    label = re.sub('[^A-Za-z0-9_-]', '_', name)[:34]
    return f'cdx_{label}_{hashlib.sha256(pair).hexdigest()[:24]}'


def _unsupported(item: dict, path: str) -> NoReturn:
    # Never echo arbitrary payloads, descriptions, arguments or instructions.
    def label(value):
        return value if isinstance(value, str) and re.fullmatch(r'[\w.:-]{1,256}', value) else 'unknown'
    kind = label(item.get('type'))
    name = label(item.get('name', kind))
    _fail(path, f'Unsupported tool: {kind} ({name})', 'unsupported_tool')


def _tools(items, names: ToolNames, path='tools', namespace=None) -> list[dict]:
    if not isinstance(items, list):
        _fail(path, 'Expected an array of tool definitions')
    result = []
    for i, item in enumerate(items):
        p = f'{path}[{i}]'
        if not isinstance(item, dict):
            _fail(p, 'Expected a tool definition')
        if item.get('type') == 'namespace' and namespace is None:
            ns = _identifier(item.get('name'), p + '.name')
            if not item.get('tools'):
                _fail(p + '.tools', 'Expected functions in namespace')
            result.extend(_tools(item['tools'], names, p + '.tools', ns))
            continue
        if item.get('type') != 'function':
            _unsupported(item, p)
        name = _identifier(item.get('name'), p + '.name')
        alias = _chat_name(namespace, name)
        if alias in names:
            _fail(p + '.name', 'Duplicate function identifier', 'duplicate_tool')
        if item.get('strict') is not None and item['strict'] is not False:
            _fail(p + '.strict', 'Strict tool validation is not supported', 'unsupported_tool')
        schema = item.get('parameters')
        if schema is None:
            schema = {'type': 'object', 'properties': {}}
        if not isinstance(schema, dict) or schema.get('type', 'object') != 'object':
            _fail(p + '.parameters', 'Expected object schema')
        names[alias] = (namespace, name)
        result.append({'type': 'function', 'function': {
            'name': alias, 'description': item.get('description'),
            'parameters': {'type': 'object', **schema},
        }})
    return result


def _invalid_constant(_):
    raise ValueError('Non-JSON numeric literal')


_SESSION_ID = r'[0-9]+(?: \(in use\))?'
_SESSION_GROUP = rf'(?:running|exited; poll to collect) {_SESSION_ID}(?:, ?{_SESSION_ID})*'
_COMMAND_STATUS = re.compile(rf'<command_sessions>(?:none|{_SESSION_GROUP}(?: \| {_SESSION_GROUP})*)</command_sessions>')


def is_status_text(value) -> bool:
    return isinstance(value, str) and _COMMAND_STATUS.fullmatch(value.strip()) is not None


def _command_status(item: dict) -> bool:
    if item.get('role') != 'developer':
        return False
    value = item.get('content')
    if isinstance(value, list):
        if len(value) != 1 or not isinstance(value[0], dict) or value[0].get('type') != 'input_text':
            return False
        value = value[0].get('text')
    return is_status_text(value)


def _history(items, names: ToolNames, completed) -> tuple[list[dict], str | None, set[int]]:
    if isinstance(items, str):
        items = [{'role': 'user', 'content': items}]
    if not isinstance(items, list):
        _fail('input', 'A string or complete input history is required')
    messages = []
    unfinished = set()
    seen, pending = set(), set()
    tail_result = None
    for i, item in enumerate(items):
        path = f'input[{i}]'
        if not isinstance(item, dict):
            _fail(path, 'Expected a message or tool item')
        kind = item.get('type', 'message')
        if kind == 'reasoning':
            continue  # never pass hidden reasoning or encrypted blobs to Chat
        if kind == 'function_call_output':
            cid = _identifier(item.get('call_id'), path + '.call_id')
            if cid not in pending:
                _fail(path + '.call_id', 'Лишний или повторный результат. Проверьте порядок истории.', 'invalid_tool_call_id')
            pending.remove(cid)
            tail_result = cid
            messages.append({'role': 'tool', 'tool_call_id': cid,
                             'content': _content(item.get('output'), path + '.output')})
        elif kind == 'function_call':
            cid = _identifier(item.get('call_id'), path + '.call_id')
            if cid in seen or (pending and messages[-1]['role'] == 'tool'):
                _fail(path + '.call_id', 'Вызов повторяется или смешан с другой группой.', 'invalid_tool_call_id')
            ns = item.get('namespace')
            if ns is not None:
                ns = _identifier(ns, path + '.namespace')
            name = _identifier(item.get('name'), path + '.name')
            alias = _chat_name(ns, name)
            # A completed call can outlive its tool definition. It still has to
            # match the ledger in full and never registers a callable tool.
            if names.get(alias) != (ns, name) and not completed(cid):
                _fail(path + '.name', 'Верните прежний список инструментов для завершения вызова.', 'unsupported_tool')
            args = item.get('arguments')
            try:
                if not isinstance(args, str) or not isinstance(json.loads(args, parse_constant=_invalid_constant), dict):
                    raise ValueError
            except (ValueError, RecursionError):
                _fail(path + '.arguments', 'Expected a JSON-encoded object', 'invalid_tool_arguments')
            if not pending:
                messages.append({'role': 'assistant', 'content': None, 'tool_calls': []})
            messages[-1]['tool_calls'].append({'type': 'function', 'id': cid,
                                                'function': {'name': alias, 'arguments': args}})
            seen.add(cid)
            pending.add(cid)
        elif kind == 'message':
            if pending:
                _fail(path, 'Пропущен результат инструмента. Проверьте уже выполненные действия.', 'missing_tool_output')
            # Codex can append process status after the last result. Preserve
            # the notice in the transcript and its digest, just like any other
            # developer message. It does not start a new turn.
            notice = _command_status(item)
            if not notice:
                tail_result = None
            role = item.get('role')
            if role not in ('system', 'developer', 'user', 'assistant'):
                _fail(path + '.role', 'Unsupported message role')
            messages.append({'role': 'system' if role == 'developer' and not notice else role,
                             'content': _content(item.get('content'), path + '.content')})
        else:
            _fail(path + '.type', 'Unsupported input item', 'unsupported_input')
        if (item.get('status') not in (None, 'completed')
                or item.get('phase') not in (None, 'final_answer')):
            unfinished.add(len(messages) - 1)
    if pending:
        _fail('input', 'Пропущен результат инструмента. Проверьте уже выполненные действия.', 'missing_tool_output')
    if not any(m['role'] == 'user' for m in messages):
        _fail('input', 'A full history with a user message is required')
    return messages, tail_result, unfinished


def convert(body: dict, *, completed=lambda _: False) -> tuple[ChatCompletionRequest, ToolNames]:
    """Return Chat input and wire-name → (namespace, original name) mapping."""
    if not isinstance(body, dict):
        _fail('body', 'Expected a JSON object')
    for field in ('previous_response_id', 'conversation'):
        if body.get(field) is not None:
            _fail(field, 'Send full history in input instead', 'unsupported_parameter')
    for flag in ('store', 'background'):
        if body.get(flag, False) is not False:
            _fail(flag, 'Only stateless foreground requests are supported', 'unsupported_parameter')
    if not isinstance(body.get('stream', False), bool):
        _fail('stream', 'Expected true or false')
    require_text_format(body, responses=True)
    reasoning = body.get('reasoning')
    if reasoning is not None and not isinstance(reasoning, dict):
        _fail('reasoning', 'Expected an object')
    names: ToolNames = {}
    tools = _tools(body['tools'] if body.get('tools') is not None else [], names)
    choice = body.get('tool_choice')
    if choice not in (None, 'auto', 'none'):
        if isinstance(choice, dict) and choice.get('type') != 'function':
            _unsupported(choice, 'tool_choice')
        _fail('tool_choice', 'Only auto and none are supported', 'unsupported_tool_choice')
    parallel = body.get('parallel_tool_calls', True)
    if not isinstance(parallel, bool) or (not parallel and tools and choice != 'none'):
        _fail('parallel_tool_calls', 'Serial-only tool calls are not supported', 'unsupported_parameter')
    messages, tail_result, unfinished = _history(body.get('input'), names, completed)
    if body.get('instructions') is not None:
        if not isinstance(body['instructions'], str):
            _fail('instructions', 'Expected text')
        messages.insert(0, {'role': 'system', 'content': body['instructions']})
    if choice == 'none':
        if tail_result is not None:
            _fail('tool_choice', 'Cannot disable tools during a pending call', 'unsupported_tool_choice')
        tools, names = [], {}
    # Deliberately allowlist fields: workdir, metadata and client secrets never
    # reach the CLI. The router validates access to the model and effort.
    try:
        req = ChatCompletionRequest(model=body.get('model'), stream=body.get('stream', False),
                                    messages=messages, tools=tools or None, tool_choice=choice,
                                    reasoning_effort=(reasoning or {}).get('effort'))
    except ValidationError:
        _fail('body', 'Invalid chat request fields')
    req._has_instructions = body.get('instructions') is not None
    req._tail_result = tail_result
    # Only strictly parsed command notices retain the developer role above.
    for i, msg in enumerate(req.messages):
        msg._command_status = msg.role == 'developer'
        msg._history_final = i - int(req._has_instructions) not in unfinished
    return req, names
