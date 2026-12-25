"""Task publication rejects work that cannot deliver an Asset."""

import json

import pytest
from click.testing import CliRunner

from aigineering.cli.main import cli
from aigineering.core.control_plane import build_control_plane_contract
from aigineering.protocol.effect_builders import contract_declaration_effect
from conftest import candidate_runtime


@pytest.mark.parametrize("command", [("task", "create"), ("contract", "add")])
@pytest.mark.parametrize(
    "options",
    [
        (),
        ("--output", " "),
        ("--output", " report "),
        ("--output", "x", "--output", "x"),
    ],
)
def test_invalid_outputs_before_opening_workspace(
    command, options, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        cli, [*command, "--name", "publish", *options, "--json"]
    )
    assert result.exit_code != 0
    failure = json.loads(result.output)
    assert failure["error"] == "invalid_task"
    assert "output" in failure["message"]
    assert not (tmp_path / ".aig").exists()


@pytest.mark.parametrize("outputs", [(), ("",), ("x", "  "), ("report\t",), ("x", "x")])
def test_invalid_signed_declaration_has_no_work_or_grant(temp_sqlite_store, outputs):
    store = temp_sqlite_store
    publisher = candidate_runtime(store).publisher
    task = build_control_plane_contract(name="publish", outputs=outputs)
    decision = publisher.publish(
        (contract_declaration_effect(task),), idempotency_key="invalid"
    )
    assert not decision.accepted
    assert any(
        "output" in str(row.payload.get("reason")) for row in decision.runtime_records
    )
    assert store.get_contract(task.id) is None
    assert not store.read_task_facts(
        task.id, ("allowance.granted", "contract.declared")
    )


@pytest.mark.parametrize("route", ["/contracts", "/candidates"])
@pytest.mark.parametrize("outputs", [[], None, "report", [" "], [" report "]])
def test_invalid_signed_http_outputs(route, outputs, tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from test_server import OP_HEADERS, _candidate_body, _signed_client
    from aigineering.core.sqlite_store import SQLiteStore
    from aigineering.protocol.candidate import CandidateEffect
    from aigineering.protocol.wire import contract_to_dict

    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client(monkeypatch)
    fields = contract_to_dict(
        build_control_plane_contract(name="publish", outputs=tuple(outputs or ()))
    )
    fields["outputs"] = outputs
    body = _candidate_body(
        actor, CandidateEffect("contract.declare", {"contract": fields})
    )
    response = client.post(route, json=body)
    assert response.status_code == 422
    payload = response.json()
    assert payload["outcome"] == "business_failure"
    assert payload["code"] == "candidate_rejected"
    rejection_id = payload["identifiers"]["rejection_id"]
    with SQLiteStore(".aig/store.db", read_only=True) as store:
        rejection = store.get_runtime_record(rejection_id)
        assert rejection is not None
        assert "output" in str(rejection.payload.get("reason", "")).lower()
    contracts_res = client.get("/contracts", headers=OP_HEADERS)
    assert contracts_res.status_code == 200
    assert contracts_res.json()["data"]["entries"] == []


@pytest.mark.parametrize("outputs", [None, "report", {"output": "name"}, [1]])
def test_python_declaration_never_splits_scalar_outputs(outputs):
    from aigineering.app.task_ops import prepare_task_contract

    with pytest.raises(ValueError, match="outputs"):
        prepare_task_contract({"name": "publish", "outputs": outputs})
