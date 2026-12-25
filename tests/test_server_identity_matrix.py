"""WP-3B HTTP identity, disclosure, route cleanup, and app-boundary matrix."""

from __future__ import annotations

import ast
import base64
import json
import time
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient

from aigineering.core.control_plane import build_control_plane_contract
from aigineering.core.domain import initialize_genesis
from aigineering.core.funded_recovery import (
    PURPOSE as FUNDED_RECOVERY_PURPOSE,
    funded_recovery_contract,
)
from aigineering.core.session import SessionStore
from aigineering.core.signing import Ed25519Signer
from aigineering.core.sqlite_store import SQLiteStore
from aigineering.core.trace import JsonLTraceStore
from aigineering.core.worker_routing import WorkerRegistration
from aigineering.plugins.task_semantics import followup_contract, retry_contract
from aigineering.protocol.candidate import (
    ActorKey,
    CandidateEffect,
    candidate_proposal_to_dict,
    create_candidate_proposal,
    create_genesis_manifest,
)
from aigineering.protocol.effect_builders import (
    actor_authorization_effect,
    actor_revocation_effect,
    contract_cancellation_effect,
    contract_declaration_effect,
    worker_claim_effect,
    worker_registration_effect,
)
from aigineering.protocol.types import Session
from aigineering.server.app import app

OPERATOR_TOKEN = "op-matrix-secret-token"
OP_HEADERS = {"Authorization": f"Bearer {OPERATOR_TOKEN}"}


def _bootstrap(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AIGINEERING_OPERATOR_TOKEN", OPERATOR_TOKEN)
    monkeypatch.setenv("AIGINEERING_COLLABORATION", "local")
    root_signer = Ed25519Signer()
    genesis = create_genesis_manifest(
        "matrix-domain",
        [
            ActorKey(
                "operator:root",
                "root-1",
                root_signer.kind,
                root_signer.signer_id,
                (
                    "actor.authorize",
                    "actor.revoke",
                    "asset.publish",
                    "asset.relate",
                    "contract.publish",
                    "contract.cancel",
                    "worker.register",
                    "task.assignment.manage",
                    "allowance.fund",
                ),
            )
        ],
        "policy:matrix",
    )
    with SQLiteStore(".aig/store.db") as store:
        initialize_genesis(store, genesis)
    return TestClient(app), (root_signer, genesis)


def _sign(
    actor,
    *effects: CandidateEffect,
    idempotency_key: str = "",
    causal_parents=(),
    metadata=None,
):
    signer, genesis = actor
    return candidate_proposal_to_dict(
        create_candidate_proposal(
            domain_id=genesis.id,
            actor_id="operator:root",
            key_id="root-1",
            effects=effects,
            signer=signer,
            idempotency_key=idempotency_key,
            causal_parents=causal_parents,
            metadata=metadata or {},
        )
    )


def _register_worker(client, actor, worker_id: str):
    root_signer, genesis = actor
    w_signer = Ed25519Signer()
    w_key = ActorKey(
        worker_id, "k1", w_signer.kind, w_signer.signer_id, ("worker.submit",)
    )
    reg = WorkerRegistration(worker_id, actor_id=worker_id, key_id=w_key.key_id)
    body = candidate_proposal_to_dict(
        create_candidate_proposal(
            domain_id=genesis.id,
            actor_id="operator:root",
            key_id="root-1",
            effects=[
                actor_authorization_effect(w_key),
                worker_registration_effect(reg),
            ],
            signer=root_signer,
            idempotency_key=f"reg:{worker_id}",
        )
    )
    r = client.post("/candidates", json=body)
    assert r.status_code == 200, r.text
    return w_signer, w_key


def _worker_headers(
    genesis_id: str,
    worker_key,
    *,
    path: str,
    query: str = "",
    contract_id: str,
    claim_id: str,
    epoch: int,
    timestamp: int | None = None,
    domain_override: str | None = None,
) -> dict[str, str]:
    signer, key = worker_key
    payload = {
        "domain_id": domain_override or genesis_id,
        "worker_id": key.actor_id,
        "actor_id": key.actor_id,
        "key_id": key.key_id,
        "contract_id": contract_id,
        "claim_id": claim_id,
        "epoch": epoch,
        "method": "GET",
        "path": path,
        "query": query,
        "timestamp": int(time.time()) if timestamp is None else timestamp,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return {"Authorization": f"AigWorker {b64}.{signer.sign(raw)}"}


def _claim_contract(client, genesis_id: str, worker_key, contract_id: str, req_id: str):
    signer, key = worker_key
    body = candidate_proposal_to_dict(
        create_candidate_proposal(
            domain_id=genesis_id,
            actor_id=key.actor_id,
            key_id=key.key_id,
            effects=[
                worker_claim_effect(
                    key.actor_id, contract_id=contract_id, lease_seconds=60
                )
            ],
            signer=signer,
            idempotency_key=req_id,
        )
    )
    r = client.post("/worker/claims", json=body)
    assert r.status_code == 200, r.text
    return r.json()["data"]


def test_server_app_has_no_bypass_imports():
    app_path = Path(__file__).resolve().parents[1] / "src/aigineering/server/app.py"
    tree = ast.parse(app_path.read_text(encoding="utf-8"))
    forbidden_prefixes = (
        "aigineering.application",
        "aigineering.runtime_services",
        "aigineering.task_",
        "aigineering.asset_",
        "aigineering.core.sqlite_store",
        "aigineering.core.commitment",
        "aigineering.core.worker_coordination",
    )
    imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            imports.append(base)
            imports.extend(f"{base}.{alias.name}" for alias in node.names if base)
    violations = [
        name for name in imports if any(name.startswith(p) for p in forbidden_prefixes)
    ]
    assert violations == [], f"bypass imports found in server/app.py: {violations}"


@pytest.mark.parametrize(
    "path",
    [
        "/graph/contents",
        "/graph/definitions",
        "/graph/assertions",
    ],
)
def test_deleted_graph_routes_return_404(tmp_path, monkeypatch, path):
    client, _actor = _bootstrap(tmp_path, monkeypatch)
    assert client.get(path).status_code == 404
    assert client.get(path, headers=OP_HEADERS).status_code == 404


def test_deleted_run_route_returns_404(tmp_path, monkeypatch):
    client, _actor = _bootstrap(tmp_path, monkeypatch)
    assert (
        client.post("/contracts/any-id/run", json={"worker": "mock"}).status_code == 404
    )


@pytest.mark.parametrize(
    "path",
    [
        "/readiness/redis",
        "/collaboration/status",
        "/contracts",
        "/contracts/c1",
        "/contracts/c1/acceptance",
        "/assets",
        "/assets/doc",
        "/assets/doc/versions",
        "/replacement-claims",
        "/candidates/cand1",
        "/events",
        "/audit",
        "/export",
        "/trace",
        "/sessions",
    ],
)
def test_unauthenticated_reads_return_401(tmp_path, monkeypatch, path):
    client, _actor = _bootstrap(tmp_path, monkeypatch)
    res = client.get(path)
    assert res.status_code == 401, f"{path}: {res.status_code} {res.text}"
    assert res.json()["outcome"] == "auth_rejected"
    assert res.json()["code"] == "unauthenticated"


def test_unauthenticated_asset_enumeration_blocked_even_on_uninitialized_workspace(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AIGINEERING_OPERATOR_TOKEN", OPERATOR_TOKEN)
    monkeypatch.setenv("AIGINEERING_COLLABORATION", "local")
    res = TestClient(app).get("/assets")
    assert res.status_code == 401
    assert not (tmp_path / ".aig").exists()


@pytest.mark.parametrize(
    "path",
    [
        "/candidates",
        "/contracts",
        "/assets",
        "/assets/doc/slice",
        "/replacement-claims",
        "/worker/claims",
        "/worker/claims/clm1/renew",
        "/worker/submissions",
        "/tasks/c1/cancel",
        "/tasks/c1/retry",
        "/tasks/c1/fund-recovery",
    ],
)
def test_static_operator_token_cannot_write_returns_403(tmp_path, monkeypatch, path):
    client, actor = _bootstrap(tmp_path, monkeypatch)
    # Even accompanied by a validly signed Candidate, static Bearer token MUST be 403!
    body = _sign(
        actor,
        CandidateEffect("asset.propose", {"asset": {"name": "x", "content": "y"}}),
    )
    res = client.post(path, json=body, headers=OP_HEADERS)
    assert res.status_code == 403, f"{path}: {res.status_code} {res.text}"
    assert res.json()["outcome"] == "auth_rejected"
    assert res.json()["code"] == "forbidden"
    with SQLiteStore(".aig/store.db") as store:
        assert store.get_all_assets() == []


def test_worker_scope_disclosure_sealed_and_no_revision_leak(tmp_path, monkeypatch):
    client, actor = _bootstrap(tmp_path, monkeypatch)
    _root_signer, genesis = actor

    # Publish a disclosed original asset, a sealed (redacted) asset, and an unrelated hidden asset.
    public_res = client.post(
        "/assets",
        json=_sign(
            actor,
            CandidateEffect(
                "asset.propose",
                {"asset": {"name": "public_in", "content": "visible-body"}},
            ),
        ),
    )
    sealed_marker = "TOP-SECRET-SEALED-VALUE-XYZ"
    sealed_res = client.post(
        "/assets",
        json=_sign(
            actor,
            CandidateEffect(
                "asset.propose",
                {
                    "asset": {
                        "name": "sealed_in",
                        "content": sealed_marker,
                        "disclosure_view": "redacted",
                    }
                },
            ),
        ),
    )
    hidden_marker = "UNRELATED-HIDDEN-ASSET-MARKER"
    hidden_res = client.post(
        "/assets",
        json=_sign(
            actor,
            CandidateEffect(
                "asset.propose",
                {"asset": {"name": "hidden_doc", "content": hidden_marker}},
            ),
        ),
    )
    assert (
        public_res.status_code
        == sealed_res.status_code
        == hidden_res.status_code
        == 200
    )
    public_id = public_res.json()["identifiers"]["asset_ids"][0]
    sealed_id = sealed_res.json()["identifiers"]["asset_ids"][0]
    hidden_id = hidden_res.json()["identifiers"]["asset_ids"][0]

    c1 = build_control_plane_contract(
        name="task1", inputs=("public_in", "sealed_in"), outputs=("out1",), budget=1
    )
    c2 = build_control_plane_contract(
        name="task2", inputs=("hidden_doc",), outputs=("out2",), budget=1
    )
    c1_res = client.post(
        "/contracts", json=_sign(actor, contract_declaration_effect(c1))
    )
    c2_res = client.post(
        "/contracts", json=_sign(actor, contract_declaration_effect(c2))
    )
    assert c1_res.status_code == c2_res.status_code == 200

    worker_key = _register_worker(client, actor, "w1")
    pkg = _claim_contract(client, genesis.id, worker_key, c1.id, "claim:w1:c1")

    def wh(path: str, query: str = "", **kw):
        return _worker_headers(
            genesis.id,
            worker_key,
            path=path,
            query=query,
            contract_id=kw.pop("contract_id", c1.id),
            claim_id=pkg["claim_id"],
            epoch=pkg["claim_epoch"],
            **kw,
        )

    # Worker list_contracts: only bound contract, NO global revision
    wc = client.get("/contracts", headers=wh("/contracts"))
    assert wc.status_code == 200, wc.text
    assert [row["id"] for row in wc.json()["data"]["entries"]] == [c1.id]
    assert "revision" not in wc.text and "observed_revision" not in wc.text
    assert "X-Aig-Revision" not in wc.headers

    # Worker cannot read unrelated contract c2
    other = client.get(f"/contracts/{c2.id}", headers=wh(f"/contracts/{c2.id}"))
    assert other.status_code == 403
    assert other.json()["outcome"] == "auth_rejected"

    # Worker list_assets: sees public_in + redacted sealed_in, NOT hidden_doc, NO revision
    wa = client.get("/assets", headers=wh("/assets"))
    assert wa.status_code == 200, wa.text
    assert sealed_marker not in wa.text
    assert hidden_marker not in wa.text
    assert "observed_revision" not in wa.text
    assert "X-Aig-Revision" not in wa.headers
    rows = {r["id"]: r for r in wa.json()["data"]["entries"]}
    assert public_id in rows and rows[public_id]["content"] == "visible-body"
    assert sealed_id in rows and rows[sealed_id]["content"] == "[redacted]"
    assert hidden_id not in rows

    # Worker cannot read unrelated asset directly
    assert (
        client.get("/assets/hidden_doc", headers=wh("/assets/hidden_doc")).status_code
        == 403
    )

    # Worker cannot access operator-only endpoints
    for op_only in (
        "/collaboration/status",
        "/readiness/redis",
        "/audit",
        "/export",
        "/trace",
        "/sessions",
    ):
        res = client.get(op_only, headers=wh(op_only))
        assert res.status_code == 403, f"{op_only}: {res.status_code} {res.text}"

    # Wrong domain / expired timestamp / tampered query -> 403 or 401
    assert (
        client.get(
            "/assets", headers=wh("/assets", domain_override="other-domain")
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/assets", headers=wh("/assets", timestamp=int(time.time()) - 3600)
        ).status_code
        == 401
    )
    assert (
        client.get(
            "/assets?limit=1", headers=wh("/assets", query="limit=2")
        ).status_code
        == 401
    )

    # Worker events require bound contract_id and omit revision
    assert client.get("/events", headers=wh("/events")).status_code == 403
    we = client.get(
        f"/events?contract_id={c1.id}",
        headers=wh("/events", query=f"contract_id={c1.id}"),
    )
    assert we.status_code == 200, we.text
    assert "authoritative_revision" not in we.text
    assert "revision" not in we.json()
    assert "X-Aig-Revision" not in we.headers

    # Worker cannot read events for c2
    assert (
        client.get(
            f"/events?contract_id={c2.id}",
            headers=wh("/events", query=f"contract_id={c2.id}"),
        ).status_code
        == 403
    )

    # Worker candidate reconciliation: operator can see committed summary; worker cannot see operator's candidate
    op_cand_id = c1_res.json()["identifiers"]["candidate_id"]
    op_rec = client.get(f"/candidates/{op_cand_id}", headers=OP_HEADERS)
    assert op_rec.status_code == 200, op_rec.text
    assert op_rec.json()["data"]["candidate_id"] == op_cand_id
    assert (
        client.get(
            f"/candidates/{op_cand_id}", headers=wh(f"/candidates/{op_cand_id}")
        ).status_code
        == 403
    )

    # Revoking the worker key immediately blocks Worker reads
    root_signer = actor[0]
    revoke = candidate_proposal_to_dict(
        create_candidate_proposal(
            domain_id=genesis.id,
            actor_id="operator:root",
            key_id="root-1",
            effects=[actor_revocation_effect("w1", "k1", "test revoke")],
            signer=root_signer,
            idempotency_key="revoke:w1",
        )
    )
    assert client.post("/candidates", json=revoke).status_code == 200
    assert client.get("/assets", headers=wh("/assets")).status_code == 401


def test_operator_audit_export_events_trace_sessions_and_management_routes(
    tmp_path, monkeypatch
):
    client, actor = _bootstrap(tmp_path, monkeypatch)
    root_signer, genesis = actor

    # Seed redacted session manifest and trace JSONL
    sessions_dir = tmp_path / ".aig/sessions"
    traces_dir = tmp_path / ".aig/traces"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    traces_dir.mkdir(parents=True, exist_ok=True)
    SessionStore(str(sessions_dir)).create_session(
        Session(
            id="s1",
            root_contract_id="c-root",
            contract_ids=("c-root",),
            asset_ids=(),
            trace_ids=("t1",),
            config_snapshot={"api_key": "SUPER-SECRET-CONFIG-KEY"},
            worker_snapshot={"secret": "SUPER-SECRET-WORKER-VAL"},
            created_at="2026-01-01T00:00:00+00:00",
        )
    )
    trace_store = JsonLTraceStore(str(traces_dir / "session_s1.jsonl"))
    trace_store.new_entry(
        contract_id="c-root",
        event_type="asset.committed",
        candidate_raw="SUPER-SECRET-TRACE-PAYLOAD",
    )

    sess_res = client.get("/sessions", headers=OP_HEADERS)
    assert sess_res.status_code == 200, sess_res.text
    assert "SUPER-SECRET-CONFIG-KEY" not in sess_res.text
    assert "SUPER-SECRET-WORKER-VAL" not in sess_res.text

    trace_res = client.get("/trace", headers=OP_HEADERS)
    assert trace_res.status_code == 200, trace_res.text
    assert "SUPER-SECRET-TRACE-PAYLOAD" not in trace_res.text

    # Path traversal in session_id rejected
    traversal = client.get("/trace?session_id=../../etc/passwd", headers=OP_HEADERS)
    assert traversal.status_code == 422

    # Sealed asset excluded from /export
    sealed_marker = "EXPORT-SEALED-MUST-NOT-LEAK"
    assert (
        client.post(
            "/assets",
            json=_sign(
                actor,
                CandidateEffect(
                    "asset.propose",
                    {
                        "asset": {
                            "name": "exp_secret",
                            "content": sealed_marker,
                            "disclosure_view": "redacted",
                        }
                    },
                ),
            ),
        ).status_code
        == 200
    )
    export_res = client.get("/export", headers=OP_HEADERS)
    assert export_res.status_code == 200, export_res.text
    assert sealed_marker not in export_res.text
    assert export_res.json()["data"]["digest"]

    # Read-only /audit reports db_unchanged
    audit_res = client.get("/audit", headers=OP_HEADERS)
    assert audit_res.status_code == 200, audit_res.text
    assert audit_res.json()["data"]["db_unchanged"] is True

    # Operator /events supports after_revision
    ev_res = client.get("/events?after_revision=0&limit=10", headers=OP_HEADERS)
    assert ev_res.status_code == 200, ev_res.text
    assert ev_res.json()["data"]["authoritative_revision"] >= 1

    # Management routes: reject Worker with 403, accept authorized signed Candidate
    c = build_control_plane_contract(name="mgmt", outputs=("out",), budget=1)
    assert (
        client.post(
            "/contracts", json=_sign(actor, contract_declaration_effect(c))
        ).status_code
        == 200
    )
    worker_key = _register_worker(client, actor, "w-mgmt")
    w_signer, w_key = worker_key

    worker_cancel = candidate_proposal_to_dict(
        create_candidate_proposal(
            domain_id=genesis.id,
            actor_id=w_key.actor_id,
            key_id=w_key.key_id,
            effects=[contract_cancellation_effect(c.id, "worker try cancel")],
            signer=w_signer,
            idempotency_key="w-cancel",
        )
    )
    assert client.post(f"/tasks/{c.id}/cancel", json=worker_cancel).status_code == 403

    worker_retry = candidate_proposal_to_dict(
        create_candidate_proposal(
            domain_id=genesis.id,
            actor_id=w_key.actor_id,
            key_id=w_key.key_id,
            effects=[contract_declaration_effect(retry_contract(c))],
            signer=w_signer,
            causal_parents=(c.id,),
            idempotency_key="w-retry",
        )
    )
    assert client.post(f"/tasks/{c.id}/retry", json=worker_retry).status_code == 403

    funded = funded_recovery_contract(c, budget=2, request_id="req1")
    worker_fund = candidate_proposal_to_dict(
        create_candidate_proposal(
            domain_id=genesis.id,
            actor_id=w_key.actor_id,
            key_id=w_key.key_id,
            effects=[contract_declaration_effect(funded)],
            signer=w_signer,
            causal_parents=(c.id,),
            metadata={"purpose": FUNDED_RECOVERY_PURPOSE},
            idempotency_key="w-fund",
        )
    )
    assert (
        client.post(f"/tasks/{c.id}/fund-recovery", json=worker_fund).status_code == 403
    )

    # Authorized signed cancellation succeeds
    cancel_body = _sign(
        actor,
        contract_cancellation_effect(c.id, "operator requested cancel"),
        causal_parents=(c.id,),
        idempotency_key="op-cancel",
    )
    cancel_res = client.post(f"/tasks/{c.id}/cancel", json=cancel_body)
    assert cancel_res.status_code == 200, cancel_res.text
    assert cancel_res.json()["outcome"] == "committed"

    # Authorized signed retry succeeds on a child contract with available parent allowance
    parent_c = build_control_plane_contract(
        name="retry-parent", outputs=("r_parent",), budget=4
    )
    assert (
        client.post(
            "/contracts", json=_sign(actor, contract_declaration_effect(parent_c))
        ).status_code
        == 200
    )
    c_retry_src = followup_contract(
        parent_c,
        name="retry-src",
        origin="decomposition",
        parent_id=parent_c.id,
        inputs=(),
        activation=parent_c.activation,
        budget=1,
        labels=(),
        acceptance_policy=None,
    )
    assert (
        client.post(
            "/contracts", json=_sign(actor, contract_declaration_effect(c_retry_src))
        ).status_code
        == 200
    )
    retry_body = _sign(
        actor,
        contract_declaration_effect(retry_contract(c_retry_src)),
        causal_parents=(c_retry_src.id,),
        idempotency_key="op-retry",
    )
    retry_res = client.post(f"/tasks/{c_retry_src.id}/retry", json=retry_body)
    assert retry_res.status_code == 200, retry_res.text
    assert retry_res.json()["outcome"] == "committed"
    # Verify root_signer exists (unused-var guard)
    assert root_signer is not None
