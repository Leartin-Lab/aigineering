"""Required Redis HTTP health and post-commit failure semantics."""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient

from aigineering.adapters.redis_query import QueryProjectionUnavailable
from aigineering.core.domain import initialize_genesis
from aigineering.core.ids import hash_asset_content, hash_asset_definition
from aigineering.core.signing import Ed25519Signer
from aigineering.core.sqlite_store import SQLiteStore
from aigineering.protocol.candidate import (
    ActorKey,
    candidate_proposal_to_dict,
    create_candidate_proposal,
    create_genesis_manifest,
)
from aigineering.protocol.effect_builders import asset_proposal_effect
from aigineering.protocol.types import Asset
from aigineering.server.app import app

OPERATOR_TOKEN = "test-operator-redis-token"
OP_HEADERS = {"Authorization": f"Bearer {OPERATOR_TOKEN}"}


def test_redis_health_does_not_create_workspace_store(tmp_path, monkeypatch):
    monkeypatch.setenv("AIGINEERING_COLLABORATION", "redis")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("aigineering.server.adapter.require_redis", lambda: object())

    response = TestClient(app).get("/health/redis")

    assert response.status_code == 200
    assert response.json() == {"ok": True, "backend": "redis", "required": True}
    assert not (tmp_path / ".aig").exists()


def test_readiness_reports_lag_without_sync_or_rebuild(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AIGINEERING_COLLABORATION", "redis")
    monkeypatch.setenv("AIGINEERING_OPERATOR_TOKEN", OPERATOR_TOKEN)
    signer = Ed25519Signer()
    genesis = create_genesis_manifest(
        "readiness-test",
        [ActorKey("test:root", "root-1", signer.kind, signer.signer_id, ())],
        "policy:test",
    )
    with SQLiteStore(".aig/store.db") as store:
        initialize_genesis(store, genesis)
    monkeypatch.setattr("aigineering.server.adapter.require_redis", lambda: object())

    class ReadinessOnlyService:
        calls = 0

        def status(self):
            return {
                "available": True,
                "backend": "redis",
                "configured": True,
                "current": False,
                "authoritative_revision": 8,
                "watermark": 6,
                "lag": 2,
                "reason": "revision_lag",
                "schema": "v1",
            }

        def sync(self):
            self.calls += 1
            raise AssertionError("readiness must not synchronize")

        def rebuild(self):
            self.calls += 1
            raise AssertionError("readiness must not rebuild")

    service = ReadinessOnlyService()
    monkeypatch.setattr(
        "aigineering.server.adapter._redis_service", lambda _store: service
    )

    assert TestClient(app).get("/readiness/redis").status_code == 401
    response = TestClient(app).get("/readiness/redis", headers=OP_HEADERS)

    assert response.status_code == 503
    data = response.json()["data"]
    assert data["reason"] == "revision_lag"
    assert data["lag"] == 2
    assert data["ok"] is False
    assert service.calls == 0


def test_redis_health_returns_sanitized_503_when_required_service_is_down(
    monkeypatch,
):
    def unavailable():
        raise QueryProjectionUnavailable(
            "Redis collaboration service unavailable; check health"
        )

    monkeypatch.setattr("aigineering.server.adapter.require_redis", unavailable)

    response = TestClient(app).get("/health/redis")

    assert response.status_code == 503
    assert response.json() == {
        "ok": False,
        "outcome": "unknown_error",
        "code": "redis_unavailable",
        "error_code": "redis_unavailable",
        "facts_retained": False,
        "candidate_accepted": None,
    }


@pytest.mark.parametrize("authenticated", [True, False])
def test_postcommit_relay_failure_reports_only_durable_identifiers(
    tmp_path, monkeypatch, authenticated
):
    monkeypatch.chdir(tmp_path)
    signer = Ed25519Signer()
    genesis = create_genesis_manifest(
        "http-test",
        [
            ActorKey(
                "test:root",
                "root-1",
                signer.kind,
                signer.signer_id,
                ("asset.publish",),
            )
        ],
        "policy:test",
    )
    with SQLiteStore(".aig/store.db") as store:
        initialize_genesis(store, genesis)
    monkeypatch.setattr("aigineering.server.adapter.require_redis", lambda: object())

    class InterruptedRelay:
        def sync(self):
            raise QueryProjectionUnavailable("relay interrupted")

    monkeypatch.setattr(
        "aigineering.server.app.make_collaboration",
        lambda _store: InterruptedRelay(),
    )
    content = "accepted before relay outage"
    asset = Asset(
        id=hash_asset_content("retained-asset", content),
        name="retained-asset",
        content=content,
        origin="human",
        trust_tier="human",
        definition_hash=hash_asset_definition("retained-asset"),
        content_hash=hash_asset_content("retained-asset", content),
    )
    candidate = create_candidate_proposal(
        domain_id=genesis.id,
        actor_id="test:root",
        key_id="root-1",
        effects=[asset_proposal_effect(asset)],
        signer=signer,
        idempotency_key="server-postcommit-pending-test",
    )

    body = candidate_proposal_to_dict(candidate)
    if not authenticated:
        body["signature"] = "invalid-signature"
    response = TestClient(app).post("/assets", json=body)

    if authenticated:
        assert response.status_code == 503
        assert content not in response.text
        assert body["signature"] not in response.text
        payload = response.json()
        assert payload["ok"] is False
        assert payload["outcome"] == "pending_relay"
        assert payload["code"] == "redis_sync_pending"
        assert payload["facts_retained"] is True
        assert payload["candidate_accepted"] is True
        assert payload["relay_pending"] is True

        with SQLiteStore.snapshot_from_path(tmp_path / ".aig/store.db") as persisted:
            (stored,) = persisted.get_assets_by_name(asset.name)
            assert stored.content == content
            history = {
                record.record_type: record
                for record in persisted.read_candidate_publication(candidate.id)
            }
            assert payload["identifiers"] == {
                "candidate_id": candidate.id,
                "receipt_id": history["candidate.received"].id,
                "head_id": history["candidate.committed"].id,
                "asset_ids": [stored.id],
            }
    else:
        assert response.status_code == 401
        assert content not in response.text
        assert body["signature"] not in response.text
        assert candidate.id not in response.text
        payload = response.json()
        assert payload["ok"] is False
        assert payload["outcome"] == "auth_rejected"
        assert payload["code"] == "authentication_rejected"
        with SQLiteStore.snapshot_from_path(tmp_path / ".aig/store.db") as persisted:
            assert not persisted.get_assets_by_name(asset.name)
            assert not persisted.read_candidate_publication(candidate.id)
            ((_, audit),) = persisted.scan_runtime_records(
                record_type="candidate.authentication_rejected"
            )
            assert payload["identifiers"] == {"rejection_id": audit.id}
