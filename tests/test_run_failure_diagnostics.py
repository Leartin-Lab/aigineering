"""Run command reports exact, proven invocation failures without raw errors."""

import json
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from aigineering.cli.main import cli
from aigineering.core.sqlite_store import SQLiteStore
from aigineering.protocol.identity import contract_from_fields
from aigineering.run_failure_diagnostics import (
    add_output_limit_guidance,
    format_worker_failure_detail,
    invocation_failure_detail,
    safe_task_rejections,
    safe_worker_error_messages,
)
from aigineering.cli._cycle_result import configured_cycle_payload
from aigineering.task_diagnostics import task_runs
from aigineering.task_publication import publish_task_contract


@pytest.fixture
def _offline_collaboration(monkeypatch):
    class OfflineCollaboration:
        def sync(self):
            return {"ok": True}

        def wait(self, *_args, **_kwargs):
            return None

    def offline_factory(_store):
        return OfflineCollaboration()

    monkeypatch.setattr(
        "aigineering.cli.run.sync_runtime", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        "aigineering.cli.domain.sync_runtime", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        "aigineering.cli.infrastructure.require_collaboration",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "aigineering.application.require_redis", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        "aigineering.configured_run.require_collaboration",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "aigineering.configured_run.sync_runtime", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        "aigineering.local_fleet.require_collaboration", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        "aigineering.local_fleet.sync_runtime", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        "aigineering.local_fleet.collaboration_service", offline_factory
    )
    monkeypatch.setattr(
        "aigineering.local_publication.require_collaboration",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr("aigineering.cli.run.collaboration_service", offline_factory)
    monkeypatch.setattr("aigineering.cli.task.collaboration_service", offline_factory)
    monkeypatch.setattr(
        "aigineering.runtime_services.collaboration_service", offline_factory
    )


def _create_task(runner, name, output, *extra):
    result = runner.invoke(
        cli, ["task", "create", "--name", name, "--output", output, *extra, "--json"]
    )
    assert result.exit_code == 0, result.output
    return json.loads(result.output)["contract_id"]


class _FailingWorker:
    worker_id = "fixture-failing-worker"

    def invoke(self, contract, disclosed_assets):
        from aigineering.agent.worker import WorkerExecutionError

        del contract, disclosed_assets
        raise WorkerExecutionError(
            "fixture_provider_failure", "PRIVATE_RUN_FAILURE_MARKER"
        )


class _BudgetFailingWorker:
    worker_id = "fixture-budget-failing-worker"

    def invoke(self, contract, disclosed_assets):
        from aigineering.agent.worker import WorkerExecutionError

        del contract, disclosed_assets
        raise WorkerExecutionError(
            "provider_request_budget_exhausted", "PRIVATE_BUDGET_FAILURE_MARKER"
        )


class _TruncatedWorker:
    worker_id = "fixture-truncated-worker"

    def invoke(self, contract, disclosed_assets):
        from aigineering.agent.worker import WorkerExecutionError

        del contract, disclosed_assets
        raise WorkerExecutionError(
            "output_truncated", "PRIVATE_TRUNCATION_FAILURE_MARKER"
        )


def test_output_truncation_guidance_uses_exact_effective_worker_limit():
    detail = {
        "kind": "invocation_failure",
        "status": "invocation_failed",
        "contract_id": "task:v3:" + "a" * 64,
        "claim_id": "lease:" + "b" * 64,
        "worker_id": "worker:configured",
        "category": "worker_error:output_truncated",
        "status_code": 0,
    }

    configured = add_output_limit_guidance(
        [detail],
        max_output_tokens={"worker:configured": 8192},
        configured=True,
    )[0]
    assert configured["output_limit"] == 8192
    assert (
        "max_output_tokens in the configured Worker"
        in configured["truncation_next_step"]
    )
    assert "--resume <recovery_id>" in configured["truncation_next_step"]
    assert "--resume task:v3:" not in configured["truncation_next_step"]

    unknown_worker = add_output_limit_guidance(
        [detail],
        max_output_tokens={"worker:other": 4096},
        configured=True,
    )[0]
    assert "output_limit" not in unknown_worker

    non_truncated = {**detail, "category": "worker_error:fixture_provider_failure"}
    unchanged = add_output_limit_guidance([non_truncated], max_output_tokens=1234)[0]
    assert "output_limit" not in unchanged


@pytest.mark.parametrize("target_mode", [False, True], ids=["pool", "target-child"])
def test_run_failure_exposes_only_exact_proven_claim_details(
    monkeypatch, tmp_path, target_mode
):
    runner = CliRunner()
    monkeypatch.setattr(
        "aigineering.cli.run.build_worker",
        lambda *_args, **_kwargs: _FailingWorker(),
    )
    with runner.isolated_filesystem(temp_dir=str(tmp_path)):
        initialized = runner.invoke(cli, ["domain", "init"])
        assert initialized.exit_code == 0, initialized.output

        if target_mode:
            requested_id = _create_task(
                runner,
                "blocked-root",
                "root-output",
                "--activation",
                "missing-input",
            )
            child = contract_from_fields(
                name="eligible-child",
                description="eligible descendant for failure diagnostics",
                inputs=(),
                outputs=("child-output",),
                activation="",
                budget=2,
                tool_scope=(),
                labels=(),
                origin="planner",
                parent_id=requested_id,
            )
            store = SQLiteStore(".aig/store.db")
            try:
                publish_task_contract(store, child)
            finally:
                store.close()
            arguments = ["run", "--task", requested_id]
        else:
            requested_id = _create_task(runner, "pool-task", "pool-output")
            child = None
            arguments = ["run", "--once"]

        result = runner.invoke(
            cli, [*arguments, "--worker", "llm", "--model", "fixture", "--json"]
        )

        assert result.exit_code == 1, result.output
        payload = json.loads(result.output)
        expected_status = "blocked" if target_mode else "stalled"
        assert payload["status"] == expected_status
        assert payload["ok"] is False
        details = payload["worker_failure_details"]
        assert len(details) == 1
        detail = details[0]
        assert detail["kind"] == "invocation_failure"
        assert detail["status"] == "invocation_failed"
        assert detail["contract_id"] == (
            child.id if child is not None else requested_id
        )
        assert detail["claim_id"].startswith("lease:")
        assert detail["package_id"].startswith("pkg:")
        assert detail["worker_id"] == _FailingWorker.worker_id
        assert detail["failure_record_id"]
        assert detail["release_record_id"]
        assert payload["cycles"] == []
        assert "PRIVATE_RUN_FAILURE_MARKER" not in result.output
        assert "PRIVATE_RUN_FAILURE_MARKER" not in payload["error"]
        store = SQLiteStore(".aig/store.db")
        try:
            runs = task_runs(store, detail["contract_id"])["data"]["runs"]
            proven = next(row for row in runs if row["claim_id"] == detail["claim_id"])
            assert proven["status"] == "invocation_failed"
            assert proven["package_id"] == detail["package_id"]
            assert proven["worker_id"] == detail["worker_id"]
            assert proven["epoch"] == detail["epoch"]
            assert proven["grant_record_id"] == detail["grant_record_id"]
            assert proven["failure"]["record_id"] == detail["failure_record_id"]
            release = next(
                store.get_runtime_record(record_id)
                for record_id in proven["fact_ids"]
                if store.get_runtime_record(record_id).record_type == "claim.released"
            )
            assert release.id == detail["release_record_id"]
        finally:
            store.close()


def test_human_run_failure_includes_safe_diagnostic_not_raw_exception(
    monkeypatch, tmp_path
):
    runner = CliRunner()
    monkeypatch.setattr(
        "aigineering.cli.run.build_worker",
        lambda *_args, **_kwargs: _FailingWorker(),
    )
    with runner.isolated_filesystem(temp_dir=str(tmp_path)):
        initialized = runner.invoke(cli, ["domain", "init"])
        assert initialized.exit_code == 0, initialized.output
        task_id = _create_task(runner, "human-failure", "human-output")

        result = runner.invoke(
            cli, ["run", "--once", "--worker", "llm", "--model", "fixture"]
        )

        assert result.exit_code == 1, result.output
        assert "run stalled" in result.output
        assert f'task "{task_id}" claim "lease:' in result.output
        assert "inspect task runs/diagnostics" in result.output
        assert "PRIVATE_RUN_FAILURE_MARKER" not in result.output


@pytest.mark.usefixtures("_offline_collaboration")
def test_run_failure_renders_budget_code_only_after_exact_claim_proof(
    monkeypatch, tmp_path
):
    runner = CliRunner()
    monkeypatch.setattr(
        "aigineering.cli.run.build_worker",
        lambda *_args, **_kwargs: _BudgetFailingWorker(),
    )
    with runner.isolated_filesystem(temp_dir=str(tmp_path)):
        initialized = runner.invoke(cli, ["domain", "init"])
        assert initialized.exit_code == 0, initialized.output
        task_id = _create_task(runner, "budget-failure", "budget-output")

        result = runner.invoke(
            cli,
            ["run", "--once", "--worker", "llm", "--model", "fixture", "--json"],
        )

        assert result.exit_code == 1, result.output
        payload = json.loads(result.output)
        detail = payload["worker_failure_details"][0]
        assert detail["kind"] == "invocation_failure"
        assert detail["status"] == "invocation_failed"
        assert detail["contract_id"] == task_id
        assert detail["category"] == "provider_request_budget_exhausted"
        assert "provider_request_budget_exhausted" in payload["error"]
        assert "PRIVATE_BUDGET_FAILURE_MARKER" not in result.output

        store = SQLiteStore(".aig/store.db")
        try:
            runs = task_runs(store, task_id)["data"]["runs"]
            proven = next(run for run in runs if run["claim_id"] == detail["claim_id"])
            assert proven["status"] == "invocation_failed"
            assert proven["failure"]["record_id"] == detail["failure_record_id"]
            assert proven["failure"]["category"] == "provider_request_budget_exhausted"
        finally:
            store.close()


def test_unavailable_claim_proof_does_not_echo_supplied_ids_or_exception(
    monkeypatch,
):
    class Claimed:
        contract = type("Contract", (), {"id": "task:unproven-marker"})()
        package = type(
            "Package",
            (),
            {
                "claim_id": "lease:" + "a" * 64,
                "package_id": "pkg:" + "b" * 64,
                "claim_epoch": 1,
            },
        )()
        worker_id = "worker:unproven-marker"

    def invalid_proof(*_args):
        raise ValueError("PRIVATE_PROOF_EXCEPTION_MARKER")

    monkeypatch.setattr(
        "aigineering.run_failure_diagnostics.task_invocation_failure_binding",
        invalid_proof,
    )

    detail = invocation_failure_detail(object(), Claimed())

    assert detail == {
        "kind": "invocation_failure",
        "status": "diagnostic_unavailable",
        "category": "diagnostic_unavailable",
    }
    assert "task:unproven-marker" not in repr(detail)
    assert "lease:" not in repr(detail)
    assert "worker:unproven-marker" not in repr(detail)
    assert "PRIVATE_PROOF_EXCEPTION_MARKER" not in repr(detail)
    assert "claim was released" not in format_worker_failure_detail(detail)


def test_run_failure_with_unavailable_proof_returns_no_claim_identifiers(
    monkeypatch, tmp_path
):
    runner = CliRunner()
    monkeypatch.setattr(
        "aigineering.cli.run.build_worker",
        lambda *_args, **_kwargs: _FailingWorker(),
    )

    def invalid_proof(*_args):
        raise ValueError("PRIVATE_DIAGNOSTIC_READ_MARKER")

    monkeypatch.setattr(
        "aigineering.run_failure_diagnostics.task_invocation_failure_binding",
        invalid_proof,
    )
    with runner.isolated_filesystem(temp_dir=str(tmp_path)):
        initialized = runner.invoke(cli, ["domain", "init"])
        assert initialized.exit_code == 0, initialized.output
        _create_task(runner, "unavailable-proof", "unavailable-output")

        result = runner.invoke(
            cli,
            ["run", "--once", "--worker", "llm", "--model", "fixture", "--json"],
        )

        assert result.exit_code == 1, result.output
        payload = json.loads(result.output)
        detail = payload["worker_failure_details"][0]
        assert detail == {
            "kind": "invocation_failure",
            "status": "diagnostic_unavailable",
            "category": "diagnostic_unavailable",
        }
        assert "PRIVATE_DIAGNOSTIC_READ_MARKER" not in result.output
        assert "claim_id" not in detail
        assert "contract_id" not in detail


def test_output_truncation_cli_reports_current_limit_and_recovery_guidance(
    monkeypatch, tmp_path
):
    runner = CliRunner()
    monkeypatch.setattr(
        "aigineering.cli.run.build_worker",
        lambda *_args, **_kwargs: _TruncatedWorker(),
    )
    with runner.isolated_filesystem(temp_dir=str(tmp_path)):
        initialized = runner.invoke(cli, ["domain", "init"])
        assert initialized.exit_code == 0, initialized.output
        contract_id = _create_task(runner, "truncated", "truncated-output")

        result = runner.invoke(
            cli,
            [
                "run",
                "--task",
                contract_id,
                "--worker",
                "llm",
                "--model",
                "fixture",
                "--max-output-tokens",
                "321",
                "--json",
            ],
        )

        assert result.exit_code == 1, result.output
        payload = json.loads(result.output)
        detail = payload["worker_failure_details"][0]
        assert detail["category"] in {
            "output_truncated",
            "worker_error:output_truncated",
        }
        assert detail["output_limit"] == 321
        assert "--max-output-tokens N" in detail["truncation_next_step"]
        assert "task audit" in detail["truncation_next_step"]
        assert "--task <recovery_id>" in detail["truncation_next_step"]
        assert "PRIVATE_TRUNCATION_FAILURE_MARKER" not in result.output

        human_contract_id = _create_task(
            runner, "truncated-human", "truncated-human-output"
        )
        human = runner.invoke(
            cli,
            [
                "run",
                "--task",
                human_contract_id,
                "--worker",
                "llm",
                "--model",
                "fixture",
                "--max-output-tokens",
                "654",
            ],
        )
        assert human.exit_code == 1
        assert "max_output_tokens=654" in human.output
        assert "--task <recovery_id>" in human.output
        assert "PRIVATE_TRUNCATION_FAILURE_MARKER" not in human.output


def test_configured_truncation_reports_only_matching_current_worker_limit(
    _offline_collaboration, tmp_path, monkeypatch
):
    config = tmp_path / "workers.toml"
    config.write_text("", encoding="utf-8")
    worker_spec = SimpleNamespace(
        worker_id="configured-worker",
        kind="llm",
        max_output_tokens=8192,
    )
    prepared = SimpleNamespace(workers=((worker_spec, object()),))
    failure = {
        "kind": "invocation_failure",
        "status": "invocation_failed",
        "contract_id": "task:failed",
        "claim_id": "lease:" + "d" * 64,
        "worker_id": "configured-worker",
        "category": "output_truncated",
        "status_code": 0,
    }
    result = SimpleNamespace(
        contract_id="task:failed",
        status="stalled",
        completed=False,
        timed_out=False,
        worker_errors=("PRIVATE_TRUNCATION_FAILURE_MARKER",),
        worker_failure_details=(failure,),
        capture_warnings=(),
        stop_reason="worker_failure",
        cycles=(),
        submission_status=None,
        projection={"status": "stalled", "blockers": ["claim:released"]},
    )
    monkeypatch.setattr(
        "aigineering.cli.run.prepare_configured_run",
        lambda *_args, **_kwargs: prepared,
    )
    monkeypatch.setattr(
        "aigineering.cli.run.run_configured",
        lambda *_args, **_kwargs: result,
    )

    invocation = CliRunner().invoke(
        cli,
        ["run", "--config", str(config), "--resume", "task:failed", "--json"],
    )

    assert invocation.exit_code == 1, invocation.output
    payload = json.loads(invocation.output)
    detail = payload["worker_failure_details"][0]
    assert detail["output_limit"] == 8192
    assert "configured Worker" in detail["truncation_next_step"]
    assert "--config PATH --resume <recovery_id>" in detail["truncation_next_step"]
    assert "PRIVATE_TRUNCATION_FAILURE_MARKER" not in invocation.output


def test_configured_failure_rendering_uses_exact_safe_details_only():
    details = [
        {
            "kind": "invocation_failure",
            "status": "invocation_failed",
            "contract_id": "task:v3:" + "a" * 64,
            "claim_id": "lease:" + "b" * 64,
            "category": "worker_error:fixture_provider_failure",
            "status_code": 0,
        }
    ]
    projection = {
        "status": "stalled",
        "blockers": ["claim:released"],
        "rejections": [
            "[recovery] worker_error:fixture_provider_failure (provider): "
            "PRIVATE_RUN_FAILURE_MARKER"
        ],
    }
    result = type(
        "Result",
        (),
        {
            "contract_id": "task:v3:" + "a" * 64,
            "status": "failed",
            "completed": False,
            "timed_out": False,
            "worker_errors": ("PRIVATE_RUN_FAILURE_MARKER",),
            "worker_failure_details": tuple(details),
            "capture_warnings": (),
            "stop_reason": "worker_failure",
            "cycles": (),
            "submission_status": None,
            "projection": projection,
        },
    )()

    payload = configured_cycle_payload(result, resume_command="aig run --resume exact")
    rendered = json.dumps(payload, sort_keys=True)

    assert "PRIVATE_RUN_FAILURE_MARKER" not in rendered
    assert payload["worker_errors"] == [
        'worker invocation failed for task "task:v3:'
        + "a" * 64
        + '" claim "lease:'
        + "b" * 64
        + '"; claim was released; inspect task runs/diagnostics '
        "(category=worker_error:fixture_provider_failure, status_code=0)"
    ]
    assert payload["projection"]["rejections"] == ["[recovery] details omitted"]
    assert (
        safe_task_rejections(projection["rejections"], details)
        == payload["projection"]["rejections"]
    )
    assert safe_worker_error_messages(("PRIVATE_RUN_FAILURE_MARKER",), ()) == [
        "worker invocation failed; exact claim diagnostics are unavailable"
    ]
    assert safe_worker_error_messages((), details) == []


def test_stalled_resume_redacts_historical_failure_text_without_current_proof():
    marker = "PRIVATE_RUN_FAILURE_MARKER"
    result = type(
        "Result",
        (),
        {
            "contract_id": "task:v3:" + "c" * 64,
            "status": "failed",
            "completed": False,
            "timed_out": False,
            "worker_errors": (),
            "worker_failure_details": (),
            "capture_warnings": (),
            "stop_reason": "worker_failure",
            "cycles": (),
            "submission_status": None,
            "projection": {
                "status": "stalled",
                "blockers": ["claim:released"],
                "rejections": ["[recovery] provider diagnostic: " + marker],
            },
        },
    )()

    payload = configured_cycle_payload(result, resume_command="aig run --resume exact")

    assert marker not in json.dumps(payload, sort_keys=True)
    assert payload["projection"]["rejections"] == ["[recovery] details omitted"]
    assert "resume_command" not in payload


def test_reported_failure_projection_guides_to_exact_read_only_evidence():
    detail = {
        "kind": "reported_method_failure",
        "source_contract_id": "task:source",
        "method_contract_id": "task:method",
        "report_asset_ids": ["asset:report"],
        "reason": "PRIVATE_DECLARED_REASON_MARKER",
    }
    invocation_failure = {
        "kind": "invocation_failure",
        "status": "invocation_failed",
        "contract_id": "task:method",
        "claim_id": "lease:old-claim",
    }
    result = SimpleNamespace(
        contract_id="task:source",
        status="stalled",
        completed=False,
        timed_out=False,
        worker_errors=(),
        worker_failure_details=(invocation_failure,),
        capture_warnings=(),
        stop_reason="deadline",
        cycles=(),
        submission_status=None,
        projection={
            "status": "stalled",
            "blockers": ["claim:submitted"],
            "failure_details": [detail],
        },
    )

    payload = configured_cycle_payload(result, resume_command="aig run --resume exact")

    assert payload["worker_failure_details"] == [invocation_failure]
    assert "aig task audit task:source --json" in payload["next_step"]
    assert "linked /fail Task task:method" in payload["next_step"]
    assert "aig asset show asset:report --json" in payload["next_step"]
    assert "PRIVATE_DECLARED_REASON_MARKER" not in payload["next_step"]
    assert "available causal funding" in payload["next_step"]


@pytest.mark.parametrize("target", [False, True])
@pytest.mark.parametrize(
    "code, expected",
    [
        ("tool_call_not_advertised", "advertised"),
        ("tool_call_invalid_arguments", "JSON object"),
        ("tool_call_invalid_entry", "function"),
        ("tool_descriptor_ambiguous", "descriptor"),
        ("single_response_native_tools", "single"),
    ],
)
def test_tool_rejection_has_proven_actionable_attempt(
    monkeypatch, tmp_path, target, code, expected
):
    from aigineering.agent.worker import WorkerExecutionError

    def fail(*_):
        raise WorkerExecutionError(code, "PRIVATE_REJECTED_ARGUMENTS")

    monkeypatch.setattr(_FailingWorker, "invoke", fail)
    monkeypatch.setattr(
        "aigineering.cli.run.build_worker", lambda *a, **kw: _FailingWorker()
    )
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    assert runner.invoke(cli, ["domain", "init"]).exit_code == 0
    task_id = _create_task(runner, "tool-failure", "report")
    mode = ["--task", task_id] if target else ["--once"]
    result = runner.invoke(
        cli, ["run", *mode, "--worker", "llm", "--model", "fixture", "--json"]
    )
    assert result.exit_code == 1, result.output
    payload = json.loads(result.output)
    (detail,) = payload["worker_failure_details"]
    assert detail["category"] == code
    assert detail["contract_id"] == task_id
    assert (
        expected in detail["next_step"] and detail["next_step"] in payload["next_step"]
    )
    assert payload["status"] == "stalled" and payload["budget_remaining"] == 0
    assert "PRIVATE_REJECTED_ARGUMENTS" not in result.output
    assert not any(
        b.endswith(":" + task_id)
        for b in payload["blockers"]
        if b.startswith("descendant_")
    )
    runs = runner.invoke(cli, ["task", "runs", task_id, "--json"])
    assert runs.exit_code == 0, runs.output
    (row,) = json.loads(runs.output)["data"]["runs"]
    assert row["failure"]["record_id"] == detail["failure_record_id"]
    assert row["failure"]["next_step"] == detail["next_step"]
    assert "PRIVATE_REJECTED_ARGUMENTS" not in runs.output


def test_configured_tool_failure_preserves_dispatch_boundary():
    detail = {
        "kind": "invocation_failure",
        "status": "invocation_failed",
        "contract_id": "task:child",
        "claim_id": "lease:claimed",
        "category": "tool_call_not_advertised",
        "next_step": "Use an advertised function.",
    }
    result = SimpleNamespace(
        contract_id="task:root",
        status="stalled",
        completed=False,
        timed_out=False,
        worker_errors=("PRIVATE_ERROR",),
        worker_failure_details=(detail,),
        capture_warnings=(),
        stop_reason="worker_failure",
    )
    payload = configured_cycle_payload(result, resume_command="unused")
    assert "task runs task:child" in payload["next_step"]
    assert "advertised" in payload["next_step"]
    assert "PRIVATE_ERROR" not in json.dumps(payload)
    assert "resume_command" not in payload
