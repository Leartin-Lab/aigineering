"""Behavior tests for collaboration_status, get_domain_binding, reconcile_candidate."""

from __future__ import annotations

from dataclasses import replace

from conftest import candidate_runtime

from aigineering.app import (
    OperatorPrincipal,
    Outcome,
    WorkerPrincipal,
    collaboration_status,
    get_domain_binding,
    publish_contract,
    reconcile_candidate,
    submit_candidate,
)
from aigineering.core.ids import contract_identity_v3
from aigineering.core.signing import Ed25519Signer
from aigineering.core.worker_routing import WorkerRegistration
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


def _worker_and_claim(
    store, setup, *, worker_id="worker:reconcile", outputs=("result",)
):
    signer = Ed25519Signer()
    actor_key = ActorKey(
        actor_id=worker_id,
        key_id=f"key:{worker_id}",
        kind=signer.kind,
        public_key=signer.signer_id,
        capabilities=("asset.propose", "worker.submit"),
    )
    setup.authorize_actor(actor_key)
    registration = WorkerRegistration(
        worker_id=worker_id,
        actor_id=actor_key.actor_id,
        key_id=actor_key.key_id,
        enabled=True,
        capabilities=("research",),
        pools=("default",),
        version=1,
        capacity=2,
    )
    store.register_worker(registration)
    parent = Contract(id="", name=f"root-{worker_id}", outputs=("root-out",), budget=6)
    parent = replace(parent, id=contract_identity_v3(parent))
    child = Contract(
        id="",
        name=f"child-{worker_id}",
        outputs=outputs,
        budget=2,
        parent_id=parent.id,
        worker_capabilities=("research",),
    )
    child = replace(child, id=contract_identity_v3(child))
    for contract, parents, key in (
        (parent, (), f"pub:root:{worker_id}"),
        (child, (parent.id,), f"pub:child:{worker_id}"),
    ):
        cand = create_candidate_proposal(
            domain_id=setup.genesis.id,
            actor_id=setup.actor_key.actor_id,
            key_id=setup.actor_key.key_id,
            effects=(contract_declaration_effect(contract),),
            signer=setup.signer,
            idempotency_key=key,
            causal_parents=parents,
        )
        assert publish_contract(store, cand).outcome is Outcome.COMMITTED
    from aigineering.runtime import claim_next_package

    claimed = claim_next_package(
        store, worker_id=worker_id, contract_id=child.id, lease_seconds=60
    )
    assert claimed is not None
    principal = WorkerPrincipal(
        domain_id=setup.genesis.id,
        worker_id=worker_id,
        actor_id=actor_key.actor_id,
        key_id=actor_key.key_id,
        contract_id=child.id,
        claim_id=claimed.package.claim_id,
        epoch=claimed.package.claim_epoch,
    )
    return parent, child, claimed.package, signer, actor_key, principal


def test_collaboration_status_operator_only_and_safe(temp_sqlite_store, monkeypatch):
    setup = candidate_runtime(temp_sqlite_store)
    monkeypatch.delenv("AIGINEERING_COLLABORATION", raising=False)
    monkeypatch.delenv("AIGINEERING_REDIS_URL", raising=False)

    op = OperatorPrincipal(domain_id=setup.genesis.id)
    res = collaboration_status(temp_sqlite_store, op)
    assert res.outcome is Outcome.COMMITTED
    assert res.revision is not None
    assert res.data == {
        "mode": "local",
        "backend": "sqlite",
        "authoritative_revision": res.revision,
        "pending": False,
        "watermark": None,
        "lag": None,
        "reason": "",
        "relay_available": None,
    }

    # Custom reader failure must not leak credentials or exception text.
    def _boom(_store):
        raise RuntimeError("redis://secret:password@host:6379")

    err = collaboration_status(temp_sqlite_store, op, status_reader=_boom)
    assert err.outcome is Outcome.UNKNOWN_ERROR
    assert err.error_code == "collaboration_status_unavailable"
    assert "secret:password" not in str(err.as_dict())

    # Custom reader missing required keys or returning non-Mapping fails closed.
    incomplete = collaboration_status(
        temp_sqlite_store, op, status_reader=lambda _store: {"mode": "redis"}
    )
    assert incomplete.outcome is Outcome.UNKNOWN_ERROR
    assert incomplete.error_code == "collaboration_status_unavailable"
    assert (
        collaboration_status(
            temp_sqlite_store, op, status_reader=lambda _store: "bad"
        ).outcome
        is Outcome.UNKNOWN_ERROR
    )

    # Wrong domain and Worker principals are rejected.
    assert (
        collaboration_status(
            temp_sqlite_store, OperatorPrincipal(domain_id="domain:other")
        ).outcome
        is Outcome.AUTH_REJECTED
    )
    _, _, _, _, _, worker = _worker_and_claim(temp_sqlite_store, setup)
    assert (
        collaboration_status(temp_sqlite_store, worker).outcome is Outcome.AUTH_REJECTED
    )


def test_get_domain_binding_operator_and_worker(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    parent, child, pkg, _signer, _key, worker = _worker_and_claim(
        temp_sqlite_store, setup, worker_id="worker:binding"
    )

    op_res = get_domain_binding(
        temp_sqlite_store, OperatorPrincipal(domain_id=setup.genesis.id)
    )
    assert op_res.outcome is Outcome.COMMITTED
    assert op_res.revision is not None
    assert op_res.data == {
        "principal_kind": "operator",
        "domain_id": setup.genesis.id,
    }

    w_res = get_domain_binding(temp_sqlite_store, worker)
    assert w_res.outcome is Outcome.COMMITTED
    assert w_res.revision is None
    assert "revision" not in w_res.as_dict()
    assert w_res.data == {
        "principal_kind": "worker",
        "domain_id": setup.genesis.id,
        "contract_id": child.id,
        "root_contract_id": parent.id,
        "claim_id": pkg.claim_id,
        "claim_epoch": pkg.claim_epoch,
        "package_id": pkg.package_id,
        "worker_id": "worker:binding",
        "registration_version": "1",
    }

    stale_worker = replace(worker, epoch=worker.epoch + 1)
    assert (
        get_domain_binding(temp_sqlite_store, stale_worker).outcome
        is Outcome.AUTH_REJECTED
    )


def test_reconcile_candidate_scopes_worker_and_redacts_sealed(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    _parent, child, pkg, signer, actor_key, worker = _worker_and_claim(
        temp_sqlite_store, setup, worker_id="worker:rec-a"
    )
    _, _, _, _, _, other_worker = _worker_and_claim(
        temp_sqlite_store, setup, worker_id="worker:rec-b"
    )
    sealed_content = "ULTRA-SECRET-SEALED-OUTPUT-VALUE"
    submission = create_candidate_proposal(
        domain_id=setup.genesis.id,
        actor_id=actor_key.actor_id,
        key_id=actor_key.key_id,
        effects=(
            asset_proposal_effect(
                Asset(
                    id="",
                    name="result",
                    content=sealed_content,
                    created_by=child.id,
                    promptable=True,
                    disclosure_view="sealed",
                )
            ),
        ),
        signer=signer,
        idempotency_key="submit-rec-a",
        causal_parents=(),
        claim_binding=CandidateClaimBinding(
            contract_id=child.id,
            claim_id=pkg.claim_id,
            claim_epoch=pkg.claim_epoch,
            package_id=pkg.package_id,
        ),
    )
    submitted = submit_candidate(temp_sqlite_store, submission)
    assert submitted.outcome is Outcome.COMMITTED

    # Owning Worker can still reconcile after claim transitioned to submitted,
    # without receiving global revision or sealed content.
    w_res = reconcile_candidate(temp_sqlite_store, submission.id, worker)
    assert w_res.outcome is Outcome.COMMITTED
    assert w_res.revision is None
    assert "revision" not in w_res.as_dict()
    assert sealed_content not in str(w_res.as_dict())
    assert w_res.data["candidate_id"] == submission.id
    assert w_res.data["committed"] is True
    assert w_res.data["claim_id"] == pkg.claim_id
    assert w_res.data["contract_ids"] == [child.id]
    assert len(w_res.data["asset_ids"]) == 1

    # Other Worker and nonexistent ID produce indistinguishable AUTH_REJECTED.
    out_of_scope = reconcile_candidate(temp_sqlite_store, submission.id, other_worker)
    missing_for_worker = reconcile_candidate(
        temp_sqlite_store, "cand:nonexistent", worker
    )
    assert out_of_scope.outcome is Outcome.AUTH_REJECTED
    assert missing_for_worker.outcome is Outcome.AUTH_REJECTED
    assert out_of_scope.as_dict() == missing_for_worker.as_dict()

    # Wrong epoch in claim history is also rejected indistinguishably.
    wrong_epoch = replace(worker, epoch=worker.epoch + 1)
    assert (
        reconcile_candidate(temp_sqlite_store, submission.id, wrong_epoch).as_dict()
        == missing_for_worker.as_dict()
    )

    # Operator gets committed audit summary with revision and no sealed body.
    op = OperatorPrincipal(domain_id=setup.genesis.id)
    op_res = reconcile_candidate(temp_sqlite_store, submission.id, op)
    assert op_res.outcome is Outcome.COMMITTED
    assert op_res.revision is not None
    assert sealed_content not in str(op_res.as_dict())
    assert op_res.data["candidate_id"] == submission.id

    op_missing = reconcile_candidate(temp_sqlite_store, "cand:nonexistent", op)
    assert op_missing.outcome is Outcome.BUSINESS_FAILURE
    assert op_missing.error_code == "candidate_not_found"


def test_reconcile_candidate_rejects_mismatched_claim_submitted_closure_and_malformed_head(
    temp_sqlite_store, monkeypatch
):
    from aigineering.core.publication_history import candidate_commit_head
    from aigineering.protocol.candidate import WORKER_RAW_OUTPUT_METADATA_KEY
    from aigineering.protocol.runtime_record import create_runtime_record

    setup = candidate_runtime(temp_sqlite_store)
    _parent, child, pkg, signer, actor_key, worker = _worker_and_claim(
        temp_sqlite_store, setup, worker_id="worker:closure-check"
    )
    raw_secret = "RAW-OUTPUT-MUST-NOT-LEAK"
    submission = create_candidate_proposal(
        domain_id=setup.genesis.id,
        actor_id=actor_key.actor_id,
        key_id=actor_key.key_id,
        effects=(
            asset_proposal_effect(
                Asset(
                    id="",
                    name="result",
                    content="ok",
                    created_by=child.id,
                    promptable=True,
                )
            ),
        ),
        signer=signer,
        idempotency_key="submit-closure",
        claim_binding=CandidateClaimBinding(
            contract_id=child.id,
            claim_id=pkg.claim_id,
            claim_epoch=pkg.claim_epoch,
            package_id=pkg.package_id,
        ),
        metadata={WORKER_RAW_OUTPUT_METADATA_KEY: raw_secret},
    )
    assert submit_candidate(temp_sqlite_store, submission).outcome is Outcome.COMMITTED
    w_ok = reconcile_candidate(temp_sqlite_store, submission.id, worker)
    assert w_ok.outcome is Outcome.COMMITTED
    assert raw_secret not in str(w_ok.as_dict())

    # Malformed head raised by Store reader fails closed instead of crashing.
    op = OperatorPrincipal(domain_id=setup.genesis.id)
    orig_read = temp_sqlite_store.read_candidate_publication

    def _malformed_read(cid):
        if cid == "cand:malformed-head":
            raise ValueError("Candidate head member IDs are malformed")
        return orig_read(cid)

    monkeypatch.setattr(
        temp_sqlite_store, "read_candidate_publication", _malformed_read
    )
    assert (
        reconcile_candidate(temp_sqlite_store, "cand:malformed-head", op).error_code
        == "candidate_not_found"
    )
    assert (
        reconcile_candidate(temp_sqlite_store, "cand:malformed-head", worker).as_dict()
        == reconcile_candidate(temp_sqlite_store, "cand:nonexistent", worker).as_dict()
    )

    # Valid publication closure whose claim.submitted has wrong package_id fails
    # indistinguishably for Worker.
    grant = next(
        r
        for r in temp_sqlite_store.read_task_facts(child.id, ("claim.granted",))
        if r.payload.get("claim_id") == pkg.claim_id
    )
    bad_cid = "cand:wrong-pkg-in-closure"
    receipt = create_runtime_record(
        "candidate.received",
        {
            "candidate_id": bad_cid,
            "domain_id": setup.genesis.id,
            "actor_id": actor_key.actor_id,
            "key_id": actor_key.key_id,
            "effect_types": ["asset.propose"],
            "contract_id": child.id,
            "claim_id": pkg.claim_id,
            "metadata": {},
        },
    )
    bad_submitted = create_runtime_record(
        "claim.submitted",
        {
            "candidate_id": bad_cid,
            "claim_id": pkg.claim_id,
            "contract_id": child.id,
            "epoch": pkg.claim_epoch,
            "package_id": "pkg:different",
            "worker_id": worker.worker_id,
        },
        causal_parents=(grant.id, receipt.id),
    )
    head = candidate_commit_head(receipt, (bad_submitted,))
    tampered_history = (receipt, bad_submitted, head)
    monkeypatch.setattr(
        temp_sqlite_store,
        "read_candidate_publication",
        lambda cid: tampered_history if cid == bad_cid else orig_read(cid),
    )
    assert (
        reconcile_candidate(temp_sqlite_store, bad_cid, worker).as_dict()
        == reconcile_candidate(temp_sqlite_store, "cand:nonexistent", worker).as_dict()
    )
