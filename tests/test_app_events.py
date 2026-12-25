"""Behavior tests for cursor-bounded app.read_events and app.wait_events."""

from __future__ import annotations

import base64
import json
import time
from dataclasses import replace

from conftest import candidate_runtime

from aigineering.app import (
    OperatorPrincipal,
    Outcome,
    WorkerPrincipal,
    publish_asset,
    publish_contract,
    read_events,
    wait_events,
)
from aigineering.core.ids import contract_identity_v3
from aigineering.core.signing import Ed25519Signer
from aigineering.core.worker_routing import WorkerRegistration
from aigineering.protocol.candidate import ActorKey, create_candidate_proposal
from aigineering.protocol.effect_builders import (
    asset_proposal_effect,
    contract_declaration_effect,
)
from aigineering.protocol.types import Asset, Contract


def _candidate(setup, effects, key: str, *, causal_parents=()):
    return create_candidate_proposal(
        domain_id=setup.genesis.id,
        actor_id=setup.actor_key.actor_id,
        key_id=setup.actor_key.key_id,
        effects=tuple(effects),
        signer=setup.signer,
        idempotency_key=key,
        causal_parents=tuple(causal_parents),
    )


def _setup(store, *, pre_hidden: int = 0):
    setup = candidate_runtime(store)
    for idx in range(pre_hidden):
        res = publish_asset(
            store,
            _candidate(
                setup,
                (
                    asset_proposal_effect(
                        Asset(
                            id="",
                            name=f"pre-hidden-{idx}",
                            content=f"PRE-SECRET-{idx}",
                            promptable=True,
                            disclosure_view="sealed",
                        )
                    ),
                ),
                f"pre-hidden:{idx}",
            ),
        )
        assert res.outcome is Outcome.COMMITTED

    parent = Contract(id="", name="root-ev", outputs=("out",), budget=6)
    parent = replace(parent, id=contract_identity_v3(parent))
    child = Contract(
        id="",
        name="child-ev",
        outputs=("result",),
        budget=2,
        parent_id=parent.id,
        worker_capabilities=("research",),
    )
    child = replace(child, id=contract_identity_v3(child))
    for contract, parents, key in (
        (parent, (), "pub:p"),
        (child, (parent.id,), "pub:c"),
    ):
        assert (
            publish_contract(
                store,
                _candidate(
                    setup,
                    (contract_declaration_effect(contract),),
                    key,
                    causal_parents=parents,
                ),
            ).outcome
            is Outcome.COMMITTED
        )
    signer = Ed25519Signer()
    worker_id = "worker:ev"
    key = ActorKey(
        actor_id=worker_id,
        key_id=f"key:{worker_id}",
        kind=signer.kind,
        public_key=signer.signer_id,
        capabilities=("asset.propose", "worker.submit"),
    )
    setup.authorize_actor(key)
    store.register_worker(
        WorkerRegistration(
            worker_id=worker_id,
            actor_id=key.actor_id,
            key_id=key.key_id,
            enabled=True,
            capabilities=("research",),
            pools=("default",),
            version=1,
            capacity=2,
        )
    )
    from aigineering.runtime import claim_next_package

    claimed = claim_next_package(
        store, worker_id=worker_id, contract_id=child.id, lease_seconds=60
    )
    assert claimed is not None
    worker = WorkerPrincipal(
        domain_id=setup.genesis.id,
        worker_id=worker_id,
        actor_id=key.actor_id,
        key_id=key.key_id,
        contract_id=child.id,
        claim_id=claimed.package.claim_id,
        epoch=claimed.package.claim_epoch,
    )
    op = OperatorPrincipal(domain_id=setup.genesis.id)
    return setup, op, worker, parent, child


def _decode_token(token: str) -> dict:
    padding = "=" * (-len(token) % 4)
    return json.loads(base64.urlsafe_b64decode(token + padding).decode("utf-8"))


def _encode_token(payload: dict) -> str:
    return (
        base64.urlsafe_b64encode(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        )
        .decode("ascii")
        .rstrip("=")
    )


def test_operator_events_cursor_and_gap_ahead(temp_sqlite_store):
    _setup_ctx, op, _worker, _parent, child = _setup(temp_sqlite_store)

    page1 = read_events(temp_sqlite_store, op, after_revision=0, limit=2)
    assert page1.outcome is Outcome.COMMITTED
    assert page1.revision == page1.data["authoritative_revision"]
    assert page1.data["gap"] is False
    assert page1.data["snapshot_required"] is False
    assert len(page1.data["events"]) == 2

    page2 = read_events(
        temp_sqlite_store,
        op,
        after_revision=page1.data["next_revision"],
        limit=50,
    )
    assert page2.outcome is Outcome.COMMITTED
    assert page2.data["gap"] is False
    assert all(
        e["revision"] > page1.data["next_revision"] for e in page2.data["events"]
    )

    scoped = read_events(
        temp_sqlite_store, op, after_revision=0, contract_id=child.id, limit=50
    )
    assert scoped.outcome is Outcome.COMMITTED
    assert all(child.id in e["contract_ids"] for e in scoped.data["events"])

    ahead = read_events(
        temp_sqlite_store,
        op,
        after_revision=page1.data["authoritative_revision"] + 100,
    )
    assert ahead.outcome is Outcome.COMMITTED
    assert ahead.data["gap"] is True
    assert ahead.data["snapshot_required"] is True
    assert ahead.data["gap_reason"] == "cursor_ahead"

    assert (
        read_events(temp_sqlite_store, op, cursor="unexpected").outcome
        is Outcome.BUSINESS_FAILURE
    )


def test_worker_events_scan_across_raw_pages_before_and_after_visible(
    temp_sqlite_store,
):
    setup, _op, worker, parent, child = _setup(temp_sqlite_store, pre_hidden=70)

    # First read must scan past >64 hidden raw rows before visible events.
    first = read_events(temp_sqlite_store, worker, contract_id=child.id, limit=100)
    assert first.outcome is Outcome.COMMITTED
    assert first.revision is None
    assert "revision" not in first.as_dict()
    assert "revision" not in str(first.data)
    assert "PRE-SECRET" not in str(first.as_dict())
    assert first.data["gap"] is False
    assert first.data["events"]
    cursor = first.data["next_cursor"]
    decoded = _decode_token(cursor)
    assert set(decoded) == {"v", "s", "a"}
    assert all(e["contract_id"] == child.id for e in first.data["events"])
    assert all(
        e["record_type"]
        not in {"worker.registered", "candidate.authentication_rejected"}
        for e in first.data["events"]
    )

    # Publish >64 hidden events AFTER the anchor.
    for idx in range(70):
        res = publish_asset(
            temp_sqlite_store,
            _candidate(
                setup,
                (
                    asset_proposal_effect(
                        Asset(
                            id="",
                            name=f"hidden-{idx}",
                            content=f"SECRET-HIDDEN-{idx}",
                            promptable=True,
                            disclosure_view="sealed",
                        )
                    ),
                ),
                f"hidden:{idx}",
            ),
        )
        assert res.outcome is Outcome.COMMITTED

    empty = read_events(
        temp_sqlite_store, worker, contract_id=child.id, cursor=cursor, limit=10
    )
    assert empty.outcome is Outcome.COMMITTED
    assert empty.data["events"] == []
    assert empty.data["next_cursor"] == cursor
    assert empty.data["gap"] is False
    assert "SECRET-HIDDEN" not in str(empty.as_dict())

    # Hidden activity must not wake Worker wait_events early.
    started = time.monotonic()
    waited = wait_events(
        temp_sqlite_store, worker, contract_id=child.id, cursor=cursor, timeout=0.08
    )
    assert time.monotonic() - started >= 0.06
    assert waited.outcome is Outcome.COMMITTED
    assert waited.data["events"] == []
    assert waited.data["next_cursor"] == cursor

    # Missing contract_id, wrong contract_id, or nonzero after_revision rejected.
    assert (
        read_events(temp_sqlite_store, worker, contract_id=None).outcome
        is Outcome.AUTH_REJECTED
    )
    assert (
        read_events(temp_sqlite_store, worker, contract_id=parent.id).outcome
        is Outcome.AUTH_REJECTED
    )
    assert (
        read_events(
            temp_sqlite_store, worker, contract_id=child.id, after_revision=1
        ).outcome
        is Outcome.AUTH_REJECTED
    )


def test_worker_events_claim_head_and_disclosure_isolation(temp_sqlite_store):
    import aigineering.app.events as ev
    from aigineering.core.session import RuntimeRecordReferenceContext
    from aigineering.protocol.runtime_record import create_runtime_record

    _setup_ctx, _op, worker, _parent, child = _setup(temp_sqlite_store)
    other_claim_event = create_runtime_record(
        "attempt.closed",
        {
            "candidate_id": "cand:other",
            "claim_id": "lease:other-claim",
            "contract_id": child.id,
            "outcome": "failed",
        },
    )
    missing_claim_event = create_runtime_record(
        "attempt.closed",
        {"candidate_id": "cand:missing", "contract_id": child.id, "outcome": "failed"},
    )
    other_worker_req = create_runtime_record(
        "worker.claim.requested",
        {
            "contract_id": child.id,
            "worker_id": "worker:other",
            "lease_seconds": 60,
        },
    )
    own_worker_req = create_runtime_record(
        "worker.claim.requested",
        {
            "contract_id": child.id,
            "worker_id": worker.worker_id,
            "key_id": worker.key_id,
            "lease_seconds": 60,
        },
    )
    missing_key_req = create_runtime_record(
        "worker.claim.requested",
        {
            "contract_id": child.id,
            "worker_id": worker.worker_id,
            "lease_seconds": 60,
        },
    )
    missing_epoch_grant = create_runtime_record(
        "claim.granted",
        {
            "contract_id": child.id,
            "claim_id": worker.claim_id,
            "worker_id": worker.worker_id,
        },
    )
    bad_evidence_attested = create_runtime_record(
        "asset.attested",
        {
            "asset_id": "asset:visible-only",
            "evidence_asset_ids": {"not": "a-list"},
        },
    )
    unhashable_evidence_attested = create_runtime_record(
        "asset.attested",
        {
            "asset_id": "asset:visible-only",
            "evidence_asset_ids": [{"nested": "dict"}],
        },
    )
    bad_actor_receipt = create_runtime_record(
        "candidate.received",
        {
            "candidate_id": "cand:bad-actor",
            "domain_id": worker.domain_id,
            "contract_id": child.id,
            "claim_id": worker.claim_id,
            "actor_id": "actor:other",
            "key_id": worker.key_id,
        },
    )
    sealed_asset_event = create_runtime_record(
        "asset.committed",
        {
            "asset": {
                "id": "asset:sealed-undisclosed",
                "name": "secret",
                "created_by": child.id,
                "disclosure_view": "sealed",
                "promptable": True,
            }
        },
    )
    unowned_head = create_runtime_record(
        "candidate.committed",
        {
            "candidate_id": "cand:unowned",
            "closure_version": 1,
            "committed_record_ids": [other_claim_event.id],
        },
    )
    context = RuntimeRecordReferenceContext(
        {
            other_claim_event.id: other_claim_event,
            missing_claim_event.id: missing_claim_event,
            other_worker_req.id: other_worker_req,
            own_worker_req.id: own_worker_req,
            missing_key_req.id: missing_key_req,
            missing_epoch_grant.id: missing_epoch_grant,
            bad_evidence_attested.id: bad_evidence_attested,
            unhashable_evidence_attested.id: unhashable_evidence_attested,
            bad_actor_receipt.id: bad_actor_receipt,
            sealed_asset_event.id: sealed_asset_event,
            unowned_head.id: unowned_head,
        },
        {},
        False,
    )
    disclosed = frozenset({"asset:visible-only"})
    for hidden_record in (
        other_claim_event,
        missing_claim_event,
        other_worker_req,
        missing_key_req,
        missing_epoch_grant,
        bad_evidence_attested,
        unhashable_evidence_attested,
        bad_actor_receipt,
        sealed_asset_event,
        unowned_head,
    ):
        assert not ev._is_record_visible_to_worker(
            temp_sqlite_store,
            hidden_record,
            context,
            worker,
            disclosed_visible_ids=disclosed,
        )
    assert ev._is_record_visible_to_worker(
        temp_sqlite_store,
        own_worker_req,
        context,
        worker,
        disclosed_visible_ids=disclosed,
    )


def test_worker_events_gap_cursor_validation_and_wait_timeout_bounds(
    temp_sqlite_store,
):
    _setup_ctx, _op, worker, _parent, child = _setup(temp_sqlite_store)
    initial = read_events(temp_sqlite_store, worker, contract_id=child.id, limit=5)
    assert initial.outcome is Outcome.COMMITTED
    decoded = _decode_token(initial.data["next_cursor"])

    wrong_version = _encode_token({**decoded, "v": 99})
    v_gap = read_events(
        temp_sqlite_store, worker, contract_id=child.id, cursor=wrong_version
    )
    assert v_gap.outcome is Outcome.COMMITTED
    assert v_gap.data["gap"] is True
    assert v_gap.data["snapshot_required"] is True
    assert v_gap.data["gap_reason"] == "projection_version_mismatch"

    missing_anchor = _encode_token({**decoded, "a": "record:missing-anchor"})
    a_gap = read_events(
        temp_sqlite_store, worker, contract_id=child.id, cursor=missing_anchor
    )
    assert a_gap.outcome is Outcome.COMMITTED
    assert a_gap.data["gap"] is True
    assert a_gap.data["snapshot_required"] is True
    assert a_gap.data["gap_reason"] == "anchor_unrecoverable"

    # Cross-scope, garbage/whitespace, overlong cursors, and stale claim rejected.
    wrong_scope = _encode_token({**decoded, "s": "different-scope"})
    for bad_cursor in (
        wrong_scope,
        f"{initial.data['next_cursor']} ",
        "a" * 5000,
    ):
        assert (
            read_events(
                temp_sqlite_store, worker, contract_id=child.id, cursor=bad_cursor
            ).outcome
            is Outcome.AUTH_REJECTED
        )
    stale = replace(worker, epoch=worker.epoch + 1)
    assert (
        read_events(
            temp_sqlite_store, stale, contract_id=child.id, cursor=wrong_version
        ).outcome
        is Outcome.AUTH_REJECTED
    )
    assert (
        wait_events(
            temp_sqlite_store,
            worker,
            contract_id=child.id,
            timeout=float("nan"),
        ).outcome
        is Outcome.BUSINESS_FAILURE
    )
    assert (
        wait_events(
            temp_sqlite_store,
            worker,
            contract_id=child.id,
            timeout=True,
        ).outcome
        is Outcome.BUSINESS_FAILURE
    )


def test_worker_events_hide_cross_actor_rejection_and_check_head_closure(
    temp_sqlite_store, monkeypatch
):
    import aigineering.app.events as ev
    from aigineering.core.publication_history import candidate_commit_head
    from aigineering.core.session import RuntimeRecordReferenceContext
    from aigineering.protocol.runtime_record import create_runtime_record

    setup, _op, worker, _parent, child = _setup(temp_sqlite_store)

    # 1. Cross-actor candidate.rejected & attempt.closed targeting worker's
    # claim_id must stay hidden because the causal receipt belongs to actor B.
    other_receipt = create_runtime_record(
        "candidate.received",
        {
            "candidate_id": "cand:actor-b",
            "domain_id": worker.domain_id,
            "contract_id": child.id,
            "claim_id": worker.claim_id,
            "actor_id": "actor:b",
            "key_id": "key:b",
        },
    )
    other_rejection = create_runtime_record(
        "candidate.rejected",
        {
            "candidate_id": "cand:actor-b",
            "contract_id": child.id,
            "claim_id": worker.claim_id,
            "effect_types": ["asset.propose"],
            "reason": "claim binding conflict",
        },
        causal_parents=(other_receipt.id,),
    )
    other_attempt = create_runtime_record(
        "attempt.closed",
        {
            "candidate_id": "cand:actor-b",
            "contract_id": child.id,
            "claim_id": worker.claim_id,
            "outcome": "failed",
        },
        causal_parents=(other_rejection.id,),
    )
    own_receipt = create_runtime_record(
        "candidate.received",
        {
            "candidate_id": "cand:actor-a",
            "domain_id": worker.domain_id,
            "contract_id": child.id,
            "claim_id": worker.claim_id,
            "actor_id": worker.actor_id,
            "key_id": worker.key_id,
        },
    )
    own_rejection = create_runtime_record(
        "candidate.rejected",
        {
            "candidate_id": "cand:actor-a",
            "contract_id": child.id,
            "claim_id": worker.claim_id,
            "effect_types": ["asset.propose"],
            "reason": "invalid output",
        },
        causal_parents=(own_receipt.id,),
    )
    own_attempt = create_runtime_record(
        "attempt.closed",
        {
            "candidate_id": "cand:actor-a",
            "contract_id": child.id,
            "claim_id": worker.claim_id,
            "outcome": "failed",
        },
        causal_parents=(own_rejection.id,),
    )
    missing_contract_inv_fail = create_runtime_record(
        "worker.invocation_failed",
        {
            "source_contract_id": child.id,
            "claim_id": worker.claim_id,
            "worker_id": worker.worker_id,
        },
    )
    recovery_rec = create_runtime_record(
        "worker_failure.recovery_scheduled",
        {"contract_id": child.id, "claim_id": worker.claim_id},
    )
    context = RuntimeRecordReferenceContext(
        {
            rec.id: rec
            for rec in (
                other_receipt,
                other_rejection,
                other_attempt,
                own_receipt,
                own_rejection,
                own_attempt,
                missing_contract_inv_fail,
                recovery_rec,
            )
        },
        {},
        False,
    )
    disclosed = frozenset({"asset:visible-only"})
    assert not ev._is_record_visible_to_worker(
        temp_sqlite_store,
        other_rejection,
        context,
        worker,
        disclosed_visible_ids=disclosed,
    )
    assert not ev._is_record_visible_to_worker(
        temp_sqlite_store,
        other_attempt,
        context,
        worker,
        disclosed_visible_ids=disclosed,
    )
    assert not ev._is_record_visible_to_worker(
        temp_sqlite_store,
        missing_contract_inv_fail,
        context,
        worker,
        disclosed_visible_ids=disclosed,
    )
    assert not ev._is_record_visible_to_worker(
        temp_sqlite_store,
        recovery_rec,
        context,
        worker,
        disclosed_visible_ids=disclosed,
    )
    assert ev._is_record_visible_to_worker(
        temp_sqlite_store,
        own_rejection,
        context,
        worker,
        disclosed_visible_ids=disclosed,
    )
    assert ev._is_record_visible_to_worker(
        temp_sqlite_store, own_attempt, context, worker, disclosed_visible_ids=disclosed
    )

    # 2. Valid publication closure reaching _candidate_head_visible_to_worker's
    # member filter: undisclosed sealed asset.committed member hides the head.
    grant = next(
        r
        for r in temp_sqlite_store.read_task_facts(child.id, ("claim.granted",))
        if r.payload.get("claim_id") == worker.claim_id
    )
    cid = "cand:head-member-fence"
    receipt = create_runtime_record(
        "candidate.received",
        {
            "candidate_id": cid,
            "domain_id": setup.genesis.id,
            "contract_id": child.id,
            "claim_id": worker.claim_id,
            "actor_id": worker.actor_id,
            "key_id": worker.key_id,
            "effect_types": ["asset.propose"],
            "metadata": {},
        },
    )
    submitted = create_runtime_record(
        "claim.submitted",
        {
            "candidate_id": cid,
            "claim_id": worker.claim_id,
            "contract_id": child.id,
            "epoch": worker.epoch,
            "package_id": grant.payload["package_id"],
            "worker_id": worker.worker_id,
        },
        causal_parents=(grant.id, receipt.id),
    )
    sealed_commit = create_runtime_record(
        "asset.committed",
        {
            "asset": {
                "id": "asset:sealed-in-closure",
                "name": "secret",
                "content": "redacted",
                "created_by": child.id,
                "disclosure_view": "sealed",
                "promptable": True,
            }
        },
        causal_parents=(receipt.id,),
    )
    head = candidate_commit_head(receipt, (submitted, sealed_commit))
    closure = (receipt, submitted, sealed_commit, head)
    orig_reader = temp_sqlite_store.read_candidate_publication
    monkeypatch.setattr(
        temp_sqlite_store,
        "read_candidate_publication",
        lambda candidate_id: (
            closure if candidate_id == cid else orig_reader(candidate_id)
        ),
    )
    assert not ev._candidate_head_visible_to_worker(
        temp_sqlite_store,
        head.id,
        head.payload,
        worker,
        disclosed_visible_ids=disclosed,
    )
    # Wrong head_record_id is also rejected.
    assert not ev._candidate_head_visible_to_worker(
        temp_sqlite_store,
        "record:wrong-head",
        head.payload,
        worker,
        disclosed_visible_ids=disclosed,
    )
    # When the committed asset IS in disclosed_visible_ids, the exact head passes.
    assert ev._candidate_head_visible_to_worker(
        temp_sqlite_store,
        head.id,
        head.payload,
        worker,
        disclosed_visible_ids=frozenset({"asset:sealed-in-closure"}),
    )
