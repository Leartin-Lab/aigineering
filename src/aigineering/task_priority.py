"""Read-only historical priority views."""

from __future__ import annotations


from aigineering.app.runtime_env import collaboration_service
from aigineering.core.projection_context import load_effect_projection_context
from aigineering.plugins.task_priority import (
    PRIORITY_FACT,
    priority_history,
)
from aigineering.protocol.immutability import deep_thaw


def task_priority_records(store, *, contract_id: str) -> tuple[dict, int]:
    if not isinstance(contract_id, str) or not contract_id.strip():
        raise ValueError("contract_id must be non-empty text")
    if store.get_contract(contract_id) is None:
        raise LookupError(f"unknown Contract {contract_id!r}")
    collaboration_service(store).sync()
    pairs = store.scan_runtime_records(record_type=PRIORITY_FACT)
    revisions = {
        record.id: revision
        for revision, record in pairs
        if record.payload.get("contract_id") == contract_id
    }
    records = (
        priority_history(load_effect_projection_context(store), contract_id)
        if revisions
        else ()
    )
    history = [
        {
            **deep_thaw(record.payload),
            "record_id": record.id,
            "record_type": record.record_type,
            "revision": revisions[record.id],
            "recorded_at": record.recorded_at,
        }
        for record in records
    ]
    # The revision in this envelope is the snapshot revision, while each row
    # retains its own immutable Store revision.
    return {
        "contract_id": contract_id,
        "priority": int(records[-1].payload["priority"]) if records else 0,
        "head_priority_id": records[-1].id if records else None,
        "history": history,
    }, store.get_runtime_revision()
