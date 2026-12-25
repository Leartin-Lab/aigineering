import pytest

from conftest import candidate_runtime

from aigineering.app import Outcome, cancel_task
from aigineering.core.candidate_publisher import CandidatePublisher
from aigineering.core.signing import Ed25519Signer
from aigineering.protocol.candidate import ActorKey
from aigineering.protocol.effect_builders import actor_revocation_effect
from aigineering.protocol.types import Contract


def _publisher(store, setup, *, actor_id="test:cancel-operator", capabilities=None):
    signer = Ed25519Signer()
    actor_key = ActorKey(
        actor_id,
        f"{actor_id}-key",
        signer.kind,
        signer.signer_id,
        capabilities or ("contract.cancel",),
    )
    setup.authorize_actor(actor_key)
    return CandidatePublisher(store, store, setup.genesis, actor_key, signer), actor_key


def test_cancel_task_publishes_signed_candidate_and_exact_replay(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    contract = setup.accept_contract(
        Contract(id="", name="cancel me", outputs=("result",), budget=2)
    )
    publisher, _cancel_key = _publisher(temp_sqlite_store, setup)

    result = cancel_task(publisher, contract.id, "operator request")

    assert result.outcome is Outcome.COMMITTED
    assert result.data == {"replayed": False}
    assert result.revision is None
    assert result.identifiers["candidate_id"]
    assert result.identifiers["receipt_id"]
    assert result.identifiers["head_id"]
    assert result.identifiers["contract_ids"] == [contract.id]
    receipt = temp_sqlite_store.get_runtime_record(result.identifiers["receipt_id"])
    assert receipt.record_type == "candidate.received"
    assert receipt.payload["candidate_id"] == result.identifiers["candidate_id"]
    terminal = temp_sqlite_store.scan_runtime_records(record_type="lifecycle.terminal")[
        -1
    ][1]
    assert terminal.payload["contract_id"] == contract.id
    assert terminal.payload["terminal"] == "cancelled"

    replay = cancel_task(publisher, contract.id, "operator request")
    assert replay.outcome is Outcome.COMMITTED
    assert replay.data == {"replayed": True}
    assert replay.identifiers == result.identifiers


def test_cancel_task_rejects_missing_capability_with_durable_audit(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    contract = setup.accept_contract(
        Contract(id="", name="not authorized", outputs=("result",), budget=2)
    )
    before = temp_sqlite_store.scan_runtime_records(record_type="lifecycle.terminal")

    result = cancel_task(setup.publisher, contract.id, "operator request")

    assert result.outcome is Outcome.AUTH_REJECTED
    assert result.error_code == "forbidden"
    rejection = temp_sqlite_store.get_runtime_record(result.identifiers["rejection_id"])
    assert rejection.record_type == "candidate.rejected"
    assert "contract.cancel" in rejection.payload["reason"]
    assert (
        temp_sqlite_store.scan_runtime_records(record_type="lifecycle.terminal")
        == before
    )


def test_cancel_task_classifies_key_signer_mismatch_before_publication(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    contract = setup.accept_contract(
        Contract(id="", name="mismatch", outputs=("result",), budget=2)
    )
    publisher, _cancel_key = _publisher(temp_sqlite_store, setup)

    class MismatchedPublisher:
        actor_key = publisher.actor_key
        signer = Ed25519Signer()
        store = publisher.store

        def publish(self, *args, **kwargs):
            raise AssertionError("mismatched signer must not reach publication")

    result = cancel_task(MismatchedPublisher(), contract.id, "operator request")

    assert result.outcome is Outcome.AUTH_REJECTED
    assert result.error_code == "signer_key_mismatch"
    assert (
        temp_sqlite_store.scan_runtime_records(record_type="lifecycle.terminal") == []
    )


def test_cancel_task_returns_business_failure_for_missing_contract(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    publisher, _cancel_key = _publisher(temp_sqlite_store, setup)
    before = temp_sqlite_store.scan_runtime_records()

    result = cancel_task(publisher, "contract:does-not-exist", "operator request")

    assert result.outcome is Outcome.BUSINESS_FAILURE
    assert result.error_code == "candidate_rejected"
    assert result.reason == "Cancellation was rejected"
    assert result.identifiers == {}
    assert temp_sqlite_store.scan_runtime_records() == before


def test_cancel_task_does_not_publish_second_terminal_for_completed_contract(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    contract = setup.accept_contract(
        Contract(id="", name="already cancelled", outputs=("result",), budget=2)
    )
    publisher, _cancel_key = _publisher(temp_sqlite_store, setup)
    first = cancel_task(
        publisher, contract.id, "first cancellation", idempotency_key="first"
    )
    before = temp_sqlite_store.scan_runtime_records(record_type="lifecycle.terminal")

    second = cancel_task(
        publisher, contract.id, "different request", idempotency_key="second"
    )

    assert first.outcome is Outcome.COMMITTED
    assert second.outcome is Outcome.BUSINESS_FAILURE
    assert second.error_code == "candidate_rejected"
    assert "terminal_record_id" not in second.identifiers
    assert (
        temp_sqlite_store.scan_runtime_records(record_type="lifecycle.terminal")
        == before
    )


def test_unauthorized_subject_cannot_probe_terminal_or_missing_contract(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    contract = setup.accept_contract(
        Contract(id="", name="private terminal", outputs=("result",), budget=2)
    )
    authorized, _key = _publisher(temp_sqlite_store, setup)
    assert cancel_task(authorized, contract.id, "first intent").outcome is (
        Outcome.COMMITTED
    )
    before = temp_sqlite_store.scan_runtime_records(record_type="lifecycle.terminal")

    existing = cancel_task(
        setup.publisher, contract.id, "probe", idempotency_key="probe-existing"
    )
    missing = cancel_task(
        setup.publisher,
        "contract:does-not-exist",
        "probe",
        idempotency_key="probe-missing",
    )

    assert existing.outcome is Outcome.AUTH_REJECTED
    assert missing.outcome is Outcome.AUTH_REJECTED
    assert existing.error_code == missing.error_code == "forbidden"
    assert "terminal_record_id" not in existing.identifiers
    assert "contract_ids" not in existing.identifiers
    for result in (existing, missing):
        rejection = temp_sqlite_store.get_runtime_record(
            result.identifiers["rejection_id"]
        )
        assert rejection.record_type == "candidate.rejected"
    assert (
        temp_sqlite_store.scan_runtime_records(record_type="lifecycle.terminal")
        == before
    )


def test_cancel_task_rejects_revoked_signer_with_durable_auth_audit(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    contract = setup.accept_contract(
        Contract(id="", name="revoked signer", outputs=("result",), budget=2)
    )
    publisher, cancel_key = _publisher(temp_sqlite_store, setup)
    revoker, _revoker_key = _publisher(
        temp_sqlite_store,
        setup,
        actor_id="test:revoker",
        capabilities=("actor.revoke",),
    )
    revoker.publish(
        (
            actor_revocation_effect(
                cancel_key.actor_id, cancel_key.key_id, "test revocation"
            ),
        ),
        idempotency_key="revoke-cancel-key",
    )
    before = temp_sqlite_store.scan_runtime_records(record_type="lifecycle.terminal")

    result = cancel_task(publisher, contract.id, "operator request")

    assert result.outcome is Outcome.AUTH_REJECTED
    rejection = temp_sqlite_store.get_runtime_record(result.identifiers["rejection_id"])
    assert rejection.record_type == "candidate.authentication_rejected"
    assert (
        temp_sqlite_store.scan_runtime_records(record_type="lifecycle.terminal")
        == before
    )


@pytest.mark.parametrize(
    ("contract_id", "reason"),
    [("", "reason"), ("c", ""), ("c", " \n")],
)
def test_cancel_task_rejects_invalid_local_arguments_before_publication(
    temp_sqlite_store, contract_id, reason
):
    setup = candidate_runtime(temp_sqlite_store)
    with pytest.raises(ValueError):
        cancel_task(setup.publisher, contract_id, reason)
    assert (
        temp_sqlite_store.scan_runtime_records(record_type="lifecycle.terminal") == []
    )
