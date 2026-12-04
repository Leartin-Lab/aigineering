"""Read-only historical handoff views."""

from __future__ import annotations

from collections.abc import Mapping

from aigineering.application import collaboration_service, require_redis
from aigineering.plugins.handoff import (
    project_task_handoffs,
)
from aigineering.protocol.immutability import deep_thaw
from aigineering.protocol.runtime_record import RuntimeRecord


def _historical_link_view(record: RuntimeRecord, revision: int) -> dict:
    payload = deep_thaw(record.payload)
    payload.pop("revision", None)
    successor_id = str(payload["successor_id"])
    return {
        "record_id": record.id,
        "record_type": record.record_type,
        "revision": revision,
        "recorded_at": record.recorded_at,
        **payload,
        "unblock_command": "",
        "run_command": f"aig run --task {successor_id}",
    }


def task_handoff_records(store, *, contract_id: str) -> tuple[list[dict], int]:
    """Read immutable handoff links and their successor/hold references."""
    require_redis()
    if store.get_contract(contract_id) is None:
        raise LookupError(f"unknown Contract {contract_id!r}")
    collaboration_service(store).sync()
    pairs = store.scan_runtime_records(record_type="task.handed_off")
    current_revision = store.get_runtime_revision()
    projected = {
        record.id
        for record in project_task_handoffs(
            (record for _revision, record in pairs), source_contract_id=contract_id
        )
    }
    data = [
        _historical_link_view(record, revision)
        for revision, record in pairs
        if record.id in projected
    ]
    return data, current_revision


def task_edit_records(store, *, contract_id: str) -> tuple[list[dict], int]:
    """List edit links through the shared immutable handoff history owner."""
    rows, revision = task_handoff_records(store, contract_id=contract_id)
    edits = [item for item in rows if isinstance(item.get("edit"), Mapping)]
    for item in edits:
        item["source_assignment_id"] = str(item["edit"].get("source_assignment_id", ""))
        item["source_hold_ids"] = list(item["edit"].get("source_hold_ids", ()))
    return edits, revision
