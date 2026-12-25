from conftest import candidate_runtime, hosted_worker

from dataclasses import replace

import pytest

from aigineering.agent.mock import MockWorker
from aigineering.app import (
    OperatorPrincipal,
    Outcome,
    WorkerPrincipal,
    cancel_task,
    list_assets,
    list_contracts,
    list_replacement_claims,
)
from aigineering.core.asset_versions import create_replacement_claim
from aigineering.core.disclosure import REDACTED_CONTENT, compute_disclosure
from aigineering.core.signing import Ed25519Signer
from aigineering.protocol.candidate import ActorKey
from aigineering.app.reads import _asset_version_scope, _encode_browse_cursor
from aigineering.protocol.identity import contract_from_fields
from aigineering.protocol.types import Asset
from aigineering.runtime import claim_next_package


def _contract(setup, name, *, inputs=(), outputs=("result",), policy=None):
    contract = contract_from_fields(
        name=name,
        description="",
        inputs=inputs,
        outputs=outputs,
        activation="",
        budget=3,
        tool_scope=(),
        labels=(),
        sensitive_input_policy=policy,
        origin="human",
    )
    return setup.accept_contract(contract)


def _worker_principal(store, setup, contract, worker_id):
    worker = MockWorker(worker_id=worker_id)
    host = hosted_worker(
        store,
        worker,
        genesis=setup.genesis,
        authority_key=setup.actor_key,
        authority_signer=setup.signer,
    )
    claimed = claim_next_package(
        store,
        worker_id=worker_id,
        contract_id=contract.id,
        claim_candidate=host.claim_candidate(
            request_id=f"claim-{worker_id}", contract_id=contract.id
        ),
    )
    assert claimed is not None
    return WorkerPrincipal(
        domain_id=setup.genesis.id,
        worker_id=worker_id,
        actor_id=host.actor_key.actor_id,
        key_id=host.actor_key.key_id,
        contract_id=contract.id,
        claim_id=claimed.package.claim_id,
        epoch=claimed.package.claim_epoch,
    )


def test_operator_contract_pages_are_keyset_bounded_and_snapshot_local(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    contracts = [_contract(setup, f"browse contract {index}") for index in range(4)]
    operator = OperatorPrincipal(setup.genesis.id)
    first = list_contracts(temp_sqlite_store, operator, limit=2)
    assert first.outcome is Outcome.COMMITTED
    assert len(first.data["entries"]) == 2
    assert first.data["observed_revision"] == temp_sqlite_store.get_runtime_revision()

    last_id = max(contract.id for contract in contracts)
    later = max(
        (
            contract_from_fields(
                name=f"later contract {index}",
                description="",
                inputs=(),
                outputs=("result",),
                activation="",
                budget=3,
                tool_scope=(),
                labels=(),
                origin="human",
            )
            for index in range(10000)
            if contract_from_fields(
                name=f"later contract {index}",
                description="",
                inputs=(),
                outputs=("result",),
                activation="",
                budget=3,
                tool_scope=(),
                labels=(),
                origin="human",
            ).id
            > last_id
        ),
        key=lambda contract: contract.id,
    )
    later = setup.accept_contract(later)
    second = list_contracts(
        temp_sqlite_store,
        operator,
        limit=10,
        cursor=first.data["next_cursor"],
    )
    empty = list_contracts(
        temp_sqlite_store,
        operator,
        limit=10,
        cursor=second.data["next_cursor"],
    )
    assert second.data["observed_revision"] > first.data["observed_revision"]
    assert empty.data["entries"] == []
    assert empty.data["next_cursor"] == second.data["next_cursor"]
    found = [entry["id"] for entry in [*first.data["entries"], *second.data["entries"]]]
    assert len(found) == len(set(found))
    assert set(found) == {
        contract.id
        for contract in contracts
        if contract.id > first.data["entries"][-1]["id"]
    } | {entry["id"] for entry in first.data["entries"]} | {later.id}
    assert second.data["next_cursor"] is not None


def test_worker_contract_list_is_one_exact_claim_and_cursor_is_scoped(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    contract_a = _contract(setup, "worker contract a")
    contract_b = _contract(setup, "worker contract b")
    principal_a = _worker_principal(
        temp_sqlite_store, setup, contract_a, "browse-worker-a"
    )
    principal_b = _worker_principal(
        temp_sqlite_store, setup, contract_b, "browse-worker-b"
    )

    first = list_contracts(temp_sqlite_store, principal_a, limit=50)
    empty = list_contracts(
        temp_sqlite_store,
        principal_a,
        limit=50,
        cursor=first.data["next_cursor"],
    )
    cross_identity = list_contracts(
        temp_sqlite_store,
        principal_b,
        limit=50,
        cursor=first.data["next_cursor"],
    )
    wrong_operation_cursor = _encode_browse_cursor(
        "list_assets",
        {},
        _asset_version_scope(principal_a),
        ["f" * 64, "asset:wrong-operation"],
    )
    cross_operation = list_contracts(
        temp_sqlite_store,
        principal_a,
        limit=50,
        cursor=wrong_operation_cursor,
    )
    stale_epoch = list_contracts(
        temp_sqlite_store,
        replace(principal_a, epoch=principal_a.epoch + 1),
        limit=50,
    )
    wrong_key = list_contracts(
        temp_sqlite_store,
        replace(principal_a, key_id="rotated-key"),
        limit=50,
    )

    assert [entry["id"] for entry in first.data["entries"]] == [contract_a.id]
    assert first.data.get("observed_revision") is None
    assert "revision" not in first.as_dict()
    assert empty.data["entries"] == []
    assert empty.data["next_cursor"] == first.data["next_cursor"]
    assert cross_identity.error_code == "invalid_cursor"
    assert cross_identity.as_dict() == cross_operation.as_dict()
    assert stale_epoch.outcome is Outcome.AUTH_REJECTED
    assert wrong_key.outcome is Outcome.AUTH_REJECTED
    assert contract_b.id not in str(first.as_dict())
    hidden_anchor_cursor = _encode_browse_cursor(
        "list_contracts",
        {},
        _asset_version_scope(principal_a),
        contract_b.id,
    )
    missing_anchor_cursor = _encode_browse_cursor(
        "list_contracts",
        {},
        _asset_version_scope(principal_a),
        "task:missing",
    )
    hidden_anchor = list_contracts(
        temp_sqlite_store,
        principal_a,
        limit=50,
        cursor=hidden_anchor_cursor,
    )
    missing_anchor = list_contracts(
        temp_sqlite_store,
        principal_a,
        limit=50,
        cursor=missing_anchor_cursor,
    )
    assert hidden_anchor.outcome is Outcome.AUTH_REJECTED
    assert hidden_anchor.as_dict() == missing_anchor.as_dict()


def test_operator_asset_pages_are_bounded_complete_and_redacted(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    assets = [
        setup.accept_asset(
            Asset(
                id="",
                name=f"browse-{index}",
                content=f"secret-{index}",
                disclosure_view="sealed" if index == 2 else "open",
            )
        )
        for index in range(5)
    ]
    operator = OperatorPrincipal(setup.genesis.id)
    result_entries = []
    cursor = None
    observed = []
    while True:
        page = list_assets(temp_sqlite_store, operator, limit=2, cursor=cursor)
        assert page.outcome is Outcome.COMMITTED
        observed.append(page.data["observed_revision"])
        result_entries.extend(page.data["entries"])
        if len(result_entries) >= len(assets):
            break
        cursor = page.data["next_cursor"]
    assert {entry["id"] for entry in result_entries} == {asset.id for asset in assets}
    assert len(result_entries) == len({entry["id"] for entry in result_entries})
    assert len(set(observed)) == 1
    sealed = next(entry for entry in result_entries if entry["id"] == assets[2].id)
    assert sealed["content"] == REDACTED_CONTENT
    empty = list_assets(
        temp_sqlite_store,
        operator,
        limit=2,
        cursor=page.data["next_cursor"],
    )
    assert empty.data["entries"] == []
    assert empty.data["next_cursor"] == page.data["next_cursor"]


def test_worker_assets_fill_visible_limit_across_hidden_raw_pages_and_hide_changes(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    raw = [
        setup.accept_asset(
            Asset(id="", name="input", content=f"candidate-{index}", promptable=True)
        )
        for index in range(130)
    ]
    visible = sorted(raw, key=lambda asset: (asset.content_hash, asset.id))[-2:]
    contract = _contract(
        setup,
        "bounded asset reader",
        inputs=("input",),
        policy={
            "input_asset_bindings": {"input": sorted(asset.id for asset in visible)}
        },
    )
    principal = _worker_principal(
        temp_sqlite_store, setup, contract, "bounded-assets-worker"
    )

    first = list_assets(temp_sqlite_store, principal, limit=2)
    after_first = list_assets(
        temp_sqlite_store,
        principal,
        limit=2,
        cursor=first.data["next_cursor"],
    )
    hidden = setup.accept_asset(
        Asset(id="", name="not-visible", content="hidden addition", promptable=True)
    )
    repeat = list_assets(temp_sqlite_store, principal, limit=2)
    all_disclosed = compute_disclosure(contract, temp_sqlite_store)
    hidden_asset = next(asset for asset in raw if asset not in visible)
    hidden_cursor = _encode_browse_cursor(
        "list_assets",
        {},
        _asset_version_scope(principal),
        [hidden_asset.content_hash, hidden_asset.id],
    )
    missing_cursor = _encode_browse_cursor(
        "list_assets",
        {},
        _asset_version_scope(principal),
        ["f" * 64, "asset:missing"],
    )
    hidden_anchor = list_assets(
        temp_sqlite_store, principal, limit=2, cursor=hidden_cursor
    )
    absent_anchor = list_assets(
        temp_sqlite_store, principal, limit=2, cursor=missing_cursor
    )

    assert [entry["id"] for entry in first.data["entries"]] == [
        asset.id for asset in visible
    ]
    assert {asset.id for asset in all_disclosed} == {
        entry["id"] for entry in first.data["entries"]
    }
    assert [entry["id"] for entry in repeat.data["entries"]] == [
        entry["id"] for entry in first.data["entries"]
    ]
    assert repeat.data["next_cursor"] == first.data["next_cursor"]
    assert after_first.data["entries"] == []
    assert after_first.data["next_cursor"] == first.data["next_cursor"]
    assert hidden.id not in str(first.as_dict())
    assert first.data.get("observed_revision") is None
    assert hidden_anchor.outcome is Outcome.AUTH_REJECTED
    assert hidden_anchor.as_dict() == absent_anchor.as_dict()


def test_worker_asset_pages_keep_one_sqlite_snapshot_during_concurrent_publish(
    temp_sqlite_store, monkeypatch
):
    from aigineering.core.sqlite_store import SQLiteStore

    setup = candidate_runtime(temp_sqlite_store)
    original_asset = setup.accept_asset(
        Asset(id="", name="input", content="original", promptable=True)
    )
    contract = _contract(setup, "asset snapshot reader", inputs=("input",))
    principal = _worker_principal(
        temp_sqlite_store, setup, contract, "asset-snapshot-worker"
    )

    with SQLiteStore(temp_sqlite_store._db_path) as writer_store:
        writer = candidate_runtime(
            writer_store,
            genesis=setup.genesis,
            actor_key=setup.actor_key,
            signer=setup.signer,
        )
        original_page = temp_sqlite_store.get_assets_page
        late_asset_id = None
        published = False

        def publish_after_page(*, after, through_revision, limit):
            nonlocal late_asset_id, published
            page = original_page(
                after=after, through_revision=through_revision, limit=limit
            )
            if not published:
                published = True
                late_asset_id = writer.accept_asset(
                    Asset(
                        id="",
                        name="input",
                        content="published mid-read",
                        promptable=True,
                    )
                ).id
            return page

        monkeypatch.setattr(temp_sqlite_store, "get_assets_page", publish_after_page)
        current = list_assets(temp_sqlite_store, principal, limit=10)
        following = list_assets(temp_sqlite_store, principal, limit=10)

    assert [entry["id"] for entry in current.data["entries"]] == [original_asset.id]
    assert {entry["id"] for entry in following.data["entries"]} == {
        original_asset.id,
        late_asset_id,
    }


def test_worker_asset_browse_redacts_sealed_content_end_to_end(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    sealed = setup.accept_asset(
        Asset(
            id="",
            name="input",
            content="sealed browse payload",
            promptable=True,
            disclosure_view="sealed",
        )
    )
    contract = _contract(setup, "sealed browse contract", inputs=("input",))
    principal = _worker_principal(
        temp_sqlite_store, setup, contract, "sealed-assets-worker"
    )

    result = list_assets(temp_sqlite_store, principal, limit=10)
    expected = compute_disclosure(contract, temp_sqlite_store)

    assert {asset.id for asset in expected} == {
        entry["id"] for entry in result.data["entries"]
    }
    assert [entry["id"] for entry in result.data["entries"]] == [sealed.id]
    assert result.data["entries"][0]["content"] == REDACTED_CONTENT
    assert "sealed browse payload" not in str(result.as_dict())


@pytest.mark.parametrize("browse_name", ("assets", "claims"))
@pytest.mark.parametrize("invalidation", ("cancel", "disable", "rotate_key"))
def test_worker_browse_rejects_real_claim_invalidation_and_key_rotation(
    temp_sqlite_store, browse_name, invalidation
):
    from aigineering.core.candidate_publisher import CandidatePublisher

    setup = candidate_runtime(temp_sqlite_store)
    source = setup.accept_asset(
        Asset(id="", name="input", content="claim source", promptable=True)
    )
    replacement = setup.accept_asset(
        Asset(id="", name="input", content="claim replacement", promptable=True)
    )
    setup.accept_replacement_claim(
        create_replacement_claim(
            source.id,
            replacement.id,
            definition_hash=replacement.definition_hash,
        )
    )
    contract = _contract(setup, f"invalidation contract {browse_name}")
    principal = _worker_principal(
        temp_sqlite_store, setup, contract, f"invalidation-{browse_name}"
    )

    def browse():
        if browse_name == "assets":
            return list_assets(temp_sqlite_store, principal, limit=2)
        return list_replacement_claims(temp_sqlite_store, principal, limit=2)

    assert browse().outcome is Outcome.COMMITTED
    registration = temp_sqlite_store.get_worker_registration(principal.worker_id)
    assert registration is not None
    if invalidation == "cancel":
        cancel_signer = Ed25519Signer()
        cancel_key = ActorKey(
            "test:browse-canceller",
            f"key:browse-canceller:{browse_name}",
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
        assert cancel_task(
            publisher, contract.id, "invalidate browse claim"
        ).outcome is (Outcome.COMMITTED)
    elif invalidation == "disable":
        setup.register_worker(replace(registration, enabled=False, version="2"))
    else:
        rotated_signer = Ed25519Signer()
        rotated_key = ActorKey(
            principal.actor_id,
            f"{principal.key_id}:rotated",
            rotated_signer.kind,
            rotated_signer.signer_id,
            ("worker.submit",),
        )
        setup.authorize_actor(rotated_key)
        setup.register_worker(
            replace(registration, key_id=rotated_key.key_id, version="2")
        )

    rejected = browse()
    assert rejected.outcome is Outcome.AUTH_REJECTED
    assert rejected.data is None
    assert rejected.revision is None


def test_operator_claim_filters_union_deduplicate_and_page(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    pairs = []
    for index in range(4):
        source = setup.accept_asset(
            Asset(id="", name=f"source-{index}", content=f"source {index}")
        )
        replacement = setup.accept_asset(
            Asset(id="", name=f"replacement-{index}", content=f"replacement {index}")
        )
        claim = create_replacement_claim(
            source.id,
            replacement.id,
            definition_hash="definition-shared",
        )
        setup.accept_replacement_claim(claim)
        pairs.append((source, replacement, claim))
    operator = OperatorPrincipal(setup.genesis.id)
    pages = []
    revisions = []
    cursor = None
    for _ in range(3):
        page = list_replacement_claims(
            temp_sqlite_store,
            operator,
            limit=2,
            cursor=cursor,
            definition_hash="definition-shared",
            source_asset_id=pairs[0][0].id,
        )
        pages.extend(page.data["entries"])
        revisions.append(page.data["observed_revision"])
        if len(pages) >= 4:
            break
        cursor = page.data["next_cursor"]
        if not page.data["entries"] or cursor is None:
            break
    expected = {pair[2].id for pair in pairs}
    assert {entry["id"] for entry in pages} == expected
    assert len(pages) == len({entry["id"] for entry in pages})
    assert len(set(revisions)) == 1
    assert all("provenance_seal" not in entry for entry in pages)
    empty = list_replacement_claims(
        temp_sqlite_store,
        operator,
        limit=2,
        cursor=page.data["next_cursor"],
        definition_hash="definition-shared",
        source_asset_id=pairs[0][0].id,
    )
    assert empty.data["entries"] == []
    assert empty.data["next_cursor"] == page.data["next_cursor"]
    definition_only = list_replacement_claims(
        temp_sqlite_store,
        operator,
        limit=10,
        definition_hash="definition-shared",
    )
    source_only = list_replacement_claims(
        temp_sqlite_store,
        operator,
        limit=10,
        source_asset_id=pairs[0][0].id,
    )
    assert {entry["id"] for entry in definition_only.data["entries"]} == expected
    assert [entry["id"] for entry in source_only.data["entries"]] == [pairs[0][2].id]


def test_worker_claim_browse_requires_both_endpoints_disclosed(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    claims = []
    endpoints = []
    for index in range(66):
        source = setup.accept_asset(
            Asset(
                id="",
                name="input",
                content=f"claim source {index}",
                promptable=True,
            )
        )
        replacement = setup.accept_asset(
            Asset(
                id="",
                name="input",
                content=f"claim replacement {index}",
                promptable=True,
            )
        )
        claim = create_replacement_claim(
            source.id,
            replacement.id,
            definition_hash=replacement.definition_hash,
        )
        setup.accept_replacement_claim(claim)
        claims.append(claim)
        endpoints.append((source, replacement))
    visible_index = max(range(len(claims)), key=lambda index: claims[index].id)
    visible_claim = claims[visible_index]
    visible_source, visible_replacement = endpoints[visible_index]
    contract = _contract(
        setup,
        "claim-scoped reader",
        inputs=("input",),
        policy={
            "input_asset_bindings": {
                "input": sorted((visible_source.id, visible_replacement.id))
            }
        },
    )
    principal = _worker_principal(
        temp_sqlite_store, setup, contract, "claim-browse-worker"
    )

    result = list_replacement_claims(temp_sqlite_store, principal, limit=10)
    empty = list_replacement_claims(
        temp_sqlite_store,
        principal,
        limit=10,
        cursor=result.data["next_cursor"],
    )
    new_hidden_source = setup.accept_asset(
        Asset(id="", name="input", content="new hidden source", promptable=True)
    )
    new_hidden_replacement = setup.accept_asset(
        Asset(id="", name="input", content="new hidden replacement", promptable=True)
    )
    setup.accept_replacement_claim(
        create_replacement_claim(
            new_hidden_source.id,
            new_hidden_replacement.id,
            definition_hash=new_hidden_replacement.definition_hash,
        )
    )
    repeat = list_replacement_claims(temp_sqlite_store, principal, limit=10)

    assert [entry["id"] for entry in result.data["entries"]] == [visible_claim.id]
    assert empty.data["entries"] == []
    assert empty.data["next_cursor"] == result.data["next_cursor"]
    assert [entry["id"] for entry in repeat.data["entries"]] == [visible_claim.id]
    assert repeat.data["next_cursor"] == result.data["next_cursor"]
    assert visible_source.id in str(result.data)
    assert visible_replacement.id in str(result.data)
    assert {claim.id for claim in claims if claim.id != visible_claim.id}.isdisjoint(
        {entry["id"] for entry in result.data["entries"]}
    )
    hidden_claim = next(claim for claim in claims if claim.id != visible_claim.id)
    query = {"definition_hash": None, "source_asset_id": None}
    hidden_cursor = _encode_browse_cursor(
        "list_replacement_claims",
        query,
        _asset_version_scope(principal),
        hidden_claim.id,
    )
    missing_cursor = _encode_browse_cursor(
        "list_replacement_claims",
        query,
        _asset_version_scope(principal),
        "claim:missing",
    )
    hidden_result = list_replacement_claims(
        temp_sqlite_store, principal, limit=1, cursor=hidden_cursor
    )
    missing_result = list_replacement_claims(
        temp_sqlite_store, principal, limit=1, cursor=missing_cursor
    )
    assert hidden_result.outcome is Outcome.AUTH_REJECTED
    assert hidden_result.as_dict() == missing_result.as_dict()


def test_browse_cursors_bind_operation_filters_and_have_no_global_position(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    source = setup.accept_asset(Asset(id="", name="source", content="source"))
    replacement = setup.accept_asset(
        Asset(id="", name="replacement", content="replacement")
    )
    setup.accept_replacement_claim(
        create_replacement_claim(source.id, replacement.id, definition_hash="browse")
    )
    operator = OperatorPrincipal(setup.genesis.id)
    contract = _contract(setup, "cursor target")
    setup.accept_asset(Asset(id="", name="asset", content="asset"))
    contracts = list_contracts(temp_sqlite_store, operator, limit=1)
    assets = list_assets(temp_sqlite_store, operator, limit=1)
    claims = list_replacement_claims(
        temp_sqlite_store, operator, limit=1, definition_hash="browse"
    )
    cross_operation = list_assets(
        temp_sqlite_store, operator, limit=1, cursor=contracts.data["next_cursor"]
    )
    cross_filter = list_replacement_claims(
        temp_sqlite_store,
        operator,
        limit=1,
        cursor=claims.data["next_cursor"],
        source_asset_id=source.id,
    )
    assert cross_operation.error_code == "invalid_cursor"
    assert cross_filter.as_dict() == cross_operation.as_dict()
    assert contract.id in {entry["id"] for entry in contracts.data["entries"]}
    import base64
    import json

    for token in (
        contracts.data["next_cursor"],
        assets.data["next_cursor"],
        claims.data["next_cursor"],
    ):
        decoded = json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))
        assert "through_revision" not in decoded
        assert "revision" not in decoded
        assert set(decoded) == {
            "version",
            "operation",
            "query_hash",
            "scope_hash",
            "anchor",
        }


def test_browse_operations_never_call_legacy_unbounded_readers(
    temp_sqlite_store, monkeypatch
):
    setup = candidate_runtime(temp_sqlite_store)
    source = setup.accept_asset(Asset(id="", name="input", content="source"))
    replacement = setup.accept_asset(Asset(id="", name="input", content="replacement"))
    setup.accept_replacement_claim(
        create_replacement_claim(
            source.id,
            replacement.id,
            definition_hash=replacement.definition_hash,
        )
    )
    contract = _contract(setup, "no unbounded query", inputs=("input",))
    operator = OperatorPrincipal(setup.genesis.id)
    worker = _worker_principal(
        temp_sqlite_store, setup, contract, "no-unbounded-worker"
    )

    def forbidden(*_args, **_kwargs):
        raise AssertionError("legacy unbounded reader was called")

    for method in (
        "get_all_contracts",
        "get_all_assets",
        "get_assets_by_name",
        "get_claims_by_definition",
        "get_claims_for_asset",
        "get_claims_for_replacement_asset",
    ):
        monkeypatch.setattr(temp_sqlite_store, method, forbidden)

    assert (
        list_contracts(temp_sqlite_store, operator, limit=1).outcome
        is Outcome.COMMITTED
    )
    assert (
        list_assets(temp_sqlite_store, operator, limit=1).outcome is Outcome.COMMITTED
    )
    assert (
        list_replacement_claims(temp_sqlite_store, operator, limit=1).outcome
        is Outcome.COMMITTED
    )
    assert (
        list_contracts(temp_sqlite_store, worker, limit=1).outcome is Outcome.COMMITTED
    )
    assert list_assets(temp_sqlite_store, worker, limit=1).outcome is Outcome.COMMITTED
    assert (
        list_replacement_claims(temp_sqlite_store, worker, limit=1).outcome
        is Outcome.COMMITTED
    )
