"""Shared task views for submitted Worker claims and pending qualification."""

from __future__ import annotations

import json
from dataclasses import replace

import click
from click.testing import CliRunner
import pytest

from aigineering.cli import task_board as task_board_cli
from aigineering.cli.run import _finish_target_run
from aigineering.core.control_plane import (
    build_control_plane_asset,
    build_control_plane_contract,
)
from aigineering.core.sqlite_store import SQLiteStore
from aigineering.protocol.types import Candidate
from aigineering.runtime import claim_next_package, execute_claimed_package
from aigineering.task_views import project_task_status
from aigineering.task_view_query import load_task_view_query_context
from conftest import candidate_runtime, hosted_worker


class _OutputWorker:
    def __init__(self, worker_id: str, outputs: dict[str, str]):
        self.worker_id = worker_id
        self.outputs = outputs

    def invoke(self, contract, disclosed_assets):
        del contract, disclosed_assets
        return Candidate(
            worker_id=self.worker_id,
            raw_output="/exec " + json.dumps({"outputs": self.outputs}),
        )


def _publish_task(
    store, publisher, *, name, outputs, policy=None, context_ids=(), parent_id=None
):
    contract = build_control_plane_contract(
        name=name,
        description="Publish the declared task output for a view regression fixture.",
        outputs=tuple(outputs),
        budget=5,
        acceptance_policy=policy,
        context_asset_ids=tuple(context_ids),
    )
    if parent_id is not None:
        contract = replace(contract, id="", parent_id=parent_id)
    return publisher.accept_contract(contract)


def _run(store, publisher, worker, contract, monkeypatch):
    monkeypatch.setattr(
        "aigineering.runtime_services.sync_runtime", lambda *_a, **_k: None
    )
    host = hosted_worker(
        store,
        worker,
        genesis=publisher.genesis,
        authority_key=publisher.actor_key,
        authority_signer=publisher.signer,
    )
    claimed = claim_next_package(
        store, worker_id=host.worker_id, contract_id=contract.id
    )
    assert claimed is not None
    result = execute_claimed_package(claimed, host, store)
    return result


def _independent_policy(publisher, *, output_shapes=None):
    rubric = publisher.accept_asset(
        build_control_plane_asset(
            name="view_rubric", content="Check each declared output."
        )
    )
    evidence = publisher.accept_asset(
        build_control_plane_asset(
            name="view_evidence", content="Frozen evidence for the view fixture."
        )
    )
    policy = {
        "mode": "independent",
        "policy_version": "submitted-view-v1",
        "required_attestations": 1,
        "verifier_capabilities": ["verify.human"],
        "rubric_asset_ids": [rubric.id],
        "evidence_asset_ids": [evidence.id],
    }
    if output_shapes is not None:
        policy["output_shapes"] = output_shapes
    return policy, (rubric.id, evidence.id)


def test_signed_submitted_independent_outputs_are_a_qualification_blocker(
    tmp_path, monkeypatch
):
    database = tmp_path / "submitted.sqlite"
    store = SQLiteStore(db_path=str(database))
    publisher = candidate_runtime(store)
    policy, _context_ids = _independent_policy(publisher)
    contract = _publish_task(
        store,
        publisher,
        name="submitted-report",
        outputs=("summary", "appendix"),
        policy=policy,
    )
    worker = _OutputWorker(
        "worker:submitted-output",
        {"summary": "A bounded report.", "appendix": "A cited appendix."},
    )
    result = _run(store, publisher, worker, contract, monkeypatch)
    assert result["status"] == "accepted"
    original_outputs = {
        asset.name: asset.id
        for asset in store.get_all_assets()
        if asset.created_by == contract.id and asset.name in {"summary", "appendix"}
    }
    publisher.accept_asset(
        build_control_plane_asset(name="summary", content="Unrelated same-name noise.")
    )
    before_revision = store.get_runtime_revision()
    before_records = [record.id for _, record in store.scan_runtime_records()]
    store.close()

    reopened = SQLiteStore(db_path=str(database))
    contract = reopened.get_contract(contract.id)
    assert contract is not None
    status = project_task_status(contract, reopened)
    query_context = load_task_view_query_context(reopened)
    aggregate_status = project_task_status(
        contract,
        reopened,
        projection_context=query_context.effect_projection,
        query_context=query_context,
    )
    assert aggregate_status == status
    assert status["status"] == "submitted"
    assert status["outputs_satisfied"] is False
    assert status["blockers"].count("qualification:independent_acceptance") == 1
    assert "submitted_without_recovery" not in {
        risk["code"] for risk in status["silent_failure_risks"]
    }
    output_assets = {
        asset.name: asset.id
        for asset in reopened.get_all_assets()
        if asset.name in {"summary", "appendix"}
    }
    assert set(status["outputs"]) == {"summary", "appendix"}
    assert status["outputs"] == output_assets
    assert status["qualification_pending_outputs"] == original_outputs

    from aigineering.cli import task as task_cli

    class _NoopCollaboration:
        def sync(self):
            return None

    def board_snapshot():
        snapshot = SQLiteStore.snapshot_from_path(database)
        return (
            snapshot,
            None,
            snapshot.get_all_contracts(),
            snapshot.get_runtime_revision(),
        )

    monkeypatch.setattr(task_board_cli, "_snapshot_context", board_snapshot)
    monkeypatch.setattr(
        task_board_cli, "collaboration_service", lambda _store: _NoopCollaboration()
    )
    board_group = click.Group("task")
    task_board_cli.register_task_board_commands(board_group)
    ready = CliRunner().invoke(board_group, ["list", "--status", "ready", "--json"])
    assert ready.exit_code == 0, ready.output
    assert contract.id not in {
        row["contract_id"] for row in json.loads(ready.output)["data"]["tasks"]
    }
    submitted = CliRunner().invoke(
        board_group, ["list", "--status", "submitted", "--json"]
    )
    assert submitted.exit_code == 0, submitted.output
    assert contract.id in {
        row["contract_id"] for row in json.loads(submitted.output)["data"]["tasks"]
    }

    monkeypatch.setattr(
        task_cli,
        "SQLiteStore",
        lambda _path, *, read_only: SQLiteStore(str(database), read_only=read_only),
    )
    monkeypatch.setattr(
        task_cli, "collaboration_service", lambda _store: _NoopCollaboration()
    )
    waited = CliRunner().invoke(
        task_cli.task_group,
        ["wait", contract.id, "--timeout", "0", "--json"],
    )
    assert waited.exit_code == 1
    wait_status = json.loads(waited.output)
    assert wait_status["status"] == "submitted"
    assert "qualification:independent_acceptance" in wait_status["blockers"]

    @click.command()
    def target_result():
        _finish_target_run(status, 0, stop_reason="idle", json_output=True)

    target = CliRunner().invoke(target_result)
    assert target.exit_code == 1
    guidance = json.loads(target.output)["next_step"]
    assert "independent qualification" in guidance
    assert "Do not rerun or reset" in guidance

    digest_before = reopened.runtime_materialization_digest()
    rebuilt_before = reopened.get_runtime_revision()
    rebuilt_ids_before = [record.id for _, record in reopened.scan_runtime_records()]
    reopened.rebuild_runtime_materializations()
    assert reopened.runtime_materialization_digest() == digest_before
    assert reopened.get_runtime_revision() == rebuilt_before == before_revision
    assert [
        record.id for _, record in reopened.scan_runtime_records()
    ] == before_records
    assert rebuilt_ids_before == before_records
    rebuilt = project_task_status(contract, reopened)
    assert rebuilt["status"] == "submitted"
    assert rebuilt["blockers"] == status["blockers"]
    reopened.close()


@pytest.mark.parametrize("disclosure_policy", [None, {"required_signer": "reviewer"}])
def test_pending_view_accepts_admitted_graph_without_a_target_claim(
    tmp_path, disclosure_policy
):
    from test_shared_definition_output import _world, _graph_output_effects

    store, publisher, actors = _world(tmp_path)
    policy = {
        "mode": "independent",
        "policy_version": "any-source-view",
        "verifier_capabilities": ["policy.review"],
        "required_attestations": 1,
    }
    task = publisher.accept_contract(
        build_control_plane_contract(
            name="any-source target",
            outputs=("final",),
            budget=5,
            acceptance_policy=policy,
            sensitive_input_policy=disclosure_policy,
        )
    )
    _definition, _content, _assertion, effects = _graph_output_effects(
        publisher,
        actors["worker:external"],
        name="final",
        content_text="Admitted external output",
        source_uri="independent-external-task",
    )
    publication = publisher.publisher.publish(effects, idempotency_key="external-graph")
    assert publication.accepted
    asset = publication.assets[0]
    assert store.get_claim(task.id) is None
    before = tuple(store.scan_runtime_records())
    status = project_task_status(task, store)
    assert status["status"] != "completed"
    assert status["qualification_pending_outputs"] == {"final": asset.id}
    assert "qualification:independent_acceptance" in status["blockers"]
    assert "disclosure_rejected" not in status["blockers"]
    assert tuple(store.scan_runtime_records()) == before
    assert status["outputs_satisfied"] is False
    store.close()


def test_incomplete_outputs_and_foreign_or_tool_assets_are_not_qualification_pending(
    tmp_path, monkeypatch
):
    store = SQLiteStore(db_path=str(tmp_path / "incomplete.sqlite"))
    publisher = candidate_runtime(store)
    policy, _context_ids = _independent_policy(publisher)
    target = _publish_task(
        store,
        publisher,
        name="incomplete-report",
        outputs=("summary", "appendix"),
        policy=policy,
    )
    incomplete_result = _run(
        store,
        publisher,
        _OutputWorker("worker:incomplete", {"summary": "Only one slot."}),
        target,
        monkeypatch,
    )
    assert incomplete_result["status"] == "rejected", incomplete_result

    foreign = _publish_task(
        store, publisher, name="foreign-producer", outputs=("appendix",)
    )
    assert (
        _run(
            store,
            publisher,
            _OutputWorker("worker:foreign", {"appendix": "Foreign same-name asset."}),
            foreign,
            monkeypatch,
        )["status"]
        == "accepted"
    )
    publisher.accept_asset(
        build_control_plane_asset(
            name="appendix", content="Tool observation with same name.", origin="tool"
        )
    )

    status = project_task_status(target, store)
    assert status["status"] in {"failed", "rejected", "stalled"}
    assert status["outputs_satisfied"] is False
    assert "qualification:independent_acceptance" not in status["blockers"]
    store.close()


def test_descendant_business_outputs_remain_exact_qualification_references(
    tmp_path, monkeypatch
):
    from aigineering.task_views import _submitted_independent_output_assets

    store = SQLiteStore(db_path=str(tmp_path / "descendant.sqlite"))
    publisher = candidate_runtime(store)
    policy, _context_ids = _independent_policy(publisher)
    parent = _publish_task(
        store,
        publisher,
        name="descendant-output-parent",
        outputs=("summary", "appendix"),
        policy=policy,
    )
    child = _publish_task(
        store,
        publisher,
        name="descendant-output-child",
        outputs=("summary", "appendix"),
        parent_id=parent.id,
    )
    assert (
        _run(
            store,
            publisher,
            _OutputWorker(
                "worker:descendant-output",
                {"summary": "Child summary.", "appendix": "Child appendix."},
            ),
            child,
            monkeypatch,
        )["status"]
        == "accepted"
    )
    expected = {
        asset.name: asset.id
        for asset in store.get_assets_by_contract(child.id)
        if asset.name in child.outputs
    }
    assert _submitted_independent_output_assets(parent, store) == expected
    store.close()


def test_aggregate_parent_view_reuses_snapshot_for_submitted_child_risk(
    tmp_path, monkeypatch
):
    store = SQLiteStore(db_path=str(tmp_path / "submitted-child-view.sqlite"))
    publisher = candidate_runtime(store)
    policy, _context_ids = _independent_policy(publisher)
    parent = _publish_task(
        store,
        publisher,
        name="submitted-child-parent",
        outputs=("parent-result",),
    )
    child = _publish_task(
        store,
        publisher,
        name="submitted-child",
        outputs=("summary", "appendix"),
        policy=policy,
        parent_id=parent.id,
    )
    result = _run(
        store,
        publisher,
        _OutputWorker(
            "worker:submitted-child",
            {"summary": "A child summary.", "appendix": "A child appendix."},
        ),
        child,
        monkeypatch,
    )
    assert result["status"] == "accepted"

    query_context = load_task_view_query_context(store)
    status = project_task_status(
        parent,
        store,
        projection_context=query_context.effect_projection,
        query_context=query_context,
    )

    assert "descendant_submitted_without_recovery" not in {
        risk["code"] for risk in status["silent_failure_risks"]
    }
    store.close()


def test_legacy_orphan_projection_trace_does_not_change_state():
    store = SQLiteStore(":memory:")
    publisher = candidate_runtime(store)
    orphan = _publish_task(store, publisher, name="orphan", outputs=("report",))
    from aigineering.core.trace import create_entry

    store.append(
        create_entry(
            contract_id=orphan.id,
            event_type="projection",
            rejected_fragments=["[parse_error] no output"],
            authority_result="rejected",
        )
    )
    status = project_task_status(orphan, store)
    assert status["status"] == "ready"
    assert status["trace_event_count"] == 1
    assert "submitted_without_recovery" not in {
        risk["code"] for risk in status["silent_failure_risks"]
    }
    store.close()


def test_terminal_expansion_active_claim_and_unclaimed_ready_precedence():
    from types import SimpleNamespace

    from aigineering.task_views import _status_from_facts

    store = SQLiteStore(":memory:")
    contract = build_control_plane_contract(
        name="precedence", outputs=("result",), budget=1
    )
    base_view = SimpleNamespace(
        terminal=None,
        claim_status=None,
        inputs_satisfied=True,
        activation_satisfied=True,
        budget_remaining=1,
        blockers=(),
        outputs_satisfied=False,
    )
    assert _status_from_facts(contract, store, base_view, "") == "ready"
    assert (
        _status_from_facts(
            contract,
            store,
            base_view.__class__(**{**base_view.__dict__, "claim_status": "active"}),
            "",
        )
        == "claimed"
    )
    assert _status_from_facts(contract, store, base_view, "expanded") == "expanded"
    failed_view = base_view.__class__(**{**base_view.__dict__, "terminal": "failed"})
    assert _status_from_facts(contract, store, failed_view, "") == "failed"
    conflict_view = base_view.__class__(
        **{**base_view.__dict__, "terminal": "conflict"}
    )
    assert _status_from_facts(contract, store, conflict_view, "") == "stalled"
    store.close()


def test_attempt_and_descendant_reads_stay_within_the_target_tree(monkeypatch):
    from aigineering.core.lifecycle_facts import create_terminal_record
    from aigineering.protocol.runtime_record import create_runtime_record
    from aigineering.task_views import (
        _has_unfinished_descendant,
        _latest_attempt_outcome,
    )

    with SQLiteStore() as store:
        publisher = candidate_runtime(store)
        parent = _publish_task(store, publisher, name="parent", outputs=("report",))
        child = _publish_task(
            store, publisher, name="child", outputs=("notes",), parent_id=parent.id
        )
        unrelated = _publish_task(store, publisher, name="other", outputs=("extra",))
        for task_id, outcome in (
            (parent.id, "failed"),
            (parent.id, "expanded"),
            (unrelated.id, "failed"),
        ):
            store.append_runtime_record(
                create_runtime_record(
                    "attempt.closed", {"contract_id": task_id, "outcome": outcome}
                )
            )
        assert _has_unfinished_descendant(parent, store)
        store.append_runtime_record(create_terminal_record(child.id, "failed"))
        store.append_runtime_record(create_terminal_record(parent.id, "failed"))
        query = load_task_view_query_context(store)

        def unexpected_scan(*_args, **_kwargs):
            raise AssertionError("target reads must not scan unrelated history")

        monkeypatch.setattr(store, "get_all_contracts", unexpected_scan)
        monkeypatch.setattr(store, "scan_runtime_records", unexpected_scan)

        class NoRecordScan(tuple):
            __iter__ = unexpected_scan

        object.__setattr__(query, "runtime_records", NoRecordScan())
        for reader in (store, query):
            assert _latest_attempt_outcome(reader, parent.id) == "expanded"
            assert not _has_unfinished_descendant(parent, reader)
            assert [
                record.record_type
                for record in reader.read_task_facts(
                    parent.id, ("lifecycle.terminal", "attempt.closed")
                )
            ] == ["attempt.closed", "attempt.closed", "lifecycle.terminal"]


def test_ordinary_complete_output_stays_completed(tmp_path, monkeypatch):
    store = SQLiteStore(db_path=str(tmp_path / "complete.sqlite"))
    publisher = candidate_runtime(store)
    contract = _publish_task(
        store, publisher, name="ordinary-complete", outputs=("result",)
    )
    result = _run(
        store,
        publisher,
        _OutputWorker("worker:ordinary-complete", {"result": "Done."}),
        contract,
        monkeypatch,
    )
    assert result["status"] == "accepted"
    status = project_task_status(contract, store)
    assert status["status"] == "completed"
    assert "qualification:independent_acceptance" not in status["blockers"]
    store.close()


def test_cancelled_submitted_task_does_not_advertise_pending_qualification(
    tmp_path, monkeypatch
):
    from aigineering.core.candidate_publisher import CandidatePublisher
    from aigineering.protocol.candidate import ActorKey
    from aigineering.protocol.effect_builders import contract_cancellation_effect

    store = SQLiteStore(db_path=str(tmp_path / "cancelled.sqlite"))
    publisher = candidate_runtime(store)
    policy, _context_ids = _independent_policy(publisher)
    contract = _publish_task(
        store,
        publisher,
        name="cancelled-submitted",
        outputs=("summary",),
        policy=policy,
    )
    result = _run(
        store,
        publisher,
        _OutputWorker("worker:cancelled-submitted", {"summary": "Submitted."}),
        contract,
        monkeypatch,
    )
    assert result["status"] == "accepted"

    cancel_key = ActorKey(
        "test:cancel",
        "test-cancel-1",
        publisher.signer.kind,
        publisher.signer.signer_id,
        ("contract.cancel",),
    )
    publisher.authorize_actor(cancel_key)
    canceller = CandidatePublisher(
        store,
        store,
        publisher.genesis,
        cancel_key,
        publisher.signer,
    )
    cancelled = canceller.publish(
        (contract_cancellation_effect(contract.id, "fixture cancellation"),),
        idempotency_key="cancel-submitted-fixture",
    )
    assert cancelled.accepted

    status = project_task_status(contract, store)
    assert status["status"] == "cancelled"
    assert status["qualification_pending_outputs"] == {}
    assert "qualification:independent_acceptance" not in status["blockers"]
    store.close()


def test_accepted_attestation_removes_only_its_exact_output_from_pending_map(
    tmp_path, monkeypatch
):
    from aigineering.core.acceptance import acceptance_policy_id
    from aigineering.core.candidate_publisher import CandidatePublisher
    from aigineering.core.signing import Ed25519Signer
    from aigineering.protocol.candidate import ActorKey
    from aigineering.protocol.effect_builders import asset_attestation_effect

    store = SQLiteStore(tmp_path / "partial-qualification.sqlite")
    publisher = candidate_runtime(store)
    policy, _context_ids = _independent_policy(publisher)
    task = _publish_task(
        store,
        publisher,
        name="partial review",
        outputs=("summary", "appendix"),
        policy=policy,
    )
    result = _run(
        store,
        publisher,
        _OutputWorker(
            "worker:producer", {"summary": "Summary", "appendix": "Appendix"}
        ),
        task,
        monkeypatch,
    )
    assert result["status"] == "accepted"
    target = store.get_assets_by_name("summary")[0]
    appendix = store.get_assets_by_name("appendix")[0]
    signer = Ed25519Signer()
    key = ActorKey(
        "operator:verifier",
        "verifier-key",
        signer.kind,
        signer.signer_id,
        ("asset.attest", "verify.human"),
    )
    publisher.authorize_actor(key)
    decision = CandidatePublisher(store, store, publisher.genesis, key, signer).publish(
        (
            asset_attestation_effect(
                task.id,
                "summary",
                target.id,
                policy_id=acceptance_policy_id(policy),
                policy_version=policy["policy_version"],
                verdict="accepted",
                rubric_asset_ids=tuple(policy["rubric_asset_ids"]),
                evidence_asset_ids=tuple(policy["evidence_asset_ids"]),
            ),
        ),
        idempotency_key="accept-summary-only",
    )
    assert decision.accepted
    status = project_task_status(task, store)
    assert status["status"] == "submitted"
    assert status["outputs_satisfied"] is False
    assert status["qualification_pending_outputs"] == {"appendix": appendix.id}
    assert "qualification:independent_acceptance" in status["blockers"]
    assert "submitted_without_recovery" not in {
        risk["code"] for risk in status["silent_failure_risks"]
    }
    store.close()
