"""Focused read-efficiency checks for the public claim path."""

from __future__ import annotations

from aigineering.cli._candidate import commit_local_effects, require_accepted
from aigineering.core.control_plane import build_control_plane_contract
from aigineering.core.sqlite_store import SQLiteStore
from aigineering.local_identity import (
    ensure_local_domain,
    ensure_local_runtime_publishers,
    ensure_local_worker_host,
)
from aigineering.plugins.recovery import RecoveryDisposition
from aigineering.protocol.effect_builders import contract_declaration_effect
from aigineering.protocol.runtime_record import create_runtime_record
from aigineering.runtime import claim_next_package, process_expired_claims


class _Worker:
    worker_id = "worker:read-efficiency"

    def registration(self):
        from aigineering.core.worker_routing import WorkerRegistration

        return WorkerRegistration(
            self.worker_id,
            capabilities=("text.extract",),
            pools=("economy",),
        )

    def invoke(self, contract, disclosed_assets):
        del contract, disclosed_assets
        raise AssertionError("claim test must not invoke a Worker")


def _publish_contract(store, *, name: str, capability: str):
    contract = build_control_plane_contract(
        name=name,
        outputs=(f"{name}.result",),
        budget=1,
        worker_capabilities=(capability,),
        worker_pools=("economy",),
    )
    return require_accepted(
        commit_local_effects(
            store,
            (contract_declaration_effect(contract),),
            idempotency_key=f"claim-read:{contract.id}",
        )
    ).contract


def test_claim_routes_before_asset_and_projection_reads(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    store = SQLiteStore(str(tmp_path / "claims.db"))
    try:
        ensure_local_domain(store)
        worker = _Worker()
        host = ensure_local_worker_host(store, worker)
        eligible = _publish_contract(store, name="eligible", capability="text.extract")
        ineligible = _publish_contract(
            store, name="ineligible", capability="reasoning.deep"
        )
        assert eligible is not None and ineligible is not None

        counts = {"all_contracts": 0, "all_assets": 0}
        original_all_contracts = store.get_all_contracts
        original_all_assets = store.get_all_assets

        def counted_contracts():
            counts["all_contracts"] += 1
            return original_all_contracts()

        def counted_assets():
            counts["all_assets"] += 1
            return original_all_assets()

        store.get_all_contracts = counted_contracts
        store.get_all_assets = counted_assets

        assert (
            claim_next_package(
                store,
                worker_id=host.worker_id,
                contract_id=ineligible.id,
                claim_candidate=host.claim_candidate(
                    request_id="ineligible-target", contract_id=ineligible.id
                ),
            )
            is None
        )
        assert counts == {"all_contracts": 0, "all_assets": 0}

        claimed = claim_next_package(
            store,
            worker_id=host.worker_id,
            contract_id=eligible.id,
            claim_candidate=host.claim_candidate(
                request_id="eligible-target", contract_id=eligible.id
            ),
        )
        assert claimed is not None
        assert counts == {"all_contracts": 0, "all_assets": 0}
    finally:
        store.close()


def test_expiration_maintenance_reads_only_active_claims_and_typed_replay(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "aigineering.runtime_services.sync_runtime", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "aigineering.application.require_redis", lambda *a, **k: object()
    )
    monkeypatch.setattr(
        "aigineering.local_publication.require_collaboration", lambda: object()
    )
    monkeypatch.setattr(
        "aigineering.local_publication.sync_runtime", lambda *a, **k: None
    )
    store = SQLiteStore(str(tmp_path / "expiration.db"))
    try:
        ensure_local_domain(store)
        worker = _Worker()
        host = ensure_local_worker_host(store, worker)
        contract = _publish_contract(store, name="expired", capability="text.extract")
        publishers = ensure_local_runtime_publishers(store)
        recovery = build_control_plane_contract(
            name="expired-recovery",
            outputs=("expired-recovery.result",),
            budget=1,
            worker_capabilities=("text.extract",),
            worker_pools=("economy",),
        )
        recovery_publications = []

        def publish_recovery_once(*args, **kwargs):
            del args, kwargs
            decision = commit_local_effects(
                store,
                (contract_declaration_effect(recovery),),
                idempotency_key=f"expired-recovery:{recovery.id}",
            )
            recovery_publications.append(decision.accepted)
            require_accepted(decision)
            return RecoveryDisposition(recovery)

        monkeypatch.setattr(
            "aigineering.runtime._schedule_rejected_recovery", publish_recovery_once
        )
        claimed = claim_next_package(
            store, worker_id=host.worker_id, contract_id=contract.id, lease_seconds=600
        )
        assert claimed is not None

        # Make unrelated history large enough to expose any reintroduced full scan.
        for index in range(500):
            store.append_runtime_record(
                create_runtime_record("fixture.unrelated", {"index": index})
            )
        with store._conn:
            store._conn.execute(
                "UPDATE worker_claims SET lease_until = ? WHERE claim_id = ?",
                ("malformed-deadline", claimed.package.claim_id),
            )

        full_scans = []
        typed_scans = []
        original_scan = store.scan_runtime_records

        def guarded_scan(*, after_revision=0, through_revision=None, record_type=None):
            if record_type is None:
                full_scans.append((after_revision, through_revision))
            else:
                typed_scans.append(record_type)
            return original_scan(
                after_revision=after_revision,
                through_revision=through_revision,
                record_type=record_type,
            )

        active_reads = []
        original_active = store.get_active_claims

        def counted_active():
            active_reads.append(True)
            return original_active()

        def forbidden_all_contracts():
            raise AssertionError("expiration maintenance must not enumerate Contracts")

        store.scan_runtime_records = guarded_scan
        store.get_active_claims = counted_active
        store.get_all_contracts = forbidden_all_contracts

        active_plan = store._conn.execute(
            "EXPLAIN QUERY PLAN SELECT w.claim_id FROM worker_claims w "
            "INDEXED BY idx_worker_claims_one_active "
            "CROSS JOIN contracts c ON c.id = w.contract_id "
            "WHERE w.status = 'active' ORDER BY c.rowid"
        ).fetchall()
        assert any(
            "idx_worker_claims_one_active" in row["detail"] for row in active_plan
        )

        assert (
            claim_next_package(
                store, worker_id=host.worker_id, contract_id="task:unknown"
            )
            is None
        )
        assert store.get_claim(contract.id)["status"] == "expired"
        assert full_scans == []
        assert active_reads == [True]
        assert "claim.expired" not in typed_scans
        assert recovery_publications == []
        assert process_expired_claims(store, candidate_publishers=publishers) == [
            contract.id
        ]
        assert typed_scans.count("claim.expired") == 1
        assert process_expired_claims(store, candidate_publishers=publishers) == []
        assert active_reads == [True, True, True]
        assert not full_scans
        assert typed_scans.count("claim.expired") == 2
        assert recovery_publications == [True, True]
        assert store.get_contract_declaration_revision(recovery.id) is not None

        plan = store._conn.execute(
            "EXPLAIN QUERY PLAN SELECT record_id FROM runtime_records "
            "WHERE record_type = 'claim.granted' AND "
            "json_type(payload_json, '$.claim_id') = 'text' AND "
            "json_extract(payload_json, '$.claim_id') = ? "
            "ORDER BY revision DESC LIMIT 1",
            (claimed.package.claim_id,),
        ).fetchall()
        assert any(
            "idx_runtime_records_claim_grant_id" in row["detail"] for row in plan
        )
    finally:
        store.close()
