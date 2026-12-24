from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import threading

from click.testing import CliRunner
import pytest

from _dual_mode_golden import (
    cleanup_transient_sidecars,
    directory_listing,
    provision_redis,
    record_golden_event,
    sha256_file,
)
from aigineering.agent.worker import WorkerExecutionError
from aigineering.application import collaboration_backend
from aigineering.asset_provenance import asset_production
from aigineering.cli.main import cli
from aigineering.core.actor_facts import load_effective_actor_keys
from aigineering.core.causal_allowance import (
    allowance_available,
    fold_raw_allowance_records,
)
from aigineering.core.commitment import CandidateCommitter
from aigineering.core.control_plane import build_control_plane_asset
from aigineering.core.domain import load_genesis
from aigineering.core.integrity import check_store_integrity
from aigineering.core.output_satisfaction import selected_output_assets
from aigineering.core.provenance import verify_asset_seal
from aigineering.core.sqlite_store import SQLiteStore
from aigineering.diagnostics import verify_reconstruction
from aigineering.local_publication import commit_local_effect, require_accepted
from aigineering.protocol.effect_builders import asset_proposal_effect
from aigineering.task_lineage import task_lineage
from aigineering.task_views import project_task_status
from examples.cli_research.tools import summary_digest
from examples.cli_research.verifier import VerifierWorker, check_measurements


ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "cli_research"


def _configured_workspace(
    tmp_path, monkeypatch, *, fail_once: bool, include_verifier: bool = True
):
    test_root = str(Path(__file__).resolve().parent)
    monkeypatch.syspath_prepend(test_root)
    pythonpath = os.environ.get("PYTHONPATH", "")
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join(item for item in (test_root, pythonpath) if item),
    )
    configured_mode = os.environ.get("AIGINEERING_COLLABORATION")
    redis_url = os.environ.get("AIG_REDIS_TEST_URL")
    if configured_mode == "redis":
        if not os.environ.get("AIGINEERING_REDIS_URL") and redis_url:
            monkeypatch.setenv("AIGINEERING_REDIS_URL", redis_url)
        if not os.environ.get("AIGINEERING_REDIS_URL"):
            raise AssertionError("redis mode requires an explicit loopback endpoint")
    elif redis_url:
        monkeypatch.setenv("AIGINEERING_REDIS_URL", redis_url)
    else:
        monkeypatch.setenv("AIGINEERING_COLLABORATION", "local")
    marker = tmp_path / "summarize-failed-once.marker"
    if fail_once:
        monkeypatch.setenv("AIG_MEASUREMENT_FAIL_ONCE_FILE", str(marker))
    else:
        monkeypatch.delenv("AIG_MEASUREMENT_FAIL_ONCE_FILE", raising=False)

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    preset = tmp_path / "preset"
    shutil.copytree(EXAMPLE, preset)
    workers = preset / "workers.toml"
    worker_config = (
        '[fleet]\ndb_path=".aig/store.db"\npoll_interval=0.02\n'
        '[[workers]]\nid="test-planner"\nkind="local"\n'
        'worker_factory="fixtures.cli_research_workers:build_research_worker"\n'
        'capabilities=["measurement.plan"]\npools=["planning"]\n'
        '[[workers]]\nid="test-researcher"\nkind="local"\n'
        'worker_factory="fixtures.cli_research_workers:build_research_worker"\n'
        'capabilities=["measurement.research"]\npools=["research"]\n'
    )
    # Only planning and report production use fixtures.
    _, _, _, tools, verifier = workers.read_text(encoding="utf-8").split("[[workers]]")
    assert 'kind = "tool"' in tools
    assert (
        'worker_factory = "examples.cli_research.verifier:VerifierWorker"' in verifier
    )
    worker_config += "[[workers]]" + tools
    verifier_config = "[[workers]]" + verifier
    complete_worker_config = worker_config + verifier_config
    workers.write_text(
        complete_worker_config if include_verifier else worker_config,
        encoding="utf-8",
    )
    return workspace, preset / "run.toml", marker, workers, complete_worker_config


def _run_configured(workspace, config, *, timeout=60, resume_id=None):
    arguments = [
        "-C",
        str(workspace),
        "run",
        "--config",
        str(config),
    ]
    if resume_id is not None:
        arguments.extend(["--resume", resume_id])
    arguments.extend(["--wait-timeout", str(timeout), "--json"])
    return CliRunner().invoke(
        cli,
        arguments,
    )


def _assert_result_and_reopen(workspace, root_id, tmp_path):
    reopened = SQLiteStore(workspace / ".aig" / "store.db")
    try:
        root = reopened.get_contract(root_id)
        assert root is not None
        assert root.name == "bounded_measurement_research"
        assert root.outputs == ("measurement_report",)
        children = [
            item for item in reopened.get_all_contracts() if item.parent_id == root_id
        ]
        assert {
            "plugin:plan.draft",
            "plugin:plan.dependencies",
            "plugin:plan.compile",
        } <= {label for child in children for label in child.labels}
        declarations = reopened.get_all_contracts()
        research = next(
            item for item in declarations if item.name == "measurement_research"
        )
        verifier = next(
            item for item in declarations if item.name == "measurement_verifier"
        )
        assert "measurement.research" in research.worker_capabilities
        assert "measurement.verify" in verifier.worker_capabilities
    finally:
        reopened.close()

    destination = tmp_path / "measurement-report.json"
    exported = CliRunner().invoke(
        cli,
        [
            "-C",
            str(workspace),
            "task",
            "result",
            root_id,
            "--output",
            "measurement_report",
            "--to",
            str(destination),
            "--json",
        ],
    )
    assert exported.exit_code == 0, exported.output
    envelope = json.loads(exported.output)
    assert envelope["ok"] is True
    assert envelope["data"]["status"] == "completed"
    report = json.loads(destination.read_text(encoding="utf-8"))
    assert report == {
        "count": 4,
        "dataset": "synthetic-temperature-sample-v1",
        "limitations": [
            "Synthetic measurements; no inference about a real population."
        ],
        "mean_c": 15.0,
        "mean_f": 59.0,
        "observation_asset_ids": report["observation_asset_ids"],
        "sample_asset_id": report["sample_asset_id"],
    }
    assert len(report["observation_asset_ids"]) == 2
    assert report["sample_asset_id"].startswith("asset:")


def test_cli_research_configured_run_completes_and_exports_after_reopen(
    tmp_path, monkeypatch
):
    workspace, config, _marker, workers_path, complete_workers = _configured_workspace(
        tmp_path,
        monkeypatch,
        fail_once=False,
        include_verifier=False,
    )

    waiting = _run_configured(workspace, config, timeout=10)

    assert waiting.exit_code == 1, waiting.output
    pending = json.loads(waiting.output)
    assert pending["contract_id"]
    assert pending["status"] == "timed_out", waiting.output
    root_id = pending["contract_id"]
    pending_store = SQLiteStore(workspace / ".aig" / "store.db")
    try:
        pending_root = pending_store.get_contract(root_id)
        assert pending_root is not None
        report_candidates = pending_store.get_assets_by_name("measurement_report")
        assert len(report_candidates) == 1
        report_before = report_candidates[0]
        assert report_before.created_by
        assert not any(
            record.payload.get("contract_id") == root_id
            and record.payload.get("output_name") == "measurement_report"
            for _, record in pending_store.scan_runtime_records(
                record_type="output.qualified"
            )
        )
    finally:
        pending_store.close()

    destination = tmp_path / "unqualified-report.json"
    rejected_export = CliRunner().invoke(
        cli,
        [
            "-C",
            str(workspace),
            "task",
            "result",
            root_id,
            "--output",
            "measurement_report",
            "--to",
            str(destination),
            "--json",
        ],
    )
    assert rejected_export.exit_code == 1, rejected_export.output
    assert json.loads(rejected_export.output)["ok"] is False
    assert not destination.exists()

    workers_path.write_text(complete_workers, encoding="utf-8")
    result = _run_configured(workspace, config, resume_id=root_id)

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["contract_id"] == root_id
    assert payload["completed"] is True
    assert payload["status"] == "complete"
    _assert_result_and_reopen(workspace, root_id, tmp_path)

    store = SQLiteStore(workspace / ".aig" / "store.db")
    try:
        root = store.get_contract(root_id)
        assert root is not None
        tasks = store.get_all_contracts()
        research = next(
            item
            for item in tasks
            if item.name == "measurement_research" and item.parent_id is not None
        )
        assert research.budget >= 8
        assert research.outputs == ("measurement_report", "measurement_evidence")
        assert set(research.tool_scope) == {"summarize_sample", "convert_mean"}
        assert research.worker_capabilities == ("measurement.research",)
        verifier = next(item for item in tasks if item.name == "measurement_verifier")
        assert verifier.outputs == ("verification_receipt",)
        assert store.get_contract(verifier.parent_id).parent_id == root.id
        assert json.loads(verifier.description) == {"parent_contract_id": root.id}
        assert set(verifier.inputs) == {
            "sample",
            "measurement_report",
            "measurement_evidence",
        }
        assert verifier.worker_capabilities == ("measurement.verify",)
        assert verifier.worker_pools == ("verification",)
        verification = store.get_assets_by_name("verification_receipt")
        assert len(verification) == 1
        assert verification[0].signed_by == "measurement-verifier"
        receipt = json.loads(verification[0].content)
        assert receipt["verdict"] == "accepted"
        assert receipt["original_observations_checked"] is False

        report_assets = store.get_assets_by_name("measurement_report")
        assert len(report_assets) == 1
        report_asset = report_assets[0]
        assert receipt["report_asset_id"] == report_asset.id
        assert report_asset.id == report_before.id
        assert report_asset.created_by == report_before.created_by
        assert report_asset.signed_by == "test-researcher"

        sample_assets = store.get_assets_by_name("sample")
        assert len(sample_assets) == 1
        assert receipt["sample_asset_id"] == sample_assets[0].id
        (evidence,) = store.get_assets_by_name("measurement_evidence")
        assert receipt["evidence_asset_id"] == evidence.id
        checked = check_measurements(sample_assets[0], report_asset, evidence)
        assert list(checked) == receipt["observation_asset_ids"]
        for asset_id, copy in checked.items():
            assert json.loads(store.get_asset(asset_id).content) == copy
        _assert_rejected_substitutions(sample_assets[0], report_asset, evidence)
        worker = VerifierWorker(worker_id="measurement-verifier")
        disclosed = [sample_assets[0], report_asset, evidence]
        for invalid_contract, inputs in (
            (verifier, disclosed[:-1]),
            (verifier, [*disclosed, replace(evidence, id="other")]),
            (replace(verifier, sensitive_input_policy=None), disclosed),
        ):
            with pytest.raises(WorkerExecutionError, match="Expected a root ID"):
                worker.invoke(invalid_contract, inputs)
        attestations = [
            record
            for _, record in store.scan_runtime_records(record_type="asset.attested")
            if record.payload.get("contract_id") == root_id
            and record.payload.get("output_name") == "measurement_report"
        ]
        assert len(attestations) == 1
        attestation = attestations[0]
        assert attestation.payload.get("asset_id") == report_asset.id
        assert attestation.payload.get("evidence_asset_ids") == (sample_assets[0].id,)
        assert attestation.payload.get("verdict") == "accepted"
        assert attestation.payload.get("verifier_actor_id") != report_asset.signed_by

        qualifications = [
            record
            for _, record in store.scan_runtime_records(record_type="output.qualified")
            if record.payload.get("contract_id") == root_id
            and record.payload.get("output_name") == "measurement_report"
        ]
        assert len(qualifications) == 1
        assert qualifications[0].payload.get("asset_id") == report_asset.id
        assert qualifications[0].payload.get("verifier_actor_ids") == (
            attestation.payload.get("verifier_actor_id"),
        )

        report_claims = [
            record
            for _, record in store.scan_runtime_records(record_type="claim.submitted")
            if record.payload.get("contract_id") == report_asset.created_by
            and record.payload.get("worker_id") == report_asset.signed_by
        ]
        assert len(report_claims) == 1
        verifier_claims = [
            record
            for _, record in store.scan_runtime_records(record_type="claim.submitted")
            if record.payload.get("contract_id") == verifier.id
            and record.payload.get("worker_id")
            == attestation.payload.get("verifier_actor_id")
        ]
        assert len(verifier_claims) == 1
    finally:
        store.close()


def test_cli_research_tool_schema_failure_recovers_through_runtime(
    tmp_path, monkeypatch
):
    workspace, config, marker, _workers_path, _complete_workers = _configured_workspace(
        tmp_path, monkeypatch, fail_once=True
    )

    result = _run_configured(workspace, config)

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["completed"] is True
    assert marker.read_text(encoding="utf-8") == "simulated backend failure\n"

    store = SQLiteStore(workspace / ".aig" / "store.db")
    try:
        failures = [
            record
            for _, record in store.scan_runtime_records(
                record_type="worker.invocation_failed"
            )
            if record.payload.get("category") == "worker_error:tool_schema_invalid"
        ]
        assert len(failures) == 1
        failed_id = failures[0].payload["contract_id"]
        failed_contract = store.get_contract(failed_id)
        assert failed_contract is not None
        assert failed_contract.origin != "recovery"
        from aigineering.task_lineage import task_lineage

        edges = task_lineage(store, failed_id)["data"]["edges"]
        recoveries_by_proof = [
            edge
            for edge in edges
            if edge["kind"] == "recovery_publication"
            and edge["source_contract_id"] == failed_id
        ]
        assert len(recoveries_by_proof) == 1
        recovery_id = recoveries_by_proof[0]["target_contract_id"]
        recoveries = [
            item for item in store.get_all_contracts() if item.id == recovery_id
        ]
        assert len(recoveries) == 1
        recovered = recoveries[0]
        assert "summarize_sample" in recovered.tool_scope
        assert recovered.parent_id is not None
        assert recovered.budget == 1
        assert store.get_contract(recovered.parent_id) is not None
        recovery_traces = store.get_by_contract(recovered.id)
        assert any(
            entry.event_type == "candidate_committed" for entry in recovery_traces
        )
        assert any(entry.event_type == "complete" for entry in recovery_traces)
        assert any(
            entry.event_type == "worker_invocation_failed"
            for entry in store.get_by_contract(failed_id)
        )
        successful_summary_observations = []
        for asset in store.get_all_assets():
            if not asset.name.startswith(("_tool_obs_", "tool_observation_")):
                continue
            try:
                observation = json.loads(asset.content)
            except (TypeError, ValueError):
                continue
            if (
                observation.get("tool") == "summarize_sample"
                and observation.get("ok") is True
            ):
                successful_summary_observations.append(asset)
        assert len(successful_summary_observations) == 1
    finally:
        store.close()

    _assert_result_and_reopen(workspace, payload["contract_id"], tmp_path)


def _assert_rejected_substitutions(sample, report, evidence):
    """Mutate the same inputs that passed the actual configured verifier."""
    bundle = json.loads(evidence.content)
    first, last = bundle["observations"]
    for bad in (
        {**bundle, "sample_asset_id": report.id},
        {**bundle, "observations": [first, first]},
        {**bundle, "observations": [last, first]},
        {
            **bundle,
            "observations": [{**first, "asset_id": "asset:v1:" + "a" * 64}, last],
        },
    ):
        with pytest.raises(ValueError):
            check_measurements(
                sample, report, replace(evidence, content=json.dumps(bad))
            )
    with pytest.raises(ValueError):
        check_measurements(sample, report, replace(evidence, disclosure_view="sealed"))
    with pytest.raises(ValueError, match="invalid JSON"):
        check_measurements(
            sample,
            report,
            replace(evidence, content='{"observations": [], "observations": []}'),
        )
    observation = last["observation"]
    converted = json.loads(observation["result"])
    for changed in ({"mean_f": 60}, {"success": 1}, {"digest": "0" * 64}):
        observation["result"] = json.dumps({**converted, **changed})
        with pytest.raises(ValueError):
            check_measurements(
                sample, report, replace(evidence, content=json.dumps(bundle))
            )


def test_cli_research_missing_total_rejected_even_with_correct_means(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("AIG_TEST_RESEARCH_OMIT_TOTAL", "1")
    workspace, config, *_ = _configured_workspace(
        tmp_path, monkeypatch, fail_once=False
    )
    result = _run_configured(workspace, config, timeout=10)
    assert result.exit_code == 1, result.output
    pending = json.loads(result.output)
    assert not pending.get("completed")
    with SQLiteStore(workspace / ".aig" / "store.db") as store:
        (report,) = store.get_assets_by_name("measurement_report")
        (evidence,) = store.get_assets_by_name("measurement_evidence")
        summary = json.loads(evidence.content)["observations"][0]
        original = store.get_asset(summary["asset_id"])
        assert json.loads(json.loads(original.content)["result"])["total_c"] == 60.0
        assert "total_c" not in json.loads(summary["observation"]["result"])
        assert json.loads(report.content)["mean_f"] == 59.0
        (receipt,) = store.get_assets_by_name("verification_receipt")
        assert json.loads(receipt.content)["verdict"] == "rejected"
        assert "summarize_sample" in json.loads(receipt.content)["reason"]
        (verdict,) = store.read_task_facts(
            pending["contract_id"], ("asset.attested", "output.qualified")
        )
        assert verdict.record_type == "asset.attested"
        assert verdict.payload["asset_id"] == report.id
        assert verdict.payload["verdict"] == "rejected"


def _golden_store_facts(store):
    rows = tuple(store.scan_runtime_records())
    by_id = {}
    by_type = defaultdict(list)
    for _revision, record in rows:
        assert record.id not in by_id, f"duplicate runtime record {record.id}"
        by_id[record.id] = record
        by_type[record.record_type].append(record)
    contracts = store.get_all_contracts()
    contracts_by_id = {item.id: item for item in contracts}
    assert len(contracts_by_id) == len(contracts)
    assets = store.get_all_assets()
    assets_by_id = {item.id: item for item in assets}
    assert len(assets_by_id) == len(assets)
    return rows, by_id, by_type, contracts_by_id, assets_by_id


def _golden_tool_observations(assets):
    found = []
    for asset in assets:
        if not asset.name.startswith(("tool_observation_", "_tool_obs_")):
            continue
        payload = json.loads(asset.content)
        assert isinstance(payload, dict)
        found.append((asset, payload))
    return found


def _assert_signed_claims(store, root_id, by_id, by_type, contracts_by_id):
    requests = by_type["worker.claim.requested"]
    grants = by_type["claim.granted"]
    submissions = by_type["claim.submitted"]
    assert requests and len(requests) == len(grants)
    requests_by_id = {record.id: record for record in requests}
    grants_by_request = {}
    grant_by_claim = {}
    for grant in grants:
        assert len(grant.causal_parents) == 1
        request = requests_by_id.get(grant.causal_parents[0])
        assert request is not None
        payload = request.payload
        granted = grant.payload
        assert granted["contract_id"] == payload["contract_id"]
        assert granted["worker_id"] == payload["worker_id"]
        assert granted["claim_id"].startswith("lease:")
        assert len(granted["claim_id"]) == len("lease:") + 64
        assert granted["lease_until"]
        assert int(granted["epoch"]) >= 1
        grants_by_request[request.id] = grant
        grant_by_claim[granted["claim_id"]] = grant
        assert len(request.causal_parents) == 1
        receipt = by_id.get(request.causal_parents[0])
        assert receipt is not None and receipt.record_type == "candidate.received"
        assert receipt.payload["effect_types"] == ("worker.claim",)
        assert receipt.payload["candidate_id"] == payload["candidate_id"]
        assert receipt.payload["actor_id"] == payload["worker_id"]
        assert receipt.payload["key_id"] == payload["key_id"]
        assert receipt.payload["signature_kind"] == "ed25519"
        assert str(receipt.payload["signature"]).startswith("ed25519:")
        assert payload["contract_id"] in contracts_by_id
        assert isinstance(payload["lease_seconds"], int)
        assert payload["lease_seconds"] >= 1
        registration = store.get_worker_registration(payload["worker_id"])
        assert registration is not None and registration.enabled
        assert registration.actor_id == payload["worker_id"]
        assert registration.key_id == payload["key_id"]
    assert len(grants_by_request) == len(requests)
    assert len(grant_by_claim) == len(grants)
    workers = {request.payload["worker_id"] for request in requests}
    assert {
        "test-planner",
        "test-researcher",
        "measurement-tools",
        "measurement-verifier",
    } <= workers
    root_requests = [
        request for request in requests if request.payload["contract_id"] == root_id
    ]
    assert len(root_requests) == 1
    root_grant = grants_by_request[root_requests[0].id]
    assert root_grant.payload["worker_id"] == "test-planner"
    root_submissions = [
        submission
        for submission in submissions
        if submission.payload["claim_id"] == root_grant.payload["claim_id"]
    ]
    assert len(root_submissions) == 1
    submitted_claims = set()
    for submission in submissions:
        payload = submission.payload
        grant = grant_by_claim[payload["claim_id"]]
        assert payload["contract_id"] == grant.payload["contract_id"]
        assert payload["worker_id"] == grant.payload["worker_id"]
        assert payload["epoch"] == grant.payload["epoch"]
        assert grant.id in submission.causal_parents
        submitted_claims.add(payload["claim_id"])
    assert len(submitted_claims) == len(submissions)
    for contract in contracts_by_id.values():
        claim = store.get_claim(contract.id)
        if claim is None:
            continue
        assert claim["claim_id"] in grant_by_claim
        assert claim["status"] in {"submitted", "released"}
    return grant_by_claim, submitted_claims, grants_by_request


def _assert_committed_member(by_type, record):
    heads = [
        head
        for head in by_type["candidate.committed"]
        if record.id in head.payload.get("committed_record_ids", ())
    ]
    assert len(heads) == 1
    assert record.id in heads[0].causal_parents
    return heads[0]


def _assert_allowance_conservation(store, contracts, rows, root):
    contracts = list(contracts)
    records = tuple(record for _revision, record in rows)
    children = defaultdict(list)
    for contract in contracts:
        if contract.parent_id is not None:
            children[contract.parent_id].append(contract)
    totals = {}
    total_granted = 0
    total_reserved = 0
    total_returned_in = 0
    total_returned_out = 0
    total_extinguished = 0
    for contract in contracts:
        raw = fold_raw_allowance_records(contract.id, records)
        assert raw is not None
        assert raw.grant_count == 1
        assert raw.granted_total == contract.budget
        assert raw.reserved_total == sum(
            child.budget for child in children[contract.id]
        )
        assert raw.returned_in_total == raw.returned_out_total == 0
        expected_available = max(
            0,
            raw.granted_total
            - raw.reserved_total
            + raw.returned_in_total
            - raw.returned_out_total
            - raw.extinguished_total,
        )
        assert expected_available == 0
        assert allowance_available(contract, records) == expected_available
        totals[contract.id] = raw
        total_granted += raw.granted_total
        total_reserved += raw.reserved_total
        total_returned_in += raw.returned_in_total
        total_returned_out += raw.returned_out_total
        total_extinguished += raw.extinguished_total
    assert total_returned_in == total_returned_out
    assert total_granted - total_reserved == root.budget
    assert total_extinguished + total_returned_out - total_returned_in == root.budget
    terminals = {
        record.payload["contract_id"]
        for record in records
        if record.record_type == "lifecycle.terminal"
    }
    assert terminals == {contract.id for contract in contracts}
    return totals


def _golden_state(store, root_id):
    rows = tuple(store.scan_runtime_records())
    records = tuple(record for _revision, record in rows)
    contracts = tuple(store.get_all_contracts())
    contracts_by_id = {contract.id: contract for contract in contracts}
    root = contracts_by_id[root_id]
    allowance = {}
    for contract in contracts:
        raw = fold_raw_allowance_records(contract.id, records)
        assert raw is not None
        allowance[contract.id] = (
            raw.grant_count,
            raw.granted_total,
            raw.reserved_total,
            raw.returned_in_total,
            raw.returned_out_total,
            raw.extinguished_total,
        )
    status = project_task_status(root, store)
    selected = selected_output_assets(root, store)
    assets = tuple(store.get_all_assets())
    return {
        "revision": store.get_runtime_revision(),
        "record_count": len(records),
        "record_ids": tuple(sorted(record.id for record in records)),
        "asset_ids": tuple(sorted(asset.id for asset in assets)),
        "contract_ids": tuple(sorted(contract.id for contract in contracts)),
        "digest": store.runtime_materialization_digest(),
        "allowance": allowance,
        "status": {
            "status": status["status"],
            "terminal": status["terminal"],
            "ok": status["ok"],
            "outputs_satisfied": status["outputs_satisfied"],
            "outputs": dict(status["outputs"]),
            "rejection_count": status["rejection_count"],
            "recovery_count": status["recovery_count"],
        },
        "selected_outputs": {name: asset.id for name, asset in selected.items()},
        "tool_observations": tuple(
            sorted(
                (asset.id, asset.content_hash)
                for asset in assets
                if asset.name.startswith("tool_observation_")
            )
        ),
        "failed_invocations": sum(
            1 for record in records if record.record_type == "worker.invocation_failed"
        ),
        "tool_execution_contracts": sum(
            1
            for contract in contracts
            if "tool-execution" in contract.worker_capabilities
        ),
        "attestations": sum(
            1 for record in records if record.record_type == "asset.attested"
        ),
        "qualifications": sum(
            1 for record in records if record.record_type == "output.qualified"
        ),
    }


def _golden_business_state(state):
    return {
        key: value
        for key, value in state.items()
        if key not in {"revision", "record_count", "record_ids", "digest"}
    }


def _publish_sealed_control(store, workspace, monkeypatch, sealed_marker):
    sealed = replace(
        build_control_plane_asset(
            name="measurement_report",
            content=sealed_marker,
            promptable=False,
        ),
        disclosure_view="sealed",
    )
    with monkeypatch.context() as context:
        context.chdir(workspace)
        decision = commit_local_effect(
            store,
            asset_proposal_effect(sealed),
            idempotency_key="golden-sealed-control",
        )
        return require_accepted(decision).assets[0]


@pytest.fixture(params=["local", "redis"])
def golden_backend(request, monkeypatch):
    mode = request.param
    external_url = os.environ.get("AIG_REDIS_TEST_URL")
    for name in (
        "AIGINEERING_REDIS_URL",
        "AIG_REDIS_TEST_URL",
        "AIGINEERING_COLLABORATION",
    ):
        monkeypatch.delenv(name, raising=False)
    if mode == "local":
        monkeypatch.setenv("AIGINEERING_COLLABORATION", "local")
        record_golden_event({"mode": "local", "redis": None})
        yield {"mode": "local", "redis": None}
        return
    provision = provision_redis(external_url=external_url)
    try:
        monkeypatch.setenv("AIGINEERING_COLLABORATION", "redis")
        monkeypatch.setenv("AIGINEERING_REDIS_URL", provision.url)
        record_golden_event({"mode": "redis", "redis": provision.summary()})
        yield {"mode": "redis", "redis": provision}
    finally:
        provision.teardown()


def test_dual_mode_golden_research_chain(tmp_path, monkeypatch, golden_backend):
    phases = []
    mode = golden_backend["mode"]
    assert collaboration_backend() == mode
    if mode == "local":
        assert os.environ.get("AIGINEERING_COLLABORATION") == "local"
        assert os.environ.get("AIGINEERING_REDIS_URL") is None
        assert os.environ.get("AIG_REDIS_TEST_URL") is None
    else:
        assert os.environ.get("AIGINEERING_COLLABORATION") == "redis"
        assert os.environ.get("AIGINEERING_REDIS_URL") == golden_backend["redis"].url

    workspace, config, marker, workers_path, _complete_workers = _configured_workspace(
        tmp_path,
        monkeypatch,
        fail_once=True,
        include_verifier=True,
    )
    assert not marker.exists()
    captured_commits = []
    captured_lock = threading.Lock()
    original_commit = CandidateCommitter.commit

    def capture_commit(self, candidate, genesis=None, **kwargs):
        decision = original_commit(self, candidate, genesis, **kwargs)
        if decision.accepted and not decision.replayed:
            with captured_lock:
                captured_commits.append((candidate, decision))
        return decision

    with monkeypatch.context() as capture_context:
        capture_context.setattr(CandidateCommitter, "commit", capture_commit)
        result = _run_configured(workspace, config, timeout=60)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    root_id = payload["contract_id"]
    assert payload["completed"] is True
    assert payload["status"] == "complete"
    acceptance_commits = [
        (candidate, decision)
        for candidate, decision in captured_commits
        if any(effect.effect_type == "asset.attest" for effect in candidate.effects)
    ]
    assert len(acceptance_commits) == 1
    replayed_candidate, replay_original_decision = acceptance_commits[0]
    assert replay_original_decision.accepted is True
    assert replay_original_decision.replayed is False
    assert replayed_candidate.actor_id == "measurement-verifier"
    assert replayed_candidate.claim_binding is not None
    assert tuple(effect.effect_type for effect in replayed_candidate.effects) == (
        "asset.content.publish",
        "asset.definition.publish",
        "asset.assert",
        "asset.attest",
    )

    store_path = workspace / ".aig" / "store.db"
    aig_dir = store_path.parent
    sealed_marker = "SEALED-GOLDEN-SENTINEL-7f3c9a1b"

    with SQLiteStore(str(store_path)) as store:
        rows, by_id, by_type, contracts_by_id, assets_by_id = _golden_store_facts(store)
        root = contracts_by_id[root_id]
        genesis = load_genesis(store)
        assert genesis.id.startswith("genesis:")

        # 1. Input Asset and task Contract publication.
        sample_assets = store.get_assets_by_name("sample")
        assert len(sample_assets) == 1
        sample = sample_assets[0]
        assert sample.origin == "human"
        assert sample.signed_by == "human:owner"
        assert sample.disclosure_view == "original"
        assert sample.promptable is True
        sample_source = (workers_path.parent / "sample.json").read_text(
            encoding="utf-8"
        )
        assert sample.content.replace("\r\n", "\n") == sample_source.replace(
            "\r\n", "\n"
        )
        assert json.loads(sample.content) == {
            "dataset": "synthetic-temperature-sample-v1",
            "unit": "C",
            "values": [12, 14, 16, 18],
            "limitations": [
                "Synthetic measurements; no inference about a real population."
            ],
        }
        assert verify_asset_seal(sample)
        sample_receipt, sample_contract, sample_grant = asset_production(store, sample)
        assert sample_receipt.payload["actor_id"] == "human:owner"
        assert sample_receipt.payload["signature_kind"] == "ed25519"
        assert sample_contract is None and sample_grant is None
        assert root.name == "bounded_measurement_research"
        assert root.parent_id is None
        assert root.origin == "human"
        assert root.budget == 32
        assert root.inputs == ("sample",)
        assert root.outputs == ("measurement_report",)
        assert root.tool_scope == ("summarize_sample", "convert_mean")
        assert root.labels == ("_skill_content_cli_research",)
        assert root.worker_capabilities == ("measurement.plan",)
        assert root.worker_pools == ("planning",)
        assert set(root.delegation_capabilities) == {
            "measurement.research",
            "measurement.verify",
        }
        assert set(root.delegation_pools) == {"research", "verification"}
        assert root.acceptance_policy["mode"] == "independent"
        assert root.acceptance_policy["policy_version"] == ("measurement-research-v2")
        assert root.acceptance_policy["required_attestations"] == 1
        assert root.acceptance_policy["evidence_asset_ids"] == (sample.id,)
        assert (
            root.acceptance_policy["output_shapes"]["measurement_report"]["dataset"]
            == "nonempty_string"
        )
        root_declarations = [
            record
            for record in by_type["contract.declared"]
            if record.payload["contract"]["id"] == root_id
        ]
        assert len(root_declarations) == 1
        declaration = root_declarations[0]
        declaration_publication = store.read_candidate_publication(
            declaration.payload["candidate_id"]
        )
        assert declaration.id in {record.id for record in declaration_publication}
        declaration_receipt = next(
            record
            for record in declaration_publication
            if record.record_type == "candidate.received"
        )
        declaration_head = next(
            record
            for record in declaration_publication
            if record.record_type == "candidate.committed"
        )
        assert declaration_receipt.payload["actor_id"] == "human:owner"
        assert declaration_receipt.payload["signature_kind"] == "ed25519"
        assert str(declaration_receipt.payload["signature"]).startswith("ed25519:")
        assert declaration.id in declaration_head.payload["committed_record_ids"]
        assert declaration.id in declaration_head.causal_parents
        assert store.get_worker_registrations()
        phases.append("input_and_task_publication")

        # 2. Signed Worker claims.
        grant_by_claim, submitted_claims, grants_by_request = _assert_signed_claims(
            store, root_id, by_id, by_type, contracts_by_id
        )
        assert submitted_claims
        assert len(grants_by_request) == len(by_type["claim.granted"])
        phases.append("signed_claim")

        # 3. Tool observations from real tool execution.
        observed = _golden_tool_observations(assets_by_id.values())
        assert len(observed) == 2
        observations_by_tool = defaultdict(list)
        for asset, observation in observed:
            observations_by_tool[observation["tool"]].append((asset, observation))
        assert set(observations_by_tool) == {
            "summarize_sample",
            "convert_mean",
        }
        assert len(observations_by_tool["summarize_sample"]) == 1
        assert len(observations_by_tool["convert_mean"]) == 1
        summary_asset, summary_observation = observations_by_tool["summarize_sample"][0]
        convert_asset, convert_observation = observations_by_tool["convert_mean"][0]
        expected_digest = summary_digest(4, 60.0, 15.0)
        assert summary_observation == {
            "error": "",
            "error_type": "",
            "ok": True,
            "result": json.dumps(
                {
                    "count": 4,
                    "digest": expected_digest,
                    "mean_c": 15.0,
                    "success": True,
                    "total_c": 60.0,
                },
                sort_keys=True,
                separators=(",", ":"),
            ),
            "retryable": False,
            "tool": "summarize_sample",
        }
        assert convert_observation == {
            "error": "",
            "error_type": "",
            "ok": True,
            "result": json.dumps(
                {
                    "digest": expected_digest,
                    "mean_f": 59.0,
                    "success": True,
                },
                sort_keys=True,
                separators=(",", ":"),
            ),
            "retryable": False,
            "tool": "convert_mean",
        }
        expected_tool_capability = {
            summary_asset.id: "tool:summarize_sample",
            convert_asset.id: "tool:convert_mean",
        }
        for asset, _observation in observed:
            assert asset.name.startswith("tool_observation_")
            assert asset.origin == "worker"
            assert asset.signed_by == "measurement-tools"
            assert asset.disclosure_view == "original"
            assert asset.promptable is True
            assert verify_asset_seal(asset)
            producer_contract = contracts_by_id[asset.created_by]
            assert "tool-execution" in producer_contract.worker_capabilities
            assert (
                expected_tool_capability[asset.id]
                in producer_contract.worker_capabilities
            )
            tool_receipt, tool_contract, tool_grant = asset_production(store, asset)
            assert tool_receipt.payload["actor_id"] == "measurement-tools"
            assert tool_contract.id == producer_contract.id
            assert tool_grant.payload["worker_id"] == "measurement-tools"
        tool_contracts = [
            contract
            for contract in contracts_by_id.values()
            if "tool-execution" in contract.worker_capabilities
        ]
        assert len(tool_contracts) == 3
        assert (
            len(
                [
                    request
                    for request in by_type["worker.claim.requested"]
                    if request.payload["contract_id"]
                    in {contract.id for contract in tool_contracts}
                ]
            )
            == 3
        )
        phases.append("tool_observation")

        # 4. Intentional tool schema failure and closed claim.
        assert marker.is_file()
        assert marker.read_text(encoding="utf-8") == ("simulated backend failure\n")
        failures = by_type["worker.invocation_failed"]
        assert len(failures) == 1
        failure = failures[0]
        failed_payload = failure.payload
        assert failed_payload["category"] == "worker_error:tool_schema_invalid"
        assert failed_payload["retryable"] is False
        assert failed_payload["status_code"] == 0
        assert failed_payload["worker_id"] == "measurement-tools"
        failed_contract = contracts_by_id[failed_payload["contract_id"]]
        assert failed_contract.origin == "system"
        assert "plugin:tool" in failed_contract.labels
        assert failed_contract.worker_capabilities == (
            "tool-execution",
            "tool:summarize_sample",
        )
        assert "measurement_research.tool" in failed_contract.name
        assert failed_payload["claim_id"] in grant_by_claim
        releases = [
            record
            for record in by_type["claim.released"]
            if record.payload["claim_id"] == failed_payload["claim_id"]
        ]
        assert len(releases) == 1
        release = releases[0]
        assert release.payload["worker_id"] == "measurement-tools"
        assert release.payload["contract_id"] == failed_contract.id
        assert failure.id in release.causal_parents
        failed_claim = store.get_claim(failed_contract.id)
        assert failed_claim is not None
        assert failed_claim["status"] == "released"
        failed_extinguishments = [
            record
            for record in by_type["allowance.extinguished"]
            if record.payload.get("contract_id") == failed_contract.id
        ]
        assert len(failed_extinguishments) == 1
        failed_extinguishment = failed_extinguishments[0]
        assert failed_extinguishment.payload["amount"] == (failed_contract.budget)
        assert failed_extinguishment.payload["reason"] == ("worker.invocation_failed")
        assert failure.id in failed_extinguishment.causal_parents
        assert failed_contract.id not in {
            asset.created_by for asset, _observation in observed
        }
        assert len(observed) == 2
        assert len(observed) + len(failures) == len(tool_contracts) == 3
        phases.append("intentional_failure")

        # 5. Real funded recovery publication and execution.
        recovery_contracts = [
            contract
            for contract in contracts_by_id.values()
            if ".recover." in contract.name
        ]
        assert len(recovery_contracts) == 1
        recovery = recovery_contracts[0]
        assert "measurement_research.tool.recover" in recovery.name
        assert recovery.parent_id is not None
        recovery_parent = contracts_by_id[recovery.parent_id]
        assert "continue" in recovery_parent.name
        assert recovery.budget == 1
        assert recovery.outputs == failed_contract.outputs
        assert recovery.tool_scope == failed_contract.tool_scope
        assert recovery.labels == failed_contract.labels
        assert recovery.worker_capabilities == (
            "tool-execution",
            "tool:summarize_sample",
        )
        lineage = task_lineage(store, failed_contract.id)
        recovery_edges = [
            edge
            for edge in lineage["data"]["edges"]
            if edge["kind"] == "recovery_publication"
            and edge["source_contract_id"] == failed_contract.id
            and edge["target_contract_id"] == recovery.id
        ]
        assert len(recovery_edges) == 1
        assert lineage["data"]["issues"] == []
        recovery_reservations = [
            record
            for record in by_type["allowance.reserved"]
            if record.payload.get("child_contract_id") == recovery.id
        ]
        assert len(recovery_reservations) == 1
        recovery_reservation = recovery_reservations[0]
        assert recovery_reservation.payload["source_contract_id"] == (
            recovery.parent_id
        )
        assert recovery_reservation.payload["amount"] == recovery.budget
        recovery_grants = [
            record
            for record in by_type["allowance.granted"]
            if record.payload.get("contract_id") == recovery.id
        ]
        assert len(recovery_grants) == 1
        recovery_grant = recovery_grants[0]
        assert recovery_grant.payload["amount"] == recovery.budget
        assert recovery_grant.payload["source_contract_id"] == (recovery.parent_id)
        assert (
            recovery_grant.payload["reservation_id"]
            == (recovery_reservation.payload["reservation_id"])
        )
        assert recovery_reservation.id in recovery_grant.causal_parents
        assert summary_asset.created_by == recovery.id
        recovery_declarations = [
            record
            for record in by_type["contract.declared"]
            if record.payload["contract"]["id"] == recovery.id
        ]
        assert len(recovery_declarations) == 1
        recovery_declaration = recovery_declarations[0]
        recovery_publication = store.read_candidate_publication(
            recovery_declaration.payload["candidate_id"]
        )
        assert recovery_declaration.id in {record.id for record in recovery_publication}
        assert {
            "candidate.received",
            "candidate.committed",
            "contract.declared",
        } <= {record.record_type for record in recovery_publication}
        recovery_receipt = next(
            record
            for record in recovery_publication
            if record.record_type == "candidate.received"
        )
        assert recovery_receipt.payload["signature_kind"] == "ed25519"
        assert str(recovery_receipt.payload["signature"]).startswith("ed25519:")
        assert not any(
            "plugin:replan" in contract.labels for contract in contracts_by_id.values()
        )
        phases.append("funded_recovery")

        # 6. Qualified business output and evidence.
        reports = [
            asset
            for asset in assets_by_id.values()
            if asset.name == "measurement_report" and asset.origin == "worker"
        ]
        assert len(reports) == 1
        report = reports[0]
        assert report.signed_by == "test-researcher"
        assert report.disclosure_view == "original"
        assert report.promptable is True and report.tombstoned is False
        assert verify_asset_seal(report)
        report_payload = json.loads(report.content)
        assert report_payload == {
            "count": 4,
            "dataset": "synthetic-temperature-sample-v1",
            "limitations": [
                "Synthetic measurements; no inference about a real population."
            ],
            "mean_c": 15.0,
            "mean_f": 59.0,
            "observation_asset_ids": [
                summary_asset.id,
                convert_asset.id,
            ],
            "sample_asset_id": sample.id,
        }
        evidence_assets = store.get_assets_by_name("measurement_evidence")
        assert len(evidence_assets) == 1
        evidence = evidence_assets[0]
        assert evidence.signed_by == "test-researcher"
        assert evidence.created_by == report.created_by
        assert verify_asset_seal(evidence)
        assert json.loads(evidence.content) == {
            "observations": [
                {
                    "asset_id": summary_asset.id,
                    "observation": summary_observation,
                },
                {
                    "asset_id": convert_asset.id,
                    "observation": convert_observation,
                },
            ],
            "sample_asset_id": sample.id,
        }
        producer = contracts_by_id[report.created_by]
        assert producer.origin == "continuation"
        assert "measurement.research" in producer.worker_capabilities
        assert set(producer.outputs) == {
            "measurement_report",
            "measurement_evidence",
        }
        report_receipt, report_contract, report_grant = asset_production(store, report)
        researcher_registration = store.get_worker_registration("test-researcher")
        assert report_receipt.payload["actor_id"] == "test-researcher"
        assert report_receipt.payload["signature_kind"] == "ed25519"
        assert report_receipt.payload["key_id"] == researcher_registration.key_id
        assert report_contract.id == producer.id
        assert report_grant.payload["worker_id"] == "test-researcher"
        assert report_grant.payload["contract_id"] == producer.id
        evidence_receipt, evidence_contract, evidence_grant = asset_production(
            store, evidence
        )
        assert evidence_receipt.payload["actor_id"] == "test-researcher"
        assert evidence_contract.id == producer.id
        assert evidence_grant.payload["claim_id"] == (report_grant.payload["claim_id"])
        checked = check_measurements(sample, report, evidence)
        assert list(checked) == [summary_asset.id, convert_asset.id]
        assert checked[summary_asset.id] == summary_observation
        assert checked[convert_asset.id] == convert_observation
        phases.append("qualified_output")

        # 7. Independent acceptance by the separate verifier Worker.
        verifier_contracts = [
            contract
            for contract in contracts_by_id.values()
            if "measurement.verify" in contract.worker_capabilities
        ]
        assert len(verifier_contracts) == 1
        verifier_contract = verifier_contracts[0]
        assert verifier_contract.name == "measurement_verifier"
        assert verifier_contract.outputs == ("verification_receipt",)
        assert set(verifier_contract.inputs) == {
            "sample",
            "measurement_report",
            "measurement_evidence",
        }
        assert verifier_contract.worker_pools == ("verification",)
        assert verifier_contract.acceptance_policy is None
        assert json.loads(verifier_contract.description) == {
            "parent_contract_id": root_id
        }
        receipts = store.get_assets_by_name("verification_receipt")
        assert len(receipts) == 1
        verifier_receipt = receipts[0]
        assert verifier_receipt.signed_by == "measurement-verifier"
        assert verifier_receipt.created_by == verifier_contract.id
        assert verify_asset_seal(verifier_receipt)
        assert json.loads(verifier_receipt.content) == {
            "evidence_asset_id": evidence.id,
            "observation_asset_ids": [
                summary_asset.id,
                convert_asset.id,
            ],
            "original_observations_checked": False,
            "report_asset_id": report.id,
            "sample_asset_id": sample.id,
            "verdict": "accepted",
        }
        verifier_receipt_witness, verifier_contract_witness, verifier_grant = (
            asset_production(store, verifier_receipt)
        )
        assert verifier_receipt_witness.payload["actor_id"] == "measurement-verifier"
        assert verifier_receipt_witness.payload["signature_kind"] == "ed25519"
        assert verifier_contract_witness.id == verifier_contract.id
        assert verifier_grant.payload["worker_id"] == "measurement-verifier"
        assert verifier_receipt_witness.payload["actor_id"] != (report.signed_by)
        attestations = [
            record
            for record in by_type["asset.attested"]
            if record.payload.get("contract_id") == root_id
            and record.payload.get("output_name") == "measurement_report"
        ]
        assert len(attestations) == 1
        assert len(by_type["asset.attested"]) == 1
        attestation = attestations[0]
        attestation_payload = attestation.payload
        assert attestation_payload["asset_id"] == report.id
        assert attestation_payload["verdict"] == "accepted"
        assert attestation_payload["policy_version"] == ("measurement-research-v2")
        assert attestation_payload["evidence_asset_ids"] == (sample.id,)
        assert attestation_payload["verifier_actor_id"] == ("measurement-verifier")
        assert (
            attestation_payload["verifier_key_id"]
            == store.get_worker_registration("measurement-verifier").key_id
        )
        assert attestation_payload["verifier_actor_id"] != report.signed_by
        attestation_head = _assert_committed_member(by_type, attestation)
        assert (
            attestation_head.payload["candidate_id"]
            == (verifier_receipt_witness.payload["candidate_id"])
        )
        qualifications = [
            record
            for record in by_type["output.qualified"]
            if record.payload.get("contract_id") == root_id
            and record.payload.get("output_name") == "measurement_report"
        ]
        assert len(qualifications) == 1
        assert len(by_type["output.qualified"]) == 1
        qualification = qualifications[0]
        assert qualification.payload["asset_id"] == report.id
        assert qualification.payload["policy_id"] == (attestation_payload["policy_id"])
        assert qualification.payload["verifier_actor_ids"] == (
            attestation_payload["verifier_actor_id"],
        )
        assert qualification.causal_parents == (attestation.id,)
        assert (
            _assert_committed_member(by_type, qualification).id == attestation_head.id
        )
        status = project_task_status(root, store)
        assert status["status"] == "completed"
        assert status["terminal"] is True
        assert status["ok"] is True
        assert status["outputs_satisfied"] is True
        assert status["outputs"] == {"measurement_report": report.id}
        assert status["qualification_pending_outputs"] == {}
        assert status["rejection_count"] == 0
        assert selected_output_assets(root, store) == {"measurement_report": report}
        _assert_allowance_conservation(store, contracts_by_id.values(), rows, root)
        trace_record_count = len(by_type["trace.recorded"])
        assert trace_record_count > 0
        phases.append("independent_acceptance")

        # Sealed control value sharing the output name must never be selected
        # or exported; it lives in the same Store for disclosure assertions.
        revision_before_sealed = store.get_runtime_revision()
        sealed = _publish_sealed_control(store, workspace, monkeypatch, sealed_marker)
        assert sealed.name == "measurement_report"
        assert sealed.disclosure_view == "sealed"
        assert sealed.promptable is False
        assert sealed.content == sealed_marker
        assert verify_asset_seal(sealed)
        sealed_receipt, sealed_contract, sealed_grant = asset_production(store, sealed)
        assert sealed_receipt.payload["actor_id"] == "human:owner"
        assert sealed_contract is None and sealed_grant is None
        assert len(store.get_assets_by_name("measurement_report")) == 2
        assert selected_output_assets(root, store) == {"measurement_report": report}
        expected_revision = store.get_runtime_revision()
        assert expected_revision > revision_before_sealed
        expected_digest = store.runtime_materialization_digest()
        expected_contract_ids = tuple(
            sorted(contract.id for contract in store.get_all_contracts())
        )
        expected_asset_ids = tuple(sorted(asset.id for asset in store.get_all_assets()))
    post_sealed_sha = sha256_file(store_path)
    assert directory_listing(aig_dir) == [
        "identity",
        "store.db",
        "worker-logs",
    ]

    # 8. Exact export of only the policy-qualified original report.
    export_path = tmp_path / "golden-measurement-report.json"
    runner = CliRunner()
    exported = runner.invoke(
        cli,
        [
            "-C",
            str(workspace),
            "task",
            "result",
            root_id,
            "--output",
            "measurement_report",
            "--to",
            str(export_path),
            "--json",
        ],
    )
    assert exported.exit_code == 0, exported.output
    export_envelope = json.loads(exported.output)
    assert export_envelope["ok"] is True
    export_data = export_envelope["data"]
    assert export_data["contract_id"] == root_id
    assert export_data["status"] == "completed"
    assert len(export_data["outputs"]) == 1
    export_metadata = export_data["outputs"][0]
    assert export_metadata["name"] == "measurement_report"
    assert export_metadata["asset_id"] == report.id
    assert export_metadata["content_type"] == "text"
    assert export_metadata["origin"] == "worker"
    assert export_metadata["created_by"] == report.created_by
    assert export_metadata["content_bytes"] == len(report.content.encode("utf-8"))
    assert export_metadata["content_hash"] == report.content_hash
    assert export_data["written_path"] == str(export_path)
    assert export_path.read_bytes() == report.content.encode("utf-8")
    assert json.loads(export_path.read_text(encoding="utf-8")) == (report_payload)
    assert export_metadata["asset_id"] != sealed.id
    assert sealed_marker not in exported.output
    assert sealed_marker not in export_path.read_text(encoding="utf-8")
    assert sha256_file(store_path) == post_sealed_sha
    phases.append("exact_export")

    # 9. Read-only audit, reopen, replay and reconstruction of the original Store.
    transient_after_export = sorted(
        set(directory_listing(aig_dir)) - {"identity", "store.db", "worker-logs"}
    )
    assert set(transient_after_export) <= {"store.db-wal", "store.db-shm"}
    cleanup_transient_sidecars(
        store_path,
        baseline_names={"identity", "store.db", "worker-logs"},
    )
    baseline_names = directory_listing(aig_dir)
    assert baseline_names == ["identity", "store.db", "worker-logs"]
    baseline_sha = sha256_file(store_path)
    assert baseline_sha == post_sealed_sha

    # 9a. Exact authenticated Candidate replay on an independent Store copy.
    replay_original_sha = sha256_file(store_path)
    replay_copy_path = tmp_path / "golden-replay-copy.sqlite"
    shutil.copyfile(store_path, replay_copy_path)
    replay_copy_sha = sha256_file(replay_copy_path)
    with SQLiteStore(str(replay_copy_path)) as replay_store:
        replay_genesis = load_genesis(replay_store)
        assert replay_genesis.id == genesis.id
        replay_before = _golden_state(replay_store, root_id)
        publication_before = replay_store.read_candidate_publication(
            replayed_candidate.id
        )
        assert publication_before
        original_receipts = [
            record
            for record in publication_before
            if record.record_type == "candidate.received"
        ]
        original_heads = [
            record
            for record in publication_before
            if record.record_type == "candidate.committed"
        ]
        assert len(original_receipts) == 1
        assert len(original_heads) == 1
        original_receipt = original_receipts[0]
        original_head = original_heads[0]
        assert original_receipt.payload["candidate_id"] == replayed_candidate.id
        assert original_receipt.payload["actor_id"] == replayed_candidate.actor_id
        assert original_receipt.payload["key_id"] == replayed_candidate.key_id
        assert original_receipt.payload["signature"] == (replayed_candidate.signature)
        assert original_head.payload["candidate_id"] == replayed_candidate.id
        original_member_ids = tuple(original_head.payload["committed_record_ids"])
        assert len(original_member_ids) >= 4
        assert publication_before[0] == original_receipt
        assert publication_before[-1] == original_head
        effective_keys = load_effective_actor_keys(replay_store, replay_genesis)
        current_key = next(
            key
            for key in effective_keys
            if key.actor_id == replayed_candidate.actor_id
            and key.key_id == replayed_candidate.key_id
        )
        assert current_key.revoked is False
        assert current_key.kind == replayed_candidate.signature_kind
        assert "worker.submit" in current_key.capabilities
        registration = replay_store.get_worker_registration(replayed_candidate.actor_id)
        assert registration is not None and registration.enabled
        assert registration.key_id == replayed_candidate.key_id

        def forbid_fresh_predicate():
            raise AssertionError(
                "authenticated replay must not evaluate a fresh-action predicate"
            )

        replay_decision = CandidateCommitter(replay_store, replay_store).commit(
            replayed_candidate,
            replay_genesis,
            validate_fresh=forbid_fresh_predicate,
        )
        replay_after = _golden_state(replay_store, root_id)
    replay_original_sha_after = sha256_file(store_path)
    replay_copy_sha_after = sha256_file(replay_copy_path)
    assert replay_decision.accepted is True
    assert replay_decision.replayed is True
    assert replay_decision.candidate_id == replayed_candidate.id
    assert replay_decision.runtime_records == publication_before
    replay_receipts = [
        record
        for record in replay_decision.runtime_records
        if record.record_type == "candidate.received"
    ]
    replay_heads = [
        record
        for record in replay_decision.runtime_records
        if record.record_type == "candidate.committed"
    ]
    assert replay_receipts == [original_receipt]
    assert replay_heads == [original_head]
    assert replay_decision.runtime_records[0] == publication_before[0]
    assert replay_decision.runtime_records[-1] == publication_before[-1]
    replay_member_ids = tuple(
        record.id for record in replay_decision.runtime_records[1:-1]
    )
    assert replay_member_ids == original_member_ids
    assert all(
        replayed == original
        for replayed, original in zip(
            replay_decision.runtime_records,
            publication_before,
            strict=True,
        )
    )
    assert {
        "asset.attested",
        "output.qualified",
        "asset.committed",
        "claim.submitted",
    } <= {record.record_type for record in replay_decision.runtime_records}
    assert replay_after == replay_before
    assert replay_after["revision"] == replay_before["revision"]
    assert replay_after["record_count"] == replay_before["record_count"]
    assert replay_after["record_ids"] == replay_before["record_ids"]
    assert replay_after["digest"] == replay_before["digest"]
    assert replay_after["allowance"] == replay_before["allowance"]
    assert replay_after["status"] == replay_before["status"]
    assert replay_after["selected_outputs"] == replay_before["selected_outputs"]
    assert replay_after["tool_observations"] == replay_before["tool_observations"]
    assert replay_after["failed_invocations"] == replay_before["failed_invocations"]
    assert replay_original_sha_after == replay_original_sha == baseline_sha
    assert replay_copy_sha_after == replay_copy_sha

    # 9b. Cheap negative: tampered signature must be audit-only, no effect.
    negative_path = tmp_path / "golden-replay-negative.sqlite"
    shutil.copyfile(store_path, negative_path)
    with SQLiteStore(str(negative_path)) as negative_store:
        negative_genesis = load_genesis(negative_store)
        negative_before = _golden_state(negative_store, root_id)
        prefix, _, signature_body = replayed_candidate.signature.partition(":")
        assert prefix == "ed25519" and signature_body
        replacement = "A" if signature_body[0] != "A" else "B"
        tampered_candidate = replace(
            replayed_candidate,
            signature=f"{prefix}:{replacement}{signature_body[1:]}",
        )
        assert tampered_candidate.id == replayed_candidate.id
        assert tampered_candidate.signature != replayed_candidate.signature
        negative_decision = CandidateCommitter(negative_store, negative_store).commit(
            tampered_candidate, negative_genesis
        )
        negative_after = _golden_state(negative_store, root_id)
        negative_records = tuple(
            record for _, record in negative_store.scan_runtime_records()
        )
    assert negative_decision.accepted is False
    assert negative_decision.replayed is False
    assert negative_decision.assets == ()
    assert negative_decision.contracts == ()
    rejection_records = [
        record
        for record in negative_decision.runtime_records
        if record.record_type == "candidate.authentication_rejected"
    ]
    assert len(rejection_records) == 1
    assert "signature" in str(rejection_records[0].payload["reason"]).lower()
    assert {record.record_type for record in negative_decision.runtime_records} <= {
        "candidate.authentication_rejected",
        "trace.recorded",
    }
    assert _golden_business_state(negative_after) == _golden_business_state(
        negative_before
    )
    negative_before_ids = set(negative_before["record_ids"])
    new_negative_records = [
        record for record in negative_records if record.id not in negative_before_ids
    ]
    assert new_negative_records
    assert {record.record_type for record in new_negative_records} <= {
        "candidate.authentication_rejected",
        "trace.recorded",
    }
    assert (
        sum(
            1
            for record in negative_records
            if record.record_type == "candidate.received"
            and record.payload.get("candidate_id") == replayed_candidate.id
        )
        == 1
    )
    assert (
        sum(
            1
            for record in negative_records
            if record.record_type == "candidate.committed"
            and record.payload.get("candidate_id") == replayed_candidate.id
        )
        == 1
    )
    assert sha256_file(store_path) == baseline_sha

    audit_result = runner.invoke(
        cli, ["-C", str(workspace), "task", "audit", root_id, "--json"]
    )
    assert audit_result.exit_code == 0, audit_result.output
    audit_payload = json.loads(audit_result.output)
    assert audit_payload["task"]["status"] == "completed"
    assert audit_payload["task"]["outputs_satisfied"] is True
    assert sealed_marker not in audit_result.output
    status_result = runner.invoke(
        cli, ["-C", str(workspace), "task", "status", root_id, "--json"]
    )
    assert status_result.exit_code == 0, status_result.output
    status_payload = json.loads(status_result.output)
    assert status_payload["status"] == "completed"
    assert status_payload["integrity"]["consistent"] is True
    assert sealed_marker not in status_result.output
    acceptance_result = runner.invoke(
        cli,
        [
            "--offline",
            "-C",
            str(workspace),
            "task",
            "acceptance",
            root_id,
            "--json",
        ],
    )
    assert acceptance_result.exit_code == 0, acceptance_result.output
    acceptance_payload = json.loads(acceptance_result.output)
    assert acceptance_payload["contract_id"] == root_id
    assert acceptance_payload["root_contract_id"] == root_id
    assert acceptance_payload["mode"] == "independent"
    assert acceptance_payload["revision"] == expected_revision
    assert len(acceptance_payload["outputs"]) == 1
    accepted_output = acceptance_payload["outputs"][0]
    assert accepted_output["output_name"] == "measurement_report"
    assert accepted_output["status"] == "satisfied"
    assert accepted_output["asset_id"] == report.id
    accepted_candidates = {
        item["asset_id"]: item for item in accepted_output["candidates"]
    }
    assert accepted_candidates[report.id]["status"] == "satisfied"
    assert accepted_candidates[report.id]["accepted_verifier_actor_ids"] == [
        "measurement-verifier"
    ]
    assert accepted_candidates[sealed.id]["status"] != "satisfied"
    assert sealed_marker not in acceptance_result.output
    sessions_dir = workspace / ".aig" / "sessions"
    traces_dir = workspace / ".aig" / "traces"
    assert not sessions_dir.exists()
    assert not traces_dir.exists()
    replay_sha_before = sha256_file(store_path)
    replay_result = runner.invoke(
        cli, ["-C", str(workspace), "replay", "--all", "--json"]
    )
    assert replay_result.exit_code == 0, replay_result.output
    replay_payload = json.loads(replay_result.output)
    # Unmet capability recorded explicitly: a configured run records
    # trace.recorded facts in SQLite but never writes SessionStore manifests or
    # JsonLTraceStore JSONL exports (cli/run.py's configured branch returns
    # before the quick-goal session block), while replay_all only scans
    # .aig/sessions (core/replay.py). Assert this exact behavior until a
    # production slice adds a replayable configured-run session export.
    assert replay_payload == []
    assert not sessions_dir.exists()
    assert not traces_dir.exists()
    assert sha256_file(store_path) == replay_sha_before
    assert sealed_marker not in replay_result.output
    asset_show = runner.invoke(
        cli,
        [
            "-C",
            str(workspace),
            "asset",
            "show",
            "--id",
            sealed.id,
            "--json",
        ],
    )
    assert asset_show.exit_code == 0, asset_show.output
    shown_sealed = json.loads(asset_show.output)
    assert shown_sealed["content"] == "[redacted]"
    assert shown_sealed["disclosure_view"] == "sealed"
    assert shown_sealed["promptable"] is False
    assert sealed_marker not in asset_show.output

    with SQLiteStore(str(store_path), read_only=True) as ro_store:
        assert ro_store.get_runtime_revision() == expected_revision
        assert (
            tuple(sorted(contract.id for contract in ro_store.get_all_contracts()))
            == expected_contract_ids
        )
        assert (
            tuple(sorted(asset.id for asset in ro_store.get_all_assets()))
            == expected_asset_ids
        )
        integrity = check_store_integrity(ro_store)
        assert integrity["consistent"] is True
        assert integrity["invalid_runtime_record_count"] == 0
        assert integrity["materializations_match"] is True
        assert ro_store.get_asset(report.id).content == report.content
        assert ro_store.get_asset(sealed.id).disclosure_view == "sealed"
    snapshot = SQLiteStore.snapshot_from_path(store_path)
    try:
        assert snapshot.get_runtime_revision() == expected_revision
        assert snapshot.runtime_materialization_digest() == expected_digest
        assert (
            tuple(sorted(contract.id for contract in snapshot.get_all_contracts()))
            == expected_contract_ids
        )
        assert (
            tuple(sorted(asset.id for asset in snapshot.get_all_assets()))
            == expected_asset_ids
        )
        assert snapshot.get_asset(report.id).content == report.content
    finally:
        snapshot.close()

    reconstruction_dir = tmp_path / "golden-reconstruction"
    reconstruction = verify_reconstruction(store_path, reconstruction_dir)
    assert reconstruction["status"] == "passed"
    assert reconstruction["records_unchanged"] is True
    from aigineering.core.sqlite_migrations import CURRENT_SCHEMA_VERSION

    assert reconstruction["schema_version"] == CURRENT_SCHEMA_VERSION
    assert reconstruction["before_digest"] == (reconstruction["after_digest"])
    assert reconstruction["before_digest"] == expected_digest
    assert "runtime_records" not in reconstruction["changed_tables"]
    assert reconstruction["before_tables"]["assets"]["rows"] == len(expected_asset_ids)
    manifest_text = (reconstruction_dir / "manifest.json").read_text(encoding="utf-8")
    assert sealed_marker not in manifest_text
    assert (reconstruction_dir / "before.sqlite").is_file()
    assert (reconstruction_dir / "rebuilt.sqlite").is_file()

    copy_path = tmp_path / "golden-rebuild-copy.sqlite"
    shutil.copyfile(store_path, copy_path)
    with SQLiteStore(str(copy_path)) as copy_store:
        assert copy_store.get_runtime_revision() == expected_revision
        assert copy_store.runtime_materialization_digest() == expected_digest
        rebuilt_digest = copy_store.rebuild_runtime_materializations()
        assert rebuilt_digest == expected_digest
        assert copy_store.runtime_materialization_digest() == expected_digest
        assert copy_store.get_runtime_revision() == expected_revision
        assert (
            tuple(sorted(contract.id for contract in copy_store.get_all_contracts()))
            == expected_contract_ids
        )
        assert (
            tuple(sorted(asset.id for asset in copy_store.get_all_assets()))
            == expected_asset_ids
        )
        assert copy_store.get_asset(report.id).content == report.content
    assert sha256_file(store_path) == baseline_sha

    if mode == "redis":
        redis_status = runner.invoke(
            cli, ["-C", str(workspace), "redis", "status", "--json"]
        )
        assert redis_status.exit_code == 0, redis_status.output
        redis_payload = json.loads(redis_status.output)
        assert redis_payload["backend"] == "redis"
        assert redis_payload["available"] is True
        assert redis_payload["required"] is True
        assert redis_payload["current"] is True
        assert redis_payload["authoritative_revision"] == expected_revision
        assert redis_payload["watermark"] == expected_revision
        redis_rebuild = runner.invoke(
            cli, ["-C", str(workspace), "redis", "rebuild", "--json"]
        )
        assert redis_rebuild.exit_code == 0, redis_rebuild.output
        rebuilt_payload = json.loads(redis_rebuild.output)
        assert rebuilt_payload["ok"] is True
        assert rebuilt_payload["current"] is True
        assert rebuilt_payload["required"] is True
        assert rebuilt_payload["authoritative_revision"] == expected_revision
        assert rebuilt_payload["rebuilt_digest"]
        assert sealed_marker not in redis_status.output
        assert sealed_marker not in redis_rebuild.output

    assert sha256_file(store_path) == baseline_sha
    current_names = directory_listing(aig_dir)
    extras = sorted(set(current_names) - set(baseline_names))
    assert set(extras) <= {"store.db-wal", "store.db-shm"}
    assert set(baseline_names) <= set(current_names)
    if (aig_dir / "store.db-wal").exists():
        assert (aig_dir / "store.db-wal").stat().st_size == 0
    removed_sidecars = cleanup_transient_sidecars(
        store_path, baseline_names=set(baseline_names)
    )
    assert sorted(removed_sidecars) == extras
    assert directory_listing(aig_dir) == baseline_names
    assert sha256_file(store_path) == baseline_sha
    record_golden_event(
        {
            "mode": mode,
            "domain_id": genesis.id,
            "root_contract_id": root_id,
            "report_asset_id": report.id,
            "sealed_asset_id": sealed.id,
            "expected_revision": expected_revision,
            "expected_digest": expected_digest,
            "trace_record_count": trace_record_count,
            "replay_exit_code": replay_result.exit_code,
            "replay_output": replay_payload,
            "replay_configured_run": (
                "diagnostic-only session replay: aig run --config writes no "
                ".aig/sessions manifest or trace JSONL export; aig replay --all "
                "returns [] (exit 0); authenticated Candidate replay is asserted "
                "separately on an independent Store copy"
            ),
            "authenticated_replay": {
                "candidate_id": replayed_candidate.id,
                "actor_id": replayed_candidate.actor_id,
                "effect_types": [
                    effect.effect_type for effect in replayed_candidate.effects
                ],
                "replayed": replay_decision.replayed,
                "accepted": replay_decision.accepted,
                "receipt_id": original_receipt.id,
                "head_id": original_head.id,
                "member_count": len(original_member_ids),
                "receipt_head_members_equal": (
                    replay_decision.runtime_records == publication_before
                ),
                "revision_before": replay_before["revision"],
                "revision_after": replay_after["revision"],
                "fact_count_before": replay_before["record_count"],
                "fact_count_after": replay_after["record_count"],
                "original_store_sha_before": replay_original_sha,
                "original_store_sha_after": replay_original_sha_after,
                "copy_sha_before": replay_copy_sha,
                "copy_sha_after": replay_copy_sha_after,
                "negative_accepted": negative_decision.accepted,
                "negative_record_types": sorted(
                    {record.record_type for record in new_negative_records}
                ),
            },
            "export_transient_sidecars": transient_after_export,
            "audit_transient_sidecars": extras,
            "phases": list(phases) + ["read_only_audit_reopen_replay_rebuild"],
        }
    )
    phases.append("read_only_audit_reopen_replay_rebuild")
    assert phases == [
        "input_and_task_publication",
        "signed_claim",
        "tool_observation",
        "intentional_failure",
        "funded_recovery",
        "qualified_output",
        "independent_acceptance",
        "exact_export",
        "read_only_audit_reopen_replay_rebuild",
    ]
