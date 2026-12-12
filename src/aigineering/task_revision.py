"""Read-only historical revision views."""

from __future__ import annotations


from aigineering.application import collaboration_service
from aigineering.plugins.task_revision import (
    project_task_revisions,
)
from aigineering.protocol.immutability import deep_thaw


def task_revision_records(store, contract_id: str) -> tuple[list[dict], int]:
    """Read immutable revision links for one source in durable revision order."""
    if store.get_contract(contract_id) is None:
        raise LookupError(f"unknown Contract {contract_id!r}")
    collaboration_service(store).sync()
    pairs = store.scan_runtime_records(record_type="task.revised")
    wanted = {
        record.id
        for record in project_task_revisions(
            (record for _revision, record in pairs),
            source_contract_id=contract_id,
        )
    }
    data = [
        {
            **deep_thaw(record.payload),
            "record_id": record.id,
            "record_type": record.record_type,
            "revision": revision,
            "recorded_at": record.recorded_at,
        }
        for revision, record in pairs
        if record.id in wanted
    ]
    return data, store.get_runtime_revision()
