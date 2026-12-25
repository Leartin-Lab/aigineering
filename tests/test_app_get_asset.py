from dataclasses import replace

from conftest import candidate_runtime, hosted_worker

from aigineering.agent.mock import MockWorker
from aigineering.app import (
    OperatorPrincipal,
    Outcome,
    WorkerPrincipal,
    get_asset,
    get_asset_by_name,
)
from aigineering.core.disclosure import REDACTED_CONTENT
from aigineering.protocol.types import Asset, Contract
from aigineering.runtime import claim_next_package


def test_get_asset_operator_redacts_sealed_content_and_returns_revision(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    secret = setup.accept_asset(
        Asset(
            id="",
            name="sealed",
            content="private value",
            promptable=True,
            disclosure_view="sealed",
        )
    )
    setup.accept_asset(
        Asset(id="", name="hidden", content="private outside claim", promptable=True)
    )

    result = get_asset(
        temp_sqlite_store, secret.id, OperatorPrincipal(setup.genesis.id)
    )

    assert result.outcome is Outcome.COMMITTED
    assert result.data["asset"]["id"] == secret.id
    assert result.data["asset"]["content"] == REDACTED_CONTENT
    assert "private value" not in str(result.as_dict())
    assert result.revision == temp_sqlite_store.get_runtime_revision()


def test_get_asset_worker_gets_only_disclosed_redacted_asset_without_revision(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    secret = setup.accept_asset(
        Asset(
            id="",
            name="sealed input",
            content="do not disclose",
            promptable=True,
            disclosure_view="sealed",
        )
    )
    setup.accept_asset(
        Asset(id="", name="hidden", content="private outside claim", promptable=True)
    )
    unrelated = setup.accept_asset(
        Asset(
            id="",
            name="unrelated",
            content="outside claim",
            promptable=True,
        )
    )
    contract = setup.accept_contract(
        Contract(
            id="",
            name="sealed reader",
            inputs=("sealed input",),
            outputs=("result",),
            budget=2,
        )
    )
    worker = MockWorker(worker_id="asset-reader")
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
            request_id="claim-asset-reader", contract_id=contract.id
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

    visible = get_asset(temp_sqlite_store, secret.id, principal)
    denied = get_asset(temp_sqlite_store, unrelated.id, principal)

    assert visible.outcome is Outcome.COMMITTED
    assert visible.data["asset"]["content"] == REDACTED_CONTENT
    assert "do not disclose" not in str(visible.as_dict())
    assert visible.revision is None
    assert "revision" not in visible.as_dict()
    assert denied.outcome is Outcome.AUTH_REJECTED
    assert denied.data is None
    assert denied.revision is None
    assert "outside claim" not in str(denied.as_dict())


def test_get_asset_worker_missing_asset_is_indistinguishable_from_out_of_scope(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    setup.accept_asset(
        Asset(
            id="",
            name="visible input",
            content="visible",
            promptable=True,
        )
    )
    hidden = setup.accept_asset(
        Asset(
            id="",
            name="hidden",
            content="private outside claim",
            promptable=True,
        )
    )
    contract = setup.accept_contract(
        Contract(
            id="",
            name="worker exact",
            inputs=("visible input",),
            outputs=("result",),
            budget=2,
        )
    )
    worker = MockWorker(worker_id="asset-existence-reader")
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
            request_id="claim-asset-existence-reader", contract_id=contract.id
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

    denied_existing = get_asset(temp_sqlite_store, hidden.id, principal)
    denied_missing = get_asset(temp_sqlite_store, "asset:missing", principal)

    assert denied_existing.outcome is Outcome.AUTH_REJECTED
    assert denied_missing.outcome is Outcome.AUTH_REJECTED
    assert denied_existing.reason == denied_missing.reason
    assert denied_existing.data is denied_missing.data is None
    assert denied_existing.revision is denied_missing.revision is None
    assert "private outside claim" not in str(denied_existing.as_dict())


def test_get_asset_hides_worker_disclosure_policy_failure(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    source = setup.accept_asset(
        Asset(
            id="",
            name="dataset",
            content="private-source-content",
            promptable=True,
            origin="actual-source",
        )
    )
    contract = setup.accept_contract(
        Contract(
            id="",
            name="policy-rejected reader",
            inputs=("dataset",),
            outputs=("result",),
            budget=2,
            sensitive_input_policy={
                "required_signer": source.signed_by,
            },
        )
    )
    worker = MockWorker(worker_id="policy-reader")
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
            request_id="claim-policy-reader", contract_id=contract.id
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

    class StaleContractAdapter:
        def __getattr__(self, name):
            return getattr(temp_sqlite_store, name)

        def get_contract(self, contract_id):
            stored = temp_sqlite_store.get_contract(contract_id)
            return replace(
                stored,
                sensitive_input_policy={
                    "required_signer": "private-required-signer",
                },
            )

    result = get_asset(StaleContractAdapter(), source.id, principal)

    assert result.outcome is Outcome.AUTH_REJECTED
    assert result.error_code == "forbidden"
    assert result.data is None
    assert result.revision is None
    assert result.reason == "Resource is not available to this principal"
    rendered = str(result.as_dict())
    assert "private-required-signer" not in rendered
    assert source.id not in rendered
    assert contract.id not in rendered
    assert "private-source-content" not in rendered


def test_get_asset_by_name_operator_preserves_store_list_order_and_revision(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    first = setup.accept_asset(
        Asset(id="", name="duplicate", content="first", promptable=True)
    )
    second = setup.accept_asset(
        Asset(id="", name="duplicate", content="second", promptable=True)
    )

    result = get_asset_by_name(
        temp_sqlite_store,
        "duplicate",
        OperatorPrincipal(setup.genesis.id),
    )

    expected = temp_sqlite_store.get_assets_by_name("duplicate")
    assert result.outcome is Outcome.COMMITTED
    assert [item["id"] for item in result.data["assets"]] == [
        asset.id for asset in expected
    ]
    assert {first.id, second.id} == {item["id"] for item in result.data["assets"]}
    assert result.revision == temp_sqlite_store.get_runtime_revision()


def test_get_asset_by_name_worker_returns_disclosed_same_name_list_redacted(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    first = setup.accept_asset(
        Asset(
            id="",
            name="dataset",
            content="sealed first",
            promptable=True,
            disclosure_view="sealed",
        )
    )
    second = setup.accept_asset(
        Asset(id="", name="dataset", content="second", promptable=True)
    )
    hidden = setup.accept_asset(
        Asset(id="", name="private-name", content="outside", promptable=True)
    )
    contract = setup.accept_contract(
        Contract(
            id="",
            name="duplicate-name reader",
            inputs=("dataset",),
            outputs=("result",),
            budget=2,
        )
    )
    worker = MockWorker(worker_id="name-reader")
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
            request_id="claim-name-reader", contract_id=contract.id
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

    result = get_asset_by_name(temp_sqlite_store, "dataset", principal)
    denied_existing = get_asset_by_name(temp_sqlite_store, "private-name", principal)
    denied_missing = get_asset_by_name(temp_sqlite_store, "missing-name", principal)

    expected_order = [
        asset.id for asset in temp_sqlite_store.get_assets_by_name("dataset")
    ]
    assert result.outcome is Outcome.COMMITTED
    assert [item["id"] for item in result.data["assets"]] == expected_order
    assert {first.id, second.id} == set(expected_order)
    content_by_id = {item["id"]: item["content"] for item in result.data["assets"]}
    assert content_by_id[first.id] == REDACTED_CONTENT
    assert content_by_id[second.id] == "second"
    assert "sealed first" not in str(result.as_dict())
    assert result.revision is None
    assert "revision" not in result.as_dict()
    assert hidden.id not in str(denied_existing.as_dict())
    assert denied_existing.as_dict() == denied_missing.as_dict()
