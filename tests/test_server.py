"""Tests for the FastAPI server surface delegating strictly to aigineering.app."""

from __future__ import annotations

import base64
import json
import sqlite3
import time

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient

from conftest import candidate_runtime
from test_shared_definition_output import _graph_output_effects

from aigineering import __version__
from aigineering.adapters.redis_query import QueryProjectionUnavailable
from aigineering.agent.harness import HarnessCandidateAdapter, candidate_json
from aigineering.core.asset_versions import (
    create_replacement_claim,
    create_slice_asset,
)
from aigineering.core.commitment import CandidateCommitter
from aigineering.core.control_plane import build_control_plane_contract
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
from aigineering.protocol.effect_builders import (
    actor_authorization_effect,
    asset_proposal_effect,
    replacement_claim_effect,
    worker_claim_effect,
    worker_claim_renewal_effect,
    worker_registration_effect,
)
from aigineering.protocol.immutability import deep_thaw
from aigineering.protocol.wire import contract_to_dict
from aigineering.runtime import claim_next_package
from aigineering.server.app import app

OPERATOR_TOKEN = "test-operator-readonly-token"
OP_HEADERS = {"Authorization": f"Bearer {OPERATOR_TOKEN}"}


def _signed_client(monkeypatch):
    monkeypatch.setenv("AIGINEERING_OPERATOR_TOKEN", OPERATOR_TOKEN)
    monkeypatch.setenv("AIGINEERING_COLLABORATION", "local")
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


def _candidate_body(actor, *effects: CandidateEffect, idempotency_key: str = ""):
    signer, genesis = actor
    return candidate_proposal_to_dict(
        create_candidate_proposal(
            domain_id=genesis.id,
            actor_id="test:client",
            key_id="root",
            effects=effects,
            signer=signer,
            idempotency_key=idempotency_key,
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
    assert response.json()["outcome"] == "committed"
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


def _worker_read_headers(
    actor,
    worker_key,
    *,
    method: str = "GET",
    path: str,
    query: str = "",
    contract_id: str,
    claim_id: str,
    epoch: int,
    timestamp: int | None = None,
) -> dict[str, str]:
    signer, key = worker_key
    _root_signer, genesis = actor
    payload = {
        "domain_id": genesis.id,
        "worker_id": key.actor_id,
        "actor_id": key.actor_id,
        "key_id": key.key_id,
        "contract_id": contract_id,
        "claim_id": claim_id,
        "epoch": epoch,
        "method": method.upper(),
        "path": path,
        "query": query,
        "timestamp": int(time.time()) if timestamp is None else timestamp,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = signer.sign(raw)
    return {"Authorization": f"AigWorker {b64}.{sig}"}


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


def test_server_reports_package_version():
    assert app.version == __version__


def test_http_reader_closes_connection(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, _actor = _signed_client(monkeypatch)
    stores = []

    def track_store(db_path=".aig/store.db", *, read_only=False):
        assert read_only
        stores.append(SQLiteStore(db_path, read_only=True))
        return stores[-1]

    monkeypatch.setattr("aigineering.server.adapter.open_store", track_store)
    monkeypatch.setattr(
        "aigineering.server.app.query_store",
        lambda db_path=".aig/store.db": _closing_cm(
            track_store(db_path, read_only=True)
        ),
    )
    response = client.get("/contracts", headers=OP_HEADERS)
    assert response.status_code == 200, response.text
    assert len(stores) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        stores[0].get_runtime_revision()


def _closing_cm(store):
    from contextlib import contextmanager

    @contextmanager
    def _cm():
        with store:
            yield store

    return _cm()


def test_create_and_get_asset(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client(monkeypatch)

    created = _post_asset(
        client, actor, name="api_doc", content="hello", trust_tier="human"
    )
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["ok"] is True
    assert body["outcome"] == "committed"
    assert len(body["identifiers"]["asset_ids"]) == 1
    asset_id = body["identifiers"]["asset_ids"][0]

    fetched = client.get("/assets/api_doc", headers=OP_HEADERS)
    assert fetched.status_code == 200, fetched.text
    rows = fetched.json()["data"]["assets"]
    assert rows[0]["id"] == asset_id
    assert rows[0]["content"] == "hello"
    assert rows[0]["definition_hash"].startswith("def:")


@pytest.mark.parametrize("disclosure_view", ["redacted", "transformed"])
def test_asset_read_and_candidate_responses_redact_non_original_bodies(
    tmp_path, monkeypatch, disclosure_view
):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client(monkeypatch)
    marker = f"private-{disclosure_view}-marker"

    created = _post_asset(
        client,
        actor,
        name="sealed_doc",
        content=marker,
        disclosure_view=disclosure_view,
    )
    assert created.status_code == 200, created.text
    assert marker not in created.text
    created_id = created.json()["identifiers"]["asset_ids"][0]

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
    assert marker not in candidate_response.text

    operator_marker = "private-nonpromptable-original-marker"
    original_response = _post_asset(
        client,
        actor,
        name="operator_only",
        content=operator_marker,
        promptable=False,
    )
    assert original_response.status_code == 200, original_response.text
    original_id = original_response.json()["identifiers"]["asset_ids"][0]

    with SQLiteStore(".aig/store.db") as store:
        revision_before_reads = store.get_runtime_revision()

    for path in ("/assets", "/assets/sealed_doc", "/assets/sealed_doc/versions"):
        response = client.get(path, headers=OP_HEADERS)
        assert response.status_code == 200, response.text
        assert marker not in response.text
        data = response.json()["data"]
        items = data["assets"] if path == "/assets/sealed_doc" else data["entries"]
        rows = {row["id"]: row for row in items}
        assert rows[created_id]["content"] == "[redacted]"
        assert rows[created_id]["disclosure_view"] == disclosure_view
        if path == "/assets":
            assert rows[original_id]["content"] == operator_marker
            assert rows[original_id]["disclosure_view"] == "original"

    with SQLiteStore(".aig/store.db") as store:
        assert store.get_runtime_revision() == revision_before_reads
        stored = store.get_asset(created_id)
        assert stored is not None
        assert stored.content == marker
        assert stored.disclosure_view == disclosure_view
        original_stored = store.get_asset(original_id)
        assert original_stored is not None
        assert original_stored.content == operator_marker
        assert original_stored.promptable is False


def test_http_slice_response_preserves_non_original_disclosure_view(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client(monkeypatch)
    marker = "private-sliced-body-marker"
    source_response = _post_asset(
        client, actor, name="source_doc", content=marker, disclosure_view="redacted"
    )
    assert source_response.status_code == 200, source_response.text
    assert marker not in source_response.text
    source_id = source_response.json()["identifiers"]["asset_ids"][0]

    with SQLiteStore(".aig/store.db") as store:
        source = store.get_asset(source_id)
        assert source is not None
        source_before = source

    slice_request = _candidate_body(
        actor,
        *_signed_slice_effects(
            source, slice_name="source_excerpt", range_spec=f"chars:0-{len(marker)}"
        ),
    )
    slice_response = client.post("/assets/source_doc/slice", json=slice_request)
    assert slice_response.status_code == 200, slice_response.text
    assert marker not in slice_response.text
    slice_id = slice_response.json()["identifiers"]["asset_ids"][0]

    with SQLiteStore(".aig/store.db") as store:
        before_reads_revision = store.get_runtime_revision()
        assert store.get_asset(source_id) == source_before
        sliced = store.get_asset(slice_id)
        assert sliced is not None
        assert sliced.content == marker
        assert sliced.disclosure_view == "redacted"

    listed = client.get("/assets/source_excerpt", headers=OP_HEADERS)
    assert listed.status_code == 200, listed.text
    assert listed.json()["data"]["assets"][0]["content"] == "[redacted]"
    with SQLiteStore(".aig/store.db") as store:
        assert store.get_runtime_revision() == before_reads_revision
        assert store.get_asset(source_id) == source_before


def test_graph_routes_are_deleted_and_return_404(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, _actor = _signed_client(monkeypatch)
    for path in ("/graph/contents", "/graph/definitions", "/graph/assertions"):
        assert client.get(path).status_code == 404
        assert client.get(path, headers=OP_HEADERS).status_code == 404


def test_create_protected_asset_rejected(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client(monkeypatch)

    result = _post_asset(client, actor, name="_sys_secret", content="x")
    assert result.status_code == 422
    assert result.json()["outcome"] == "business_failure"


def test_unsigned_resource_write_is_rejected_without_mutation(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, _ = _signed_client(monkeypatch)

    result = client.post("/assets", json={"name": "unsigned", "content": "x"})

    assert result.status_code == 401
    assert result.json()["outcome"] == "auth_rejected"
    with SQLiteStore(".aig/store.db") as store:
        assert store.get_all_assets() == []


def test_resource_endpoint_rejects_wrong_effect_before_commit(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client(monkeypatch)
    asset_candidate = _candidate_body(
        actor,
        CandidateEffect(
            "asset.propose", {"asset": {"name": "wrong-route", "content": "x"}}
        ),
    )

    result = client.post("/contracts", json=asset_candidate)

    assert result.status_code == 422
    assert result.json()["outcome"] == "business_failure"
    with SQLiteStore(".aig/store.db") as store:
        assert store.get_assets_by_name("wrong-route") == []
        assert store.scan_runtime_records(record_type="candidate.received") == []


def test_generic_candidate_endpoint_returns_decision_evidence(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client(monkeypatch)
    body = _candidate_body(
        actor,
        CandidateEffect(
            "asset.propose", {"asset": {"name": "generic", "content": "value"}}
        ),
    )

    result = client.post("/candidates", json=body)

    assert result.status_code == 200, result.text
    decision = result.json()
    assert decision["ok"] is True
    assert decision["outcome"] == "committed"
    assert decision["identifiers"]["candidate_id"] == body["id"]
    assert "receipt_id" in decision["identifiers"]
    assert "head_id" in decision["identifiers"]
    assert len(decision["identifiers"]["asset_ids"]) == 1


def test_candidate_endpoint_rejects_non_nfc_keys_before_store_write(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client(monkeypatch)
    with SQLiteStore(".aig/store.db") as store:
        before = store.get_runtime_revision()
    body = _candidate_body(
        actor,
        CandidateEffect("asset.propose", {"asset": {"name": "boundary-control"}}),
    )
    body["effects"][0]["payload"] = {"asset": {"café": "value"}}

    response = client.post("/candidates", json=body)

    assert response.status_code == 422
    assert "NFC" in response.json()["reason"]
    with SQLiteStore(".aig/store.db") as store:
        assert store.get_runtime_revision() == before


def test_create_and_get_contract(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client(monkeypatch)

    created = _post_contract(
        client,
        actor,
        name="api_task",
        inputs=["api_doc"],
        outputs=["out"],
    )
    assert created.status_code == 200, created.text
    contract_id = created.json()["identifiers"]["contract_ids"][0]

    fetched = client.get(f"/contracts/{contract_id}", headers=OP_HEADERS)
    assert fetched.status_code == 200, fetched.text
    contract = fetched.json()["data"]["contract"]
    assert contract["id"] == contract_id
    assert contract["name"] == "api_task"
    assert contract["outputs"] == ["out"]


def test_contract_response_preserves_authority_and_acceptance_fields(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client(monkeypatch)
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
    assert created.status_code == 200, created.text
    contract_id = created.json()["identifiers"]["contract_ids"][0]

    fetched = client.get(f"/contracts/{contract_id}", headers=OP_HEADERS)
    assert fetched.status_code == 200, fetched.text
    body = fetched.json()["data"]["contract"]
    assert body["worker_capabilities"] == ["execute"]
    assert body["worker_pools"] == ["primary"]
    assert body["delegation_capabilities"] == ["child"]
    assert body["delegation_pools"] == ["secondary"]
    assert body["acceptance_policy"] == policy
    assert "minting_authority" in body
    assert "sensitive_input_policy" in body


def test_list_assets_and_contracts(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client(monkeypatch)

    assert (
        _post_asset(
            client, actor, name="api_doc", content="hello", trust_tier="human"
        ).status_code
        == 200
    )
    assert (
        _post_contract(
            client, actor, name="api_task", inputs=["api_doc"], outputs=["out"]
        ).status_code
        == 200
    )

    assets = client.get("/assets", headers=OP_HEADERS)
    assert assets.status_code == 200, assets.text
    assert [row["name"] for row in assets.json()["data"]["entries"]] == ["api_doc"]

    contracts = client.get("/contracts", headers=OP_HEADERS)
    assert contracts.status_code == 200, contracts.text
    assert [row["name"] for row in contracts.json()["data"]["entries"]] == ["api_task"]


def test_server_side_worker_impersonation_endpoint_is_removed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client(monkeypatch)

    created = _post_contract(client, actor, name="api_task", outputs=["out"], budget=1)
    assert created.status_code == 200, created.text
    contract_id = created.json()["identifiers"]["contract_ids"][0]

    for worker_kind in ("mock", "llm"):
        run = client.post(
            f"/contracts/{contract_id}/run",
            json={"worker": worker_kind, "output_content": "done"},
        )
        assert run.status_code == 404, run.text

    with SQLiteStore(".aig/store.db") as store:
        assert store.get_assets_by_name("out") == []
        assert store.get_claim(contract_id) is None


def test_worker_protocol_cross_replica_claim_renew_submit(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    replica_a, actor = _signed_client(monkeypatch)
    replica_b = TestClient(app)
    replica_c = TestClient(app)
    created = _post_contract(
        replica_a, actor, name="replicated", outputs=["out"], budget=1
    )
    contract_id = created.json()["identifiers"]["contract_ids"][0]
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
    assert "revision" not in claimed.json()
    assert "X-Aig-Revision" not in claimed.headers
    package = claimed.json()["data"]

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
    assert "revision" not in renewed.json()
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
    assert submitted.json()["outcome"] == "committed"
    assert "revision" not in submitted.json()
    output = replica_a.get("/assets/out", headers=OP_HEADERS)
    assert output.json()["data"]["assets"][0]["content"] == "accepted across replicas"

    duplicate = replica_b.post("/worker/submissions", json=submission)
    assert duplicate.status_code == 200
    assert duplicate.json()["data"]["duplicate"] is True

    changed = replica_a.post(
        "/worker/submissions",
        json=_worker_submission(actor, worker_key, package, "out: changed replay"),
    )
    assert changed.status_code == 422

    with SQLiteStore(".aig/store.db") as store:
        records = store.scan_runtime_records()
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
    from click.testing import CliRunner

    from aigineering.cli.main import cli

    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client(monkeypatch)
    worker = _register_worker(client, actor, "external")
    expired, other = [
        _post_contract(client, actor, name=name, outputs=[name], budget=3).json()[
            "identifiers"
        ]["contract_ids"][0]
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
    ).json()["data"]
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
    assert taken.status_code == 200 and taken.json()["data"]["contract_id"] == other
    with SQLiteStore(".aig/store.db", read_only=True) as store:
        assert store.get_claim(expired)["status"] == "expired"
        assert len(store.read_task_facts(expired, ("claim.expired",))) == 1
        assert len(store.read_task_facts(expired, ("claim.granted",))) == 1
        assert {c.id for c in store.get_all_contracts()} == {expired, other}
        assert not store.get_all_assets()


def test_worker_coordination_pending_identifies_durable_command(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client(monkeypatch)
    created = _post_contract(client, actor, name="pending_claim", outputs=["out"])
    assert created.status_code == 200, created.text
    contract_id = created.json()["identifiers"]["contract_ids"][0]
    worker_key = _register_worker(client, actor, "pending-worker")

    class InterruptedRelay:
        def sync(self):
            raise QueryProjectionUnavailable("worker relay interrupted")

    monkeypatch.setattr(
        "aigineering.server.app.make_collaboration",
        lambda _store: InterruptedRelay(),
    )
    packages = []

    def capture_claimed_package(*args, **kwargs):
        claimed = claim_next_package(*args, **kwargs)
        packages.append(json.loads(claimed.package.to_json()))
        return claimed

    monkeypatch.setattr(
        "aigineering.server.app.runtime_claim_next_package", capture_claimed_package
    )

    def assert_pending(response, command, record_type):
        assert response.status_code == 503, response.text
        assert "X-Aig-Revision" not in response.headers
        payload = response.json()
        assert command["signature"] not in response.text
        assert "revision" not in payload
        assert payload["outcome"] == "pending_relay"
        assert payload["code"] == "redis_sync_pending"
        assert payload["facts_retained"] is True
        assert payload["candidate_accepted"] is True
        assert payload["relay_pending"] is True
        identifiers = payload["identifiers"]
        with SQLiteStore.snapshot_from_path(".aig/store.db") as store:
            claim = store.get_claim(contract_id)
            receipt = store.get_runtime_record(identifiers["receipt_id"])
            request = store.get_runtime_record(identifiers["operation_record_id"])
            assert identifiers == {
                "candidate_id": command["id"],
                "receipt_id": receipt.id,
                "operation_record_id": request.id,
                "claim_id": claim["claim_id"],
                "contract_ids": [contract_id],
            }
            assert receipt.record_type == "candidate.received"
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
    assert "revision" not in pending
    assert "X-Aig-Revision" not in submitted.headers
    assert pending["outcome"] == "pending_relay"
    assert pending["candidate_accepted"] is True
    assert pending["facts_retained"] is True
    ids = pending["identifiers"]
    assert ids["candidate_id"] == submission["id"]
    assert ids["claim_id"] == claim["claim_id"]
    assert ids["contract_ids"] == [contract_id]
    with SQLiteStore.snapshot_from_path(".aig/store.db") as store:
        history = {
            record.record_type: record
            for record in store.read_candidate_publication(submission["id"])
        }
        assert ids["receipt_id"] == history["candidate.received"].id
        assert ids["head_id"] == history["candidate.committed"].id
        assert ids["asset_ids"] == [store.get_assets_by_name("out")[0].id]


def test_worker_submission_authentication_rejection_preserves_claim(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client(monkeypatch)
    created = _post_contract(client, actor, name="auth_reject", outputs=["out"])
    contract_id = created.json()["identifiers"]["contract_ids"][0]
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
    package = claimed.json()["data"]
    proposal = _worker_submission(
        actor, worker_key, package, "out: output must not be committed"
    )
    proposal["signature"] = "invalid-test-signature"

    response = client.post("/worker/submissions", json=proposal)

    assert response.status_code == 401, response.text
    assert response.json()["outcome"] == "auth_rejected"
    assert proposal["id"] not in response.text
    with SQLiteStore(".aig/store.db") as persisted:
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


def test_unregistered_worker_cannot_lock_a_server_task(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client(monkeypatch)
    created = _post_contract(
        client, actor, name="protected_claim", outputs=["out"], budget=1
    )
    contract_id = created.json()["identifiers"]["contract_ids"][0]

    claimed = client.post(
        "/worker/claims",
        json=_candidate_body(
            actor,
            worker_claim_effect("unknown-worker", contract_id=contract_id),
        ),
    )

    assert claimed.status_code in (401, 422)
    with SQLiteStore(".aig/store.db") as store:
        assert store.get_claim(contract_id) is None


def test_unsigned_or_tampered_worker_claim_command_is_rejected(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client(monkeypatch)
    created = _post_contract(client, actor, name="signed_claim", outputs=["out"])
    contract_id = created.json()["identifiers"]["contract_ids"][0]
    worker_key = _register_worker(client, actor, "signed-worker")

    unsigned = client.post(
        "/worker/claims",
        json={"worker_id": "signed-worker", "contract_id": contract_id},
    )
    assert unsigned.status_code == 401

    tampered = _worker_command(
        actor,
        worker_key,
        worker_claim_effect("signed-worker", contract_id=contract_id),
        "claim:signed-worker:1",
    )
    tampered["effects"][0]["payload"]["worker_id"] = "other-worker"
    rejected = client.post("/worker/claims", json=tampered)
    assert rejected.status_code == 401
    with SQLiteStore(".aig/store.db") as store:
        assert store.get_claim(contract_id) is None


def test_worker_protocol_method_submission_uses_same_fenced_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client(monkeypatch)
    created = _post_contract(
        client, actor, name="remote_plan", outputs=["report"], budget=3
    )
    contract_id = created.json()["identifiers"]["contract_ids"][0]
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
    package = claimed.json()["data"]

    submission = _worker_submission(
        actor,
        worker_key,
        package,
        '/plan {"reason": "decompose remotely"}',
    )
    submitted = client.post("/worker/submissions", json=submission)

    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["outcome"] == "committed"
    with SQLiteStore(".aig/store.db") as persisted:
        child_ids = [
            cid
            for cid in submitted.json()["identifiers"]["contract_ids"]
            if cid != contract_id
        ]
        children = [persisted.get_contract(cid) for cid in child_ids]
        assert len(children) == 3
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
    assert duplicate.json()["data"]["duplicate"] is True
    changed = client.post(
        "/worker/submissions",
        json=_worker_submission(
            actor, worker_key, package, '/plan {"reason": "changed"}'
        ),
    )
    assert changed.status_code == 422


def test_asset_slice_versions_and_replacement_claims(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client(monkeypatch)

    created = _post_asset(
        client,
        actor,
        name="doc",
        content="line one\nline two\nline three\n",
        trust_tier="human",
    )
    assert created.status_code == 200, created.text
    source_id = created.json()["identifiers"]["asset_ids"][0]

    unsigned = client.post(
        "/assets/doc/slice",
        json={"slice_name": "doc_excerpt", "range": "lines:2-3"},
    )
    assert unsigned.status_code == 401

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

    with SQLiteStore(".aig/store.db") as store:
        source_asset = store.get_asset(source_id)
        assert source_asset is not None
        slice_effects = _signed_slice_effects(
            source_asset,
            slice_name="doc_excerpt",
            range_spec="lines:2-3",
        )
        baseline_revision = store.get_runtime_revision()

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
    assert missing_source.status_code == 422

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

    with SQLiteStore(".aig/store.db") as store:
        assert store.get_runtime_revision() == baseline_revision
        assert not store.get_assets_by_name("doc_excerpt")
        assert not store.get_claims_for_asset(source_asset.id)
        historical = CandidateCommitter(store, store).commit(
            candidate_proposal_from_dict(legacy_candidate)
        )
        assert historical.accepted

    sliced = client.post("/assets/doc/slice", json=slice_candidate)
    assert sliced.status_code == 200, sliced.text
    replacement_id = sliced.json()["identifiers"]["asset_ids"][0]

    versions = client.get("/assets/doc/versions", headers=OP_HEADERS)
    assert versions.status_code == 200, versions.text
    assert [row["id"] for row in versions.json()["data"]["entries"]] == [source_id]

    proposed_claim = create_replacement_claim(
        source_id,
        replacement_id,
        definition_hash=source_asset.definition_hash,
        claim_type="summary",
    )
    claim = client.post(
        "/replacement-claims",
        json=_candidate_body(actor, replacement_claim_effect(proposed_claim)),
    )
    assert claim.status_code == 200, claim.text
    claim_id = claim.json()["identifiers"]["claim_id"]

    by_source = client.get(
        "/replacement-claims",
        params={"source_asset_id": source_id},
        headers=OP_HEADERS,
    )
    assert by_source.status_code == 200, by_source.text
    related = {row["claim_type"]: row for row in by_source.json()["data"]["entries"]}
    assert related["summary"]["id"] == claim_id
    assert related["slice"]["replacement_asset_id"] == replacement_id
    assert related["slice"]["range_spec"] == "lines:2-3"

    by_definition = client.get(
        "/replacement-claims",
        params={"definition_hash": source_asset.definition_hash},
        headers=OP_HEADERS,
    )
    assert by_definition.status_code == 200, by_definition.text
    assert [row["id"] for row in by_definition.json()["data"]["entries"]] == [claim_id]

    updated_source = _post_asset(
        client, actor, name="doc", content="new same-name source"
    )
    assert updated_source.status_code == 200, updated_source.text
    assert updated_source.json()["identifiers"]["asset_ids"][0] != source_id

    def unexpected_maker(*_args, **_kwargs):
        pytest.fail("exact HTTP slice replay invoked the fresh slice maker")

    monkeypatch.setattr(
        "aigineering.asset_publication.slice_publication_effects", unexpected_maker
    )
    with SQLiteStore(".aig/store.db") as store:
        history = store.read_candidate_publication(slice_candidate["id"])
        revision = store.get_runtime_revision()
        before_claims = store.get_claims_for_asset(source_asset.id)
        replay = client.post("/assets/doc/slice", json=slice_candidate)
        assert replay.status_code == 200, replay.text
        assert replay.json()["data"]["replayed"] is True
        assert replay.json()["identifiers"]["asset_ids"] == [replacement_id]
        assert store.get_runtime_revision() == revision
        assert store.read_candidate_publication(slice_candidate["id"]) == history
        assert store.get_claims_for_asset(source_asset.id) == before_claims


def test_http_slice_validates_an_exact_graph_source(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client(monkeypatch)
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
    assert response.status_code == 200, response.text
    replacement_id = response.json()["identifiers"]["asset_ids"][0]
    with SQLiteStore.snapshot_from_path(".aig/store.db") as store:
        (claim,) = store.get_claims_for_asset(source.id)
        assert claim.replacement_asset_id == replacement_id


def test_replacement_claim_rejects_invalid_claim_type(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client(monkeypatch)

    first = _post_asset(client, actor, name="first", content="a", trust_tier="human")
    second = _post_asset(client, actor, name="second", content="b", trust_tier="human")
    assert first.status_code == 200 and second.status_code == 200

    claim = client.post(
        "/replacement-claims",
        json=_candidate_body(
            actor,
            CandidateEffect(
                "asset.relate",
                {
                    "claim": {
                        "source_asset_id": first.json()["identifiers"]["asset_ids"][0],
                        "replacement_asset_id": second.json()["identifiers"][
                            "asset_ids"
                        ][0],
                        "definition_hash": "def:invalid",
                        "claim_type": "teleport",
                        "lineage_id": "",
                    }
                },
            ),
        ),
    )
    assert claim.status_code == 422
    assert claim.json()["outcome"] == "business_failure"


@pytest.mark.parametrize("failure", [sqlite3.OperationalError, sqlite3.IntegrityError])
def test_worker_submission_storage_failure_returns_unavailable(
    tmp_path, monkeypatch, failure
):
    monkeypatch.chdir(tmp_path)
    client, actor = _signed_client(monkeypatch)
    cid = _post_contract(client, actor, name="storage", outputs=["out"]).json()[
        "identifiers"
    ]["contract_ids"][0]
    key = _register_worker(client, actor, "storage-worker")
    command = _worker_command(
        actor,
        key,
        worker_claim_effect("storage-worker", contract_id=cid),
        "claim:storage",
    )
    package = client.post("/worker/claims", json=command).json()["data"]
    submission = _worker_submission(actor, key, package, "out: result")

    def unavailable(*args, **kwargs):
        raise failure("private storage diagnostic")

    monkeypatch.setattr(CandidateCommitter, "commit", unavailable)
    response = client.post("/worker/submissions", json=submission)
    assert response.status_code == 503
    assert response.json()["outcome"] == "unknown_error"
    assert "private storage diagnostic" not in response.text
    with SQLiteStore.snapshot_from_path(".aig/store.db") as store:
        assert store.get_claim(cid)["status"] == "active"
        assert not store.get_all_assets()
        assert not store.scan_runtime_records(record_type="candidate.rejected")
        assert not store.scan_runtime_records(
            record_type="candidate.authentication_rejected"
        )
