"""Read-only provenance of one exact Asset in the caller's pinned snapshot."""

from __future__ import annotations

import json

from aigineering.business import artifacts
from aigineering.core.acceptance import (
    validate_asset_publication,
    validate_output_producer,
    validate_claim_submission,
)
from aigineering.core.asset_reads import read_assets_by_ids
from aigineering.core.disclosure import compute_disclosure, redact_for_disclosure
from aigineering.core.input_bindings import input_asset_bindings
from aigineering.core.projection_context import EffectProjectionContext
from aigineering.core.publication_history import validate_published_member
from aigineering.core.verification import verify_replacement_claims
from aigineering.core.worker_routing import WorkerRegistration
from aigineering.runtime import _build_worker_package
from aigineering.task_acceptance import read_task_acceptance


def _publication(store, member, asset=None):
    """Read the exact action plus the external facts required by its proofs."""
    parent = store.get_runtime_record(member.causal_parents[0])
    graph = asset is not None and asset.definition_hash.startswith("definition:v1:")
    receipt = store.get_runtime_record(parent.causal_parents[0]) if graph else parent
    rows = {
        r.id: r
        for r in store.read_candidate_publication(receipt.payload["candidate_id"])
    }
    if graph:
        for row in store.read_asset_graph_sources(
            asset.definition_hash, asset.content_hash
        ):
            rows[row.id] = row
    if "claim_id" in receipt.payload:
        # grant → signed request → request receipt
        key = store.get_claim_grant_record_id(receipt.payload["claim_id"])
        for _ in range(3):
            if not key:
                break
            row = store.get_runtime_record(key)
            rows[key] = row
            key = row.causal_parents[0] if row.causal_parents else None
    return tuple(rows.values())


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


def _execution(store, rows, receipt, head, asset=None, member=None):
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
    if "claim_id" not in p:
        return result
    contract = store.get_contract(p["contract_id"])
    if contract is None:
        raise ValueError("missing producer contract")
    if asset is not None:
        validate_output_producer(asset, contract, receipt, member)
    grant = validate_claim_submission(rows, receipt, head)
    result["package_id"] = grant.payload["package_id"]
    try:
        result["disclosed_assets"] = _disclosed(store, contract, grant.payload)
    except (ValueError, LookupError, TypeError):
        result["package_status"] = "unavailable"
    else:
        result["package_status"] = "verified"
    return result


def _acceptance(store, contract_id, asset):
    acceptance = read_task_acceptance(store, contract_id)
    for output in acceptance["outputs"]:
        for candidate in output["candidates"]:
            if candidate["asset_id"] != asset.id:
                continue
            reviews = []
            for key in candidate["attestation_ids"]:
                fact = store.get_runtime_record(key)
                rows = _publication(store, fact)
                receipt, head = validate_published_member(
                    rows, fact, allow_additional_causal_parents=True
                )
                reviews.append(
                    {
                        "attestation_id": key,
                        "verdict": fact.payload["verdict"],
                        "reviewer": _execution(store, rows, receipt, head),
                    }
                )
            return {
                "contract_id": contract_id,
                "mode": acceptance["mode"],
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
    (member,) = store.read_asset_commit_facts(asset.id)
    rows = _publication(store, member, asset)
    receipt, head, assertion = validate_asset_publication(
        EffectProjectionContext(runtime_records=rows), asset
    )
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
        "producer": _execution(store, rows, receipt, head, asset, assertion),
        "artifact": _artifact(store, asset),
        "slices": slices,
        "acceptance": _acceptance(store, contract_id, asset)
        if contract_id is not None
        else None,
        "semantic_support": "not_evaluated",
    }
