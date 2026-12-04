"""Fresh admission proof for explicit operator-funded root successors."""

from __future__ import annotations

from collections.abc import Mapping
import re

from aigineering.core.causal_allowance import allowance_available
from aigineering.core.ids import compute_content_hash, contract_from_fields
from aigineering.core.output_satisfaction import all_outputs_satisfied
from aigineering.core.publication_history import (
    read_effect_types,
    validate_published_member,
)
from aigineering.protocol.immutability import deep_thaw
from aigineering.protocol.runtime_record import validate_runtime_record
from aigineering.protocol.types import Contract
from aigineering.protocol.wire import contract_to_dict

PURPOSE = "operator-funded-recovery"
ORIGIN = "operator-funded-recovery"
_REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")


def funded_recovery_contract(
    source: Contract, *, budget: int, request_id: str
) -> Contract:
    """Compile a bounded, deterministic root successor for one source request."""
    if isinstance(budget, bool) or not isinstance(budget, int) or budget < 1:
        raise ValueError("funded recovery budget must be a positive integer")
    if not isinstance(request_id, str) or _REQUEST_ID.fullmatch(request_id) is None:
        raise ValueError("funded recovery request_id must match [A-Za-z0-9_-]{1,64}")
    if source.parent_id is not None or source.minting_authority:
        raise ValueError("funded recovery requires a root without protected outputs")
    if (
        source.acceptance_policy is not None
        and source.acceptance_policy.get("mode") != "mechanical"
    ):
        raise ValueError("funded recovery requires mechanical output acceptance")
    source_tag = compute_content_hash(source.id)[:24]
    return contract_from_fields(
        name=f"funded-recovery-{source_tag}-{request_id}",
        description=source.description,
        inputs=source.inputs,
        outputs=source.outputs,
        activation=source.activation,
        budget=budget,
        tool_scope=source.tool_scope,
        labels=source.labels,
        worker_capabilities=source.worker_capabilities,
        worker_pools=source.worker_pools,
        delegation_capabilities=source.delegation_capabilities,
        delegation_pools=source.delegation_pools,
        origin=ORIGIN,
        parent_id=None,
        minting_authority=(),
        sensitive_input_policy=(
            dict(source.sensitive_input_policy)
            if source.sensitive_input_policy is not None
            else None
        ),
        acceptance_policy=(
            dict(source.acceptance_policy)
            if source.acceptance_policy is not None
            else None
        ),
        context_asset_ids=source.context_asset_ids,
    )


def validate_funded_recovery_candidate(store, candidate) -> None:
    """Validate a signed one-declaration funding request under the writer lock."""
    from aigineering.protocol.wire import contract_from_dict

    if candidate.claim_binding is not None:
        raise ValueError("funded recovery Candidate must be claimless")
    if tuple(effect.effect_type for effect in candidate.effects) != (
        "contract.declare",
    ):
        raise ValueError("funded recovery Candidate must contain one declaration")
    if candidate.metadata.get("purpose") != PURPOSE:
        raise ValueError("funded recovery Candidate purpose is missing or invalid")
    parents = tuple(candidate.causal_parents)
    if len(parents) != 1:
        raise ValueError("funded recovery Candidate must name exactly one source")
    payload = candidate.effects[0].payload
    if not isinstance(payload, Mapping) or set(payload) != {"contract"}:
        raise ValueError("funded recovery declaration payload is not canonical")
    declared = payload.get("contract") if isinstance(payload, Mapping) else None
    if not isinstance(declared, Mapping):
        raise ValueError("funded recovery declaration is malformed")
    target = contract_from_dict(declared)
    if deep_thaw(declared) != deep_thaw(contract_to_dict(target)):
        raise ValueError("funded recovery declaration Contract is not canonical")
    if store.get_contract(target.id) is not None:
        raise ValueError("funded recovery target Contract already exists")
    request_id = _request_id(target)
    source_id = parents[0]
    expected_key = f"funded-recovery:{source_id}:{request_id}"
    if candidate.idempotency_key != expected_key:
        raise ValueError(
            "funded recovery idempotency key differs from request identity"
        )
    source = store.get_contract(source_id)
    if source is None:
        raise ValueError("funded recovery source is missing")
    if source.parent_id is not None or source.origin not in {
        "human",
        ORIGIN,
    }:
        raise ValueError("funded recovery source is not a supported root")
    if not source.outputs:
        raise ValueError("funded recovery source has no declared business outputs")
    if source.minting_authority:
        raise ValueError("funded recovery source has protected output authority")
    acceptance = source.acceptance_policy or {"mode": "mechanical"}
    if acceptance.get("mode") != "mechanical":
        raise ValueError("funded recovery source requires mechanical acceptance")
    declarations = tuple(
        record
        for record in store.read_task_facts(source.id, ("contract.declared",))
        if record.record_type == "contract.declared"
    )
    if len(declarations) != 1:
        raise ValueError("funded recovery source declaration is missing or ambiguous")
    declaration = declarations[0]
    if deep_thaw(declaration.payload.get("contract")) != deep_thaw(
        contract_to_dict(source)
    ):
        raise ValueError("funded recovery source declaration differs from Contract")
    source_candidate = declaration.payload.get("candidate_id")
    if not isinstance(source_candidate, str) or not source_candidate:
        raise ValueError("funded recovery source declaration lacks Candidate proof")
    source_history = store.read_candidate_publication(source_candidate)
    validate_published_member(
        source_history,
        declaration,
        expected_candidate=source_candidate,
        domain_id=candidate.domain_id,
    )
    receipt = next(
        (
            record
            for record in source_history
            if record.record_type == "candidate.received"
            and record.payload.get("candidate_id") == source_candidate
        ),
        None,
    )
    if receipt is None or "contract.declare" not in read_effect_types(receipt.payload):
        raise ValueError("funded recovery source receipt does not declare a root")
    source_grants = tuple(
        row
        for row in source_history
        if row.record_type == "allowance.granted"
        and row.payload.get("contract_id") == source.id
    )
    if (
        len(source_grants) != 1
        or type(source_grants[0].payload.get("amount")) is not int
        or source_grants[0].payload.get("amount") != source.budget
        or source_grants[0].payload.get("grant_id") != f"grant:{source.id}"
        or source_grants[0].payload.get("purpose") != "root"
        or source_grants[0].payload.get("source_contract_id") != ""
        or source_grants[0].causal_parents != (receipt.id,)
    ):
        raise ValueError("funded recovery source has no canonical root grant proof")
    if all_outputs_satisfied(source, store, require_outputs=True):
        raise ValueError(
            "funded recovery source output obligation is already satisfied"
        )
    if store.read_task_facts(source.id, ("lifecycle.terminal",)):
        raise ValueError("funded recovery source is terminal")
    active_claim = store.get_claim(source.id)
    if active_claim is not None and active_claim.get("status") == "active":
        raise ValueError("funded recovery source has a live claim")
    allowance_records = store.read_task_facts(
        source.id,
        (
            "allowance.granted",
            "allowance.reserved",
            "allowance.returned",
            "allowance.extinguished",
        ),
    )
    if allowance_available(source, allowance_records) != 0:
        raise ValueError("funded recovery source still has available allowance")
    selector = getattr(store, "read_funded_recovery_receipts", None)
    if selector is None:
        raise ValueError("Store cannot prove existing funded recovery successors")
    for successor_receipt in selector(source.id):
        candidate_id = successor_receipt.payload.get("candidate_id")
        if not isinstance(candidate_id, str):
            raise ValueError("existing funded recovery receipt is malformed")
        validate_runtime_record(successor_receipt)
        if (
            successor_receipt.record_type != "candidate.received"
            or successor_receipt.payload.get("domain_id") != candidate.domain_id
            or successor_receipt.payload.get("metadata", {}).get("purpose") != PURPOSE
            or not successor_receipt.causal_parents
            or successor_receipt.causal_parents[0] != source.id
        ):
            raise ValueError("existing funded recovery receipt is inconsistent")
        receipt_effect_types = read_effect_types(successor_receipt.payload)
        history = store.read_candidate_publication(candidate_id)
        if not history:
            members_reader = getattr(
                store, "read_funded_recovery_receipt_members", None
            )
            if members_reader is None:
                raise ValueError("Store cannot prove funded recovery receipt outcome")
            attached = tuple(members_reader(successor_receipt.id))
            rejections = tuple(
                row for row in attached if row.record_type == "candidate.rejected"
            )
            if any(
                row.record_type in {"contract.declared", "allowance.granted"}
                for row in attached
            ):
                raise ValueError(
                    "funded recovery receipt has accepted declaration or grant without a head"
                )
            if not rejections:
                raise ValueError(
                    "funded recovery receipt has no committed head or verified rejection"
                )
            for rejection in rejections:
                validate_runtime_record(rejection)
                rejection_payload = rejection.payload
                receipt_has_contract = "contract_id" in successor_receipt.payload
                receipt_has_claim = "claim_id" in successor_receipt.payload
                if receipt_has_contract != receipt_has_claim:
                    raise ValueError(
                        "funded recovery receipt claim fields are incomplete"
                    )
                expected_fields = {"candidate_id", "effect_types", "reason"}
                if receipt_has_contract:
                    expected_fields.update({"contract_id", "claim_id"})
                if (
                    rejection.record_type != "candidate.rejected"
                    or rejection.causal_parents != (successor_receipt.id,)
                    or set(rejection_payload) != expected_fields
                    or rejection_payload.get("candidate_id") != candidate_id
                    or not isinstance(rejection_payload.get("reason"), str)
                    or not rejection_payload.get("reason")
                    or read_effect_types(rejection_payload) != receipt_effect_types
                    or (
                        receipt_has_contract
                        and rejection_payload.get("contract_id")
                        != successor_receipt.payload.get("contract_id")
                    )
                    or (
                        receipt_has_claim
                        and rejection_payload.get("claim_id")
                        != successor_receipt.payload.get("claim_id")
                    )
                ):
                    raise ValueError("funded recovery rejection proof is inconsistent")
            # Only an exact audited rejection with no declaration/grant leaves
            # the source's one-successor slot available.
            continue
        exact_receipts = tuple(
            row
            for row in history
            if row.record_type == "candidate.received"
            and row.payload.get("candidate_id") == candidate_id
        )
        if (
            len(exact_receipts) != 1
            or exact_receipts[0].id != successor_receipt.id
            or successor_receipt.causal_parents != (source.id,)
            or receipt_effect_types != ("contract.declare",)
        ):
            raise ValueError("existing funded recovery receipt is inconsistent")
        declarations_in_head = tuple(
            row
            for row in history
            if row.record_type == "contract.declared"
            and row.payload.get("candidate_id") == candidate_id
        )
        if len(declarations_in_head) != 1:
            raise ValueError("existing funded recovery proof is incomplete")
        validate_published_member(
            history,
            declarations_in_head[0],
            expected_candidate=candidate_id,
            expected_receipt=successor_receipt.id,
            domain_id=candidate.domain_id,
        )
        raise ValueError("source already has an accepted funded recovery successor")
    expected = funded_recovery_contract(
        source,
        budget=target.budget,
        request_id=request_id,
    )
    if deep_thaw(contract_to_dict(target)) != deep_thaw(contract_to_dict(expected)):
        raise ValueError("funded recovery target differs from canonical successor")


def _request_id(contract) -> str:
    match = re.fullmatch(
        r"funded-recovery-[0-9a-f]{24}-([A-Za-z0-9_-]{1,64})", contract.name
    )
    if match is None:
        raise ValueError("funded recovery target has no request identity")
    return match.group(1)
