"""Equivalent declarations share one publication while retaining their CLI forms."""

import json

from click.testing import CliRunner

from aigineering.cli.main import cli
from aigineering.core.sqlite_store import SQLiteStore


def test_declaration_options_replay_the_same_signed_task(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    assert runner.invoke(cli, ["domain", "init"]).exit_code == 0
    args = (
        "--name same --input source --output report --output summary --activation source "
        "--budget 7 --label urgent --tool fetch --requires-capability read --worker-pool main "
        "--delegate-capability inspect --delegate-pool other --json"
    ).split() + [
        "--sensitive-input-policy",
        '{"required_trust_tier":"verified"}',
        "--acceptance-policy",
        '{"mode":"independent","policy_version":"v1","verifier_capabilities":["verify.human"]}',
    ]
    task = runner.invoke(cli, ["task", "create", *args])
    assert task.exit_code == 0, task.output
    with SQLiteStore(".aig/store.db", read_only=True) as store:
        revision = store.get_runtime_revision()
        (bound,) = store.get_all_contracts()
        assert bound.inputs == ("source",) and bound.activation == "source"
        assert bound.budget == 7 and bound.tool_scope == ("fetch",)
        assert bound.labels == ("urgent",)
        assert bound.worker_capabilities == ("read",) and bound.worker_pools == (
            "main",
        )
        assert bound.delegation_capabilities == ("inspect",)
        assert bound.delegation_pools == ("other",)
        assert bound.sensitive_input_policy["required_trust_tier"] == "verified"
        assert bound.acceptance_policy["verifier_capabilities"] == ("verify.human",)
        assert json.loads(task.stdout) == {
            "ok": True,
            "name": "same",
            "contract_id": bound.id,
            "outputs": ["report", "summary"],
        }
        added = runner.invoke(cli, ["contract", "add", *args])
        assert added.exit_code == 0, added.output
        assert json.loads(added.stdout) == {"name": "same", "id": bound.id}
        assert store.get_runtime_revision() == revision
