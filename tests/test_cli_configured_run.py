"""CLI entrypoint behavior for configured scenarios and fleet resumption."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import json
import shlex

import pytest

from click.testing import CliRunner

from aigineering.cli.main import cli
from aigineering.core.worker_routing import WorkerRegistration
from aigineering.protocol.types import Candidate


class _WritingWorker:
    worker_id = "cli-configured-worker"

    def registration(self):
        return WorkerRegistration(self.worker_id)

    def invoke(self, contract, disclosed_assets):
        del disclosed_assets
        return Candidate(
            worker_id=self.worker_id,
            raw_output="/exec "
            + json.dumps({"outputs": {name: "accepted" for name in contract.outputs}}),
        )


def test_configured_run_delegates_new_preset(monkeypatch, tmp_path):
    config = tmp_path / "scenario.toml"
    config.write_text("[run]\nfleet='workers.toml'\n", encoding="utf-8")
    prepared = object()
    calls: list[tuple] = []
    monkeypatch.setattr(
        "aigineering.cli.run.prepare_configured_run",
        lambda path, *, resume_task_id=None: (
            calls.append(("prepare", path, resume_task_id)) or prepared
        ),
    )
    monkeypatch.setattr(
        "aigineering.cli.run.run_configured",
        lambda value, *, timeout: (
            calls.append(("run", value, timeout))
            or SimpleNamespace(
                contract_id="contract:test",
                status="completed",
                completed=True,
                timed_out=False,
                worker_errors=(),
                worker_failure_details=(
                    {
                        "kind": "invocation_failure",
                        "status": "invocation_failed",
                        "contract_id": "task:failure",
                        "claim_id": "lease:" + "a" * 64,
                        "category": "provider_error",
                    },
                ),
                capture_warnings=("capture_unavailable",),
            )
        ),
    )

    result = CliRunner().invoke(
        cli, ["run", "--config", str(config), "--wait-timeout", "2", "--json"]
    )

    assert result.exit_code == 0, result.output
    assert '"contract_id": "contract:test"' in result.output
    payload = json.loads(result.output)
    assert payload["capture_warnings"] == ["capture_unavailable"]
    assert payload["worker_failure_details"][0]["claim_id"] == "lease:" + "a" * 64
    assert calls == [("prepare", config, None), ("run", prepared, 2.0)]


def test_configured_run_once_selects_shared_cycle_service(monkeypatch, tmp_path):
    config = tmp_path / "scenario.toml"
    config.write_text("[run]\nfleet='workers.toml'\n", encoding="utf-8")
    prepared = object()
    calls = []
    monkeypatch.setattr(
        "aigineering.cli.infrastructure.require_collaboration", lambda: None
    )
    monkeypatch.setattr(
        "aigineering.cli.run.prepare_configured_run",
        lambda *_args, **_kwargs: prepared,
    )

    def run_service(value, *, timeout, once=False):
        calls.append((value, timeout, once))
        return SimpleNamespace(
            contract_id="contract:cycle",
            status="running",
            completed=False,
            timed_out=False,
            worker_errors=(),
            worker_failure_details=(),
            capture_warnings=(),
            stop_reason="cycle_boundary",
            cycles=(),
            submission_status="submitted",
            projection={"status": "running", "blockers": ["claim:ready"]},
        )

    monkeypatch.setattr("aigineering.cli.run.run_configured", run_service)
    result = CliRunner().invoke(
        cli,
        ["run", "--config", str(config), "--once", "--json"],
    )
    assert result.exit_code == 1
    assert '"stop_reason": "cycle_boundary"' in result.output
    assert calls == [(prepared, 60.0, True)]


def test_cycle_presentation_does_not_offer_rerun_for_submitted_acceptance():
    from aigineering.cli._cycle_result import configured_cycle_payload

    result = SimpleNamespace(
        contract_id="task:submitted",
        status="submitted",
        completed=False,
        timed_out=False,
        worker_errors=(),
        worker_failure_details=(),
        capture_warnings=(),
        stop_reason="cycle_boundary",
        cycles=(),
        submission_status="submitted",
        projection={
            "status": "submitted",
            "blockers": ["qualification:independent_acceptance"],
        },
    )
    payload = configured_cycle_payload(result, resume_command="unused")
    assert payload["blockers"] == ["qualification:independent_acceptance"]
    assert "acceptance report" in payload["next_step"]
    assert "resume_command" not in payload


def test_cycle_resume_commands_quote_config_paths_with_spaces(monkeypatch, tmp_path):
    config_dir = tmp_path / "configs with spaces"
    config_dir.mkdir()
    config = config_dir / "workers config.toml"
    config.write_text("[run]\nfleet='workers.toml'\n", encoding="utf-8")
    prepared = object()

    def result():
        return SimpleNamespace(
            contract_id="task:resume",
            status="running",
            completed=False,
            timed_out=False,
            worker_errors=(),
            worker_failure_details=(),
            capture_warnings=(),
            stop_reason="cycle_boundary",
            cycles=(),
            submission_status=None,
            projection={"status": "running", "blockers": ["claim:ready"]},
        )

    monkeypatch.setattr(
        "aigineering.cli.infrastructure.require_collaboration", lambda: None
    )
    monkeypatch.setattr(
        "aigineering.cli.run.prepare_configured_run",
        lambda *_args, **_kwargs: prepared,
    )
    monkeypatch.setattr(
        "aigineering.cli.run.run_configured",
        lambda *_args, **_kwargs: result(),
    )
    configured = CliRunner().invoke(
        cli, ["run", "--config", str(config), "--once", "--json"]
    )
    assert configured.exit_code == 1
    configured_payload = json.loads(configured.output)
    assert shlex.split(configured_payload["resume_command"]) == [
        "aig",
        "run",
        "--config",
        str(config.resolve()),
        "--resume",
        "task:resume",
        "--once",
        "--json",
    ]

    monkeypatch.setattr(
        "aigineering.cli.fleet.prepare_configured_run",
        lambda *_args, **_kwargs: prepared,
    )
    monkeypatch.setattr(
        "aigineering.cli.fleet.run_configured",
        lambda *_args, **_kwargs: result(),
    )
    fleet = CliRunner().invoke(
        cli,
        [
            "fleet",
            "run",
            "--config",
            str(config),
            "--task",
            "task:resume",
            "--once",
            "--json",
        ],
    )
    assert fleet.exit_code == 1
    fleet_payload = json.loads(fleet.output)
    assert shlex.split(fleet_payload["resume_command"]) == [
        "aig",
        "fleet",
        "run",
        "--config",
        str(config.resolve()),
        "--task",
        "task:resume",
        "--once",
        "--json",
    ]


def test_configured_run_accepts_task_and_resume_alias(monkeypatch, tmp_path):
    config = tmp_path / "workers.toml"
    config.write_text("", encoding="utf-8")
    resumes: list[str | None] = []
    once_values: list[bool] = []
    monkeypatch.setattr(
        "aigineering.cli.infrastructure.require_collaboration", lambda: None
    )
    monkeypatch.setattr(
        "aigineering.cli.run.prepare_configured_run",
        lambda _path, *, resume_task_id=None: (
            resumes.append(resume_task_id) or object()
        ),
    )
    monkeypatch.setattr(
        "aigineering.cli.run.run_configured",
        lambda *_args, **kwargs: (
            once_values.append(kwargs.get("once", False))
            or SimpleNamespace(
                contract_id="contract:test",
                status="completed",
                completed=True,
                timed_out=False,
                worker_errors=(),
                worker_failure_details=(
                    {
                        "kind": "invocation_failure",
                        "status": "invocation_failed",
                        "contract_id": "task:failure",
                        "claim_id": "lease:" + "b" * 64,
                        "category": "provider_error",
                    },
                ),
                capture_warnings=(),
            )
        ),
    )

    runner = CliRunner()
    for flag in ("--task", "--resume"):
        result = runner.invoke(
            cli, ["run", "--config", str(config), flag, "target", "--once"]
        )
        assert result.exit_code == 0, result.output
        assert "worker error:" not in result.output
        assert "worker failure detail:" in result.output
        assert "lease:" + "b" * 64 in result.output
    assert resumes == ["target", "target"]
    assert once_values == [True, True]


def test_configured_fleet_once_selects_shared_cycle_service(monkeypatch, tmp_path):
    config = tmp_path / "workers.toml"
    config.write_text("", encoding="utf-8")
    prepared = object()
    calls = []
    monkeypatch.setattr(
        "aigineering.cli.infrastructure.require_collaboration", lambda: None
    )
    monkeypatch.setattr(
        "aigineering.cli.fleet.prepare_configured_run",
        lambda _path, *, resume_task_id=None: prepared,
    )

    def run_service(value, *, timeout, once=False):
        calls.append((value, timeout, once))
        return SimpleNamespace(
            contract_id="task:cycle",
            status="submitted",
            completed=False,
            timed_out=False,
            worker_errors=(),
            worker_failure_details=(),
            capture_warnings=(),
            stop_reason="cycle_boundary",
            cycles=(),
            submission_status="submitted",
            projection={
                "status": "submitted",
                "blockers": ["qualification:independent_acceptance"],
            },
        )

    monkeypatch.setattr("aigineering.cli.fleet.run_configured", run_service)
    result = CliRunner().invoke(
        cli,
        [
            "fleet",
            "run",
            "--config",
            str(config),
            "--task",
            "task:target",
            "--once",
            "--json",
        ],
    )
    assert result.exit_code == 1
    assert json.loads(result.output)["status"] == "submitted"
    assert calls == [(prepared, 300.0, True)]


def test_configured_fleet_once_human_shows_only_safe_failure_diagnostics(
    monkeypatch, tmp_path
):
    config = tmp_path / "workers.toml"
    config.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        "aigineering.cli.infrastructure.require_collaboration", lambda: None
    )
    monkeypatch.setattr(
        "aigineering.cli.fleet.prepare_configured_run",
        lambda *_args, **_kwargs: object(),
    )
    claim_id = "lease:" + "c" * 64
    monkeypatch.setattr(
        "aigineering.cli.fleet.run_configured",
        lambda *_args, **_kwargs: SimpleNamespace(
            contract_id="task:failed",
            status="failed",
            completed=False,
            timed_out=False,
            worker_errors=("PRIVATE_RUN_FAILURE_MARKER",),
            worker_failure_details=(
                {
                    "kind": "invocation_failure",
                    "status": "invocation_failed",
                    "contract_id": "task:failed",
                    "claim_id": claim_id,
                    "category": "provider_error",
                    "status_code": None,
                },
            ),
            capture_warnings=(),
            stop_reason="invocation_failed",
            cycles=(),
            submission_status="failed",
            projection={"status": "failed", "blockers": ["claim:failed"]},
        ),
    )

    result = CliRunner().invoke(
        cli,
        [
            "fleet",
            "run",
            "--config",
            str(config),
            "--task",
            "task:failed",
            "--once",
        ],
    )

    assert result.exit_code == 1
    assert "fleet failed: task:failed" in result.output
    assert "worker error: worker invocation failed for task" in result.output
    assert '"task:failed"' in result.output
    assert claim_id in result.output
    assert "category=provider_error" in result.output
    assert "next_step: Inspect task audit and diagnostics" in result.output
    assert "PRIVATE_RUN_FAILURE_MARKER" not in result.output


def test_resume_alias_preserves_legacy_single_worker_task_mode(monkeypatch):
    targets: list[str | None] = []
    monkeypatch.setattr(
        "aigineering.cli.run._run_task_pool",
        lambda **kwargs: targets.append(kwargs["target_task_id"]),
    )
    result = CliRunner().invoke(cli, ["run", "--resume", "contract:legacy"])
    assert result.exit_code == 0, result.output
    assert targets == ["contract:legacy"]


def test_empty_task_and_resume_ids_reject_before_configured_service(
    monkeypatch, tmp_path
):
    config = tmp_path / "workers.toml"
    config.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        "aigineering.cli.run.prepare_configured_run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("empty task IDs must fail before service setup")
        ),
    )
    runner = CliRunner()
    for args in (("--task", " "), ("--resume", "")):
        result = runner.invoke(cli, ["run", "--config", str(config), *args])
        assert result.exit_code != 0
        assert "must not be empty or whitespace" in result.output


def test_configured_run_rejects_conflicting_modes_before_service(monkeypatch, tmp_path):
    config = tmp_path / "workers.toml"
    config.write_text("", encoding="utf-8")

    def unexpected(*_args, **_kwargs):
        raise AssertionError("invalid CLI combination must fail before service")

    monkeypatch.setattr("aigineering.cli.run.prepare_configured_run", unexpected)
    monkeypatch.setattr(
        "aigineering.cli.infrastructure.require_collaboration", lambda: None
    )
    runner = CliRunner()
    for args in (
        ["goal"],
        ["--input", "x=input.txt"],
        ["--output", "out.md"],
        ["--worker", "mock"],
        ["--model", "explicit"],
        ["--tool-registry", "package:factory"],
        ["--behavior-label", "review"],
        ["--save-config"],
        ["--interval", "0.2"],
        ["--task", "one", "--resume", "two"],
    ):
        result = runner.invoke(cli, ["run", "--config", str(config), *args])
        assert result.exit_code != 0
        assert (
            "cannot be combined" in result.output or "Choose only one" in result.output
        )


def test_configured_run_once_accepts_exact_resume_target(monkeypatch, tmp_path):
    config = tmp_path / "workers.toml"
    config.write_text("", encoding="utf-8")
    prepared = object()
    prepared_targets = []
    service_calls = []
    monkeypatch.setattr(
        "aigineering.cli.infrastructure.require_collaboration", lambda: None
    )
    monkeypatch.setattr(
        "aigineering.cli.run.prepare_configured_run",
        lambda _path, *, resume_task_id=None: (
            prepared_targets.append(resume_task_id) or prepared
        ),
    )
    monkeypatch.setattr(
        "aigineering.cli.run.run_configured",
        lambda value, *, timeout, once=False: (
            service_calls.append((value, timeout, once))
            or SimpleNamespace(
                contract_id="task:resume",
                status="running",
                completed=False,
                timed_out=False,
                worker_errors=(),
                worker_failure_details=(),
                capture_warnings=(),
                stop_reason="cycle_boundary",
                cycles=(),
                submission_status=None,
                projection={"status": "running", "blockers": ["claim:ready"]},
            )
        ),
    )
    result = CliRunner().invoke(
        cli,
        ["run", "--config", str(config), "--resume", "task:resume", "--once", "--json"],
    )
    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["blockers"] == ["claim:ready"]
    assert "--resume task:resume --once" in payload["resume_command"]
    assert prepared_targets == ["task:resume"]
    assert service_calls == [(prepared, 60.0, True)]


def test_workspace_option_restores_process_cwd_after_invocation(tmp_path):
    runner = CliRunner()
    original = Path.cwd()
    workspace = tmp_path / "work"
    workspace.mkdir()

    import click

    @click.command("cwd-probe")
    def cwd_probe():
        click.echo(Path.cwd())

    cli.add_command(cwd_probe)
    try:
        result = runner.invoke(cli, ["-C", str(workspace), "cwd-probe"])
    finally:
        cli.commands.pop("cwd-probe", None)

    assert result.exit_code == 0, result.output
    assert result.output.strip() == str(workspace.resolve())
    assert Path.cwd() == original


def test_workspace_relative_config_runs_real_local_worker(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv(
        "AIG_ACTOR_KEY_FILE", str(workspace / "identity" / "root.ed25519")
    )
    monkeypatch.setattr(
        "aigineering.fleet_config.build_fleet_worker",
        lambda _spec: _WritingWorker(),
    )
    (workspace / "workers.toml").write_text(
        '[fleet]\ndb_path=".aig/store.db"\npoll_interval=0.01\n'
        '[[workers]]\nid="cli-configured-worker"\nkind="local"\n'
        'worker_factory="fixture:worker"\n',
        encoding="utf-8",
    )
    (workspace / "input.txt").write_text("local fixture input", encoding="utf-8")
    (workspace / "run.toml").write_text(
        '[run]\nfleet="workers.toml"\n'
        '[[inputs]]\nname="source"\npath="input.txt"\n'
        '[task]\nname="cli-root"\ninputs=["source"]\nactivation="source"\n'
        'outputs=["result"]\nbudget=1\n',
        encoding="utf-8",
    )
    original = Path.cwd()

    result = CliRunner().invoke(
        cli,
        ["-C", str(workspace), "run", "--config", "run.toml", "--json"],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["status"] == "complete"
    assert payload["completed"] is True
    assert Path.cwd() == original

    resumed = CliRunner().invoke(
        cli,
        [
            "-C",
            str(workspace),
            "run",
            "--config",
            "run.toml",
            "--resume",
            payload["contract_id"],
            "--once",
            "--json",
        ],
    )
    assert resumed.exit_code == 0, resumed.output
    resumed_payload = json.loads(resumed.output)
    assert resumed_payload["contract_id"] == payload["contract_id"]
    assert resumed_payload["completed"] is True


def test_workspace_is_restored_when_subcommand_validation_fails(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    original = Path.cwd()

    result = CliRunner().invoke(
        cli,
        ["-C", str(workspace), "run", "--config", "missing.toml"],
    )

    assert result.exit_code != 0
    assert Path.cwd() == original


def test_configured_timeout_must_be_finite_and_positive(monkeypatch, tmp_path):
    config = tmp_path / "workers.toml"
    config.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        "aigineering.cli.run.prepare_configured_run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("timeout must validate before setup")
        ),
    )
    for value in ("0", "-1", "inf", "nan"):
        result = CliRunner().invoke(
            cli,
            ["run", "--config", str(config), "--wait-timeout", value],
        )
        assert result.exit_code != 0
        assert "finite positive" in result.output


def test_legacy_fleet_run_delegates_and_reports_incomplete_result(
    monkeypatch, tmp_path
):
    config = tmp_path / "workers.toml"
    config.write_text("", encoding="utf-8")
    prepared = object()
    calls: list[tuple] = []
    monkeypatch.setattr(
        "aigineering.cli.fleet.prepare_configured_run",
        lambda path, *, resume_task_id=None: (
            calls.append(("prepare", path, resume_task_id)) or prepared
        ),
    )
    monkeypatch.setattr(
        "aigineering.cli.fleet.run_configured",
        lambda value, *, timeout: (
            calls.append(("run", value, timeout))
            or SimpleNamespace(
                contract_id="contract:blocked",
                status="blocked",
                completed=False,
                timed_out=True,
                worker_errors=("no eligible worker",),
                worker_failure_details=(),
                capture_warnings=("storage_limit",),
            )
        ),
    )

    result = CliRunner().invoke(
        cli,
        ["fleet", "run", "--config", str(config), "--task", "contract:blocked"],
    )

    assert result.exit_code == 1
    assert "fleet blocked: contract:blocked" in result.output
    assert (
        "worker error: worker invocation failed; exact claim diagnostics are unavailable"
        in result.output
    )
    assert "no eligible worker" not in result.output
    assert "capture warning: storage_limit" in result.output
    assert calls == [
        ("prepare", str(config), "contract:blocked"),
        ("run", prepared, 300.0),
    ]

    json_result = CliRunner().invoke(
        cli,
        [
            "fleet",
            "run",
            "--config",
            str(config),
            "--task",
            "contract:blocked",
            "--json",
        ],
    )
    assert json_result.exit_code == 1
    payload = json.loads(json_result.output)
    assert payload["worker_failure_details"] == []
    assert payload["worker_errors"] == [
        "worker invocation failed; exact claim diagnostics are unavailable"
    ]
    assert "no eligible worker" not in json_result.output


@pytest.mark.parametrize("fleet", [False, True])
def test_full_configured_failure_exposes_projection_and_exact_audit_guidance(
    monkeypatch, tmp_path, fleet
):
    config = tmp_path / "workers.toml"
    config.write_text("", encoding="utf-8")
    module = "aigineering.cli.fleet" if fleet else "aigineering.cli.run"
    monkeypatch.setattr(
        "aigineering.cli.infrastructure.require_collaboration", lambda: None
    )
    monkeypatch.setattr(f"{module}.prepare_configured_run", lambda *_a, **_k: object())
    monkeypatch.setattr(
        f"{module}.run_configured",
        lambda *_a, **_k: SimpleNamespace(
            contract_id="task:root",
            status="timed_out",
            completed=False,
            timed_out=True,
            worker_errors=(),
            worker_failure_details=(),
            capture_warnings=(),
            projection={
                "status": "expanded",
                "blockers": ["claim:submitted", "descendant_failed:task:verifier"],
            },
        ),
    )
    arguments = ["fleet", "run"] if fleet else ["run"]
    arguments += ["--config", str(config)]
    if fleet:
        arguments += ["--task", "task:root"]
    result = CliRunner().invoke(cli, arguments + ["--json"])
    assert result.exit_code == 1, result.output
    payload = json.loads(result.output)
    assert payload["projection"]["status"] == "expanded"
    assert "descendant_failed:task:verifier" in payload["blockers"]
    assert "task:verifier" in payload["next_step"]
    assert "aig task audit" in payload["next_step"]
    assert "resume_command" not in payload


@pytest.mark.parametrize("task_status", ["completed", "failed"])
def test_deadline_presentation_uses_terminal_projection_after_join(task_status):
    from aigineering.cli._cycle_result import configured_cycle_payload

    result = SimpleNamespace(
        contract_id="task:drained",
        status="timed_out",
        completed=False,
        timed_out=True,
        stop_reason="deadline",
        cycles=(),
        submission_status=None,
        worker_errors=(),
        worker_failure_details=(),
        capture_warnings=(),
        projection={
            "status": task_status,
            "terminal": True,
            "blockers": [f"terminal:{task_status}"],
        },
    )
    payload = configured_cycle_payload(result, resume_command="must not be offered")
    assert payload["timed_out"] is True
    assert payload["completed"] is False
    assert payload["projection"]["status"] == task_status
    assert "resume_command" not in payload
    assert (
        "aig task result" in payload["next_step"]
        if task_status == "completed"
        else "audit" in payload["next_step"]
    )


@pytest.mark.parametrize("recoveries", [[], ["task:published-recovery"]])
def test_submitted_projection_never_offers_original_claim_rerun(recoveries):
    from aigineering.cli._cycle_result import configured_cycle_payload

    result = SimpleNamespace(
        contract_id="task:submitted",
        status="timed_out",
        completed=False,
        timed_out=True,
        worker_errors=(),
        worker_failure_details=(),
        capture_warnings=(),
        projection={
            "status": "submitted",
            "blockers": ["claim:submitted"],
            "recoveries": recoveries,
            "silent_failure_risks": []
            if recoveries
            else [{"code": "submitted_without_recovery"}],
        },
    )
    payload = configured_cycle_payload(
        result, resume_command="must not rerun original claim"
    )
    assert "resume_command" not in payload
    assert "audit" in payload["next_step"]
    if recoveries:
        assert recoveries[0] in payload["next_step"]
        assert "eligible" in payload["next_step"]
    else:
        assert "new signed work" in payload["next_step"]
