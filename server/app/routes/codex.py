"""Multimodal Responses adapter. Reuse the in-process Chat handler, not a second CLI."""
import json
from contextlib import aclosing

import anyio
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app import images
from app.codex_input import convert
from app.codex_output import events
from app.errors import HEADERS, OpenAIError
from app.ledger import for_model
from app.routes import chat, models

router = APIRouter()
EFFORTS = {'low':'Низкое', 'medium':'Среднее', 'high': 'Высокое', 'xhigh': 'Очень высокое', 'max': 'Максимальное'}


def catalog(request):
    settings = request.app.state.settings
    if not settings.api_key:
        raise OpenAIError('Authentication required', status_code=401, code='invalid_api_key')
    aliases = (
        ('sonnet', 'Sonnet', settings.codex_sonnet_efforts),
        ('opus', 'Opus', settings.codex_opus_efforts),
        ('haiku', 'Haiku', settings.codex_haiku_efforts),
        ('fable', 'Fable', settings.codex_fable_efforts),
    )
    result = []
    for priority, (slug, label, setting) in enumerate(aliases, start=1):
        if slug not in models._MODEL_IDS or not setting.strip():
            continue
        if setting.strip() == 'none':
            enabled = set()
        else:
            enabled = {s.strip() for s in setting.split(',') if s.strip()}
            if not enabled or not enabled.issubset(EFFORTS):
                continue
        result.append(model_info(slug, label, priority, enabled))
    return result


def model_info(slug, label, priority, enabled):
    levels = [dict(effort=k, description=v) for k, v in EFFORTS.items() if k in enabled]
    default = 'high' if 'high' in enabled else (levels[0]['effort'] if levels else None)
    return dict(
        slug=slug, display_name=f'Claude {label}', description=f'VPS Model Bridge · {label}',
        model_messages={'instructions_template': 'Help with the requested task. Only use tools provided by the client.'},
        default_reasoning_level=default, supported_reasoning_levels=levels,
        shell_type='unified_exec', visibility='list', supported_in_api=True, priority=priority,
        supports_reasoning_summary_parameter=False, support_verbosity=False,
        truncation_policy={'mode': 'bytes', 'limit': 10000}, experimental_supported_tools=[],
        input_modalities=['text', 'image'], supports_reasoning_effort_updates=False)


@router.get('/v1/codex/models')
async def list_models(request: Request):
    return JSONResponse({'models': catalog(request)}, headers=HEADERS)


def parse(body, allowed, ledger):
    if not isinstance(body, dict):
        raise OpenAIError('Expected JSON object', code='invalid_request')
    selected = next((m for m in allowed if m['slug'] == body.get('model')), None)
    if selected is None:
        raise OpenAIError('Model unavailable', code='model_not_found', param='model')
    reasoning = body.get('reasoning')
    if reasoning is not None and not isinstance(reasoning, dict):
        raise OpenAIError('Expected reasoning object', param='reasoning')
    effort = (reasoning or {}).get('effort')
    levels = [x['effort'] for x in selected['supported_reasoning_levels']]
    # Desktop serializes a non-reasoning model's empty selector as "none".
    # Claude Code expects no --effort argument in that case.
    if not levels and effort == 'none':
        effort = None
    if effort is not None and effort not in levels:
        raise OpenAIError('Unsupported effort', code='unsupported_reasoning_effort', param='reasoning.effort')
    for key in ('stream','store'):
        if not isinstance(body.get(key,False), bool) or (key=='store' and body.get(key)):
            raise OpenAIError('Use boolean stream and store=false', param=key, code='invalid_request')
    req, names = convert(body, completed=ledger.historical)
    req.effort = effort
    req.stream = True
    req.include_usage = True
    return req, names


def continuation_fits(body, output):
    """Check that replaying these exact items with empty results is possible."""
    results = [dict(type='function_call_output', call_id=item['call_id'], output='')
               for item in output if item['type'] == 'function_call']
    if not results:
        return True
    history = body['input']
    if isinstance(history, str):
        history = [dict(role='user', content=history)]
    followup = dict(body, input=[*history, *output, *results])
    return chat.fits_body(followup)


class TurnResponse(JSONResponse):
    """Keep ledger entries pinned through the last ASGI send, including JSON."""

    def __init__(self, content, ledger, transaction):
        super().__init__(content, headers=HEADERS)
        self.ledger = ledger
        self.transaction = transaction

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.ledger.release(self.transaction)


async def relay(source, req, names, ledger, transaction, *, body=None, release_on_close=True):
    def commit(output):
        # A length-limited reply consumes its inputs but issues no unfinished calls.
        if body is not None and not continuation_fits(body, output):
            return False
        return ledger.finish(transaction, output, names)

    try:
        available = ledger.limit - len(transaction.history)
        async with aclosing(events(source, req.model, names, issued=ledger.calls,
                                   before_done=commit, max_calls=available)) as stream:
            async for event in stream:
                yield event
    finally:
        if release_on_close:
            ledger.release(transaction)
        with anyio.CancelScope(shield=True):
            await source.aclose()


async def encode(stream):
    async with aclosing(stream):
        async for event in stream:
            yield 'event: {}\ndata: {}\n\n'.format(event['type'], json.dumps(event, ensure_ascii=False))


@router.post('/v1/responses')
async def responses(request: Request):
    allowed = catalog(request)
    ledger = request.app.state.codex_calls
    try:
        body = await chat.read_body(request)
        if body is None:
            return chat.Disconnected(status_code=499)
        req, names = parse(body, allowed, ledger)
        await images.validate_attachments(req, request.app.state.image_limiter)
        transaction = ledger.accept(req)
    except (ValueError, KeyError, TypeError, RecursionError, IndexError):
        raise OpenAIError('Malformed Responses input', code='invalid_request', param='input') from None
    try:
        upstream = await chat.chat_completions(for_model(req, transaction), request)
    except BaseException:
        ledger.release(transaction)
        raise
    streaming = body.get('stream', False)
    stream = relay(upstream.body_iterator, req, names, ledger, transaction,
                   body=body, release_on_close=streaming)
    if streaming:
        return chat.EventStream(encode(stream), release=lambda: ledger.release(transaction))
    response = None
    try:
        response = await chat.collect_json(request, response_json, stream, ledger, transaction)
        return response
    finally:
        # Only a successfully built JSON response owns the final release.
        if not isinstance(response, TurnResponse):
            ledger.release(transaction)


async def response_json(stream, ledger, transaction):
    async with aclosing(stream):
        async for event in stream:
            if event['type'] == 'response.failed':
                code = event['response']['error']['code']
                status = {'timeout':504, 'rate_limit_exceeded':429, 'ledger_unavailable':503,
                          'recovery_repeat':409}.get(code,502)
                raise OpenAIError(event['response']['error']['message'], status_code=status,
                                  type='upstream_error', code=code)
            if event['type'] in ('response.completed','response.incomplete'):
                return TurnResponse(event['response'], ledger, transaction)
    raise OpenAIError('Missing terminal event', status_code=502, code='upstream_disconnected')
