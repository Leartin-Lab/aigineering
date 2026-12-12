"""Worker task delegation as a typed Candidate adapter plugin."""

from __future__ import annotations

import json

from aigineering.core.ids import compute_content_hash, contract_from_fields
from aigineering.protocol.immutability import deep_thaw
from aigineering.plugins.continuation import allocate_continuation_budget
from aigineering.plugins.planning_roles import without_planning_stage_labels
from aigineering.plugins.task_semantics import (
    continuation_contract,
    followup_contract,
    method_contract,
)
from aigineering.protocol.actions import WorkerAction
from aigineering.protocol.effect_builders import contract_declaration_effect
from aigineering.protocol.types import Contract


class TaskDelegationPlugin:
    """Propose an ordinary contained task for a claimed action."""

    plugin_id = "task.delegate.v1"
    action_types = frozenset(
        {"fail", "plan", "replan", "retry", "tool", "parallel_tool"}
    )

    def can_handle(self, action_type: str) -> bool:
        return action_type in self.action_types

    def propose_claimed(
        self,
        parent: Contract,
        action: WorkerAction,
        *,
        allowance: int,
    ):
        """Propose an ordinary contained task for one claim-bound action."""
        if action.type not in {"tool", "parallel_tool", "fail", "retry"}:
            raise ValueError(f"unsupported claimed task action {action.type!r}")
        if allowance < 1:
            raise ValueError("claimed task action has no causal allowance")
        if action.type == "tool" and allowance < 2:
            raise ValueError(
                "tool action lacks allowance for its tool task and continuation"
            )
        from aigineering.plugins.base import PluginProposal

        if action.type == "parallel_tool":
            calls = action.payload.get("calls")
            # Leave malformed or underfunded requests to the builder's original
            # validation order. Only allocate funds for a feasible batch.
            if (
                isinstance(calls, (list, tuple))
                and 2 <= len(calls) <= 8
                and allowance > len(calls)
            ):
                allowance = len(calls) + _join_budget(parent, allowance, len(calls))
            children = _parallel_tool_contracts(parent, action, allowance)
        elif action.type == "tool":
            budget = _join_budget(parent, allowance, 1)
            method = _claimed_method_contract(parent, action)
            children = (
                method,
                continuation_contract(parent, method, method="tool", budget=budget),
            )
        elif action.type == "retry":
            children = (_claimed_retry_contract(parent, allowance),)
        else:
            children = (_claimed_method_contract(parent, action),)
        return PluginProposal(
            effects=tuple(contract_declaration_effect(child) for child in children)
        )


def _join_budget(parent: Contract, allowance: int, count: int) -> int:
    """Reserve one unit per tool before sharing the remainder with recovery."""
    remaining = allowance - count
    budget, _ = allocate_continuation_budget(
        parent, remaining, recovery_demand=min(count, remaining - 1)
    )
    return budget


def _parallel_tool_contracts(
    parent: Contract, action: WorkerAction, allowance: int
) -> tuple[Contract, ...]:
    payload = deep_thaw(action.payload)
    calls = payload.get("calls")
    if not isinstance(calls, list) or not 2 <= len(calls) <= 8:
        raise ValueError("parallel_tool requires between 2 and 8 calls")
    if payload.get("join", "all") != "all":
        raise ValueError("parallel_tool currently supports only join='all'")
    if allowance < len(calls) + 1:
        raise ValueError("parallel_tool lacks allowance for calls and continuation")

    normalized: list[dict[str, object]] = []
    for index, raw in enumerate(calls):
        if not isinstance(raw, dict):
            raise ValueError("parallel_tool calls must be objects")
        name = raw.get("name")
        args = raw.get("args", {})
        call_id = raw.get("id", f"call-{index + 1}")
        if not isinstance(name, str) or not name:
            raise ValueError("parallel_tool call name must be a non-empty string")
        if name not in parent.tool_scope:
            raise ValueError(f"parallel_tool call {name!r} is outside tool scope")
        if not isinstance(args, dict):
            raise ValueError("parallel_tool call args must be an object")
        if not isinstance(call_id, str) or not call_id:
            raise ValueError("parallel_tool call id must be a non-empty string")
        normalized.append({"id": call_id, "name": name, "args": args})
    ids = [str(call["id"]) for call in normalized]
    if len(set(ids)) != len(ids):
        raise ValueError("parallel_tool call ids must be unique")

    batch_key = compute_content_hash(
        json.dumps(normalized, sort_keys=True, ensure_ascii=False)
    )[:20]
    tool_tasks = tuple(
        _parallel_tool_item_contract(parent, call, batch_key) for call in normalized
    )
    observations = tuple(task.outputs[0] for task in tool_tasks)
    acceptance = deep_thaw(parent.acceptance_policy)
    if acceptance is not None:
        if not isinstance(acceptance, dict):
            raise ValueError("parent acceptance policy must be an object")
        acceptance.pop("output_source", None)
    continuation = followup_contract(
        parent,
        name=f"{parent.name or parent.id}.parallel_tool.continue.{batch_key}",
        origin="continuation",
        parent_id=parent.id,
        inputs=tuple(dict.fromkeys((*parent.inputs, *observations))),
        activation=" AND ".join(observations),
        budget=allowance - len(tool_tasks),
        labels=tuple(
            dict.fromkeys((*parent.labels, "plugin:parallel_tool.continuation"))
        ),
        acceptance_policy=acceptance,
    )
    return (*tool_tasks, continuation)


def _parallel_tool_item_contract(
    parent: Contract,
    call: dict[str, object],
    batch_key: str,
) -> Contract:
    action = WorkerAction(
        type="tool", payload={"name": call["name"], "args": call["args"]}
    )
    base = _claimed_method_contract(parent, action)
    description = json.loads(base.description)
    description["method"] = "parallel_tool_item"
    description["parallel_call_id"] = call["id"]
    description["parallel_batch"] = batch_key
    labels = tuple(
        "plugin:parallel_tool_item" if label == "plugin:tool" else label
        for label in base.labels
    )
    observation_name = (
        f"tool_observation_{batch_key}_{compute_content_hash(str(call['id']))[:12]}"
    )
    fields = {
        "name": f"{parent.name or parent.id}.parallel_tool.{call['id']}",
        "description": json.dumps(description, sort_keys=True, ensure_ascii=False),
        "inputs": base.inputs,
        "outputs": (observation_name,),
        "activation": base.activation,
        "budget": 1,
        "tool_scope": base.tool_scope,
        "labels": labels,
        "worker_capabilities": base.worker_capabilities,
        "worker_pools": (),
        "delegation_capabilities": (),
        "delegation_pools": (),
        "origin": "system",
        "parent_id": parent.id,
        "minting_authority": base.minting_authority,
        "sensitive_input_policy": (
            dict(base.sensitive_input_policy)
            if base.sensitive_input_policy is not None
            else None
        ),
        "context_asset_ids": base.context_asset_ids,
    }
    return contract_from_fields(**fields)


def _claimed_method_contract(parent: Contract, action: WorkerAction) -> Contract:
    base = method_contract(parent, action)
    parent_labels = without_planning_stage_labels(parent.labels)
    labels = tuple(dict.fromkeys((*parent_labels, f"plugin:{action.type}")))
    result_name = (
        f"tool_observation_{compute_content_hash(base.description)[:24]}"
        if action.type == "tool"
        else f"failure_result_{compute_content_hash(base.description)[:24]}"
    )
    fields = {
        "name": base.name,
        "description": base.description,
        "inputs": base.inputs,
        "outputs": (result_name,),
        "activation": parent.activation,
        "budget": 1,
        "tool_scope": base.tool_scope,
        "labels": labels,
        "worker_capabilities": base.worker_capabilities,
        "worker_pools": () if action.type == "tool" else base.worker_pools,
        "delegation_capabilities": base.delegation_capabilities,
        "delegation_pools": base.delegation_pools,
        "origin": "system",
        "parent_id": parent.id,
        "minting_authority": (),
        "sensitive_input_policy": (
            dict(parent.sensitive_input_policy)
            if parent.sensitive_input_policy is not None
            else None
        ),
        "context_asset_ids": parent.context_asset_ids,
    }
    return contract_from_fields(**fields)


def _claimed_retry_contract(parent: Contract, allowance: int) -> Contract:
    return followup_contract(
        parent,
        name=f"{parent.name or parent.id}.retry",
        origin="retry",
        parent_id=parent.id,
        inputs=parent.inputs,
        activation=parent.activation,
        budget=max(1, allowance),
        labels=tuple(dict.fromkeys((*parent.labels, "plugin:retry"))),
        acceptance_policy=parent.acceptance_policy,
    )
