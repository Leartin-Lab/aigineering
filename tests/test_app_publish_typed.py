from dataclasses import replace

import pytest

from conftest import candidate_runtime

from aigineering.app import (
    Outcome,
    publish_asset,
    publish_contract,
    publish_replacement_claim,
    publish_slice,
)
from aigineering.asset_publication import slice_publication_effects
from aigineering.core.asset_versions import create_replacement_claim, create_slice_asset
from aigineering.core.ids import contract_identity_v3
from aigineering.protocol.candidate import create_candidate_proposal
from aigineering.protocol.effect_builders import (
    asset_proposal_effect,
    contract_declaration_effect,
    replacement_claim_effect,
)
from aigineering.protocol.types import Asset, Contract


def _candidate(setup, effects, key):
    return create_candidate_proposal(
        domain_id=setup.genesis.id,
        actor_id=setup.actor_key.actor_id,
        key_id=setup.actor_key.key_id,
        effects=tuple(effects),
        signer=setup.signer,
        idempotency_key=key,
    )


def _contract(name, *, outputs=("result",), budget=2):
    contract = Contract(id="", name=name, outputs=outputs, budget=budget)
    return replace(contract, id=contract_identity_v3(contract))


def test_publish_contract_is_typed_and_exact_replay_is_idempotent(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    candidate = _candidate(
        setup,
        (contract_declaration_effect(_contract("typed contract")),),
        "typed-contract",
    )

    first = publish_contract(temp_sqlite_store, candidate)
    replay = publish_contract(temp_sqlite_store, candidate)

    assert first.outcome is Outcome.COMMITTED
    assert first.identifiers["contract_ids"]
    assert first.identifiers["receipt_id"] and first.identifiers["head_id"]
    assert first.data == {"replayed": False}
    assert replay.outcome is Outcome.COMMITTED
    assert replay.data == {"replayed": True}
    assert replay.identifiers == first.identifiers


def test_publish_asset_redacts_sealed_body_and_exact_replay(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    candidate = _candidate(
        setup,
        (
            asset_proposal_effect(
                Asset(
                    id="",
                    name="sealed-published",
                    content="private sealed publication body",
                    promptable=True,
                    disclosure_view="sealed",
                )
            ),
        ),
        "typed-sealed-asset",
    )

    first = publish_asset(temp_sqlite_store, candidate)
    replay = publish_asset(temp_sqlite_store, candidate)

    assert first.outcome is Outcome.COMMITTED
    assert first.identifiers["asset_ids"]
    assert first.identifiers["receipt_id"] and first.identifiers["head_id"]
    assert "private sealed publication body" not in str(first.as_dict())
    assert replay.outcome is Outcome.COMMITTED
    assert replay.data == {"replayed": True}
    assert replay.identifiers == first.identifiers
    assert (
        temp_sqlite_store.get_asset(first.identifiers["asset_ids"][0]).content
        == "private sealed publication body"
    )


def test_publish_slice_requires_exact_source_relation_and_replays(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    source = setup.accept_asset(
        Asset(id="", name="source", content="first\nsecond\n", promptable=True)
    )
    effects, _claim_id = slice_publication_effects(
        temp_sqlite_store, source, slice_name="source-part", range_spec="lines:1-1"
    )
    candidate = _candidate(setup, effects, "typed-slice")

    first = publish_slice(temp_sqlite_store, candidate)
    replay = publish_slice(temp_sqlite_store, candidate)

    assert first.outcome is Outcome.COMMITTED
    assert len(first.identifiers["asset_ids"]) == 1
    assert first.identifiers["receipt_id"] and first.identifiers["head_id"]
    assert replay.outcome is Outcome.COMMITTED
    assert replay.data == {"replayed": True}
    assert replay.identifiers == first.identifiers


def test_publish_replacement_claim_validates_relationship_and_replays(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    source = setup.accept_asset(
        Asset(id="", name="claim-source", content="old", promptable=True)
    )
    replacement = setup.accept_asset(
        Asset(id="", name="claim-source", content="new", promptable=True)
    )
    claim = create_replacement_claim(
        source.id,
        replacement.id,
        definition_hash=replacement.definition_hash,
        lineage_id=source.lineage_id or source.id,
    )
    candidate = _candidate(
        setup, (replacement_claim_effect(claim),), "typed-replacement-claim"
    )

    first = publish_replacement_claim(temp_sqlite_store, candidate)
    replay = publish_replacement_claim(temp_sqlite_store, candidate)

    assert first.outcome is Outcome.COMMITTED
    assert first.identifiers["claim_id"] == claim.id
    assert first.identifiers["receipt_id"] and first.identifiers["head_id"]
    assert replay.outcome is Outcome.COMMITTED
    assert replay.data == {"replayed": True}
    assert replay.identifiers == first.identifiers


@pytest.mark.parametrize(
    ("operation", "expected_effect"),
    [
        (publish_contract, "contract.declare"),
        (publish_asset, "asset.propose"),
        (publish_slice, "asset.propose"),
        (publish_replacement_claim, "asset.relate"),
    ],
)
def test_typed_publish_rejects_wrong_effect_without_submission(
    temp_sqlite_store, operation, expected_effect
):
    setup = candidate_runtime(temp_sqlite_store)
    wrong = (
        asset_proposal_effect(Asset(id="", name="wrong", content="x"))
        if expected_effect != "asset.propose"
        else contract_declaration_effect(_contract("wrong", budget=1))
    )
    candidate = _candidate(setup, (wrong,), f"wrong-{expected_effect}")
    revision = temp_sqlite_store.get_runtime_revision()

    result = operation(temp_sqlite_store, candidate)

    assert result.outcome is Outcome.BUSINESS_FAILURE
    assert result.error_code == "invalid_effects"
    assert temp_sqlite_store.get_runtime_revision() == revision


def test_publish_slice_rejects_legacy_and_mismatched_signed_relation(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    source = setup.accept_asset(
        Asset(id="", name="slice-source", content="one\ntwo\n", promptable=True)
    )
    legacy_candidate = _candidate(
        setup,
        (asset_proposal_effect(Asset(id="", name="legacy-slice", content="one\n")),),
        "legacy-slice",
    )
    sliced = create_slice_asset(source, slice_name="bad-part", range_spec="lines:1-1")
    bad_asset = replace(sliced, origin="slice_of:wrong-source:lines:1-1")
    claim = create_replacement_claim(
        source.id,
        sliced.id,
        definition_hash=sliced.definition_hash,
        claim_type="slice",
        lineage_id=source.lineage_id or source.id,
        range_spec="lines:1-1",
    )
    bad_candidate = _candidate(
        setup,
        (
            asset_proposal_effect(bad_asset),
            replacement_claim_effect(claim, replacement_effect_index=0),
        ),
        "mismatched-slice",
    )
    revision = temp_sqlite_store.get_runtime_revision()

    legacy = publish_slice(temp_sqlite_store, legacy_candidate)
    mismatch = publish_slice(temp_sqlite_store, bad_candidate)

    assert legacy.outcome is Outcome.BUSINESS_FAILURE
    assert mismatch.outcome is Outcome.BUSINESS_FAILURE
    assert temp_sqlite_store.get_runtime_revision() == revision


def test_typed_publish_preserves_auth_business_and_pending_outcomes(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    asset_candidate = _candidate(
        setup,
        (asset_proposal_effect(Asset(id="", name="pending-asset", content="kept")),),
        "pending-typed-asset",
    )
    invalid_signature = replace(asset_candidate, signature="invalid-signature")
    auth_result = publish_asset(temp_sqlite_store, invalid_signature)

    bad_contract = _candidate(
        setup,
        (
            contract_declaration_effect(
                _contract("business-invalid", outputs=(), budget=1)
            ),
        ),
        "business-invalid-contract",
    )
    business_result = publish_contract(temp_sqlite_store, bad_contract)

    class PendingRelay:
        def sync(self):
            return False

    pending_result = publish_asset(
        temp_sqlite_store, asset_candidate, collaboration=PendingRelay()
    )

    assert auth_result.outcome is Outcome.AUTH_REJECTED
    assert auth_result.identifiers["rejection_id"]
    assert business_result.outcome is Outcome.BUSINESS_FAILURE
    assert business_result.identifiers["rejection_id"]
    assert pending_result.outcome is Outcome.PENDING_RELAY
    assert pending_result.relay_pending
    assert pending_result.identifiers["candidate_id"] == asset_candidate.id
    assert pending_result.identifiers["receipt_id"]
    assert pending_result.identifiers["head_id"]
    assert temp_sqlite_store.get_asset(pending_result.identifiers["asset_ids"][0])


def test_typed_publish_unknown_error_does_not_retry(temp_sqlite_store, monkeypatch):
    import aigineering.app.operations as operations

    setup = candidate_runtime(temp_sqlite_store)
    candidate = _candidate(
        setup,
        (asset_proposal_effect(Asset(id="", name="unknown", content="body")),),
        "unknown-typed-asset",
    )

    def unknown(*_args, **_kwargs):
        raise RuntimeError("private storage failure")

    monkeypatch.setattr(operations.CandidateCommitter, "commit", unknown)
    result = publish_asset(temp_sqlite_store, candidate)

    assert result.outcome is Outcome.UNKNOWN_ERROR
    assert result.identifiers == {"candidate_id": candidate.id}
    assert "private storage failure" not in str(result.as_dict())


def test_publish_replacement_claim_rejects_missing_relation_target(temp_sqlite_store):
    setup = candidate_runtime(temp_sqlite_store)
    source = setup.accept_asset(
        Asset(id="", name="missing-target-source", content="source")
    )
    missing_claim = create_replacement_claim(
        source.id,
        "asset:missing-target",
        definition_hash="missing-definition",
    )
    candidate = _candidate(
        setup,
        (replacement_claim_effect(missing_claim),),
        "missing-replacement-target",
    )
    revision = temp_sqlite_store.get_runtime_revision()

    result = publish_replacement_claim(temp_sqlite_store, candidate)

    assert result.outcome is Outcome.BUSINESS_FAILURE
    assert result.error_code == "publication_invalid"
    assert temp_sqlite_store.get_runtime_revision() == revision
