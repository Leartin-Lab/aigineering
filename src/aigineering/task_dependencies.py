"""Read-only historical dependencies views."""

from __future__ import annotations


from aigineering.app.runtime_env import collaboration_service
from aigineering.core.claim_constraints import claim_constraint_history


def task_dependency_records(store, *, contract_id: str) -> tuple[list[dict], int]:
    """Return immutable link and release history for a target Contract."""
    if store.get_contract(contract_id) is None:
        raise LookupError(f"unknown target Contract {contract_id!r}")
    collaboration_service(store).sync()
    pairs = store.scan_runtime_records()
    records = tuple(record for _revision, record in pairs)
    revisions = {record.id: revision for revision, record in pairs}
    by_id = {record.id: record for record in records}
    data = []
    for history in claim_constraint_history(records, contract_id=contract_id):
        item = dict(history)
        placement = by_id[item["constraint_id"]]
        item.update(
            {
                "record_id": placement.id,
                "record_type": placement.record_type,
                "revision": revisions[placement.id],
                "recorded_at": placement.recorded_at,
                "release_refs": [],
            }
        )
        release_id = str(item.pop("released_record_id", ""))
        if release_id:
            released = by_id[release_id]
            item["release_refs"] = [
                {
                    "record_id": released.id,
                    "record_type": released.record_type,
                    "revision": revisions[released.id],
                    "recorded_at": released.recorded_at,
                    "reason": item["release_reason"],
                    "actor_id": item["release_actor_id"],
                    "key_id": item["release_key_id"],
                    "candidate_id": item["release_candidate_id"],
                }
            ]
        data.append(item)
    return data, store.get_runtime_revision()
