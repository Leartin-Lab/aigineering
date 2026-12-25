"""Pure task-contract preparation, typed rejection errors, and retry witnesses."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from aigineering.core.contract_admission import (
    declaration_outputs,
    validate_task_declaration,
)
from aigineering.core.control_plane import build_control_plane_contract
from aigineering.core.publication_history import (
    read_effect_types,
    validate_published_member,
)
from aigineering.plugins.task_semantics import retry_contract
from aigineering.protocol.immutability import deep_thaw
from aigineering.protocol.runtime_record import validate_runtime_record
from aigineering.protocol.types import Contract
from aigineering.protocol.wire import contract_to_dict


def prepare_task_contract(fields: Mapping[str, object]) -> Contract:
    """Build and validate an operator-declared Contract before opening a Store."""
    values = dict(fields)
    budget = values.get("budget", 5)
    if isinstance(budget, bool) or not isinstance(budget, int) or budget < 1:
        raise ValueError("Contract budget must be a positive integer")
    for field in ("sensitive_input_policy", "acceptance_policy"):
        value = values.get(field)
        if value is not None and not isinstance(value, dict):
            raise ValueError(f"Contract {field} must be a JSON object")

    values["outputs"] = declaration_outputs(values.get("outputs", ()))
    contract = build_control_plane_contract(**values)
    validate_task_declaration(contract)
    return contract


class RetryPublicationRejected(ValueError):
    """A retry Candidate was rejected and its exact audit result is durable."""

    def __init__(self, data: dict, revision: int) -> None:
        self.data = data
        self.revision = revision
        super().__init__("retry Candidate was rejected")


class CancelPublicationRejected(ValueError):
    """A cancellation Candidate was rejected and its exact audit result is durable."""

    def __init__(self, data: dict, revision: int) -> None:
        self.data = data
        self.revision = revision
        super().__init__(str(data.get("rejection_reason", "Candidate rejected")))


class FundedRecoveryPublicationRejected(ValueError):
    """A signed funded-recovery declaration was rejected by fresh admission."""

    def __init__(self, data: dict, revision: int) -> None:
        self.data = data
        self.revision = revision
        super().__init__(str(data.get("rejection_reason", "Candidate rejected")))


@dataclass(frozen=True)
class RetryPublicationWitness:
    """Exact read-only publication witnesses for one canonical retry edge."""

    source_contract_id: str
    target_contract_id: str
    source_declaration_id: str
    source_receipt_id: str
    source_head_id: str
    target_declaration_id: str
    target_receipt_id: str
    target_head_id: str
    candidate_id: str


@dataclass(frozen=True)
class RetryPublicationIssue:
    """Safe references for a retry-shaped publication that did not verify."""

    code: str
    target_contract_id: str | None = None
    source_contract_id: str | None = None
    record_id: str | None = None


def validate_retry_publication_relations(
    query_context, records: tuple, publication_index
) -> tuple[tuple[RetryPublicationWitness, ...], tuple[RetryPublicationIssue, ...]]:
    """Validate retry-shaped Contracts against one immutable query and index."""
    captured_records = tuple(
        record for _revision, record in query_context.runtime_records
    )
    if len(records) != len(captured_records) or any(
        supplied is not captured
        for supplied, captured in zip(records, captured_records)
    ):
        raise ValueError("retry history does not match its captured query")

    contracts_by_id: dict[str, list[Contract]] = {}
    for contract in query_context.contracts:
        contracts_by_id.setdefault(contract.id, []).append(contract)
    declarations_by_target: dict[str, list] = {}
    for record in records:
        if record.record_type != "contract.declared" or not isinstance(
            record.payload, Mapping
        ):
            continue
        declared = record.payload.get("contract")
        if isinstance(declared, Mapping):
            target_id = declared.get("id")
            if isinstance(target_id, str) and target_id:
                declarations_by_target.setdefault(target_id, []).append(record)

    candidate_ids = {
        contract.id
        for contract in query_context.contracts
        if contract.origin == "retry"
    }
    candidate_ids.update(
        target_id
        for target_id, declarations in declarations_by_target.items()
        if any(
            isinstance(record.payload.get("contract"), Mapping)
            and record.payload["contract"].get("origin") == "retry"
            for record in declarations
        )
    )

    witnesses: list[RetryPublicationWitness] = []
    issues: list[RetryPublicationIssue] = []

    def issue(
        target_id, source_id=None, record_id=None, code="retry_publication_unverified"
    ):
        if source_id is not None and len(contracts_by_id.get(source_id, ())) != 1:
            source_id = None
        issues.append(
            RetryPublicationIssue(
                code=code,
                target_contract_id=target_id,
                source_contract_id=source_id,
                record_id=record_id,
            )
        )

    publication_cache: dict[tuple[str, bool], tuple] = {}

    def published_declaration(contract, *, require_sole_declaration=False):
        cache_key = (contract.id, require_sole_declaration)
        cached = publication_cache.get(cache_key)
        if cached is not None:
            return cached
        matches = declarations_by_target.get(contract.id, ())
        if len(matches) != 1:
            raise ValueError("declaration missing or ambiguous")
        declaration = matches[0]
        if deep_thaw(declaration.payload.get("contract")) != deep_thaw(
            contract_to_dict(contract)
        ):
            raise ValueError("declaration differs from materialized Contract")
        receipt, head = validate_published_member(
            records,
            declaration,
            domain_id=query_context.domain_id,
            record_index=publication_index,
        )
        effect_types = read_effect_types(receipt.payload)
        if require_sole_declaration and effect_types != ("contract.declare",):
            raise ValueError("publication receipt has an unexpected effect")
        cached = (declaration, receipt, head)
        publication_cache[cache_key] = cached
        return cached

    def exact_known_retry_source(target_id, declaration):
        try:
            validate_runtime_record(declaration)
            declared = declaration.payload.get("contract")
            if (
                not isinstance(declared, Mapping)
                or declared.get("id") != target_id
                or declared.get("origin") != "retry"
            ):
                return None
            declaration_candidate = declaration.payload.get("candidate_id")
            receipt_ids = tuple(declaration.causal_parents)
            if not isinstance(declaration_candidate, str) or len(receipt_ids) != 1:
                return None
            receipt_rows = publication_index.by_id.get(receipt_ids[0], ())
            if len(receipt_rows) != 1:
                return None
            receipt = receipt_rows[0]
            validate_runtime_record(receipt)
            if (
                receipt.record_type != "candidate.received"
                or not isinstance(receipt.payload, Mapping)
                or receipt.payload.get("domain_id") != query_context.domain_id
                or receipt.payload.get("candidate_id") != declaration_candidate
            ):
                return None
            source_ids = tuple(receipt.causal_parents)
            if len(source_ids) == 1 and isinstance(source_ids[0], str):
                return source_ids[0]
        except (KeyError, TypeError, ValueError, RuntimeError, AttributeError):
            return None
        return None

    for target_id in sorted(candidate_ids):
        target_matches = contracts_by_id.get(target_id, ())
        if len(target_matches) != 1:
            declarations = declarations_by_target.get(target_id, ())
            issue(target_id, record_id=declarations[0].id if declarations else None)
            continue
        target = target_matches[0]
        declarations = declarations_by_target.get(target_id, ())
        if len(declarations) != 1:
            issue(target_id, record_id=declarations[0].id if declarations else None)
            continue
        target_declaration = declarations[0]
        source_id = exact_known_retry_source(target_id, target_declaration)
        try:
            if target.origin != "retry":
                raise ValueError("materialized Contract is not a retry")
            target_declaration, target_receipt, target_head = published_declaration(
                target, require_sole_declaration=True
            )
            source_parents = tuple(target_receipt.causal_parents)
            if len(source_parents) != 1 or not isinstance(source_parents[0], str):
                raise ValueError("retry Candidate has no exact source parent")
            source_id = source_parents[0]
            source_matches = contracts_by_id.get(source_id, ())
            if len(source_matches) != 1:
                raise ValueError("retry source Contract is missing or ambiguous")
            source = source_matches[0]
            source_declaration, source_receipt, source_head = published_declaration(
                source
            )
            expected = retry_contract(source)
            expected_fields = deep_thaw(contract_to_dict(expected))
            if (
                expected.id != target.id
                or deep_thaw(contract_to_dict(target)) != expected_fields
                or deep_thaw(target_declaration.payload.get("contract"))
                != expected_fields
            ):
                raise ValueError("retry Contract differs from canonical successor")
            candidate_id = target_receipt.payload.get("candidate_id")
            if not isinstance(candidate_id, str) or not candidate_id:
                raise ValueError("retry receipt has no Candidate identity")
            witnesses.append(
                RetryPublicationWitness(
                    source_contract_id=source.id,
                    target_contract_id=target.id,
                    source_declaration_id=source_declaration.id,
                    source_receipt_id=source_receipt.id,
                    source_head_id=source_head.id,
                    target_declaration_id=target_declaration.id,
                    target_receipt_id=target_receipt.id,
                    target_head_id=target_head.id,
                    candidate_id=candidate_id,
                )
            )
        except (KeyError, TypeError, ValueError, RuntimeError, AttributeError):
            issue(
                target_id,
                source_id,
                target_declaration.id if target_declaration is not None else None,
            )

    record_by_id: dict[str, list] = {}
    for record in records:
        if isinstance(record.id, str):
            record_by_id.setdefault(record.id, []).append(record)
    for rejection in records:
        if rejection.record_type != "candidate.rejected" or not isinstance(
            rejection.payload, Mapping
        ):
            continue
        try:
            validate_runtime_record(rejection)
            if read_effect_types(rejection.payload) != ("contract.declare",):
                continue
            receipt_ids = tuple(rejection.causal_parents)
            if len(receipt_ids) != 1:
                continue
            receipts = record_by_id.get(receipt_ids[0], ())
            if len(receipts) != 1:
                continue
            receipt = receipts[0]
            validate_runtime_record(receipt)
            if (
                receipt.record_type != "candidate.received"
                or not isinstance(receipt.payload, Mapping)
                or receipt.payload.get("domain_id") != query_context.domain_id
                or read_effect_types(receipt.payload) != ("contract.declare",)
                or tuple(rejection.causal_parents) != (receipt.id,)
                or receipt.payload.get("candidate_id")
                != rejection.payload.get("candidate_id")
            ):
                continue
            source_parents = tuple(receipt.causal_parents)
            if len(source_parents) != 1 or source_parents[0] not in contracts_by_id:
                continue
            source_matches = contracts_by_id[source_parents[0]]
            if len(source_matches) != 1:
                continue
            published_declaration(source_matches[0])
        except (KeyError, TypeError, ValueError, RuntimeError, AttributeError):
            continue
        issues.append(
            RetryPublicationIssue(
                code="declaration_candidate_rejected_unverified",
                source_contract_id=source_parents[0],
                record_id=rejection.id,
            )
        )

    return tuple(witnesses), tuple(issues)
