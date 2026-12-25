"""Disclosure function — determines what assets to reveal to a worker."""

from __future__ import annotations

from dataclasses import replace
from collections.abc import Mapping

from aigineering.core.asset_reads import read_assets_by_ids
from aigineering.core.input_bindings import (
    input_asset_bindings,
    iter_contract_input_asset_pages,
    read_contract_input_assets,
)
from aigineering.core.labels import BEHAVIOR_LABEL_PREFIX, is_behavior_asset_allowed
from aigineering.core.store_capabilities import AssetReader
from aigineering.core.trust_policy import TrustPolicy
from aigineering.protocol.types import Asset, Contract

REDACTED_CONTENT = "[redacted]"


class DisclosurePolicyError(ValueError):
    """Raised before claim when sensitive inputs are not worker-disclosable."""

    def __init__(self, contract_id: str, reasons: list[str]) -> None:
        self.contract_id = contract_id
        self.reasons = tuple(reasons)
        super().__init__(
            f"contract {contract_id!r} disclosure policy rejected: "
            + "; ".join(reasons)
        )


def redact_for_disclosure(asset: Asset) -> Asset:
    """Return a redacted copy of *asset* when its disclosure_view is not 'original'.

    The returned copy has ``content == REDACTED_CONTENT`` but preserves
    the original ``id``, ``content_hash``, and ``signature`` — they identify
    the stored asset, not the disclosure view.
    """
    if asset.disclosure_view == "original":
        return asset
    return replace(asset, content=REDACTED_CONTENT)


def compute_disclosure(contract: Contract, store: AssetReader) -> list[Asset]:
    result = _checked_input_assets(contract, store)
    seen = {asset.id for asset in result}

    if contract.id.startswith(("task:v4:", "task:v5:", "task:v6:")):
        label_assets = tuple(
            asset
            for asset in read_assets_by_ids(store, contract.context_asset_ids)
            if asset is not None
        )
    else:
        # Historical v3 Contracts retain their original name-resolved behavior.
        label_assets = tuple(
            asset
            for label_name in contract.labels
            for asset in store.get_assets_by_name(label_name)
        )
    for asset in label_assets:
        if asset.name.startswith(BEHAVIOR_LABEL_PREFIX):
            if not is_behavior_asset_allowed(asset):
                continue
        if not asset.promptable:
            continue
        if asset.id not in seen:
            seen.add(asset.id)
            result.append(asset)

    return [redact_for_disclosure(asset) for asset in result]


def validate_disclosure_policy_in_pages(
    contract: Contract,
    store: AssetReader,
    *,
    through_revision: int,
    page_size: int,
) -> None:
    """Validate the complete sensitive-input policy without retaining all inputs."""
    policy = contract.sensitive_input_policy
    if not policy:
        return
    if not isinstance(policy, Mapping):
        raise ValueError("sensitive_input_policy must be an object")

    rejected = False
    try:
        trust_policy = TrustPolicy.from_config(dict(policy))
    except ValueError:
        trust_policy = None
        rejected = True
    else:
        rejected = not trust_policy.evaluate([], contract).accepted

    required_defs = set(policy.get("required_definition_hashes", ()))
    observed_required_defs: set[str] = set()
    accepted_claim_types = set(policy.get("accepted_claim_types", ()))
    from aigineering.protocol.types import ReplacementClaim

    unknown_claim_types = accepted_claim_types - ReplacementClaim._VALID_CLAIM_TYPES
    if unknown_claim_types:
        rejected = True

    has_promptable_inputs = False
    for batch in iter_contract_input_asset_pages(
        contract,
        store,
        through_revision=through_revision,
        page_size=page_size,
    ):
        input_assets = tuple(asset for asset in batch if asset.promptable)
        if not input_assets:
            continue
        has_promptable_inputs = True
        if trust_policy is not None:
            decision = trust_policy.evaluate(list(input_assets))
            if not decision.accepted:
                rejected = True
        observed_required_defs.update(
            asset.definition_hash
            for asset in input_assets
            if asset.definition_hash in required_defs
        )
        if accepted_claim_types and not unknown_claim_types:
            for asset in input_assets:
                if not _has_verified_incoming_claims(
                    store, asset, accepted_claim_types, page_size
                ):
                    rejected = True

    if required_defs - observed_required_defs:
        rejected = True
    if not has_promptable_inputs and any(
        key in policy
        for key in (
            "minimum_trust_tier",
            "required_trust_tier",
            "allowed_signers",
            "required_signer",
            "required_definition_hashes",
            "accepted_claim_types",
        )
    ):
        rejected = True

    if rejected:
        raise DisclosurePolicyError(contract.id, ["sensitive input policy rejected"])


def _has_verified_incoming_claims(store, asset, accepted_claim_types, page_size):
    from aigineering.core.verification import verify_replacement_claims

    after_claim_id = ""
    while True:
        claims = store.get_claims_for_replacement_asset_page(
            asset.id,
            after_claim_id=after_claim_id,
            limit=page_size,
        )
        if not claims:
            return False
        accepted = [
            claim for claim in claims if claim.claim_type in accepted_claim_types
        ]
        if accepted:
            verification = verify_replacement_claims(store, accepted)
            if any(result["valid"] for result in verification["results"]):
                return True
        if len(claims) < page_size:
            return False
        after_claim_id = claims[-1].id


def disclosed_asset_candidates(contract: Contract, assets) -> tuple[Asset, ...]:
    """Filter one raw Asset page using canonical Contract input/context rules."""
    bindings = input_asset_bindings(contract.sensitive_input_policy)
    input_roles = set(contract.inputs)
    if contract.id.startswith(("task:v4:", "task:v5:", "task:v6:")):
        label_ids = set(contract.context_asset_ids)
        label_names: set[str] = set()
    else:
        label_ids = set()
        label_names = set(contract.labels)

    selected: list[Asset] = []
    for asset in assets:
        if not asset.promptable:
            continue
        bound_ids = bindings.get(asset.name)
        is_input = asset.name in input_roles and (
            bound_ids is None or asset.id in bound_ids
        )
        is_label = asset.id in label_ids or asset.name in label_names
        if is_label and asset.name.startswith(BEHAVIOR_LABEL_PREFIX):
            is_label = is_behavior_asset_allowed(asset)
        if is_input or is_label:
            selected.append(asset)
    return tuple(selected)


def disclosure_blocker(contract: Contract, store: AssetReader) -> str | None:
    """Return a safe stable reason when canonical input disclosure is blocked."""
    if not contract.sensitive_input_policy:
        return None
    try:
        _checked_input_assets(contract, store)
    except DisclosurePolicyError:
        return "disclosure_rejected"
    except (LookupError, TypeError, ValueError):
        return "context_invalid"
    return None


def _checked_input_assets(
    contract: Contract, store: AssetReader, *, policy: Mapping | None = None
) -> list[Asset]:
    """Check promptable inputs before adding label context.

    A diagnostic policy can change the checks. Selection always uses the
    original Contract, including its exact bindings.
    """
    seen: set[str] = set()
    input_assets: list[Asset] = []
    for asset in read_contract_input_assets(contract, store):
        if asset.promptable and asset.id not in seen:
            seen.add(asset.id)
            input_assets.append(asset)
    if policy is None:
        policy = contract.sensitive_input_policy
    if not isinstance(policy, Mapping) or not policy:
        return input_assets

    reasons: list[str] = []
    try:
        decision = TrustPolicy.from_config(dict(policy)).evaluate(
            input_assets, contract
        )
    except ValueError as exc:
        reasons.append(str(exc))
    else:
        reasons.extend(sorted(decision.reasons))

    required_defs = set(policy.get("required_definition_hashes", ()))
    observed_defs = {asset.definition_hash for asset in input_assets}
    for definition_hash in sorted(required_defs - observed_defs):
        reasons.append(
            f"required definition hash {definition_hash!r} is not among disclosed inputs"
        )

    accepted_claim_types = set(policy.get("accepted_claim_types", ()))
    if accepted_claim_types:
        from aigineering.core.verification import verify_replacement_claims
        from aigineering.protocol.types import ReplacementClaim

        unknown = accepted_claim_types - ReplacementClaim._VALID_CLAIM_TYPES
        for claim_type in sorted(unknown):
            reasons.append(f"accepted claim type {claim_type!r} is invalid")
        for asset in input_assets:
            claims = [
                claim
                for claim in store.get_claims_for_replacement_asset(asset.id)
                if claim.claim_type in accepted_claim_types
            ]
            verification = verify_replacement_claims(store, claims)
            if not any(item["valid"] for item in verification["results"]):
                reasons.append(
                    f"input asset {asset.id!r} has no verified incoming claim "
                    f"of type {sorted(accepted_claim_types)}"
                )

    if input_assets == [] and any(
        key in policy
        for key in (
            "minimum_trust_tier",
            "required_trust_tier",
            "allowed_signers",
            "required_signer",
            "required_definition_hashes",
            "accepted_claim_types",
        )
    ):
        reasons.append("sensitive input policy has no matching input assets")

    if reasons:
        raise DisclosurePolicyError(contract.id, reasons)
    return input_assets
