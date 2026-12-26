"""Verify the Codex catalog and CLI routing without running Claude Code."""
import json
import secrets

import pytest
from fastapi.testclient import TestClient

from app import main
from app.config import Settings
from app import cli as backend
from app.routes import models

CATALOG = "/v1/codex/models?client_version=0.180.0"
RESPONSE = "/v1/responses"
LEVELS = ("low", "medium", "high", "xhigh", "max")


@pytest.fixture
def gateway(monkeypatch, tmp_path):
    settings = Settings(
        api_key=secrets.token_urlsafe(32),
        workdir=tmp_path,
        codex_sonnet_efforts="high", codex_opus_efforts="",
        codex_haiku_efforts="", codex_fable_efforts="",
    )
    calls = []

    async def lines(cfg, req):
        args = backend.build_command(cfg, req, tmp_path)
        assert args[args.index("--tools") + 1] == ""
        assert "--strict-mcp-config" in args
        calls.append((args[args.index("--model") + 1],
                      args[args.index("--effort") + 1] if "--effort" in args else None))
        yield json.dumps({"type": "result", "subtype": "success", "result": "ok"})

    monkeypatch.setattr(backend, "lines", lines)
    with TestClient(main.create_app(settings), headers={"authorization": "Bearer " + settings.api_key}) as cli:
        yield cli, settings, calls


def levels(entry):
    return [item["effort"] for item in entry["supported_reasoning_levels"]]


def test_catalog_is_opt_in_and_does_not_change_other_clients(gateway):
    cli, cfg, calls = gateway
    legacy = cli.get("/v1/models").json()["data"]
    one, = cli.get(CATALOG).json()["models"]
    assert one["slug"] == "sonnet" and levels(one) == ["high"]
    cfg.codex_opus_efforts = "max, high,high, medium"
    cfg.codex_haiku_efforts = "none"
    cfg.codex_fable_efforts = "low"
    entries = cli.get(CATALOG).json()["models"]
    assert [row["slug"] for row in entries] == ["sonnet", "opus", "haiku", "fable"]
    assert [row["display_name"] for row in entries] == ["Claude Sonnet", "Claude Opus", "Claude Haiku", "Claude Fable"]
    assert list(map(levels, entries)) == [["high"], ["medium", "high", "max"], [], ["low"]]
    assert [row["default_reasoning_level"] for row in entries] == ["high", "high", None, "low"]
    assert entries[0] == one
    assert [r["id"] for r in cli.get("/v1/models").json()["data"]] == [r["id"] for r in legacy]
    assert not calls


def test_validate_selected_entry_and_forward_to_cli(gateway):
    cli, cfg, calls = gateway
    cfg.codex_opus_efforts = "low,max"
    cfg.codex_haiku_efforts = "none"
    cfg.codex_fable_efforts = "xhigh"
    entries = cli.get(CATALOG).json()["models"]
    for entry in entries:
        slug = entry["slug"]
        for effort in (*LEVELS, "none", None):
            data = {"model": slug, "input": "test", "reasoning": {"effort": effort}}
            before = len(calls)
            response = cli.post(RESPONSE, json=data)
            if effort is None or effort in levels(entry) or (effort == "none" and not levels(entry)):
                assert response.status_code == 200 and response.json()["model"] == slug
                assert calls[before:] == [(slug, None if effort == "none" else effort)]
            else:
                assert response.status_code == 400
                assert response.json()["error"]["code"] == "unsupported_reasoning_effort"
                assert len(calls) == before


def test_unverified_or_removed_aliases_do_not_run(gateway, monkeypatch):
    cli, cfg, calls = gateway
    cfg.codex_opus_efforts = "low,typo"
    cfg.codex_haiku_efforts = "none,high"
    cfg.codex_fable_efforts = "high"
    monkeypatch.setattr(models, "_MODEL_IDS", ["sonnet", "opus", "haiku"])
    assert [m["slug"] for m in cli.get(CATALOG).json()["models"]] == ["sonnet"]
    for slug in ("opus", "haiku", "fable", "gpt-6.3-astra", None):
        response = cli.post(RESPONSE, json={"model": slug, "input": "test"})
        assert response.status_code == 400 and response.json()["error"]["code"] == "model_not_found"
    assert not calls


def test_effort_environment(monkeypatch):
    monkeypatch.setenv("CCI_CODEX_OPUS_EFFORTS", "high,xhigh")
    monkeypatch.setenv("CCI_CODEX_FABLE_EFFORTS", "")
    monkeypatch.setenv("CCI_CODEX_HAIKU_EFFORTS", "none")
    s = Settings()
    assert (s.codex_opus_efforts, s.codex_fable_efforts, s.codex_haiku_efforts) == ("high,xhigh", "", "none")
