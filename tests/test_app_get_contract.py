from dataclasses import replace
from time import sleep

from conftest import candidate_runtime, hosted_worker

from aigineering.agent.mock import MockWorker
from aigineering.app import (
    AppResult,
    OperatorPrincipal,
    Outcome,
    WorkerPrincipal,
    cancel_task,
    get_contract,
)
from aigineering.core.candidate_publisher import CandidatePublisher
from aigineering.core.signing import Ed25519Signer
from aigineering.protocol.candidate import ActorKey
from aigineering.protocol.effect_builders import (
    actor_revocation_effect,
    worker_registration_effect,
)
from aigineering.protocol.types import Contract
from aigineering.runtime import claim_next_package


def test_get_contract_operator_reads_exact_contract_and_revision(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    contract = setup.accept_contract(
        Contract(id="", name="operator exact", outputs=("result",), budget=2)
    )

    result = get_contract(
        temp_sqlite_store, contract.id, OperatorPrincipal(setup.genesis.id)
    )

    assert result.outcome is Outcome.COMMITTED
    assert result.data["contract"]["id"] == contract.id
    assert result.data["contract"]["name"] == contract.name
    assert result.revision == temp_sqlite_store.get_runtime_revision()


def test_get_contract_operator_missing_contract_is_business_failure(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)

    result = get_contract(
        temp_sqlite_store,
        "contract:missing",
        OperatorPrincipal(setup.genesis.id),
    )

    assert result.outcome is Outcome.BUSINESS_FAILURE
    assert result.error_code == "contract_not_found"
    assert result.revision is None
    assert result.data is None


def test_get_contract_worker_requires_current_exact_claim_and_hides_revision(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    contract = setup.accept_contract(
        Contract(id="", name="worker exact", outputs=("result",), budget=2)
    )
    worker = MockWorker(worker_id="contract-reader")
    host = hosted_worker(
        temp_sqlite_store,
        worker,
        genesis=setup.genesis,
        authority_key=setup.actor_key,
        authority_signer=setup.signer,
    )
    claimed = claim_next_package(
        temp_sqlite_store,
        worker_id=worker.worker_id,
        contract_id=contract.id,
        claim_candidate=host.claim_candidate(
            request_id="claim-reader", contract_id=contract.id
        ),
    )
    assert claimed is not None
    package = claimed.package
    principal = WorkerPrincipal(
        domain_id=setup.genesis.id,
        worker_id=worker.worker_id,
        actor_id=host.actor_key.actor_id,
        key_id=host.actor_key.key_id,
        contract_id=contract.id,
        claim_id=package.claim_id,
        epoch=package.claim_epoch,
    )

    result = get_contract(temp_sqlite_store, contract.id, principal)

    assert result.outcome is Outcome.COMMITTED
    assert result.data["contract"]["id"] == contract.id
    assert result.revision is None
    assert "revision" not in result.as_dict()

    stale = get_contract(
        temp_sqlite_store,
        contract.id,
        replace(principal, epoch=principal.epoch + 1),
    )
    assert stale.outcome is Outcome.AUTH_REJECTED
    assert stale.revision is None
    assert stale.data is None
    assert stale.reason == "Resource is not available to this principal"

    outside_scope = get_contract(temp_sqlite_store, "contract:other", principal)
    assert outside_scope.outcome is Outcome.AUTH_REJECTED
    assert outside_scope.revision is None
    assert outside_scope.data is None

    wrong_domain = get_contract(
        temp_sqlite_store,
        contract.id,
        replace(principal, domain_id="wrong-domain"),
    )
    missing_contract = get_contract(temp_sqlite_store, "contract:missing", principal)
    assert wrong_domain.outcome is Outcome.AUTH_REJECTED
    assert missing_contract.outcome is Outcome.AUTH_REJECTED
    assert wrong_domain.revision is missing_contract.revision is None
    assert wrong_domain.data is missing_contract.data is None
    assert wrong_domain.reason == missing_contract.reason


def test_get_contract_worker_requires_enabled_current_registration(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    contract = setup.accept_contract(
        Contract(id="", name="disabled worker", outputs=("result",), budget=2)
    )
    worker = MockWorker(worker_id="disabled-reader")
    host = hosted_worker(
        temp_sqlite_store,
        worker,
        genesis=setup.genesis,
        authority_key=setup.actor_key,
        authority_signer=setup.signer,
    )
    claimed = claim_next_package(
        temp_sqlite_store,
        worker_id=worker.worker_id,
        contract_id=contract.id,
        claim_candidate=host.claim_candidate(
            request_id="claim-disabled-reader", contract_id=contract.id
        ),
    )
    assert claimed is not None
    package = claimed.package
    principal = WorkerPrincipal(
        domain_id=setup.genesis.id,
        worker_id=worker.worker_id,
        actor_id=host.actor_key.actor_id,
        key_id=host.actor_key.key_id,
        contract_id=contract.id,
        claim_id=package.claim_id,
        epoch=package.claim_epoch,
    )
    registration = temp_sqlite_store.get_worker_registration(worker.worker_id)
    disabled = replace(registration, enabled=False, version="2")
    decision = setup.publisher.publish(
        (worker_registration_effect(disabled),),
        idempotency_key="disable-reader",
    )
    assert decision.accepted

    result = get_contract(temp_sqlite_store, contract.id, principal)

    assert result.outcome is Outcome.AUTH_REJECTED
    assert result.revision is None
    assert result.data is None


def test_get_contract_worker_rejects_rotated_registration_key(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    contract = setup.accept_contract(
        Contract(id="", name="rotated worker", outputs=("result",), budget=2)
    )
    worker = MockWorker(worker_id="rotated-reader")
    host = hosted_worker(
        temp_sqlite_store,
        worker,
        genesis=setup.genesis,
        authority_key=setup.actor_key,
        authority_signer=setup.signer,
    )
    claimed = claim_next_package(
        temp_sqlite_store,
        worker_id=worker.worker_id,
        contract_id=contract.id,
        claim_candidate=host.claim_candidate(
            request_id="claim-rotated-reader", contract_id=contract.id
        ),
    )
    assert claimed is not None
    package = claimed.package
    principal = WorkerPrincipal(
        domain_id=setup.genesis.id,
        worker_id=worker.worker_id,
        actor_id=host.actor_key.actor_id,
        key_id=host.actor_key.key_id,
        contract_id=contract.id,
        claim_id=package.claim_id,
        epoch=package.claim_epoch,
    )
    current_registration = temp_sqlite_store.get_worker_registration(worker.worker_id)
    rotated_signer = Ed25519Signer()
    rotated_key = ActorKey(
        host.actor_key.actor_id,
        "key:rotated",
        rotated_signer.kind,
        rotated_signer.signer_id,
        ("worker.claim",),
    )
    setup.authorize_actor(rotated_key)
    decision = setup.publisher.publish(
        (
            worker_registration_effect(
                replace(
                    current_registration,
                    key_id=rotated_key.key_id,
                    version="2",
                )
            ),
        ),
        idempotency_key="rotate-reader-key",
    )
    assert decision.accepted

    result = get_contract(temp_sqlite_store, contract.id, principal)

    assert result.outcome is Outcome.AUTH_REJECTED
    assert result.data is None
    assert result.revision is None


def test_get_contract_worker_rejects_revoked_current_key(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    contract = setup.accept_contract(
        Contract(id="", name="revoked worker", outputs=("result",), budget=2)
    )
    worker = MockWorker(worker_id="revoked-reader")
    host = hosted_worker(
        temp_sqlite_store,
        worker,
        genesis=setup.genesis,
        authority_key=setup.actor_key,
        authority_signer=setup.signer,
    )
    claimed = claim_next_package(
        temp_sqlite_store,
        worker_id=worker.worker_id,
        contract_id=contract.id,
        claim_candidate=host.claim_candidate(
            request_id="claim-revoked-reader", contract_id=contract.id
        ),
    )
    assert claimed is not None
    package = claimed.package
    principal = WorkerPrincipal(
        domain_id=setup.genesis.id,
        worker_id=worker.worker_id,
        actor_id=host.actor_key.actor_id,
        key_id=host.actor_key.key_id,
        contract_id=contract.id,
        claim_id=package.claim_id,
        epoch=package.claim_epoch,
    )
    revoker_signer = Ed25519Signer()
    revoker_key = ActorKey(
        "test:read-revoker",
        "key:read-revoker",
        revoker_signer.kind,
        revoker_signer.signer_id,
        ("actor.revoke",),
    )
    setup.authorize_actor(revoker_key)
    revoker = CandidatePublisher(
        temp_sqlite_store,
        temp_sqlite_store,
        setup.genesis,
        revoker_key,
        revoker_signer,
    )
    revoke = revoker.publish(
        (
            actor_revocation_effect(
                host.actor_key.actor_id, host.actor_key.key_id, "test revocation"
            ),
        ),
        idempotency_key="revoke-reader-key",
    )
    assert revoke.accepted

    result = get_contract(temp_sqlite_store, contract.id, principal)

    assert result.outcome is Outcome.AUTH_REJECTED
    assert result.data is None
    assert result.revision is None


def test_get_contract_worker_rejects_expired_lease(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    contract = setup.accept_contract(
        Contract(id="", name="expired worker", outputs=("result",), budget=2)
    )
    worker = MockWorker(worker_id="expired-reader")
    host = hosted_worker(
        temp_sqlite_store,
        worker,
        genesis=setup.genesis,
        authority_key=setup.actor_key,
        authority_signer=setup.signer,
    )
    claimed = claim_next_package(
        temp_sqlite_store,
        worker_id=worker.worker_id,
        contract_id=contract.id,
        lease_seconds=1,
        claim_candidate=host.claim_candidate(
            request_id="claim-expired-reader",
            contract_id=contract.id,
            lease_seconds=1,
        ),
    )
    assert claimed is not None
    package = claimed.package
    principal = WorkerPrincipal(
        domain_id=setup.genesis.id,
        worker_id=worker.worker_id,
        actor_id=host.actor_key.actor_id,
        key_id=host.actor_key.key_id,
        contract_id=contract.id,
        claim_id=package.claim_id,
        epoch=package.claim_epoch,
    )
    sleep(1.05)

    result = get_contract(temp_sqlite_store, contract.id, principal)

    assert result.outcome is Outcome.AUTH_REJECTED
    assert result.data is None
    assert result.revision is None


def test_get_contract_worker_rejects_non_active_claim(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    contract = setup.accept_contract(
        Contract(id="", name="released worker", outputs=("result",), budget=2)
    )
    worker = MockWorker(worker_id="released-reader")
    host = hosted_worker(
        temp_sqlite_store,
        worker,
        genesis=setup.genesis,
        authority_key=setup.actor_key,
        authority_signer=setup.signer,
    )
    claimed = claim_next_package(
        temp_sqlite_store,
        worker_id=worker.worker_id,
        contract_id=contract.id,
        claim_candidate=host.claim_candidate(
            request_id="claim-released-reader", contract_id=contract.id
        ),
    )
    assert claimed is not None
    package = claimed.package
    principal = WorkerPrincipal(
        domain_id=setup.genesis.id,
        worker_id=worker.worker_id,
        actor_id=host.actor_key.actor_id,
        key_id=host.actor_key.key_id,
        contract_id=contract.id,
        claim_id=package.claim_id,
        epoch=package.claim_epoch,
    )
    cancel_signer = Ed25519Signer()
    cancel_key = ActorKey(
        "test:read-canceller",
        "key:read-canceller",
        cancel_signer.kind,
        cancel_signer.signer_id,
        ("contract.cancel",),
    )
    setup.authorize_actor(cancel_key)
    publisher = CandidatePublisher(
        temp_sqlite_store,
        temp_sqlite_store,
        setup.genesis,
        cancel_key,
        cancel_signer,
    )
    assert cancel_task(publisher, contract.id, "release claim").outcome is (
        Outcome.COMMITTED
    )

    result = get_contract(temp_sqlite_store, contract.id, principal)

    assert result.outcome is Outcome.AUTH_REJECTED
    assert result.data is None
    assert result.revision is None


def test_get_contract_rejects_wrong_operator_domain_without_contract_data(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    contract = setup.accept_contract(
        Contract(id="", name="other domain", outputs=("result",), budget=2)
    )

    result = get_contract(
        temp_sqlite_store, contract.id, OperatorPrincipal("wrong-domain")
    )

    assert isinstance(result, AppResult)
    assert result.outcome is Outcome.AUTH_REJECTED
    assert result.data is None
    assert result.revision is None
