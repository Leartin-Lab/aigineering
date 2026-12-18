"""Task status and readiness stay aligned with durable output and disclosure rules."""

from __future__ import annotations

import json

from click.testing import CliRunner

from aigineering.cli.verify import readiness
from aigineering.asset_publication import slice_publication_effects
from aigineering.core.control_plane import (
    build_control_plane_asset,
    build_control_plane_contract,
)
from aigineering.core.disclosure import disclosure_blocker
from aigineering.core.output_satisfaction import all_outputs_satisfied
from aigineering.core.projection_store_view import ProjectionStoreView
from aigineering.core.sqlite_store import SQLiteStore
from aigineering.task_view_query import load_task_view_query_context
from aigineering.task_views import project_task_status
from conftest import candidate_runtime


def _publish(store, *, name, inputs=(), outputs=(), policy=None):
    publisher = candidate_runtime(store)
    if inputs:
        publisher.accept_asset(
            build_control_plane_asset(name=inputs[0], content="fixture input")
        )
    from aigineering.core.control_plane import build_control_plane_contract

    task = build_control_plane_contract(
        name=name,
        description="Synthetic task-readiness fixture.",
        inputs=tuple(inputs),
        outputs=tuple(outputs),
        budget=2,
        sensitive_input_policy=policy,
    )
    return publisher.accept_contract(task)


def test_no_output_status_does_not_infer_completion_from_empty_outputs(monkeypatch):
    with SQLiteStore(":memory:") as store:
        from aigineering.core.contract_admission import validate_contract_commitment
        from aigineering.protocol.effect_builders import contract_declaration_effect

        publisher = candidate_runtime(store).publisher
        task = build_control_plane_contract(name="legacy no-output task")
        effects = (contract_declaration_effect(task),)
        # Reproduce the earlier writer, then restore current admission before replay.
        with monkeypatch.context() as old:
            old.setattr(
                "aigineering.core.effect_projectors.validate_task_declaration",
                validate_contract_commitment,
            )
            original = publisher.publish(effects, idempotency_key="legacy")
            assert original.accepted
        before_revision = store.get_runtime_revision()
        replay = publisher.publish(effects, idempotency_key="legacy")
        assert replay.accepted and replay.contract == original.contract
        query = load_task_view_query_context(store)

        direct = project_task_status(task, store)
        aggregate = project_task_status(
            task,
            store,
            projection_context=query.effect_projection,
            query_context=query,
        )

        assert direct["status"] == aggregate["status"] == "ready"
        assert direct["outputs_satisfied"] is aggregate["outputs_satisfied"] is False
        assert not all_outputs_satisfied(task, store, require_outputs=True)
        assert not store.read_task_facts(task.id, ("lifecycle.terminal",))
        assert store.get_runtime_revision() == before_revision


def test_disclosure_rejection_is_a_safe_status_blocker_on_direct_and_aggregate_views():
    policy = {"required_signer": "private-required-signer"}
    with SQLiteStore(":memory:") as store:
        task = _publish(
            store,
            name="disclosure blocked task",
            inputs=("source",),
            outputs=("report",),
            policy=policy,
        )
        before_revision = store.get_runtime_revision()
        query = load_task_view_query_context(store)

        direct = project_task_status(task, store)
        aggregate = project_task_status(
            task,
            store,
            projection_context=query.effect_projection,
            query_context=query,
        )

        assert direct == aggregate
        assert direct["status"] == "blocked"
        assert "disclosure_rejected" in direct["blockers"]
        assert "private-required-signer" not in json.dumps(direct)
        assert store.get_runtime_revision() == before_revision


def test_aggregate_disclosure_uses_snapshot_replacement_claims():
    from test_verified_derivations import _source

    source = _source()
    with SQLiteStore(":memory:") as store:
        publisher = candidate_runtime(store)
        source = publisher.accept_asset(source)
        effects, _claim_id = slice_publication_effects(
            store, source, slice_name="citations", range_spec="lines:1-1"
        )
        decision = publisher.publisher.publish(
            effects, idempotency_key="verified-slice-input"
        )
        assert decision.accepted
        derived = decision.assets[0]
        task = publisher.accept_contract(
            build_control_plane_contract(
                name="verified replacement input",
                inputs=("citations",),
                outputs=("report",),
                budget=2,
                sensitive_input_policy={"accepted_claim_types": ["slice"]},
            )
        )
        (claim,) = store.get_claims_for_replacement_asset(derived.id)
        assert claim.claim_type == "slice"
        before_revision = store.get_runtime_revision()
        query = load_task_view_query_context(store)

        assert (
            disclosure_blocker(task, ProjectionStoreView(query.effect_projection))
            is None
        )
        status = project_task_status(
            task,
            store,
            projection_context=query.effect_projection,
            query_context=query,
        )
        assert status["status"] == "ready"
        assert "disclosure_rejected" not in status["blockers"]
        assert store.get_runtime_revision() == before_revision


def test_readiness_keeps_input_sufficiency_and_reports_disclosure_revision(
    tmp_path,
    monkeypatch,
):
    monkeypatch.chdir(tmp_path)
    database = tmp_path / ".aig" / "store.db"
    store = SQLiteStore(db_path=str(database))
    with store:
        task = _publish(
            store,
            name="readiness disclosure task",
            inputs=("source",),
            outputs=("report",),
            policy={"required_signer": "private-required-signer"},
        )
        before_revision = store.get_runtime_revision()
        response = CliRunner().invoke(readiness, ["--contract", task.id, "--json"])

        assert response.exit_code == 0, response.output
        payload = json.loads(response.output)
        assert payload["sufficiency_ok"] is True
        assert payload["recommendation"] == "escalate"
        assert payload["blockers"] == ["disclosure_rejected"]
        assert payload["revision"] == before_revision
        assert "private-required-signer" not in response.output
        human = CliRunner().invoke(readiness, ["--contract", task.id])
        assert human.exit_code == 0, human.output
        assert f"Revision:        {before_revision}" in human.output
        assert "disclosure_rejected" in human.output
        assert "private-required-signer" not in human.output
        reopened = SQLiteStore(db_path=str(database))
        assert reopened.get_runtime_revision() == before_revision
        reopened.close()


def test_readiness_handles_unknown_tasks_and_uninitialized_workspaces(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    missing_workspace = runner.invoke(readiness, ["--contract", "missing", "--json"])
    assert missing_workspace.exit_code == 1
    assert json.loads(missing_workspace.output)["error"] == "store_unavailable"
    assert not (tmp_path / ".aig").exists()

    with SQLiteStore(".aig/store.db"):
        pass
    result = runner.invoke(readiness, ["--contract", "missing", "--json"])
    assert result.exit_code == 1
    assert json.loads(result.output) == {"ok": False, "error": "not_found"}
    human = runner.invoke(readiness, ["--contract", "missing"])
    assert human.exit_code == 1 and "not_found" in human.output


def test_readiness_missing_input_stays_a_plan_blocker(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with SQLiteStore(".aig/store.db") as store:
        from aigineering.core.control_plane import build_control_plane_contract

        task = candidate_runtime(store).accept_contract(
            build_control_plane_contract(
                name="missing sensitive input",
                inputs=("not-published",),
                outputs=("report",),
                budget=2,
                sensitive_input_policy={"required_signer": "private-required-signer"},
            )
        )

        response = CliRunner().invoke(readiness, ["--contract", task.id, "--json"])

        assert response.exit_code == 0, response.output
        payload = json.loads(response.output)
        assert payload["recommendation"] == "plan"
        assert payload["missing_inputs"] == ["not-published"]
        assert payload["blockers"] == []
        assert "private-required-signer" not in response.output
