"""Batch verification and sensitive-input diagnostics."""

from __future__ import annotations

from typing import Any

from aigineering.core.asset_versions import (
    SLICE_DERIVATION_VERSION,
    content_slice,
)
from aigineering.core.disclosure import DisclosurePolicyError, _checked_input_assets
from aigineering.core.ids import hash_asset_content, hash_asset_definition
from aigineering.core.asset_graph_facts import asset_from_graph_values
from aigineering.core.store_capabilities import AssetReader
from aigineering.protocol.asset_graph import content_object_id
from aigineering.protocol.types import Contract, ReplacementClaim


# ---------------------------------------------------------------------------
# Batch verification over asset definitions
# ---------------------------------------------------------------------------


def _asset_identity_check(store: AssetReader, asset) -> tuple[str, str, bool]:
    if asset.definition_hash.startswith("definition:v1:"):
        expected_content = content_object_id(asset.content)
        read_graph_values = getattr(store, "read_asset_graph_values", None)
        if callable(read_graph_values):
            values = read_graph_values(asset.definition_hash, asset.content_hash)
            if values is None:
                return expected_content, asset.definition_hash, False
            definition, content = values
        else:
            definitions = {
                str(value["id"]): value for value in store.get_asset_definitions()
            }
            contents = {
                str(value["id"]): value for value in store.get_content_objects()
            }
            definition = definitions.get(asset.definition_hash)
            content = contents.get(asset.content_hash)
            if definition is None or content is None:
                return expected_content, asset.definition_hash, False
        assertions = store.get_definition_content_assertions(
            definition_id=asset.definition_hash,
            content_id=asset.content_hash,
        )
        valid = any(
            asset_from_graph_values(content, definition, assertion) == asset
            for assertion in assertions
        )
        return expected_content, asset.definition_hash, valid
    expected_content = hash_asset_content(asset.name, asset.content)
    expected_definition = hash_asset_definition(asset.name)
    return (
        expected_content,
        expected_definition,
        asset.content_hash == expected_content
        and asset.definition_hash == expected_definition,
    )


def batch_verify_definition(store: AssetReader, def_hash: str) -> dict[str, Any]:
    """Verify all content hashes under a definition hash.

    Returns
    -------
    dict with keys:
        pass_count : int
        fail_count : int
        results    : list[dict] — each has asset_id, content_hash, valid
    """
    assets = store.get_assets_by_definition(def_hash)
    results: list[dict[str, Any]] = []
    pass_count = 0
    fail_count = 0

    for asset in assets:
        expected_content, expected_def, valid = _asset_identity_check(store, asset)

        if valid:
            pass_count += 1
        else:
            fail_count += 1

        results.append(
            {
                "asset_id": asset.id,
                "content_hash": asset.content_hash,
                "expected_content_hash": expected_content,
                "definition_hash": asset.definition_hash,
                "expected_definition_hash": expected_def,
                "valid": valid,
            }
        )

    return {
        "pass_count": pass_count,
        "fail_count": fail_count,
        "results": results,
    }


# ---------------------------------------------------------------------------
# Replacement claim verification
# ---------------------------------------------------------------------------


def verify_replacement_claims(
    store: AssetReader, claims: list[ReplacementClaim]
) -> dict[str, Any]:
    """Verify replacement/equivalence and deterministic derivation claims.

    For each claim, checks that the source and replacement assets exist in the
    store and that they share the same definition hash.

    Returns
    -------
    dict with keys:
        pass_count : int
        fail_count : int
        results    : list[dict]
    """
    results: list[dict[str, Any]] = []
    pass_count = 0
    fail_count = 0

    for claim in claims:
        source = store.get_asset(claim.source_asset_id)
        replacement = store.get_asset(claim.replacement_asset_id)

        issues: list[str] = []

        if source is None:
            issues.append(f"source asset {claim.source_asset_id} not found")
        if replacement is None:
            issues.append(f"replacement asset {claim.replacement_asset_id} not found")

        verification_level = "identity"
        if source is not None and replacement is not None:
            if claim.claim_type in {"replacement", "equivalent_input"} and (
                source.definition_hash != replacement.definition_hash
            ):
                issues.append(
                    f"definition hash mismatch: "
                    f"source={source.definition_hash} vs replacement={replacement.definition_hash}"
                )
            expected_claim_definition = (
                replacement.definition_hash
                if claim.claim_type == "slice"
                else source.definition_hash
            )
            if expected_claim_definition != claim.definition_hash:
                issues.append(
                    f"claim definition_hash {claim.definition_hash} does not match "
                    f"expected definition_hash {expected_claim_definition}"
                )

            if claim.claim_type == "slice":
                verification_level = "exact_derivation"
                if claim.derivation_version != SLICE_DERIVATION_VERSION:
                    issues.append(
                        "slice claim requires derivation_version "
                        f"{SLICE_DERIVATION_VERSION!r}"
                    )
                expected_lineage = source.lineage_id or source.id
                if replacement.lineage_id != expected_lineage:
                    issues.append(
                        f"slice lineage {replacement.lineage_id!r} does not match "
                        f"source lineage {expected_lineage!r}"
                    )
                if claim.lineage_id != expected_lineage:
                    issues.append(
                        f"claim lineage {claim.lineage_id!r} does not match "
                        f"source lineage {expected_lineage!r}"
                    )
                try:
                    expected_slice = content_slice(source.content, claim.range_spec)
                except ValueError as exc:
                    issues.append(f"invalid slice range: {exc}")
                else:
                    if replacement.content != expected_slice:
                        issues.append(
                            "slice content does not equal the declared source range"
                        )

            # Verify content hashes on both assets
            for label, asset in [("source", source), ("replacement", replacement)]:
                expected, _expected_definition, valid = _asset_identity_check(
                    store, asset
                )
                if not valid:
                    issues.append(
                        f"{label} asset {asset.id} content_hash mismatch: "
                        f"stored={asset.content_hash} expected={expected}"
                    )

        valid = len(issues) == 0
        if valid:
            pass_count += 1
        else:
            fail_count += 1

        results.append(
            {
                "claim_id": claim.id,
                "claim_type": claim.claim_type,
                "source_asset_id": claim.source_asset_id,
                "replacement_asset_id": claim.replacement_asset_id,
                "valid": valid,
                "issues": issues,
                "verification_level": verification_level,
            }
        )

    return {
        "pass_count": pass_count,
        "fail_count": fail_count,
        "results": results,
    }


# ---------------------------------------------------------------------------
# Sensitive input policy
# ---------------------------------------------------------------------------


def check_sensitive_input_policy(
    contract: Contract,
    store: AssetReader,
    policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Report input disclosure violations without changing the Contract.

    An explicit policy substitutes diagnostic checks only. The Contract's
    role bindings always control which inputs are checked.
    """
    try:
        _checked_input_assets(contract, store, policy=policy)
    except DisclosurePolicyError as exc:
        return {"compliant": False, "violations": list(exc.reasons)}
    except (LookupError, TypeError, ValueError):
        return {"compliant": False, "violations": ["context_invalid"]}
    return {"compliant": True, "violations": []}
