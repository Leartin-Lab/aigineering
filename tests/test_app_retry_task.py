"""Behavior tests for the canonical app.retry_task operation."""

from __future__ import annotations

from dataclasses import replace

from conftest import candidate_runtime

from aigineering.app import Outcome, publish_contract, retry_task
from aigineering.core.causal_allowance import allowance_available
from aigineering.core.ids import contract_identity_v3
from aigineering.core.signing import Ed25519Signer
from aigineering.plugins.task_semantics import retry_contract
from aigineering.protocol.candidate import (
    ActorKey,
    CandidateClaimBinding,
    create_candidate_proposal,
)
from aigineering.protocol.effect_builders import (
    asset_proposal_effect,
    contract_declaration_effect,
)
from aigineering.protocol.types import Asset, Contract


def _contract(
    name: str, *, parent_id: str | None = None, budget: int = 2, description: str = ""
) -> Contract:
    contract = Contract(
        id="",
        name=name,
        description=description,
        outputs=("result",),
        budget=budget,
        parent_id=parent_id,
    )
    return replace(contract, id=contract_identity_v3(contract))


def _candidate(
    setup,
    effects,
    key,
    *,
    causal_parents=(),
    claim_binding=None,
    metadata=None,
    signer=None,
    actor_id=None,
    key_id=None,
):
    return create_candidate_proposal(
        domain_id=setup.genesis.id,
        actor_id=actor_id or setup.actor_key.actor_id,
        key_id=key_id or setup.actor_key.key_id,
        effects=tuple(effects),
        signer=signer or setup.signer,
        idempotency_key=key,
        causal_parents=tuple(causal_parents),
        claim_binding=claim_binding,
        metadata=metadata or {},
    )


def _publish_parent_and_child(
    store,
    setup,
    *,
    parent_budget=6,
    child_budget=2,
    description="sensitive secret description",
):
    parent = _contract("parent", budget=parent_budget)
    parent_result = publish_contract(
        store,
        _candidate(setup, (contract_declaration_effect(parent),), "pub-parent"),
    )
    assert parent_result.outcome is Outcome.COMMITTED
    child = _contract(
        "child", parent_id=parent.id, budget=child_budget, description=description
    )
    child_result = publish_contract(
        store,
        _candidate(
            setup,
            (contract_declaration_effect(child),),
            "pub-child",
            causal_parents=(parent.id,),
        ),
    )
    assert child_result.outcome is Outcome.COMMITTED
    return parent, child


class _PendingCollaboration:
    def __init__(self, *, raises: bool = False):
        self._raises = raises

    def sync(self):
        if self._raises:
            raise RuntimeError("secret redis://password@host detail")
        return False


def test_retry_task_commits_with_exact_witness_and_replays(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    parent, child = _publish_parent_and_child(temp_sqlite_store, setup)
    proposed = retry_contract(child)
    candidate = _candidate(
        setup,
        (contract_declaration_effect(proposed),),
        f"retry:{child.id}:{proposed.id}",
        causal_parents=(child.id,),
    )

    first = retry_task(temp_sqlite_store, child.id, candidate)
    replay = retry_task(temp_sqlite_store, child.id, candidate)

    assert first.outcome is Outcome.COMMITTED
    assert first.revision is not None
    assert first.data["original_contract_id"] == child.id
    assert first.data["retry_contract_id"] == proposed.id
    assert first.data["budget"] == child.budget
    assert first.data["replayed"] is False
    witness = first.data["witness"]
    assert witness["source_contract_id"] == child.id
    assert witness["target_contract_id"] == proposed.id
    assert witness["candidate_id"] == candidate.id
    assert witness["source_declaration_id"]
    assert witness["source_receipt_id"]
    assert witness["source_head_id"]
    assert witness["target_declaration_id"]
    assert witness["target_receipt_id"]
    assert witness["target_head_id"]
    assert first.identifiers == {
        "candidate_id": candidate.id,
        "receipt_id": witness["target_receipt_id"],
        "head_id": witness["target_head_id"],
        "contract_ids": [child.id, proposed.id],
    }
    assert "sensitive secret description" not in str(first.as_dict())

    assert replay.outcome is Outcome.COMMITTED
    assert replay.data["replayed"] is True
    assert replay.data["witness"] == witness
    assert replay.identifiers == first.identifiers

    allowance_records = temp_sqlite_store.read_task_facts(
        parent.id,
        (
            "allowance.granted",
            "allowance.reserved",
            "allowance.returned",
            "allowance.extinguished",
        ),
    )
    assert allowance_available(parent, allowance_records) == 2


def test_retry_task_rejects_root_retry_without_minting_allowance(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    root = _contract("root-only", budget=3)
    assert (
        publish_contract(
            temp_sqlite_store,
            _candidate(setup, (contract_declaration_effect(root),), "pub-root"),
        ).outcome
        is Outcome.COMMITTED
    )
    proposed = retry_contract(root)
    candidate = _candidate(
        setup,
        (contract_declaration_effect(proposed),),
        f"retry:{root.id}:{proposed.id}",
        causal_parents=(root.id,),
    )

    result = retry_task(temp_sqlite_store, root.id, candidate)

    assert result.outcome is Outcome.BUSINESS_FAILURE
    assert result.error_code == "candidate_rejected"
    assert result.identifiers["rejection_id"]
    assert temp_sqlite_store.get_contract(proposed.id) is None


def test_retry_task_rejects_non_canonical_successor_and_wrong_parent(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    parent, child = _publish_parent_and_child(temp_sqlite_store, setup)
    tampered = replace(retry_contract(child), budget=99)
    tampered = replace(tampered, id=contract_identity_v3(tampered))
    bad_successor = _candidate(
        setup,
        (contract_declaration_effect(tampered),),
        "bad-successor",
        causal_parents=(child.id,),
    )
    wrong_parent = _candidate(
        setup,
        (contract_declaration_effect(retry_contract(child)),),
        "wrong-parent",
        causal_parents=(parent.id,),
    )

    res_bad = retry_task(temp_sqlite_store, child.id, bad_successor)
    res_parent = retry_task(temp_sqlite_store, child.id, wrong_parent)

    assert res_bad.outcome is Outcome.BUSINESS_FAILURE
    assert res_bad.error_code == "invalid_retry_relation"
    assert res_parent.outcome is Outcome.BUSINESS_FAILURE
    assert res_parent.error_code == "invalid_retry_relation"
    assert temp_sqlite_store.get_contract(tampered.id) is None


def test_retry_task_rejects_insufficient_parent_allowance(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    _parent, child = _publish_parent_and_child(
        temp_sqlite_store, setup, parent_budget=2, child_budget=2
    )
    proposed = retry_contract(child)
    candidate = _candidate(
        setup,
        (contract_declaration_effect(proposed),),
        "insufficient-allowance",
        causal_parents=(child.id,),
    )

    result = retry_task(temp_sqlite_store, child.id, candidate)

    assert result.outcome is Outcome.BUSINESS_FAILURE
    assert result.error_code == "candidate_rejected"
    assert result.identifiers["rejection_id"]
    assert temp_sqlite_store.get_contract(proposed.id) is None


def test_retry_task_rejects_invalid_shape_and_funded_purpose(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    _parent, child = _publish_parent_and_child(temp_sqlite_store, setup)
    proposed = retry_contract(child)
    binding = CandidateClaimBinding(
        contract_id=child.id,
        claim_id="claim-1",
        claim_epoch=1,
        package_id="pkg:test",
    )

    assert (
        retry_task(
            temp_sqlite_store,
            "   ",
            _candidate(
                setup,
                (contract_declaration_effect(proposed),),
                "k0",
                causal_parents=(child.id,),
            ),
        ).outcome
        is Outcome.BUSINESS_FAILURE
    )
    assert (
        retry_task(
            temp_sqlite_store,
            child.id,
            _candidate(
                setup,
                (asset_proposal_effect(Asset(id="", name="a", content="x")),),
                "k1",
                causal_parents=(child.id,),
            ),
        ).outcome
        is Outcome.BUSINESS_FAILURE
    )
    assert (
        retry_task(
            temp_sqlite_store,
            child.id,
            _candidate(
                setup,
                (contract_declaration_effect(proposed),),
                "k2",
                causal_parents=(child.id,),
                claim_binding=binding,
            ),
        ).outcome
        is Outcome.BUSINESS_FAILURE
    )
    assert (
        retry_task(
            temp_sqlite_store,
            child.id,
            _candidate(
                setup,
                (contract_declaration_effect(proposed),),
                "k3",
                causal_parents=(child.id,),
                metadata={"purpose": "operator-funded-recovery"},
            ),
        ).outcome
        is Outcome.BUSINESS_FAILURE
    )


def test_retry_task_rejects_unauthenticated_and_unauthorized_actors(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    _parent, child = _publish_parent_and_child(temp_sqlite_store, setup)
    proposed = retry_contract(child)

    rogue = Ed25519Signer()
    unauth = _candidate(
        setup,
        (contract_declaration_effect(proposed),),
        "unauth-retry",
        causal_parents=(child.id,),
        signer=rogue,
        actor_id="actor:rogue",
        key_id="key:rogue",
    )
    unauth_res = retry_task(temp_sqlite_store, child.id, unauth)
    assert unauth_res.outcome is Outcome.AUTH_REJECTED
    assert unauth_res.error_code == "authentication_rejected"

    limited_signer = Ed25519Signer()
    limited_key = ActorKey(
        actor_id="actor:limited",
        key_id="key:limited",
        kind=limited_signer.kind,
        public_key=limited_signer.signer_id,
        capabilities=("asset.propose",),
    )
    setup.authorize_actor(limited_key)
    forbidden = _candidate(
        setup,
        (contract_declaration_effect(proposed),),
        "forbidden-retry",
        causal_parents=(child.id,),
        signer=limited_signer,
        actor_id=limited_key.actor_id,
        key_id=limited_key.key_id,
    )
    forbidden_res = retry_task(temp_sqlite_store, child.id, forbidden)
    assert forbidden_res.outcome is Outcome.AUTH_REJECTED
    assert forbidden_res.error_code == "forbidden"
    assert temp_sqlite_store.get_contract(proposed.id) is None


def test_retry_task_pending_relay_preserves_exact_ids_and_unknown_error_is_safe(
    temp_sqlite_store, monkeypatch
):
    setup = candidate_runtime(temp_sqlite_store)
    _parent, child = _publish_parent_and_child(temp_sqlite_store, setup)
    proposed = retry_contract(child)
    candidate = _candidate(
        setup,
        (contract_declaration_effect(proposed),),
        f"retry:{child.id}:{proposed.id}",
        causal_parents=(child.id,),
    )

    pending = retry_task(
        temp_sqlite_store,
        child.id,
        candidate,
        collaboration=_PendingCollaboration(raises=True),
    )
    assert pending.outcome is Outcome.PENDING_RELAY
    assert pending.relay_pending is True
    assert pending.error_code == "redis_sync_pending"
    assert pending.reason == "relay_unavailable"
    assert pending.revision is not None
    assert pending.identifiers["candidate_id"] == candidate.id
    assert pending.identifiers["contract_ids"] == [child.id, proposed.id]
    assert "secret redis://password" not in str(pending.as_dict())
    assert temp_sqlite_store.get_contract(proposed.id) == proposed

    import aigineering.app.operations as ops

    class _BoomCommitter:
        def __init__(self, *_a, **_kw):
            pass

        def commit(self, *_a, **_kw):
            raise RuntimeError("secret db credential")

    monkeypatch.setattr(ops, "CandidateCommitter", _BoomCommitter)
    unknown = retry_task(temp_sqlite_store, child.id, candidate)
    assert unknown.outcome is Outcome.UNKNOWN_ERROR
    assert unknown.error_code == "result_unknown"
    assert unknown.identifiers == {"candidate_id": candidate.id}
    assert "secret db credential" not in str(unknown.as_dict())


def test_retry_task_replay_of_mismatched_source_candidate_fails_witness_check(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    parent, child_a = _publish_parent_and_child(
        temp_sqlite_store, setup, parent_budget=10, child_budget=2
    )
    child_b = _contract("child-b", parent_id=parent.id, budget=2)
    assert (
        publish_contract(
            temp_sqlite_store,
            _candidate(
                setup,
                (contract_declaration_effect(child_b),),
                "pub-child-b",
                causal_parents=(parent.id,),
            ),
        ).outcome
        is Outcome.COMMITTED
    )
    proposed_b = retry_contract(child_b)
    candidate_b = _candidate(
        setup,
        (contract_declaration_effect(proposed_b),),
        f"retry:{child_b.id}:{proposed_b.id}",
        causal_parents=(child_b.id,),
    )
    assert (
        retry_task(temp_sqlite_store, child_b.id, candidate_b).outcome
        is Outcome.COMMITTED
    )

    # A candidate claiming child_a as parent with child_b's target is stopped at
    # the pre-commit causal_parents guard before entering commit().
    mismatched_parents = retry_task(temp_sqlite_store, child_a.id, candidate_b)
    assert mismatched_parents.outcome is Outcome.BUSINESS_FAILURE
    assert mismatched_parents.error_code == "invalid_retry_relation"


def test_retry_task_rejects_duplicate_distinct_candidate_without_second_declaration(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    parent, child = _publish_parent_and_child(
        temp_sqlite_store, setup, parent_budget=10, child_budget=2
    )
    proposed = retry_contract(child)
    first_candidate = _candidate(
        setup,
        (contract_declaration_effect(proposed),),
        f"retry:{child.id}:{proposed.id}:first",
        causal_parents=(child.id,),
    )
    second_candidate = _candidate(
        setup,
        (contract_declaration_effect(proposed),),
        f"retry:{child.id}:{proposed.id}:second",
        causal_parents=(child.id,),
    )

    first = retry_task(temp_sqlite_store, child.id, first_candidate)
    second = retry_task(temp_sqlite_store, child.id, second_candidate)

    assert first.outcome is Outcome.COMMITTED
    assert second.outcome is Outcome.BUSINESS_FAILURE
    assert second.error_code == "invalid_retry_relation"
    declarations = temp_sqlite_store.read_task_facts(
        proposed.id, ("contract.declared",)
    )
    assert len(declarations) == 1
    assert declarations[0].payload["candidate_id"] == first_candidate.id
    allowance_records = temp_sqlite_store.read_task_facts(
        parent.id,
        (
            "allowance.granted",
            "allowance.reserved",
            "allowance.returned",
            "allowance.extinguished",
        ),
    )
    assert allowance_available(parent, allowance_records) == 6


def test_retry_task_classifies_missing_protected_capability_as_auth_rejected(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    parent = _contract("protected-parent", budget=6)
    parent = replace(parent, minting_authority=("result",))
    parent = replace(parent, id=contract_identity_v3(parent))
    full_signer = Ed25519Signer()
    full_key = ActorKey(
        actor_id="actor:protected-publisher",
        key_id="key:protected-publisher",
        kind=full_signer.kind,
        public_key=full_signer.signer_id,
        capabilities=("contract.publish", "contract.publish.protected"),
    )
    setup.authorize_actor(full_key)
    assert (
        publish_contract(
            temp_sqlite_store,
            _candidate(
                setup,
                (contract_declaration_effect(parent),),
                "pub-protected-parent",
                signer=full_signer,
                actor_id=full_key.actor_id,
                key_id=full_key.key_id,
            ),
        ).outcome
        is Outcome.COMMITTED
    )
    child = _contract("protected-child", parent_id=parent.id, budget=2)
    child = replace(child, minting_authority=("result",))
    child = replace(child, id=contract_identity_v3(child))
    assert (
        publish_contract(
            temp_sqlite_store,
            _candidate(
                setup,
                (contract_declaration_effect(child),),
                "pub-protected-child",
                causal_parents=(parent.id,),
                signer=full_signer,
                actor_id=full_key.actor_id,
                key_id=full_key.key_id,
            ),
        ).outcome
        is Outcome.COMMITTED
    )
    plain_signer = Ed25519Signer()
    plain_key = ActorKey(
        actor_id="actor:plain-publisher",
        key_id="key:plain-publisher",
        kind=plain_signer.kind,
        public_key=plain_signer.signer_id,
        capabilities=("contract.publish",),
    )
    setup.authorize_actor(plain_key)
    proposed = retry_contract(child)
    forbidden = _candidate(
        setup,
        (contract_declaration_effect(proposed),),
        "protected-retry-forbidden",
        causal_parents=(child.id,),
        signer=plain_signer,
        actor_id=plain_key.actor_id,
        key_id=plain_key.key_id,
    )

    result = retry_task(temp_sqlite_store, child.id, forbidden)

    assert result.outcome is Outcome.AUTH_REJECTED
    assert result.error_code == "forbidden"
    assert temp_sqlite_store.get_contract(proposed.id) is None


def test_retry_task_witness_fence_catches_committed_mismatch(
    temp_sqlite_store, monkeypatch
):
    import aigineering.app.operations as ops
    from aigineering.core.candidate_decision import CommitmentDecision

    setup = candidate_runtime(temp_sqlite_store)
    parent, child_a = _publish_parent_and_child(
        temp_sqlite_store, setup, parent_budget=10, child_budget=2
    )
    child_b = _contract("child-b-witness", parent_id=parent.id, budget=2)
    assert (
        publish_contract(
            temp_sqlite_store,
            _candidate(
                setup,
                (contract_declaration_effect(child_b),),
                "pub-child-b-witness",
                causal_parents=(parent.id,),
            ),
        ).outcome
        is Outcome.COMMITTED
    )
    proposed_b = retry_contract(child_b)
    candidate_b = _candidate(
        setup,
        (contract_declaration_effect(proposed_b),),
        f"retry:{child_b.id}:{proposed_b.id}",
        causal_parents=(child_b.id,),
    )
    committed_b = retry_task(temp_sqlite_store, child_b.id, candidate_b)
    assert committed_b.outcome is Outcome.COMMITTED

    # Candidate claims child_a as parent (passes pre-commit guard), while the
    # committer returns candidate_b's committed decision — forcing execution into
    # _verify_retry_witness().
    candidate_for_a = _candidate(
        setup,
        (contract_declaration_effect(retry_contract(child_a)),),
        "witness-mismatch-a",
        causal_parents=(child_a.id,),
    )

    class _MismatchedReplayCommitter:
        def __init__(self, *_a, **_kw):
            pass

        def commit(self, *_a, **_kw):
            return CommitmentDecision(
                candidate_id=candidate_b.id,
                accepted=True,
                replayed=True,
                runtime_records=(),
                trace_entries=(),
                contracts=(proposed_b,),
                assets=(),
            )

    monkeypatch.setattr(ops, "CandidateCommitter", _MismatchedReplayCommitter)
    result = retry_task(temp_sqlite_store, child_a.id, candidate_for_a)

    assert result.outcome is Outcome.BUSINESS_FAILURE
    assert result.error_code == "retry_relation_invalid"
    assert result.data == {"candidate_accepted": True, "facts_retained": True}
    assert result.revision is not None
    assert result.identifiers["candidate_id"] == candidate_b.id


def test_retry_task_pending_relay_false_and_post_commit_snapshot_error(
    temp_sqlite_store, monkeypatch
):
    setup = candidate_runtime(temp_sqlite_store)
    _parent, child = _publish_parent_and_child(temp_sqlite_store, setup)
    proposed = retry_contract(child)
    candidate = _candidate(
        setup,
        (contract_declaration_effect(proposed),),
        f"retry:{child.id}:{proposed.id}",
        causal_parents=(child.id,),
    )

    pending = retry_task(
        temp_sqlite_store,
        child.id,
        candidate,
        collaboration=_PendingCollaboration(raises=False),
    )
    assert pending.outcome is Outcome.PENDING_RELAY
    assert pending.reason == "relay_not_current"
    assert pending.relay_pending is True
    assert pending.identifiers["contract_ids"] == [child.id, proposed.id]

    def _boom_snapshot():
        raise RuntimeError("secret snapshot failure")

    monkeypatch.setattr(temp_sqlite_store, "read_snapshot", _boom_snapshot)
    unknown = retry_task(temp_sqlite_store, child.id, candidate)
    assert unknown.outcome is Outcome.UNKNOWN_ERROR
    assert unknown.error_code == "result_unknown"
    assert unknown.identifiers["candidate_id"] == candidate.id
    assert "secret snapshot failure" not in str(unknown.as_dict())


def test_retry_task_replay_succeeds_when_parent_allowance_is_exhausted(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    _parent, child = _publish_parent_and_child(
        temp_sqlite_store, setup, parent_budget=4, child_budget=2
    )
    proposed = retry_contract(child)
    candidate = _candidate(
        setup,
        (contract_declaration_effect(proposed),),
        f"retry:{child.id}:{proposed.id}",
        causal_parents=(child.id,),
    )

    first = retry_task(temp_sqlite_store, child.id, candidate)
    assert first.outcome is Outcome.COMMITTED
    replay = retry_task(temp_sqlite_store, child.id, candidate)
    assert replay.outcome is Outcome.COMMITTED
    assert replay.data["replayed"] is True
    assert replay.data["witness"] == first.data["witness"]
