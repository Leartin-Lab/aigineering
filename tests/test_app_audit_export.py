"""Behavior tests for audit_workspace, read_diagnostics, export_workspace, export_task."""

from __future__ import annotations

from dataclasses import replace

from conftest import candidate_runtime

from aigineering.app import (
    OperatorPrincipal,
    Outcome,
    WorkerPrincipal,
    audit_workspace,
    export_task,
    export_workspace,
    publish_asset,
    publish_contract,
    read_diagnostics,
)
from aigineering.core.disclosure import REDACTED_CONTENT
from aigineering.core.ids import contract_identity_v3
from aigineering.core.signing import Ed25519Signer
from aigineering.core.worker_routing import WorkerRegistration
from aigineering.protocol.candidate import ActorKey, create_candidate_proposal
from aigineering.protocol.effect_builders import (
    asset_proposal_effect,
    contract_declaration_effect,
)
from aigineering.protocol.types import Asset, Contract


def _candidate(setup, effects, key: str, *, causal_parents=()):
    return create_candidate_proposal(
        domain_id=setup.genesis.id,
        actor_id=setup.actor_key.actor_id,
        key_id=setup.actor_key.key_id,
        effects=tuple(effects),
        signer=setup.signer,
        idempotency_key=key,
        causal_parents=tuple(causal_parents),
    )


def _setup(store):
    setup = candidate_runtime(store)
    public = Asset(
        id="",
        name="public-input",
        content="ordinary public input",
        promptable=True,
    )
    sealed = Asset(
        id="",
        name="sealed-input",
        content="DO-NOT-EXPORT-SEALED-SECRET",
        promptable=True,
        disclosure_view="sealed",
    )
    assert (
        publish_asset(
            store, _candidate(setup, (asset_proposal_effect(public),), "pub:public")
        ).outcome
        is Outcome.COMMITTED
    )
    assert (
        publish_asset(
            store, _candidate(setup, (asset_proposal_effect(sealed),), "pub:sealed")
        ).outcome
        is Outcome.COMMITTED
    )
    parent = Contract(id="", name="root-ae", outputs=("out",), budget=6)
    parent = replace(parent, id=contract_identity_v3(parent))
    child = Contract(
        id="",
        name="child-ae",
        inputs=("public-input", "sealed-input"),
        outputs=("result",),
        budget=2,
        parent_id=parent.id,
        worker_capabilities=("research",),
    )
    child = replace(child, id=contract_identity_v3(child))
    assert (
        publish_contract(
            store, _candidate(setup, (contract_declaration_effect(parent),), "pub:p")
        ).outcome
        is Outcome.COMMITTED
    )
    assert (
        publish_contract(
            store,
            _candidate(
                setup,
                (contract_declaration_effect(child),),
                "pub:c",
                causal_parents=(parent.id,),
            ),
        ).outcome
        is Outcome.COMMITTED
    )
    signer = Ed25519Signer()
    worker_id = "worker:ae"
    key = ActorKey(
        actor_id=worker_id,
        key_id=f"key:{worker_id}",
        kind=signer.kind,
        public_key=signer.signer_id,
        capabilities=("asset.propose", "worker.submit"),
    )
    setup.authorize_actor(key)
    store.register_worker(
        WorkerRegistration(
            worker_id=worker_id,
            actor_id=key.actor_id,
            key_id=key.key_id,
            enabled=True,
            capabilities=("research",),
            pools=("default",),
            version=1,
            capacity=2,
        )
    )
    from aigineering.runtime import claim_next_package

    claimed = claim_next_package(
        store, worker_id=worker_id, contract_id=child.id, lease_seconds=60
    )
    assert claimed is not None
    worker = WorkerPrincipal(
        domain_id=setup.genesis.id,
        worker_id=worker_id,
        actor_id=key.actor_id,
        key_id=key.key_id,
        contract_id=child.id,
        claim_id=claimed.package.claim_id,
        epoch=claimed.package.claim_epoch,
    )
    op = OperatorPrincipal(domain_id=setup.genesis.id)
    return setup, op, worker, parent, child, claimed.package


def test_audit_workspace_is_operator_only_and_leaves_db_unchanged(temp_sqlite_store):
    _setup_ctx, op, worker, _parent, _child, _pkg = _setup(temp_sqlite_store)

    res = audit_workspace(temp_sqlite_store, op)
    assert res.outcome is Outcome.COMMITTED
    assert res.revision is not None
    assert res.data["report"]["consistent"] is True
    assert res.data["revision_unchanged"] is True
    assert res.data["db_unchanged"] is True
    assert res.data["db_unchanged_scope"] == "main_db_and_wal_sidecar"
    assert res.data["db_sha256_before"] == res.data["db_sha256_after"]
    assert res.data["wal_sha256_before"] == res.data["wal_sha256_after"]

    assert audit_workspace(temp_sqlite_store, worker).outcome is Outcome.AUTH_REJECTED
    assert (
        audit_workspace(
            temp_sqlite_store, OperatorPrincipal(domain_id="domain:other")
        ).outcome
        is Outcome.AUTH_REJECTED
    )


def test_read_diagnostics_operator_only_and_error_mapped(temp_sqlite_store):
    _setup_ctx, op, worker, _parent, child, pkg = _setup(temp_sqlite_store)

    res = read_diagnostics(temp_sqlite_store, child.id, pkg.claim_id, op)
    assert res.outcome is Outcome.COMMITTED
    assert res.revision is not None
    assert "revision" not in res.data["diagnostics"]
    assert res.data["diagnostics"]["contract_id"] == child.id
    assert res.data["diagnostics"]["claim_id"] == pkg.claim_id

    bad_claim = read_diagnostics(temp_sqlite_store, child.id, "invalid", op)
    assert bad_claim.outcome is Outcome.BUSINESS_FAILURE
    assert bad_claim.error_code == "invalid_claim_id"

    bad_cursor = read_diagnostics(
        temp_sqlite_store, child.id, pkg.claim_id, op, cursor=123
    )
    assert bad_cursor.outcome is Outcome.BUSINESS_FAILURE
    assert bad_cursor.error_code == "invalid_cursor"

    assert (
        read_diagnostics(
            temp_sqlite_store,
            child.id,
            pkg.claim_id,
            OperatorPrincipal(domain_id="domain:other"),
        ).outcome
        is Outcome.AUTH_REJECTED
    )

    assert (
        read_diagnostics(temp_sqlite_store, child.id, pkg.claim_id, worker).outcome
        is Outcome.AUTH_REJECTED
    )


def test_export_workspace_and_task_redact_sealed_and_reject_worker(temp_sqlite_store):
    _setup_ctx, op, worker, _parent, child, _pkg = _setup(temp_sqlite_store)

    ws = export_workspace(temp_sqlite_store, op)
    assert ws.outcome is Outcome.COMMITTED
    assert ws.revision is not None
    assert ws.data["digest"]
    assert "DO-NOT-EXPORT-SEALED-SECRET" not in str(ws.as_dict())
    sealed_assets = [
        item for item in ws.data["export"]["assets"] if item["name"] == "sealed-input"
    ]
    assert len(sealed_assets) == 1
    assert sealed_assets[0]["content"] == REDACTED_CONTENT
    # Repeat export in unchanged snapshot yields deterministic digest.
    ws_again = export_workspace(temp_sqlite_store, op)
    assert ws_again.data["digest"] == ws.data["digest"]

    task_res = export_task(temp_sqlite_store, child.id, op)
    assert task_res.outcome is Outcome.COMMITTED
    assert task_res.revision is not None
    assert task_res.data["digest"]
    assert "DO-NOT-EXPORT-SEALED-SECRET" not in str(task_res.as_dict())
    assert task_res.data["export"]["contract"]["id"] == child.id

    missing = export_task(temp_sqlite_store, "task:missing", op)
    assert missing.outcome is Outcome.BUSINESS_FAILURE
    assert missing.error_code == "contract_not_found"

    assert export_workspace(temp_sqlite_store, worker).outcome is Outcome.AUTH_REJECTED
    assert (
        export_task(temp_sqlite_store, child.id, worker).outcome
        is Outcome.AUTH_REJECTED
    )


def test_export_redacts_non_promptable_and_wal_drift_marks_audit_changed(
    temp_sqlite_store, monkeypatch
):
    import aigineering.app.audit_export as ae

    setup, op, _worker, _parent, _child, _pkg = _setup(temp_sqlite_store)
    internal = Asset(
        id="",
        name="internal-attachment",
        content="INTERNAL-NON-PROMPTABLE-BODY",
        promptable=False,
    )
    assert (
        publish_asset(
            temp_sqlite_store,
            _candidate(setup, (asset_proposal_effect(internal),), "pub:internal"),
        ).outcome
        is Outcome.COMMITTED
    )

    ws = export_workspace(temp_sqlite_store, op)
    assert ws.outcome is Outcome.COMMITTED
    assert "INTERNAL-NON-PROMPTABLE-BODY" not in str(ws.as_dict())
    exported_internal = next(
        item
        for item in ws.data["export"]["assets"]
        if item["name"] == "internal-attachment"
    )
    assert exported_internal["content"] == REDACTED_CONTENT

    # Simulate a WAL-sidecar mutation during audit without changing main db file.
    wal_path = ae._wal_sidecar_path(ae._sqlite_file_path(temp_sqlite_store))
    orig_sha = ae._file_sha256
    calls = {"wal": 0}

    def _mutating_sha(path):
        if path == wal_path:
            calls["wal"] += 1
            return "wal-before" if calls["wal"] == 1 else "wal-after"
        return orig_sha(path)

    monkeypatch.setattr(ae, "_file_sha256", _mutating_sha)
    if not wal_path.is_file():
        wal_path.write_bytes(b"wal")
    audited = audit_workspace(temp_sqlite_store, op)
    assert audited.outcome is Outcome.COMMITTED
    assert audited.data["db_unchanged"] is False
    assert audited.data["wal_sha256_before"] == "wal-before"
    assert audited.data["wal_sha256_after"] == "wal-after"
