"""Decode proposed Contracts and derive Asset IDs without creating facts."""

from __future__ import annotations

from typing import Any, Mapping

from aigineering.core.authority import matched_reserved_prefix
from aigineering.core.contract_admission import declaration_outputs
from aigineering.core.ids import (
    canonical_json,
    compute_content_hash,
    hash_asset_content,
)
from aigineering.protocol.candidate import CandidateProposal
from aigineering.protocol.immutability import deep_thaw
from aigineering.protocol.types import Contract


def contract_from_payload(payload: Mapping[str, Any]) -> Contract:
    value = payload.get("contract")
    if not isinstance(value, Mapping):
        raise ValueError("contract.declare requires an object payload.contract")
    data = deep_thaw(value)
    return Contract(
        id=str(data.get("id", "")),
        parent_id=data.get("parent_id"),
        name=str(data.get("name", "")),
        description=str(data.get("description", "")),
        inputs=tuple(data.get("inputs", ())),
        outputs=declaration_outputs(data.get("outputs", ())),
        activation=str(data.get("activation", "")),
        budget=int(data.get("budget", 0)),
        tool_scope=tuple(data.get("tool_scope", ())),
        labels=tuple(data.get("labels", ())),
        context_asset_ids=tuple(data.get("context_asset_ids", ())),
        worker_capabilities=tuple(data.get("worker_capabilities", ())),
        worker_pools=tuple(data.get("worker_pools", ())),
        delegation_capabilities=tuple(data.get("delegation_capabilities", ())),
        delegation_pools=tuple(data.get("delegation_pools", ())),
        origin=str(data.get("origin", "human")),
        minting_authority=tuple(data.get("minting_authority", ())),
        sensitive_input_policy=data.get("sensitive_input_policy"),
        acceptance_policy=data.get("acceptance_policy"),
    )


def proposed_asset_creator(candidate: CandidateProposal, data: Mapping) -> str:
    """Shared scalar identity input; this does not admit or project an Asset."""
    if candidate.claim_binding is not None:
        return candidate.claim_binding.contract_id
    proposed = str(data.get("created_by", ""))
    return (
        proposed
        if matched_reserved_prefix(str(data.get("name", ""))) is not None and proposed
        else candidate.actor_id
    )


def proposed_asset_identity(
    candidate: CandidateProposal,
    data: Mapping,
    creator: str,
    *,
    content_hash: str | None = None,
) -> str:
    """Calculate the existing proposal identity without creating any facts."""
    return "asset:v1:" + compute_content_hash(
        canonical_json(
            {
                "candidate_id": candidate.id,
                "candidate_signature": candidate.signature,
                "content_hash": content_hash
                if content_hash is not None
                else hash_asset_content(
                    str(data.get("name", "")), str(data.get("content", ""))
                ),
                "created_by": creator,
                "definition": data,
            }
        )
    )
