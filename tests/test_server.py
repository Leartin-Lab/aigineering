"""Tests for optional FastAPI server surface."""

from __future__ import annotations

import json
import sqlite3

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient

from conftest import candidate_runtime
from test_shared_definition_output import _graph_output_effects

from aigineering import __version__
from aigineering.adapters.redis_query import QueryProjectionUnavailable
from aigineering.agent.harness import HarnessCandidateAdapter, candidate_json
from aigineering.core.commitment import CandidateCommitter
from aigineering.core.control_plane import build_control_plane_contract
from aigineering.core.asset_versions import (
    create_replacement_claim,
    create_slice_asset,
)
from aigineering.core.domain import initialize_genesis
from aigineering.core.signing import Ed25519Signer
from aigineering.core.sqlite_store import SQLiteStore
from aigineering.core.worker_routing import WorkerRegistration
from aigineering.protocol.candidate import (
    ActorKey,
    CandidateEffect,
    candidate_proposal_from_dict,
    candidate_proposal_to_dict,
    create_candidate_proposal,
    create_genesis_manifest,
)
from aigineering.protocol.wire import contract_to_dict
from aigineering.protocol.immutability import deep_thaw
from aigineering.runtime_services import claim_next_application_package
from aigineering.protocol.effect_builders import (
    actor_authorization_effect,
    asset_proposal_effect,
    replacement_claim_effect,
    worker_claim_effect,
    worker_claim_renewal_effect,
    worker_registration_effect,
)
from aigineering.server.app import app


def test_server_reports_package_version():
    assert app.version == __version__


def test_http_reader_closes_connection(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with SQLiteStore(".aig/store.db"):
        pass
    stores = []

    def track_store(*, read_only):
        assert read_only
        stores.append(SQLiteStore(".aig/store.db", read_only=True))
        return stores[-1]

    monkeypatch.setattr("aigineering.application.persistent_store", track_store)
    response = TestClient(app).get("/contracts")
    assert response.status_code == 200
    assert len(stores) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        stores[0].get_runtime_revision()


def _signed_client():
    signer = Ed25519Signer()
    genesis = create_genesis_manifest(
        "server-test",
        [
            ActorKey(
                "test:client",
                "root",
                signer.kind,
                signer.signer_id,
                (
                    "actor.authorize",
                    "asset.publish",
                    "asset.relate",
                    "contract.publish",
                    "worker.register",
                    "task.assignment.manage",
                ),
            )
        ],
        "policy:test",
    )
    store = SQLiteStore(".aig/store.db")
    initialize_genesis(store, genesis)
    store.close()
    return TestClient(app), (signer, genesis)


def _candidate_body(actor, *effects: CandidateEffect):
    signer, genesis = actor
    return candidate_proposal_to_dict(
        create_candidate_proposal(
            domain_id=genesis.id,
            actor_id="test:client",
            key_id="root",
            effects=effects,
            signer=signer,
        )
    )


def _signed_slice_effects(source, *, slice_name, range_spec):
    sliced = create_slice_asset(source, slice_name=slice_name, range_spec=range_spec)
    claim = create_replacement_claim(
        source.id,
        sliced.id,
        definition_hash=sliced.definition_hash,
        claim_type="slice",
        lineage_id=source.lineage_id or source.id,
        range_spec=range_spec,
    )
    return (
        asset_proposal_effect(sliced),
        replacement_claim_effect(claim, replacement_effect_index=0),
    )


def _register_worker(client, actor, worker_id: str):
    root_signer, genesis = actor
    worker_signer = Ed25519Signer()
    key = ActorKey(
        worker_id,
        "worker-1",
        worker_signer.kind,
        worker_signer.signer_id,
        ("worker.submit",),
    )
    registration = WorkerRegistration(
        worker_id,
        actor_id=worker_id,
        key_id=key.key_id,
    )
    proposal = create_candidate_proposal(
        domain_id=genesis.id,
        actor_id="test:client",
        key_id="root",
        effects=[
            actor_authorization_effect(key),
            worker_registration_effect(registration),
        ],
        signer=root_signer,
        idempotency_key=f"register:{worker_id}",
    )
    response = client.post("/candidates", json=candidate_proposal_to_dict(proposal))
    assert response.status_code == 200, response.text
    return worker_signer, key


def _worker_submission(actor, worker_key, package, raw_output: str):
    signer, key = worker_key
    _root_signer, genesis = actor
    raw = raw_output
    if not raw.lstrip().startswith("/"):
        name, _, content = raw.partition(":")
        raw = "/exec " + json.dumps({"outputs": {name.strip(): content.strip()}})
    adapter = HarnessCandidateAdapter(genesis.id, key, signer)
    return json.loads(
        candidate_json(
            adapter.result_candidate(
                package,
                raw,
                idempotency_key=f"remote-{package['package_id']}",
            )
        )
    )


def _worker_command(actor, worker_key, effect: CandidateEffect, request_id: str):
    signer, key = worker_key
    _root_signer, genesis = actor
    return candidate_proposal_to_dict(
        create_candidate_proposal(
            domain_id=genesis.id,
            actor_id=key.actor_id,
            key_id=key.key_id,
            effects=[effect],
            signer=signer,
            idempotency_key=request_id,
        )
    )


def _post_asset(client, actor, **fields):
    payload = {
        "content": fields.pop("content"),
        "name": fields.pop("name"),
        **fields,
    }
    return client.post(
        "/assets",
        json=_candidate_body(
            actor, CandidateEffect("asset.propose", {"asset": payload})
        ),
    )


def _post_contract(client, actor, **fields):
    contract = build_control_plane_contract(
        name=fields.pop("name"),
        inputs=tuple(fields.pop("inputs", ())),
        outputs=tuple(fields.pop("outputs", ())),
        labels=tuple(fields.pop("labels", ())),
        tool_scope=tuple(fields.pop("tool_scope", ())),
        **fields,
    )
    return client.post(
        "/contracts",
        json=_candidate_body(
            actor,
            CandidateEffect(
                "contract.declare", {"contract": contract_to_dict(contract)}
            ),
        ),
    )


def test_create_and_get_asset(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client()

    created = _post_asset(
        client, actor, name="api_doc", content="hello", trust_tier="human"
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["name"] == "api_doc"
    assert body["content"] == "hello"
    assert body["definition_hash"].startswith("def:")

    fetched = client.get("/assets/api_doc")
    assert fetched.status_code == 200, fetched.text
    rows = fetched.json()
    assert rows[0]["id"] == body["id"]


@pytest.mark.parametrize("disclosure_view", ["redacted", "transformed"])
def test_asset_read_and_candidate_responses_redact_non_original_bodies(
    tmp_path, monkeypatch, disclosure_view
):
    from aigineering.core.query_projection import StoreQueryProjection

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("aigineering.server.app.require_collaboration", lambda: None)
    monkeypatch.setattr("aigineering.server.app.sync_runtime", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "aigineering.server.app._persistent_store",
        lambda: SQLiteStore(".aig/store.db"),
    )
    monkeypatch.setattr(
        "aigineering.server.app.query_projection",
        lambda store: StoreQueryProjection(store),
    )
    client, actor = _signed_client()
    marker = f"private-{disclosure_view}-marker"

    created = _post_asset(
        client,
        actor,
        name="sealed_doc",
        content=marker,
        disclosure_view=disclosure_view,
    )
    assert created.status_code == 201, created.text
    created_body = created.json()
    assert created_body["content"] == "[redacted]"
    assert created_body["disclosure_view"] == disclosure_view
    assert marker not in created.text

    candidate = _candidate_body(
        actor,
        CandidateEffect(
            "asset.propose",
            {
                "asset": {
                    "name": "candidate_doc",
                    "content": marker,
                    "disclosure_view": disclosure_view,
                }
            },
        ),
    )
    candidate_response = client.post("/candidates", json=candidate)
    assert candidate_response.status_code == 200, candidate_response.text
    candidate_asset = candidate_response.json()["assets"][0]
    assert candidate_asset["content"] == "[redacted]"
    assert candidate_asset["disclosure_view"] == disclosure_view
    assert marker not in candidate_response.text

    operator_marker = "private-nonpromptable-original-marker"
    original_response = _post_asset(
        client,
        actor,
        name="operator_only",
        content=operator_marker,
        promptable=False,
    )
    assert original_response.status_code == 201, original_response.text
    original_body = original_response.json()
    assert original_body["content"] == operator_marker
    assert original_body["promptable"] is False
    assert original_body["disclosure_view"] == "original"

    store = SQLiteStore(".aig/store.db")
    revision_before_reads = store.get_runtime_revision()
    store.close()
    for path in ("/assets", "/assets/sealed_doc", "/assets/sealed_doc/versions"):
        response = client.get(path)
        assert response.status_code == 200, response.text
        assert marker not in response.text
        rows = {row["id"]: row for row in response.json()}
        assert rows[created_body["id"]]["content"] == "[redacted]"
        assert rows[created_body["id"]]["disclosure_view"] == disclosure_view
        if path == "/assets":
            assert rows[original_body["id"]]["content"] == operator_marker
            assert rows[original_body["id"]]["disclosure_view"] == "original"

    store = SQLiteStore(".aig/store.db")
    try:
        assert store.get_runtime_revision() == revision_before_reads
        stored = store.get_asset(created_body["id"])
        assert stored is not None
        assert stored.content == marker
        assert stored.content_hash == created_body["content_hash"]
        assert stored.disclosure_view == disclosure_view
        original_stored = store.get_asset(original_body["id"])
        assert original_stored is not None
        assert original_stored.content == operator_marker
        assert original_stored.promptable is False
    finally:
        store.close()


def test_http_slice_response_preserves_non_original_disclosure_view(
    tmp_path, monkeypatch
):
    from aigineering.core.query_projection import StoreQueryProjection

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("aigineering.server.app.require_collaboration", lambda: None)
    monkeypatch.setattr("aigineering.server.app.sync_runtime", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "aigineering.server.app._persistent_store",
        lambda: SQLiteStore(".aig/store.db"),
    )
    monkeypatch.setattr(
        "aigineering.server.app.query_projection",
        lambda store: StoreQueryProjection(store),
    )
    client, actor = _signed_client()
    marker = "private-sliced-body-marker"
    source_response = _post_asset(
        client, actor, name="source_doc", content=marker, disclosure_view="redacted"
    )
    assert source_response.status_code == 201, source_response.text
    source_body = source_response.json()
    assert source_body["content"] == "[redacted]"

    store = SQLiteStore(".aig/store.db")
    source = store.get_asset(source_body["id"])
    assert source is not None
    source_before = source
    store.close()
    slice_request = _candidate_body(
        actor,
        *_signed_slice_effects(
            source, slice_name="source_excerpt", range_spec=f"chars:0-{len(marker)}"
        ),
    )
    slice_response = client.post("/assets/source_doc/slice", json=slice_request)
    assert slice_response.status_code == 201, slice_response.text
    slice_body = slice_response.json()
    assert slice_body["content"] == "[redacted]"
    assert slice_body["disclosure_view"] == "redacted"
    assert marker not in slice_response.text

    store = SQLiteStore(".aig/store.db")
    try:
        before_reads_revision = store.get_runtime_revision()
        assert store.get_asset(source_body["id"]) == source_before
        sliced = store.get_asset(slice_body["id"])
        assert sliced is not None
        assert sliced.content == marker
        assert sliced.disclosure_view == "redacted"
    finally:
        store.close()

    listed = client.get("/assets/source_excerpt")
    assert listed.status_code == 200, listed.text
    assert listed.json()[0]["content"] == "[redacted]"
    store = SQLiteStore(".aig/store.db")
    try:
        assert store.get_runtime_revision() == before_reads_revision
        assert store.get_asset(source_body["id"]) == source_before
    finally:
        store.close()


def test_asset_graph_read_endpoints_project_committed_assets(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client()
    created = _post_asset(client, actor, name="graph_doc", content="same")
    assert created.status_code == 201, created.text

    contents = client.get("/graph/contents")
    definitions = client.get("/graph/definitions")
    assertions = client.get("/graph/assertions")

    assert (
        contents.status_code == definitions.status_code == assertions.status_code == 200
    )
    assert (
        len(contents.json()) == len(definitions.json()) == len(assertions.json()) == 1
    )
    assert assertions.json()[0]["content_id"] == contents.json()[0]["id"]
    assert assertions.json()[0]["definition_id"] == definitions.json()[0]["id"]


def test_create_protected_asset_rejected(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client()

    result = _post_asset(client, actor, name="_sys_secret", content="x")
    assert result.status_code == 422
    assert "protected" in result.json()["detail"].lower()


def test_unsigned_resource_write_is_rejected_without_mutation(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, _ = _signed_client()

    result = client.post("/assets", json={"name": "unsigned", "content": "x"})

    assert result.status_code == 422
    store = SQLiteStore(".aig/store.db")
    assert store.get_all_assets() == []
    store.close()


def test_resource_endpoint_rejects_wrong_effect_before_commit(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client()
    asset_candidate = _candidate_body(
        actor,
        CandidateEffect(
            "asset.propose", {"asset": {"name": "wrong-route", "content": "x"}}
        ),
    )

    result = client.post("/contracts", json=asset_candidate)

    assert result.status_code == 422
    store = SQLiteStore(".aig/store.db")
    assert store.get_assets_by_name("wrong-route") == []
    assert store.scan_runtime_records(record_type="candidate.received") == []
    store.close()


def test_generic_candidate_endpoint_returns_decision_evidence(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client()
    body = _candidate_body(
        actor,
        CandidateEffect(
            "asset.propose", {"asset": {"name": "generic", "content": "value"}}
        ),
    )

    result = client.post("/candidates", json=body)

    assert result.status_code == 200, result.text
    decision = result.json()
    assert decision["accepted"] is True
    assert decision["candidate_id"] == body["id"]
    assert decision["assets"][0]["name"] == "generic"
    assert "candidate.received" in decision["record_types"]


def test_candidate_endpoint_rejects_non_nfc_keys_before_store_write(
    tmp_path, monkeypatch
):
    from aigineering.server.app import _request_store

    store = SQLiteStore(str(tmp_path / "candidate-boundary.db"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("aigineering.server.app.sync_runtime", lambda *a, **k: None)
    previous_override = app.dependency_overrides.get(_request_store)
    app.dependency_overrides[_request_store] = lambda: store
    try:
        client, actor = _signed_client()
        body = _candidate_body(
            actor,
            CandidateEffect("asset.propose", {"asset": {"name": "boundary-control"}}),
        )
        body["effects"][0]["payload"] = {"asset": {"café": "value"}}
        before = store.get_runtime_revision()

        response = client.post("/candidates", json=body)

        assert response.status_code == 422
        assert "NFC" in response.json()["detail"]
        assert store.get_runtime_revision() == before
    finally:
        if previous_override is None:
            app.dependency_overrides.pop(_request_store, None)
        else:
            app.dependency_overrides[_request_store] = previous_override
        store.close()


def test_create_and_get_contract(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client()

    created = _post_contract(
        client,
        actor,
        name="api_task",
        inputs=["api_doc"],
        outputs=["out"],
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["name"] == "api_task"
    assert body["outputs"] == ["out"]

    fetched = client.get(f"/contracts/{body['id']}")
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["id"] == body["id"]


def test_contract_response_preserves_authority_and_acceptance_fields(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client()
    policy = {
        "mode": "independent",
        "policy_version": "review-v1",
        "verifier_capabilities": ["review"],
        "output_shapes": {"out": {"type": "string"}},
    }

    created = _post_contract(
        client,
        actor,
        name="bounded_api_task",
        outputs=["out"],
        context_asset_ids=(),
        worker_capabilities=("execute",),
        worker_pools=("primary",),
        delegation_capabilities=("child",),
        delegation_pools=("secondary",),
        acceptance_policy=policy,
    )

    assert created.status_code == 201, created.text
    body = created.json()
    assert body["worker_capabilities"] == ["execute"]
    assert body["worker_pools"] == ["primary"]
    assert body["delegation_capabilities"] == ["child"]
    assert body["delegation_pools"] == ["secondary"]
    assert body["acceptance_policy"] == policy
    assert "minting_authority" in body
    assert "sensitive_input_policy" in body


def test_list_assets_and_contracts(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client()

    asset = _post_asset(
        client, actor, name="api_doc", content="hello", trust_tier="human"
    )
    assert asset.status_code == 201, asset.text
    contract = _post_contract(
        client,
        actor,
        name="api_task",
        inputs=["api_doc"],
        outputs=["out"],
    )
    assert contract.status_code == 201, contract.text

    assets = client.get("/assets")
    assert assets.status_code == 200, assets.text
    assert [row["name"] for row in assets.json()] == ["api_doc"]

    contracts = client.get("/contracts")
    assert contracts.status_code == 200, contracts.text
    assert [row["name"] for row in contracts.json()] == ["api_task"]


def test_server_side_worker_impersonation_endpoint_is_removed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client()

    created = _post_contract(client, actor, name="api_task", outputs=["out"], budget=1)
    assert created.status_code == 201, created.text
    contract_id = created.json()["id"]

    run = client.post(
        f"/contracts/{contract_id}/run",
        json={"worker": "mock", "output_content": "done"},
    )
    assert run.status_code == 410, run.text
    assert "/worker/claims" in run.json()["detail"]
    store = SQLiteStore(".aig/store.db")
    assert store.get_assets_by_name("out") == []
    assert store.get_claim(contract_id) is None


def test_removed_run_endpoint_does_not_vary_by_worker_kind(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client()

    created = _post_contract(client, actor, name="api_task", outputs=["out"], budget=1)
    assert created.status_code == 201, created.text

    run = client.post(
        f"/contracts/{created.json()['id']}/run",
        json={"worker": "llm"},
    )
    assert run.status_code == 410
    assert "signed /worker/submissions" in run.json()["detail"]


def test_worker_protocol_cross_replica_claim_renew_submit(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    replica_a, actor = _signed_client()
    replica_b = TestClient(app)
    replica_c = TestClient(app)
    created = _post_contract(
        replica_a, actor, name="replicated", outputs=["out"], budget=1
    )
    contract_id = created.json()["id"]
    worker_key = _register_worker(replica_a, actor, "remote-worker")

    claimed = replica_a.post(
        "/worker/claims",
        json=_worker_command(
            actor,
            worker_key,
            worker_claim_effect(
                "remote-worker", contract_id=contract_id, lease_seconds=30
            ),
            "claim:remote-worker:1",
        ),
    )
    assert claimed.status_code == 200, claimed.text
    package = claimed.json()
    renewed = replica_b.post(
        f"/worker/claims/{package['claim_id']}/renew",
        json=_worker_command(
            actor,
            worker_key,
            worker_claim_renewal_effect(
                "remote-worker",
                package["claim_id"],
                package["claim_epoch"],
                lease_seconds=30,
            ),
            "renew:remote-worker:1",
        ),
    )
    assert renewed.status_code == 200, renewed.text
    replayed_renewal = replica_c.post(
        f"/worker/claims/{package['claim_id']}/renew",
        json=_worker_command(
            actor,
            worker_key,
            worker_claim_renewal_effect(
                "remote-worker",
                package["claim_id"],
                package["claim_epoch"],
                lease_seconds=30,
            ),
            "renew:remote-worker:1",
        ),
    )
    assert replayed_renewal.status_code == 409

    submission = _worker_submission(
        actor, worker_key, package, "out: accepted across replicas"
    )
    submitted = replica_c.post("/worker/submissions", json=submission)
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["complete"] is True
    output = replica_a.get("/assets/out")
    assert output.json()[0]["content"] == "accepted across replicas"
    duplicate = replica_b.post("/worker/submissions", json=submission)
    assert duplicate.status_code == 200
    assert duplicate.json()["duplicate"] is True
    changed = replica_a.post(
        "/worker/submissions",
        json=_worker_submission(actor, worker_key, package, "out: changed replay"),
    )
    assert changed.status_code == 422

    records = SQLiteStore(".aig/store.db").scan_runtime_records()
    record_types = [record.record_type for _, record in records]
    assert record_types.count("claim.granted") == 1
    assert record_types.count("worker.claim.requested") == 1
    assert "claim.renewed" in record_types
    assert record_types.count("worker.claim.renew.requested") == 1
    assert record_types.count("claim.submitted") == 1


@pytest.mark.parametrize("first_scan", ["cli", "http"])
def test_expired_lease_does_not_block_signed_pull_without_publishers(
    tmp_path, monkeypatch, first_scan
):
    import time

    from click.testing import CliRunner

    from aigineering.cli.main import cli

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AIGINEERING_COLLABORATION", "local")
    client, actor = _signed_client()
    worker = _register_worker(client, actor, "external")
    expired, other = [
        _post_contract(client, actor, name=name, outputs=[name], budget=3).json()["id"]
        for name in ("abandoned", "other")
    ]

    def command(target, request_id, lease=60):
        return _worker_command(
            actor,
            worker,
            worker_claim_effect("external", contract_id=target, lease_seconds=lease),
            request_id,
        )

    package = client.post(
        "/worker/claims", json=command(expired, "first", lease=1)
    ).json()
    late = _worker_submission(actor, worker, package, "abandoned: late")
    time.sleep(1.05)
    for entry in (first_scan, "http" if first_scan == "cli" else "cli"):
        request = command(expired, "rescan-" + entry)
        if entry == "cli":
            result = CliRunner().invoke(
                cli, ["worker", "next", "--candidate", json.dumps(request), "--json"]
            )
            assert result.exit_code == 0, result.exception
            assert json.loads(result.stdout) is None
        else:
            assert client.post("/worker/claims", json=request).status_code == 409

    assert client.post("/worker/submissions", json=late).status_code == 422
    taken = client.post("/worker/claims", json=command(other, "next"))
    assert taken.status_code == 200 and taken.json()["contract_id"] == other
    with SQLiteStore(".aig/store.db", read_only=True) as store:
        assert store.get_claim(expired)["status"] == "expired"
        assert len(store.read_task_facts(expired, ("claim.expired",))) == 1
        assert len(store.read_task_facts(expired, ("claim.granted",))) == 1
        assert {c.id for c in store.get_all_contracts()} == {expired, other}
        assert not store.get_all_assets()


def test_worker_coordination_pending_identifies_durable_command(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client()
    created = _post_contract(client, actor, name="pending_claim", outputs=["out"])
    assert created.status_code == 201, created.text
    contract_id = created.json()["id"]
    worker_key = _register_worker(client, actor, "pending-worker")

    class InterruptedRelay:
        def sync(self):
            raise QueryProjectionUnavailable("worker relay interrupted")

    monkeypatch.setattr(
        "aigineering.runtime_services.collaboration_service",
        lambda _store: InterruptedRelay(),
    )
    packages = []

    def capture_claimed_package(*args, **kwargs):
        claimed = claim_next_application_package(*args, **kwargs)
        packages.append(json.loads(claimed.package.to_json()))
        return claimed

    monkeypatch.setattr(
        "aigineering.server.app.claim_next_application_package", capture_claimed_package
    )

    def assert_pending(response, command, record_type):
        assert response.status_code == 503, response.text
        payload = response.json()
        assert command["signature"] not in response.text
        assert "package" not in payload
        with SQLiteStore.snapshot_from_path(".aig/store.db") as store:
            claim = store.get_claim(contract_id)
            receipt = store.get_runtime_record(payload["receipt_id"])
            request = store.get_runtime_record(payload["operation_record_id"])
            assert payload == {
                "ok": False,
                "error": "redis_sync_pending",
                "facts_retained": True,
                "candidate_accepted": True,
                "candidate_id": command["id"],
                "receipt_id": receipt.id,
                "operation_record_id": request.id,
                "claim_id": claim["claim_id"],
                "contract_ids": [contract_id],
                "revision": store.get_runtime_revision(),
            }
            assert receipt.record_type == "candidate.received"
            assert receipt.payload["candidate_id"] == command["id"]
            assert request.record_type == record_type
            assert request.causal_parents == (receipt.id,)
        return claim

    signed_claim = _worker_command(
        actor,
        worker_key,
        worker_claim_effect("pending-worker", contract_id=contract_id),
        "claim:pending-worker:1",
    )
    claim = assert_pending(
        client.post("/worker/claims", json=signed_claim),
        signed_claim,
        "worker.claim.requested",
    )
    renewal = _worker_command(
        actor,
        worker_key,
        worker_claim_renewal_effect(
            "pending-worker", claim["claim_id"], claim["epoch"]
        ),
        "renew:pending-worker:1",
    )
    assert_pending(
        client.post(f"/worker/claims/{claim['claim_id']}/renew", json=renewal),
        renewal,
        "worker.claim.renew.requested",
    )

    submission = _worker_submission(
        actor,
        worker_key,
        packages[0],
        "out: durable worker output",
    )
    submitted = client.post("/worker/submissions", json=submission)
    assert submitted.status_code == 503, submitted.text
    pending = submitted.json()
    assert "durable worker output" not in submitted.text
    assert pending["candidate_accepted"] and pending["facts_retained"]
    assert pending["candidate_id"] == submission["id"]
    assert pending["claim_id"] == claim["claim_id"]
    assert pending["contract_ids"] == [contract_id]
    with SQLiteStore.snapshot_from_path(".aig/store.db") as store:
        history = {
            record.record_type: record
            for record in store.read_candidate_publication(submission["id"])
        }
        assert pending["receipt_id"] == history["candidate.received"].id
        assert pending["head_id"] == history["candidate.committed"].id
        assert pending["asset_ids"] == [store.get_assets_by_name("out")[0].id]
        assert pending["revision"] == store.get_runtime_revision()


def test_worker_submission_authentication_rejection_preserves_claim(
    tmp_path, monkeypatch
):
    """The HTTP adapter exposes auth failure without accepting its claim header."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("aigineering.server.app.require_collaboration", lambda: None)
    monkeypatch.setattr(
        "aigineering.server.app.sync_runtime", lambda *args, **kwargs: None
    )
    client, actor = _signed_client()
    created = _post_contract(client, actor, name="auth_reject", outputs=["out"])
    contract_id = created.json()["id"]
    worker_key = _register_worker(client, actor, "auth-reject-worker")
    claimed = client.post(
        "/worker/claims",
        json=_worker_command(
            actor,
            worker_key,
            worker_claim_effect(
                "auth-reject-worker", contract_id=contract_id, lease_seconds=60
            ),
            "claim:auth-reject-worker:1",
        ),
    )
    assert claimed.status_code == 200, claimed.text
    package = claimed.json()
    proposal = _worker_submission(
        actor, worker_key, package, "out: output must not be committed"
    )
    proposal["signature"] = "invalid-test-signature"

    response = client.post("/worker/submissions", json=proposal)

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "rejected"
    persisted = SQLiteStore(".aig/store.db")
    try:
        assert persisted.get_claim(contract_id)["status"] == "active"
        assert persisted.scan_runtime_records(
            record_type="candidate.authentication_rejected"
        )
        assert not persisted.scan_runtime_records(record_type="attempt.closed")
        assert not any(
            record.payload.get("contract_id") == contract_id
            for _, record in persisted.scan_runtime_records(
                record_type="lifecycle.terminal"
            )
        )
        assert not persisted.get_assets_by_name("out")
    finally:
        persisted.close()


def test_unregistered_worker_cannot_lock_a_server_task(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client()
    created = _post_contract(
        client, actor, name="protected_claim", outputs=["out"], budget=1
    )

    claimed = client.post(
        "/worker/claims",
        json=_candidate_body(
            actor,
            worker_claim_effect("unknown-worker", contract_id=created.json()["id"]),
        ),
    )

    assert claimed.status_code == 422
    store = SQLiteStore(".aig/store.db")
    assert store.get_claim(created.json()["id"]) is None


def test_unsigned_or_tampered_worker_claim_command_is_rejected(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client()
    created = _post_contract(client, actor, name="signed_claim", outputs=["out"])
    worker_key = _register_worker(client, actor, "signed-worker")

    unsigned = client.post(
        "/worker/claims",
        json={"worker_id": "signed-worker", "contract_id": created.json()["id"]},
    )
    assert unsigned.status_code == 422

    tampered = _worker_command(
        actor,
        worker_key,
        worker_claim_effect("signed-worker", contract_id=created.json()["id"]),
        "claim:signed-worker:1",
    )
    tampered["effects"][0]["payload"]["worker_id"] = "other-worker"
    rejected = client.post("/worker/claims", json=tampered)
    assert rejected.status_code == 422
    assert SQLiteStore(".aig/store.db").get_claim(created.json()["id"]) is None


def test_worker_protocol_method_submission_uses_same_fenced_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client()
    created = _post_contract(
        client, actor, name="remote_plan", outputs=["report"], budget=3
    )
    contract_id = created.json()["id"]
    worker_key = _register_worker(client, actor, "remote-planner")
    claimed = client.post(
        "/worker/claims",
        json=_worker_command(
            actor,
            worker_key,
            worker_claim_effect("remote-planner", contract_id=contract_id),
            "claim:remote-planner:1",
        ),
    )
    package = claimed.json()

    submission = _worker_submission(
        actor,
        worker_key,
        package,
        '/plan {"reason": "decompose remotely"}',
    )
    submitted = client.post("/worker/submissions", json=submission)

    assert submitted.status_code == 200, submitted.text
    body = submitted.json()
    assert body["status"] == "task_delegated"
    persisted = SQLiteStore(".aig/store.db")
    children = [
        persisted.get_contract(child_id) for child_id in body["child_contract_ids"]
    ]
    assert len(children) == 3
    assert all(child is not None for child in children)
    assert {
        label
        for child in children
        for label in child.labels
        if label.startswith("plugin:")
    } == {
        "plugin:plan.draft",
        "plugin:plan.dependencies",
        "plugin:plan.compile",
    }
    duplicate = client.post("/worker/submissions", json=submission)
    assert duplicate.status_code == 200
    assert duplicate.json()["duplicate"] is True
    changed = client.post(
        "/worker/submissions",
        json=_worker_submission(
            actor, worker_key, package, '/plan {"reason": "changed"}'
        ),
    )
    assert changed.status_code == 422


def test_asset_slice_versions_and_replacement_claims(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client()

    created = _post_asset(
        client,
        actor,
        name="doc",
        content="line one\nline two\nline three\n",
        trust_tier="human",
    )
    assert created.status_code == 201, created.text
    source = created.json()

    unsigned = client.post(
        "/assets/doc/slice",
        json={"slice_name": "doc_excerpt", "range": "lines:2-3"},
    )
    assert unsigned.status_code == 422

    mismatched = _candidate_body(
        actor,
        CandidateEffect(
            "asset.propose",
            {"asset": {"name": "doc_excerpt", "content": "forged"}},
        ),
    )
    mismatched["range"] = "lines:2-3"
    mismatch_response = client.post("/assets/doc/slice", json=mismatched)
    assert mismatch_response.status_code == 422

    store = SQLiteStore(".aig/store.db")
    source_asset = store.get_asset(source["id"])
    assert source_asset is not None
    slice_effects = _signed_slice_effects(
        source_asset,
        slice_name="doc_excerpt",
        range_spec="lines:2-3",
    )
    baseline_revision = store.get_runtime_revision()
    store.close()

    slice_candidate = _candidate_body(actor, *slice_effects)
    mismatched_range = client.post(
        "/assets/doc/slice", json={**slice_candidate, "range": "lines:1-1"}
    )
    assert mismatched_range.status_code == 422
    mismatched_claim = deep_thaw(slice_effects[1].payload)
    mismatched_claim["claim"]["source_asset_id"] = "missing-exact-source"
    missing_source = client.post(
        "/assets/doc/slice",
        json=_candidate_body(
            actor, slice_effects[0], CandidateEffect("asset.relate", mismatched_claim)
        ),
    )
    assert missing_source.status_code == 404
    mismatched_claim["claim"]["source_asset_id"] = source_asset.id
    mismatched_claim["claim"]["definition_hash"] = "different-definition"
    forged_relation = client.post(
        "/assets/doc/slice",
        json=_candidate_body(
            actor, slice_effects[0], CandidateEffect("asset.relate", mismatched_claim)
        ),
    )
    assert forged_relation.status_code == 422
    legacy_slice, _ = _signed_slice_effects(
        source_asset, slice_name="historical_excerpt", range_spec="lines:1-1"
    )
    legacy_candidate = _candidate_body(actor, legacy_slice)
    legacy_request = {**legacy_candidate, "range": "lines:1-1"}
    fresh_legacy = client.post("/assets/doc/slice", json=legacy_request)
    assert fresh_legacy.status_code == 422
    store = SQLiteStore(".aig/store.db")
    try:
        assert store.get_runtime_revision() == baseline_revision
        assert not store.get_assets_by_name("doc_excerpt")
        assert not store.get_claims_for_asset(source_asset.id)
        historical = CandidateCommitter(store, store).commit(
            candidate_proposal_from_dict(legacy_candidate)
        )
        assert historical.accepted
    finally:
        store.close()

    sliced = client.post("/assets/doc/slice", json=slice_candidate)
    assert sliced.status_code == 201, sliced.text
    replacement = sliced.json()
    assert replacement["name"] == "doc_excerpt"
    assert replacement["content"] == "line two\nline three\n"

    versions = client.get("/assets/doc/versions")
    assert versions.status_code == 200, versions.text
    assert [row["id"] for row in versions.json()] == [source["id"]]

    proposed_claim = create_replacement_claim(
        source["id"],
        replacement["id"],
        definition_hash=source["definition_hash"],
        claim_type="summary",
    )
    claim = client.post(
        "/replacement-claims",
        json=_candidate_body(actor, replacement_claim_effect(proposed_claim)),
    )
    assert claim.status_code == 201, claim.text
    claim_body = claim.json()
    assert claim_body["definition_hash"] == source["definition_hash"]
    assert claim_body["claim_type"] == "summary"
    assert claim_body["signed_by"] == "test:client"

    by_source = client.get(
        "/replacement-claims",
        params={"source_asset_id": source["id"]},
    )
    assert by_source.status_code == 200, by_source.text
    related = {row["claim_type"]: row for row in by_source.json()}
    assert related["summary"]["id"] == claim_body["id"]
    assert related["slice"]["replacement_asset_id"] == replacement["id"]
    assert related["slice"]["range_spec"] == "lines:2-3"

    by_definition = client.get(
        "/replacement-claims",
        params={"definition_hash": source["definition_hash"]},
    )
    assert by_definition.status_code == 200, by_definition.text
    assert [row["id"] for row in by_definition.json()] == [claim_body["id"]]

    updated_source = _post_asset(
        client, actor, name="doc", content="new same-name source"
    )
    assert updated_source.status_code == 201, updated_source.text
    assert updated_source.json()["id"] != source["id"]

    def unexpected_maker(*_args, **_kwargs):
        pytest.fail("exact HTTP slice replay invoked the fresh slice maker")

    monkeypatch.setattr(
        "aigineering.server.app.slice_publication_effects", unexpected_maker
    )
    store = SQLiteStore(".aig/store.db")
    try:
        history = store.read_candidate_publication(slice_candidate["id"])
        records = {record.record_type: record for record in history}
        head = records["candidate.committed"]
        assert set(head.causal_parents) >= {
            records["candidate.received"].id,
            records["asset.committed"].id,
            records["replacement.claimed"].id,
        }
        assert records["asset.committed"].payload["asset"]["id"] == replacement["id"]
        assert (
            records["replacement.claimed"].payload["claim"]["id"]
            == related["slice"]["id"]
        )
        revision = store.get_runtime_revision()
        before_claims = store.get_claims_for_asset(source_asset.id)
        replay = client.post("/assets/doc/slice", json=slice_candidate)
        assert replay.status_code == 201, replay.text
        assert replay.json() == replacement
        historical_replay = client.post("/assets/doc/slice", json=legacy_request)
        assert historical_replay.status_code == 201, historical_replay.text
        assert historical_replay.json()["id"] == historical.assets[0].id
        assert historical_replay.json()["content"] == "line one\n"
        assert store.get_runtime_revision() == revision
        assert store.read_candidate_publication(slice_candidate["id"]) == history
        assert store.get_claims_for_asset(source_asset.id) == before_claims
    finally:
        store.close()


def test_http_slice_validates_an_exact_graph_source(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client()
    signer, genesis = actor
    actor_key = genesis.root_keys[0]
    with SQLiteStore(".aig/store.db") as store:
        runtime = candidate_runtime(
            store, genesis=genesis, actor_key=actor_key, signer=signer
        )
        _, _, _, effects = _graph_output_effects(
            runtime,
            (signer, actor_key),
            name="graph_source",
            content_text="keep this\nleave this\n",
            source_uri="fixture:graph-source",
        )
        published = runtime.publisher.publish(effects, idempotency_key="graph-source")
        assert published.accepted
        (source,) = published.assets

    def unexpected_scan(_store):
        pytest.fail("slice verification read unrelated graph values")

    monkeypatch.setattr(SQLiteStore, "get_asset_definitions", unexpected_scan)
    monkeypatch.setattr(SQLiteStore, "get_content_objects", unexpected_scan)
    candidate = _candidate_body(
        actor,
        *_signed_slice_effects(
            source, slice_name="graph_excerpt", range_spec="lines:1-1"
        ),
    )
    response = client.post("/assets/graph_source/slice", json=candidate)
    assert response.status_code == 201, response.text
    assert response.json()["content"] == "keep this\n"
    with SQLiteStore.snapshot_from_path(".aig/store.db") as store:
        (claim,) = store.get_claims_for_asset(source.id)
        assert claim.replacement_asset_id == response.json()["id"]


def test_replacement_claim_rejects_invalid_claim_type(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client()

    first = _post_asset(client, actor, name="first", content="a", trust_tier="human")
    second = _post_asset(client, actor, name="second", content="b", trust_tier="human")
    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text

    claim = client.post(
        "/replacement-claims",
        json=_candidate_body(
            actor,
            CandidateEffect(
                "asset.relate",
                {
                    "claim": {
                        "source_asset_id": first.json()["id"],
                        "replacement_asset_id": second.json()["id"],
                        "definition_hash": first.json()["definition_hash"],
                        "claim_type": "teleport",
                        "lineage_id": "",
                    }
                },
            ),
        ),
    )
    assert claim.status_code == 422
    assert "Invalid claim_type" in claim.json()["detail"]


@pytest.mark.parametrize("failure", [sqlite3.OperationalError, sqlite3.IntegrityError])
def test_worker_submission_storage_failure_returns_unavailable(
    tmp_path, monkeypatch, failure
):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client()
    cid = _post_contract(client, actor, name="storage", outputs=["out"]).json()["id"]
    key = _register_worker(client, actor, "storage-worker")
    command = _worker_command(
        actor,
        key,
        worker_claim_effect("storage-worker", contract_id=cid),
        "claim:storage",
    )
    package = client.post("/worker/claims", json=command).json()
    submission = _worker_submission(actor, key, package, "out: result")

    def unavailable(*args, **kwargs):
        raise failure("private storage diagnostic")

    monkeypatch.setattr(CandidateCommitter, "commit", unavailable)
    response = client.post("/worker/submissions", json=submission)
    assert response.status_code == 503
    assert "private storage diagnostic" not in response.text
    with SQLiteStore.snapshot_from_path(".aig/store.db") as store:
        assert store.get_claim(cid)["status"] == "active"
        assert not store.get_all_assets()
        assert not store.scan_runtime_records(record_type="candidate.rejected")
        assert not store.scan_runtime_records(
            record_type="candidate.authentication_rejected"
        )
