"""Read-only provenance of one exact Asset in the caller's pinned snapshot."""

from __future__ import annotations

import json

from aigineering.asset_provenance import (
    asset_production,
    execution_claim,
    publication_rows,
)
from aigineering.business import artifacts
from aigineering.core.asset_reads import read_assets_by_ids
from aigineering.core.disclosure import compute_disclosure, redact_for_disclosure
from aigineering.core.input_bindings import input_asset_bindings
from aigineering.core.publication_history import validate_published_member
from aigineering.core.verification import verify_replacement_claims
from aigineering.core.worker_routing import WorkerRegistration
from aigineering.runtime import _build_worker_package
from aigineering.task_acceptance import _read_acceptance


def _disclosed(store, contract, grant):
    saved = grant.get("package_context")
    if saved is None:
        # Older grants did not record the selection. Only an exact hash match
        # can establish that the current selection also fits the original.
        assets = compute_disclosure(contract, store)
        registration = store.get_worker_registration(grant["worker_id"])
        budget = contract.budget
    else:
        assets = [
            redact_for_disclosure(a)
            for a in read_assets_by_ids(store, saved["disclosed_ids"])
            if a is not None
        ]
        registration = WorkerRegistration(
            grant["worker_id"],
            profile_id=saved["profile"],
            version=saved["registration"],
        )
        budget = saved["budget"]
        if tuple(a.id for a in assets) != tuple(saved["disclosed_ids"]):
            raise ValueError("missing disclosed asset")
    package = _build_worker_package(contract, tuple(assets), (), registration, budget)
    if package.package_id != grant["package_id"]:
        raise ValueError("package mismatch")
    bindings = input_asset_bindings(contract.sensitive_input_policy)
    result = []
    for asset in assets:
        bound = bindings.get(asset.name)
        is_input = asset.name in contract.inputs and (
            bound is None or asset.id in bound
        )
        result.append(
            {
                "asset_id": asset.id,
                "name": asset.name,
                "disclosure_view": asset.disclosure_view,
                "role": "input" if is_input else "context",
                "exact_binding": is_input and bound is not None,
            }
        )
    return result


def _execution(store, receipt, contract, grant):
    p = receipt.payload
    result = {
        "actor_id": p["actor_id"],
        "candidate_id": p["candidate_id"],
        "contract_id": p.get("contract_id"),
        "claim_id": p.get("claim_id"),
        "package_id": None,
        "package_status": "unclaimed",
        "disclosed_assets": [],
    }
    if grant is None:
        return result
    result["package_id"] = grant.payload["package_id"]
    try:
        result["disclosed_assets"] = _disclosed(store, contract, grant.payload)
    except (ValueError, LookupError, TypeError):
        result["package_status"] = "unavailable"
    else:
        result["package_status"] = "verified"
    return result


def _acceptance(store, contract_id, asset, production):
    acceptance = _read_acceptance(store, contract_id, traced=(asset, production))
    for output in acceptance["outputs"]:
        for candidate in output["candidates"]:
            if candidate["asset_id"] != asset.id:
                continue
            reviews = []
            for key in candidate["attestation_ids"]:
                fact = store.get_runtime_record(key)
                rows = publication_rows(store, fact)
                receipt, head = validate_published_member(
                    rows, fact, allow_additional_causal_parents=True
                )
                reviews.append(
                    {
                        "attestation_id": key,
                        "verdict": fact.payload["verdict"],
                        "reviewer": _execution(
                            store, receipt, *execution_claim(store, rows, receipt, head)
                        ),
                    }
                )
            return {
                "contract_id": contract_id,
                "mode": acceptance["mode"],
                "domain_id": acceptance["domain_id"],
                "root_contract_id": acceptance["root_contract_id"],
                "policy_id": output["policy_id"],
                "selected": output["asset_id"] == asset.id,
                "evidence_asset_ids": output["evidence_asset_ids"],
                "rubric_asset_ids": output["rubric_asset_ids"],
                **candidate,
                "reviews": reviews,
            }
    raise ValueError("asset is not a candidate for the requested contract")


def _artifact(store, asset):
    if asset.disclosure_view != "original" or asset.tombstoned or not asset.promptable:
        return {"verification": "unavailable"}
    if asset.content_type != artifacts.MEDIA_TYPE:
        if not asset.content.lstrip().startswith("{"):
            return None
        try:
            if json.loads(asset.content).get("schema") != artifacts.SCHEMA:
                return None
        except (ValueError, RecursionError):
            return None
    try:
        graph = artifacts.lineage(asset.id, store.get_asset)
        node = next(item for item in graph["nodes"] if item["id"] == asset.id)
        result = {key: node[key] for key in ("kind", "parents", "verification")}
        if node["kind"] == "evidence":
            result["selector"] = node["metadata"]
        return result
    except (ValueError, LookupError, TypeError, RecursionError):
        return {"verification": "invalid"}


def read_asset_trace(store, asset_id: str, *, contract_id: str | None = None) -> dict:
    """Inspect the producer separately from an optional consumer of this output."""
    asset = store.get_asset(asset_id)
    if asset is None:
        raise LookupError("asset_not_found")
    production = asset_production(store, asset)
    claims = [
        c
        for c in store.get_claims_for_replacement_asset(asset.id)
        if c.claim_type == "slice"
    ]
    slices = verify_replacement_claims(store, claims)["results"]
    for edge, claim in zip(slices, claims, strict=True):
        edge.pop("issues")
        edge["range_spec"] = claim.range_spec
    return {
        "revision": store.get_runtime_revision(),
        "asset_id": asset.id,
        "name": asset.name,
        "producer": _execution(store, *production),
        "artifact": _artifact(store, asset),
        "slices": slices,
        "acceptance": _acceptance(store, contract_id, asset, production)
        if contract_id is not None
        else None,
        "semantic_support": "not_evaluated",
    }
