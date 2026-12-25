from dataclasses import replace
import sqlite3

import pytest

from conftest import candidate_runtime, hosted_worker

from aigineering.agent.mock import MockWorker
from aigineering.agent.worker import compile_worker_envelope
from aigineering.adapters.redis_query import QueryProjectionUnavailable
from aigineering.app import Outcome, claim_package, submit_candidate
from aigineering.core.domain import initialize_genesis
from aigineering.core.signing import Ed25519Signer
from aigineering.core.sqlite_store import WorkerBindingConflict
from aigineering.protocol.candidate import (
    ActorKey,
    CandidateClaimBinding,
    create_candidate_proposal,
    create_genesis_manifest,
)
from aigineering.protocol.effect_builders import (
    actor_revocation_effect,
    contract_declaration_effect,
)
from aigineering.protocol.envelope import CandidateEnvelope
from aigineering.protocol.types import Contract
from aigineering.runtime import claim_next_package


class PendingRelay:
    def __init__(self, error=False):
        self.calls = 0
        self.error = error

    def sync(self):
        self.calls += 1
        if self.error:
            raise QueryProjectionUnavailable("private relay diagnostic")
        return False


def _setup_claim(store, name="submit", *, budget=4, setup=None):
    setup = candidate_runtime(store) if setup is None else setup
    contract = setup.accept_contract(
        Contract(
            id="",
            name=name,
            outputs=(f"{name}-result",),
            budget=budget,
        )
    )
    host = hosted_worker(
        store,
        MockWorker(worker_id=f"worker:{name}"),
        genesis=setup.genesis,
        authority_key=setup.actor_key,
        authority_signer=setup.signer,
    )
    package_result = claim_package(
        store,
        host.claim_candidate(request_id=f"claim:{name}", contract_id=contract.id),
        claim_next=claim_next_package,
        genesis=setup.genesis,
    )
    assert package_result.outcome is Outcome.COMMITTED
    return setup, contract, host, package_result.data


def _candidate(setup, contract, host, package, raw_output, *, request="submit"):
    envelope = CandidateEnvelope(
        contract_id=contract.id,
        worker_id=host.worker_id,
        raw_output=raw_output,
        package_id=package["package_id"],
        claim_id=package["claim_id"],
        claim_epoch=package["claim_epoch"],
        idempotency_key=f"{request}:{package['claim_id']}",
    )
    return compile_worker_envelope(
        envelope,
        domain_id=setup.genesis.id,
        actor_key=host.actor_key,
        signer=host.signer,
        contract=contract,
    )


def test_submit_candidate_commits_claim_bound_output_with_exact_ids(temp_sqlite_store):
    setup, contract, host, package = _setup_claim(temp_sqlite_store)
    candidate = _candidate(
        setup, contract, host, package, '/exec {"outputs":{"submit-result":"ok"}}'
    )

    result = submit_candidate(temp_sqlite_store, candidate, genesis=setup.genesis)

    assert result.outcome is Outcome.COMMITTED
    assert result.revision is None
    assert result.data == {
        "replayed": False,
        "duplicate": False,
        "candidate_accepted": True,
        "facts_retained": True,
    }
    assert result.identifiers["candidate_id"] == candidate.id
    assert result.identifiers["receipt_id"]
    assert result.identifiers["head_id"]
    assert result.identifiers["claim_id"] == package["claim_id"]
    assert result.identifiers["asset_ids"]
    assert result.identifiers["contract_ids"] == [contract.id]
    assert (
        temp_sqlite_store.get_asset(result.identifiers["asset_ids"][0]).content == "ok"
    )

    replay = submit_candidate(temp_sqlite_store, candidate, genesis=setup.genesis)
    assert replay.outcome is Outcome.COMMITTED
    assert replay.data["duplicate"] is True
    assert replay.identifiers == result.identifiers


def test_submit_candidate_fail_is_business_failure_and_replay_is_exact(
    temp_sqlite_store,
):
    setup, parent, host, package = _setup_claim(temp_sqlite_store, "fail-submit")
    candidate = _candidate(
        setup,
        parent,
        host,
        package,
        '/fail {"reason":"sealed worker detail"}',
        request="business-fail",
    )
    result = submit_candidate(temp_sqlite_store, candidate, genesis=setup.genesis)

    assert result.outcome is Outcome.BUSINESS_FAILURE
    assert result.error_code == "business_fail"
    assert result.data["candidate_accepted"] is True
    assert result.data["facts_retained"] is True
    assert result.data["business_method"] == "fail"
    assert result.identifiers["receipt_id"]
    assert result.identifiers["head_id"]
    assert result.identifiers["claim_id"] == package["claim_id"]
    assert len(result.identifiers["contract_ids"]) == 1
    failure_method_id = result.identifiers["contract_ids"][0]
    failure_method = temp_sqlite_store.get_contract(failure_method_id)
    assert failure_method.parent_id == parent.id
    assert temp_sqlite_store.get_contract(parent.id) is not None
    assert not temp_sqlite_store.scan_runtime_records(
        record_type="worker.invocation_failed"
    )
    assert not temp_sqlite_store.scan_runtime_records(record_type="claim.released")
    assert not any(
        record.payload.get("contract_id") == parent.id
        for record in temp_sqlite_store.scan_runtime_records(
            record_type="lifecycle.terminal"
        )
    )
    assert "sealed worker detail" not in str(result.as_dict())

    replay = submit_candidate(temp_sqlite_store, candidate, genesis=setup.genesis)
    assert replay.outcome is Outcome.BUSINESS_FAILURE
    assert replay.data["duplicate"] is True
    assert replay.identifiers == result.identifiers


def test_submit_candidate_closed_claim_exact_replay_does_not_write_again(
    temp_sqlite_store,
):
    setup, contract, host, package = _setup_claim(temp_sqlite_store, "closed-replay")
    candidate = _candidate(
        setup, contract, host, package, '/exec {"outputs":{"closed-replay-result":"x"}}'
    )
    first = submit_candidate(temp_sqlite_store, candidate, genesis=setup.genesis)
    revision = temp_sqlite_store.get_runtime_revision()

    replay = submit_candidate(temp_sqlite_store, candidate, genesis=setup.genesis)

    assert first.outcome is Outcome.COMMITTED
    assert replay.outcome is Outcome.COMMITTED
    assert replay.data["duplicate"] is True
    assert replay.identifiers == first.identifiers
    assert temp_sqlite_store.get_runtime_revision() == revision


@pytest.mark.parametrize("binding", [None, "not-a-binding"])
def test_submit_candidate_requires_explicit_well_formed_binding_without_writes(
    temp_sqlite_store, binding
):
    setup, contract, host, package = _setup_claim(temp_sqlite_store, "binding-required")
    candidate = _candidate(
        setup,
        contract,
        host,
        package,
        '/exec {"outputs":{"binding-required-result":"x"}}',
    )
    malformed = replace(candidate, claim_binding=binding)
    revision = temp_sqlite_store.get_runtime_revision()

    result = submit_candidate(temp_sqlite_store, malformed, genesis=setup.genesis)

    assert result.outcome is Outcome.BUSINESS_FAILURE
    assert result.error_code == "claim_binding_required"
    assert result.revision is None
    assert temp_sqlite_store.get_runtime_revision() == revision


def test_submit_candidate_bad_signature_is_audit_only_auth_rejection(
    temp_sqlite_store,
):
    setup, contract, host, package = _setup_claim(temp_sqlite_store, "bad-signature")
    candidate = _candidate(
        setup, contract, host, package, '/exec {"outputs":{"bad-signature-result":"x"}}'
    )
    result = submit_candidate(
        temp_sqlite_store, replace(candidate, signature="invalid-signature")
    )

    assert result.outcome is Outcome.AUTH_REJECTED
    assert result.identifiers["rejection_id"]
    assert "receipt_id" not in result.identifiers
    assert "asset_ids" not in result.identifiers
    assert any(
        claim["claim_id"] == package["claim_id"]
        for claim in temp_sqlite_store.get_active_claims()
    )
    assert not temp_sqlite_store.get_assets_by_name("bad-signature-result")


def test_submit_candidate_revoked_key_is_auth_rejected(temp_sqlite_store):
    signer = Ed25519Signer()
    authority_key = ActorKey(
        "test:submit-admin",
        "test-submit-admin-key",
        signer.kind,
        signer.signer_id,
        (
            "actor.authorize",
            "actor.revoke",
            "asset.publish",
            "asset.publish.protected",
            "asset.relate",
            "contract.publish",
            "contract.publish.protected",
            "worker.register",
        ),
    )
    genesis = create_genesis_manifest(
        "test-submit-revocation", (authority_key,), "policy:test-submit-revocation"
    )
    initialize_genesis(temp_sqlite_store, genesis)
    setup = candidate_runtime(
        temp_sqlite_store,
        genesis=genesis,
        actor_key=authority_key,
        signer=signer,
    )
    setup, contract, host, package = _setup_claim(
        temp_sqlite_store, "revoked-submit", setup=setup
    )
    candidate = _candidate(
        setup,
        contract,
        host,
        package,
        '/exec {"outputs":{"revoked-submit-result":"x"}}',
    )
    revoked = setup.publisher.publish(
        (
            actor_revocation_effect(
                host.actor_key.actor_id,
                host.actor_key.key_id,
                "test revocation",
            ),
        ),
        idempotency_key="revoke-submit-worker-key",
    )
    assert revoked.accepted

    result = submit_candidate(temp_sqlite_store, candidate, genesis=setup.genesis)

    assert result.outcome is Outcome.AUTH_REJECTED
    assert result.identifiers.get("rejection_id")
    assert not temp_sqlite_store.get_assets_by_name("revoked-submit-result")


def test_submit_candidate_authenticated_rejection_has_rejection_id_without_head(
    temp_sqlite_store,
):
    setup, contract, host, package = _setup_claim(temp_sqlite_store, "business-reject")
    candidate = create_candidate_proposal(
        domain_id=setup.genesis.id,
        actor_id=host.actor_key.actor_id,
        key_id=host.actor_key.key_id,
        effects=(
            contract_declaration_effect(
                Contract(id="", name="invalid", outputs=(), budget=1)
            ),
        ),
        signer=host.signer,
        idempotency_key="business-reject-invalid-effect",
        claim_binding=CandidateClaimBinding(
            contract.id,
            package["claim_id"],
            package["claim_epoch"],
            package["package_id"],
        ),
    )

    result = submit_candidate(temp_sqlite_store, candidate, genesis=setup.genesis)

    assert result.outcome is Outcome.BUSINESS_FAILURE
    assert result.identifiers["rejection_id"]
    assert result.identifiers.get("receipt_id")
    assert "head_id" not in result.identifiers


@pytest.mark.parametrize("binding_change", ["epoch", "package"])
def test_submit_candidate_claim_binding_conflict_is_business_rejection(
    temp_sqlite_store, binding_change
):
    setup, contract, host, package = _setup_claim(
        temp_sqlite_store, f"stale-{binding_change}"
    )
    valid_binding = CandidateClaimBinding(
        contract.id,
        package["claim_id"],
        package["claim_epoch"],
        package["package_id"],
    )
    if binding_change == "epoch":
        stale_binding = CandidateClaimBinding(
            contract.id,
            package["claim_id"],
            package["claim_epoch"] + 1,
            package["package_id"],
        )
    else:
        stale_binding = CandidateClaimBinding(
            contract.id,
            package["claim_id"],
            package["claim_epoch"],
            "pkg:wrong-submission-package",
        )
    ordinary = _candidate(
        setup,
        contract,
        host,
        package,
        f'/exec {{"outputs":{{"{contract.outputs[0]}":"must-not-land"}}}}',
    )
    assert ordinary.claim_binding == valid_binding
    stale = create_candidate_proposal(
        domain_id=setup.genesis.id,
        actor_id=host.actor_key.actor_id,
        key_id=host.actor_key.key_id,
        effects=ordinary.effects,
        signer=host.signer,
        idempotency_key=f"stale-{binding_change}:{package['claim_id']}",
        claim_binding=stale_binding,
        metadata=ordinary.metadata,
    )
    revision_before = temp_sqlite_store.get_runtime_revision()

    result = submit_candidate(temp_sqlite_store, stale, genesis=setup.genesis)

    assert result.outcome is Outcome.BUSINESS_FAILURE
    assert result.error_code == "candidate_rejected"
    assert result.identifiers["candidate_id"] == stale.id
    assert result.identifiers["rejection_id"]
    assert result.identifiers["receipt_id"]
    assert "head_id" not in result.identifiers
    assert "asset_ids" not in result.identifiers
    assert temp_sqlite_store.get_runtime_revision() > revision_before
    assert not temp_sqlite_store.get_assets_by_name(contract.outputs[0])
    assert not any(
        record.payload.get("claim_id") == package["claim_id"]
        for _revision, record in temp_sqlite_store.scan_runtime_records(
            record_type="claim.submitted"
        )
    )
    assert any(
        record.id == result.identifiers["rejection_id"]
        for _revision, record in temp_sqlite_store.scan_runtime_records(
            record_type="candidate.rejected"
        )
    )
    assert any(
        record.id == result.identifiers["receipt_id"]
        for _revision, record in temp_sqlite_store.scan_runtime_records(
            record_type="candidate.received"
        )
    )
    assert any(
        claim["claim_id"] == package["claim_id"]
        for claim in temp_sqlite_store.get_active_claims()
    )


def test_submit_candidate_worker_binding_conflict_is_auth_rejected(
    temp_sqlite_store, monkeypatch
):
    setup, contract, host, package = _setup_claim(temp_sqlite_store, "binding-conflict")
    candidate = _candidate(
        setup,
        contract,
        host,
        package,
        '/exec {"outputs":{"binding-conflict-result":"x"}}',
    )

    def conflict(*_args, **_kwargs):
        raise WorkerBindingConflict("private registration detail")

    monkeypatch.setattr(temp_sqlite_store, "_lock_worker_key_binding", conflict)
    result = submit_candidate(temp_sqlite_store, candidate, genesis=setup.genesis)

    assert result.outcome is Outcome.AUTH_REJECTED
    assert result.reason == "Worker registration or claim binding was rejected"
    assert "private registration detail" not in str(result.as_dict())


@pytest.mark.parametrize("error", [False, True])
def test_submit_candidate_relay_pending_preserves_accepted_ids_and_never_retries(
    temp_sqlite_store, error
):
    setup, parent, host, package = _setup_claim(temp_sqlite_store, "pending-fail")
    candidate = _candidate(
        setup,
        parent,
        host,
        package,
        '/fail {"reason":"private failure"}',
        request="pending-business-fail",
    )
    relay = PendingRelay(error=error)

    result = submit_candidate(
        temp_sqlite_store,
        candidate,
        genesis=setup.genesis,
        collaboration=relay,
    )

    assert result.outcome is Outcome.PENDING_RELAY
    assert result.data["candidate_accepted"] is True
    assert result.data["facts_retained"] is True
    assert result.data["business_method"] == "fail"
    assert result.identifiers["receipt_id"]
    assert result.identifiers["head_id"]
    assert result.identifiers["contract_ids"]
    assert relay.calls == 1
    assert "private relay diagnostic" not in str(result.as_dict())
    replay = submit_candidate(temp_sqlite_store, candidate, genesis=setup.genesis)
    assert replay.identifiers == result.identifiers
    assert replay.data["duplicate"] is True


def test_submit_candidate_unknown_storage_error_is_sanitized(
    temp_sqlite_store, monkeypatch
):
    setup, contract, host, package = _setup_claim(temp_sqlite_store, "unknown-submit")
    candidate = _candidate(
        setup,
        contract,
        host,
        package,
        '/exec {"outputs":{"unknown-submit-result":"x"}}',
    )

    def fail(*_args, **_kwargs):
        raise sqlite3.OperationalError("private database path /secret/store.sqlite")

    monkeypatch.setattr("aigineering.app.operations.CandidateCommitter.commit", fail)
    result = submit_candidate(temp_sqlite_store, candidate, genesis=setup.genesis)

    assert result.outcome is Outcome.UNKNOWN_ERROR
    assert result.identifiers == {"candidate_id": candidate.id}
    assert "private database path" not in str(result.as_dict())


def test_submit_candidate_does_not_infer_fail_from_metadata_or_labels(
    temp_sqlite_store,
):
    setup, contract, host, package = _setup_claim(temp_sqlite_store, "not-fail")
    candidate = _candidate(
        setup,
        contract,
        host,
        package,
        '/exec {"outputs":{"not-fail-result":"ok"}}',
    )

    result = submit_candidate(temp_sqlite_store, candidate, genesis=setup.genesis)

    assert result.outcome is Outcome.COMMITTED
    assert result.data.get("business_method") is None
    assert "raw_output" not in str(result.as_dict())
    assert "signature" not in str(result.as_dict())


def test_submit_candidate_does_not_trust_worker_fail_metadata(temp_sqlite_store):
    setup, contract, host, package = _setup_claim(temp_sqlite_store, "metadata-fail")
    ordinary = _candidate(
        setup,
        contract,
        host,
        package,
        '/exec {"outputs":{"metadata-fail-result":"ok"}}',
    )
    forged_metadata = dict(ordinary.metadata)
    forged_metadata["_aigineering_worker_raw_output"] = (
        '/fail {"reason":"do not classify from raw metadata"}'
    )
    forged = create_candidate_proposal(
        domain_id=ordinary.domain_id,
        actor_id=ordinary.actor_id,
        key_id=ordinary.key_id,
        effects=ordinary.effects,
        signer=host.signer,
        idempotency_key="forged-fail-metadata",
        claim_binding=ordinary.claim_binding,
        metadata=forged_metadata,
    )

    result = submit_candidate(temp_sqlite_store, forged, genesis=setup.genesis)

    assert result.outcome is Outcome.COMMITTED
    assert "business_method" not in result.data
