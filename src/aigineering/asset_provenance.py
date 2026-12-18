"""Exact publication and claim evidence shared by read-only Asset views."""

from aigineering.core.acceptance import (
    validate_asset_publication,
    validate_claim_submission,
    validate_output_producer,
)
from aigineering.core.projection_context import EffectProjectionContext


def _record(store, key):
    row = store.get_runtime_record(key)
    if row is None:
        raise ValueError("missing publication witness")
    return row


def publication_rows(store, member, asset=None):
    """Read the exact action plus the external facts required by its proofs."""
    parent = _record(store, member.causal_parents[0])
    graph = asset is not None and asset.definition_hash.startswith("definition:v1:")
    receipt = _record(store, parent.causal_parents[0]) if graph else parent
    rows = {
        r.id: r
        for r in store.read_candidate_publication(receipt.payload["candidate_id"])
    }
    if graph:
        for row in store.read_asset_graph_sources(
            asset.definition_hash, asset.content_hash
        ):
            if row is None:
                raise ValueError("missing graph source")
            rows[row.id] = row
    if "claim_id" in receipt.payload:
        # grant → signed request → request receipt
        key = store.get_claim_grant_record_id(receipt.payload["claim_id"])
        for _ in range(3):
            if not key:
                break
            row = _record(store, key)
            rows[key] = row
            key = row.causal_parents[0] if row.causal_parents else None
    return tuple(rows.values())


def execution_claim(store, rows, receipt, head, asset=None, member=None):
    p = receipt.payload
    if "claim_id" not in p:
        if "contract_id" in p:
            raise ValueError("incomplete claim binding")
        return None, None
    contract = store.get_contract(p["contract_id"])
    if contract is None:
        raise ValueError("missing producer contract")
    if asset is not None:
        validate_output_producer(asset, contract, receipt, member)
    return contract, validate_claim_submission(rows, receipt, head)


def asset_production(store, asset):
    """Prove the publishing action without inferring execution from a Definition."""
    (member,) = store.read_asset_commit_facts(asset.id)
    rows = publication_rows(store, member, asset)
    receipt, head, assertion = validate_asset_publication(
        EffectProjectionContext(runtime_records=rows), asset
    )
    if assertion.record_type == "asset.definition-content.asserted":
        witness = assertion.payload["assertion"]
        # A publisher may relay a different actor's signed assertion.
        if witness.get("domain_id") != receipt.payload.get("domain_id"):
            raise ValueError("assertion disagrees with its publication")
    contract, grant = execution_claim(store, rows, receipt, head, asset, assertion)
    return receipt, contract, grant
