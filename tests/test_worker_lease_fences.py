"""A signed lease is timed at the writer, not on entry to the call."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Event
from unittest.mock import patch

import pytest

from aigineering import runtime
from aigineering.agent.mock import MockWorker
from aigineering.agent.worker import WorkerHost
from aigineering.core import worker_coordination
from aigineering.core.record_conflict import ClaimBindingConflict
from aigineering.core.sqlite_store import SQLiteStore
from test_worker_coordination_auth import _world


@pytest.fixture
def clock(monkeypatch):
    class Clock(datetime):
        current = datetime.now(timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz)

    monkeypatch.setattr("datetime.datetime", Clock)
    monkeypatch.setattr(runtime, "datetime", Clock)
    return Clock


def _pull(store, adapter):
    return runtime.claim_next_package(
        store,
        worker_id=adapter.worker_id,
        lease_seconds=10,
        claim_candidate=adapter.claim_candidate(request_id="first", lease_seconds=10),
    )


def _renew(store, adapter, package):
    return store.renew_claim(
        package.claim_id,
        package.claim_epoch,
        adapter.worker_id,
        lease_seconds=120,
        claim_candidate=adapter.renewal_candidate(
            package, request_id="second", lease_seconds=120
        ),
    )


def _after_writer_wait(store, path, clock, operation):
    started = Event()
    with SQLiteStore(path) as other, ThreadPoolExecutor(1) as pool:
        with other.candidate_transaction():
            store._conn.set_trace_callback(
                lambda sql: started.set() if sql == "BEGIN IMMEDIATE" else None
            )
            job = pool.submit(operation)
            assert started.wait(5) and not job.done()
            clock.current += timedelta(seconds=11)
        try:
            return job.result(timeout=5)
        finally:
            store._conn.set_trace_callback(None)


def test_signed_lease_starts_after_writer_wait_and_cannot_renew_across_expiry(
    tmp_path, clock
):
    path = str(tmp_path / "wait.db")
    store, *_, adapter, contract = _world(path)
    with store:
        claimed = _after_writer_wait(store, path, clock, lambda: _pull(store, adapter))
        pkg = claimed.package
        assert datetime.fromisoformat(pkg.lease_until) == clock.current + timedelta(
            seconds=10
        )
        before = store.get_runtime_revision()
        assert (
            _after_writer_wait(store, path, clock, lambda: _renew(store, adapter, pkg))
            is None
        )
        assert store.get_runtime_revision() == before
        assert store.get_claim(contract.id)["lease_until"] == pkg.lease_until
    with SQLiteStore(path) as reopened:
        assert reopened.get_runtime_revision() == before
        assert not reopened.scan_runtime_records(record_type="claim.renewed")


@pytest.mark.parametrize("delta", [0, 1])
def test_signed_renewal_checks_deadline_after_authentication(
    tmp_path, clock, monkeypatch, delta
):
    store, *_, adapter, contract = _world(str(tmp_path / "renew.db"))
    with store:
        pkg = _pull(store, adapter).package
        before = store.get_runtime_revision()
        validate = worker_coordination.validate_worker_renewal_candidate

        def delayed(*args, **kwargs):
            records = validate(*args, **kwargs)
            clock.current = datetime.fromisoformat(pkg.lease_until) + timedelta(
                microseconds=delta
            )
            return records

        monkeypatch.setattr(
            worker_coordination, "validate_worker_renewal_candidate", delayed
        )
        result = _renew(store, adapter, pkg)
        if delta:
            assert result is None
            assert store.get_runtime_revision() == before
            assert store.get_claim(contract.id)["lease_until"] == pkg.lease_until
        else:
            assert datetime.fromisoformat(
                result["lease_until"]
            ) == clock.current + timedelta(seconds=120)


@pytest.mark.parametrize(
    "state", ["expired", "renewed", "released", "wrong_epoch", "wrong_package"]
)
def test_dispatch_uses_current_matching_lease(tmp_path, clock, state):
    store, _, _, genesis, _, key, adapter, contract = _world(
        str(tmp_path / "dispatch.db")
    )
    with store:
        claimed = _pull(store, adapter)
        pkg = claimed.package
        worker = MockWorker(
            {"first": '/exec {"outputs":{"first_result":"ok"}}'}, worker_id=key.actor_id
        )
        host = WorkerHost(worker, genesis, key, adapter.signer)
        if state in {"renewed", "expired"}:
            if state == "renewed":
                assert _renew(store, adapter, pkg)
            clock.current += timedelta(seconds=11)
        elif state == "released":
            store.mark_claim_released(pkg.claim_id)
        else:
            changes = (
                {"claim_epoch": pkg.claim_epoch + 1}
                if state == "wrong_epoch"
                else {"package_id": "", "budget_remaining": pkg.budget_remaining + 1}
            )
            claimed = replace(claimed, package=replace(pkg, **changes))
        before = store.get_runtime_revision()
        with patch.object(worker, "invoke", wraps=worker.invoke) as invoked:
            if state == "renewed":
                keeper = runtime._ClaimLeaseKeeper(claimed, store, host)
                assert keeper._lease_seconds == 109
                assert runtime.execute_claimed_package(claimed, host, store)["complete"]
                invoked.assert_called_once()
            else:
                with pytest.raises(ClaimBindingConflict, match="before invocation"):
                    runtime.execute_claimed_package(claimed, host, store)
                invoked.assert_not_called()
                assert store.get_runtime_revision() == before
                assert not store.get_assets_by_name(contract.outputs[0])


@pytest.mark.parametrize("mode", ["once", "target", "quick"])
def test_run_reports_skipped_dispatch_without_invocation(tmp_path, monkeypatch, mode):
    import json
    from click.testing import CliRunner
    from aigineering.cli.main import cli

    class Late(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(days=1)

    runner = CliRunner()
    with runner.isolated_filesystem(temp_dir=str(tmp_path)):
        assert runner.invoke(cli, ["domain", "init"]).exit_code == 0
        args = ["goal"]
        if mode != "quick":
            created = runner.invoke(
                cli,
                ["task", "create", "--name", "lease", "--output", "result", "--json"],
            )
            task_id = json.loads(created.output)["contract_id"]
            args = ["--once"] if mode == "once" else ["--task", task_id]
        monkeypatch.setattr(runtime, "datetime", Late)
        with patch.object(MockWorker, "invoke") as invoke:
            result = runner.invoke(cli, ["run", *args, "--worker", "mock", "--json"])
            invoke.assert_not_called()
        assert result.exit_code == 1, result.output
        payload = json.loads(result.output)
        assert payload["stop_reason"] == "claim_unavailable"
        assert payload["worker_failure_details"] == [
            {
                "kind": "dispatch_skipped",
                "category": "claim_unavailable",
                "status": "not_invoked",
            }
        ]
        assert "not invoked" in payload["error"]
        assert "invocation failed" not in result.output
