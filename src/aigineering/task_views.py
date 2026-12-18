"""Shared application task views derived from immutable runtime facts."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Mapping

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


def contract_tree_ids(contracts: list[Contract], root_contract_id: str) -> set[str]:
    """Select an immutable root and descendants from a captured collection."""
    children = defaultdict(list)
    root = None
    for contract in contracts:
        if contract.id == root_contract_id:
            root = contract
        children[contract.parent_id].append(contract)
    return {
        contract.id
        for contract in _walk_contract_tree(root, lambda parent: children[parent])
    }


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
    if query_context is not None:
        query_context.require_match(store, projection_context=projection_context)
        if query_context.get_contract(contract.id) != contract:
            raise ValueError("task-view Contract does not belong to its query snapshot")
        store = query_context
    entries = _trace_entries(store, contract.id)
    view = (
        query_context.runtime_projection.contract_view(contract)
        if query_context is not None
        else RuntimeProjection(store, store).contract_view(contract)
    )
    attempt_outcome = _latest_attempt_outcome(store, contract.id)
    projection_context = projection_context or (
        query_context.effect_projection
        if query_context is not None
        else load_effect_projection_context(store)
    )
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
    recoveries = recovery_successor_ids(contract, store)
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
        if status not in {"completed", "failed", "cancelled", "unreachable", "stalled"}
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
    failure_details = _descendant_failure_details(
        contract,
        store,
        include_contract=status in {"failed", "cancelled", "unreachable", "stalled"},
    )
    reported_failures, reported_failures_truncated = _reported_method_failures(
        contract,
        projection_context,
        query_context=query_context,
    )
    failure_details.extend(reported_failures)
    blockers = list(view.blockers)
    if disclosure_reason is not None:
        blockers.append(disclosure_reason)
    if qualification_pending and "qualification:independent_acceptance" not in blockers:
        blockers.append("qualification:independent_acceptance")
    if status not in {"completed", "failed", "cancelled", "unreachable"}:
        blockers.extend(
            f"descendant_{item['status']}:{item['contract_id']}"
            for item in failure_details
            if isinstance(item.get("status"), str)
            and item.get("contract_id") != contract.id
        )
    risks = _silent_failure_risks(
        contract,
        store,
        entries,
        status,
        view=view,
        qualification_pending=qualification_pending,
    )
    if status not in {"completed", "failed", "cancelled", "unreachable"}:
        risks.extend(
            _descendant_failure_risks(
                contract, store, projection_context=projection_context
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
    contract: Contract, store, *, contracts: list[Contract] | None = None
) -> list[str]:
    """Resolve recovery successors through durable identity relations only."""
    return recovery_successor_map(
        store, contracts, source_contract_ids={contract.id}
    ).get(contract.id, [])


def recovery_successor_map(
    store,
    contracts: list[Contract] | None = None,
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
        for _, record in store.scan_runtime_records(record_type="output.qualified"):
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
    entries: list[TraceEntry],
    status: str,
    *,
    has_active_recovery: bool | None = None,
    view: ContractView | None = None,
    qualification_pending: bool = False,
) -> list[dict[str, str]]:
    if status in {"completed", "failed", "cancelled", "unreachable", "stalled"}:
        return []
    risks: list[dict[str, str]] = []
    effective_view = view or RuntimeProjection(store, store).contract_view(contract)
    if "invalid_activation" in effective_view.blockers:
        risks.append(
            {
                "code": "invalid_activation",
                "message": "task activation expression is not valid executable syntax",
            }
        )
    if (
        not all_outputs_satisfied(contract, store)
        and effective_view.budget_remaining <= 0
        and not _has_unfinished_descendant(contract, store)
    ):
        risks.append(
            {
                "code": "budget_exhausted",
                "message": "budget is exhausted before declared outputs are satisfied",
            }
        )
    active_recovery = (
        _has_active_recovery(contract, store)
        if has_active_recovery is None
        else has_active_recovery
    )
    if status == "submitted" and not active_recovery and not qualification_pending:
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


def _has_active_recovery(contract: Contract, store) -> bool:
    return bool(recovery_successor_ids(contract, store))


def _descendant_failure_risks(
    contract: Contract, store, *, projection_context=None
) -> list[dict[str, str]]:
    contracts = store.get_all_contracts()
    children: dict[str, list[Contract]] = {}
    recovery_map = recovery_successor_map(store, contracts)
    for candidate in contracts:
        if candidate.parent_id is not None:
            children.setdefault(candidate.parent_id, []).append(candidate)
    active_recovery_for = set(recovery_map)

    risks: list[dict[str, str]] = []
    visited: set[str] = {contract.id}
    projection = RuntimeProjection(store, store)
    pending = [contract.id]
    while pending:
        parent_id = pending.pop()
        for child in children.get(parent_id, []):
            if child.id in visited:
                continue
            visited.add(child.id)
            entries = _trace_entries(store, child.id)
            view = projection.contract_view(child)
            status = _status_from_facts(
                child,
                store,
                view,
                _latest_attempt_outcome(store, child.id),
            )
            if status in {"failed", "cancelled", "unreachable", "stalled"}:
                risks.append(
                    {
                        "code": f"descendant_{status}",
                        "message": (
                            f"descendant task {child.id} ({child.name}) is {status}"
                        ),
                    }
                )
            child_risks = _silent_failure_risks(
                child,
                store,
                entries,
                status,
                has_active_recovery=child.id in active_recovery_for,
                view=view,
                qualification_pending=(
                    bool(
                        _submitted_independent_output_assets(
                            child, store, projection_context
                        )
                    )
                ),
            )
            for risk in child_risks:
                risks.append(
                    {
                        "code": f"descendant_{risk['code']}",
                        "message": (
                            f"descendant task {child.id} ({child.name}): "
                            f"{risk['message']}"
                        ),
                    }
                )
            pending.append(child.id)
    return risks


def _descendant_failure_details(
    contract: Contract, store, *, include_contract: bool = False
) -> list[dict[str, object]]:
    """Expose bounded failure facts and separately labeled related tool errors."""
    contracts = store.get_all_contracts()
    contracts_by_id = {candidate.id: candidate for candidate in contracts}
    children: dict[str, list[Contract]] = {}
    for candidate in contracts:
        if candidate.parent_id is not None:
            children.setdefault(candidate.parent_id, []).append(candidate)
    projection = RuntimeProjection(store, store)
    details: list[dict[str, object]] = []
    pending = ([contract] if include_contract else []) + list(
        children.get(contract.id, ())
    )
    visited: set[str] = set()
    while pending:
        child = pending.pop(0)
        if child.id in visited:
            continue
        visited.add(child.id)
        view = projection.contract_view(child)
        status = _status_from_facts(
            child,
            store,
            view,
            _latest_attempt_outcome(store, child.id),
        )
        if status in {"failed", "cancelled", "unreachable", "stalled"}:
            branch_root = child
            ancestor_ids = {branch_root.id}
            while branch_root.parent_id != contract.id:
                parent = contracts_by_id.get(branch_root.parent_id or "")
                if parent is None or parent.id in ancestor_ids:
                    break
                ancestor_ids.add(parent.id)
                branch_root = parent
            branch_contracts: list[Contract] = []
            branch_pending = [branch_root]
            branch_visited: set[str] = set()
            while branch_pending:
                branch_item = branch_pending.pop()
                if branch_item.id in branch_visited:
                    continue
                branch_visited.add(branch_item.id)
                branch_contracts.append(branch_item)
                branch_pending.extend(children.get(branch_item.id, ()))
            detail: dict[str, object] = {
                "contract_id": child.id,
                "name": child.name,
                "status": status,
                "tool": None,
                "error_type": None,
                "retryable": None,
                "observation_asset_ids": [],
                "cause_events": [],
                "related_tool_failures": [],
            }
            direct_entries = _trace_entries(store, child.id)
            for entry in direct_entries:
                metadata = (
                    deep_thaw(entry.usage_metadata)
                    if entry.usage_metadata is not None
                    else {}
                )
                if not metadata.get("error_type"):
                    continue
                cause = {
                    "source_contract_id": child.id,
                    "trace_id": entry.id,
                    "tool": metadata.get("tool"),
                    "error_type": metadata.get("error_type"),
                    "retryable": metadata.get("retryable"),
                    "observation_asset_ids": [],
                }
                cause["observation_asset_ids"] = _observation_asset_ids(entry, store)
                detail["cause_events"].append(cause)
                for key in ("tool", "error_type", "retryable"):
                    detail[key] = cause[key]
                detail["observation_asset_ids"].extend(
                    item
                    for item in cause["observation_asset_ids"]
                    if item not in detail["observation_asset_ids"]
                )

            for related_contract in branch_contracts:
                if related_contract.id == child.id:
                    continue
                for entry in _trace_entries(store, related_contract.id):
                    metadata = (
                        deep_thaw(entry.usage_metadata)
                        if entry.usage_metadata is not None
                        else {}
                    )
                    if not metadata.get("error_type"):
                        continue
                    detail["related_tool_failures"].append(
                        {
                            "source_contract_id": related_contract.id,
                            "trace_id": entry.id,
                            "tool": metadata.get("tool"),
                            "error_type": metadata.get("error_type"),
                            "retryable": metadata.get("retryable"),
                            "observation_asset_ids": _observation_asset_ids(
                                entry, store
                            ),
                        }
                    )
            details.append(detail)
        pending.extend(children.get(child.id, ()))
    return details


def _reported_method_failures(contract, projection_context, *, query_context=None):
    """Expose a published /fail assertion only while its source outputs remain unmet."""
    from aigineering.core.output_satisfaction import all_outputs_satisfied

    contracts = tuple(projection_context.contracts)
    records = tuple(projection_context.runtime_records)
    by_id = {item.id: item for item in contracts}
    children: dict[str, list[Contract]] = {}
    for item in contracts:
        if item.parent_id is not None:
            children.setdefault(item.parent_id, []).append(item)
    tree_ids = {contract.id}
    pending = [contract.id]
    while pending:
        current_id = pending.pop()
        for child in children.get(current_id, ()):
            if child.id not in tree_ids:
                tree_ids.add(child.id)
                pending.append(child.id)

    linked = []
    for task in contracts:
        if task.id not in tree_ids:
            continue
        declared = method_payload(task)
        if declared.get("method") != "fail" or not isinstance(
            declared.get("payload"), Mapping
        ):
            continue
        source = by_id.get(task.parent_id or "")
        if (
            source is None
            or source.id not in tree_ids
            or declared.get("parent_contract_id") != source.id
        ):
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
