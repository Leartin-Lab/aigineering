from conftest import candidate_runtime, hosted_worker
from dataclasses import replace

import pytest

from aigineering.agent.mock import MockWorker
from aigineering.app import (
    OperatorPrincipal,
    Outcome,
    WorkerPrincipal,
    get_asset_versions,
)
from aigineering.core.asset_versions import list_versions
from aigineering.core.asset_versions import create_replacement_claim
from aigineering.core.disclosure import (
    REDACTED_CONTENT,
    compute_disclosure,
    disclosed_asset_candidates,
    validate_disclosure_policy_in_pages,
)
from aigineering.protocol.types import Asset, Contract
from aigineering.runtime import claim_next_package


def test_get_asset_versions_operator_pages_and_anchors_with_per_request_snapshot(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    first = setup.accept_asset(
        Asset(
            id="",
            name="versioned",
            content="private version",
            promptable=True,
            disclosure_view="sealed",
        )
    )
    second = setup.accept_asset(
        Asset(id="", name="versioned", content="public version", promptable=True)
    )
    expected = list_versions(temp_sqlite_store, "versioned")
    first_page = get_asset_versions(
        temp_sqlite_store,
        "versioned",
        OperatorPrincipal(setup.genesis.id),
        limit=1,
    )
    assert first_page.outcome is Outcome.COMMITTED
    assert [item["id"] for item in first_page.data["entries"]] == [expected[0].id]
    assert (
        first_page.data["observed_revision"] == temp_sqlite_store.get_runtime_revision()
    )
    assert first_page.data["next_cursor"]

    # Each request gets a new snapshot; the cursor carries only the visible key.
    from aigineering.core.ids import hash_asset_content

    after = max((asset.content_hash, asset.id) for asset in expected)
    later_content = next(
        f"later-{index}"
        for index in range(10000)
        if hash_asset_content("versioned", f"later-{index}") > after[0]
    )
    later = setup.accept_asset(
        Asset(id="", name="versioned", content=later_content, promptable=True)
    )
    second_page = get_asset_versions(
        temp_sqlite_store,
        "versioned",
        OperatorPrincipal(setup.genesis.id),
        limit=2,
        cursor=first_page.data["next_cursor"],
    )
    assert second_page.outcome is Outcome.COMMITTED
    assert [item["id"] for item in second_page.data["entries"]] == [
        expected[1].id,
        later.id,
    ]
    assert second_page.data["observed_revision"] > first_page.data["observed_revision"]
    assert first.id in {item["id"] for item in first_page.data["entries"]}
    assert second.id in {item["id"] for item in second_page.data["entries"]}
    assert second_page.data["entries"][0]["content"] == "public version"
    import base64
    import json

    token = second_page.data["next_cursor"]
    payload = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    assert "through_revision" not in json.loads(payload)


def test_get_asset_versions_worker_filters_across_raw_pages_and_hides_position(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    versions = [
        setup.accept_asset(
            Asset(
                id="",
                name="input",
                content=f"input-{index}",
                promptable=True,
                disclosure_view="sealed",
            )
        )
        for index in range(66)
    ]
    visible_assets = sorted(versions, key=lambda asset: (asset.content_hash, asset.id))[
        -2:
    ]
    hidden = setup.accept_asset(
        Asset(id="", name="outside", content="outside claim", promptable=True)
    )
    from aigineering.protocol.identity import contract_from_fields

    contract = contract_from_fields(
        name="version reader",
        description="",
        inputs=("input",),
        outputs=("result",),
        activation="",
        budget=2,
        tool_scope=(),
        labels=(),
        sensitive_input_policy={
            "input_asset_bindings": {
                "input": sorted(asset.id for asset in visible_assets)
            },
        },
        origin="human",
    )
    contract = setup.accept_contract(contract)
    worker = MockWorker(worker_id="version-reader")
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
            request_id="claim-version-reader", contract_id=contract.id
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

    visible = get_asset_versions(temp_sqlite_store, "input", principal, limit=2)
    out_of_scope = get_asset_versions(temp_sqlite_store, "outside", principal, limit=1)
    missing = get_asset_versions(temp_sqlite_store, "missing", principal, limit=1)
    empty_after_visible = get_asset_versions(
        temp_sqlite_store,
        "input",
        principal,
        limit=2,
        cursor=visible.data["next_cursor"],
    )

    assert visible.outcome is Outcome.COMMITTED
    assert [item["id"] for item in visible.data["entries"]] == [
        asset.id for asset in visible_assets
    ]
    assert {asset.id for asset in compute_disclosure(contract, temp_sqlite_store)} == {
        item["id"] for item in visible.data["entries"]
    }
    assert visible.data["entries"][0]["content"] == REDACTED_CONTENT
    assert visible.data["next_cursor"]
    assert visible.data.get("observed_revision") is None
    assert visible.revision is None
    assert "revision" not in visible.as_dict()
    assert empty_after_visible.outcome is Outcome.COMMITTED
    assert empty_after_visible.data["entries"] == []
    assert empty_after_visible.data["next_cursor"] == visible.data["next_cursor"]
    assert empty_after_visible.revision is None
    assert out_of_scope.outcome is Outcome.AUTH_REJECTED
    assert out_of_scope.as_dict() == missing.as_dict()
    assert hidden.id not in str(out_of_scope.as_dict())

    for changed in (
        replace(principal, worker_id="other-worker"),
        replace(principal, claim_id="other-claim"),
        replace(principal, epoch=principal.epoch + 1),
    ):
        rejected = get_asset_versions(
            temp_sqlite_store,
            "input",
            changed,
            limit=2,
            cursor=visible.data["next_cursor"],
        )
        assert rejected.outcome is Outcome.AUTH_REJECTED

    from aigineering.app.reads import _asset_version_scope, _encode_asset_version_cursor

    hidden_anchor = min(versions, key=lambda asset: (asset.content_hash, asset.id))
    hidden_cursor = _encode_asset_version_cursor(
        "input",
        (hidden_anchor.content_hash, hidden_anchor.id),
        _asset_version_scope(principal),
    )
    missing_cursor = _encode_asset_version_cursor(
        "input",
        ("f" * 64, "asset:missing"),
        _asset_version_scope(principal),
    )
    outside_cursor = _encode_asset_version_cursor(
        "input",
        (hidden.content_hash, hidden.id),
        _asset_version_scope(principal),
    )
    hidden_anchor_result = get_asset_versions(
        temp_sqlite_store, "input", principal, limit=2, cursor=hidden_cursor
    )
    absent_anchor_result = get_asset_versions(
        temp_sqlite_store, "input", principal, limit=2, cursor=missing_cursor
    )
    outside_anchor_result = get_asset_versions(
        temp_sqlite_store, "input", principal, limit=2, cursor=outside_cursor
    )
    assert hidden_anchor_result.outcome is Outcome.AUTH_REJECTED
    assert hidden_anchor_result.as_dict() == absent_anchor_result.as_dict()
    assert hidden_anchor_result.as_dict() == outside_anchor_result.as_dict()


def test_get_asset_versions_sealed_content_is_redacted(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    secret = setup.accept_asset(
        Asset(
            id="",
            name="secret-version",
            content="sealed version body",
            promptable=True,
            disclosure_view="sealed",
        )
    )

    result = get_asset_versions(
        temp_sqlite_store,
        "secret-version",
        OperatorPrincipal(setup.genesis.id),
        limit=2,
    )

    assert result.outcome is Outcome.COMMITTED
    assert result.data["entries"][0]["id"] == secret.id
    assert result.data["entries"][0]["content"] == REDACTED_CONTENT
    assert "sealed version body" not in str(result.as_dict())


def test_get_asset_versions_invalid_and_empty_cursors_do_not_reset(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    setup.accept_asset(Asset(id="", name="empty-match", content="x"))
    operator = OperatorPrincipal(setup.genesis.id)

    malformed = get_asset_versions(
        temp_sqlite_store, "empty-match", operator, limit=1, cursor="not-valid"
    )
    invalid_limit = get_asset_versions(
        temp_sqlite_store, "empty-match", operator, limit=True
    )
    first_page = get_asset_versions(
        temp_sqlite_store,
        "empty-match",
        operator,
        limit=1,
    )
    empty = get_asset_versions(
        temp_sqlite_store,
        "empty-match",
        operator,
        limit=1,
        cursor=first_page.data["next_cursor"],
    )
    out_of_range = get_asset_versions(
        temp_sqlite_store,
        "different-name",
        operator,
        limit=1,
        cursor=first_page.data["next_cursor"],
    )
    no_match = get_asset_versions(
        temp_sqlite_store,
        "no-such-name",
        operator,
        limit=1,
    )

    assert malformed.outcome is Outcome.BUSINESS_FAILURE
    assert malformed.error_code == "invalid_cursor"
    assert invalid_limit.outcome is Outcome.BUSINESS_FAILURE
    assert invalid_limit.error_code == "invalid_limit"
    assert first_page.outcome is Outcome.COMMITTED
    assert empty.outcome is Outcome.COMMITTED
    assert empty.data["entries"] == []
    assert empty.data["next_cursor"] == first_page.data["next_cursor"]
    assert out_of_range.outcome is Outcome.BUSINESS_FAILURE
    assert out_of_range.error_code == "invalid_cursor"
    assert no_match.outcome is Outcome.COMMITTED
    assert no_match.data == {
        "entries": [],
        "observed_revision": temp_sqlite_store.get_runtime_revision(),
        "next_cursor": None,
    }


def test_asset_version_store_page_uses_fixed_revision_and_rejects_bad_anchor(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    first = setup.accept_asset(Asset(id="", name="page", content="first"))
    second = setup.accept_asset(Asset(id="", name="page", content="second"))
    through = temp_sqlite_store.get_runtime_revision()
    later = setup.accept_asset(Asset(id="", name="page", content="later"))

    initial = temp_sqlite_store.get_asset_versions_page(
        "page", after=None, through_revision=through, limit=1
    )
    assert len(initial) == 1
    rest = temp_sqlite_store.get_asset_versions_page(
        "page",
        after=(initial[-1].content_hash, initial[-1].id),
        through_revision=through,
        limit=10,
    )
    assert {asset.id for asset in [*initial, *rest]} == {first.id, second.id}
    assert later.id not in {asset.id for asset in [*initial, *rest]}
    with pytest.raises(ValueError, match="outside this query"):
        temp_sqlite_store.get_asset_versions_page(
            "page",
            after=(later.content_hash, later.id),
            through_revision=through,
            limit=10,
        )


def test_paged_disclosure_filter_matches_compute_disclosure_for_name(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    input_one = setup.accept_asset(
        Asset(id="", name="input", content="input one", promptable=True)
    )
    setup.accept_asset(
        Asset(id="", name="input", content="input two", promptable=False)
    )
    setup.accept_asset(Asset(id="", name="label", content="label body"))
    allowed_behavior = setup.accept_asset(
        Asset(
            id="",
            name="behavior:allowed",
            content="behavior body",
            trust_tier="configured",
        )
    )
    blocked_behavior = setup.accept_asset(
        Asset(
            id="",
            name="behavior:blocked",
            content="untrusted behavior",
            trust_tier="untrusted",
        )
    )
    from aigineering.protocol.identity import contract_from_fields

    contract = setup.accept_contract(
        contract_from_fields(
            name="disclosure comparison",
            description="",
            inputs=("input",),
            outputs=("result",),
            activation="",
            budget=2,
            tool_scope=(),
            labels=("label", "behavior:allowed", "behavior:blocked"),
            sensitive_input_policy={"input_asset_bindings": {"input": [input_one.id]}},
            origin="human",
        )
    )
    through = temp_sqlite_store.get_runtime_revision()

    expected_ids = {
        asset.id for asset in compute_disclosure(contract, temp_sqlite_store)
    }
    paged = temp_sqlite_store.get_asset_versions_page(
        "input", after=None, through_revision=through, limit=1
    )
    filtered_ids = {asset.id for asset in disclosed_asset_candidates(contract, paged)}
    after = (paged[-1].content_hash, paged[-1].id)
    next_raw = temp_sqlite_store.get_asset_versions_page(
        "input", after=after, through_revision=through, limit=1
    )
    filtered_ids.update(
        asset.id for asset in disclosed_asset_candidates(contract, next_raw)
    )
    expected_name_ids = {
        asset.id
        for asset in compute_disclosure(contract, temp_sqlite_store)
        if asset.name == "input"
    }
    assert filtered_ids == expected_name_ids
    assert expected_ids
    label_page = temp_sqlite_store.get_asset_versions_page(
        "label", after=None, through_revision=through, limit=1
    )
    filtered_label_ids = {
        asset.id for asset in disclosed_asset_candidates(contract, label_page)
    }
    expected_label_ids = {
        asset.id
        for asset in compute_disclosure(contract, temp_sqlite_store)
        if asset.name == "label"
    }
    assert filtered_label_ids == expected_label_ids
    for label_name, expected_asset in (
        ("behavior:allowed", allowed_behavior),
        ("behavior:blocked", blocked_behavior),
    ):
        behavior_page = temp_sqlite_store.get_asset_versions_page(
            label_name, after=None, through_revision=through, limit=10
        )
        behavior_ids = {
            asset.id for asset in disclosed_asset_candidates(contract, behavior_page)
        }
        expected_behavior_ids = {
            asset.id
            for asset in compute_disclosure(contract, temp_sqlite_store)
            if asset.name == label_name
        }
        assert behavior_ids == expected_behavior_ids
        if label_name == "behavior:blocked":
            assert expected_asset.id not in behavior_ids


@pytest.mark.parametrize("version", ("v4", "v5", "v6"))
def test_context_identity_contracts_select_only_exact_context_ids(version):
    contextual = Asset(id="asset:context", name="context-name", content="context")
    same_name = Asset(id="asset:other", name="context-name", content="other")
    nonpromptable = Asset(
        id="asset:hidden",
        name="hidden-context",
        content="hidden",
        promptable=False,
    )
    contract = Contract(
        id=f"task:{version}:test",
        context_asset_ids=(contextual.id, nonpromptable.id),
        labels=("context-name",),
    )

    selected = disclosed_asset_candidates(
        contract, (contextual, same_name, nonpromptable)
    )

    assert [asset.id for asset in selected] == [contextual.id]


def test_paged_policy_covers_definitions_across_input_batches(temp_sqlite_store):
    from aigineering.protocol.identity import contract_from_fields

    setup = candidate_runtime(temp_sqlite_store)
    role_assets = [
        setup.accept_asset(Asset(id="", name=f"role-{index:02}", content=str(index)))
        for index in range(66)
    ]
    roles = tuple(f"role-{index:02}" for index in range(66))
    required = [role_assets[-1].definition_hash]
    contract = setup.accept_contract(
        contract_from_fields(
            name="paged definitions",
            description="",
            inputs=roles,
            outputs=("result",),
            activation="",
            budget=2,
            tool_scope=(),
            labels=(),
            sensitive_input_policy={"required_definition_hashes": required},
            origin="human",
        )
    )

    validate_disclosure_policy_in_pages(
        contract,
        temp_sqlite_store,
        through_revision=temp_sqlite_store.get_runtime_revision(),
        page_size=1,
    )


def test_paged_policy_does_not_fallback_after_input_binding_mismatch(
    temp_sqlite_store,
):
    from aigineering.core.input_bindings import iter_contract_input_asset_pages
    from aigineering.protocol.identity import contract_from_fields

    setup = candidate_runtime(temp_sqlite_store)
    fallback = setup.accept_asset(Asset(id="", name="input", content="fallback"))
    wrong_role = setup.accept_asset(Asset(id="", name="other", content="wrong role"))
    contract = contract_from_fields(
        name="mismatched binding",
        description="",
        inputs=("input",),
        outputs=("result",),
        activation="",
        budget=2,
        tool_scope=(),
        labels=(),
        sensitive_input_policy={"input_asset_bindings": {"input": [wrong_role.id]}},
        origin="human",
    )

    with pytest.raises(ValueError, match="name does not match"):
        list(
            iter_contract_input_asset_pages(
                contract,
                temp_sqlite_store,
                through_revision=temp_sqlite_store.get_runtime_revision(),
                page_size=1,
            )
        )
    assert fallback.id != wrong_role.id


def test_paged_policy_rejects_empty_promptable_inputs_after_full_scan(
    temp_sqlite_store,
):
    from aigineering.protocol.identity import contract_from_fields

    setup = candidate_runtime(temp_sqlite_store)
    setup.accept_asset(
        Asset(id="", name="hidden-input", content="not promptable", promptable=False)
    )
    contract = setup.accept_contract(
        contract_from_fields(
            name="empty input policy",
            description="",
            inputs=("hidden-input",),
            outputs=("result",),
            activation="",
            budget=2,
            tool_scope=(),
            labels=(),
            sensitive_input_policy={"required_trust_tier": "trusted"},
            origin="human",
        )
    )

    with pytest.raises(ValueError, match="sensitive input policy"):
        validate_disclosure_policy_in_pages(
            contract,
            temp_sqlite_store,
            through_revision=temp_sqlite_store.get_runtime_revision(),
            page_size=1,
        )


def test_paged_policy_rejects_violation_found_only_on_later_input_page(
    temp_sqlite_store,
):
    from aigineering.core.ids import hash_asset_content

    setup = candidate_runtime(temp_sqlite_store)
    initial = setup.accept_asset(
        Asset(
            id="",
            name="input",
            content="initial trusted",
            promptable=True,
            trust_tier="trusted",
        )
    )
    contract = setup.accept_contract(
        Contract(
            id="",
            name="later policy violation",
            inputs=("input",),
            outputs=("result",),
            budget=2,
            sensitive_input_policy={"required_trust_tier": "trusted"},
        )
    )
    worker = MockWorker(worker_id="policy-page-reader")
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
            request_id="claim-policy-page-reader", contract_id=contract.id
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
    good_assets = [
        setup.accept_asset(
            Asset(
                id="",
                name="input",
                content=f"trusted-{index}",
                promptable=True,
                trust_tier="trusted",
            )
        )
        for index in range(64)
    ]
    greatest_hash = max(
        [initial.content_hash, *(asset.content_hash for asset in good_assets)]
    )
    bad_content = next(
        f"later-untrusted-{index}"
        for index in range(10000)
        if hash_asset_content("input", f"later-untrusted-{index}") > greatest_hash
    )
    bad = setup.accept_asset(
        Asset(
            id="",
            name="input",
            content=bad_content,
            promptable=True,
            trust_tier="untrusted",
        )
    )
    assert bad.content_hash > greatest_hash

    result = get_asset_versions(temp_sqlite_store, "input", principal, limit=1)

    assert result.outcome is Outcome.AUTH_REJECTED
    assert result.data is None
    assert result.revision is None
    rendered = str(result.as_dict())
    assert bad.id not in rendered
    assert "untrusted" not in rendered


def test_paged_policy_verifies_incoming_claims_on_later_claim_page(
    temp_sqlite_store,
):
    from aigineering.protocol.identity import contract_from_fields

    setup = candidate_runtime(temp_sqlite_store)
    replacement = setup.accept_asset(
        Asset(id="", name="input", content="replacement input", promptable=True)
    )
    sources = [
        setup.accept_asset(
            Asset(id="", name="input", content=f"source-{index}", promptable=True)
        )
        for index in range(65)
    ]
    claim_ids = [
        create_replacement_claim(
            source.id,
            replacement.id,
            definition_hash="invalid-definition",
        ).id
        for source in sources
    ]
    valid_source_index = max(range(len(claim_ids)), key=claim_ids.__getitem__)
    for index, source in enumerate(sources):
        setup.accept_replacement_claim(
            create_replacement_claim(
                source.id,
                replacement.id,
                definition_hash=(
                    replacement.definition_hash
                    if index == valid_source_index
                    else "invalid-definition"
                ),
            )
        )
    contract = setup.accept_contract(
        contract_from_fields(
            name="incoming claims across pages",
            description="",
            inputs=("input",),
            outputs=("result",),
            activation="",
            budget=2,
            tool_scope=(),
            labels=(),
            sensitive_input_policy={
                "input_asset_bindings": {"input": [replacement.id]},
                "accepted_claim_types": ["replacement"],
            },
            origin="human",
        )
    )

    worker = MockWorker(worker_id="claims-page-reader")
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
            request_id="claim-claims-page-reader", contract_id=contract.id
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

    result = get_asset_versions(temp_sqlite_store, "input", principal, limit=1)

    assert result.outcome is Outcome.COMMITTED
    assert [item["id"] for item in result.data["entries"]] == [replacement.id]
    assert result.revision is None


def test_worker_page_keeps_one_snapshot_while_other_connection_publishes(
    temp_sqlite_store, monkeypatch
):
    from aigineering.core.sqlite_store import SQLiteStore
    from aigineering.protocol.identity import contract_from_fields

    setup = candidate_runtime(temp_sqlite_store)
    source = setup.accept_asset(
        Asset(
            id="",
            name="input",
            content="nonpromptable source",
            promptable=False,
        )
    )
    replacement = setup.accept_asset(
        Asset(id="", name="input", content="replacement", promptable=True)
    )
    setup.accept_replacement_claim(
        create_replacement_claim(
            source.id,
            replacement.id,
            definition_hash=replacement.definition_hash,
        )
    )
    contract = setup.accept_contract(
        contract_from_fields(
            name="snapshot claim reader",
            description="",
            inputs=("input",),
            outputs=("result",),
            activation="",
            budget=2,
            tool_scope=(),
            labels=(),
            sensitive_input_policy={
                "accepted_claim_types": ["replacement"],
            },
            origin="human",
        )
    )
    worker = MockWorker(worker_id="snapshot-claim-reader")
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
            request_id="claim-snapshot-reader", contract_id=contract.id
        ),
    )
    assert claimed is not None
    principal = WorkerPrincipal(
        domain_id=setup.genesis.id,
        worker_id=worker.worker_id,
        actor_id=host.actor_key.actor_id,
        key_id=host.actor_key.key_id,
        contract_id=contract.id,
        claim_id=claimed.package.claim_id,
        epoch=claimed.package.claim_epoch,
    )

    with SQLiteStore(temp_sqlite_store._db_path) as writer_store:
        writer = candidate_runtime(
            writer_store,
            genesis=setup.genesis,
            actor_key=setup.actor_key,
            signer=setup.signer,
        )
        later_asset = Asset(
            id="",
            name="input",
            content="later replacement",
            promptable=True,
        )
        original = temp_sqlite_store.get_claims_for_replacement_asset_page
        published = False
        late_asset_id = None

        def publish_after_page(asset_id, *, after_claim_id="", limit):
            nonlocal published, late_asset_id
            page = original(asset_id, after_claim_id=after_claim_id, limit=limit)
            if not published:
                published = True
                committed_later_asset = writer.accept_asset(later_asset)
                late_asset_id = committed_later_asset.id
                claim = create_replacement_claim(
                    source.id,
                    committed_later_asset.id,
                    definition_hash=committed_later_asset.definition_hash,
                )
                writer.accept_replacement_claim(claim)
            return page

        monkeypatch.setattr(
            temp_sqlite_store,
            "get_claims_for_replacement_asset_page",
            publish_after_page,
        )
        first_request = get_asset_versions(
            temp_sqlite_store, "input", principal, limit=2
        )
        assert first_request.outcome is Outcome.COMMITTED
        assert [entry["id"] for entry in first_request.data["entries"]] == [
            replacement.id
        ]
        second_request = get_asset_versions(
            temp_sqlite_store, "input", principal, limit=2
        )

    assert second_request.outcome is Outcome.COMMITTED
    assert {entry["id"] for entry in second_request.data["entries"]} == {
        replacement.id,
        late_asset_id,
    }
