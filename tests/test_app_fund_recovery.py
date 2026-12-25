"""Behavior tests for the signed app.fund_recovery operation."""

from __future__ import annotations

from dataclasses import replace

from conftest import candidate_runtime

from aigineering.app import Outcome, fund_recovery, publish_contract
from aigineering.core.causal_allowance import allowance_available
from aigineering.core.funded_recovery import (
    PURPOSE as FUNDED_RECOVERY_PURPOSE,
    funded_recovery_contract,
)
from aigineering.core.ids import contract_identity_v3
from aigineering.core.signing import Ed25519Signer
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


def _root_contract(
    name: str, *, budget: int = 1, description: str = "sensitive root goal"
) -> Contract:
    contract = Contract(
        id="",
        name=name,
        description=description,
        outputs=("report",),
        budget=budget,
    )
    return replace(contract, id=contract_identity_v3(contract))


def _candidate(
    setup,
    effects,
    key: str,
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


def _publish_exhausted_root(store, setup, *, name: str = "exhausted-root") -> Contract:
    source = _root_contract(name, budget=1)
    assert (
        publish_contract(
            store,
            _candidate(setup, (contract_declaration_effect(source),), f"pub:{name}"),
        ).outcome
        is Outcome.COMMITTED
    )
    # Reserve the full allowance with a child Contract so source available == 0.
    child = Contract(
        id="",
        name=f"{name}-child",
        outputs=("sub",),
        budget=1,
        parent_id=source.id,
    )
    child = replace(child, id=contract_identity_v3(child))
    assert (
        publish_contract(
            store,
            _candidate(
                setup,
                (contract_declaration_effect(child),),
                f"pub:{name}:child",
                causal_parents=(source.id,),
            ),
        ).outcome
        is Outcome.COMMITTED
    )
    facts = store.read_task_facts(
        source.id,
        (
            "allowance.granted",
            "allowance.reserved",
            "allowance.returned",
            "allowance.extinguished",
        ),
    )
    assert allowance_available(source, facts) == 0
    return source


def _recovery_candidate(
    setup,
    source: Contract,
    *,
    budget: int = 4,
    request_id: str = "req_001",
    signer=None,
    actor_id=None,
    key_id=None,
    causal_parents=None,
    metadata=None,
    idempotency_key=None,
):
    proposed = funded_recovery_contract(source, budget=budget, request_id=request_id)
    candidate = _candidate(
        setup,
        (contract_declaration_effect(proposed),),
        idempotency_key or f"funded-recovery:{source.id}:{request_id}",
        causal_parents=(
            (source.id,) if causal_parents is None else tuple(causal_parents)
        ),
        metadata={"purpose": FUNDED_RECOVERY_PURPOSE} if metadata is None else metadata,
        signer=signer,
        actor_id=actor_id,
        key_id=key_id,
    )
    return proposed, candidate


class _PendingCollaboration:
    def __init__(self, *, raises: bool = False):
        self._raises = raises

    def sync(self):
        if self._raises:
            raise RuntimeError("secret redis://password@host detail")
        return False


def test_fund_recovery_commits_root_grant_and_exact_replay(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    source = _publish_exhausted_root(temp_sqlite_store, setup)
    proposed, candidate = _recovery_candidate(
        setup, source, budget=4, request_id="approval_1"
    )

    first = fund_recovery(temp_sqlite_store, source.id, candidate)
    revision_after_first = temp_sqlite_store.get_runtime_revision()
    replay = fund_recovery(temp_sqlite_store, source.id, candidate)
    assert temp_sqlite_store.get_runtime_revision() == revision_after_first

    assert first.outcome is Outcome.COMMITTED
    assert first.revision is not None
    assert first.data["source_contract_id"] == source.id
    assert first.data["successor_contract_id"] == proposed.id
    assert first.data["budget"] == 4
    assert first.data["request_id"] == "approval_1"
    assert first.data["replayed"] is False
    assert first.data["grant_id"]
    assert first.data["declaration_id"]
    assert first.data["receipt_id"]
    assert first.data["head_id"]
    assert first.identifiers == {
        "candidate_id": candidate.id,
        "receipt_id": first.data["receipt_id"],
        "head_id": first.data["head_id"],
        "declaration_id": first.data["declaration_id"],
        "grant_id": first.data["grant_id"],
        "contract_ids": [source.id, proposed.id],
    }
    assert "sensitive root goal" not in str(first.as_dict())

    assert replay.outcome is Outcome.COMMITTED
    assert replay.data["replayed"] is True
    assert replay.data["grant_id"] == first.data["grant_id"]
    assert replay.identifiers == first.identifiers

    successor = temp_sqlite_store.get_contract(proposed.id)
    assert successor is not None
    assert successor.parent_id is None
    assert successor.origin == "operator-funded-recovery"
    facts = temp_sqlite_store.read_task_facts(
        successor.id,
        (
            "allowance.granted",
            "allowance.reserved",
            "allowance.returned",
            "allowance.extinguished",
        ),
    )
    assert allowance_available(successor, facts) == 4


def test_fund_recovery_rejects_second_request_and_unexhausted_source(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    source = _publish_exhausted_root(temp_sqlite_store, setup, name="one-successor")
    _p1, c1 = _recovery_candidate(setup, source, budget=2, request_id="first")
    p2, c2 = _recovery_candidate(setup, source, budget=2, request_id="second")

    assert fund_recovery(temp_sqlite_store, source.id, c1).outcome is Outcome.COMMITTED
    second = fund_recovery(temp_sqlite_store, source.id, c2)
    assert second.outcome is Outcome.BUSINESS_FAILURE
    assert second.error_code == "candidate_rejected"
    second_rejection = temp_sqlite_store.get_runtime_record(
        second.identifiers["rejection_id"]
    )
    assert second_rejection is not None
    assert (
        second_rejection.payload["reason"]
        == "source already has an accepted funded recovery successor"
    )
    assert temp_sqlite_store.get_contract(p2.id) is None

    funded = _root_contract("still-funded", budget=5)
    assert (
        publish_contract(
            temp_sqlite_store,
            _candidate(setup, (contract_declaration_effect(funded),), "pub:funded"),
        ).outcome
        is Outcome.COMMITTED
    )
    pf, cf = _recovery_candidate(setup, funded, budget=2, request_id="too-early")
    res = fund_recovery(temp_sqlite_store, funded.id, cf)
    assert res.outcome is Outcome.BUSINESS_FAILURE
    assert res.error_code == "candidate_rejected"
    funded_rejection = temp_sqlite_store.get_runtime_record(
        res.identifiers["rejection_id"]
    )
    assert funded_rejection is not None
    assert (
        funded_rejection.payload["reason"]
        == "funded recovery source still has available allowance"
    )
    assert temp_sqlite_store.get_contract(pf.id) is None


def test_fund_recovery_rejects_invalid_shape_and_wrong_parent(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    source = _publish_exhausted_root(temp_sqlite_store, setup, name="shape-root")
    proposed, valid = _recovery_candidate(setup, source, budget=2, request_id="shape_1")
    binding = CandidateClaimBinding(
        contract_id=source.id,
        claim_id="claim-1",
        claim_epoch=1,
        package_id="pkg:test",
    )

    blank = fund_recovery(temp_sqlite_store, "  ", valid)
    assert blank.outcome is Outcome.BUSINESS_FAILURE
    assert blank.error_code == "invalid_request"
    assert (
        fund_recovery(
            temp_sqlite_store,
            source.id,
            _candidate(
                setup,
                (asset_proposal_effect(Asset(id="", name="a", content="x")),),
                "bad-effect",
                causal_parents=(source.id,),
                metadata={"purpose": FUNDED_RECOVERY_PURPOSE},
            ),
        ).outcome
        is Outcome.BUSINESS_FAILURE
    )
    assert (
        fund_recovery(
            temp_sqlite_store,
            source.id,
            _candidate(
                setup,
                (contract_declaration_effect(proposed),),
                "missing-purpose",
                causal_parents=(source.id,),
            ),
        ).outcome
        is Outcome.BUSINESS_FAILURE
    )
    assert (
        fund_recovery(
            temp_sqlite_store,
            source.id,
            _candidate(
                setup,
                (contract_declaration_effect(proposed),),
                "with-claim",
                causal_parents=(source.id,),
                claim_binding=binding,
                metadata={"purpose": FUNDED_RECOVERY_PURPOSE},
            ),
        ).outcome
        is Outcome.BUSINESS_FAILURE
    )
    _pw, wrong_parent = _recovery_candidate(
        setup, source, budget=2, request_id="wrong_parent", causal_parents=()
    )
    wrong_res = fund_recovery(temp_sqlite_store, source.id, wrong_parent)
    assert wrong_res.outcome is Outcome.BUSINESS_FAILURE
    assert wrong_res.error_code == "invalid_funded_recovery"


def test_fund_recovery_rejects_unauthenticated_and_unauthorized_actors(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    source = _publish_exhausted_root(temp_sqlite_store, setup, name="auth-root")
    proposed, _ = _recovery_candidate(setup, source, budget=2, request_id="auth_1")

    rogue = Ed25519Signer()
    _, unauth = _recovery_candidate(
        setup,
        source,
        budget=2,
        request_id="auth_1",
        signer=rogue,
        actor_id="actor:rogue",
        key_id="key:rogue",
    )
    unauth_res = fund_recovery(temp_sqlite_store, source.id, unauth)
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
    _, forbidden = _recovery_candidate(
        setup,
        source,
        budget=2,
        request_id="auth_1",
        signer=limited_signer,
        actor_id=limited_key.actor_id,
        key_id=limited_key.key_id,
    )
    forbidden_res = fund_recovery(temp_sqlite_store, source.id, forbidden)
    assert forbidden_res.outcome is Outcome.AUTH_REJECTED
    assert forbidden_res.error_code == "forbidden"
    assert temp_sqlite_store.get_contract(proposed.id) is None


def test_fund_recovery_pending_relay_unknown_and_proof_fence(
    temp_sqlite_store, monkeypatch
):
    import aigineering.app.operations as ops
    from aigineering.core.candidate_decision import CommitmentDecision

    setup = candidate_runtime(temp_sqlite_store)
    source = _publish_exhausted_root(temp_sqlite_store, setup, name="relay-root")
    proposed, candidate = _recovery_candidate(
        setup, source, budget=3, request_id="relay_1"
    )

    pending = fund_recovery(
        temp_sqlite_store,
        source.id,
        candidate,
        collaboration=_PendingCollaboration(raises=True),
    )
    assert pending.outcome is Outcome.PENDING_RELAY
    assert pending.relay_pending is True
    assert pending.error_code == "redis_sync_pending"
    assert pending.reason == "relay_unavailable"
    assert pending.revision is not None
    assert pending.identifiers["grant_id"]
    assert pending.identifiers["contract_ids"] == [source.id, proposed.id]
    assert "secret redis://password" not in str(pending.as_dict())

    pending_false = fund_recovery(
        temp_sqlite_store,
        source.id,
        candidate,
        collaboration=_PendingCollaboration(raises=False),
    )
    assert pending_false.outcome is Outcome.PENDING_RELAY
    assert pending_false.reason == "relay_not_current"

    class _BoomCommitter:
        def __init__(self, *_a, **_kw):
            pass

        def commit(self, *_a, **_kw):
            raise RuntimeError("secret db credential")

    monkeypatch.setattr(ops, "CandidateCommitter", _BoomCommitter)
    unknown = fund_recovery(temp_sqlite_store, source.id, candidate)
    assert unknown.outcome is Outcome.UNKNOWN_ERROR
    assert unknown.error_code == "result_unknown"
    assert unknown.identifiers == {"candidate_id": candidate.id}
    assert "secret db credential" not in str(unknown.as_dict())

    class _MismatchCommitter:
        def __init__(self, *_a, **_kw):
            pass

        def commit(self, *_a, **_kw):
            return CommitmentDecision(
                candidate_id="cand:does-not-exist",
                accepted=True,
                replayed=True,
                runtime_records=(),
                trace_entries=(),
                contracts=(),
                assets=(),
            )

    monkeypatch.setattr(ops, "CandidateCommitter", _MismatchCommitter)
    mismatch = fund_recovery(temp_sqlite_store, source.id, candidate)
    assert mismatch.outcome is Outcome.BUSINESS_FAILURE
    assert mismatch.error_code == "funded_recovery_invalid"
    assert mismatch.data == {"candidate_accepted": True, "facts_retained": True}
    assert mismatch.revision is not None
    assert mismatch.identifiers == {"candidate_id": "cand:does-not-exist"}

    monkeypatch.setattr(ops, "CandidateCommitter", _MismatchCommitter)
    mismatch = fund_recovery(temp_sqlite_store, source.id, candidate)
    assert mismatch.outcome is Outcome.BUSINESS_FAILURE
    assert mismatch.error_code == "funded_recovery_invalid"
    assert mismatch.data == {"candidate_accepted": True, "facts_retained": True}
    assert mismatch.revision is not None
    assert mismatch.identifiers == {"candidate_id": "cand:does-not-exist"}


def test_fund_recovery_proof_rejects_valid_publication_with_wrong_source_or_extra_grant_field(
    temp_sqlite_store, monkeypatch
):
    """Generic publication proof stays valid while feature fences reject."""
    import aigineering.app.operations as ops
    from aigineering.core.candidate_decision import CommitmentDecision
    from aigineering.core.publication_history import candidate_commit_head
    from aigineering.protocol.runtime_record import create_runtime_record
    from aigineering.protocol.wire import contract_to_dict

    setup = candidate_runtime(temp_sqlite_store)
    source = _publish_exhausted_root(temp_sqlite_store, setup, name="proof-source")
    other_source = _publish_exhausted_root(
        temp_sqlite_store, setup, name="proof-other-source"
    )
    proposed, candidate = _recovery_candidate(
        setup, source, budget=2, request_id="proof_1"
    )
    assert (
        fund_recovery(temp_sqlite_store, source.id, candidate).outcome
        is Outcome.COMMITTED
    )

    # 1. Valid publication for `source`, re-checked against `other_source`:
    # hits canonical source_tag/derivation fence in _verify_funded_recovery_proof.
    with temp_sqlite_store.read_snapshot():
        with __import__("pytest").raises(ValueError, match="canonical derivation"):
            ops._verify_funded_recovery_proof(
                temp_sqlite_store,
                other_source.id,
                candidate.id,
                domain_id=setup.genesis.id,
                replayed=True,
            )

    # 2. Valid publication closure with extra field in allowance.granted payload:
    # hits exact grant payload key-set fence.
    cand_id = "cand:tampered-grant-field"
    receipt = create_runtime_record(
        "candidate.received",
        {
            "candidate_id": cand_id,
            "domain_id": setup.genesis.id,
            "actor_id": setup.actor_key.actor_id,
            "key_id": setup.actor_key.key_id,
            "effect_types": ["contract.declare"],
            "metadata": {"purpose": FUNDED_RECOVERY_PURPOSE},
        },
        causal_parents=(source.id,),
    )
    declaration = create_runtime_record(
        "contract.declared",
        {
            "candidate_id": cand_id,
            "contract": contract_to_dict(proposed),
        },
        causal_parents=(receipt.id,),
    )
    tampered_grant = create_runtime_record(
        "allowance.granted",
        {
            "amount": proposed.budget,
            "contract_id": proposed.id,
            "grant_id": f"grant:{proposed.id}",
            "purpose": "root",
            "source_contract_id": "",
            "reservation_id": "res:unexpected",
        },
        causal_parents=(receipt.id,),
    )
    head = candidate_commit_head(receipt, (declaration, tampered_grant))
    tampered_history = (receipt, declaration, tampered_grant, head)
    orig_reader = temp_sqlite_store.read_candidate_publication
    monkeypatch.setattr(
        temp_sqlite_store,
        "read_candidate_publication",
        lambda cid: tampered_history if cid == cand_id else orig_reader(cid),
    )

    class _TamperedCommitter:
        def __init__(self, *_a, **_kw):
            pass

        def commit(self, *_a, **_kw):
            return CommitmentDecision(
                candidate_id=cand_id,
                accepted=True,
                replayed=True,
                runtime_records=tampered_history,
                trace_entries=(),
                contracts=(proposed,),
                assets=(),
            )

    with temp_sqlite_store.read_snapshot():
        with __import__("pytest").raises(ValueError, match="grant proof differs"):
            ops._verify_funded_recovery_proof(
                temp_sqlite_store,
                source.id,
                cand_id,
                domain_id=setup.genesis.id,
                replayed=True,
            )

    monkeypatch.setattr(ops, "CandidateCommitter", _TamperedCommitter)
    res = fund_recovery(temp_sqlite_store, source.id, candidate)
    assert res.outcome is Outcome.BUSINESS_FAILURE
    assert res.error_code == "funded_recovery_invalid"
    assert res.data == {"candidate_accepted": True, "facts_retained": True}
