"""Operator-funded root successor admission through signed Candidates."""

from __future__ import annotations

from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from aigineering.core.sqlite_store import SQLiteStore
from aigineering.core.control_plane import build_control_plane_contract
from aigineering.core.causal_allowance import allowance_available
from aigineering.local_signing import commit_local_effect
from aigineering.local_identity import ensure_local_domain
from aigineering.core.funded_recovery import PURPOSE, funded_recovery_contract
from aigineering.protocol.effect_builders import contract_declaration_effect
from aigineering.protocol.effect_builders import asset_proposal_effect
from aigineering.protocol.types import Asset, Contract
from aigineering.protocol.identity import contract_from_fields
from aigineering.protocol.runtime_record import create_runtime_record
from aigineering.app.task_ops import FundedRecoveryPublicationRejected
from aigineering.local_signing import (
    funded_recovery_local_result,
    publish_task_contract,
)
from aigineering.agent.worker import WorkerExecutionError
from aigineering.runtime import (
    WorkerInvocationError,
    claim_next_package,
    execute_claimed_package,
)
from conftest import candidate_runtime, hosted_worker


def _workspace(tmp_path: Path, monkeypatch) -> SQLiteStore:
    import aigineering.local_signing as local_publication
    import aigineering.app.task_ops as task_publication

    database = tmp_path / ".aig" / "store.db"
    database.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv(
        "AIG_ACTOR_KEY_FILE", str(database.parent / "identity/root.ed25519")
    )
    monkeypatch.setattr(local_publication, "require_collaboration", lambda: None)
    monkeypatch.setattr(local_publication, "sync_runtime", lambda *_a, **_kw: None)
    monkeypatch.setattr(task_publication, "sync_runtime", lambda *_a, **_kw: None)
    store = SQLiteStore(database)
    ensure_local_domain(store)
    return store


def test_funded_recovery_commits_one_root_grant_and_exact_replay(tmp_path, monkeypatch):
    store = _workspace(tmp_path, monkeypatch)
    source = publish_task_contract(
        store,
        build_control_plane_contract(
            name="unmet funding source",
            description="Keep this exact goal and execution scope.",
            outputs=("report",),
            budget=0,
            labels=("review-skill",),
            tool_scope=("search",),
            worker_capabilities=("research",),
            acceptance_policy={"mode": "mechanical"},
        ),
    )

    result, _revision = funded_recovery_local_result(
        store, source.id, budget=4, request_id="approval_001"
    )
    successor = store.get_contract(result["successor_contract_id"])
    assert successor is not None
    assert successor.parent_id is None
    assert successor.origin == "operator-funded-recovery"
    assert successor.budget == 4
    assert successor.outputs == source.outputs
    assert successor.labels == source.labels
    assert successor.tool_scope == source.tool_scope
    assert successor.worker_capabilities == source.worker_capabilities
    assert successor.acceptance_policy == source.acceptance_policy
    assert (
        allowance_available(
            successor,
            store.read_task_facts(
                successor.id,
                (
                    "allowance.granted",
                    "allowance.reserved",
                    "allowance.returned",
                    "allowance.extinguished",
                ),
            ),
        )
        == 4
    )
    before = store.get_runtime_revision()
    replay, _replay_revision = funded_recovery_local_result(
        store, source.id, budget=4, request_id="approval_001"
    )
    assert replay == result
    assert store.get_runtime_revision() == before
    store.close()


def test_funded_recovery_rejects_a_second_request_for_same_source(
    tmp_path, monkeypatch
):
    store = _workspace(tmp_path, monkeypatch)
    source = publish_task_contract(
        store,
        build_control_plane_contract(
            name="one successor source", outputs=("report",), budget=0
        ),
    )
    funded_recovery_local_result(store, source.id, budget=1, request_id="first")
    with pytest.raises(FundedRecoveryPublicationRejected):
        funded_recovery_local_result(store, source.id, budget=1, request_id="second")
    successors = [
        contract
        for contract in store.get_all_contracts()
        if contract.origin == "operator-funded-recovery"
    ]
    assert len(successors) == 1
    grants = store.read_task_facts(
        successors[0].id,
        (
            "allowance.granted",
            "allowance.reserved",
            "allowance.returned",
            "allowance.extinguished",
        ),
    )
    assert (
        sum(
            record.payload["amount"]
            for record in grants
            if record.record_type == "allowance.granted"
        )
        == 1
    )
    store.close()


def test_source_declaration_can_share_its_exact_candidate_with_assets():
    store = SQLiteStore(":memory:")
    setup = candidate_runtime(store)
    source = build_control_plane_contract(
        name="compound source", outputs=("report",), budget=0
    )
    context = Asset(
        id="asset:funded-recovery-context",
        name="background",
        content="source publication context",
    )
    declaration = setup.publisher.publish(
        (asset_proposal_effect(context), contract_declaration_effect(source)),
        idempotency_key="funded-recovery-compound-source",
    )
    assert declaration.accepted
    source = declaration.contracts[0]
    target = funded_recovery_contract(source, budget=2, request_id="compound")
    decision = setup.publisher.publish(
        (contract_declaration_effect(target),),
        idempotency_key=f"funded-recovery:{source.id}:compound",
        causal_parents=(source.id,),
        purpose=PURPOSE,
    )
    assert decision.accepted
    store.close()


def test_reserved_recovery_origin_cannot_be_declared_without_signed_purpose(
    tmp_path, monkeypatch
):
    store = _workspace(tmp_path, monkeypatch)
    forged = contract_from_fields(
        name="forged funded root",
        description="Origin alone is not funding authority.",
        inputs=(),
        outputs=("report",),
        activation="",
        budget=3,
        tool_scope=(),
        labels=(),
        origin="operator-funded-recovery",
        parent_id=None,
        minting_authority=(),
        acceptance_policy={"mode": "mechanical"},
    )
    decision = commit_local_effect(
        store,
        contract_declaration_effect(forged),
        idempotency_key="forged-origin-no-purpose",
    )
    assert not decision.accepted
    assert store.get_contract(forged.id) is None
    assert not store.read_task_facts(
        forged.id,
        ("allowance.granted", "allowance.reserved"),
    )
    store.close()


def test_malformed_content_addressed_rejection_does_not_free_source():
    store = SQLiteStore(":memory:")
    setup = candidate_runtime(store)
    source = setup.accept_contract(
        build_control_plane_contract(
            name="malformed rejection source", outputs=("report",), budget=0
        )
    )
    proposed = funded_recovery_contract(source, budget=1, request_id="malformed")
    rejected = setup.publisher.publish(
        (
            contract_declaration_effect(proposed),
            asset_proposal_effect(
                Asset(
                    id="asset:funded-recovery-invalid-rejection",
                    name="invalid-rejection",
                    content="not committed",
                )
            ),
        ),
        idempotency_key=f"funded-recovery:{source.id}:malformed",
        causal_parents=(source.id,),
        purpose=PURPOSE,
    )
    assert not rejected.accepted
    receipt = next(iter(store.read_funded_recovery_receipts(source.id)))
    malformed = create_runtime_record(
        "candidate.rejected",
        {
            "candidate_id": rejected.candidate_id,
            "effect_types": ["contract.declare", "asset.propose"],
        },
        causal_parents=(receipt.id,),
    )
    store.append_runtime_record(malformed)

    valid_target = funded_recovery_contract(source, budget=1, request_id="valid")
    decision = setup.publisher.publish(
        (contract_declaration_effect(valid_target),),
        idempotency_key=f"funded-recovery:{source.id}:valid",
        causal_parents=(source.id,),
        purpose=PURPOSE,
    )
    assert not decision.accepted
    assert store.get_contract(valid_target.id) is None
    assert not store.read_task_facts(
        valid_target.id, ("allowance.granted", "allowance.reserved")
    )
    store.close()


def test_real_failed_root_can_receive_fresh_signed_funding_and_exact_replay(
    monkeypatch,
):
    import aigineering.app.runtime_env as runtime_services

    monkeypatch.setattr(runtime_services, "sync_runtime", lambda *_a, **_kw: None)
    store = SQLiteStore(":memory:")
    setup = candidate_runtime(store)
    source = setup.accept_contract(
        Contract(id="task:funded-recovery-failure", outputs=("report",), budget=3)
    )
    proposed = funded_recovery_contract(source, budget=2, request_id="after-failure")
    effects = (contract_declaration_effect(proposed),)
    publication = {
        "idempotency_key": f"funded-recovery:{source.id}:after-failure",
        "causal_parents": (source.id,),
        "purpose": PURPOSE,
    }
    malformed = setup.publisher.publish(
        (
            contract_declaration_effect(proposed),
            asset_proposal_effect(
                Asset(
                    id="asset:malformed-funded-request",
                    name="malformed-request",
                    content="must not be committed",
                )
            ),
        ),
        **publication,
    )
    assert not malformed.accepted
    early = setup.publisher.publish(effects, **publication)
    assert not early.accepted
    assert store.get_contract(proposed.id) is None

    class FailingWorker:
        worker_id = "worker:funded-recovery-failure"

        def invoke(self, _contract, _assets):
            raise WorkerExecutionError("fixture_timeout", "safe timeout")

    host = hosted_worker(
        store,
        FailingWorker(),
        genesis=setup.genesis,
        authority_key=setup.actor_key,
        authority_signer=setup.signer,
    )
    claim_candidate = host.claim_candidate(
        request_id="funded-recovery-failure-claim",
        contract_id=source.id,
        lease_seconds=60,
    )
    claimed = claim_next_package(
        store,
        worker_id=host.worker_id,
        contract_id=source.id,
        lease_seconds=60,
        claim_candidate=claim_candidate,
    )
    assert claimed is not None
    with pytest.raises(WorkerInvocationError):
        execute_claimed_package(claimed, host, store)
    assert store.get_claim(source.id)["status"] == "released"
    assert (
        allowance_available(
            source,
            tuple(record for _, record in store.scan_runtime_records()),
        )
        == 0
    )

    decision = setup.publisher.publish(effects, **publication)
    assert decision.accepted
    before = store.get_runtime_revision()
    replay = setup.publisher.publish(effects, **publication)
    assert replay.accepted
    assert store.get_runtime_revision() == before
    assert store.get_contract(proposed.id) == proposed
    assert (
        sum(
            record.payload["amount"]
            for record in store.read_task_facts(
                proposed.id,
                (
                    "allowance.granted",
                    "allowance.reserved",
                    "allowance.returned",
                    "allowance.extinguished",
                ),
            )
            if record.record_type == "allowance.granted"
        )
        == 2
    )
    head_id = next(
        record.id
        for record in decision.runtime_records
        if record.record_type == "candidate.committed"
    )
    with store._conn:
        store._conn.execute(
            "DELETE FROM runtime_records WHERE record_id = ?", (head_id,)
        )
    later = funded_recovery_contract(source, budget=1, request_id="after-loss")
    stale = setup.publisher.publish(
        (contract_declaration_effect(later),),
        idempotency_key=f"funded-recovery:{source.id}:after-loss",
        causal_parents=(source.id,),
        purpose=PURPOSE,
    )
    assert not stale.accepted
    stale_rejection = next(
        row for row in stale.runtime_records if row.record_type == "candidate.rejected"
    )
    assert "grant without a head" in stale_rejection.payload["reason"]
    assert store.get_contract(later.id) is None
    assert (
        sum(
            record.payload["amount"]
            for record in store.read_task_facts(
                proposed.id,
                (
                    "allowance.granted",
                    "allowance.reserved",
                    "allowance.returned",
                    "allowance.extinguished",
                ),
            )
            if record.record_type == "allowance.granted"
        )
        == 2
    )
    store.close()


@pytest.mark.parametrize("same_request", [True, False], ids=["replay", "distinct"])
def test_concurrent_requests_commit_one_successor(tmp_path, same_request):
    from aigineering.core.candidate_publisher import CandidatePublisher

    database = tmp_path / "funded-recovery-race.sqlite"
    store = SQLiteStore(database)
    setup = candidate_runtime(store)
    source = setup.accept_contract(
        Contract(id="task:funded-recovery-race", outputs=("report",), budget=0)
    )
    second_store = SQLiteStore(database)
    second_publisher = CandidatePublisher(
        second_store,
        second_store,
        setup.genesis,
        setup.actor_key,
        setup.signer,
    )
    barrier = Barrier(2)

    def publish(request_id, publisher):
        target = funded_recovery_contract(source, budget=1, request_id=request_id)
        barrier.wait(timeout=5)
        return publisher.publish(
            (contract_declaration_effect(target),),
            idempotency_key=f"funded-recovery:{source.id}:{request_id}",
            causal_parents=(source.id,),
            purpose=PURPOSE,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        decisions = tuple(
            future.result(timeout=15)
            for future in (
                pool.submit(publish, "race_a", setup.publisher),
                pool.submit(
                    publish, "race_a" if same_request else "race_b", second_publisher
                ),
            )
        )
    assert sorted(decision.accepted for decision in decisions) == [same_request, True]
    if same_request:
        assert decisions[0].contract == decisions[1].contract
        assert {row.id for row in decisions[0].runtime_records} == {
            row.id for row in decisions[1].runtime_records
        }
    successors = [
        contract
        for contract in store.get_all_contracts()
        if contract.origin == "operator-funded-recovery"
    ]
    assert len(successors) == 1
    grants = second_store.read_task_facts(successors[0].id, ("allowance.granted",))
    assert len(grants) == 1 and grants[0].payload["amount"] == 1
    second_store.close()
    store.close()


def test_funded_recovery_rejects_scope_widening_after_authentication():
    store = SQLiteStore(":memory:")
    setup = candidate_runtime(store)
    source = setup.accept_contract(
        Contract(
            id="task:funded-recovery-scope",
            name="scope source",
            outputs=("report",),
            budget=0,
            tool_scope=("search",),
        )
    )
    canonical = funded_recovery_contract(source, budget=2, request_id="scope")
    widened = contract_from_fields(
        name=canonical.name,
        description=canonical.description,
        inputs=canonical.inputs,
        outputs=canonical.outputs,
        activation=canonical.activation,
        budget=canonical.budget,
        tool_scope=("admin", "search"),
        labels=canonical.labels,
        worker_capabilities=canonical.worker_capabilities,
        worker_pools=canonical.worker_pools,
        delegation_capabilities=canonical.delegation_capabilities,
        delegation_pools=canonical.delegation_pools,
        origin=canonical.origin,
        parent_id=None,
        minting_authority=(),
        sensitive_input_policy=(
            dict(canonical.sensitive_input_policy)
            if canonical.sensitive_input_policy is not None
            else None
        ),
        acceptance_policy=(
            dict(canonical.acceptance_policy)
            if canonical.acceptance_policy is not None
            else None
        ),
        context_asset_ids=canonical.context_asset_ids,
    )
    decision = setup.publisher.publish(
        (contract_declaration_effect(widened),),
        idempotency_key=f"funded-recovery:{source.id}:scope",
        causal_parents=(source.id,),
        purpose=PURPOSE,
    )
    assert not decision.accepted
    assert store.get_contract(widened.id) is None
    assert not store.read_task_facts(
        widened.id,
        ("allowance.granted", "allowance.reserved"),
    )
    store.close()
