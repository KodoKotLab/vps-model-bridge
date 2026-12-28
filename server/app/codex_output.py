"""Translate one Chat Completions SSE stream to Codex Responses events."""

import codecs
import json
import re
import time
from collections.abc import AsyncIterable, AsyncIterator
from dataclasses import dataclass, field
from itertools import count
from uuid import uuid4

from app.call_store import StoreError
from app.ledger import RecoveryRepeat, UNAVAILABLE
from app.openai_models import serialize_arguments

Source = AsyncIterable[str | bytes]
Names = dict[str, tuple[str | None, str]]


class _Failure(Exception):
    """Only public, fixed error codes may cross the protocol boundary."""


_MESSAGES = {
    'timeout': 'Upstream timed out.',
    'rate_limit_exceeded': 'Upstream rate limit exceeded.',
    'content_filter': 'Output rejected by content filter.',
    'invalid_tool_call': 'Invalid upstream function call.',
    'upstream_disconnected': 'Upstream stream ended prematurely.',
    'server_error': 'Invalid or failed upstream response.',
    'ledger_unavailable': UNAVAILABLE,
    'recovery_repeat': ('Остановлен повтор действия из восстановленной истории. '
                        'Проверьте его результат. Для намеренного повтора откройте новый чат.'),
}


def _failure(error):
    if isinstance(error, dict):
        for key in ('code', 'type', 'status', 'status_code'):
            value = error.get(key)
            if value in ('rate_limit_exceeded', 'rate_limit_error', 429, '429'):
                return 'rate_limit_exceeded'
            if value in ('invalid_tool_call', 'upstream_disconnected'):
                return value
            if value in ('timeout', 'timeout_error', 'upstream_timeout', 504, '504'):
                return 'timeout'
            if value in ('content_filter', 'content_policy_violation'):
                return 'content_filter'
    return 'server_error'


async def _frames(source):
    """Parse SSE records, not HTTP chunks. CR, LF and CRLF are all legal."""
    decoder = codecs.getincrementaldecoder('utf-8-sig')()
    fields = []
    line = []
    cr = False
    async for chunk in source:
        text = decoder.decode(chunk.encode() if isinstance(chunk, str) else chunk)
        if not text:
            continue
        if cr and text.startswith('\n'):
            text = text[1:]
        cr = text.endswith('\r')
        parts = re.split(r'\r\n|\r|\n', text)
        for part in parts[:-1]:
            line.append(part)
            complete = ''.join(line)
            line.clear()
            if complete.startswith('data:'):
                fields.append(complete[5:].removeprefix(' '))
            elif complete == 'data':
                fields.append('')
            elif not complete and fields:
                yield '\n'.join(fields)
                fields.clear()
        line.append(parts[-1])
    decoder.decode(b'', final=True)


def _usage(value):
    keys = ('prompt_tokens', 'completion_tokens', 'total_tokens')
    if isinstance(value, dict) and all(type(value.get(k)) is int and value[k] >= 0 for k in keys):
        return dict(input_tokens=value['prompt_tokens'], output_tokens=value['completion_tokens'],
                    total_tokens=value['total_tokens'])


def _invalid_constant(_):
    raise ValueError('not JSON')


@dataclass
class _Call:
    call_id: str = ''
    name: str = ''
    args: list[str] = field(default_factory=list)
    index: int | None = None

    def update(self, fragment, names, items):
        fn = fragment.get('function', {})
        if fragment.get('type', 'function') != 'function' or not isinstance(fn, dict):
            raise _Failure('invalid_tool_call')
        call_id = fragment.get('id') or ''
        name = fn.get('name') or ''
        args = fn.get('arguments', '')
        if not all(isinstance(s, str) for s in (call_id, name, args)):
            raise _Failure('invalid_tool_call')
        if call_id and self.call_id and self.call_id != call_id:
            raise _Failure('invalid_tool_call')
        self.call_id = call_id or self.call_id
        if name and self.name != name:
            if self.index is not None:
                raise _Failure('invalid_tool_call')
            self.name += name
        if args:
            self.args.append(args)
        if self.index is None:
            if not self.call_id or self.name not in names:
                return
            if any(item.get('call_id') == self.call_id for item in items):
                raise _Failure('invalid_tool_call')
            namespace, original = names[self.name]
            self.index = len(items)
            item = dict(type='function_call', id='fc_' + uuid4().hex, call_id=self.call_id,
                        name=original, status='in_progress', arguments='')
            if namespace is not None:
                item['namespace'] = namespace
            items.append(item)
            yield dict(type='response.output_item.added', output_index=self.index, item=item)
            args = ''.join(self.args)
        if args:
            yield dict(type='response.function_call_arguments.delta', output_index=self.index,
                       item_id=items[self.index]['id'], delta=args)

    def validate(self):
        try:
            serialize_arguments(json.loads(''.join(self.args), parse_constant=_invalid_constant))
        except (ValueError, RecursionError):
            raise _Failure('invalid_tool_call') from None
        if self.index is None:
            raise _Failure('invalid_tool_call')


async def events(source: Source, model: str, names: Names, *, issued=(),
                 before_done=None, max_calls: int | None = None) -> AsyncIterator[dict]:
    """Emit immutable snapshots. Never release an executable done item on failure."""
    seq = count()
    base = dict(id='resp_' + uuid4().hex, object='response', created_at=int(time.time()), model=model)
    iterator = aiter(source)
    items = []
    calls = {}
    text = []
    coords = None
    reason = usage = error = None

    def event(type, **data):
        return dict(type=type, sequence_number=next(seq), **data)

    def failed(code):
        return event('response.failed', response=dict(base, status='failed', output=[],
                     error=dict(code=code, message=_MESSAGES[code])))

    try:
        try:
            for kind in ('created', 'in_progress'):
                yield event('response.' + kind, response=dict(base, status='in_progress', output=[]))
            async for payload in _frames(iterator):
                if payload.strip() == '[DONE]':
                    break
                frame = json.loads(payload)
                if 'error' in frame:
                    raise _Failure(_failure(frame['error']))
                usage = _usage(frame.get('usage')) or usage
                choices = frame['choices']
                if choices == []:
                    continue  # optional usage trailer
                if reason is not None or len(choices) != 1 or choices[0].get('index', 0) != 0:
                    raise _Failure('server_error')
                choice = choices[0]
                delta = choice.get('delta', {})
                reason = choice.get('finish_reason')
                if delta.get('refusal') or reason == 'content_filter':
                    raise _Failure('content_filter')
                value = delta.get('content')
                if value is not None and not isinstance(value, str):
                    raise _Failure('server_error')
                if value:
                    if coords is None:
                        item = dict(id='msg_' + uuid4().hex, type='message', role='assistant',
                                    status='in_progress', content=[])
                        coords = dict(item_id=item['id'], output_index=len(items), content_index=0)
                        items.append(item)
                        yield event('response.output_item.added', output_index=coords['output_index'], item=item)
                        yield event('response.content_part.added', **coords,
                                    part=dict(type='output_text', text='', annotations=[]))
                    text.append(value)
                    yield event('response.output_text.delta', **coords, delta=value)
                for fragment in delta.get('tool_calls') or []:
                    idx = fragment.get('index')
                    if type(idx) is not int or idx < 0:
                        raise _Failure('invalid_tool_call')
                    # Count distinct calls, not argument fragments. Reject an oversized
                    # batch before the ledger commit or any executable done event.
                    if max_calls is not None and idx not in calls and len(calls) >= max_calls:
                        raise _Failure('invalid_tool_call')
                    call = calls.setdefault(idx, _Call())
                    for part in call.update(fragment, names, items):
                        yield event(**part)
            else:
                raise _Failure('upstream_disconnected')
        finally:
            close = getattr(iterator, 'aclose', None)
            if close:
                await close()
        if not reason:
            raise _Failure('upstream_disconnected')
        if reason not in ('length', 'stop', 'tool_calls'):
            raise _Failure('server_error')
        if reason != 'length':
            if reason == 'tool_calls' and not calls:
                raise _Failure('invalid_tool_call')
            for call in calls.values():
                call.validate()
                if call.call_id in issued:
                    raise _Failure('invalid_tool_call')
    except _Failure as exc:
        error = exc.args[0]
    except TimeoutError:
        error = 'timeout'
    except ConnectionError:
        error = 'upstream_disconnected'
    except Exception:
        error = 'server_error'

    if error:
        yield failed(error)
        return

    status = 'incomplete' if reason == 'length' else 'completed'
    final = dict(base, status=status, output=[])
    if usage is not None:
        final['usage'] = usage
    if status == 'incomplete':
        final['incomplete_details'] = {'reason': 'max_output_tokens'}
    arguments = {call.index: ''.join(call.args) for call in calls.values()}
    completed_events = []
    for i, item in enumerate(items):
        if item['type'] == 'message':
            part = dict(type='output_text', text=''.join(text), annotations=[])
            completed_events.append(dict(type='response.output_text.done', **coords, text=part['text']))
            completed_events.append(dict(type='response.content_part.done', **coords, part=part))
            done = dict(item, status=status, content=[part])
        elif status == 'incomplete':
            # Codex may execute a function as soon as it sees output_item.done.
            continue
        else:
            done = dict(item, status=status, arguments=arguments[i])
            completed_events.append(dict(type='response.function_call_arguments.done', item_id=item['id'],
                                          output_index=i, arguments=arguments[i], name=item['name']))
        final['output'].append(done)
        completed_events.append(dict(type='response.output_item.done', output_index=i, item=done))
    # A client may act on the first done item and disconnect immediately.
    # Register the entire validated batch before exposing any executable item.
    try:
        if before_done is not None and before_done(final['output']) is False:
            yield failed('invalid_tool_call')
            return
    except RecoveryRepeat:
        yield failed('recovery_repeat')
        return
    except StoreError:
        yield failed('ledger_unavailable')
        return
    for completed in completed_events:
        yield event(**completed)
    yield event('response.' + status, response=final)


async def collect(source: Source, model: str, names: Names) -> dict:
    """The non-streaming response is exactly the terminal event's response."""
    async for part in events(source, model, names):
        if part['type'] in ('response.completed', 'response.incomplete', 'response.failed'):
            return part['response']
    raise RuntimeError('missing terminal event')
