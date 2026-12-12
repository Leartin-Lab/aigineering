"""Read-only, Contract-scoped output acceptance view."""

from __future__ import annotations

from collections import defaultdict

from aigineering.core.acceptance import validate_output_shape
from aigineering.core.ids import acceptance_policy_id
from aigineering.core.output_satisfaction import (
    is_output_role_asset,
    output_asset_meets_conditions,
    selected_output_assets,
)
from aigineering.core.publication_history import validate_published_member


class ContractNotFound(LookupError):
    """No Contract with the requested identity exists in this snapshot."""


def _reviews(store, contract, policy_id):
    """Bind reviews and their derived qualification to the same committed head."""
    reviews = defaultdict(list)
    facts = store.read_task_facts(contract.id, ("asset.attested", "output.qualified"))
    heads = {}
    policy = contract.acceptance_policy or {}
    for fact in facts:
        p = fact.payload
        if p["policy_id"] != policy_id or p["contract_id"] != contract.id:
            raise ValueError("inconsistent review policy")
        if fact.record_type != "asset.attested":
            continue
        receipt = store.get_runtime_record(fact.causal_parents[0])
        if receipt is None:
            raise ValueError("missing review receipt")
        publication = store.read_candidate_publication(receipt.payload["candidate_id"])
        receipt, head = validate_published_member(
            publication, fact, allow_additional_causal_parents=True
        )
        if (
            p["verifier_actor_id"] != receipt.payload["actor_id"]
            or p["verifier_key_id"] != receipt.payload["key_id"]
            or p["verdict"] not in ("accepted", "rejected")
            or p["policy_version"] != policy["policy_version"]
            or any(
                tuple(p[key]) != tuple(policy.get(key, ()))
                for key in ("evidence_asset_ids", "rubric_asset_ids")
            )
        ):
            raise ValueError("inconsistent review witness")
        heads[fact.id] = head
        reviews[p["output_name"], p["asset_id"]].append(fact)
    qualified = {}
    for fact in facts:
        if fact.record_type != "output.qualified":
            continue
        p = fact.payload
        key = p["output_name"], p["asset_id"]
        if key in qualified or not any(
            fact.causal_parents == (attestation.id,)
            and fact.id in heads[attestation.id].payload["committed_record_ids"]
            and attestation.payload["verdict"] == "accepted"
            and tuple(p["verifier_actor_ids"])
            == (attestation.payload["verifier_actor_id"],)
            for attestation in reviews[key]
        ):
            raise ValueError("inconsistent qualification witness")
        qualified[key] = fact.id
    return reviews, qualified


def _candidate(contract, name, asset, reviews, qualification_id):
    policy = contract.acceptance_policy or {}
    shape = None
    if name in policy.get("output_shapes", {}):
        try:
            validate_output_shape(policy, name, asset.content)
            shape = True
        except ValueError:
            shape = False
    matches = output_asset_meets_conditions(contract, name, asset)
    eligible = is_output_role_asset(asset, name) and matches

    def actors(verdict):
        return sorted(
            row.payload["verifier_actor_id"]
            for row in reviews
            if row.payload["verdict"] == verdict
        )

    accepted, rejected = actors("accepted"), actors("rejected")
    if asset.signed_by in accepted + rejected:
        raise ValueError("reviewer is the producer")
    if not eligible:
        status = "ineligible"
    elif policy.get("mode") != "independent" or qualification_id:
        status = "satisfied"
    elif rejected and not accepted:
        status = "rejected"
    else:
        status = "pending"
    return {
        "asset_id": asset.id,
        "producer_actor_id": asset.signed_by,
        "matches_requirements": matches,
        "eligible": eligible,
        "shape_matches": shape,
        "status": status,
        "qualification_id": qualification_id,
        "attestation_ids": [row.id for row in reviews],
        "accepted_verifier_actor_ids": accepted,
        "rejected_verifier_actor_ids": rejected,
    }


def read_task_acceptance(store, contract_id: str) -> dict:
    """Read the caller's pinned snapshot. Only canonical selection satisfies a slot."""
    contract = store.get_contract(contract_id)
    if contract is None:
        raise ContractNotFound(contract_id)
    policy = contract.acceptance_policy or {}
    policy_id = acceptance_policy_id(policy) if policy else None
    selected = selected_output_assets(contract, store)
    reviews, qualified = _reviews(store, contract, policy_id)
    outputs = []
    for name in contract.outputs:
        candidates = [
            _candidate(
                contract,
                name,
                asset,
                reviews[name, asset.id],
                qualified.get((name, asset.id)),
            )
            for asset in store.get_assets_by_name(name)
        ]
        chosen = selected.get(name)
        if chosen:
            if not any(
                item["asset_id"] == chosen.id and item["status"] == "satisfied"
                for item in candidates
            ):
                raise ValueError("missing qualification proof")
            status = "satisfied"
        elif not candidates:
            status = "missing"
        elif any(item["status"] == "pending" for item in candidates):
            status = "pending"
        elif any(item["status"] == "rejected" for item in candidates):
            status = "rejected"
        else:
            status = "ineligible"
        outputs.append(
            {
                "output_name": name,
                "status": status,
                "asset_id": chosen.id if chosen else None,
                "policy_id": policy_id,
                "evidence_asset_ids": list(policy.get("evidence_asset_ids", ())),
                "rubric_asset_ids": list(policy.get("rubric_asset_ids", ())),
                "verifier_capabilities": list(policy.get("verifier_capabilities", ())),
                "candidates": candidates,
                "next_action": None
                if chosen
                else ("review_output" if status == "pending" else "publish_output"),
            }
        )
    return {
        "contract_id": contract.id,
        "revision": store.get_runtime_revision(),
        "mode": policy.get("mode", "mechanical"),
        "outputs": outputs,
    }
