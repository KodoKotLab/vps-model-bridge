"""Changing settings after completed calls should not invalidate the user's transcript."""
from copy import deepcopy
import json
import secrets

from fastapi.testclient import TestClient
import pytest

from app import cli
from app.config import Settings
from app.main import create_app
from app.routes.codex import parse, model_info

URL = "/v1/responses"
TOOL = {"type": "function", "name": "echo"}


@pytest.fixture
def scenario(monkeypatch, tmp_path):
    settings = Settings(api_key=secrets.token_urlsafe(32), workdir=tmp_path)
    sent = []

    async def simulate(cfg, req):
        sent.append(req)
        if req.messages[-1].content == "ask" and req.tools:
            blocks = [{"type": "tool_use", "name": cli.PREFIX + t.function.name,
                       "input": {"n": idx}} for idx, t in enumerate(req.tools)]
            yield json.dumps({"type": "assistant", "message": {"content": blocks}})
            yield json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True})
            yield 1
        else:
            yield json.dumps({"type": "result", "subtype": "success", "result": "ok"})
            yield 0

    monkeypatch.setattr(cli, "lines", simulate)
    app = create_app(settings)
    with TestClient(app, headers={"Authorization": "Bearer " + settings.api_key}) as client:
        def issue(*, finish=True, tools=None):
            data = {"model": "sonnet", "instructions": "first", "tools": tools or [TOOL],
                    "input": [{"role": "user", "content": "ask"}]}
            answer = client.post(URL, json=data).json()["output"]
            assert len(answer) == len(data["tools"])
            outputs = [{"type": "function_call_output", "call_id": call["call_id"], "output": "value"}
                       for call in reversed(answer)]
            data["input"] += answer + outputs
            if finish:
                done = client.post(URL, json=data).json()
                assert done["status"] == "completed"
                data["input"].extend(done["output"])
                data["input"].append({"role": "user", "content": "next"})
            return data
        yield client, issue, sent


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("change", [
    {}, {"model": "opus"}, {"model": "haiku"}, {"instructions": "new"}, {"instructions": None},
    {"reasoning": {"effort": "xhigh"}}, {"tools": []}, {"tool_choice": "none"},
    {"tools": [{"type": "function", "name": "another"}]},
    {"model": "opus", "instructions": "different", "tools": []},
])
def test_completed_history_accepts_new_settings(scenario, change, stream):
    client, issue, sent = scenario
    data = issue() | change | {"stream": stream}
    result = client.post(URL, json=data)
    assert result.status_code == 200 and "completed" in result.text
    req = sent[-1]
    assert req.model == data["model"]
    if data["instructions"]:
        assert req.messages[0].content == data["instructions"]
    assert any(item.role == "tool" and item.content == "value" for item in req.messages)
    if not data["tools"] or "tool_choice" in change:
        assert not req.tools


def test_repeated_switches_with_parallel_namespaced_calls(scenario):
    client, issue, sent = scenario
    tools = [TOOL, {"type": "namespace", "name": "docs", "tools": [TOOL]}]
    data = issue(tools=tools)
    data.update(model="opus", tools=[{"type": "function", "name": "new_tool"}])
    data["input"][-1]["content"] = "ask"
    call, = client.post(URL, json=data).json()["output"]
    assert call["name"] == "new_tool"
    data["input"].extend([call, {"type": "function_call_output", "call_id": call["call_id"], "output": "ok"}])
    data["input"].extend(client.post(URL, json=data).json()["output"])
    data["input"].append({"role": "user", "content": "last"})
    result = client.post(URL, json=data | {"model": "haiku", "tools": [], "instructions": "updated"})
    assert result.status_code == 200 and not sent[-1].tools


@pytest.mark.parametrize("index,patch", [
    (0, {"content": "unrelated"}), (1, {"name": "other"}), (1, {"arguments": '{"n":999}'}),
    (1, {"namespace": "other"}), (1, {"call_id": "unexpected"}), (2, {"output": "different"}),
])
def test_switch_keeps_historical_evidence(scenario, index, patch):
    client, issue, sent = scenario
    data = issue() | {"tools": [], "model": "opus", "instructions": "other"}
    data["input"][index].update(patch)
    assert client.post(URL, json=data).status_code == 400
    assert len(sent) == 2


@pytest.mark.parametrize("wrong", [
    {"model": "opus"}, {"instructions": "changed"}, {"tools": []},
])
def test_pending_calls_remain_bound_and_single_use(scenario, wrong):
    client, issue, sent = scenario
    data = issue(finish=False)
    assert client.post(URL, json=data | wrong).status_code == 400
    assert len(sent) == 1
    assert client.post(URL, json=data).status_code == 200
    assert client.post(URL, json=data).status_code == 400
    assert len(sent) == 2


def test_unissued_historical_call_fails(scenario):
    client, issue, sent = scenario
    data = issue()
    for i in (1, 2):
        data["input"][i]["call_id"] = "unknown"
    assert client.post(URL, json=data).status_code == 400
    assert len(sent) == 2


def test_failed_turn_can_be_retried(scenario, monkeypatch):
    client, issue, sent = scenario
    data = issue(finish=False)

    async def failed(*args):
        yield '{"type":"result","subtype":"error","is_error":true}'

    with monkeypatch.context() as mp:
        mp.setattr(cli, "lines", failed)
        assert client.post(URL, json=data).status_code == 502
    assert client.post(URL, json=data).status_code == 200


def test_cannot_mix_history_with_new_system_input(scenario):
    client, issue, sent = scenario
    data = deepcopy(issue())
    data["input"].insert(0, {"role": "system", "content": "extra"})
    assert client.post(URL, json=data).status_code == 400
    assert len(sent) == 2


def test_concurrent_claim_and_late_cleanup(scenario):
    client, issue, _ = scenario
    data = issue(finish=False)
    ledger = client.app.state.codex_calls
    req, _ = parse(data, [model_info("sonnet", "Sonnet", 1, {"high"})], ledger)
    first = ledger.accept(req)
    assert client.post(URL, json=data).status_code == 400
    ledger.release(first)
    second = ledger.accept(req)
    ledger.release(first)
    assert client.post(URL, json=data).status_code == 400
    ledger.release(second)
    assert client.post(URL, json=data).status_code == 200
