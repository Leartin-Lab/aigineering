"""Shared application task views derived from immutable runtime facts."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Mapping, Sequence
from copy import deepcopy
from functools import cache

from aigineering.core.runtime_projection import (
    ContractView,
    RuntimeProjection,
)
from aigineering.core.disclosure import disclosure_blocker
from aigineering.core.projection_store_view import ProjectionStoreView
from aigineering.core.lifecycle_facts import TERMINAL_EVENTS
from aigineering.core.store import require_operational_store
from aigineering.core.acceptance import validate_asset_publication
from aigineering.core.contract_admission import validate_acceptance_policy
from aigineering.core.output_satisfaction import (
    all_outputs_satisfied,
    output_asset_meets_conditions,
    is_output_role_asset,
    selected_output_assets,
)
from aigineering.core.publication_history import (
    index_published_records,
    validate_published_member,
)
from aigineering.core.worker_routing import eligible_workers
from aigineering.core.claim_assignments import (
    ASSIGNMENT_FACT,
    assignment_context_from_projection,
    assignment_head,
)
from aigineering.core.projection_context import load_effect_projection_context
from aigineering.plugins.task_priority import PRIORITY_FACT, priority_histories
from aigineering.protocol.immutability import deep_thaw
from aigineering.protocol.types import Contract, TraceEntry
from aigineering.protocol.wire import contract_to_dict
from aigineering.plugins.task_semantics import method_payload


_FAILURE_STATES = {"failed", "cancelled", "unreachable", "stalled"}
_FINAL_STATES = {"completed", "failed", "cancelled", "unreachable"}


def _children_index(contracts):
    children = defaultdict(list)
    for contract in contracts:
        children[contract.parent_id].append(contract)
    return children


def contract_tree_ids(contracts: Sequence[Contract], root_contract_id: str) -> set[str]:
    """Select an immutable root and descendants from a captured collection."""
    children = _children_index(contracts)
    root = next((item for item in contracts if item.id == root_contract_id), None)
    return {item.id for item in _walk_contract_tree(root, children.__getitem__)}


def read_contract_tree(store, root_contract_id: str) -> list[Contract]:
    """Read one root and its descendants from the Store's parent index."""
    with store.read_transaction():
        return list(
            _walk_contract_tree(
                store.get_contract(root_contract_id), store.get_child_contracts
            )
        )


def _walk_contract_tree(root, get_children):
    pending = [root] if root is not None else []
    seen = set()
    while pending:
        contract = pending.pop()
        if contract.id in seen:
            continue
        seen.add(contract.id)
        yield contract
        pending.extend(get_children(contract.id))


def task_priority_histories(projection_context, contract_ids) -> dict[str, tuple]:
    """Read strict priority histories, defaulting only fact-free tasks to zero.

    This is a presentation compatibility rule for legacy materialized
    Contracts. Once a priority fact exists, the plugin's complete provenance
    and declaration validation remains mandatory.
    """
    requested = tuple(contract_ids)
    if any(not isinstance(item, str) or not item for item in requested):
        raise ValueError("contract_ids must contain non-empty IDs")
    if len(requested) != len(set(requested)):
        raise ValueError("contract_ids must not contain duplicates")
    fact_contract_ids = {
        record.payload.get("contract_id")
        for record in projection_context.runtime_records
        if record.record_type == PRIORITY_FACT
    }
    strict_ids = tuple(item for item in requested if item in fact_contract_ids)
    histories = priority_histories(projection_context, strict_ids)
    return {contract_id: histories.get(contract_id, ()) for contract_id in requested}


def project_task_status(
    contract: Contract,
    store,
    *,
    check_integrity: bool = False,
    projection_context=None,
    priority_facts=None,
    query_context=None,
) -> dict:
    """Return a JSON-serializable task status projection.

    This is a read-only view over durable contracts, assets, and trace records.
    It is intentionally not runtime truth; it is the agent-facing projection
    used by ``aig task status``, ``wait``, and ``audit``.
    """
    store = require_operational_store(store)
    original_store = store
    proof_tree_ids = None
    if query_context is not None:
        query_context.require_match(store, projection_context=projection_context)
        if query_context.get_contract(contract.id) != contract:
            raise ValueError("task-view Contract does not belong to its query snapshot")
        store = query_context
    entries = _trace_entries(store, contract.id)
    projection = (
        query_context.runtime_projection
        if query_context is not None
        else RuntimeProjection(
            store, store, runtime_records=tuple(store.scan_runtime_records())
        )
    )
    view = projection.contract_view(contract)
    attempt_outcome = _latest_attempt_outcome(store, contract.id)
    if query_context is not None:
        projection_context = query_context.effect_projection
        contracts = query_context.contracts
        get_children = query_context.get_child_contracts
    else:
        if projection_context is None:
            projection_context = load_effect_projection_context(store)
            contracts = projection_context.contracts
        else:
            # An explicitly supplied proof context need not include the live tree.
            contracts = store.get_all_contracts()
            proof_children = _children_index(projection_context.contracts)
            proof_tree_ids = {
                item.id
                for item in _walk_contract_tree(contract, proof_children.__getitem__)
            }
        get_children = _children_index(contracts).__getitem__
    assignment_fact = None
    if query_context is None or query_context.read_task_facts(
        contract.id, (ASSIGNMENT_FACT,)
    ):
        assignment_fact = assignment_head(
            assignment_context_from_projection(projection_context),
            contract_id=contract.id,
        )
    effective_worker = (
        assignment_fact
        if assignment_fact is not None and assignment_fact.payload["worker_id"]
        else None
    )
    if priority_facts is None and (
        query_context is None
        or query_context.read_task_facts(contract.id, (PRIORITY_FACT,))
    ):
        priority_facts = task_priority_histories(projection_context, (contract.id,))[
            contract.id
        ]
    priority_fact = priority_facts[-1] if priority_facts else None
    rejections = [
        fragment
        for entry in entries
        for fragment in tuple(entry.rejected_fragments or ())
    ]
    usage = [
        deep_thaw(entry.usage_metadata)
        for entry in entries
        if entry.usage_metadata is not None
    ]

    outputs_satisfied = view.outputs_satisfied
    status = _status_from_facts(contract, store, view, attempt_outcome)
    output_assets = (
        {
            name: asset.id
            for name, asset in selected_output_assets(contract, store).items()
        }
        if status == "completed"
        else _output_assets(contract, store)
    )
    qualification_pending_outputs = (
        _submitted_independent_output_assets(contract, store, projection_context)
        if status not in _FAILURE_STATES and status != "completed"
        else {}
    )
    qualification_pending = bool(qualification_pending_outputs)
    disclosure_reason = None
    if (
        status == "ready"
        and not qualification_pending
        and contract.sensitive_input_policy
    ):
        disclosure_store = (
            query_context.disclosure_store if query_context is not None else store
        )
        disclosure_reason = disclosure_blocker(contract, disclosure_store)
        if disclosure_reason is not None:
            status = "blocked"
    # Preserve breadth-first detail order and reuse each view for risk reporting.
    states = {contract.id: (contract, view, status)}
    pending = [contract]
    for parent in pending:
        for child in get_children(parent.id):
            if child.id in states:
                continue
            child_view = projection.contract_view(child)
            child_status = _status_from_facts(
                child, store, child_view, _latest_attempt_outcome(store, child.id)
            )
            states[child.id] = (child, child_view, child_status)
            pending.append(child)

    recovery_map = recovery_successor_map(
        store,
        contracts,
        source_contract_ids={contract.id} if status in _FINAL_STATES else set(states),
    )
    recoveries = recovery_map.get(contract.id, [])
    failure_details = _failure_details(contract, store, states, get_children)
    reported_failures, reported_failures_truncated = _reported_method_failures(
        states.keys() if proof_tree_ids is None else proof_tree_ids,
        projection_context,
        query_context=query_context,
    )
    failure_details.extend(reported_failures)
    blockers = list(view.blockers)
    if disclosure_reason is not None:
        blockers.append(disclosure_reason)
    if qualification_pending and "qualification:independent_acceptance" not in blockers:
        blockers.append("qualification:independent_acceptance")
    if status not in _FINAL_STATES:
        blockers.extend(
            f"descendant_{item['status']}:{item['contract_id']}"
            for item in failure_details
            if isinstance(item.get("status"), str)
            and item.get("contract_id") != contract.id
        )
    risks = _silent_failure_risks(
        contract, store, status, view, bool(recoveries), qualification_pending
    )
    if status not in _FINAL_STATES:
        risks.extend(
            _descendant_failure_risks(
                contract, store, states, get_children, recovery_map, projection_context
            )
        )
    result = {
        "contract_id": contract.id,
        "name": contract.name,
        "status": status,
        "terminal": status in TERMINAL_EVENTS or status == "completed",
        "ok": status == "completed",
        "outputs_satisfied": outputs_satisfied,
        "blockers": blockers,
        "budget_remaining": view.budget_remaining,
        "projection_hash": view.projection_hash,
        "outputs": output_assets,
        "qualification_pending_outputs": qualification_pending_outputs,
        "silent_failure_risks": risks,
        "rejection_count": len(rejections),
        "rejections": rejections,
        "recovery_count": len(recoveries),
        "recoveries": recoveries,
        "trace_event_count": len(entries),
        "token_usage": usage,
        "failure_details": failure_details,
        "reported_failure_candidates_truncated": reported_failures_truncated,
        "historical_assignment": (
            {
                "assignment_id": assignment_fact.id,
                "worker_id": (
                    str(effective_worker.payload["worker_id"])
                    if effective_worker is not None
                    else None
                ),
            }
            if assignment_fact is not None
            else None
        ),
        "historical_priority": (
            int(priority_fact.payload["priority"]) if priority_fact is not None else 0
        ),
        "historical_priority_fact_id": priority_fact.id
        if priority_fact is not None
        else None,
    }
    if check_integrity:
        from aigineering.core.integrity import check_store_integrity

        result["integrity"] = check_store_integrity(original_store)
        result["ok"] = result["ok"] and result["integrity"]["consistent"]
    return result


def _trace_entries(store, contract_id: str) -> list[TraceEntry]:
    return list(store.get_by_contract(contract_id))


def recovery_successor_ids(
    contract: Contract, store, *, contracts: Sequence[Contract] | None = None
) -> list[str]:
    """Resolve recovery successors through durable identity relations only."""
    return recovery_successor_map(
        store, contracts, source_contract_ids={contract.id}
    ).get(contract.id, [])


def recovery_successor_map(
    store,
    contracts: Sequence[Contract] | None = None,
    *,
    source_contract_ids: set[str] | None = None,
) -> dict[str, list[str]]:
    """Build exact failed-task to recovery relations from durable identities."""
    contracts = contracts if contracts is not None else store.get_all_contracts()
    recoveries = [item for item in contracts if item.origin == "recovery"]
    if not recoveries:
        return {}
    contract_ids = {item.id for item in contracts}
    recovery_ids = {item.id for item in recoveries}
    successors: dict[str, set[str]] = {}
    for item in recoveries:
        if item.parent_id in contract_ids:
            successors.setdefault(item.parent_id, set()).add(item.id)
        context_ids = {
            name.removeprefix("_fail_context_")
            for name in item.inputs
            if name.startswith("_fail_context_")
        }
        try:
            description = json.loads(item.description)
        except (RecursionError, TypeError, json.JSONDecodeError):
            description = None
        reference_ids = set(context_ids)
        if isinstance(description, dict):
            described_id = description.get("failed_contract_id")
            if isinstance(described_id, str):
                reference_ids.add(described_id)
        if len(reference_ids) == 1:
            failed_id = next(iter(reference_ids))
            if failed_id in contract_ids:
                successors.setdefault(failed_id, set()).add(item.id)

    related_events = {"recovery_scheduled", "method_recovery_scheduled", "failed"}
    for contract in contracts:
        if source_contract_ids is not None and contract.id not in source_contract_ids:
            continue
        for entry in _trace_entries(store, contract.id):
            if (
                entry.event_type in related_events
                and entry.relation_target in recovery_ids
            ):
                successors.setdefault(contract.id, set()).add(entry.relation_target)
    return {
        contract_id: sorted(recovery_ids)
        for contract_id, recovery_ids in successors.items()
    }


def _latest_attempt_outcome(store, contract_id: str) -> str:
    attempts = store.read_task_facts(contract_id, ("attempt.closed",))
    return str(attempts[-1].payload.get("outcome", "")) if attempts else ""


def _output_assets(contract: Contract, store) -> dict[str, str]:
    qualified: dict[str, set[str]] = {}
    if (contract.acceptance_policy or {}).get("mode") == "independent":
        for record in store.read_task_facts(contract.id, ("output.qualified",)):
            if record.payload.get("contract_id") == contract.id:
                qualified.setdefault(
                    str(record.payload.get("output_name", "")), set()
                ).add(str(record.payload.get("asset_id", "")))
    outputs: dict[str, str] = {}
    for name in contract.outputs:
        matches = [
            asset
            for asset in store.get_assets_by_name(name)
            if is_output_role_asset(asset, name)
            and output_asset_meets_conditions(contract, name, asset)
            and (not qualified.get(name) or asset.id in qualified[name])
        ]
        if matches:
            outputs[name] = matches[-1].id
    return outputs


def _status_from_facts(
    contract: Contract,
    store,
    view: ContractView,
    attempt_outcome: str,
) -> str:
    if view.terminal == "conflict":
        return "stalled"
    if view.terminal is not None:
        return "completed" if view.terminal == "complete" else view.terminal
    if view.outputs_satisfied:
        return "completed"
    if attempt_outcome == "expanded":
        return "expanded"
    if view.claim_status == "active":
        return "claimed"
    if view.claim_status == "submitted" and attempt_outcome != "failed":
        return "submitted"
    if not view.inputs_satisfied or not view.activation_satisfied:
        return "blocked"
    if view.budget_remaining <= 0:
        return "stalled"
    if contract.worker_capabilities or contract.worker_pools:
        if not eligible_workers(contract, store.get_worker_registrations()):
            return "blocked_capability"
    return "ready"


def _silent_failure_risks(
    contract: Contract,
    store,
    status: str,
    view: ContractView,
    has_active_recovery: bool,
    qualification_pending: bool,
) -> list[dict[str, str]]:
    if status in _FAILURE_STATES or status == "completed":
        return []
    risks: list[dict[str, str]] = []
    if "invalid_activation" in view.blockers:
        risks.append(
            {
                "code": "invalid_activation",
                "message": "task activation expression is not valid executable syntax",
            }
        )
    if (
        contract.outputs
        and not view.outputs_satisfied
        and view.budget_remaining <= 0
        and not _has_unfinished_descendant(contract, store)
    ):
        risks.append(
            {
                "code": "budget_exhausted",
                "message": "budget is exhausted before declared outputs are satisfied",
            }
        )
    if status == "submitted" and not has_active_recovery and not qualification_pending:
        risks.append(
            {
                "code": "submitted_without_recovery",
                "message": "task has worker projection but no terminal event or active recovery",
            }
        )
    if status == "blocked_capability":
        risks.append(
            {
                "code": "blocked_capability",
                "message": "no registered worker currently satisfies routing constraints",
            }
        )
    return risks


def _submitted_independent_output_assets(
    contract: Contract, store, projection_context=None
) -> dict[str, str]:
    """Return exact eligible output Assets awaiting independent qualification."""
    policy = contract.acceptance_policy
    if policy is None or policy.get("mode") != "independent" or not contract.outputs:
        return {}
    try:
        validate_acceptance_policy(contract)
    except (TypeError, ValueError):
        return {}
    projection_context = projection_context or load_effect_projection_context(store)

    for field in ("rubric_asset_ids", "evidence_asset_ids"):
        for asset_id in policy.get(field, ()):
            asset = store.get_asset(asset_id)
            if (
                asset is None
                or not store.read_asset_commit_facts(asset_id)
                or asset.tombstoned
                or not asset.promptable
                or asset.disclosure_view != "original"
            ):
                return {}

    output_assets: dict[str, str] = {}
    qualification_facts = store.read_task_facts(contract.id, ("output.qualified",))
    for output_name in contract.outputs:
        qualified_asset_ids = {
            str(record.payload.get("asset_id", ""))
            for record in qualification_facts
            if record.payload.get("contract_id") == contract.id
            and record.payload.get("output_name") == output_name
        }
        matching_assets = store.get_assets_by_name(output_name)
        if any(
            asset.id in qualified_asset_ids
            and is_output_role_asset(asset, output_name)
            and output_asset_meets_conditions(contract, output_name, asset)
            for asset in matching_assets
        ):
            continue

        eligible_asset_id = None
        for asset in matching_assets:
            try:
                validate_asset_publication(projection_context, asset)
            except (LookupError, ValueError):
                continue
            if (
                asset.tombstoned
                or not asset.promptable
                or asset.disclosure_view != "original"
                or not is_output_role_asset(asset, output_name)
                or not output_asset_meets_conditions(contract, output_name, asset)
                or not store.read_asset_commit_facts(asset.id)
            ):
                continue
            eligible_asset_id = asset.id
            break
        if eligible_asset_id is None:
            # An unqualified slot without an eligible business assertion is
            # not part of a complete submitted output set.
            return {}
        output_assets[output_name] = eligible_asset_id
    return (
        output_assets
        if output_assets and not all_outputs_satisfied(contract, store)
        else {}
    )


def _has_unfinished_descendant(contract: Contract, store) -> bool:
    descendants = _walk_contract_tree(contract, store.get_child_contracts)
    next(descendants)  # The root's own terminal fact says nothing about its children.
    return any(
        not store.read_task_facts(child.id, ("lifecycle.terminal",))
        for child in descendants
    )


def _descendant_failure_risks(
    contract, store, states, get_children, recovery_map, projection_context
):
    # Siblings in declaration order, then the last sibling's children first.
    risks = []
    pending = [contract.id]
    visited = {contract.id}
    while pending:
        for child in get_children(pending.pop()):
            if child.id in visited:
                continue
            visited.add(child.id)
            pending.append(child.id)
            _, view, status = states[child.id]
            label = f"descendant task {child.id} ({child.name})"
            if status in _FAILURE_STATES:
                risks.append(
                    {"code": f"descendant_{status}", "message": f"{label} is {status}"}
                )
                continue
            recovering = child.id in recovery_map
            qualification_pending = (
                status == "submitted"
                and not recovering
                and bool(
                    _submitted_independent_output_assets(
                        child, store, projection_context
                    )
                )
            )
            for risk in _silent_failure_risks(
                child, store, status, view, recovering, qualification_pending
            ):
                risks.append(
                    {
                        "code": f"descendant_{risk['code']}",
                        "message": f"{label}: {risk['message']}",
                    }
                )
    return risks


def _failure_details(contract, store, states, get_children):
    """Keep direct causes distinct from related errors on the same branch."""

    @cache
    def tool_errors(task_id):
        errors = []
        for entry in _trace_entries(store, task_id):
            if not entry.usage_metadata or not entry.usage_metadata.get("error_type"):
                continue
            metadata = deep_thaw(entry.usage_metadata)
            errors.append(
                {
                    "source_contract_id": task_id,
                    "trace_id": entry.id,
                    "tool": metadata.get("tool"),
                    "error_type": metadata["error_type"],
                    "retryable": metadata.get("retryable"),
                    "observation_asset_ids": _observation_asset_ids(entry, store),
                }
            )
        return errors

    details = []
    branch_errors = {}
    branches = {}
    for child, _, status in states.values():
        # Breadth-first order puts each parent before its descendants.
        if child.id != contract.id:
            branches[child.id] = branches.get(child.parent_id, child)
        if status not in _FAILURE_STATES:
            continue
        branch = branches.get(child.id, child)
        if child.id == contract.id:
            # A nested task's own failure also relates to its outer branch.
            ancestors = {child.id}
            while branch.parent_id and branch.parent_id != contract.id:
                parent = store.get_contract(branch.parent_id)
                if parent is None or parent.id in ancestors:
                    break
                ancestors.add(parent.id)
                branch = parent
        if branch.id not in branch_errors:
            branch_errors[branch.id] = [
                error
                for related in _walk_contract_tree(branch, get_children)
                for error in tool_errors(related.id)
            ]
        causes = tool_errors(child.id)
        latest = causes[-1] if causes else {}
        details.append(
            {
                "contract_id": child.id,
                "name": child.name,
                "status": status,
                "tool": latest.get("tool"),
                "error_type": latest.get("error_type"),
                "retryable": latest.get("retryable"),
                "observation_asset_ids": list(
                    dict.fromkeys(
                        item
                        for cause in causes
                        for item in cause["observation_asset_ids"]
                    )
                ),
                "cause_events": causes,
                "related_tool_failures": [
                    deepcopy(error)
                    for error in branch_errors[branch.id]
                    if error["source_contract_id"] != child.id
                ],
            }
        )
    return details


def _reported_method_failures(tree_ids, projection_context, *, query_context=None):
    """Expose a published /fail assertion only while its source outputs remain unmet."""
    records = projection_context.runtime_records
    by_id = {
        item.id: item for item in projection_context.contracts if item.id in tree_ids
    }
    linked = []
    for task in by_id.values():
        declared = method_payload(task)
        if declared.get("method") != "fail" or not isinstance(
            declared.get("payload"), Mapping
        ):
            continue
        source = by_id.get(task.parent_id or "")
        if source is None or declared.get("parent_contract_id") != source.id:
            continue
        linked.append((task, source, declared))
    if not linked or not records:
        return [], False

    index = index_published_records(records)
    declarations_by_id: dict[str, list] = {}
    declaration_order: dict[str, int] = {}
    terminal_ids = {
        row.payload.get("contract_id")
        for row in index.records
        if row.record_type == "lifecycle.terminal"
        and isinstance(row.payload.get("contract_id"), str)
    }
    for ordinal, row in enumerate(index.records):
        if row.record_type != "contract.declared":
            continue
        declaration = row.payload.get("contract")
        declared_id = (
            declaration.get("id") if isinstance(declaration, Mapping) else None
        )
        if isinstance(declared_id, str):
            declarations_by_id.setdefault(declared_id, []).append(row)
            declaration_order.setdefault(declared_id, ordinal)

    view = query_context or ProjectionStoreView(projection_context)
    candidates = []
    for task, source, declared in linked:
        if source.id in terminal_ids:
            continue
        declarations = declarations_by_id.get(task.id, ())
        if len(declarations) != 1 or deep_thaw(
            declarations[0].payload["contract"]
        ) != deep_thaw(contract_to_dict(task)):
            continue
        candidates.append(
            (
                declaration_order.get(task.id, len(index.records)),
                task,
                source,
                declared,
                declarations[0],
            )
        )

    details = []
    truncated = len(candidates) > 8
    for _ordinal, task, source, declared, declaration in sorted(
        candidates, key=lambda item: item[0]
    )[:8]:
        if len(task.outputs) != 1:
            continue
        if all_outputs_satisfied(source, view):
            continue
        try:
            receipt, head = validate_published_member(
                records,
                declaration,
                record_index=index,
                domain_id=(
                    query_context.domain_id if query_context is not None else None
                ),
            )
        except (TypeError, ValueError):
            continue
        selected = selected_output_assets(task, view)
        if len(selected) != len(set(task.outputs)) or not selected:
            continue
        asset = next(iter(selected.values()))
        try:
            report_receipt, report_head, _member = validate_asset_publication(
                projection_context, asset
            )
        except (LookupError, TypeError, ValueError):
            continue
        if (
            asset.tombstoned
            or not asset.promptable
            or asset.disclosure_view != "original"
        ):
            continue
        reason = declared["payload"].get("reason")
        if not isinstance(reason, str) or not reason.strip():
            continue
        reason = " ".join(reason.split())[:500]
        details.append(
            {
                "kind": "reported_method_failure",
                "assertion_label": "untrusted declared failure reason",
                "source_contract_id": source.id,
                "method_contract_id": task.id,
                "method_declaration_record_id": declaration.id,
                "method_receipt_id": receipt.id,
                "method_head_id": head.id,
                "method_actor_id": receipt.payload.get("actor_id"),
                "report_asset_ids": [asset.id],
                "report_receipt_id": report_receipt.id,
                "report_head_id": report_head.id,
                "report_actor_id": report_receipt.payload.get("actor_id"),
                "reason": reason,
            }
        )
    return details, truncated


def _observation_asset_ids(entry: TraceEntry, store) -> list[str]:
    """Resolve observation references without interpreting effect descriptors."""
    ids: list[str] = []
    if entry.event_type in {"projection", "tool_executed", "fail_reported"}:
        for asset_id in entry.accepted_fragments or ():
            asset = store.get_asset(asset_id)
            if asset is not None and (
                asset.name.startswith("_tool_obs_")
                or asset.origin in {"tool_observation", "tool"}
            ):
                ids.append(asset.id)
    # Modern Candidate traces carry accepted names while immutable Asset facts
    # carry IDs. Resolve by name and source Contract, never by JSON fragments.
    for name in entry.accepted_asset_names or ():
        if not name.startswith(("_tool_obs_", "tool_observation_")):
            continue
        for asset in store.get_assets_by_name(name):
            is_observation = asset.name.startswith(
                ("_tool_obs_", "tool_observation_")
            ) or asset.origin in {"tool_observation", "tool"}
            if (
                is_observation
                and asset.created_by == entry.contract_id
                and asset.id not in ids
            ):
                ids.append(asset.id)
    return ids
