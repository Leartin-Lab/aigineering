"""Read-only operator check of copies against the producer's disclosed observations."""

import argparse
import json

from aigineering.asset_trace import read_asset_trace
from aigineering.core.sqlite_store import SQLiteStore
from aigineering.core.tool_schema import validate_value
from aigineering.plugins.task_semantics import method_payload

from .verifier import _object, check_measurements


def _originals(execution):
    if execution["package_status"] != "verified":
        raise ValueError("cannot reconstruct the Worker package")
    return {
        item["asset_id"]: item["name"]
        for item in execution["disclosed_assets"]
        if item["disclosure_view"] == "original"
    }


def check_original(content, copy):
    """Reject ambiguous keys and JSON type substitutions such as 1 for true."""
    validate_value(_object(content), {"const": copy}, path="observation")


def audit(store, root_id, report_id):
    """Caller owns the read transaction. No Worker receives additional access."""
    trace = read_asset_trace(store, report_id, contract_id=root_id)
    target = trace["acceptance"]
    if not target["selected"] or trace["name"] != "measurement_report":
        raise ValueError("expected a qualified measurement report")
    (review,) = (r for r in target["reviews"] if r["verdict"] == "accepted")
    seen = _originals(review["reviewer"])
    (sample_id,) = target["evidence_asset_ids"]
    (evidence_id,) = (
        key for key, name in seen.items() if name == "measurement_evidence"
    )
    if sample_id not in seen or report_id not in seen:
        raise ValueError("missing reviewed inputs")
    copies = check_measurements(
        *(store.get_asset(key) for key in (sample_id, report_id, evidence_id))
    )
    producer = read_asset_trace(store, evidence_id)["producer"]
    available = _originals(producer)
    if not copies.keys() <= available.keys():
        raise ValueError("observation outside the evidence producer's package")
    for key, copy in copies.items():
        origin = read_asset_trace(store, key)["producer"]
        task = store.get_contract(origin["contract_id"])
        if (
            not task
            or "tool-execution" not in task.worker_capabilities
            or method_payload(task).get("payload", {}).get("name") != copy["tool"]
        ):
            raise ValueError("observation does not match the original tool result")
        check_original(store.get_asset(key).content, copy)
    return {
        "report_id": report_id,
        "evidence_id": evidence_id,
        "matching_observation_ids": list(copies),
        "reviewer_disclosed_observation_ids": sorted(copies.keys() & seen.keys()),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database")
    parser.add_argument("root_id")
    parser.add_argument("report_id")
    args = parser.parse_args()
    with SQLiteStore(args.database, read_only=True) as store, store.read_transaction():
        print(json.dumps(audit(store, args.root_id, args.report_id), indent=2))
