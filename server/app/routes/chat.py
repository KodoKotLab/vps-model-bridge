"""Chat Completions, shared with the Responses event translator."""
import asyncio
from contextlib import aclosing
import json
import time
from uuid import uuid4

import anyio
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import ValidationError
from starlette.requests import ClientDisconnect

from app import cli
from app.config import LEVELS
from app.errors import HEADERS, OpenAIError
from app.openai_models import ChatCompletionRequest, require_text_format

router = APIRouter()
BODY_LIMIT = 16 * 1024 * 1024


class EventStream(StreamingResponse):
    """Release resources even if the client disconnects before the first byte."""

    def __init__(self, source, release=None):
        super().__init__(source, media_type="text/event-stream", headers=HEADERS)
        self.release = release

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                with anyio.CancelScope(shield=True):
                    await self.body_iterator.aclose()
            finally:
                if self.release:
                    self.release()


class Disconnected(Response):
    """The ASGI server already reported a closed connection. Do not send a reply."""

    async def __call__(self, scope, receive, send):
        return


async def collect_json(request, collect, *args):
    """Watch for disconnects only after read_body has consumed the entire body."""
    async def listen(cancel):
        try:
            while (await request.receive())["type"] != "http.disconnect":
                await asyncio.sleep(0)
        except OSError:
            pass  # The connection has already closed.
        cancel.cancel()

    # Keep generation in this task so cancellation unwinds each aclosing()
    # and the CLI's shielded shutdown before we release the request.
    with anyio.CancelScope() as generation:
        listener = asyncio.create_task(listen(generation))
        try:
            # A disconnect may already be queued behind the final body chunk.
            await anyio.lowlevel.checkpoint()
            return await collect(*args)
        finally:
            listener.cancel()
            with anyio.CancelScope(shield=True):
                await asyncio.wait({listener})
            if not listener.cancelled():
                listener.result()
    return Disconnected(status_code=499)


async def read_body(request):
    payload = bytearray()
    try:
        async for chunk in request.stream():
            if len(payload) + len(chunk) > BODY_LIMIT:
                raise OpenAIError("Input is too large", status_code=413)
            payload.extend(chunk)
    except (ClientDisconnect, OSError):
        # Only a complete JSON object can reach either route.
        return None
    try:
        body = json.loads(payload)
        if isinstance(body, dict):
            json.dumps(body, allow_nan=False, ensure_ascii=False).encode()
            return body
    except (ValueError, RecursionError):
        pass
    raise OpenAIError("Expected a JSON object")


def parse(body, settings):
    if body.get("model") not in settings.chat_models:
        raise OpenAIError("Model unavailable", code="model_not_found", param="model")
    # Missing and null both select one choice. JSON booleans are not counts.
    count = body.get("n")
    if count is not None and (type(count) is not int or count != 1):
        raise OpenAIError("Only one response is supported", param="n")
    require_text_format(body, responses=False)
    try:
        req = ChatCompletionRequest.model_validate(body)
    except (ValidationError, RecursionError):
        raise OpenAIError("Check text messages and function definitions") from None
    for index, tool in enumerate(body.get("tools") or []):
        strict = tool["function"].get("strict")
        if strict is not None and strict is not False:
            raise OpenAIError("Strict tool validation is not supported", code="unsupported_tool",
                              param=f"tools[{index}].function.strict")
    parallel = body.get("parallel_tool_calls", True)
    if not isinstance(parallel, bool) or (not parallel and req.tools and req.tool_choice != "none"):
        raise OpenAIError("Serial-only tool calls are not supported", code="unsupported_parameter",
                          param="parallel_tool_calls")
    if req.effort == "none":
        req.effort = None
    if req.effort is not None and req.effort not in LEVELS:
        raise OpenAIError("Unknown effort", code="unsupported_reasoning_effort")
    if req.tool_choice == "none":
        req.tools = None
    options = body.get("stream_options")
    req.include_usage = isinstance(options, dict) and options.get("include_usage") is True
    return req


def call_item(call):
    return {"id": call.id, "type": "function",
            "function": {"name": call.name, "arguments": call.arguments}}


def envelope(req, stream):
    return {"id": "chatcmpl-" + uuid4().hex, "created": int(time.time()),
            "object": "chat.completion.chunk" if stream else "chat.completion",
            "model": req.model}


async def output(settings, req):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + settings.timeout
    try:
        async with aclosing(cli.generate(settings, req)) as source:
            while True:
                # The same task also writes SSE to the client. Never cancel it
                # while suspended at yield. Keep one deadline across all reads.
                if loop.time() >= deadline:
                    raise TimeoutError
                async with asyncio.timeout_at(deadline):
                    part = await anext(source, None)
                # A disconnect can arrive while the CLI is in shielded cleanup.
                await anyio.lowlevel.checkpoint_if_cancelled()
                if part is None:
                    return
                if isinstance(part, str):
                    # JSON escapes can decode to lone surrogates. Reject them here
                    # while both JSON and SSE can still report a CLI error.
                    part.encode("utf-8")
                yield part
                if isinstance(part, cli.End):
                    return
    except TimeoutError:
        raise OpenAIError("CLI timed out", code="timeout", status_code=504) from None
    except UnicodeError:
        raise OpenAIError("Invalid text from CLI", status_code=502, code="server_error",
                          type="upstream_error") from None
    except cli.UpstreamFailure as error:
        code = str(error)
        raise OpenAIError("CLI request failed", status_code=429 if code == "rate_limit_exceeded" else 502,
                          code=code, type="upstream_error") from None
    except Exception:
        raise OpenAIError("CLI unavailable", code="server_error", status_code=502) from None


def sse(data):
    return "data: " + json.dumps(data, ensure_ascii=False, allow_nan=False) + "\n\n"


async def stream(settings, req):
    header = envelope(req, True)

    def chunk(delta, reason=None):
        return sse({**header, "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]})

    yield chunk({"role": "assistant"})
    calls = 0
    try:
        async with aclosing(output(settings, req)) as source:
            async for event in source:
                if isinstance(event, str):
                    yield chunk({"content": event})
                elif isinstance(event, cli.ToolCall):
                    yield chunk({"tool_calls": [{"index": calls, **call_item(event)}]})
                    calls += 1
                elif isinstance(event, cli.End):
                    yield chunk({}, event.reason)
                    if req.include_usage:
                        yield sse({**header, "choices": [], "usage": event.usage})
    except OpenAIError as error:
        yield sse({"error": error.error})
    yield "data: [DONE]\n\n"


async def chat_completions(req, request):
    settings = request.app.state.settings
    if req.stream:
        return EventStream(stream(settings, req))
    return await collect_json(request, chat_json, settings, req)


async def chat_json(settings, req):
    text, calls = [], []
    async with aclosing(output(settings, req)) as source:
        async for part in source:
            if isinstance(part, str):
                text.append(part)
            elif isinstance(part, cli.ToolCall):
                calls.append(call_item(part))
            elif isinstance(part, cli.End):
                message = {"role": "assistant", "content": "".join(text) or None}
                if calls:
                    message["tool_calls"] = calls
                return JSONResponse({
                    **envelope(req, False),
                    "choices": [{"index": 0, "message": message, "finish_reason": part.reason}],
                    "usage": part.usage,
                }, headers=HEADERS)
    raise OpenAIError("CLI disconnected", status_code=502, code="upstream_disconnected")


@router.post("/v1/chat/completions")
async def chat(request: Request):
    body = await read_body(request)
    if body is None:
        return Disconnected(status_code=499)
    return await chat_completions(parse(body, request.app.state.settings), request)
