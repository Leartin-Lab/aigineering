"""Local CLI and HTTP share one signed Store without a Redis installation."""

import builtins
import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from aigineering.cli.main import cli
from aigineering.core.domain import load_genesis
from aigineering.core.sqlite_store import SQLiteStore
from aigineering.local_identity import load_actor_signer
from aigineering.protocol.candidate import (
    candidate_proposal_to_dict,
    create_candidate_proposal,
)
from aigineering.protocol.effect_builders import contract_declaration_effect
from aigineering.app.task_ops import prepare_task_contract


@pytest.fixture
def local_workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AIG_ACTOR_KEY_FILE", str(tmp_path / "identity/root.ed25519"))
    monkeypatch.delenv("AIGINEERING_REDIS_URL", raising=False)
    monkeypatch.delenv("AIGINEERING_COLLABORATION", raising=False)
    original = builtins.__import__

    def forbid_redis(name, *args, **kwargs):
        if name.split(".")[0] == "redis":
            raise AssertionError("local operations must not load the Redis client")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", forbid_redis)
    return CliRunner()


def invoke(runner, *args):
    result = runner.invoke(cli, [*args, "--json"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def test_local_cli_to_http_and_back_after_reopen(local_workspace, monkeypatch):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from aigineering.server.app import app

    runner = local_workspace
    invoke(runner, "domain", "init")
    task = invoke(
        runner,
        "task",
        "create",
        "--name",
        "report",
        "--description",
        "Write a report",
        "--output",
        "report",
    )
    with SQLiteStore.snapshot_from_path(".aig/store.db") as store:
        domain = load_genesis(store)
        before = store.get_runtime_revision()
    key = domain.root_keys[0]
    contract = prepare_task_contract(
        {"outputs": ("result",), "name": "second task", "budget": 2}
    )
    candidate = create_candidate_proposal(
        domain_id=domain.id,
        actor_id=key.actor_id,
        key_id=key.key_id,
        effects=(contract_declaration_effect(contract),),
        signer=load_actor_signer(),
        idempotency_key="local-api-task",
    )
    monkeypatch.setenv("AIGINEERING_OPERATOR_TOKEN", "test-op-token")
    op_headers = {"Authorization": "Bearer test-op-token"}
    with TestClient(app) as api:
        get_res = api.get("/contracts/" + task["contract_id"], headers=op_headers)
        assert get_res.status_code == 200, get_res.text
        assert get_res.json()["data"]["contract"]["id"] == task["contract_id"]
        response = api.post("/contracts", json=candidate_proposal_to_dict(candidate))
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["outcome"] == "committed"
        new_id = body["identifiers"]["contract_ids"][0]
    assert new_id in json.dumps(invoke(runner, "task", "status", new_id))
    events = invoke(runner, "task", "events", new_id, "--after", str(before))
    assert any(event["record_type"] == "contract.declared" for event in events["data"])
    assert all(event["revision"] > before for event in events["data"])


@pytest.mark.parametrize(
    "name,value",
    [
        ("AIGINEERING_REDIS_URL", "redis://private:secret@127.0.0.1:1/0"),
        ("AIGINEERING_COLLABORATION", "redis"),
        ("AIGINEERING_COLLABORATION", "typo"),
    ],
)
def test_explicit_backend_failure_precedes_workspace_creation(
    tmp_path, monkeypatch, name, value
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AIGINEERING_REDIS_URL", raising=False)
    monkeypatch.delenv("AIGINEERING_COLLABORATION", raising=False)
    monkeypatch.setenv(name, value)

    def missing():
        raise RuntimeError("secret")

    monkeypatch.setattr("aigineering.adapters.redis_query.redis_errors", missing)
    result = CliRunner().invoke(cli, ["domain", "init", "--json"])
    assert result.exit_code == 1
    assert json.loads(result.output)["ok"] is False
    assert "secret" not in result.output
    assert not Path(".aig/store.db").exists()


def test_explicit_local_overrides_an_inherited_url_but_not_redis_admin(
    local_workspace, monkeypatch
):
    from aigineering.app.runtime_env import collaboration_backend

    monkeypatch.setenv("AIGINEERING_REDIS_URL", "redis://127.0.0.1:1/0")
    monkeypatch.setenv("AIGINEERING_COLLABORATION", "local")
    invoke(local_workspace, "domain", "init")
    assert collaboration_backend() == "local"
    assert collaboration_backend("redis://localhost") == "redis"

    def missing():
        raise RuntimeError("no client")

    monkeypatch.setattr("aigineering.adapters.redis_query.redis_errors", missing)
    result = local_workspace.invoke(cli, ["redis", "status", "--json"])
    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["reason"] == "redis_unavailable"
    assert payload["required"] is False
