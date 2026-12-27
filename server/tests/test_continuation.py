"""Changing settings after completed calls should not invalidate the user's transcript."""
import asyncio
from contextlib import closing
from copy import deepcopy
import json
import secrets
import sqlite3

from fastapi.testclient import TestClient
import pytest
from starlette.requests import ClientDisconnect

from app import cli
from app.config import Settings
from app.main import create_app
from app.routes import chat
from app.routes.codex import continuation_fits, parse, model_info, relay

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
    {"tools": [TOOL | {"description": "changed"}]},
    {"tools": [TOOL | {"parameters": {"type": "object", "required": ["argument"]}}]},
])
def test_pending_calls_remain_bound_and_single_use(scenario, wrong):
    client, issue, sent = scenario
    data = issue(finish=False)
    assert client.post(URL, json=data | wrong).status_code == 400
    assert len(sent) == 1
    assert client.post(URL, json=data).status_code == 200
    assert client.post(URL, json=data).status_code == 400
    assert len(sent) == 2


NOTICE = "<command_sessions>running 101 | exited; poll to collect 102 (in use)</command_sessions>"
STATUS = {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": NOTICE}]}


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("count", [1, 14])
def test_command_status_after_complete_batch(scenario, stream, count):
    client, issue, sent = scenario
    tools = [TOOL | {"name": f"echo_{i}"} for i in range(count)]
    data = issue(finish=False, tools=tools)
    data["input"].append(STATUS)
    result = client.post(URL, json=data | {"stream": stream})
    assert result.status_code == 200 and "completed" in result.text
    assert sent[-1].messages[-1].content == NOTICE
    assert sum(m.role == "tool" for m in sent[-1].messages) == count
    retry = client.post(URL, json=data)
    assert retry.status_code == 400 and retry.json()["error"]["code"] == "duplicate_call_id"
    assert len(sent) == 2


@pytest.mark.parametrize("value", ["running 10, 11", "exited; poll to collect 42", "none"])
def test_command_status_as_text(scenario, value):
    client, issue, _ = scenario
    data = issue(finish=False)
    data["input"].append(STATUS | {"content": f"<command_sessions>{value}</command_sessions>"})
    assert client.post(URL, json=data).status_code == 200


def test_command_status_stays_in_history(scenario):
    client, issue, sent = scenario
    data = issue(finish=False)
    data["input"].extend([STATUS, {"type": "reasoning"},
                          STATUS | {"content": "<command_sessions>none</command_sessions>"}])
    done = client.post(URL, json=data)
    assert done.status_code == 200
    data["input"].extend([*done.json()["output"], {"role": "user", "content": "ask"}])
    call, = client.post(URL, json=data).json()["output"]
    data["input"].extend([call, {"type": "function_call_output", "call_id": call["call_id"], "output": "ok"}])
    changed = deepcopy(data)
    changed["input"][3]["content"] = "<command_sessions>running 103</command_sessions>"
    assert client.post(URL, json=changed).status_code == 400
    assert client.post(URL, json=data).status_code == 200
    assert len(sent) == 4


@pytest.mark.parametrize("after", [
    STATUS | {"role": "user"}, STATUS | {"role": "assistant"}, STATUS | {"role": "system"},
    STATUS | {"content": "new instructions"}, STATUS | {"content": NOTICE + " extra"},
    STATUS | {"content": "<command_sessions>extra instructions</command_sessions>"},
    STATUS | {"content": NOTICE + NOTICE}, STATUS | {"content": STATUS["content"] * 2},
])
def test_pending_batch_cannot_end_with_other_messages(scenario, after):
    client, issue, sent = scenario
    data = issue(finish=False)
    data["input"].extend([after, STATUS])
    assert client.post(URL, json=data).status_code == 400
    assert len(sent) == 1


def test_command_status_keeps_batch_and_tool_requirements(scenario):
    client, issue, sent = scenario
    data = issue(finish=False, tools=[TOOL, TOOL | {"name": "other"}])
    items = data["input"]
    for invalid in [items[:-1] + [STATUS], items[:-1] + [STATUS, items[-1]], items + [items[-1], STATUS]]:
        assert client.post(URL, json=data | {"input": invalid}).status_code == 400
    data["input"].append(STATUS)
    for patch in ({"tools": []}, {"instructions": "changed"}, {"model": "opus"}):
        assert client.post(URL, json=data | patch).status_code == 400
    disabled = client.post(URL, json=data | {"tool_choice": "none"})
    assert disabled.status_code == 400 and disabled.json()["error"]["code"] == "unsupported_tool_choice"
    assert client.post(URL, json=data).status_code == 200
    assert len(sent) == 2


def unpack(response, stream):
    assert response.status_code == 200
    if not stream:
        return response.json()["output"]
    events = [json.loads(row[6:]) for row in response.text.splitlines() if row.startswith("data: ")]
    assert events[-1]["type"] == "response.completed"
    return events[-1]["response"]["output"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("parallel", [False, True])
def test_restart_pending_result_with_clarification(scenario, stream, parallel):
    client, issue, sent = scenario
    tools = [TOOL, TOOL | {"name": "other"}] if parallel else [TOOL]
    data = issue(finish=False, tools=tools)
    data["input"].extend([STATUS, {"role": "user", "content": "first clarification"},
                          STATUS | {"content": "<command_sessions>none</command_sessions>"},
                          {"role": "user", "content": "ask"}])
    data["stream"] = stream
    settings = client.app.state.settings
    with TestClient(create_app(settings), headers=client.headers) as restarted:
        for patch in ({"tools": []}, {"tool_choice": "none"}, {"model": "opus"}, {"instructions": "changed"}):
            assert restarted.post(URL, json=data | patch).status_code == 400
        if parallel:
            missing = deepcopy(data)
            del missing["input"][-5]
            assert restarted.post(URL, json=missing).status_code == 400
        new_calls = unpack(restarted.post(URL, json=data), stream)
        assert len(new_calls) == len(tools)
        assert sent[-1].messages[-1].content == "ask"
    with TestClient(create_app(settings), headers=client.headers) as again:
        for patch in ([], [STATUS]):
            replay = again.post(URL, json=data | {"input": [*data["input"], *patch]})
            assert replay.status_code == 400 and replay.json()["error"]["code"] == "duplicate_call_id"
        changed = deepcopy(data)
        changed["input"][-3]["content"] = "changed"
        assert again.post(URL, json=changed).status_code == 400
        data["input"].extend(new_calls)
        data["input"].extend({"type": "function_call_output", "call_id": c["call_id"], "output": "done"}
                             for c in new_calls)
        answer = unpack(again.post(URL, json=data), stream)
        assert answer[0]["type"] == "message"
    with TestClient(create_app(settings), headers=client.headers) as last:
        data["input"].extend([*answer, {"role": "user", "content": "next"}])
        assert last.post(URL, json=data | {"model": "opus", "tools": []}).status_code == 200
    assert len(sent) == 4


@pytest.mark.parametrize("stream", [False, True])
def test_plain_user_message_after_batch(scenario, stream):
    client, issue, sent = scenario
    data = issue(finish=False) | {"stream": stream}
    last = {"role": "user", "content": [{"type": "input_text", "text": "continue here"}]}
    data["input"].append(last)
    answer = unpack(client.post(URL, json=data), stream)
    assert [m.role for m in sent[-1].messages[-2:]] == ["tool", "user"]
    assert client.post(URL, json=data).status_code == 400
    data["input"].extend([*answer, last])
    assert client.post(URL, json=data).status_code == 200


def test_status_is_chronological_not_an_instruction(scenario, tmp_path):
    client, issue, sent = scenario
    data = issue(finish=False)
    data["input"].extend([STATUS, {"role": "user", "content": "ask"}])
    call, = unpack(client.post(URL, json=data), False)
    last = "<command_sessions>none</command_sessions>"
    data["input"].extend([call, {"type": "function_call_output", "call_id": call["call_id"], "output": "ok"},
                          STATUS | {"content": last}])
    assert client.post(URL, json=data).status_code == 200
    req = sent[-1]
    cli.build_command(client.app.state.settings, req, tmp_path)
    prompt = (tmp_path / "instructions.txt").read_text("utf-8")
    assert "first" in prompt and "<command_sessions>" not in prompt
    lines = json.loads(cli.transcript(req))["message"]["content"].splitlines()
    rows = [json.loads(line) for line in lines]
    assert [r["role"] for r in rows] == ["user", "assistant", "tool", "developer", "user",
                                         "assistant", "tool", "developer"]
    assert [rows[i]["content"] for i in (3, 7)] == [NOTICE, last]


@pytest.mark.parametrize("stream", [False, True])
def test_unwritable_journal_stops_turn_before_done(scenario, stream):
    client, issue, sent = scenario
    data = issue(finish=False)
    data["input"].append({"role": "user", "content": "ask"})
    db = client.app.state.settings.workdir / "calls.sqlite3"
    ledger = client.app.state.codex_calls
    original = ledger.calls.copy()
    with closing(sqlite3.connect(db)) as blocker:
        blocker.execute("BEGIN IMMEDIATE")
        failure = client.post(URL, json=data | {"stream": stream})
        if stream:
            frames = [json.loads(row[6:]) for row in failure.text.splitlines() if row.startswith("data: ")]
            assert frames[-1]["type"] == "response.failed"
            assert frames[-1]["response"]["error"]["code"] == "ledger_unavailable"
            assert not any(e["type"].endswith(".done") for e in frames)
        else:
            assert failure.status_code == 503
            assert failure.json()["error"]["code"] == "ledger_unavailable"
    assert ledger.calls == original and not ledger.claimed and not ledger._active
    assert create_app(client.app.state.settings).state.codex_calls.calls == original
    assert client.post(URL, json=data).status_code == 200


def test_restart_preserves_lru_and_removes_whole_batches(scenario):
    client, issue, _ = scenario
    ledger = client.app.state.codex_calls
    ledger.limit = 4
    old = issue()
    pair = issue(tools=[TOOL, TOOL | {"name": "other"}])
    issue()
    assert client.post(URL, json=old).status_code == 200
    ledger = create_app(client.app.state.settings).state.codex_calls
    assert list(ledger.calls) == list(client.app.state.codex_calls.calls)
    ledger.limit = 4
    client.app.state.codex_calls = ledger
    issue()
    restored = create_app(client.app.state.settings).state.codex_calls
    assert list(restored.calls) == list(ledger.calls) and len(restored.calls) == 3
    assert old["input"][1]["call_id"] in restored.calls
    assert all(c["call_id"] not in restored.calls for c in pair["input"][1:3])


def test_journal_contains_no_transcript_and_rejects_stale_writer(scenario):
    client, issue, _ = scenario
    data = issue(finish=False)
    marker = secrets.token_hex(18)
    data["input"][-1]["output"] = "output-" + marker
    data["input"].append({"role": "user", "content": "clarification-" + marker})
    settings = client.app.state.settings
    with TestClient(create_app(settings), headers=client.headers) as second:
        assert client.post(URL, json=data).status_code == 200
        assert second.post(URL, json=data).status_code == 503
    raw = (settings.workdir / "calls.sqlite3").read_bytes()
    assert marker.encode() not in raw and settings.api_key.encode() not in raw
    assert create_app(settings).state.codex_calls.calls == client.app.state.codex_calls.calls


def test_unreadable_journal_never_resets_silently(tmp_path):
    db = tmp_path / "calls.sqlite3"
    db.write_bytes(b"not a database")
    with pytest.raises(ValueError, match="Cannot load Responses journal"):
        create_app(Settings(api_key=secrets.token_urlsafe(32), workdir=tmp_path))
    assert db.read_bytes() == b"not a database"


@pytest.mark.parametrize("with_user", [False, True])
def test_restarted_history_keeps_ordered_notices(scenario, with_user):
    client, issue, _ = scenario
    data = issue(finish=False)
    suffix = [STATUS, STATUS | {"content": "<command_sessions>none</command_sessions>"}]
    if with_user:
        suffix.insert(1, {"role": "user", "content": "clarification"})
    original = list(data["input"])
    data["input"].extend(suffix)
    answer = unpack(client.post(URL, json=data), False)
    more = [*answer, {"role": "user", "content": "continue"}]
    with TestClient(create_app(client.app.state.settings), headers=client.headers) as restarted:
        for altered in (suffix[1:], suffix[:-1], list(reversed(suffix)), []):
            assert restarted.post(URL, json=data | {"input": original + altered + more}).status_code == 400
        for empty in ("", "  ", []):
            items = data["input"] + [{"role": "user", "content": empty}]
            assert restarted.post(URL, json=data | {"input": items}).status_code == 400
        assert restarted.post(URL, json=data | {"input": data["input"] + more}).status_code == 200


def test_empty_file_is_not_a_new_journal(tmp_path):
    path = tmp_path / "calls.sqlite3"
    path.touch()
    with pytest.raises(ValueError, match="Cannot load Responses journal"):
        create_app(Settings(api_key=secrets.token_urlsafe(32), workdir=tmp_path))
    assert path.read_bytes() == b""


def test_clarification_may_quote_a_command_notice(scenario):
    client, issue, sent = scenario
    data = issue(finish=False)
    question = NOTICE + " What does this mean?"
    data["input"].append({"role": "user", "content": question})
    assert client.post(URL, json=data).status_code == 200
    assert sent[-1].messages[-1].content == question
    assert sent[-1].messages[-1].role == "user"


@pytest.mark.parametrize("index", [1, 3])
def test_parallel_order_bound_after_first_confirmation(scenario, index):
    client, issue, _ = scenario
    data = issue(finish=False, tools=[TOOL, TOOL | {"name": "other"}])
    data["input"].extend([{"role": "user", "content": "continue"}, STATUS])
    answer = unpack(client.post(URL, json=data), False)
    data["input"].extend([*answer, {"role": "user", "content": "next"}])
    with TestClient(create_app(client.app.state.settings), headers=client.headers) as restarted:
        reordered = deepcopy(data)
        rows = reordered["input"]
        rows[index], rows[index + 1] = rows[index + 1], rows[index]
        assert restarted.post(URL, json=reordered).status_code == 400
        assert restarted.post(URL, json=data).status_code == 200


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


@pytest.mark.parametrize("stream", [False, True])
def test_incomplete_turn_consumes_results_but_creates_no_calls(scenario, monkeypatch, stream):
    client, issue, _ = scenario
    data = issue(finish=False)

    async def limited(*args):
        yield json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "partial"},
            {"type": "tool_use", "name": cli.PREFIX + "echo", "input": {}},
        ]}})
        yield json.dumps({"type": "result", "subtype": "success", "stop_reason": "max_tokens"})

    with monkeypatch.context() as mp:
        mp.setattr(cli, "lines", limited)
        result = client.post(URL, json=data | {"stream": stream})
    assert result.status_code == 200
    if stream:
        records = [json.loads(row[6:]) for row in result.text.splitlines() if row.startswith("data: ")]
        answer = records[-1]["response"]
    else:
        answer = result.json()
    assert answer["status"] == "incomplete"
    assert [item["type"] for item in answer["output"]] == ["message"]
    assert len(client.app.state.codex_calls.calls) == 1
    assert client.post(URL, json=data).status_code == 400  # already consumed
    data["input"].extend(answer["output"])
    data["input"].append({"role": "user", "content": "continue"})
    assert client.post(URL, json=data | {"tools": [], "model": "opus"}).status_code == 200


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("batch_size", [1, 2])
def test_oversized_batch_fails_before_issuing_calls_and_allows_retry(scenario, monkeypatch, stream, batch_size):
    client, issue, _ = scenario
    ledger = client.app.state.codex_calls
    ledger.limit = 1
    data = issue(finish=False)
    original = ledger.calls.copy()

    async def oversized(*args):
        block = {"type": "tool_use", "name": cli.PREFIX + "echo", "input": {}}
        yield json.dumps({"type": "assistant", "message": {"content": [block] * batch_size}})
        yield json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True})
        yield 1

    with monkeypatch.context() as patch:
        patch.setattr(cli, "lines", oversized)
        result = client.post(URL, json=data | {"stream": stream})
    if stream:
        assert result.status_code == 200 and result.text.endswith("\n\n")
        events = [json.loads(row[6:]) for row in result.text.splitlines() if row.startswith("data: {")]
        assert events[-1]["type"] == "response.failed"
        assert [e["sequence_number"] for e in events] == list(range(len(events)))
        assert "response.output_item.done" not in result.text and "response.completed" not in result.text
    else:
        assert result.status_code == 502 and result.json()["error"]["code"] == "invalid_tool_call"
    assert ledger.calls == original and not ledger.claimed and not ledger._active
    assert client.post(URL, json=data).status_code == 200


def issued_call(result, stream):
    assert result.status_code == 200
    if stream:
        events = [json.loads(row[6:]) for row in result.text.splitlines() if row.startswith("data: ")]
        assert events[-1]["type"] == "response.completed"
        answer = events[-1]["response"]
    else:
        answer = result.json()
    call, = answer["output"]
    assert call["type"] == "function_call"
    return [call, {"type": "function_call_output", "call_id": call["call_id"], "output": "ok"}]


@pytest.mark.parametrize("stream", [False, True])
def test_full_ledger_preserves_old_chat_at_exact_capacity(scenario, stream):
    client, issue, _ = scenario
    ledger = client.app.state.codex_calls
    ledger.limit = 2
    data = issue()
    old = data["input"][1]["call_id"]
    other = issue()["input"][1]["call_id"]
    assert list(ledger.calls) == [old, other]
    data["input"][-1]["content"] = "ask"
    result = client.post(URL, json=data | {"stream": stream})
    data["input"].extend(issued_call(result, stream))
    assert list(ledger.calls) == [old, data["input"][-1]["call_id"]]
    assert client.post(URL, json=data).json()["status"] == "completed"
    assert not ledger._active and not ledger.claimed


@pytest.mark.parametrize("stream", [False, True])
def test_concurrent_turn_protects_history_until_closed(scenario, stream):
    client, issue, _ = scenario
    ledger = client.app.state.codex_calls
    ledger.limit = 2
    other = issue()
    req, _ = parse(other, [model_info("sonnet", "Sonnet", 1, {"high"})], ledger)
    in_flight = ledger.accept(req)
    data = issue(finish=False)
    data["input"][-1]["output"] = "ask"
    original = ledger.calls.copy()

    # Each chat needs one existing entry. A new call cannot evict either.
    result = client.post(URL, json=data | {"stream": stream})
    if stream:
        frames = [json.loads(line[6:]) for line in result.text.splitlines() if line.startswith("data: ")]
        assert [f["sequence_number"] for f in frames] == list(range(len(frames)))
        assert frames[-1]["type"] == "response.failed"
        assert frames[-1]["response"]["error"]["code"] == "invalid_tool_call"
        assert not any(f["type"].endswith(".done") for f in frames)
    else:
        assert result.status_code == 502 and result.json()["error"]["code"] == "invalid_tool_call"
    assert ledger.calls == original and not ledger.claimed
    ledger.release(in_flight)

    result = client.post(URL, json=data | {"stream": stream})
    data["input"].extend(issued_call(result, stream))
    assert client.post(URL, json=data).json()["status"] == "completed"
    assert not ledger._active and not ledger.claimed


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


@pytest.mark.parametrize("parallel", [False, True])
def test_disconnect_immediately_after_first_callable_item(scenario, parallel):
    client, _, sent = scenario
    ledger = client.app.state.codex_calls
    data = {"model": "sonnet", "tools": [TOOL], "input": [{"role": "user", "content": "ask"}]}
    req, names = parse(data, [model_info("sonnet", "Sonnet", 1, {"high"})], ledger)

    async def frames():
        items = [{"index": n, "id": f"call_{n}", "function": {"name": "echo", "arguments": "{}"}}
                 for n in range(2 if parallel else 1)]
        chunk = {"choices": [{"delta": {"tool_calls": items}, "finish_reason": "tool_calls"}]}
        yield "data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n"

    async def disconnect():
        stream = relay(frames(), req, names, ledger, ledger.accept(req))
        try:
            async for event in stream:
                if event["type"] == "response.output_item.done":
                    assert len(ledger.calls) == (2 if parallel else 1)
                    # Calls remain protected while the client receives this batch.
                    assert set(ledger.calls) == set(next(iter(ledger._active.values())))
                    return event["item"]
        finally:
            await stream.aclose()

    call = asyncio.run(disconnect())
    assert not ledger._active
    data["input"] += [call, {"type": "function_call_output", "call_id": call["call_id"], "output": "ok"}]
    r = client.post(URL, json=data)
    if parallel:
        assert r.status_code == 400 and not sent  # never accept a partial batch
    else:
        assert r.status_code == 200
        assert client.post(URL, json=data).status_code == 400


def test_asgi_client_receives_call_then_disconnects(scenario):
    client, _, _ = scenario
    data = {"model": "sonnet", "tools": [TOOL], "input": [{"role": "user", "content": "ask"}]}
    app = client.app
    scope = {
        "type": "http", "asgi": {"spec_version": "2.4"}, "method": "POST", "path": URL,
        "query_string": b"", "headers": [(b"authorization", b"Bearer " + app.state.settings.api_key.encode())],
    }
    actions = []

    async def receive():
        return {"type": "http.request", "body": json.dumps(data | {"stream": True}).encode()}

    async def send(message):
        body = message.get("body", b"")
        if body.startswith(b"event: response.output_item.done\n"):
            actions.append(json.loads(body.split(b"data: ", 1)[1])["item"])
            raise OSError("disconnected")

    with pytest.raises(ClientDisconnect):
        asyncio.run(app(scope, receive, send))
    call, = actions
    data["input"].extend([call, {"type": "function_call_output", "call_id": call["call_id"], "output": "ok"}])
    assert client.post(URL, json=data).status_code == 200
    assert client.post(URL, json=data).status_code == 400


async def json_request(app, path, body, disconnected, send):
    """ASGI with a split body, then a real wait for the disconnect signal."""
    scope = {
        "type": "http", "asgi": {"spec_version": "2.4"}, "method": "POST", "path": path,
        "query_string": b"", "headers": [(b"authorization", b"Bearer " + app.state.settings.api_key.encode())],
    }
    data = json.dumps(body).encode()
    chunks = iter([{"type": "http.request", "body": data[:4], "more_body": True},
                   {"type": "http.request", "body": data[4:]}])
    listener_done = asyncio.Event()

    async def receive():
        chunk = next(chunks, None)
        if chunk is not None:
            return chunk
        try:
            await disconnected.wait()
            return {"type": "http.disconnect"}
        finally:
            listener_done.set()

    try:
        await asyncio.wait_for(app(scope, receive, send), timeout=3)
    finally:
        assert listener_done.is_set()


@pytest.mark.parametrize("path", ["/v1/chat/completions", URL])
@pytest.mark.parametrize("options", [{}, {"stream": False}], ids=["default", "explicit"])
def test_json_early_disconnect(scenario, monkeypatch, path, options):
    client, issue, _ = scenario
    ledger = client.app.state.codex_calls
    body = (issue(finish=False) if path == URL else
            {"model": "sonnet", "messages": [{"role": "user", "content": "hello"}]})
    started, closed = asyncio.Event(), asyncio.Event()

    async def paused(*args):
        try:
            yield json.dumps({"type": "stream_event", "event": {"delta": {"type": "text_delta", "text": "a"}}})
            started.set()
            await asyncio.Event().wait()
        finally:
            closed.set()

    async def send(message):
        pytest.fail("tried to send after http.disconnect")

    with monkeypatch.context() as patch:
        patch.setattr(cli, "lines", paused)
        asyncio.run(json_request(client.app, path, body | options, started, send))
    assert started.is_set() and closed.is_set()
    assert not ledger.claimed and not ledger._active
    if path == URL:
        call_id = body["input"][-1]["call_id"]
        assert not ledger.completed(call_id)
        assert client.post(URL, json=body | options).status_code == 200
        assert ledger.completed(call_id)
        assert client.post(URL, json=body | options).json()["error"]["code"] == "duplicate_call_id"


def test_json_disconnect_already_queued(scenario):
    client, issue, sent = scenario
    body = issue(finish=False)
    gone = asyncio.Event()
    gone.set()

    async def send(message):
        pytest.fail("tried to send after http.disconnect")

    asyncio.run(json_request(client.app, URL, body, gone, send))
    assert len(sent) == 1 and not client.app.state.codex_calls.claimed
    assert not client.app.state.codex_calls._active
    assert client.post(URL, json=body).status_code == 200


def test_json_lost_response_keeps_confirmed_result(scenario):
    client, issue, sent = scenario
    body = issue(finish=False)

    async def send(message):
        if message["type"] == "http.response.body":
            raise OSError("lost response")

    with pytest.raises(OSError, match="lost response"):
        asyncio.run(json_request(client.app, URL, body, asyncio.Event(), send))
    assert client.app.state.codex_calls.completed(body["input"][-1]["call_id"])
    retry = client.post(URL, json=body)
    assert retry.status_code == 400 and retry.json()["error"]["code"] == "duplicate_call_id"
    assert len(sent) == 2


@pytest.mark.parametrize("path", [URL, "/v1/chat/completions"])
@pytest.mark.parametrize("failure", ["disconnect", "io"])
def test_disconnect_during_upload_is_silent(scenario, path, failure):
    client, _, sent = scenario
    app = client.app
    scope = {
        "type": "http", "asgi": {"spec_version": "2.3"}, "method": "POST", "path": path,
        "query_string": b"", "headers": [(b"authorization", b"Bearer " + app.state.settings.api_key.encode())],
    }
    chunks = iter([{"type": "http.request", "body": b'{"model":"so', "more_body": True}])

    async def receive():
        chunk = next(chunks, None)
        if chunk:
            return chunk
        if failure == "io":
            raise ConnectionResetError
        return {"type": "http.disconnect"}

    async def send(message):
        pytest.fail("response attempted after incomplete upload")

    asyncio.run(app(scope, receive, send))
    assert not sent and not app.state.codex_calls._active


@pytest.mark.parametrize("path", [URL, "/v1/chat/completions"])
@pytest.mark.parametrize("stream", [False, True])
def test_cli_without_result_preserves_disconnect_code(scenario, monkeypatch, path, stream):
    client, _, _ = scenario

    async def missing(*args):
        yield 1

    monkeypatch.setattr(cli, "lines", missing)
    body = {"input": "ask"} if path == URL else {"messages": [{"role": "user", "content": "ask"}]}
    result = client.post(path, json={"model": "sonnet", "stream": stream, **body})
    if not stream:
        assert result.status_code == 502 and result.json()["error"]["code"] == "upstream_disconnected"
        return
    assert result.status_code == 200
    events = [json.loads(row[6:]) for row in result.text.splitlines() if row.startswith("data: {")]
    if path == URL:
        assert events[-1]["type"] == "response.failed"
        assert events[-1]["response"]["error"]["code"] == "upstream_disconnected"
    else:
        assert events[-1]["error"]["code"] == "upstream_disconnected"
        assert result.text.endswith("data: [DONE]\n\n")


@pytest.mark.parametrize("lost", [False, True])
def test_json_protects_calls_while_sending(scenario, lost):
    client, _, _ = scenario
    ledger = client.app.state.codex_calls
    ledger.limit = 1
    body = {"model": "sonnet", "tools": [TOOL], "input": [{"role": "user", "content": "ask"}]}
    actions, statuses = [], []

    async def competing(message):
        if message["type"] == "http.response.start":
            statuses.append(message["status"])

    async def send(message):
        if message["type"] == "http.response.body":
            actions.extend(json.loads(message["body"])["output"])
            await json_request(client.app, URL, body, asyncio.Event(), competing)
            if lost:
                raise OSError("lost response")

    if lost:
        with pytest.raises(OSError, match="lost response"):
            asyncio.run(json_request(client.app, URL, body, asyncio.Event(), send))
    else:
        asyncio.run(json_request(client.app, URL, body, asyncio.Event(), send))
    assert statuses == [502]
    assert not ledger._active and not ledger.claimed
    call, = actions
    body["input"].extend([call, {"type": "function_call_output", "call_id": call["call_id"], "output": "ok"}])
    assert client.post(URL, json=body).json()["status"] == "completed"


@pytest.mark.parametrize("stream", [False, True])
def test_output_needs_room_for_empty_results(scenario, monkeypatch, stream):
    client, issue, _ = scenario
    ledger = client.app.state.codex_calls
    body = issue(finish=False)
    body["input"][-1]["output"] = "ask"
    body["stream"] = stream
    original = ledger.calls.copy()
    raw = json.dumps(body, separators=(",", ":")).encode()
    with monkeypatch.context() as patch:
        patch.setattr(chat, "BODY_LIMIT", len(raw) + 10)
        result = client.post(URL, content=raw)
    if stream:
        assert result.status_code == 200 and "response.output_item.done" not in result.text
        assert "response.function_call_arguments.done" not in result.text
        assert "response.failed" in result.text and "invalid_tool_call" in result.text
    else:
        assert result.status_code == 502 and result.json()["error"]["code"] == "invalid_tool_call"
    assert ledger.calls == original and not ledger._active and not ledger.claimed
    body["input"].extend(issued_call(client.post(URL, content=raw), stream))
    assert client.post(URL, json=body | {"stream": False}).json()["status"] == "completed"


def test_replay_budget_counts_utf8_and_string_input(monkeypatch):
    body = {"input": "Данные", "model": "sonnet", "tools": [TOOL]}
    calls = [{"type": "function_call", "name": "echo", "call_id": key,
              "arguments": '{"text":"Привет"}'} for key in ("first", "second")]
    history = [{"role": "user", "content": "Данные"}, *calls]
    history.extend({"type": "function_call_output", "call_id": key, "output": ""} for key in ("first", "second"))
    size = len(json.dumps(body | {"input": history}, ensure_ascii=False, separators=(",", ":")).encode())
    monkeypatch.setattr(chat, "BODY_LIMIT", size)
    assert continuation_fits(body, calls)
    monkeypatch.setattr(chat, "BODY_LIMIT", size - 1)
    assert not continuation_fits(body, calls)
    assert continuation_fits(body, [{"type": "message"}])
