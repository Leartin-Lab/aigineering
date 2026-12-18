"""Historical inspection uses one snapshot without changing current eligibility."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from aigineering.cli.main import cli
from aigineering.core.sqlite_store import SQLiteStore
from aigineering.protocol.runtime_record import create_runtime_record
from aigineering.redis_collaboration import RedisCollaborationService
from aigineering.task_publication import prepare_task_contract
from tests.conftest import candidate_runtime

READERS = "assignments priorities dependencies comments holds promotions handoffs edits revisions".split()


@pytest.fixture
def workspace(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AIGINEERING_REDIS_URL", "redis://localhost")
    monkeypatch.setattr(
        "aigineering.adapters.redis_query.redis_client",
        lambda url: SimpleNamespace(ping=lambda: True),
    )
    monkeypatch.setattr(
        "aigineering.adapters.redis_query.redis_errors", lambda: (ConnectionError,)
    )
    syncs = []
    monkeypatch.setattr(
        RedisCollaborationService, "sync", lambda self: syncs.append(self._store)
    )
    with SQLiteStore(".aig/store.db") as store:
        contract = candidate_runtime(store).accept_contract(
            prepare_task_contract(
                {"outputs": ("result",), "name": "history", "budget": 5}
            )
        )
        revision = store.get_runtime_revision()
    return contract.id, revision, syncs


@pytest.mark.parametrize("command", READERS)
def test_history_snapshot_and_errors(workspace, command):
    task, revision, syncs = workspace
    runner = CliRunner()
    result = runner.invoke(cli, ["task", command, task, "--json"])
    assert result.exit_code == 0, (result.output, result.exception)
    payload = json.loads(result.output)
    assert payload["revision"] == revision
    data = payload["data"]
    assert (data["history"] if isinstance(data, dict) else data) == []
    assert len(syncs) == 1
    with SQLiteStore.snapshot_from_path(".aig/store.db") as store:
        assert store.get_runtime_revision() == revision
    for target, error in (("missing", "not_found"), (" ", "invalid_input")):
        result = runner.invoke(cli, ["task", command, target, "--json"])
        assert result.exit_code == 1
        assert json.loads(result.output)["error"]["code"] == error
    with runner.isolated_filesystem():
        result = runner.invoke(cli, ["task", command, task, "--json"])
        assert result.exit_code == 1
        assert json.loads(result.output)["error"]["code"] == "workspace_not_initialized"
        assert not Path(".aig/store.db").exists()


def test_assignment_head_uses_validated_historical_worker(workspace):
    task, _, syncs = workspace
    record = create_runtime_record(
        "claim.assignment.changed",
        {
            "actor_id": "operator",
            "candidate_id": "candidate",
            "key_id": "key",
            "contract_id": task,
            "previous_assignment_id": "",
            "worker_id": "worker:example",
            "reason": "test history",
        },
        causal_parents=("receipt",),
    )
    with SQLiteStore(".aig/store.db") as store:
        revision = store.append_runtime_record(record)
    runner = CliRunner()
    result = runner.invoke(cli, ["task", "assignments", task, "--json"])
    data = json.loads(result.output)["data"]
    assert data["historical_worker_id"] == "worker:example"
    assert data["history"][0]["revision"] == revision
    assert len(syncs) == 1
    result = runner.invoke(cli, ["task", "assignments", task])
    assert "recorded Worker: worker:example" in result.output


def test_historical_priority_keeps_provenance_validation(workspace):
    from aigineering.plugins.task_priority import PRIORITY_FACT

    task, _, _ = workspace
    with SQLiteStore(".aig/store.db") as store:
        store.append_runtime_record(
            create_runtime_record(PRIORITY_FACT, {"contract_id": task, "priority": 7})
        )
    result = CliRunner().invoke(cli, ["task", "priorities", task, "--json"])
    assert result.exit_code == 1
    assert json.loads(result.output)["error"]["code"] == "internal_error"


def test_history_relay_failure_is_not_a_missing_task(workspace, monkeypatch):
    task, _, _ = workspace
    from aigineering.redis_collaboration import RedisCollaborationUnavailable

    def unavailable(service):
        raise RedisCollaborationUnavailable("Relay unavailable")

    monkeypatch.setattr(RedisCollaborationService, "sync", unavailable)
    result = CliRunner().invoke(cli, ["task", "assignments", task, "--json"])
    assert result.exit_code == 1
    assert json.loads(result.output)["error"] == "redis_unavailable"
