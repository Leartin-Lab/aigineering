"""A real claim and WorkerHost for testing signed output decisions."""

from conftest import candidate_runtime, hosted_worker

from aigineering.agent.mock import MockWorker
from aigineering.protocol.envelope import CandidateEnvelope
from aigineering.protocol.types import Contract
from aigineering.runtime import claim_next_package


def signed_output(
    store, raw, *, outputs=("report",), worker_id="mock_worker", parsed=None
):
    setup = candidate_runtime(store)
    contract = setup.accept_contract(
        Contract(id="test", name="publish", outputs=outputs, budget=6)
    )
    host = hosted_worker(
        store,
        MockWorker(worker_id=worker_id),
        genesis=setup.genesis,
        authority_key=setup.actor_key,
        authority_signer=setup.signer,
    )
    claimed = claim_next_package(
        store,
        worker_id=worker_id,
        contract_id=contract.id,
        claim_candidate=host.claim_candidate(
            request_id="claim", contract_id=contract.id
        ),
    )
    assert claimed is not None
    package = claimed.package
    envelope = CandidateEnvelope(
        contract_id=contract.id,
        worker_id=worker_id,
        raw_output=raw,
        package_id=package.package_id,
        claim_id=package.claim_id,
        claim_epoch=package.claim_epoch,
        idempotency_key="submit",
        parsed_action=parsed,
    )
    return host.sign_envelope(envelope, contract=contract)
