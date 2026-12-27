"""Synthetic fixtures only. No account or real CLI is required."""
import base64
import io
import json
import secrets

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from app import cli, images
from app.config import Settings
from app.main import create_app

CHAT = "/v1/chat/completions"
RESPONSES = "/v1/responses"


def picture(fmt="PNG", color="blue", size=(13, 9)):
    output = io.BytesIO()
    with Image.new("RGB", size, color) as image:
        image.save(output, format=fmt)
    return encode(fmt.lower(), output.getvalue())


def encode(mime, data):
    return "data:image/" + mime + ";base64," + base64.b64encode(data).decode()


def parts(path, url):
    if path == RESPONSES:
        return {"type": "input_image", "image_url": url, "detail": "original"}
    return {"type": "image_url", "image_url": {"url": url, "detail": "high"}}


def body(path, *urls, role="user", stream=False):
    key = "input" if path == RESPONSES else "messages"
    return {"model": "sonnet", "stream": stream,
            key: [{"role": role, "content": [parts(path, url) for url in urls]}]}


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    transcripts = []

    async def frames(settings, req):
        transcripts.append(json.loads(cli.transcript(req))["message"]["content"])
        if req.tools and req.messages[-1].role == "user":
            call = {"type": "tool_use", "name": cli.PREFIX + "see", "id": "request", "input": {}}
            yield json.dumps({"type": "assistant", "message": {"content": [call]}})
            yield json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True})
            yield 1
        else:
            yield json.dumps({"type": "result", "subtype": "success", "result": "ok"})
            yield 0

    monkeypatch.setattr(cli, "lines", frames)
    settings = Settings(workdir=tmp_path, api_key=secrets.token_urlsafe(34))
    with TestClient(create_app(settings), headers={"Authorization": "Bearer " + settings.api_key}) as client:
        yield client, transcripts


def test_catalog(gateway):
    api, _ = gateway
    models = api.get("/v1/codex/models").json()["models"]
    assert models and all(m["input_modalities"] == ["text", "image"] for m in models)


@pytest.mark.parametrize("path", [CHAT, RESPONSES])
@pytest.mark.parametrize("stream", [False, True])
def test_three_formats_and_order(gateway, path, stream):
    api, sent = gateway
    urls = [picture(f) for f in ("PNG", "JPEG", "WEBP")]
    data = body(path, *urls, stream=stream)
    row = data["input" if path == RESPONSES else "messages"][0]
    row["content"].insert(1, {"type": "input_text" if path == RESPONSES else "text", "text": "Кот"})
    response = api.post(path, json=data)
    assert response.status_code == 200 and "ok" in response.text
    blocks, = sent
    assert [b["type"] for b in blocks] == ["text", "image", "image", "image"]
    assert json.loads(blocks[0]["text"])["content"] == [
        {"type": "image", "index": 1}, {"type": "text", "text": "Кот"},
        {"type": "image", "index": 2}, {"type": "image", "index": 3}]
    for block, url in zip(blocks[1:], urls, strict=True):
        src = block["source"]
        assert src["type"] == "base64"
        assert "data:" + src["media_type"] + ";base64," + src["data"] == url
        assert src["data"] not in blocks[0]["text"] and src["data"] not in response.text


@pytest.mark.parametrize("path", [CHAT, RESPONSES])
@pytest.mark.parametrize("stream", [False, True])
def test_image_only_and_tool_history(gateway, path, stream):
    api, sent = gateway
    original, result = picture(), picture("JPEG", "red")
    data = body(path, original)
    tool = {"name": "see"}
    data["tools"] = [{"type": "function", **(tool if path == RESPONSES else {"function": tool})}]
    reply = api.post(path, json=data).json()
    output = [parts(path, result)]
    if path == RESPONSES:
        call, = reply["output"]
        data["input"] += [call, {"type": "function_call_output", "call_id": call["call_id"], "output": output}]
    else:
        msg = reply["choices"][0]["message"]
        data["messages"] += [msg, {"role": "tool", "tool_call_id": msg["tool_calls"][0]["id"], "content": output}]
    answer = api.post(path, json=data | {"stream": stream})
    assert answer.status_code == 200 and "ok" in answer.text
    assert [b["source"]["data"] for b in sent[-1] if b["type"] == "image"] == [
        url.split(",")[1] for url in (original, result)]
    assert '"role": "tool"' in sent[-1][-2]["text"]
    if path == RESPONSES:
        # Continuing a completed call binds the image bytes, not just its type.
        data["input"] += [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "next"}]
        data["model"] = "haiku"
        assert api.post(path, json=data).status_code == 200
        output[0] = parts(path, picture("JPEG", "green"))
        assert api.post(path, json=data).status_code == 400
        output[0] = parts(path, result)
        data["input"][0]["content"] = [parts(path, picture("PNG", "red"))]
        assert api.post(path, json=data).status_code == 400
        assert len(sent) == 3


@pytest.mark.parametrize("path", [CHAT, RESPONSES])
@pytest.mark.parametrize("stream", [False, True])
def test_reject_before_cli_and_stream(gateway, path, stream):
    api, sent = gateway
    raw = base64.b64decode(picture().split(",")[1])
    wrong = ["https://example.invalid/private", "file:///example", "data:image/png;base64,!",
             "data:image/png;base64,", "data:image/png;base64,x", encode("png", b"private"),
             encode("jpeg", raw), encode("gif", raw), encode("png", raw[:-5]),
             encode("png", raw[:46] + bytes([raw[46] ^ 1]) + raw[47:])]
    for url in wrong:
        r = api.post(path, json=body(path, picture(), url, stream=stream))
        assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_image"
        assert "private" not in r.text and url not in r.text
    for role in ("system", "developer", "assistant"):
        data = body(path, picture(), role=role, stream=stream)
        data["input" if path == RESPONSES else "messages"].append({"role": "user", "content": "ok"})
        assert api.post(path, json=data).status_code == 400
    assert not sent and not api.app.state.codex_calls._active


@pytest.mark.parametrize("path", [CHAT, RESPONSES])
def test_attachment_budgets(gateway, path, monkeypatch):
    api, sent = gateway
    a = picture()
    size = len(base64.b64decode(a.split(",")[1]))
    for key, limit in (("MAX_BYTES", size - 1), ("MAX_SIDE", 12), ("MAX_PIXELS", 116),
                       ("MAX_TOTAL_PIXELS", 233), ("MAX_IMAGES", 1)):
        with monkeypatch.context() as patch:
            patch.setattr(images, key, limit)
            denied = api.post(path, json=body(path, a, a, stream=True))
            assert denied.status_code == 413 and denied.json()["error"]["code"] == "image_too_large"
    assert not sent
    monkeypatch.setattr(images, "MAX_BYTES", size)
    monkeypatch.setattr(images, "MAX_TOTAL_PIXELS", 234)
    assert api.post(path, json=body(path, a, a)).status_code == 200


@pytest.mark.parametrize("fmt", ["PNG", "WEBP"])
def test_no_animations(gateway, fmt):
    api, sent = gateway
    out = io.BytesIO()
    with Image.new("RGB", (10, 10), "blue") as first, Image.new("RGB", (10, 10), "red") as other:
        first.save(out, format=fmt, save_all=True, append_images=[other], duration=100)
    assert api.post(CHAT, json=body(CHAT, encode(fmt.lower(), out.getvalue()))).status_code == 400
    assert not sent


@pytest.mark.parametrize("progressive", [False, True])
@pytest.mark.parametrize("path", [CHAT, RESPONSES])
@pytest.mark.parametrize("stream", [False, True])
def test_jpeg_without_scan_data(gateway, progressive, path, stream):
    api, sent = gateway
    buf = io.BytesIO()
    with Image.new("RGB", (100, 100), "red") as im:
        im.save(buf, "JPEG", progressive=progressive)
    raw = buf.getvalue()
    sos = raw.index(b"\xff\xda")
    scan = sos + 2 + int.from_bytes(raw[sos + 2:sos + 4], "big")
    # Include marker-like bytes in a comment so searching for the first SOS is insufficient.
    comment = b"\xff\xfe\x00\x08\xff\xda\x00\x02xy"
    valid = raw[:2] + comment + raw[2:]
    broken = raw[:2] + comment + raw[2:scan] + b"\xff\xd9"
    cases = [raw[:scan] + b"\xff\xd9", broken]
    if progressive:
        last = raw.rindex(b"\xff\xda")
        end = last + 2 + int.from_bytes(raw[last + 2:last + 4], "big")
        cases.append(raw[:end] + b"\xff\xd9")
    for data in cases:
        r = api.post(path, json=body(path, encode("jpeg", data), stream=stream))
        assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_image"
    assert not sent
    assert api.post(path, json=body(path, encode("jpeg", valid), stream=stream)).status_code == 200
    assert len(sent) == 1
