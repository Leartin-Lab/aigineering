"""Fresh-workspace checks for CLI callers and human operators."""

import json

import pytest
from click.testing import CliRunner

from aigineering.cli.main import cli


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("AIGINEERING_COLLABORATION", "local")
    monkeypatch.setenv("AIG_ACTOR_KEY_FILE", str(tmp_path / "key"))
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.mark.parametrize(
    "command",
    [
        "task board",
        "task list",
        "task stats",
        "task show x",
        "task result x",
        "task status x",
        "task wait x --timeout 0",
        "task audit x",
        "task acceptance x",
        "asset ls",
        "asset show x",
        "asset versions x",
        "asset lineage x",
        "task create --name example --output report",
        "verify attest --contract x --output report --asset y",
    ],
)
def test_missing_workspace_is_actionable_without_bootstrap(workspace, command):
    for as_json in (True, False):
        args = command.split()
        result = CliRunner().invoke(cli, args + (["--json"] if as_json else []))
        assert result.exit_code == 1, (result.output, result.exception)
        assert not list(workspace.iterdir())
        assert (
            "aig domain init" in result.output and "redis" not in result.output.lower()
        )
        if as_json:
            error = json.loads(result.stdout)["error"]
            if args[0] == "task" and args[1] in (
                "board",
                "list",
                "stats",
                "show",
                "result",
            ):
                error = error["code"]
            assert error == "workspace_uninitialized"


@pytest.mark.parametrize(
    ("option", "value"),
    [
        ("--acceptance-policy", "[1]"),
        ("--sensitive-input-policy", "{"),
        ("--budget", "0"),
    ],
)
def test_create_validation_is_structured_before_open(workspace, option, value):
    result = CliRunner().invoke(
        cli, ["task", "create", "--name", "x", option, value, "--json"]
    )
    assert result.exit_code == 2
    data = json.loads(result.stdout)
    assert (
        data["ok"] is False
        and data["error"] == "invalid_task"
        and option in data["message"]
    )
    assert not list(workspace.iterdir())


def test_asset_inspection_is_read_only_even_when_empty(workspace, monkeypatch):
    from aigineering.core.sqlite_store import SQLiteStore

    runner = CliRunner()
    assert runner.invoke(cli, ["domain", "init"]).exit_code == 0
    original = SQLiteStore.__init__

    def readonly(self, *args, **kwargs):
        assert kwargs.get("read_only") is True
        original(self, *args, **kwargs)

    monkeypatch.setattr(SQLiteStore, "__init__", readonly)
    for args, code in [
        (["ls"], 0),
        (["versions", "unknown"], 0),
        (["show", "unknown"], 1),
        (["lineage", "unknown"], 1),
    ]:
        result = runner.invoke(cli, ["asset", *args, "--json"])
        assert result.exit_code == code, (result.output, result.exception)
        data = json.loads(result.stdout)
        if code:
            assert data["error"] == "asset_not_found"
        else:
            assert data == []


def test_offline_acceptance_keeps_writes_protected(workspace, monkeypatch):
    runner = CliRunner()
    assert runner.invoke(cli, ["domain", "init"]).exit_code == 0
    task = json.loads(
        runner.invoke(
            cli, ["task", "create", "--name", "demo", "--output", "report", "--json"]
        ).stdout
    )["contract_id"]
    monkeypatch.setenv("AIGINEERING_COLLABORATION", "redis")

    def offline(*args, **kwargs):
        pytest.fail("offline acceptance must not access the relay")

    monkeypatch.setattr("aigineering.app.runtime_env.require_redis", offline)
    read = runner.invoke(cli, ["--offline", "task", "acceptance", task, "--json"])
    assert (
        read.exit_code == 0
        and json.loads(read.stdout)["outputs"][0]["status"] == "missing"
    )
    write = runner.invoke(
        cli,
        [
            "--offline",
            "verify",
            "attest",
            "--contract",
            task,
            "--asset",
            "x",
            "--output",
            "report",
        ],
    )
    assert write.exit_code == 2 and "--offline permits only" in write.output


@pytest.mark.parametrize(
    ("selection", "status"),
    [
        (["--once"], "idle"),
        (["--task", "unknown"], "error"),
        (["--resume", "unknown"], "error"),
    ],
)
def test_pool_entry_does_not_bootstrap_by_accident(workspace, selection, status):
    result = CliRunner().invoke(cli, ["run", *selection, "--worker", "mock", "--json"])
    assert result.exit_code == 1
    data = json.loads(result.stdout)
    assert data["status"] == status and data["cycles"] == []
    assert "aig domain init" in data["next_step"]
    assert not list(workspace.iterdir())


def test_unknown_target_does_not_load_tools_or_register_workers(workspace, monkeypatch):
    runner = CliRunner()
    assert runner.invoke(cli, ["domain", "init"]).exit_code == 0
    before = runner.invoke(cli, ["collaboration", "status", "--json"]).stdout
    files = set(workspace.rglob("*"))

    def forbidden(*args, **kwargs):
        pytest.fail("unknown target must not prepare resources")

    monkeypatch.setattr("aigineering.cli.run.load_tool_registry", forbidden)
    result = runner.invoke(
        cli,
        [
            "run",
            "--task",
            "unknown",
            "--worker",
            "mock",
            "--tool-registry",
            "example:registry",
            "--json",
        ],
    )
    assert result.exit_code == 1 and "not found" in json.loads(result.stdout)["error"]
    assert before == runner.invoke(cli, ["collaboration", "status", "--json"]).stdout
    assert files == set(workspace.rglob("*"))
