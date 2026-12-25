"""Read-only historical revision views."""

from __future__ import annotations


from aigineering.app.runtime_env import collaboration_service
from aigineering.protocol.immutability import deep_thaw


def task_revision_records(store, contract_id: str) -> tuple[list[dict], int]:
    """Read immutable revision links for one source in durable revision order."""
    if store.get_contract(contract_id) is None:
        raise LookupError(f"unknown Contract {contract_id!r}")
    collaboration_service(store).sync()
    pairs = store.scan_runtime_records(record_type="task.revised")
    data = [
        {
            **deep_thaw(record.payload),
            "record_id": record.id,
            "record_type": record.record_type,
            "revision": revision,
            "recorded_at": record.recorded_at,
        }
        for revision, record in pairs
        if record.record_type == "task.revised"
        and record.payload.get("contract_id") == contract_id
    ]
    return data, store.get_runtime_revision()
