from dataclasses import replace

from fixtures.signed_output import signed_output
from conftest import candidate_runtime, hosted_worker

from aigineering.adapters.redis_query import QueryProjectionUnavailable
from aigineering.agent.mock import MockWorker
from aigineering.app import Outcome, publish_candidate
from aigineering.protocol.effect_builders import (
    asset_proposal_effect,
    contract_declaration_effect,
)
from aigineering.protocol.candidate import create_candidate_proposal
from aigineering.protocol.types import Asset, Contract


class PendingRelay:
    def sync(self):
        return False


class UnavailableRelay:
    def sync(self):
        raise QueryProjectionUnavailable("private connection details must not escape")


def _delegate_store_method(name: str):
    def method(self, *args, **kwargs):
        return getattr(self.store, name)(*args, **kwargs)

    method.__name__ = name
    return method


class RevisionReadFailure:
    # Expose StoreProtocol/CandidateCommitStore methods statically so Python 3.12+
    # runtime_checkable Protocol checks do not depend on __getattr__.
    add_asset = _delegate_store_method("add_asset")
    add_contract = _delegate_store_method("add_contract")
    add_replacement_claim = _delegate_store_method("add_replacement_claim")
    append_runtime_record = _delegate_store_method("append_runtime_record")
    candidate_transaction = _delegate_store_method("candidate_transaction")
    commit_ingress_batch = _delegate_store_method("commit_ingress_batch")
    commit_replacement_claim = _delegate_store_method("commit_replacement_claim")
    get_all_assets = _delegate_store_method("get_all_assets")
    get_all_contracts = _delegate_store_method("get_all_contracts")
    get_asset = _delegate_store_method("get_asset")
    get_asset_definitions = _delegate_store_method("get_asset_definitions")
    get_assets_by_contract = _delegate_store_method("get_assets_by_contract")
    get_assets_by_definition = _delegate_store_method("get_assets_by_definition")
    get_assets_by_name = _delegate_store_method("get_assets_by_name")
    get_child_contracts = _delegate_store_method("get_child_contracts")
    get_claim_history_contract_ids = _delegate_store_method(
        "get_claim_history_contract_ids"
    )
    get_claims_by_definition = _delegate_store_method("get_claims_by_definition")
    get_claims_for_asset = _delegate_store_method("get_claims_for_asset")
    get_claims_for_replacement_asset = _delegate_store_method(
        "get_claims_for_replacement_asset"
    )
    get_content_objects = _delegate_store_method("get_content_objects")
    get_contract = _delegate_store_method("get_contract")
    get_contracts_declaring_output = _delegate_store_method(
        "get_contracts_declaring_output"
    )
    get_contracts_waiting_for = _delegate_store_method("get_contracts_waiting_for")
    get_definition_content_assertions = _delegate_store_method(
        "get_definition_content_assertions"
    )
    get_latest_asset = _delegate_store_method("get_latest_asset")
    get_runtime_record = _delegate_store_method("get_runtime_record")
    has_asset_named = _delegate_store_method("has_asset_named")
    projection_index_digest = _delegate_store_method("projection_index_digest")
    read_asset_commit_facts = _delegate_store_method("read_asset_commit_facts")
    read_candidate_publication = _delegate_store_method("read_candidate_publication")
    read_task_facts = _delegate_store_method("read_task_facts")
    rebuild_projection_indexes = _delegate_store_method("rebuild_projection_indexes")
    register_activation_refs = _delegate_store_method("register_activation_refs")
    register_declared_outputs = _delegate_store_method("register_declared_outputs")
    scan_runtime_records = _delegate_store_method("scan_runtime_records")
    unregister_activation_refs = _delegate_store_method("unregister_activation_refs")
    unregister_declared_outputs = _delegate_store_method("unregister_declared_outputs")

    def __init__(self, store):
        self.store = store

    def __getattr__(self, name):
        return getattr(self.store, name)

    def get_runtime_revision(self):
        raise RuntimeError("revision unavailable")


def test_publish_candidate_commits_signed_worker_output_without_global_revision(
    temp_sqlite_store,
):
    candidate = signed_output(
        temp_sqlite_store, '/exec {"outputs":{"report":"published"}}'
    )

    result = publish_candidate(temp_sqlite_store, candidate)

    assert result.outcome is Outcome.COMMITTED
    assert result.revision is None
    assert result.identifiers["candidate_id"] == candidate.id
    assert result.identifiers["receipt_id"]
    assert result.identifiers["head_id"]
    assert len(result.identifiers["asset_ids"]) == 1
    asset = temp_sqlite_store.get_asset(result.identifiers["asset_ids"][0])
    assert asset is not None
    assert asset.content == "published"
    assert result.data == {"replayed": False}

    replay = publish_candidate(temp_sqlite_store, candidate)
    assert replay.outcome is Outcome.COMMITTED
    assert replay.data == {"replayed": True}
    assert replay.identifiers == result.identifiers


def test_publish_candidate_reports_pending_relay_without_retrying_publication(
    temp_sqlite_store,
):
    candidate = signed_output(
        temp_sqlite_store, '/exec {"outputs":{"report":"retained"}}'
    )

    result = publish_candidate(
        temp_sqlite_store, candidate, collaboration=PendingRelay()
    )

    assert result.outcome is Outcome.PENDING_RELAY
    assert result.relay_pending
    assert result.identifiers["candidate_id"] == candidate.id
    assert result.identifiers["receipt_id"]
    assert result.identifiers["head_id"]
    assert result.revision is None
    assert temp_sqlite_store.get_asset(result.identifiers["asset_ids"][0]).content == (
        "retained"
    )


def test_publish_candidate_sanitizes_relay_exception_after_commit(temp_sqlite_store):
    candidate = signed_output(
        temp_sqlite_store, '/exec {"outputs":{"report":"retained"}}'
    )

    result = publish_candidate(
        temp_sqlite_store, candidate, collaboration=UnavailableRelay()
    )

    assert result.outcome is Outcome.PENDING_RELAY
    assert result.reason == "relay_unavailable"
    assert "private connection details" not in str(result.as_dict())
    assert result.identifiers["candidate_id"] == candidate.id
    assert temp_sqlite_store.get_asset(result.identifiers["asset_ids"][0]).content == (
        "retained"
    )


def test_publish_candidate_authentication_rejection_does_not_report_revision(
    temp_sqlite_store,
):
    candidate = signed_output(
        temp_sqlite_store, '/exec {"outputs":{"report":"must not publish"}}'
    )
    invalid = replace(candidate, signature="not-the-signed-value")

    result = publish_candidate(temp_sqlite_store, invalid)

    assert result.outcome is Outcome.AUTH_REJECTED
    assert result.revision is None
    assert result.identifiers["rejection_id"]
    assert "asset_ids" not in result.identifiers


def test_publish_candidate_without_claim_binding_never_exposes_revision(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    host = hosted_worker(
        temp_sqlite_store,
        MockWorker(worker_id="unbound-worker"),
        genesis=setup.genesis,
        authority_key=setup.actor_key,
        authority_signer=setup.signer,
    )
    worker_candidate = create_candidate_proposal(
        domain_id=setup.genesis.id,
        actor_id=host.actor_key.actor_id,
        key_id=host.actor_key.key_id,
        effects=(
            asset_proposal_effect(
                Asset(id="", name="unbound-output", content="no claim")
            ),
        ),
        signer=host.signer,
        idempotency_key="unbound-worker-candidate",
    )

    result = publish_candidate(
        temp_sqlite_store, worker_candidate, genesis=setup.genesis
    )

    assert result.outcome is Outcome.BUSINESS_FAILURE
    assert result.revision is None
    assert result.identifiers["rejection_id"]


def test_publish_candidate_returns_authenticated_business_rejection(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    candidate = create_candidate_proposal(
        domain_id=setup.genesis.id,
        actor_id=setup.actor_key.actor_id,
        key_id=setup.actor_key.key_id,
        effects=(
            contract_declaration_effect(
                Contract(id="", name="invalid empty outputs", outputs=(), budget=1)
            ),
        ),
        signer=setup.signer,
        idempotency_key="invalid-contract-declaration",
    )

    result = publish_candidate(temp_sqlite_store, candidate, genesis=setup.genesis)

    assert result.outcome is Outcome.BUSINESS_FAILURE
    assert result.revision is None
    assert result.identifiers["candidate_id"] == candidate.id
    assert result.identifiers["receipt_id"]
    assert result.identifiers["rejection_id"]


def test_publish_candidate_revision_read_failure_cannot_lose_committed_ids(
    temp_sqlite_store,
):
    candidate = signed_output(
        temp_sqlite_store, '/exec {"outputs":{"report":"committed"}}'
    )
    result = publish_candidate(RevisionReadFailure(temp_sqlite_store), candidate)
    assert result.outcome is Outcome.COMMITTED
    assert result.revision is None
    assert result.identifiers["candidate_id"] == candidate.id
    assert result.identifiers["receipt_id"]
    assert result.identifiers["head_id"]
    assert len(result.identifiers["asset_ids"]) == 1
    assert temp_sqlite_store.get_asset(result.identifiers["asset_ids"][0]).content == (
        "committed"
    )
