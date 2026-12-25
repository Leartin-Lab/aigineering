"""Signed operator funding through the public CLI and ordinary Worker path."""

from __future__ import annotations

import json
import os

from click.testing import CliRunner
import pytest

from aigineering import local_signing as local_publication
from aigineering.cli.main import cli
from aigineering.core.sqlite_store import SQLiteStore
from aigineering.local_identity import ensure_local_worker_host
from aigineering.protocol.types import Candidate
from aigineering.runtime import (
    WorkerExecutionError,
    WorkerInvocationError,
    claim_next_package,
    execute_claimed_package,
)
from aigineering.app.runtime_env import RedisSyncPending


def test_funding_cli_keeps_pending_ids_and_replays_after_reopen(tmp_path, monkeypatch):
    redis_url = os.getenv("AIG_REDIS_TEST_URL")
    if not redis_url:
        pytest.skip("set AIG_REDIS_TEST_URL to exercise the operational CLI")

    class FixtureWorker:
        worker_id = "worker:funding-cli-fixture"
        failing = True

        def invoke(self, _contract, _assets):
            if self.failing:
                raise WorkerExecutionError("fixture_timeout", "synthetic failure")
            return Candidate(
                worker_id=self.worker_id,
                raw_output='/exec {"outputs":{"report":"fixture result"}}',
            )

    monkeypatch.setenv("AIGINEERING_REDIS_URL", redis_url)
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()

    def invoke(*args, code=0):
        result = runner.invoke(cli, [*args, "--json"])
        assert result.exit_code == code, result.output
        return json.loads(result.stdout)

    invoke("domain", "init")
    original = invoke(
        "task",
        "create",
        "--name",
        "fixture root",
        "--output",
        "report",
        "--budget",
        "3",
    )["contract_id"]
    worker = FixtureWorker()
    database = tmp_path / ".aig" / "store.db"
    with SQLiteStore(database) as store:
        host = ensure_local_worker_host(store, worker)
        claim = claim_next_package(
            store, worker_id=host.worker_id, contract_id=original
        )
        assert claim is not None
        with pytest.raises(WorkerInvocationError, match="claim was released"):
            execute_claimed_package(claim, host, store)
        assert store.get_claim(original)["status"] == "released"

    def interrupted_relay(_store, *, decision):
        raise RedisSyncPending(
            accepted=decision.accepted,
            decision=decision,
            revision=_store.get_runtime_revision(),
        )

    request = (
        "fund-recovery",
        "--contract",
        original,
        "--budget",
        "2",
        "--request-id",
        "approval-1",
    )
    with monkeypatch.context() as relay:
        relay.setattr(local_publication, "sync_runtime", interrupted_relay)
        pending = invoke(*request, code=1)
    assert pending["error"] == "redis_sync_pending"
    assert pending["candidate_accepted"] is True and pending["facts_retained"] is True
    accepted = pending["data"]
    assert accepted["source_contract_id"] == original
    assert accepted["budget"] == 2
    successor = accepted["successor_contract_id"]
    assert successor != original
    for key in ("candidate_id", "receipt_id", "declaration_id", "grant_id", "head_id"):
        assert accepted[key]

    with SQLiteStore(database) as store:
        before = store.get_runtime_revision()
    replay = invoke(*request)
    assert replay["data"] == accepted
    assert replay["revision"] == pending["revision"]
    with SQLiteStore(database) as store:
        assert store.get_runtime_revision() == before
        worker.failing = False
        resumed = claim_next_package(
            store, worker_id=host.worker_id, contract_id=successor
        )
        assert resumed is not None
        output = execute_claimed_package(resumed, host, store)
        assert output["status"] == "accepted"
        assert store.get_claim(original)["status"] == "released"
        assert store.get_runtime_record(accepted["grant_id"]).payload["amount"] == 2
        assert store.get_assets_by_name("report")[0].content == "fixture result"

    assert invoke("task", "status", original)["status"] == "completed"
