"""Safe diagnostics for skipped dispatches and closed Worker failures."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from aigineering.task_diagnostics import task_invocation_failure_binding


def dispatch_skipped_detail() -> dict[str, str]:
    return {
        "kind": "dispatch_skipped",
        "status": "not_invoked",
        "category": "claim_unavailable",
    }


def invocation_failure_detail(store, claimed) -> dict[str, Any]:
    """Prove one failure from the exact claimed package, or return no IDs."""
    package = claimed.package
    try:
        return task_invocation_failure_binding(
            store,
            claimed.contract.id,
            package.claim_id,
            package.package_id,
            claimed.worker_id,
            package.claim_epoch,
        )
    except Exception:
        # Reporting is read-only enrichment and cannot change the completed
        # invocation. Never turn an unproven selector into a displayed identity.
        return {
            "kind": "invocation_failure",
            "status": "diagnostic_unavailable",
            "category": "diagnostic_unavailable",
        }


def worker_next_step(details) -> str | None:
    """A closed attempt cannot be retried on its original claim."""
    for detail in details:
        if detail.get("status") == "invocation_failed" and detail.get("next_step"):
            return (
                f"{detail['next_step']} Inspect aig task runs {detail['contract_id']} --json. "
                "Check for funded work before another attempt."
            )
    return None


def format_worker_failure_detail(detail: dict[str, Any]) -> str:
    """Render fixed safe text and only identifiers admitted by the proof owner."""
    if detail.get("kind") == "dispatch_skipped":
        return "Worker not invoked because the claim is no longer available"
    if detail.get("status") == "invocation_failed":
        category = detail.get("category")
        status_code = detail.get("status_code")
        task_id = json.dumps(detail.get("contract_id"), ensure_ascii=True)
        claim_id = json.dumps(detail.get("claim_id"), ensure_ascii=True)
        message = (
            f"worker invocation failed for task {task_id} claim {claim_id}; "
            "claim was released; inspect task runs/diagnostics "
            f"(category={category}, status_code={status_code})"
        )
        output_limit = detail.get("output_limit")
        truncation_next_step = detail.get("truncation_next_step")
        if _is_output_limit(output_limit) and isinstance(truncation_next_step, str):
            message += (
                f"; provider response reached max_output_tokens={output_limit}; "
                f"{truncation_next_step}"
            )
        return message
    if detail.get("kind") == "slot_error":
        return "worker slot failed unexpectedly; no claim binding is available"
    return "worker invocation failed; exact claim diagnostics are unavailable"


def add_output_limit_guidance(
    details: object,
    *,
    max_output_tokens: int | Mapping[str, int] | None,
    configured: bool = False,
) -> list[dict[str, Any]]:
    """Attach mode-specific guidance only to exact current truncation failures."""
    if not isinstance(details, (list, tuple)):
        return []
    output: list[dict[str, Any]] = []
    for value in details:
        if not isinstance(value, dict):
            continue
        detail = dict(value)
        category = detail.get("category")
        worker_id = detail.get("worker_id")
        limit = max_output_tokens
        if isinstance(max_output_tokens, Mapping):
            limit = (
                max_output_tokens.get(worker_id) if isinstance(worker_id, str) else None
            )
        if (
            detail.get("status") == "invocation_failed"
            and isinstance(category, str)
            and category in {"output_truncated", "worker_error:output_truncated"}
            and _is_output_limit(limit)
        ):
            detail["output_limit"] = limit
            detail["truncation_next_step"] = (
                "increase max_output_tokens in the configured Worker, inspect "
                f"aig task audit {detail.get('contract_id')} --json, then run a "
                "listed recovery with `aig run --config PATH --resume <recovery_id>`"
                if configured
                else "increase the limit with --max-output-tokens N, inspect "
                f"aig task audit {detail.get('contract_id')} --json, then run a "
                "listed recovery with `aig run --task <recovery_id>`"
            )
        output.append(detail)
    return output


def _is_output_limit(value: object) -> bool:
    return type(value) is int and value > 0


def safe_worker_error_messages(
    worker_errors: object, worker_failure_details: object
) -> list[str]:
    """Render failures from exact proven details; never echo adapter exception text."""
    errors = list(worker_errors) if isinstance(worker_errors, (list, tuple)) else []
    details = (
        list(worker_failure_details)
        if isinstance(worker_failure_details, (list, tuple))
        else []
    )
    if not errors:
        return []
    if details:
        return [
            format_worker_failure_detail(detail)
            if isinstance(detail, dict)
            else "worker invocation failed; exact claim diagnostics are unavailable"
            for detail in details
        ]
    if errors:
        return [
            "worker invocation failed; exact claim diagnostics are unavailable"
            for _ in errors
        ]
    return []


def safe_task_rejections(
    rejections: object, worker_failure_details: object = ()
) -> list[str]:
    """Omit arbitrary persisted recovery text from human-facing cycle output."""
    del worker_failure_details  # rendering policy does not infer from task facts
    values = list(rejections) if isinstance(rejections, (list, tuple)) else []
    return [
        "[recovery] details omitted"
        if isinstance(value, str) and value.startswith("[recovery] ")
        else value
        for value in values
        if isinstance(value, str)
    ]
