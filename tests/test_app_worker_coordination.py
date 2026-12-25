from dataclasses import replace
import json
import time

import pytest

from conftest import candidate_runtime, hosted_worker

from aigineering.agent.mock import MockWorker
from aigineering.adapters.redis_query import QueryProjectionUnavailable
from aigineering.app import Outcome, claim_package, renew_claim
from aigineering.core.disclosure import DisclosurePolicyError
from aigineering.core.domain import initialize_genesis
from aigineering.core.signing import Ed25519Signer
from aigineering.protocol.candidate import (
    ActorKey,
    create_candidate_proposal,
    create_genesis_manifest,
)
from aigineering.protocol.effect_builders import (
    actor_revocation_effect,
    worker_claim_effect,
    worker_claim_renewal_effect,
)
from aigineering.protocol.package import WorkerPackage
from aigineering.protocol.types import Asset, Contract
from aigineering.runtime import claim_next_package


def _contract(setup, name, *, inputs=(), capabilities=()):
    return setup.accept_contract(
        Contract(
            id="",
            name=name,
            inputs=inputs,
            outputs=(f"{name}-result",),
            budget=3,
            worker_capabilities=capabilities,
        )
    )


def _candidate_runtime_with_revocation(store):
    signer = Ed25519Signer()
    key = ActorKey(
        "test:coord-admin",
        "test-coord-admin-key",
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
        "test-worker-coordination", (key,), "policy:test-worker-coordination"
    )
    initialize_genesis(store, genesis)
    return candidate_runtime(store, genesis=genesis, actor_key=key, signer=signer)


def _host(store, setup, worker_id="coord-worker", *, capacity=1):
    host = hosted_worker(
        store,
        MockWorker(worker_id=worker_id),
        genesis=setup.genesis,
        authority_key=setup.actor_key,
        authority_signer=setup.signer,
    )
    registration = store.get_worker_registration(worker_id)
    assert registration is not None
    if registration.capacity != capacity:
        setup.register_worker(replace(registration, capacity=capacity, version="2"))
    return host


def _package_result(store, setup, host, contract, *, request="claim", lease=60):
    return claim_package(
        store,
        host.claim_candidate(
            request_id=request,
            contract_id=contract.id if contract is not None else None,
            lease_seconds=lease,
        ),
        claim_next=claim_next_package,
        genesis=setup.genesis,
    )


def test_claim_package_returns_redacted_worker_package_and_exact_ids(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    secret = setup.accept_asset(
        Asset(
            id="",
            name="sealed-input",
            content="claim package secret body",
            promptable=True,
            disclosure_view="sealed",
        )
    )
    contract = _contract(setup, "sealed-package", inputs=("sealed-input",))
    host = _host(temp_sqlite_store, setup)

    result = _package_result(temp_sqlite_store, setup, host, contract)

    assert result.outcome is Outcome.COMMITTED
    assert result.revision is None
    assert "revision" not in result.as_dict()
    package = result.data
    assert package["package_id"]
    assert package["claim_id"] == result.identifiers["claim_id"]
    assert package["claim_epoch"] == 1
    assert package["lease_until"]
    assert package["contract_id"] == contract.id
    assert package["tool_scope"] == []
    assert package["budget_remaining"] == 3
    assert [asset["id"] for asset in package["disclosed_assets"]] == [secret.id]
    assert package["disclosed_assets"][0]["content"] == "[redacted]"
    assert package["method_context_assets"] == []
    assert "claim package secret body" not in str(result.as_dict())
    assert result.identifiers["candidate_id"]
    assert result.identifiers["receipt_id"]
    assert result.identifiers["operation_record_id"]
    assert result.identifiers["contract_ids"] == [contract.id]


def test_claim_package_no_work_and_capacity_are_business_failures(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    host = _host(temp_sqlite_store, setup)

    no_work = _package_result(temp_sqlite_store, setup, host, None)
    assert no_work.outcome is Outcome.BUSINESS_FAILURE
    assert no_work.error_code == "no_eligible_contract"

    first_contract = _contract(setup, "capacity-first")
    first = _package_result(
        temp_sqlite_store, setup, host, first_contract, request="capacity-first-claim"
    )
    assert first.outcome is Outcome.COMMITTED
    second_contract = _contract(setup, "capacity-second")
    full = _package_result(
        temp_sqlite_store, setup, host, second_contract, request="capacity-full-claim"
    )

    assert full.outcome is Outcome.BUSINESS_FAILURE
    assert full.error_code == "no_eligible_contract"


def test_claim_package_rejects_disabled_registration_wrong_domain_and_bad_signature(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    contract = _contract(setup, "auth-claim")
    host = _host(temp_sqlite_store, setup)
    valid = host.claim_candidate(request_id="valid-claim", contract_id=contract.id)

    disabled_registration = temp_sqlite_store.get_worker_registration(host.worker_id)
    assert disabled_registration is not None
    setup.register_worker(replace(disabled_registration, enabled=False, version="3"))
    disabled = claim_package(temp_sqlite_store, valid, claim_next=claim_next_package)
    invalid_signature = claim_package(
        temp_sqlite_store,
        replace(valid, signature="not-a-valid-signature"),
        claim_next=claim_next_package,
    )

    other_domain = create_candidate_proposal(
        domain_id="wrong-domain",
        actor_id=host.actor_key.actor_id,
        key_id=host.actor_key.key_id,
        effects=(
            worker_claim_effect(
                host.worker_id, contract_id=contract.id, lease_seconds=60
            ),
        ),
        signer=host.signer,
        idempotency_key="wrong-domain-claim",
    )
    wrong_domain = claim_package(
        temp_sqlite_store, other_domain, claim_next=claim_next_package
    )

    assert disabled.outcome is Outcome.AUTH_REJECTED
    assert invalid_signature.outcome is Outcome.AUTH_REJECTED
    assert wrong_domain.outcome is Outcome.AUTH_REJECTED
    assert disabled.as_dict() == invalid_signature.as_dict()
    assert wrong_domain.outcome is Outcome.AUTH_REJECTED


def test_claim_package_rejects_incompatible_worker_capability_as_no_work(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    contract = _contract(setup, "capability-claim", capabilities=("gpu",))
    host = _host(temp_sqlite_store, setup)

    result = _package_result(temp_sqlite_store, setup, host, contract)

    assert result.outcome is Outcome.BUSINESS_FAILURE
    assert result.error_code == "no_eligible_contract"


def test_claim_key_rotation_and_renewal_key_revocation_are_auth_rejected(
    temp_sqlite_store,
):
    setup = _candidate_runtime_with_revocation(temp_sqlite_store)
    contract = _contract(setup, "rotated-claim")
    host = _host(temp_sqlite_store, setup)
    old_claim = host.claim_candidate(
        request_id="old-key-claim", contract_id=contract.id
    )

    rotated_signer = Ed25519Signer()
    rotated_key = ActorKey(
        host.actor_key.actor_id,
        f"{host.actor_key.key_id}:rotated",
        rotated_signer.kind,
        rotated_signer.signer_id,
        ("worker.submit",),
    )
    setup.authorize_actor(rotated_key)
    registration = temp_sqlite_store.get_worker_registration(host.worker_id)
    assert registration is not None
    setup.register_worker(replace(registration, key_id=rotated_key.key_id, version="2"))
    rotated = claim_package(temp_sqlite_store, old_claim, claim_next=claim_next_package)
    assert rotated.outcome is Outcome.AUTH_REJECTED

    renewal_contract = _contract(setup, "revoked-renewal")
    renewed_host = _host(temp_sqlite_store, setup, worker_id="revoke-worker")
    claimed = _package_result(temp_sqlite_store, setup, renewed_host, renewal_contract)
    package = WorkerPackage.from_json(json.dumps(claimed.data))
    renewal = renewed_host.renewal_candidate(package, request_id="revoked-key-renewal")
    revoked = setup.publisher.publish(
        (
            actor_revocation_effect(
                renewed_host.actor_key.actor_id,
                renewed_host.actor_key.key_id,
                "test revocation",
            ),
        ),
        idempotency_key="revoke-renewal-worker-key",
    )
    assert revoked.accepted

    rejected = renew_claim(temp_sqlite_store, renewal)

    assert rejected.outcome is Outcome.AUTH_REJECTED


def test_claim_package_pending_relay_retains_exact_ids_without_reclaim(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    contract = _contract(setup, "pending-claim")
    host = _host(temp_sqlite_store, setup)

    class PendingRelay:
        calls = 0

        def sync(self):
            self.calls += 1
            return False

    relay = PendingRelay()
    candidate = host.claim_candidate(
        request_id="pending-claim-candidate", contract_id=contract.id
    )
    result = claim_package(
        temp_sqlite_store,
        candidate,
        claim_next=claim_next_package,
        collaboration=relay,
        genesis=setup.genesis,
    )

    assert result.outcome is Outcome.PENDING_RELAY
    assert result.relay_pending
    assert result.reason == "relay_not_current"
    assert result.identifiers["candidate_id"] == candidate.id
    assert result.identifiers["receipt_id"]
    assert result.identifiers["operation_record_id"]
    assert result.identifiers["claim_id"]
    assert result.identifiers["contract_ids"] == [contract.id]
    assert relay.calls == 1
    assert len(temp_sqlite_store.scan_runtime_records(record_type="claim.granted")) == 1
    assert (
        len(
            temp_sqlite_store.scan_runtime_records(record_type="worker.claim.requested")
        )
        == 1
    )


def test_claim_and_renew_exact_candidate_replay_does_not_duplicate_actions(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    contract = _contract(setup, "command-replay")
    host = _host(temp_sqlite_store, setup, capacity=2)
    claim_candidate = host.claim_candidate(
        request_id="exact-claim-replay", contract_id=contract.id
    )
    first_claim = claim_package(
        temp_sqlite_store, claim_candidate, claim_next=claim_next_package
    )
    replay_claim = claim_package(
        temp_sqlite_store, claim_candidate, claim_next=claim_next_package
    )

    assert first_claim.outcome is Outcome.COMMITTED
    assert replay_claim.outcome is Outcome.BUSINESS_FAILURE
    assert replay_claim.error_code == "no_eligible_contract"
    assert (
        len(
            temp_sqlite_store.scan_runtime_records(record_type="worker.claim.requested")
        )
        == 1
    )

    package = WorkerPackage.from_json(json.dumps(first_claim.data))
    renewal_candidate = host.renewal_candidate(package, request_id="exact-renew-replay")
    first_renewal = renew_claim(temp_sqlite_store, renewal_candidate)
    before = temp_sqlite_store.get_claim(contract.id)
    replay_renewal = renew_claim(temp_sqlite_store, renewal_candidate)
    after = temp_sqlite_store.get_claim(contract.id)

    assert first_renewal.outcome is Outcome.COMMITTED
    assert replay_renewal.outcome is Outcome.BUSINESS_FAILURE
    assert replay_renewal.error_code == "claim_renewal_rejected"
    assert before == after
    assert (
        len(
            temp_sqlite_store.scan_runtime_records(
                record_type="worker.claim.renew.requested"
            )
        )
        == 1
    )


def test_claim_and_renew_sync_exception_is_pending_with_exact_ids(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    contract = _contract(setup, "sync-exception")
    host = _host(temp_sqlite_store, setup)

    class BrokenRelay:
        calls = 0

        def sync(self):
            self.calls += 1
            raise QueryProjectionUnavailable("private relay detail")

    claim_relay = BrokenRelay()
    claim_candidate = host.claim_candidate(
        request_id="sync-exception-claim", contract_id=contract.id
    )
    claimed = claim_package(
        temp_sqlite_store,
        claim_candidate,
        claim_next=claim_next_package,
        collaboration=claim_relay,
        genesis=setup.genesis,
    )
    assert claimed.outcome is Outcome.PENDING_RELAY
    assert claimed.reason == "relay_unavailable"
    assert claimed.identifiers["candidate_id"] == claim_candidate.id
    assert claimed.identifiers["receipt_id"]
    assert claimed.identifiers["operation_record_id"]
    assert claimed.identifiers["claim_id"]
    assert claimed.identifiers["contract_ids"] == [contract.id]
    assert claim_relay.calls == 1

    package = WorkerPackage.from_json(json.dumps(claimed.data))
    renewal_candidate = host.renewal_candidate(
        package, request_id="sync-exception-renewal"
    )
    renewal_relay = BrokenRelay()
    renewed = renew_claim(
        temp_sqlite_store,
        renewal_candidate,
        collaboration=renewal_relay,
        genesis=setup.genesis,
    )
    assert renewed.outcome is Outcome.PENDING_RELAY
    assert renewed.reason == "relay_unavailable"
    assert renewed.identifiers["candidate_id"] == renewal_candidate.id
    assert renewed.identifiers["receipt_id"]
    assert renewed.identifiers["operation_record_id"]
    assert renewed.identifiers["claim_id"] == package.claim_id
    assert renewed.identifiers["contract_ids"] == [contract.id]
    assert renewal_relay.calls == 1
    assert "private relay detail" not in str(claimed.as_dict())
    assert "private relay detail" not in str(renewed.as_dict())
    assert (
        len(
            temp_sqlite_store.scan_runtime_records(record_type="worker.claim.requested")
        )
        == 1
    )
    assert (
        len(
            temp_sqlite_store.scan_runtime_records(
                record_type="worker.claim.renew.requested"
            )
        )
        == 1
    )


def test_renew_claim_returns_fenced_result_and_pending_keeps_exact_ids(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    contract = _contract(setup, "renew-success")
    host = _host(temp_sqlite_store, setup)
    claimed = _package_result(temp_sqlite_store, setup, host, contract)
    package = WorkerPackage.from_json(json.dumps(claimed.data))
    renewal = host.renewal_candidate(
        package, request_id="renew-success-command", lease_seconds=120
    )

    result = renew_claim(temp_sqlite_store, renewal, claim_id=package.claim_id)

    assert result.outcome is Outcome.COMMITTED
    assert result.revision is None
    assert result.data["claim_id"] == package.claim_id
    assert result.data["claim_epoch"] == package.claim_epoch
    assert result.data["lease_until"]
    assert result.data["contract_id"] == contract.id
    assert result.identifiers["candidate_id"] == renewal.id
    assert result.identifiers["receipt_id"]
    assert result.identifiers["operation_record_id"]
    assert result.identifiers["claim_id"] == package.claim_id
    assert result.identifiers["contract_ids"] == [contract.id]
    assert "revision" not in result.as_dict()

    class PendingRelay:
        calls = 0

        def sync(self):
            self.calls += 1
            return False

    pending_relay = PendingRelay()
    pending_candidate = host.renewal_candidate(
        package, request_id="renew-pending-command", lease_seconds=90
    )
    pending = renew_claim(
        temp_sqlite_store,
        pending_candidate,
        collaboration=pending_relay,
        genesis=setup.genesis,
    )
    assert pending.outcome is Outcome.PENDING_RELAY
    assert pending.relay_pending
    assert pending.reason == "relay_not_current"
    assert pending.identifiers["candidate_id"] == pending_candidate.id
    assert pending.identifiers["receipt_id"]
    assert pending.identifiers["operation_record_id"]
    assert pending.identifiers["claim_id"] == package.claim_id
    assert pending.identifiers["contract_ids"] == [contract.id]
    assert pending_relay.calls == 1
    renewal_records = temp_sqlite_store.scan_runtime_records(
        record_type="worker.claim.renew.requested"
    )
    assert len(renewal_records) == 2


def test_renew_claim_mismatch_epoch_and_expiry_are_business_failures(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    contract = _contract(setup, "renew-rejections")
    host = _host(temp_sqlite_store, setup, capacity=2)
    claimed = _package_result(temp_sqlite_store, setup, host, contract)
    package = WorkerPackage.from_json(json.dumps(claimed.data))

    mismatch = renew_claim(
        temp_sqlite_store,
        host.renewal_candidate(package, request_id="renew-path-mismatch"),
        claim_id="another-claim",
    )
    wrong_epoch_package = replace(package, claim_epoch=package.claim_epoch + 1)
    wrong_epoch = renew_claim(
        temp_sqlite_store,
        host.renewal_candidate(wrong_epoch_package, request_id="renew-wrong-epoch"),
    )

    assert mismatch.outcome is Outcome.BUSINESS_FAILURE
    assert mismatch.error_code == "claim_id_mismatch"
    assert wrong_epoch.outcome is Outcome.BUSINESS_FAILURE
    assert wrong_epoch.error_code == "claim_renewal_rejected"

    short_contract = _contract(setup, "renew-expired")
    short_claim = _package_result(
        temp_sqlite_store, setup, host, short_contract, request="short-claim", lease=1
    )
    short_package = WorkerPackage.from_json(json.dumps(short_claim.data))
    time.sleep(1.1)
    expired = renew_claim(
        temp_sqlite_store,
        host.renewal_candidate(
            short_package, request_id="expired-renewal", lease_seconds=30
        ),
    )
    assert expired.outcome is Outcome.BUSINESS_FAILURE
    assert expired.error_code == "claim_renewal_rejected"


def test_renew_claim_auth_and_unknown_result_categories(temp_sqlite_store, monkeypatch):
    setup = candidate_runtime(temp_sqlite_store)
    contract = _contract(setup, "renew-auth")
    host = _host(temp_sqlite_store, setup)
    claimed = _package_result(temp_sqlite_store, setup, host, contract)
    package = WorkerPackage.from_json(json.dumps(claimed.data))
    valid = host.renewal_candidate(package, request_id="renew-auth-command")
    invalid = replace(valid, signature="bad-renewal-signature")

    auth_result = renew_claim(temp_sqlite_store, invalid)
    assert auth_result.outcome is Outcome.AUTH_REJECTED

    registration = temp_sqlite_store.get_worker_registration(host.worker_id)
    assert registration is not None
    setup.register_worker(replace(registration, enabled=False, version="2"))
    disabled = renew_claim(temp_sqlite_store, valid)
    assert disabled.outcome is Outcome.AUTH_REJECTED
    setup.register_worker(replace(registration, enabled=True, version="3"))

    original = temp_sqlite_store.renew_claim

    def unavailable(*_args, **_kwargs):
        raise RuntimeError("private renewal storage detail")

    monkeypatch.setattr(temp_sqlite_store, "renew_claim", unavailable)
    unknown = renew_claim(temp_sqlite_store, valid)
    monkeypatch.setattr(temp_sqlite_store, "renew_claim", original)

    assert unknown.outcome is Outcome.UNKNOWN_ERROR
    assert unknown.identifiers == {"candidate_id": valid.id}
    assert "private renewal storage detail" not in str(unknown.as_dict())


def test_claim_package_unknown_result_category(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    contract = _contract(setup, "claim-unknown")
    host = _host(temp_sqlite_store, setup)
    candidate = host.claim_candidate(
        request_id="unknown-claim-command", contract_id=contract.id
    )

    def unavailable(*_args, **_kwargs):
        raise RuntimeError("private claim storage detail")

    result = claim_package(temp_sqlite_store, candidate, claim_next=unavailable)

    assert result.outcome is Outcome.UNKNOWN_ERROR
    assert result.identifiers == {"candidate_id": candidate.id}
    assert "private claim storage detail" not in str(result.as_dict())


def test_claim_package_requires_trusted_composition_before_store_io(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    host = _host(temp_sqlite_store, setup)
    candidate = host.claim_candidate(request_id="missing-composition")

    class NoStoreIO:
        def __getattr__(self, name):
            raise AssertionError(f"store I/O attempted: {name}")

    with pytest.raises(ValueError, match="trusted claim_next composition"):
        claim_package(NoStoreIO(), candidate)


def test_claim_disclosure_policy_error_is_not_reported_as_no_work(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    contract = _contract(setup, "disclosure-policy-error")
    host = _host(temp_sqlite_store, setup)
    candidate = host.claim_candidate(
        request_id="disclosure-policy-error-command", contract_id=contract.id
    )

    def policy_rejected(*_args, **_kwargs):
        raise DisclosurePolicyError(contract.id, ["private policy diagnostic"])

    result = claim_package(temp_sqlite_store, candidate, claim_next=policy_rejected)

    assert result.outcome is Outcome.BUSINESS_FAILURE
    assert result.error_code == "disclosure_policy_rejected"
    assert result.error_code != "no_eligible_contract"
    assert "private policy diagnostic" not in str(result.as_dict())


@pytest.mark.parametrize(
    ("operation", "effect_type"),
    [
        (claim_package, "worker.claim.renew"),
        (renew_claim, "worker.claim"),
    ],
)
def test_worker_coordination_operations_reject_other_effect_types(
    temp_sqlite_store, operation, effect_type
):
    setup = candidate_runtime(temp_sqlite_store)
    host = _host(temp_sqlite_store, setup)
    if effect_type == "worker.claim.renew":
        effect = worker_claim_renewal_effect(
            host.worker_id, "claim-id", 1, lease_seconds=60
        )
    else:
        effect = worker_claim_effect(
            host.worker_id, contract_id="task", lease_seconds=60
        )
    candidate = host.coordination_candidate(
        effect, idempotency_key=f"wrong-effect-{effect.effect_type}"
    )

    result = (
        operation(temp_sqlite_store, candidate, claim_next=claim_next_package)
        if operation is claim_package
        else operation(temp_sqlite_store, candidate)
    )

    assert result.outcome is Outcome.BUSINESS_FAILURE
    assert result.error_code == "invalid_effects"
