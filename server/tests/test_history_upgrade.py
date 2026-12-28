"""Continuity for Codex after a worker upgrade, eviction or missing prior journal."""
from contextlib import closing
from copy import deepcopy
import json
import secrets
import sqlite3

from fastapi.testclient import TestClient
import pytest

from app import call_store, cli
from app.config import Settings
from app.ledger import action_id
from app.main import create_app
from app.routes.codex import model_info, parse


URL = "/v1/responses"
TOOL = {"type": "function", "name": "echo"}


@pytest.fixture
def service(tmp_path, monkeypatch):
    cfg = Settings(api_key=secrets.token_urlsafe(32), workdir=tmp_path, archive_days=1,
                   recover_history=True, require_journal=False)
    sent = []

    async def simulate(settings, req):
        sent.append(req)
        if req.messages[-1].content == "ask" and req.tools:
            blocks = [{"type": "tool_use", "name": cli.PREFIX + t.function.name,
                       "input": {"n": i}} for i, t in enumerate(req.tools)]
            yield json.dumps({"type": "assistant", "message": {"content": blocks}})
            yield json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True})
            yield 1
        else:
            yield json.dumps({"type": "result", "subtype": "success", "result": "ok"})
            yield 0

    monkeypatch.setattr(cli, "lines", simulate)

    def start(limit=4096):
        app = create_app(cfg)
        app.state.codex_calls.limit = limit
        return TestClient(app, headers={"Authorization": "Bearer " + cfg.api_key})

    return cfg, sent, start


def issue(client, *, done=True, count=1):
    tools = [TOOL | {"name": f"echo{i}"} for i in range(count)]
    data = {"model": "sonnet", "tools": tools, "input": [{"role": "user", "content": "ask"}]}
    calls = client.post(URL, json=data).json()["output"]
    assert len(calls) == count
    data["input"].extend(calls)
    data["input"].extend({"type": "function_call_output", "call_id": c["call_id"], "output": "ok"}
                         for c in reversed(calls))
    if done:
        data["input"].extend(client.post(URL, json=data).json()["output"])
        data["input"].append({"role": "user", "content": "next"})
    return data


def legacy(groups=1, width=1):
    rows = [{"role": "user", "content": "remember the label"}]
    for _ in range(groups):
        calls = [{"type": "function_call", "call_id": "call_" + secrets.token_hex(16),
                  "name": "old_tool", "arguments": '{"x":"omitted-args"}'} for _ in range(width)]
        rows.extend(calls)
        rows.extend({"type": "function_call_output", "call_id": c["call_id"], "output": "omitted-output"}
                    for c in reversed(calls))
    rows.extend([{"role": "assistant", "content": "earlier answer", "status": "completed"},
                 {"role": "developer", "content": "new context"},
                 {"role": "user", "content": "continue"}])
    return {"model": "opus", "instructions": "first", "input": rows, "tools": [TOOL]}


@pytest.mark.parametrize("stream", [False, True])
def test_pre_sqlite_history_with_76_calls_and_new_tools(service, stream):
    _, sent, start = service
    data = legacy(19, 4)
    data["input"][-1]["content"] = "ask"
    with start() as client:
        response = client.post(URL, json=data | {"stream": stream})
        assert response.status_code == 200
        if stream:
            events = [json.loads(l[6:]) for l in response.text.splitlines() if l.startswith("data: ")]
            call, = events[-1]["response"]["output"]
        else:
            call, = response.json()["output"]
        assert call["name"] == "echo"
        assert len(client.app.state.codex_calls.calls) == 1
        assert not any(m.tool_calls or m.role == "tool" for m in sent[-1].messages)
        history = cli.transcript(sent[-1])
        assert b"earlier answer" in history and b"remember the label" in history
        assert b"unverified" in history and b"omitted-" not in history and b"old_tool" not in history
        data["input"].extend([call, {"type": "function_call_output", "call_id": call["call_id"],
                                     "output": "fresh result"}])
    with start() as after:
        changed = deepcopy(data)
        changed["input"][5]["output"] = "different"
        assert after.post(URL, json=changed).status_code == 400
        answer = after.post(URL, json=data)
        assert answer.status_code == 200
        assert sent[-1].messages[-1].content == "fresh result"
        assert after.post(URL, json=data).json()["error"]["code"] == "duplicate_call_id"
        data["input"].extend([*answer.json()["output"], {"role": "user", "content": "more"}])
        assert after.post(URL, json=data | {"tools": []}).status_code == 200


@pytest.mark.parametrize("patch", [
    {"phase": "commentary"}, {"status": "incomplete"}, {"status": "in_progress"},
    {"content": " "}, {"role": "developer"},
])
def test_missing_call_requires_final_answer(service, patch):
    _, sent, start = service
    with start() as client:
        body = legacy()
        body["input"][-3].update(patch)
        assert client.post(URL, json=body).status_code == 400
        body["input"].extend([{"role": "assistant", "content": "a different answer"},
                              {"role": "user", "content": "one more question"}])
        assert client.post(URL, json=body).status_code == 400
        assert not sent


@pytest.mark.parametrize("index", [1, 2, -1])
def test_incomplete_legacy_exchange_not_restored(service, index):
    _, sent, start = service
    with start() as client:
        body = legacy()
        body["input"][index]["status"] = "incomplete"
        assert client.post(URL, json=body).status_code == 400
        assert not sent


def test_recovery_is_optional_and_never_resumes_unknown_pending_results(service):
    cfg, sent, start = service
    with start() as client:
        for keep in (2, 3, 4, 5):
            data = legacy()
            data["input"] = data["input"][:keep]
            assert client.post(URL, json=data).status_code == 400
        data = legacy()
        data["input"][-1]["content"] = "<command_sessions>none</command_sessions>"
        assert client.post(URL, json=data).status_code == 400
    cfg.recover_history = False
    with start() as client:
        result = client.post(URL, json=legacy())
        assert result.status_code == 400 and "отключено" in result.json()["error"]["message"]
        assert not sent


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("number", ["0", "-0.0", "0e1"])
def test_no_automatic_repeat_of_missing_action(service, stream, number):
    _, _, start = service
    body = legacy()
    body["input"][1].update(name="echo", arguments='{ "n": ' + number + ' }')
    body["input"][-1]["content"] = "ask"
    with start() as client:
        response = client.post(URL, json=body | {"stream": stream})
        assert "recovery_repeat" in response.text
        assert response.status_code == (200 if stream else 409)
        assert "response.output_item.done" not in response.text
        assert "response.function_call_arguments.done" not in response.text
        assert not client.app.state.codex_calls.calls


def test_repeat_comparison_preserves_large_integer_precision():
    original = action_id("echo", '{"n":[1e+23,2.0]}')
    assert original == action_id("echo", '{"n":[100000000000000000000000,2]}')
    assert original != action_id("echo", '{"n":[99999999999999999999999,2]}')
    assert action_id("echo", '{"n":true}') != action_id("echo", '{"n":1}')


def test_history_with_mixed_known_and_unknown_batch_or_modified_output_rejected(service):
    _, sent, start = service
    with start() as client:
        body = issue(client, count=2)
        mixed = deepcopy(body)
        key = "call_" + secrets.token_hex(16)
        mixed["input"][1]["call_id"] = mixed["input"][4]["call_id"] = key
        assert client.post(URL, json=mixed).status_code == 400
        body["input"][3]["output"] = "other"
        assert client.post(URL, json=body).status_code == 400
        assert len(sent) == 2


def test_prefer_archiving_completed_batches_and_preserve_pending(service, tmp_path):
    _, sent, start = service
    with start(3) as client:
        pending = issue(client, done=False)
        pair = issue(client, count=2)
        issue(client)
        assert client.post(URL, json=pending).status_code == 200
    with closing(sqlite3.connect(tmp_path / "calls.sqlite3")) as db:
        assert db.execute("SELECT COUNT(*) FROM archive").fetchone() == (2,)
    with start(3) as client:
        assert client.post(URL, json=pair | {"tools": []}).status_code == 200
        assert sum(m.role == "tool" for m in sent[-1].messages) == 2
        alternate = deepcopy(pair)
        alternate["input"][3]["output"] = "other"
        assert client.post(URL, json=alternate).status_code == 400
        assert client.post(URL, json=pair | {"input": pair["input"][:-2]}).status_code == 400


def test_retention_and_inflight_archive_pin(service, tmp_path, monkeypatch):
    cfg, sent, start = service
    clock = [1_900_000_000]
    monkeypatch.setattr(call_store, "time", type("Clock", (), {
        "time": lambda: clock[0], "time_ns": lambda: clock[0] * 10**9}))
    with start(2) as client:
        old = issue(client)
        issue(client)
        issue(client)
        clock[0] += 86399
        ledger = client.app.state.codex_calls
        req, _ = parse(old, [model_info("sonnet", "Sonnet", 1, {"high"})], ledger)
        active = ledger.accept(req)
        assert len(active.archived) == 1
        clock[0] += 3
        other = deepcopy(old)
        other["input"][2]["output"] = "changed"
        other["input"][-1]["content"] = "ask"
        other["tools"] = [TOOL | {"name": "fresh"}]
        assert client.post(URL, json=other).status_code == 400
        issue(client)
        assert ledger.finish(active, [], {})
        ledger.release(active)
    with start() as client:
        assert client.post(URL, json=old).status_code == 200
        assert any(m.role == "tool" for m in sent[-1].messages)
        clock[0] += 86400
        assert client.post(URL, json=old).status_code == 200
        assert not any(m.role == "tool" for m in sent[-1].messages)
    cfg.recover_history = False
    with start() as client:
        assert client.post(URL, json=old).status_code == 400
    with closing(sqlite3.connect(tmp_path / "calls.sqlite3")) as db:
        assert db.execute("SELECT COUNT(*) FROM archive").fetchone() == (0,)


def test_archive_unreadable_is_not_recovered_as_text(service, tmp_path):
    _, sent, start = service
    with start(1) as client:
        old = issue(client)
        issue(client)
        before = len(sent)
        with closing(sqlite3.connect(tmp_path / "calls.sqlite3")) as db:
            db.execute("DROP TABLE archive")
        result = client.post(URL, json=old)
        assert result.status_code == 503
        assert result.json()["error"]["code"] == "ledger_unavailable"
        assert len(sent) == before


def test_unrelated_commit_does_not_renew_cancelled_turn(service, monkeypatch):
    _, sent, start = service
    clock = [1_900_000_000]
    monkeypatch.setattr(call_store, "time", type("Clock", (), {
        "time": lambda: clock[0], "time_ns": lambda: clock[0] * 10**9}))
    with start(1) as client:
        old = issue(client)
        issue(client)
        clock[0] += 86399
        ledger = client.app.state.codex_calls
        req, _ = parse(old, [model_info("sonnet", "Sonnet", 1, {"high"})], ledger)
        active = ledger.accept(req)
        assert active.archived
        issue(client)
        ledger.release(active)
        clock[0] += 2
        assert client.post(URL, json=old).status_code == 200
        assert not any(m.role == "tool" for m in sent[-1].messages)


def make_v1(path):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA user_version=1")
        db.execute("CREATE TABLE state (id INTEGER PRIMARY KEY CHECK(id=1), revision TEXT NOT NULL)")
        db.execute("INSERT INTO state VALUES(1,?)", (secrets.token_hex(16),))
        db.execute("""CREATE TABLE calls (
            position INTEGER PRIMARY KEY, call_id TEXT NOT NULL UNIQUE,
            signature TEXT NOT NULL, batch TEXT NOT NULL, context TEXT NOT NULL,
            result TEXT, followup TEXT)""")
        db.execute("INSERT INTO calls VALUES(1,?,?,?,?,?,?)",
                   ("old", "1"*64, call_store.digest(["old"]), "3"*64, "4"*64, "5"*64))


def test_v1_migration_and_backups_only_on_upgrade(service, tmp_path, monkeypatch):
    cfg, _, start = service
    path = tmp_path / "calls.sqlite3"
    make_v1(path)
    folder = tmp_path / "journal-backups"
    cfg.require_journal = True
    with start() as client:
        assert client.app.state.codex_calls.completed("old")
    original, = list(folder.iterdir())
    with closing(sqlite3.connect(original)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("SELECT call_id FROM calls").fetchone() == ("old",)
    with start():
        assert list(folder.iterdir()) == [original]
    unrelated = folder / "mine.sqlite3"
    unrelated.write_bytes(b"keep")
    for n in range(4):
        monkeypatch.setattr(call_store, "release_id", lambda: call_store.digest(n))
        with start() as client:
            assert client.app.state.codex_calls.completed("old")
    assert len(list(folder.glob("before-*"))) == 3 and unrelated.read_bytes() == b"keep"
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (2,)


def test_backup_failure_preserves_v1_and_missing_required_db_fails(service, tmp_path, monkeypatch):
    cfg, _, start = service
    cfg.require_journal = True
    path = tmp_path / "calls.sqlite3"
    with pytest.raises(ValueError, match="calls.sqlite3"):
        start()
    assert not path.exists()
    make_v1(path)
    before = path.read_bytes()
    with monkeypatch.context() as patch:
        def fail(*args):
            raise OSError("private")
        patch.setattr(call_store, "snapshot", fail)
        with pytest.raises(ValueError, match="резервную") as error:
            start()
        assert "private" not in str(error.value)
        assert path.read_bytes() == before
    with start() as client:
        assert client.app.state.codex_calls.completed("old")


def test_failed_first_initialization_can_retry(service, tmp_path, monkeypatch):
    _, _, start = service
    with monkeypatch.context() as patch:
        def fail(*args):
            raise OSError()
        patch.setattr(call_store, "release_id", fail)
        with pytest.raises(ValueError):
            start()
        assert not (tmp_path / "calls.sqlite3").exists()
    with start() as client:
        assert not client.app.state.codex_calls.calls


def test_repeated_failed_upgrade_reuses_one_snapshot(service, tmp_path, monkeypatch):
    _, _, start = service
    path = tmp_path / "calls.sqlite3"
    make_v1(path)
    original = call_store.snapshot

    def fail_after_backup(*args):
        original(*args)
        raise sqlite3.OperationalError()

    with monkeypatch.context() as patch:
        patch.setattr(call_store, "snapshot", fail_after_backup)
        for _ in range(5):
            with pytest.raises(ValueError):
                start()
    with start() as client:
        assert client.app.state.codex_calls.completed("old")
    assert len(list((tmp_path / "journal-backups").glob("before-*.sqlite3"))) == 1


def test_snapshot_is_not_rotated_before_atomic_publication(service, tmp_path, monkeypatch):
    _, _, start = service
    path = tmp_path / "calls.sqlite3"
    make_v1(path)
    folder = tmp_path / "journal-backups"
    with monkeypatch.context() as patch:
        def fail(src, dst):
            assert src.suffix == ".partial" and dst.suffix == ".sqlite3"
            assert not list(folder.glob("before-*.sqlite3"))
            raise OSError()
        patch.setattr(call_store.os, "replace", fail)
        with pytest.raises(ValueError, match="резервную"):
            start()
    assert not list(folder.iterdir())
    with start() as client:
        assert client.app.state.codex_calls.completed("old")


def test_backup_rotation_tolerates_clock_rollback(service, tmp_path, monkeypatch):
    _, _, start = service
    with start():
        pass
    for stamp in (40, 41, 42, 39):
        monkeypatch.setattr(call_store, "release_id", lambda: call_store.digest(stamp))
        monkeypatch.setattr(call_store, "time", type("Clock", (), {
            "time": lambda: 1_900_000_000, "time_ns": lambda: stamp}))
        with start():
            pass
    versions = []
    for p in (tmp_path / "journal-backups").glob("before-*.sqlite3"):
        with closing(sqlite3.connect(p)) as db:
            versions.append(db.execute("SELECT release FROM state").fetchone()[0])
    assert sorted(versions) == sorted(call_store.digest(n) for n in (40, 41, 42))


@pytest.mark.parametrize("name,value", [
    ("CCI_ARCHIVE_DAYS", "0"), ("CCI_ARCHIVE_DAYS", "3651"), ("CCI_ARCHIVE_DAYS", "broken"),
    ("CCI_REQUIRE_JOURNAL", "x"), ("CCI_RECOVER_HISTORY", "true"),
])
def test_bad_policy_is_not_silently_disabled(tmp_path, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=name):
        create_app(Settings(api_key=secrets.token_urlsafe(32), workdir=tmp_path))
