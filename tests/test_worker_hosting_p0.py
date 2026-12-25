"""P0-a authorization ordering, P0-b relay contention and P1-a registration read."""

from __future__ import annotations

from dataclasses import replace
import json

import pytest
from click.testing import CliRunner

from aigineering.agent.engine_worker import EngineWorker
from aigineering.agent.mock import MockWorker
from aigineering.auto_collaboration import observe_relay
from aigineering.cli.main import cli
from aigineering.core.candidate_publisher import CandidatePublisher
from aigineering.core.domain import initialize_genesis, load_genesis
from aigineering.core.query_projection import StoreQueryProjection
from aigineering.core.signing import Ed25519Signer
from aigineering.core.sqlite_store import SQLiteStore
from aigineering.core.worker_routing import WorkerRegistration
from aigineering.local_identity import (
    actor_key_path,
    ensure_local_domain,
    ensure_local_worker_host,
    load_actor_signer,
)
from aigineering.protocol.candidate import ActorKey, create_genesis_manifest
from aigineering.protocol.effect_builders import (
    actor_authorization_effect,
    worker_registration_effect,
)
from aigineering.redis_collaboration import (
    RedisCollaborationService,
    RedisCollaborationUnavailable,
)
from aigineering.runtime_services import RedisSyncPending
from aigineering.worker_hosting import authorize_worker_host
from test_redis_collaboration import MemoryRedis


class _Worker:
    def __init__(self, worker_id: str) -> None:
        self.worker_id = worker_id
        self.expected_domain_id = None

    def registration(self) -> WorkerRegistration:
        return WorkerRegistration(self.worker_id)

    def invoke(self, contract, disclosed_assets):
        raise AssertionError("registration coverage must not invoke a Worker")


class _CountingWorker:
    def __init__(self, worker_id: str) -> None:
        self.worker_id = worker_id
        self.registration_calls = 0

    def registration(self) -> WorkerRegistration:
        self.registration_calls += 1
        return WorkerRegistration(self.worker_id, version=str(self.registration_calls))

    def invoke(self, contract, disclosed_assets):
        raise AssertionError("registration coverage must not invoke a Worker")


def _authority_world(store):
    authority_signer = Ed25519Signer()
    authority_key = ActorKey(
        "test:authority",
        "test-authority-1",
        authority_signer.kind,
        authority_signer.signer_id,
        ("actor.authorize", "worker.register"),
    )
    genesis = create_genesis_manifest(
        "test-worker-hosting-p0",
        (authority_key,),
        "policy:test-worker-hosting-p0",
    )
    initialize_genesis(store, genesis)
    authority = CandidatePublisher(
        store, store, genesis, authority_key, authority_signer
    )
    return genesis, authority


def _worker_identity(worker_id: str):
    signer = Ed25519Signer()
    actor_key = ActorKey(
        worker_id,
        f"key:{worker_id}",
        signer.kind,
        signer.signer_id,
        ("worker.submit",),
    )
    return actor_key, signer


def _local_collaboration(monkeypatch):
    monkeypatch.setenv("AIGINEERING_COLLABORATION", "local")
    monkeypatch.delenv("AIGINEERING_REDIS_URL", raising=False)


@pytest.mark.parametrize(
    ("variant", "message"),
    [
        ("domain", "expected domain"),
        ("signer", "signer does not match actor key"),
        ("capability", "requires 'worker.submit'"),
    ],
)
def test_host_validation_rejects_before_authorization_commit(
    tmp_path, monkeypatch, variant, message
):
    _local_collaboration(monkeypatch)
    store = SQLiteStore(str(tmp_path / "p0a.db"))
    try:
        genesis, authority = _authority_world(store)
        worker = _Worker("worker:p0a")
        actor_key, signer = _worker_identity(worker.worker_id)
        if variant == "domain":
            worker.expected_domain_id = "domain:another"
        elif variant == "signer":
            other = Ed25519Signer()
            actor_key = replace(actor_key, kind=other.kind, public_key=other.signer_id)
        else:
            actor_key = replace(actor_key, capabilities=("asset.publish",))
        before_revision = store.get_runtime_revision()
        before_records = tuple(record.id for _, record in store.scan_runtime_records())

        with pytest.raises(ValueError, match=message):
            authorize_worker_host(worker, genesis, actor_key, signer, authority)

        assert store.get_runtime_revision() == before_revision
        assert store.get_worker_registration(worker.worker_id) is None
        assert (
            tuple(record.id for _, record in store.scan_runtime_records())
            == before_records
        )
    finally:
        store.close()


def test_engine_worker_domain_mismatch_persists_no_registration_facts(
    tmp_path, monkeypatch
):
    _local_collaboration(monkeypatch)
    store = SQLiteStore(str(tmp_path / "engine-p0a.db"))
    try:
        genesis, authority = _authority_world(store)
        worker = EngineWorker(MockWorker(), source_domain_id="another-domain")
        actor_key, signer = _worker_identity(worker.worker_id)
        before_revision = store.get_runtime_revision()
        before_records = tuple(record.id for _, record in store.scan_runtime_records())

        with pytest.raises(ValueError, match="expected domain"):
            authorize_worker_host(worker, genesis, actor_key, signer, authority)

        assert store.get_runtime_revision() == before_revision
        assert store.get_worker_registration(worker.worker_id) is None
        assert (
            tuple(record.id for _, record in store.scan_runtime_records())
            == before_records
        )
        for record_type in (
            "candidate.received",
            "actor.authorized",
            "worker.registered",
            "trace.recorded",
            "candidate.committed",
        ):
            assert store.scan_runtime_records(record_type=record_type) == []
    finally:
        store.close()


def test_worker_host_contention_preserves_pending_identifiers_and_redis_sync_clears_lag(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    _local_collaboration(monkeypatch)
    store = SQLiteStore(".aig/store.db")
    try:
        genesis, authority = _authority_world(store)
        worker = _Worker("worker:p0b")
        actor_key, signer = _worker_identity(worker.worker_id)
        before_revision = store.get_runtime_revision()

        class ContendedRelay:
            def sync(self):
                raise RedisCollaborationUnavailable(
                    "fixture relay contention", reason="sync_contention"
                )

        with monkeypatch.context() as patch:
            patch.setattr(
                "aigineering.runtime_services.collaboration_service",
                lambda _store: ContendedRelay(),
            )
            with pytest.raises(RedisSyncPending) as raised:
                authorize_worker_host(worker, genesis, actor_key, signer, authority)

        pending = raised.value
        identifiers = pending.committed_identifiers()
        assert pending.accepted is True
        assert pending.reason == "sync_contention"
        revision = store.get_runtime_revision()
        assert identifiers["revision"] == revision
        records = [
            record
            for _, record in store.scan_runtime_records(after_revision=before_revision)
        ]
        assert [record.record_type for record in records] == [
            "candidate.received",
            "actor.authorized",
            "worker.registered",
            "trace.recorded",
            "candidate.committed",
        ]
        assert pending.decision is not None
        assert identifiers["candidate_id"] == pending.decision.candidate_id
        assert identifiers["receipt_id"] == records[0].id
        assert identifiers["head_id"] == records[4].id
        store.close()

        memory = MemoryRedis()
        with monkeypatch.context() as patch:
            patch.setattr("aigineering.cli.redis.require_redis", lambda: memory)
            patch.setattr(
                "aigineering.cli.redis.collaboration_service",
                lambda snapshot: RedisCollaborationService(
                    snapshot,
                    memory,
                    domain_id=genesis.id,
                    redis_errors=(ConnectionError,),
                ),
            )
            patch.setattr(
                "aigineering.cli.redis.query_projection",
                lambda snapshot: StoreQueryProjection(snapshot),
            )
            synced = CliRunner().invoke(cli, ["redis", "sync", "--json"])

        assert synced.exit_code == 0, synced.output
        payload = json.loads(synced.output)
        assert payload["ok"] is True
        assert payload["current"] is True
        assert payload["lag"] == 0
        assert payload["authoritative_revision"] == revision
        assert payload["watermark"] == revision
    finally:
        store.close()


def test_worker_host_auto_relay_defers_and_reports_pending_identifiers(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AIGINEERING_COLLABORATION", "auto")
    monkeypatch.delenv("AIGINEERING_REDIS_URL", raising=False)
    store = SQLiteStore(str(tmp_path / "auto.db"))
    try:
        genesis, authority = _authority_world(store)
        worker = _Worker("worker:auto")
        actor_key, signer = _worker_identity(worker.worker_id)

        class DeferredRelay:
            def sync(self):
                return False

        with monkeypatch.context() as patch:
            patch.setattr(
                "aigineering.runtime_services.collaboration_service",
                lambda _store: DeferredRelay(),
            )
            with observe_relay() as notice:
                host = authorize_worker_host(
                    worker, genesis, actor_key, signer, authority
                )

        assert host.registration_version == "1"
        assert notice["event"] == "relay_pending"
        assert notice["reason"] == "redis_unavailable"
        assert notice["revision"] == store.get_runtime_revision()
        assert notice["candidate_id"]
        assert notice["receipt_id"]
        assert notice["head_id"]
    finally:
        store.close()


def test_local_worker_host_reads_registration_factory_once(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _local_collaboration(monkeypatch)
    monkeypatch.setenv(
        "AIG_ACTOR_KEY_FILE", str(tmp_path / ".aig" / "identity" / "root.ed25519")
    )
    store = SQLiteStore(str(tmp_path / "single-registration.db"))
    try:
        worker = _CountingWorker("worker:single-registration")
        host = ensure_local_worker_host(store, worker)
        registration = store.get_worker_registration(worker.worker_id)

        assert worker.registration_calls == 1
        assert host.registration_version == "1"
        assert registration is not None
        assert registration.version == "1"
        assert host.registration_version == registration.version
    finally:
        store.close()


def test_authorize_worker_host_without_registration_uses_worker_factory(
    tmp_path, monkeypatch
):
    _local_collaboration(monkeypatch)
    store = SQLiteStore(str(tmp_path / "fallback-registration.db"))
    try:
        genesis, authority = _authority_world(store)
        worker = _CountingWorker("worker:fallback")
        actor_key, signer = _worker_identity(worker.worker_id)
        host = authorize_worker_host(worker, genesis, actor_key, signer, authority)
        registration = store.get_worker_registration(worker.worker_id)

        assert worker.registration_calls == 1
        assert host.registration_version == "1"
        assert registration is not None
        assert registration.version == "1"
    finally:
        store.close()


@pytest.mark.parametrize("enabled", [False, True])
def test_local_worker_host_keeps_disabled_and_external_registration_rejection(
    tmp_path, monkeypatch, enabled
):
    monkeypatch.chdir(tmp_path)
    _local_collaboration(monkeypatch)
    monkeypatch.setenv(
        "AIG_ACTOR_KEY_FILE", str(tmp_path / ".aig" / "identity" / "root.ed25519")
    )
    store = SQLiteStore(str(tmp_path / "external-registration.db"))
    worker_id = "worker:external-registration"
    try:
        ensure_local_domain(store)
        genesis = load_genesis(store)
        root_signer = load_actor_signer(actor_key_path())
        root_key = next(
            key for key in genesis.root_keys if key.public_key == root_signer.signer_id
        )
        external_signer = Ed25519Signer.from_private_key_hex("55" * 32)
        external_key = ActorKey(
            worker_id,
            "externally-managed-key",
            external_signer.kind,
            external_signer.signer_id,
            ("worker.submit",),
        )
        external = WorkerRegistration(
            worker_id,
            enabled=enabled,
            version="7",
            profile_id="external-managed-v7",
            actor_id=worker_id,
            key_id="externally-managed-key",
        )
        publisher = CandidatePublisher(store, store, genesis, root_key, root_signer)
        decision = publisher.publish(
            (
                actor_authorization_effect(external_key),
                worker_registration_effect(external),
            ),
            idempotency_key="external-worker-fixture",
        )
        assert decision.accepted
        before = tuple(record.id for _, record in store.scan_runtime_records())

        with pytest.raises(ValueError) as raised:
            ensure_local_worker_host(store, _CountingWorker(worker_id))

        if enabled:
            assert "not the canonical local signer" in str(raised.value)
        else:
            assert "no enabled local Worker registration" in str(raised.value)
        assert tuple(record.id for _, record in store.scan_runtime_records()) == before
        current = store.get_worker_registration(worker_id)
        assert current is not None
        assert current.version == "7"
        assert current.key_id == "externally-managed-key"
    finally:
        store.close()
