"""One real CLI publication flow and its read-only HTTP projection."""

import json

import pytest
from click.testing import CliRunner

from aigineering.cli.main import cli
from aigineering.core.sqlite_store import SQLiteStore


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AIGINEERING_COLLABORATION", "local")
    monkeypatch.setenv("AIG_ACTOR_KEY_FILE", str(tmp_path / "key"))
    return CliRunner()


def invoke(local, *args):
    result = local.invoke(cli, [*args, "--json"])
    assert result.exit_code == 0, (result.output, result.exception)
    return json.loads(result.stdout)


def revision():
    with SQLiteStore(".aig/store.db", read_only=True) as store:
        return store.get_runtime_revision()


def test_layered_review_rejection_and_correction(local, monkeypatch):
    invoke(local, "domain", "init")

    def publish(name, content):
        return invoke(local, "asset", "add", "--name", name, "--content", content)["id"]

    source = publish("samples", "[12,18,24]")
    policy = {
        "mode": "independent",
        "policy_version": "sum-v1",
        "required_attestations": 1,
        "verifier_capabilities": ["verify.human"],
        "evidence_asset_ids": [source],
        "output_shapes": {"report": {"total": "number"}},
    }
    task = invoke(
        local,
        "task",
        "create",
        "--name",
        "total",
        "--input",
        "samples",
        "--output",
        "report",
        "--acceptance-policy",
        json.dumps(policy),
    )["contract_id"]

    def view(status):
        before = revision()
        data = invoke(local, "task", "acceptance", task)
        assert before == data["revision"] == revision()
        assert "content" not in json.dumps(data) and "total" not in json.dumps(data)
        (output,) = data["outputs"]
        assert output["status"] == status
        assert output["evidence_asset_ids"] == [source]
        return output

    assert view("missing")["next_action"] == "publish_output"
    publish("report", '{"total":"fifty-four"}')
    assert view("ineligible")["candidates"][0]["shape_matches"] is False
    attempt = local.invoke(
        cli,
        [
            "run",
            "--once",
            "--worker",
            "mock",
            "--mock-output",
            "/exec " + json.dumps({"outputs": {"report": '{"total":55}'}}),
            "--json",
        ],
    )
    assert attempt.exit_code == 1
    assert json.loads(attempt.stdout)["submission_status"] == "accepted"
    hint = f"aig task acceptance {task}"
    assert hint in json.loads(attempt.stdout)["next_step"]
    for args, code in [
        (("status", task), 0),
        (("wait", task, "--timeout", "0"), 1),
        (("result", task), 1),
    ]:
        for output in ([], ["--json"]):
            observed = local.invoke(cli, ["task", *args, *output])
            assert observed.exit_code == code and hint in observed.output
            if output:
                assert json.loads(observed.stdout)["ok"] is False
    (wrong,) = [
        item["asset_id"]
        for item in view("pending")["candidates"]
        if item["status"] == "pending"
    ]
    assert view("pending")["next_action"] == "review_output"
    assert invoke(local, "task", "board")["data"]["total"] == 1
    attest = ("verify", "attest", "--contract", task, "--output", "report", "--asset")
    before = revision()
    result = local.invoke(cli, [*attest, wrong, "--verdict", "accepted"])
    assert result.exit_code == 1 and "evidence" in result.output
    missing = local.invoke(cli, [*attest, wrong, "--json"])
    assert missing.exit_code == 1
    error = json.loads(missing.stdout)
    assert error["error"] == "evidence_mismatch"
    assert (
        error["required_evidence_asset_ids"] == [source] and hint in error["next_step"]
    )
    assert before == revision()
    reject = (*attest, wrong, "--evidence-asset", source, "--verdict", "rejected")
    receipt = invoke(local, *reject)
    assert receipt["accepted"] and receipt["verdict"] == "rejected"
    assert not receipt["qualified"] and receipt["qualification_id"] is None
    assert receipt["attestation_id"] and hint in receipt["next_step"]
    before = revision()
    assert invoke(local, *reject) == receipt
    assert revision() == before
    rejected = view("rejected")
    assert rejected["asset_id"] is None
    assert invoke(local, "task", "status", task)["status"] != "completed"
    right = publish("report", '{"total":54}')
    assert view("pending")["asset_id"] is None
    accepted = invoke(
        local, *attest, right, "--evidence-asset", source, "--verdict", "accepted"
    )
    assert accepted["qualified"]
    output = view("satisfied")
    assert output["asset_id"] == right and output["next_action"] is None
    items = {item["asset_id"]: item for item in output["candidates"]}
    assert items[wrong]["rejected_verifier_actor_ids"] and items[wrong]["shape_matches"]
    assert items[right]["qualification_id"] == accepted["qualification_id"]
    assert items[right]["attestation_ids"] == [accepted["attestation_id"]]
    assert items[wrong]["attestation_ids"] == [receipt["attestation_id"]]
    assert receipt["verifier_actor_id"] in items[wrong]["rejected_verifier_actor_ids"]
    assert (
        items[right]["accepted_verifier_actor_ids"]
        == items[wrong]["rejected_verifier_actor_ids"]
    )
    assert (
        items[right]["producer_actor_id"]
        not in items[right]["accepted_verifier_actor_ids"]
    )
    assert invoke(local, "task", "status", task)["status"] == "completed"
    with monkeypatch.context() as patch:
        patch.setattr(SQLiteStore, "read_candidate_publication", lambda *_: ())
        broken = local.invoke(cli, ["task", "acceptance", task, "--json"])
        assert broken.exit_code == 1 and "invalid_acceptance_history" in broken.output
    assert view("satisfied") == output
    conflicting = local.invoke(
        cli,
        [*attest, wrong, "--verdict", "accepted", "--evidence-asset", source, "--json"],
    )
    assert conflicting.exit_code == 1
    failure = json.loads(conflicting.stdout)
    assert failure["error"] == "attestation_rejected" and failure["accepted"] is False
    with SQLiteStore(".aig/store.db", read_only=True) as store:
        assert (
            store.get_runtime_record(failure["rejection_id"]).record_type
            == "candidate.rejected"
        )
    assert view("satisfied") == output
    text = local.invoke(cli, ["task", "acceptance", task])
    assert text.exit_code == 0
    assert (
        "rejected by" in text.stdout
        and "accepted by" in text.stdout
        and source in text.stdout
    )
    assert "total" not in text.stdout


def test_same_read_only_acceptance_in_http_and_cli(local, monkeypatch):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from aigineering.server.app import app
    from pathlib import Path

    monkeypatch.setenv("AIGINEERING_OPERATOR_TOKEN", "test-op-token")
    op_headers = {"Authorization": "Bearer test-op-token"}
    with TestClient(app) as client:
        for missing in ("workspace_uninitialized", "contract_not_found"):
            result = local.invoke(cli, ["task", "acceptance", "unknown", "--json"])
            assert result.exit_code == 1 and missing in result.output
            response = client.get("/contracts/unknown/acceptance", headers=op_headers)
            assert response.status_code == 404
            assert response.json()["code"] == missing
            if missing == "workspace_uninitialized":
                assert not Path(".aig/store.db").exists()
                invoke(local, "domain", "init")
        task = invoke(
            local, "task", "create", "--name", "example", "--output", "report"
        )["contract_id"]
        invoke(local, "asset", "add", "--name", "report", "--content", "not-in-view")
        before = revision()
        data = invoke(local, "task", "acceptance", task)
        assert data["outputs"][0]["status"] == "satisfied"
        (direct,) = data["outputs"][0]["candidates"]
        assert direct["source"] == "unclaimed"
        assert direct["cross_root"] is None
        assert direct["producer_domain_id"] == data["domain_id"]
        http_res = client.get(f"/contracts/{task}/acceptance", headers=op_headers)
        assert http_res.status_code == 200
        http_body = http_res.json()
        assert {
            **http_body["data"]["acceptance"],
            "revision": http_body["revision"],
        } == data
        assert before == revision()
