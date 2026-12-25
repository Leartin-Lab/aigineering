"""The served multi-hop recovery chain does not compute ancestor bindings.

R1: ``runtime._schedule_rejected_recovery`` used to compute
``task_recovery_ancestor_source_bindings`` and forward it through
``schedule_projection_recovery`` into ``prepare_method_recovery_intent``, where
the parameter was never read.  The real predecessor proof is
``_original_method_source``.  This characterization drives a real multi-hop
tool-recovery chain while the old computation is replaced with a hard failure:
before cleanup the chain fails, after cleanup the dispositions and committed
facts match the untouched baseline exactly.
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest

from conftest import candidate_runtime, hosted_worker

from aigineering.agent.mock import MockWorker
from aigineering.agent.tool_worker import ToolWorker
from aigineering.core.candidate_publisher import (
    CandidatePublisher,
    CandidatePublisherRegistry,
)
from aigineering.core.capability_descriptors import create_tool_descriptor
from aigineering.core.domain import initialize_genesis
from aigineering.core.signing import Ed25519Signer
from aigineering.core.sqlite_store import SQLiteStore
from aigineering.core.tools import ToolRegistry, ToolSpec
from aigineering.plugins.task_semantics import method_payload
from aigineering.protocol.candidate import ActorKey, create_genesis_manifest
from aigineering.protocol.types import Contract
from aigineering.runtime import (
    WorkerInvocationError,
    claim_next_package,
    execute_claimed_package,
)


def _world(base_dir, name: str):
    base_dir.mkdir(parents=True, exist_ok=True)
    database_path = base_dir / f"{name}.sqlite3"
    store = SQLiteStore(database_path)
    setup_signer = Ed25519Signer()
    setup_key = ActorKey(
        "human:tool-recovery-test",
        "key:setup",
        setup_signer.kind,
        setup_signer.signer_id,
        (
            "actor.authorize",
            "asset.publish",
            "asset.publish.protected",
            "contract.publish",
            "contract.publish.protected",
            "worker.register",
        ),
    )
    recovery_signer = Ed25519Signer()
    recovery_key = ActorKey(
        "plugin:recovery.publish.v1",
        "key:recovery",
        recovery_signer.kind,
        recovery_signer.signer_id,
        (
            "asset.publish",
            "asset.publish.protected",
            "contract.publish",
            "contract.publish.protected",
        ),
    )
    genesis = create_genesis_manifest(
        "tool-recovery-funding", (setup_key, recovery_key), "policy:test"
    )
    initialize_genesis(store, genesis)
    setup = candidate_runtime(
        store, genesis=genesis, actor_key=setup_key, signer=setup_signer
    )
    recovery_publisher = CandidatePublisher(
        store, store, genesis, recovery_key, recovery_signer
    )
    publishers = CandidatePublisherRegistry(
        (("recovery.publish.v1", recovery_publisher),)
    )
    parent = setup.accept_contract(
        Contract(
            id="task:tool-recovery-root",
            name="tool-recovery-root",
            outputs=("final_report",),
            budget=5,
            tool_scope=("fragile_lookup",),
        )
    )
    setup.accept_asset(
        create_tool_descriptor("fragile_lookup", "fixture lookup", {"type": "object"})
    )

    planner_worker = MockWorker(worker_id="worker:plan-tool")
    planner_worker.set_output(
        parent.name, '/tool {"name":"fragile_lookup","args":{"q":"x"}}'
    )
    planner_host = hosted_worker(
        store,
        planner_worker,
        genesis=genesis,
        authority_key=setup_key,
        authority_signer=setup_signer,
    )
    parent_claim = claim_next_package(
        store,
        worker_id=planner_host.worker_id,
        contract_id=parent.id,
        candidate_publishers=publishers,
        claim_candidate=planner_host.claim_candidate(
            request_id="claim:tool-root", contract_id=parent.id
        ),
    )
    assert parent_claim is not None
    result = execute_claimed_package(
        parent_claim, planner_host, store, candidate_publishers=publishers
    )
    assert result["status"] == "task_delegated", result
    source = next(
        item
        for item in store.get_all_contracts()
        if item.parent_id == parent.id and method_payload(item).get("method") == "tool"
    )
    consumer = next(
        item
        for item in store.get_all_contracts()
        if item.parent_id == parent.id and item.origin == "continuation"
    )
    setup.accept_contract(
        Contract(
            id="task:tool-recovery-root-reserve",
            name="root-reserve-consumer",
            parent_id=parent.id,
            outputs=("reserve_result",),
            budget=1,
        )
    )

    registry = ToolRegistry()

    def fail_tool(_args):
        raise TimeoutError("fixture tool failure")

    registry.register(
        ToolSpec(name="fragile_lookup", input_schema={"type": "object"}), fail_tool
    )
    worker = ToolWorker(registry, worker_id="worker:fragile-lookup")
    tool_host = hosted_worker(
        store,
        worker,
        genesis=genesis,
        authority_key=setup_key,
        authority_signer=setup_signer,
    )
    return SimpleNamespace(
        store=store,
        genesis=genesis,
        parent=parent,
        source=source,
        consumer=consumer,
        host=tool_host,
        publishers=publishers,
    )


def _claim(env, contract, request_id):
    return claim_next_package(
        env.store,
        worker_id=env.host.worker_id,
        contract_id=contract.id,
        candidate_publishers=env.publishers,
        claim_candidate=env.host.claim_candidate(
            request_id=request_id, contract_id=contract.id
        ),
    )


def _fail_once(env, contract, request_id):
    claim = _claim(env, contract, request_id)
    assert claim is not None
    with pytest.raises(WorkerInvocationError):
        execute_claimed_package(
            claim, env.host, env.store, candidate_publishers=env.publishers
        )
    return claim


def _recoveries(env, consumer, source, exclude=()):
    return sorted(
        (
            item
            for item in env.store.get_all_contracts()
            if item.parent_id == consumer.id
            and item.outputs == source.outputs
            and item.id not in exclude
        ),
        key=lambda item: item.id,
    )


def _chain_summary(env):
    """Record the chain's dispositions and recovery-relevant facts."""
    _fail_once(env, env.source, "claim:tool-source")
    first = _recoveries(env, env.consumer, env.source)
    assert len(first) == 1, first
    recovery_one = first[0]
    _fail_once(env, recovery_one, "claim:tool-recovery-one")
    second = _recoveries(env, env.consumer, env.source, exclude=(recovery_one.id,))
    assert len(second) == 1, second
    recovery_two = second[0]
    _fail_once(env, recovery_two, "claim:tool-recovery-two")
    revision_after_second = env.store.get_runtime_revision()
    # A third repair is unfunded: the chain disposition is "no new contract".
    from aigineering.runtime import process_worker_failures

    assert process_worker_failures(env.store, candidate_publishers=env.publishers) == []
    assert env.store.get_runtime_revision() == revision_after_second
    assert (
        _recoveries(
            env,
            env.consumer,
            env.source,
            exclude=(recovery_one.id, recovery_two.id),
        )
        == []
    )
    all_recoveries = _recoveries(env, env.consumer, env.source)
    assert len(all_recoveries) == 2
    contracts = sorted(
        (
            contract.name,
            contract.parent_id == env.consumer.id,
            contract.outputs,
            contract.budget,
            contract.tool_scope,
            contract.origin,
            method_payload(contract).get("recovery_intent_version"),
            method_payload(contract).get("recovery_source_contract_id")
            in {env.source.id, recovery_one.id},
        )
        for contract in all_recoveries
    )
    recoveries_by_name = sorted(
        (
            method_payload(contract).get("payload", {}).get("name"),
            contract.budget,
        )
        for contract in all_recoveries
    )
    records = tuple(record for _, record in env.store.scan_runtime_records())
    record_types = sorted(
        record.record_type
        for record in records
        if record.record_type
        in {
            "worker.invocation_failed",
            "contract.declared",
            "asset.committed",
            "allowance.granted",
            "allowance.reserved",
            "candidate.committed",
        }
    )
    from collections import Counter

    recovery_assets = sorted(
        asset.name
        for asset in env.store.get_all_assets()
        if asset.name.startswith("_fail_context_") and "recovery" in asset.name
    )
    store = env.store
    digest = store.runtime_materialization_digest()
    return {
        "recoveries": len(all_recoveries),
        "contracts": contracts,
        "payloads": recoveries_by_name,
        "record_types": Counter(record_types),
        "recovery_assets": len(recovery_assets),
        "digest_shape": len(digest),
        "unfunded_revision_stable": revision_after_second,
    }


def test_multi_hop_tool_recovery_is_unchanged_without_ancestor_bindings(
    tmp_path, monkeypatch
):
    import aigineering.runtime_services as runtime_services
    import aigineering.task_diagnostics as task_diagnostics

    monkeypatch.setattr(runtime_services, "sync_runtime", lambda *args, **kwargs: None)

    baseline_env = _world(tmp_path / "baseline", "chain")
    baseline = _chain_summary(baseline_env)
    baseline_env.store.close()

    def _boom(*_args, **_kwargs):
        raise AssertionError("unconsumed ancestor binding computed")

    monkeypatch.setattr(
        task_diagnostics,
        "task_recovery_ancestor_source_bindings",
        _boom,
        raising=False,
    )
    guarded_env = _world(tmp_path / "guarded", "chain")
    guarded = _chain_summary(guarded_env)
    guarded_env.store.close()

    assert guarded == baseline


def test_recovery_path_does_not_reference_removed_ancestor_binding():
    import aigineering.plugins.recovery as recovery_module
    import aigineering.runtime as runtime_module
    import aigineering.task_diagnostics as task_diagnostics

    for function in (
        recovery_module.schedule_projection_recovery,
        recovery_module.prepare_method_recovery_intent,
    ):
        assert "ancestor_source_bindings" not in inspect.signature(function).parameters
    assert "task_recovery_ancestor_source_bindings" not in inspect.getsource(
        runtime_module
    )
    assert "task_recovery_ancestor_source_bindings" not in inspect.getsource(
        recovery_module
    )
    assert not hasattr(task_diagnostics, "task_recovery_ancestor_source_bindings"), (
        "dead ancestor binding diagnostics must be removed with its only caller"
    )
