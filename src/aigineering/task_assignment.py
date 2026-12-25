"""Read historical assignment metadata without changing Worker routing."""

from aigineering.app.runtime_env import collaboration_service
from aigineering.core.claim_assignments import (
    ASSIGNMENT_FACT,
    assignment_context_from_projection,
    assignment_history,
)
from aigineering.core.projection_context import EffectProjectionContext
from aigineering.protocol.immutability import deep_thaw


def task_assignment_records(store, contract_id: str) -> tuple[dict, int]:
    if store.get_contract(contract_id) is None:
        raise LookupError(f"unknown Contract {contract_id!r}")
    collaboration_service(store).sync()
    pairs = store.scan_runtime_records(record_type=ASSIGNMENT_FACT)
    records = tuple(record for _, record in pairs)
    context = assignment_context_from_projection(
        EffectProjectionContext(runtime_records=records)
    )
    history = assignment_history(context, contract_id=contract_id)
    revisions = {record.id: revision for revision, record in pairs}
    head = history[-1] if history else None
    return {
        "contract_id": contract_id,
        "historical_head_assignment_id": head.id if head else None,
        "historical_worker_id": (head.payload["worker_id"] or None) if head else None,
        "history": [
            {
                **deep_thaw(record.payload),
                "record_id": record.id,
                "assignment_id": record.id,
                "record_type": record.record_type,
                "revision": revisions[record.id],
                "recorded_at": record.recorded_at,
            }
            for record in history
        ],
    }, store.get_runtime_revision()
