"""Local heterogeneous fleet tests over independent SQLite connections."""

from __future__ import annotations

import json
from concurrent.futures import Future
from threading import Barrier, Event
from types import SimpleNamespace

import pytest

from aigineering.cli._candidate import commit_local_effects, require_accepted
from aigineering.core.control_plane import (
    bind_contract_label_assets,
    build_control_plane_asset,
    build_control_plane_contract,
)
from aigineering.core.capability_descriptors import create_tool_descriptor
from aigineering.core.ids import hash_contract_current
from aigineering.core.runtime_projection import RuntimeProjection
from aigineering.core.sqlite_store import SQLiteStore
from aigineering.core.tools import ToolRegistry
from aigineering.core.worker_routing import WorkerRegistration
from aigineering.fleet_config import (
    FleetWorkerSpec,
    build_fleet_worker,
    load_fleet_config,
)
from aigineering.local_fleet import FleetHost, run_local_cycle, run_local_fleet
import aigineering.local_fleet as local_fleet_module
from aigineering.local_identity import ensure_local_domain, ensure_local_worker_host
from aigineering.protocol.effect_builders import (
    asset_proposal_effect,
    contract_declaration_effect,
)
from aigineering.protocol.types import Candidate, Contract, ToolSpec
from aigineering.plugins.task_semantics import method_payload
from aigineering.agent.tool_worker import ToolWorker
from aigineering.runtime_services import RedisSyncPending


def _delay_fleet_join(monkeypatch, terminal, *, early_failure=None):
    """Complete queued slots during join, after the coordinator has stopped."""
    joined = Event()

    class JoiningExecutor:
        def __init__(self, max_workers):
            self.pending = []

        def __enter__(self):
            return self

        def submit(self, function, *args):
            future = Future()
            if early_failure is not None and args[1].host.kind == "first":
                future.set_exception(early_failure)
            else:
                self.pending.append((function, args, future))
            return future

        def __exit__(self, *_exc):
            for function, args, future in self.pending:
                try:
                    future.set_result(function(*args))
                except BaseException as error:
                    future.set_exception(error)
            joined.set()

    def final_projection(*_args):
        assert joined.is_set()
        return {"status": "completed" if terminal == "complete" else "running"}

    fleet = local_fleet_module
    monkeypatch.setattr(fleet, "ThreadPoolExecutor", JoiningExecutor)
    monkeypatch.setattr(
        fleet,
        "SQLiteStore",
        lambda _: SimpleNamespace(
            get_contract=lambda cid: SimpleNamespace(id=cid),
            close=lambda: None,
        ),
    )
    monkeypatch.setattr(
        fleet,
        "RuntimeProjection",
        lambda *_: SimpleNamespace(
            contract_view=lambda _: SimpleNamespace(terminal=terminal),
        ),
    )
    monkeypatch.setattr(fleet, "_final_target_projection", final_projection)
    monkeypatch.setattr(fleet, "require_collaboration", lambda: None)
    monkeypatch.setattr(fleet, "ensure_local_runtime_publishers", lambda _: {})
    monkeypatch.setattr(fleet, "run_runtime_maintenance_step", lambda *a, **k: None)
    monkeypatch.setattr(fleet, "sync_runtime", lambda _: None)


def test_fleet_result_includes_capture_warning_completed_during_executor_join(
    monkeypatch,
):
    joined_slot = []

    _delay_fleet_join(monkeypatch, "complete")

    def finish_slot(_db, _host, _stop, _report, _interval, _target, warnings):
        warnings.append("capture_unavailable")
        joined_slot.append(True)

    monkeypatch.setattr(local_fleet_module, "_run_slot", finish_slot)
    result = run_local_fleet(
        "unused.sqlite",
        (FleetHost(object()),),
        target_contract_id="task:fleet-test",
    )
    assert result.completed is True
    assert joined_slot and not result.worker_errors
    assert result.capture_warnings == ("capture_unavailable",)
    assert result.projection == {"status": "completed"}


@pytest.mark.parametrize(
    ("mode", "terminal", "timeout", "expected_status"),
    [
        ("terminal", "complete", 2, "complete"),
        ("timeout", None, 0, "timed_out"),
        ("first_error", None, 2, "worker_error"),
    ],
)
def test_late_unexpected_future_is_reported_safely_after_executor_join(
    monkeypatch, mode, terminal, timeout, expected_status
):
    late_secret = "PRIVATE_LATE_EXCEPTION_SENTINEL"
    first_secret = "PRIVATE_FIRST_EXCEPTION_SENTINEL"
    _delay_fleet_join(
        monkeypatch,
        terminal,
        early_failure=RuntimeError(first_secret) if mode == "first_error" else None,
    )

    def late_slot(*_args):
        raise RuntimeError(late_secret)

    monkeypatch.setattr(local_fleet_module, "_run_slot", late_slot)

    hosts = tuple(
        FleetHost(SimpleNamespace(kind=kind))
        for kind in (("first", "late") if mode == "first_error" else ("late",))
    )
    result = run_local_fleet(
        "unused.sqlite",
        hosts,
        target_contract_id="task:late-future",
        timeout=timeout,
        poll_interval=0.001,
    )

    assert result.status == expected_status
    assert hasattr(result, "worker_failure_details")
    assert any(
        detail.get("kind") == "slot_error"
        and detail.get("category") == "unexpected_exception"
        for detail in result.worker_failure_details
    )
    assert sum(
        detail.get("kind") == "slot_error" for detail in result.worker_failure_details
    ) == (2 if mode == "first_error" else 1)
    assert late_secret not in repr(result)
    assert first_secret not in repr(result)


def test_invocation_diagnostic_failure_does_not_echo_unproven_claim_ids(monkeypatch):
    class Package:
        claim_id = "lease:" + "a" * 64
        package_id = "pkg:" + "b" * 64
        claim_epoch = 1

    claimed = type(
        "Claimed",
        (),
        {
            "contract": type("Contract", (), {"id": "task:unavailable"})(),
            "package": Package(),
            "worker_id": "worker:unavailable",
        },
    )()

    def unavailable(*_args):
        raise ValueError("PRIVATE_DIAGNOSTIC_EXCEPTION")

    monkeypatch.setattr(
        "aigineering.run_failure_diagnostics.task_invocation_failure_binding",
        unavailable,
    )
    detail = local_fleet_module._invocation_failure_detail(object(), claimed)
    assert detail == {
        "kind": "invocation_failure",
        "status": "diagnostic_unavailable",
        "category": "diagnostic_unavailable",
    }
    assert "task:unavailable" not in repr(detail)
    assert "lease:" not in repr(detail)
    assert "PRIVATE_DIAGNOSTIC_EXCEPTION" not in repr(detail)


def test_persistent_fleet_keeps_tuple_and_uses_shared_safe_failure_formatter(
    monkeypatch,
):
    failed = Event()
    stop_event = Event()
    claim_id = "lease:" + "c" * 64
    contract_id = "task:persistent-failure"
    details = {
        "kind": "invocation_failure",
        "status": "invocation_failed",
        "contract_id": contract_id,
        "claim_id": claim_id,
        "package_id": "pkg:" + "d" * 64,
        "worker_id": "worker:persistent",
        "category": "provider_error",
        "status_code": 503,
    }
    claimed = type(
        "Claimed",
        (),
        {
            "contract": type("Contract", (), {"id": contract_id})(),
            "package": object(),
            "worker_id": "worker:persistent",
        },
    )()

    class FakeStore:
        def __init__(self, _path):
            pass

        def get_runtime_revision(self):
            return 0

        def close(self):
            pass

    class Permit:
        def release(self):
            pass

    class Gate:
        closed = False

        def admit(self):
            return None if self.closed else Permit()

        def close(self):
            self.closed = True

    class Waiter:
        def wait(self, *_args, **_kwargs):
            return None

    attempts = 0

    def claim_one(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        return claimed if attempts == 1 else None

    def fail_invocation(*_args, **_kwargs):
        failed.set()
        raise local_fleet_module.WorkerInvocationError("PRIVATE_EXCEPTION_BODY")

    monkeypatch.setattr(local_fleet_module, "SQLiteStore", FakeStore)
    monkeypatch.setattr(
        local_fleet_module, "ensure_local_runtime_publishers", lambda _store: {}
    )
    monkeypatch.setattr(local_fleet_module, "require_collaboration", lambda: None)
    monkeypatch.setattr(local_fleet_module, "claim_fleet_slot", claim_one)
    monkeypatch.setattr(local_fleet_module, "execute_captured_package", fail_invocation)
    monkeypatch.setattr(
        local_fleet_module,
        "_invocation_failure_detail",
        lambda _store, _claimed: details,
    )
    monkeypatch.setattr(local_fleet_module, "sync_runtime", lambda _store: None)
    monkeypatch.setattr(
        local_fleet_module, "collaboration_service", lambda _store: Waiter()
    )
    errors = local_fleet_module.run_persistent_local_fleet(
        "unused.sqlite",
        (FleetHost(object()),),
        gate=Gate(),
        stop_event=stop_event,
        stop_requested=failed.is_set,
        poll_interval=0.001,
    )
    assert isinstance(errors, tuple)
    assert len(errors) == 1
    assert contract_id in errors[0] and claim_id in errors[0]
    assert "provider_error" in errors[0]
    assert "PRIVATE_EXCEPTION_BODY" not in errors[0]


def test_persistent_fleet_surfaces_failure_when_future_is_done_before_loop(
    monkeypatch,
):
    failure = RuntimeError("PRIVATE_PERSISTENT_SLOT_SENTINEL")

    class AlreadyFailedFuture:
        def done(self):
            return True

        def cancelled(self):
            return False

        def exception(self):
            return failure

    class AlreadyDoneExecutor:
        def __init__(self, max_workers):
            assert max_workers == 1

        def __enter__(self):
            return self

        def submit(self, *_args, **_kwargs):
            return AlreadyFailedFuture()

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(local_fleet_module, "ThreadPoolExecutor", AlreadyDoneExecutor)
    with pytest.raises(RuntimeError) as raised:
        local_fleet_module.run_persistent_local_fleet(
            "unused.sqlite",
            (FleetHost(object()),),
            gate=local_fleet_module.PullAdmissionGate(),
            stop_event=Event(),
            stop_requested=lambda: False,
        )
    assert raised.value is failure


class _ConcurrentWorker:
    def __init__(self, worker_id: str, capability: str, barrier: Barrier) -> None:
        self.worker_id = worker_id
        self.capability = capability
        self.barrier = barrier

    def registration(self) -> WorkerRegistration:
        return WorkerRegistration(
            self.worker_id,
            capabilities=() if self.capability is None else (self.capability,),
            capacity=1,
            profile_id=f"test:{self.capability}",
        )

    def invoke(self, contract: Contract, disclosed_assets: list) -> Candidate:
        del disclosed_assets
        self.barrier.wait(timeout=2)
        return Candidate(
            worker_id=self.worker_id,
            raw_output="/exec "
            + json.dumps(
                {
                    "outputs": {
                        name: f"{self.worker_id}:{name}" for name in contract.outputs
                    }
                }
            ),
        )


class _RepairingWorker:
    def __init__(self) -> None:
        self.worker_id = "worker:repairing"
        self.disclosures: list[tuple[str, ...]] = []

    def registration(self) -> WorkerRegistration:
        return WorkerRegistration(self.worker_id, capabilities=("text.extract",))

    def invoke(self, contract: Contract, disclosed_assets: list) -> Candidate:
        self.disclosures.append(tuple(asset.name for asset in disclosed_assets))
        if contract.origin != "recovery":
            return Candidate(
                worker_id=self.worker_id,
                raw_output='/exec {"outputs":{"wrong_name":"malformed"}}',
            )
        return Candidate(
            worker_id=self.worker_id,
            raw_output="/exec "
            + json.dumps(
                {"outputs": {name: "repaired with skill" for name in contract.outputs}}
            ),
        )


class _CycleWorker:
    def __init__(self, worker_id="worker:cycle", capability="text.extract", *, delay=0):
        self.worker_id = worker_id
        self.capability = capability
        self.delay = delay
        self.invocations = []

    def registration(self):
        return WorkerRegistration(
            self.worker_id,
            capabilities=() if self.capability is None else (self.capability,),
            profile_id=f"test:{self.capability}",
        )

    def invoke(self, contract, disclosed_assets):
        del disclosed_assets
        self.invocations.append(contract.id)
        if self.delay:
            import time

            time.sleep(self.delay)
        return Candidate(
            worker_id=self.worker_id,
            raw_output="/exec "
            + json.dumps(
                {"outputs": {name: f"accepted:{name}" for name in contract.outputs}}
            ),
        )


class _PlanCycleWorker(_CycleWorker):
    def invoke(self, contract, disclosed_assets):
        del disclosed_assets
        self.invocations.append(contract.id)
        if contract.origin != "plan":
            return Candidate(
                worker_id=self.worker_id,
                raw_output='/plan {"reason":"decompose the research task"}',
            )
        return super().invoke(contract, ())


def _prepare_local_cycle_case(tmp_path, monkeypatch, worker, contracts=()):
    tmp_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AIG_ACTOR_KEY_FILE", str(tmp_path / "root.ed25519"))
    monkeypatch.setattr(local_fleet_module, "require_collaboration", lambda: None)
    monkeypatch.setattr(local_fleet_module, "sync_runtime", lambda _store: None)
    monkeypatch.setattr(
        "aigineering.local_publication.require_collaboration", lambda: None
    )
    monkeypatch.setattr(
        "aigineering.local_publication.sync_runtime", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr("aigineering.application.require_redis", lambda *_args: None)
    monkeypatch.setattr(
        "aigineering.runtime_services.sync_runtime", lambda *_args, **_kwargs: None
    )
    db_path = str(tmp_path / "cycle.sqlite")
    store = SQLiteStore(db_path)
    ensure_local_domain(store)
    if contracts:
        require_accepted(
            commit_local_effects(
                store,
                tuple(contract_declaration_effect(item) for item in contracts),
                idempotency_key="cycle-test-contracts:" + worker.worker_id,
            )
        )
    host = ensure_local_worker_host(store, worker)
    return db_path, store, host


def _child_contract(parent, *, name, output, capability):
    fields = {
        "name": name,
        "description": f"Produce {output}.",
        "inputs": (),
        "outputs": (output,),
        "activation": "",
        "budget": 1,
        "tool_scope": (),
        "labels": (),
        "worker_capabilities": (capability,),
        "worker_pools": (),
        "origin": "plan",
        "parent_id": parent.id,
    }
    return Contract(id=hash_contract_current(**fields), **fields)


class _ParallelToolOrchestrator:
    worker_id = "worker:parallel-orchestrator"

    def __init__(self) -> None:
        self.disclosures: list[tuple[str, ...]] = []

    def registration(self) -> WorkerRegistration:
        return WorkerRegistration(self.worker_id, capabilities=("orchestrate",))

    def invoke(self, contract: Contract, disclosed_assets: list) -> Candidate:
        names = tuple(asset.name for asset in disclosed_assets)
        self.disclosures.append(names)
        if contract.origin != "continuation":
            return Candidate(
                worker_id=self.worker_id,
                raw_output="/parallel_tool "
                + json.dumps(
                    {
                        "calls": [
                            {"id": "search", "name": "search", "args": {"q": "a"}},
                            {"id": "lookup", "name": "lookup", "args": {"q": "b"}},
                        ],
                        "join": "all",
                    }
                ),
            )
        return Candidate(
            worker_id=self.worker_id,
            raw_output='/exec {"outputs":{"report":"joined observations"}}',
        )


def test_fleet_config_parses_explicit_worker_profiles(tmp_path):
    config = tmp_path / "workers.toml"
    config.write_text(
        """
[fleet]
db_path = ".aig/test.db"
poll_interval = 0.05

[[workers]]
id = "cheap"
kind = "llm"
model = "cheap-model"
capabilities = ["text.extract"]
pools = ["economy"]
capacity = 4
max_output_tokens = 3072
thinking_mode = "disabled"
effect_capabilities = ["asset.attest"]

[[workers]]
id = "tools"
kind = "tool"
tool_registry = "examples.ai4s.tools:build_registry"
capacity = 2
""".strip(),
        encoding="utf-8",
    )

    parsed = load_fleet_config(config)

    assert parsed.poll_interval == 0.05
    assert parsed.workers[0].worker_id == "cheap"
    assert parsed.workers[0].capabilities == ("text.extract",)
    assert parsed.workers[0].capacity == 4
    assert parsed.workers[0].max_output_tokens == 3072
    assert parsed.workers[0].thinking_mode == "disabled"
    assert parsed.workers[0].effect_capabilities == ("asset.attest",)
    assert parsed.workers[1].kind == "tool"


@pytest.mark.parametrize(
    ("field", "value"),
    (("capacity", '"2"'), ("max_retries", "true"), ("timeout", '"2"')),
)
def test_fleet_config_rejects_coerced_scalar_types(tmp_path, field, value):
    config = tmp_path / "invalid-workers.toml"
    config.write_text(
        f'[[workers]]\nid = "worker"\nkind = "llm"\nmodel = "model"\n{field} = {value}\n',
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match=field):
        load_fleet_config(config)


@pytest.mark.parametrize(
    "field_value",
    (("timeout", "0.0"), ("timeout", "nan"), ("timeout", "inf"), ("max_retries", "-1")),
)
def test_fleet_config_rejects_invalid_retry_and_timeout(field_value, tmp_path):
    field, value = field_value
    config = tmp_path / "invalid-workers.toml"
    config.write_text(
        f'[[workers]]\nid = "worker"\nkind = "llm"\nmodel = "model"\n{field} = {value}\n',
        encoding="utf-8",
    )

    with pytest.raises(ValueError):
        load_fleet_config(config)


def test_fleet_worker_preserves_fractional_timeout():
    worker = build_fleet_worker(
        FleetWorkerSpec(worker_id="worker", kind="llm", model="model", timeout=0.5)
    )

    assert worker._timeout == 0.5


def test_local_fleet_executes_specialized_tasks_concurrently(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db_path = str(tmp_path / "fleet.db")
    store = SQLiteStore(db_path)
    ensure_local_domain(store)
    unrelated = build_control_plane_contract(
        name="unrelated-workspace-root",
        description="Must not be claimed by a fleet assigned to another root.",
        outputs=("unrelated_result",),
        worker_capabilities=("text.extract",),
    )
    require_accepted(
        commit_local_effects(
            store,
            (contract_declaration_effect(unrelated),),
            idempotency_key="fleet-unrelated-root",
        )
    )
    root = build_control_plane_contract(
        name="root",
        outputs=("cheap_result", "deep_result"),
        budget=2,
        worker_capabilities=("root.orchestrator",),
        delegation_capabilities=("text.extract", "reasoning.deep"),
    )

    def child(name: str, output: str, capability: str) -> Contract:
        fields = {
            "name": name,
            "description": f"Produce {output}",
            "inputs": (),
            "outputs": (output,),
            "activation": "",
            "budget": 1,
            "tool_scope": (),
            "labels": (),
            "worker_capabilities": (capability,),
            "worker_pools": (),
            "origin": "plan",
            "parent_id": root.id,
        }
        return Contract(id=hash_contract_current(**fields), **fields)

    cheap_task = child("cheap", "cheap_result", "text.extract")
    deep_task = child("deep", "deep_result", "reasoning.deep")
    require_accepted(
        commit_local_effects(
            store,
            tuple(
                contract_declaration_effect(item)
                for item in (root, cheap_task, deep_task)
            ),
            idempotency_key="fleet-concurrency-setup",
        )
    )
    barrier = Barrier(2)
    cheap = _ConcurrentWorker("worker:cheap", "text.extract", barrier)
    deep = _ConcurrentWorker("worker:deep", "reasoning.deep", barrier)
    hosts = tuple(
        FleetHost(ensure_local_worker_host(store, worker)) for worker in (cheap, deep)
    )
    store.close()

    result = run_local_fleet(
        db_path,
        hosts,
        target_contract_id=root.id,
        timeout=5,
        poll_interval=0.01,
    )

    assert result.completed is True
    assert result.status == "complete"
    assert result.projection["status"] == "completed"
    assert set(result.projection["outputs"]) == {"cheap_result", "deep_result"}
    reopened = SQLiteStore(db_path)
    try:
        assert reopened.get_assets_by_name("cheap_result")
        assert reopened.get_assets_by_name("deep_result")
        assert not reopened.get_assets_by_name("unrelated_result")
        assert not any(
            record.payload.get("contract_id") == unrelated.id
            for _, record in reopened.scan_runtime_records(record_type="claim.granted")
        )
    finally:
        reopened.close()


@pytest.mark.parametrize("concurrent_recovery", [False, True])
def test_local_fleet_recovers_bad_output_with_frozen_skill_context(
    tmp_path, monkeypatch, concurrent_recovery
):
    if concurrent_recovery:
        recovery_barrier = Barrier(2)
        from aigineering.core.commitment import CandidateCommitter

        original_commit = CandidateCommitter.commit

        def synchronized_recovery(committer, candidate, *args, **kwargs):
            if any(
                effect.effect_type == "contract.declare"
                and effect.payload["contract"].get("origin") == "recovery"
                for effect in candidate.effects
            ):
                recovery_barrier.wait(timeout=5)
            return original_commit(committer, candidate, *args, **kwargs)

        monkeypatch.setattr(CandidateCommitter, "commit", synchronized_recovery)
    monkeypatch.chdir(tmp_path)
    db_path = str(tmp_path / "recovery-fleet.db")
    store = SQLiteStore(db_path)
    ensure_local_domain(store)
    skill = build_control_plane_asset(
        name="_skill_content_extract_evidence",
        content="Always emit exactly the declared evidence output.",
        origin="skill",
        trust_tier="configured",
        allow_protected=True,
    )
    require_accepted(
        commit_local_effects(
            store,
            (asset_proposal_effect(skill),),
            idempotency_key="fleet-recovery-skill",
        )
    )
    stored_skill = store.get_assets_by_name(skill.name)[0]
    root = build_control_plane_contract(
        name="recoverable_root",
        outputs=("evidence",),
        budget=2,
        labels=(skill.name,),
        context_asset_ids=(stored_skill.id,),
        worker_capabilities=("root.orchestrator",),
        delegation_capabilities=("text.extract",),
    )
    fields = {
        "name": "extract_evidence",
        "description": "Extract one evidence fact using the bound Skill.",
        "inputs": (),
        "outputs": ("evidence",),
        "activation": "",
        "budget": 1,
        "tool_scope": (),
        "labels": (skill.name,),
        "context_asset_ids": (stored_skill.id,),
        "worker_capabilities": ("text.extract",),
        "worker_pools": (),
        "origin": "plan",
        "parent_id": root.id,
    }
    task = Contract(id=hash_contract_current(**fields), **fields)
    task = bind_contract_label_assets(task, store)
    require_accepted(
        commit_local_effects(
            store,
            tuple(contract_declaration_effect(item) for item in (root, task)),
            idempotency_key="fleet-recovery-tasks",
        )
    )
    worker = _RepairingWorker()
    host = FleetHost(ensure_local_worker_host(store, worker))
    store.close()

    result = run_local_fleet(
        db_path,
        (host,),
        target_contract_id=root.id,
        timeout=5,
        poll_interval=0.01,
    )

    assert result.completed is True
    reopened = SQLiteStore(db_path)
    try:
        recovery = next(
            contract
            for contract in reopened.get_all_contracts()
            if contract.origin == "recovery"
        )
        assert recovery.labels == task.labels
        assert recovery.context_asset_ids == task.context_asset_ids
        assert reopened.get_assets_by_name("evidence")[0].created_by == recovery.id
        assert reopened.scan_runtime_records(record_type="candidate.rejected")
        assert not reopened.scan_runtime_records(
            record_type="candidate_rejection.recovery_scheduled"
        )
        (declaration,) = (
            row
            for _, row in reopened.scan_runtime_records(record_type="contract.declared")
            if row.payload["contract"]["id"] == recovery.id
        )
        from aigineering.core.publication_history import validate_published_member

        rows = tuple(row for _, row in reopened.scan_runtime_records())
        receipt, head = validate_published_member(rows, declaration)
        assert receipt.payload["actor_id"] == "plugin:recovery.publish.v1"
        assert declaration.id in head.payload["committed_record_ids"]
        before_traces = {entry.id: entry for entry in reopened.get_all()}
        before_digest = reopened.runtime_materialization_digest()
        rebuilt_digest = reopened.rebuild_runtime_materializations()
        assert rebuilt_digest == before_digest
        assert {entry.id: entry for entry in reopened.get_all()} == before_traces
        rebuilt_recovery = reopened.get_contract(recovery.id)
        assert rebuilt_recovery is not None
        assert rebuilt_recovery.labels == task.labels
        assert reopened.get_assets_by_name("evidence")[0].created_by == recovery.id
    finally:
        reopened.close()
    assert any(skill.name in names for names in worker.disclosures)
    assert any(
        skill.name in names and any(name.startswith("_fail_context_") for name in names)
        for names in worker.disclosures
    )


@pytest.mark.parametrize("fail_one_call", [False, True])
def test_parallel_tool_method_runs_calls_concurrently_then_joins(
    tmp_path, monkeypatch, fail_one_call
):
    monkeypatch.chdir(tmp_path)
    db_path = str(tmp_path / "parallel-tools.db")
    store = SQLiteStore(db_path)
    ensure_local_domain(store)
    registry = ToolRegistry()
    barrier = Barrier(2)

    def tool_result(args):
        if fail_one_call and args["q"] == "a":
            raise RuntimeError("private handler detail")
        if not fail_one_call:
            barrier.wait(timeout=2)
        return f"result:{args['q']}"

    for name in ("search", "lookup"):
        registry.register(
            ToolSpec(name=name, description=name, input_schema={"type": "object"}),
            tool_result,
        )
    descriptors = tuple(
        create_tool_descriptor(name, name, {"type": "object"})
        for name in ("search", "lookup")
    )
    require_accepted(
        commit_local_effects(
            store,
            tuple(asset_proposal_effect(asset) for asset in descriptors),
            idempotency_key="parallel-tool-descriptors",
        )
    )
    root = build_control_plane_contract(
        name="parallel_research",
        outputs=("report",),
        budget=4,
        tool_scope=("search", "lookup"),
        worker_capabilities=("orchestrate",),
    )
    require_accepted(
        commit_local_effects(
            store,
            (contract_declaration_effect(root),),
            idempotency_key="parallel-tool-root",
        )
    )
    orchestrator = _ParallelToolOrchestrator()
    tool_worker = ToolWorker(registry, worker_id="worker:parallel-tools", capacity=2)
    hosts = (
        FleetHost(ensure_local_worker_host(store, orchestrator)),
        FleetHost(ensure_local_worker_host(store, tool_worker), capacity=2),
    )
    store.close()

    result = run_local_fleet(
        db_path,
        hosts,
        target_contract_id=root.id,
        timeout=1 if fail_one_call else 5,
        poll_interval=0.01,
    )

    assert result.completed is not fail_one_call
    reopened = SQLiteStore(db_path)
    try:
        declarations = tuple(
            row
            for _, row in reopened.scan_runtime_records(record_type="contract.declared")
        )
        continuation = next(
            contract
            for contract in reopened.get_all_contracts()
            if "plugin:parallel_tool.continuation" in contract.labels
        )
        (source_candidate,) = (
            row.payload["candidate_id"]
            for row in declarations
            if row.payload["contract"]["id"] == continuation.id
        )
        original_ids = {
            row.payload["contract"]["id"]
            for row in declarations
            if row.payload["candidate_id"] == source_candidate
        }
        tool_items = [
            contract
            for contract in reopened.get_all_contracts()
            if contract.id in original_ids
            and "plugin:parallel_tool_item" in contract.labels
        ]
        assert len(tool_items) == 2
        recoveries = [
            contract
            for contract in reopened.get_all_contracts()
            if method_payload(contract).get("method") == "parallel_tool_item"
            and contract.id not in original_ids
        ]
        views = {
            item.name: RuntimeProjection(reopened, reopened).contract_view(item)
            for item in tool_items
        }
        if fail_one_call:
            failed = next(
                item
                for item in tool_items
                if not reopened.get_assets_by_name(item.outputs[0])
            )
            succeeded = next(
                item
                for item in tool_items
                if reopened.get_assets_by_name(item.outputs[0])
            )
            assert views[failed.name].terminal is None
            assert "budget_exhausted" in views[failed.name].blockers
            assert views[succeeded.name].terminal == "complete"
            assert len(recoveries) == 1
            recovery = recoveries[0]
            assert recovery.parent_id is not None and recovery.parent_id != failed.id
            assert recovery.budget == 1
            from aigineering.task_lineage import task_lineage

            assert any(
                edge["kind"] == "recovery_publication"
                and edge["source_contract_id"] == failed.id
                and edge["target_contract_id"] == recovery.id
                for edge in task_lineage(reopened, failed.id)["data"]["edges"]
            )
            assert recovery.inputs[: len(failed.inputs)] == failed.inputs
            assert len(recovery.inputs) == len(failed.inputs) + 1
            assert reopened.get_assets_by_name(recovery.inputs[-1])
            assert recovery.outputs == failed.outputs
            assert recovery.tool_scope == failed.tool_scope
            assert (
                method_payload(recovery)["payload"] == method_payload(failed)["payload"]
            )
            failed_output_assets = reopened.get_assets_by_name(failed.outputs[0])
            assert not any(
                asset.created_by in {failed.id, recovery.id}
                for asset in failed_output_assets
            )
            assert reopened.get_assets_by_name(succeeded.outputs[0])
        else:
            assert all(view.terminal == "complete" for view in views.values())
        continuation = next(
            contract
            for contract in reopened.get_all_contracts()
            if "plugin:parallel_tool.continuation" in contract.labels
        )
        assert continuation.activation == " AND ".join(continuation.inputs)
        continuation_view = RuntimeProjection(reopened, reopened).contract_view(
            continuation
        )
        if fail_one_call:
            assert continuation_view.enabled is False
            assert reopened.get_assets_by_name("report") == []
            assert all(
                "private handler detail" not in repr(record.payload)
                for _, record in reopened.scan_runtime_records()
            )
        else:
            assert reopened.get_assets_by_name("report")
    finally:
        reopened.close()
    if not fail_one_call:
        assert any(
            len([name for name in names if name.startswith("tool_observation_")]) == 2
            for names in orchestrator.disclosures
        )


def test_fleet_json_action_mode_rejects_tool_registry_before_loading():
    with pytest.raises(ValueError, match="cannot be combined with tool_registry"):
        FleetWorkerSpec(
            worker_id="json-with-tools",
            kind="llm",
            model="unused",
            response_format="json_object",
            tool_registry="unimportable:factory",
        )


def test_local_cycle_skips_ineligible_slot_then_stops_after_one_claim(monkeypatch):
    class Store:
        def get_runtime_revision(self):
            return 4

        def scan_runtime_records(self, **kwargs):
            pytest.fail("untargeted cycle must not load a global trace window")

        def get_by_contract(self, _contract_id):
            return ()

        def get_contract(self, contract_id):
            return type("ContractRef", (), {"id": contract_id})()

    class Host:
        worker_id = "cycle-worker"
        registration_version = "registration-v1"

        def claim_candidate(self, *, request_id, contract_id=None):
            return {"request_id": request_id, "contract_id": contract_id}

    store = Store()
    claimed = []
    executed = []
    monkeypatch.setattr(local_fleet_module, "require_collaboration", lambda: None)
    monkeypatch.setattr(
        local_fleet_module, "ensure_local_runtime_publishers", lambda _store: object()
    )
    monkeypatch.setattr(local_fleet_module, "sync_runtime", lambda _store: None)
    maintenance = type(
        "Maintenance",
        (),
        {
            "worker_failures": (),
            "rejected_submissions": (),
        },
    )()
    monkeypatch.setattr(
        local_fleet_module,
        "run_runtime_maintenance_step",
        lambda *_a, **_kw: maintenance,
    )

    def claim(_store, _host, _publishers, **kwargs):
        claimed.append(kwargs)
        if len(claimed) == 1:
            return None
        return type(
            "Claim",
            (),
            {"contract": type("ContractRef", (), {"id": "task-eligible"})()},
        )()

    def execute(package, host, _store, **_kwargs):
        executed.append((package.contract.id, host.worker_id))
        return {"status": "submitted"}

    monkeypatch.setattr(local_fleet_module, "claim_fleet_slot", claim)
    monkeypatch.setattr(local_fleet_module, "execute_captured_package", execute)
    monkeypatch.setattr(
        local_fleet_module,
        "project_task_status",
        lambda contract, _store: {"status": "running", "terminal": False},
    )

    result = run_local_cycle(
        store,
        (FleetHost(Host(), capacity=3),),
        db_path="fixture.db",
    )

    assert len(claimed) == 2
    assert len(executed) == 1
    assert executed == [("task-eligible", "cycle-worker")]
    assert result.stop_reason == "cycle_boundary"
    assert result.contract_id == "task-eligible"


def test_local_cycle_reports_only_current_target_window_traces(tmp_path, monkeypatch):
    worker = _CycleWorker()
    task = build_control_plane_contract(
        name="cycle-trace-summary",
        outputs=("report",),
        budget=1,
        worker_capabilities=("text.extract",),
    )
    db_path, store, host = _prepare_local_cycle_case(
        tmp_path, monkeypatch, worker, (task,)
    )
    try:
        local_fleet_module.ensure_local_runtime_publishers(store)
        initial_revision = store.get_runtime_revision()
        result = run_local_cycle(
            store, (FleetHost(host),), db_path=db_path, target_contract_id=task.id
        )
        assert result.completed is True
        assert worker.invocations == [task.id]
        current_traces = store.scan_runtime_records(
            record_type="trace.recorded", after_revision=initial_revision
        )
        assert current_traces
        assert len(result.cycles) == 1
        summary = result.cycles[0]
        assert summary["contracts"] == [task.id]
        assert summary["unassigned_trace_ids"] == []
        assert summary["trace_events"] == len(current_traces)
        assert summary["submission_status"] == "accepted"
        assert store.get_claim(task.id)["status"] == "submitted"
        assert store.get_assets_by_name("report")
    finally:
        store.close()


def test_local_cycle_uses_signed_host_and_exact_target_tree(tmp_path, monkeypatch):
    worker = _CycleWorker()
    root = build_control_plane_contract(
        name="cycle-root",
        outputs=("final",),
        budget=2,
        worker_capabilities=("root.orchestrator",),
        delegation_capabilities=("text.extract",),
    )
    child = _child_contract(
        root, name="cycle-child", output="draft", capability="text.extract"
    )
    unrelated = build_control_plane_contract(
        name="cycle-unrelated",
        outputs=("outside",),
        budget=1,
        worker_capabilities=("text.extract",),
    )
    db_path, store, host = _prepare_local_cycle_case(
        tmp_path, monkeypatch, worker, (root, child, unrelated)
    )
    try:
        result = run_local_cycle(
            store,
            (FleetHost(host, capacity=2, required_contract_capability="text.extract"),),
            db_path=db_path,
            target_contract_id=root.id,
        )
        assert worker.invocations == [child.id]
        granted = [
            record.payload["contract_id"]
            for _revision, record in store.scan_runtime_records(
                record_type="claim.granted"
            )
        ]
        assert granted == [child.id]
        assert unrelated.id not in granted
        assert result.contract_id == root.id
        assert result.status == "blocked_capability"
        store.rebuild_runtime_materializations()
        assert (
            store.get_worker_registration(host.worker_id).version
            == host.registration_version
        )
    finally:
        store.close()
    reopened = SQLiteStore(db_path)
    try:
        assert reopened.get_claim(child.id) is not None
        assert (
            reopened.get_worker_registration(host.worker_id).version
            == host.registration_version
        )
    finally:
        reopened.close()


def test_local_cycle_capacity_claims_only_one_real_task(tmp_path, monkeypatch):
    worker = _CycleWorker()
    tasks = (
        build_control_plane_contract(
            name="cycle-capacity-one",
            outputs=("result_one",),
            worker_capabilities=("text.extract",),
        ),
        build_control_plane_contract(
            name="cycle-capacity-two",
            outputs=("result_two",),
            worker_capabilities=("text.extract",),
        ),
    )
    db_path, store, host = _prepare_local_cycle_case(
        tmp_path, monkeypatch, worker, tasks
    )
    try:
        result = run_local_cycle(store, (FleetHost(host, capacity=2),), db_path=db_path)
        granted = [
            record.payload["contract_id"]
            for _revision, record in store.scan_runtime_records(
                record_type="claim.granted"
            )
        ]
        assert len(granted) == len(worker.invocations) == 1
        assert granted == worker.invocations
        assert granted[0] in {task.id for task in tasks}
        unclaimed = next(task for task in tasks if task.id != granted[0])
        assert store.get_claim(unclaimed.id) is None
        assert result.stop_reason == "terminal"
    finally:
        store.close()


def test_local_cycle_distinct_hosts_skip_ineligible_then_claim_once(
    tmp_path, monkeypatch
):
    first_worker = _CycleWorker("worker:cycle-first", "text.reason")
    eligible_worker = _CycleWorker("worker:cycle-second", "text.extract")
    later_worker = _CycleWorker("worker:cycle-third", "text.extract")
    tasks = (
        build_control_plane_contract(
            name="cycle-heterogeneous-one",
            outputs=("result_one",),
            worker_capabilities=("text.extract",),
        ),
        build_control_plane_contract(
            name="cycle-heterogeneous-two",
            outputs=("result_two",),
            worker_capabilities=("text.extract",),
        ),
    )
    db_path, store, first_host = _prepare_local_cycle_case(
        tmp_path, monkeypatch, first_worker, tasks
    )
    eligible_host = ensure_local_worker_host(store, eligible_worker)
    later_host = ensure_local_worker_host(store, later_worker)
    try:
        result = run_local_cycle(
            store,
            (
                FleetHost(
                    first_host,
                    required_contract_capability="text.extract",
                ),
                FleetHost(
                    eligible_host,
                    required_contract_capability="text.extract",
                ),
                FleetHost(
                    later_host,
                    required_contract_capability="text.extract",
                ),
            ),
            db_path=db_path,
        )
        grants = [
            record.payload
            for _revision, record in store.scan_runtime_records(
                record_type="claim.granted"
            )
        ]
        assert first_worker.invocations == []
        assert len(eligible_worker.invocations) == 1
        assert later_worker.invocations == []
        assert len(grants) == 1
        assert grants[0]["contract_id"] == eligible_worker.invocations[0]
        assert grants[0]["worker_id"] == eligible_worker.worker_id
        assert grants[0]["contract_id"] in {task.id for task in tasks}
        unclaimed = next(task for task in tasks if task.id != grants[0]["contract_id"])
        assert store.get_claim(unclaimed.id) is None
        assert result.stop_reason == "terminal"
    finally:
        store.close()


def test_local_cycle_invocation_failure_does_not_claim_later_slot(
    tmp_path, monkeypatch
):
    worker = _CycleWorker()
    tasks = (
        build_control_plane_contract(
            name="cycle-failed-first",
            outputs=("failed_result",),
            worker_capabilities=("text.extract",),
        ),
        build_control_plane_contract(
            name="cycle-after-failure",
            outputs=("later_result",),
            worker_capabilities=("text.extract",),
        ),
    )
    db_path, store, host = _prepare_local_cycle_case(
        tmp_path, monkeypatch, worker, tasks
    )
    executions = []

    def fail_first(package, *_args, **_kwargs):
        executions.append(package.contract.id)
        raise local_fleet_module.WorkerInvocationError("fixture invocation failure")

    monkeypatch.setattr(local_fleet_module, "execute_captured_package", fail_first)
    try:
        result = run_local_cycle(store, (FleetHost(host, capacity=2),), db_path=db_path)
        grants = [
            record.payload["contract_id"]
            for _revision, record in store.scan_runtime_records(
                record_type="claim.granted"
            )
        ]
        assert len(grants) == len(executions) == 1
        assert grants == executions
        assert result.stop_reason == "worker_failure"
        unclaimed = next(task for task in tasks if task.id != grants[0])
        assert store.get_claim(unclaimed.id) is None
    finally:
        store.close()


def test_local_cycle_planner_children_are_not_claimed_in_same_cycle(
    tmp_path, monkeypatch
):
    worker = _PlanCycleWorker()
    root = build_control_plane_contract(
        name="cycle-plan-root", outputs=("final_report",), budget=5
    )
    db_path, store, host = _prepare_local_cycle_case(
        tmp_path, monkeypatch, worker, (root,)
    )
    try:
        result = run_local_cycle(
            store,
            (FleetHost(host, capacity=1),),
            db_path=db_path,
            target_contract_id=root.id,
        )
        children = [
            contract
            for contract in store.get_all_contracts()
            if contract.parent_id == root.id
        ]
        # Planning is the ordinary runtime continuation path: the /plan
        # Candidate publishes child Contracts, but this cycle admits only the
        # one root claim and does not recycle its capacity slot for a child.
        assert len(children) == 3
        assert all(child is not None for child in children)
        assert worker.invocations == [root.id]
        grants = [
            record.payload["contract_id"]
            for _revision, record in store.scan_runtime_records(
                record_type="claim.granted"
            )
        ]
        assert grants == [root.id]
        assert result.stop_reason == "cycle_boundary"
        assert not result.completed
        assert result.projection["status"] == "expanded"
    finally:
        store.close()


def test_local_cycle_terminal_and_idle_are_observable_without_extra_claims(
    tmp_path, monkeypatch
):
    worker = _CycleWorker()
    task = build_control_plane_contract(
        name="cycle-terminal",
        outputs=("result",),
        worker_capabilities=("text.extract",),
    )
    db_path, store, host = _prepare_local_cycle_case(
        tmp_path / "terminal", monkeypatch, worker, (task,)
    )
    try:
        first = run_local_cycle(
            store, (FleetHost(host),), db_path=db_path, target_contract_id=task.id
        )
        second = run_local_cycle(
            store, (FleetHost(host),), db_path=db_path, target_contract_id=task.id
        )
        assert first.completed
        assert second.stop_reason == "terminal"
        assert worker.invocations == [task.id]
    finally:
        store.close()

    idle_worker = _CycleWorker(worker_id="worker:idle")
    idle_path, idle_store, idle_host = _prepare_local_cycle_case(
        tmp_path / "idle", monkeypatch, idle_worker
    )
    try:
        idle = run_local_cycle(idle_store, (FleetHost(idle_host),), db_path=idle_path)
        assert idle.status == "idle"
        assert idle.stop_reason == "idle"
        assert idle.projection is None
        assert idle_worker.invocations == []
    finally:
        idle_store.close()


def test_local_cycle_submitted_output_stays_unqualified(tmp_path, monkeypatch):
    worker = _CycleWorker()
    policy = {
        "mode": "independent",
        "policy_version": "cycle-review-v1",
        "required_attestations": 1,
        "verifier_capabilities": ["policy.review"],
    }
    task = build_control_plane_contract(
        name="cycle-submitted",
        outputs=("report",),
        worker_capabilities=("text.extract",),
        acceptance_policy=policy,
    )
    db_path, store, host = _prepare_local_cycle_case(
        tmp_path, monkeypatch, worker, (task,)
    )
    try:
        result = run_local_cycle(
            store, (FleetHost(host),), db_path=db_path, target_contract_id=task.id
        )
        assert result.status == "submitted"
        assert result.completed is False
        assert "qualification:independent_acceptance" in result.projection["blockers"]
    finally:
        store.close()


def test_local_cycle_joins_one_admitted_package_without_later_slot(
    tmp_path, monkeypatch
):
    worker = _CycleWorker()
    first = build_control_plane_contract(
        name="cycle-deadline-one",
        outputs=("one",),
        worker_capabilities=("text.extract",),
    )
    second = build_control_plane_contract(
        name="cycle-deadline-two",
        outputs=("two",),
        worker_capabilities=("text.extract",),
    )
    db_path, store, host = _prepare_local_cycle_case(
        tmp_path, monkeypatch, worker, (first, second)
    )
    clock = [100.0]
    monkeypatch.setattr(
        local_fleet_module,
        "time",
        type("FakeTime", (), {"monotonic": staticmethod(lambda: clock[0])})(),
    )
    invoke = worker.invoke

    def invoke_and_consume_remaining_time(contract, disclosed_assets):
        result = invoke(contract, disclosed_assets)
        clock[0] += 2.0
        return result

    worker.invoke = invoke_and_consume_remaining_time
    try:
        result = run_local_cycle(
            store, (FleetHost(host, capacity=2),), db_path=db_path, timeout=1.0
        )
        assert len(worker.invocations) == 1
        grants = [
            record.payload["contract_id"]
            for _revision, record in store.scan_runtime_records(
                record_type="claim.granted"
            )
        ]
        assert len(grants) == 1
        other = second if grants[0] == first.id else first
        assert store.get_claim(other.id) is None
        assert result.timed_out is False
        assert result.completed is True
        assert result.stop_reason == "terminal"
    finally:
        store.close()


def test_local_cycle_deadline_includes_premaintenance_and_prevents_claim(
    tmp_path, monkeypatch
):
    worker = _CycleWorker()
    task = build_control_plane_contract(
        name="cycle-deadline-premaintenance",
        outputs=("result",),
        worker_capabilities=("text.extract",),
    )
    db_path, store, host = _prepare_local_cycle_case(
        tmp_path, monkeypatch, worker, (task,)
    )
    clock = [100.0]
    original_maintenance = local_fleet_module.run_runtime_maintenance_step

    def maintenance_consumes_deadline(*args, **kwargs):
        result = original_maintenance(*args, **kwargs)
        clock[0] += 2.0
        return result

    monkeypatch.setattr(
        local_fleet_module,
        "time",
        type("FakeTime", (), {"monotonic": staticmethod(lambda: clock[0])})(),
    )
    monkeypatch.setattr(
        local_fleet_module,
        "run_runtime_maintenance_step",
        maintenance_consumes_deadline,
    )
    try:
        result = run_local_cycle(
            store,
            (FleetHost(host),),
            db_path=db_path,
            target_contract_id=task.id,
            timeout=1.0,
        )
        assert result.timed_out is True
        assert result.stop_reason == "deadline"
        assert worker.invocations == []
        assert store.get_claim(task.id) is None
        assert not store.scan_runtime_records(record_type="claim.granted")
    finally:
        store.close()


def test_local_cycle_known_failure_publishes_recovery_without_reset(
    tmp_path, monkeypatch
):
    worker = _RepairingWorker()
    root = build_control_plane_contract(
        name="cycle-recovery-root",
        outputs=("evidence",),
        budget=2,
        worker_capabilities=("root.orchestrator",),
        delegation_capabilities=("text.extract",),
    )
    child = _child_contract(
        root, name="cycle-recovery-child", output="evidence", capability="text.extract"
    )
    db_path, store, host = _prepare_local_cycle_case(
        tmp_path, monkeypatch, worker, (root, child)
    )
    try:
        result = run_local_cycle(
            store,
            (FleetHost(host, required_contract_capability="text.extract"),),
            db_path=db_path,
            target_contract_id=root.id,
        )
        contracts = store.get_all_contracts()
        recoveries = [item for item in contracts if item.origin == "recovery"]
        assert recoveries
        assert store.get_claim(child.id)["status"] == "submitted"
        assert result.status == "stalled"
    finally:
        store.close()


def test_local_cycle_redis_pending_and_unknown_failure_stop(tmp_path, monkeypatch):
    worker = _CycleWorker()
    task = build_control_plane_contract(
        name="cycle-relay", outputs=("result",), worker_capabilities=("text.extract",)
    )
    db_path, store, host = _prepare_local_cycle_case(
        tmp_path / "pending", monkeypatch, worker, (task,)
    )
    calls = 0

    monkeypatch.setattr(
        local_fleet_module,
        "sync_runtime",
        lambda _store: (_ for _ in ()).throw(RedisSyncPending(accepted=None)),
    )
    with pytest.raises(RedisSyncPending):
        run_local_cycle(
            store, (FleetHost(host),), db_path=db_path, target_contract_id=task.id
        )
    assert worker.invocations == []

    def pending_after_commit(_store):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RedisSyncPending(accepted=True)

    monkeypatch.setattr(local_fleet_module, "sync_runtime", pending_after_commit)
    try:
        with pytest.raises(RedisSyncPending):
            run_local_cycle(
                store, (FleetHost(host),), db_path=db_path, target_contract_id=task.id
            )
        assert store.get_assets_by_name("result")
    finally:
        store.close()

    second_worker = _CycleWorker(worker_id="worker:unknown")
    second_task = build_control_plane_contract(
        name="cycle-unknown", outputs=("result",), worker_capabilities=("text.extract",)
    )
    second_path, second_store, second_host = _prepare_local_cycle_case(
        tmp_path / "unknown", monkeypatch, second_worker, (second_task,)
    )
    monkeypatch.setattr(local_fleet_module, "sync_runtime", lambda _store: None)
    monkeypatch.setattr(
        local_fleet_module,
        "execute_captured_package",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("unknown execution failure")
        ),
    )
    try:
        with pytest.raises(RuntimeError, match="unknown execution failure"):
            run_local_cycle(
                second_store,
                (FleetHost(second_host),),
                db_path=second_path,
                target_contract_id=second_task.id,
            )
        assert second_store.get_claim(second_task.id)["status"] == "active"
    finally:
        second_store.close()


def test_local_cycle_rejects_stale_signed_host_registration(tmp_path, monkeypatch):
    worker = _CycleWorker(worker_id="worker:stale-registration", capability=None)
    worker.registration = lambda: WorkerRegistration(worker.worker_id)
    task = build_control_plane_contract(
        name="cycle-stale-registration",
        outputs=("result",),
        worker_capabilities=("text.extract",),
    )
    db_path, store, stale_host = _prepare_local_cycle_case(
        tmp_path, monkeypatch, worker, (task,)
    )
    try:
        updated_worker = _CycleWorker(
            worker_id=worker.worker_id,
            capability=None,
        )
        updated_worker.registration = lambda: WorkerRegistration(
            worker.worker_id,
            capabilities=("text.extract",),
            capacity=2,
        )
        current_host = ensure_local_worker_host(store, updated_worker)
        assert current_host.registration_version != stale_host.registration_version
        with pytest.raises(ValueError, match="stale"):
            run_local_cycle(
                store,
                (FleetHost(stale_host),),
                db_path=db_path,
                target_contract_id=task.id,
            )
        assert worker.invocations == []
    finally:
        store.close()


def test_full_fleet_failure_report_keeps_parent_obligation_after_child_drains(
    tmp_path, monkeypatch
):
    admitted = Event()
    stopped = []
    real_monotonic = local_fleet_module.time.monotonic
    started = real_monotonic()

    class DrainFailWorker(_CycleWorker):
        def invoke(self, contract, disclosed_assets):
            del disclosed_assets
            self.invocations.append(contract.id)
            if method_payload(contract).get("method") == "fail":
                admitted.set()
                assert stopped[0].wait(5), "controller did not stop admitted work"
                return Candidate(
                    worker_id=self.worker_id,
                    raw_output="/exec "
                    + json.dumps(
                        {
                            "outputs": {
                                name: "explicit failure" for name in contract.outputs
                            }
                        }
                    ),
                )
            return Candidate(
                worker_id=self.worker_id,
                raw_output='/fail {"reason":"intentional bounded failure"}',
            )

    worker = DrainFailWorker()
    root = build_control_plane_contract(
        name="drained-failure",
        outputs=("business_report",),
        budget=2,
        worker_capabilities=("text.extract",),
    )
    db_path, store, host = _prepare_local_cycle_case(
        tmp_path, monkeypatch, worker, (root,)
    )
    store.close()
    original_slot = local_fleet_module._run_slot

    def observed_slot(*args):
        stopped.append(args[2])
        return original_slot(*args)

    monkeypatch.setattr(local_fleet_module, "_run_slot", observed_slot)

    def fleet_wait_clock():
        elapsed_after_limit = max(0, real_monotonic() - started - 10)
        return (102 if admitted.is_set() else 100) + elapsed_after_limit

    monkeypatch.setattr(
        local_fleet_module, "time", SimpleNamespace(monotonic=fleet_wait_clock)
    )
    monkeypatch.setattr(
        local_fleet_module,
        "collaboration_service",
        lambda _store: SimpleNamespace(wait=lambda *_a, **_k: admitted.wait(0.01)),
    )
    result = run_local_fleet(
        db_path,
        (FleetHost(host),),
        target_contract_id=root.id,
        timeout=1,
        poll_interval=0.01,
    )
    assert admitted.is_set(), result
    assert result.status == "timed_out" and result.timed_out is True
    assert result.completed is False
    reopened = SQLiteStore(db_path)
    try:
        tasks = reopened.get_all_contracts()
        child = next(
            task for task in tasks if method_payload(task).get("method") == "fail"
        )
        records = reopened.scan_runtime_records()
        child_terminal = [
            (revision, r)
            for revision, r in records
            if r.record_type == "lifecycle.terminal"
            and r.payload.get("contract_id") == child.id
        ]
        parent_terminal = [
            (revision, r)
            for revision, r in records
            if r.record_type == "lifecycle.terminal"
            and r.payload.get("contract_id") == root.id
        ]
        assert (
            len(child_terminal) == 1
            and child_terminal[0][1].payload["terminal"] == "complete"
        )
        assert parent_terminal == []
        grants = [r for _, r in records if r.record_type == "claim.granted"]
        assert len(grants) == 2 and {r.payload["contract_id"] for r in grants} == {
            root.id,
            child.id,
        }
        assert worker.invocations == [root.id, child.id]
        assert reopened.get_claim(root.id)["status"] == "submitted"
        assert reopened.get_claim(child.id)["status"] == "submitted"
        assert result.projection["status"] == "expanded"
        assert not reopened.get_assets_by_name("business_report")
    finally:
        reopened.close()


@pytest.mark.parametrize("mode", ["once", "pool", "persistent"])
@pytest.mark.parametrize(
    "required,worker_capability,eligible",
    [
        ("text.extract", "text.extract", True),
        ("text.other", "text.extract", False),
        ("text.extract", "text.other", False),
    ],
)
def test_fleet_routing_requires_slot_filter_and_registration(
    tmp_path, monkeypatch, mode, required, worker_capability, eligible
):
    import time

    worker = _CycleWorker(capability=worker_capability)
    task = build_control_plane_contract(
        name="filtered",
        outputs=("report",),
        budget=1,
        worker_capabilities=("text.extract",),
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AIG_ACTOR_KEY_FILE", str(tmp_path / "root.ed25519"))
    path = str(tmp_path / "routing.sqlite")
    attempted = Event()
    select = local_fleet_module.claim_fleet_slot

    def observe(*args, **kwargs):
        result = select(*args, **kwargs)
        attempted.set()
        return result

    monkeypatch.setattr(local_fleet_module, "claim_fleet_slot", observe)
    with SQLiteStore(path) as store:
        # Threaded slots also wait on the selected collaboration backend.
        ensure_local_domain(store)
        require_accepted(
            commit_local_effects(
                store,
                (contract_declaration_effect(task),),
                idempotency_key="routing-task",
            )
        )
        host = ensure_local_worker_host(store, worker)
        slots = (FleetHost(host, required_contract_capability=required),)
        if mode == "once":
            run_local_cycle(store, slots, db_path=path, target_contract_id=task.id)
        elif mode == "pool":
            # Advance the deadline only after a real selection attempt.
            def clock():
                return time.monotonic() + (
                    10 if attempted.is_set() and not eligible else 0
                )

            monkeypatch.setattr(
                local_fleet_module, "time", SimpleNamespace(monotonic=clock)
            )
            result = run_local_fleet(
                path,
                slots,
                target_contract_id=task.id,
                timeout=5,
                poll_interval=0.02,
            )
            assert not result.worker_errors
        else:
            deadline = time.monotonic() + 3
            errors = local_fleet_module.run_persistent_local_fleet(
                path,
                slots,
                gate=local_fleet_module.PullAdmissionGate(),
                stop_event=Event(),
                stop_requested=lambda: (
                    attempted.is_set() or time.monotonic() >= deadline
                ),
                poll_interval=0.02,
            )
            assert not errors
        assert attempted.is_set()
        assert worker.invocations == ([task.id] if eligible else [])
        assert len(store.scan_runtime_records(record_type="claim.granted")) == int(
            eligible
        )


@pytest.mark.parametrize("phase", ["require", "claim", "execute", "sync", "idle"])
def test_persistent_slot_releases_permit_before_wait_or_propagation(monkeypatch, phase):
    fleet = local_fleet_module
    gate = fleet.PullAdmissionGate()
    stop = Event()
    calls = []

    def step(name, value=None):
        def run(*args, **kwargs):
            calls.append(name)
            assert gate.active == (0 if name == "wait" else 1)
            if name == phase:
                raise RuntimeError(name)
            if name == "wait":
                stop.set()
            return value

        return run

    db = SimpleNamespace(close=lambda: None, get_runtime_revision=lambda: 1)
    monkeypatch.setattr(fleet, "SQLiteStore", lambda _: db)
    monkeypatch.setattr(fleet, "ensure_local_runtime_publishers", lambda _: {})
    monkeypatch.setattr(fleet, "require_collaboration", step("require"))
    monkeypatch.setattr(
        fleet, "claim_fleet_slot", step("claim", None if phase == "idle" else object())
    )
    monkeypatch.setattr(fleet, "execute_captured_package", step("execute", {}))
    monkeypatch.setattr(fleet, "sync_runtime", step("sync"))
    monkeypatch.setattr(
        fleet, "collaboration_service", lambda _: SimpleNamespace(wait=step("wait"))
    )

    def serve():
        return fleet.run_persistent_local_fleet(
            "unused",
            (FleetHost(object()),),
            gate=gate,
            stop_event=stop,
            stop_requested=stop.is_set,
        )

    if phase == "idle":
        assert serve() == ()
        assert calls == ["require", "claim", "wait"]
    else:
        with pytest.raises(RuntimeError, match=phase):
            serve()
        assert calls[-1] == phase
    assert gate.closed and gate.drained


def test_bounded_failure_messages_follow_details_under_interleaving(
    tmp_path, monkeypatch
):
    from queue import Queue

    fleet = local_fleet_module
    task = build_control_plane_contract(name="pair", outputs=("report",))
    path, store, _ = _prepare_local_cycle_case(
        tmp_path, monkeypatch, _CycleWorker(), (task,)
    )
    store.close()
    admitted = Barrier(3, timeout=5)
    first, second, stop = Event(), Event(), Event()
    monkeypatch.setattr(fleet, "Event", lambda: stop)

    class Interleaved(Queue):
        def put(self, value):
            super().put(value)
            if isinstance(value, dict) and value.get("contract_id") == "A":
                first.set()
                assert second.wait(5)

    def invoke(claimed, *args, **kwargs):
        admitted.wait()
        stop.set()
        if claimed == "B":
            assert first.wait(5)
        raise fleet.WorkerInvocationError("private")

    def slot(*args):
        try:
            original(*args)
        finally:
            if args[1].host == "B":
                second.set()

    def terminal(*args):
        admitted.wait()
        return SimpleNamespace(terminal="complete")

    original = fleet._run_slot
    monkeypatch.setattr(fleet, "_run_slot", slot)
    monkeypatch.setattr(fleet, "Queue", Interleaved)
    monkeypatch.setattr(
        fleet, "RuntimeProjection", lambda *_: SimpleNamespace(contract_view=terminal)
    )
    monkeypatch.setattr(fleet, "claim_fleet_slot", lambda _, slot, *a, **k: slot.host)
    monkeypatch.setattr(fleet, "execute_captured_package", invoke)
    monkeypatch.setattr(fleet, "ensure_local_runtime_publishers", lambda _: {})
    monkeypatch.setattr(fleet, "run_runtime_maintenance_step", lambda *a, **k: None)
    monkeypatch.setattr(
        fleet,
        "_invocation_failure_detail",
        lambda _, name: {
            "kind": "invocation_failure",
            "status": "invocation_failed",
            "contract_id": name,
        },
    )
    result = run_local_fleet(
        path, (FleetHost("A"), FleetHost("B")), target_contract_id=task.id
    )
    assert [row["contract_id"] for row in result.worker_failure_details] == ["A", "B"]
    assert result.worker_errors == tuple(
        fleet._format_worker_failure_detail(detail)
        for detail in result.worker_failure_details
    )
