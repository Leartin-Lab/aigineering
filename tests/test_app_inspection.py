"""Behavior tests for read_asset_trace, read_task_lineage, and read_task_views."""

from __future__ import annotations

from dataclasses import replace

from conftest import candidate_runtime

from aigineering.app import (
    OperatorPrincipal,
    Outcome,
    WorkerPrincipal,
    publish_asset,
    publish_contract,
    read_asset_trace,
    read_task_lineage,
    read_task_views,
)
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


def _setup_workspace(store):
    setup = candidate_runtime(store)
    disclosed = Asset(
        id="",
        name="visible-input",
        content="public input text",
        promptable=True,
    )
    hidden = Asset(
        id="",
        name="secret-doc",
        content="TOP-SECRET-SEALED-CONTENT",
        promptable=True,
        disclosure_view="sealed",
    )
    disclosed_res = publish_asset(
        store, _candidate(setup, (asset_proposal_effect(disclosed),), "pub:visible")
    )
    hidden_res = publish_asset(
        store, _candidate(setup, (asset_proposal_effect(hidden),), "pub:hidden")
    )
    assert disclosed_res.outcome is Outcome.COMMITTED
    assert hidden_res.outcome is Outcome.COMMITTED
    disclosed_id = disclosed_res.identifiers["asset_ids"][0]
    hidden_id = hidden_res.identifiers["asset_ids"][0]

    parent = Contract(id="", name="parent-task", outputs=("parent-out",), budget=6)
    parent = replace(parent, id=contract_identity_v3(parent))
    child = Contract(
        id="",
        name="child-task",
        inputs=("visible-input",),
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
    worker_id = "worker:inspect"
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
    return setup, op, worker, parent, child, disclosed_id, hidden_id


def test_read_asset_trace_operator_and_worker_scoping(temp_sqlite_store):
    _setup, op, worker, parent, child, disclosed_id, hidden_id = _setup_workspace(
        temp_sqlite_store
    )

    op_res = read_asset_trace(temp_sqlite_store, disclosed_id, op)
    assert op_res.outcome is Outcome.COMMITTED
    assert op_res.revision is not None
    assert "revision" not in op_res.data["trace"]
    assert op_res.data["trace"]["asset_id"] == disclosed_id

    op_hidden = read_asset_trace(temp_sqlite_store, hidden_id, op)
    assert op_hidden.outcome is Outcome.COMMITTED
    assert "TOP-SECRET-SEALED-CONTENT" not in str(op_hidden.as_dict())

    op_missing = read_asset_trace(temp_sqlite_store, "asset:missing", op)
    assert op_missing.outcome is Outcome.BUSINESS_FAILURE
    assert op_missing.error_code == "asset_not_found"

    w_res = read_asset_trace(temp_sqlite_store, disclosed_id, worker)
    assert w_res.outcome is Outcome.COMMITTED
    assert w_res.revision is None
    assert "revision" not in w_res.as_dict()
    assert w_res.data["trace"]["asset_id"] == disclosed_id

    # Hidden asset and missing asset are indistinguishable for Worker.
    w_hidden = read_asset_trace(temp_sqlite_store, hidden_id, worker)
    w_missing = read_asset_trace(temp_sqlite_store, "asset:missing", worker)
    assert w_hidden.outcome is Outcome.AUTH_REJECTED
    assert w_hidden.as_dict() == w_missing.as_dict()

    # Cross-contract trace request is forbidden for Worker.
    assert (
        read_asset_trace(
            temp_sqlite_store, disclosed_id, worker, contract_id=parent.id
        ).outcome
        is Outcome.AUTH_REJECTED
    )
    # Non-output input asset is not an acceptance candidate for child.id.
    assert (
        read_asset_trace(
            temp_sqlite_store, disclosed_id, worker, contract_id=child.id
        ).outcome
        is Outcome.AUTH_REJECTED
    )


def test_read_task_lineage_isolates_worker_to_claimed_contract(temp_sqlite_store):
    _setup, op, worker, parent, child, _disclosed_id, _hidden_id = _setup_workspace(
        temp_sqlite_store
    )

    op_res = read_task_lineage(temp_sqlite_store, child.id, op)
    assert op_res.outcome is Outcome.COMMITTED
    assert op_res.revision is not None
    assert "revision" not in op_res.data["lineage"]
    assert parent.id in op_res.data["lineage"]["contract_ids"]
    assert child.id in op_res.data["lineage"]["contract_ids"]

    op_missing = read_task_lineage(temp_sqlite_store, "task:missing", op)
    assert op_missing.outcome is Outcome.BUSINESS_FAILURE
    assert op_missing.error_code == "contract_not_found"

    w_res = read_task_lineage(temp_sqlite_store, child.id, worker)
    assert w_res.outcome is Outcome.COMMITTED
    assert w_res.revision is None
    assert "revision" not in w_res.as_dict()
    assert w_res.data["lineage"]["contract_ids"] == [child.id]
    assert w_res.data["lineage"]["edges"] == []
    assert parent.id not in str(w_res.as_dict())

    assert (
        read_task_lineage(temp_sqlite_store, parent.id, worker).outcome
        is Outcome.AUTH_REJECTED
    )


def test_read_task_views_scopes_worker_and_blocks_integrity_check(temp_sqlite_store):
    _setup, op, worker, parent, child, _disclosed_id, _hidden_id = _setup_workspace(
        temp_sqlite_store
    )

    op_res = read_task_views(temp_sqlite_store, child.id, op)
    assert op_res.outcome is Outcome.COMMITTED
    assert op_res.revision is not None
    assert op_res.data["view"]["contract_id"] == child.id

    op_missing = read_task_views(temp_sqlite_store, "task:missing", op)
    assert op_missing.outcome is Outcome.BUSINESS_FAILURE
    assert op_missing.error_code == "contract_not_found"

    w_res = read_task_views(temp_sqlite_store, child.id, worker)
    assert w_res.outcome is Outcome.COMMITTED
    assert w_res.revision is None
    assert "revision" not in w_res.as_dict()
    assert w_res.data["view"]["contract_id"] == child.id
    assert w_res.data["view"]["rejections"] == []
    assert w_res.data["view"]["recoveries"] == []
    assert w_res.data["view"]["silent_failure_risks"] == []

    # Worker cannot request integrity audit or inspect parent contract.
    assert (
        read_task_views(
            temp_sqlite_store, child.id, worker, check_integrity=True
        ).outcome
        is Outcome.AUTH_REJECTED
    )
    assert (
        read_task_views(temp_sqlite_store, parent.id, worker).outcome
        is Outcome.AUTH_REJECTED
    )


def _assert_no_forbidden_keys(payload, forbidden=("revision", "watermark")):
    if isinstance(payload, dict):
        for key, value in payload.items():
            assert key not in forbidden, f"forbidden key {key!r} leaked"
            _assert_no_forbidden_keys(value, forbidden)
    elif isinstance(payload, (list, tuple)):
        for item in payload:
            _assert_no_forbidden_keys(item, forbidden)


def test_inspection_recursive_no_revision_and_worker_allowlist_sanitization(
    temp_sqlite_store,
):
    import aigineering.app.inspection as insp
    from aigineering.protocol.types import Asset as _Asset

    _setup, op, worker, parent, child, disclosed_id, hidden_id = _setup_workspace(
        temp_sqlite_store
    )

    # 1. Nested revision/watermark keys are stripped recursively for Workers.
    w_trace = read_asset_trace(temp_sqlite_store, disclosed_id, worker)
    w_lineage = read_task_lineage(temp_sqlite_store, child.id, worker)
    w_view = read_task_views(temp_sqlite_store, child.id, worker)
    _assert_no_forbidden_keys(w_trace.as_dict())
    _assert_no_forbidden_keys(w_lineage.as_dict())
    _assert_no_forbidden_keys(w_view.as_dict())

    # 2. Cross-contract producer, sealed acceptance booleans, and sealed slice
    # validity are scrubbed by the strict allowlist.
    sealed_asset = _Asset(
        id="asset:sealed-check",
        name="sealed-out",
        content="NEVER-LEAK",
        promptable=True,
        disclosure_view="sealed",
    )
    scoped_trace = insp._scope_trace_to_worker(
        {
            "asset_id": sealed_asset.id,
            "name": sealed_asset.name,
            "producer": {
                "actor_id": "actor:other",
                "candidate_id": "cand:other",
                "contract_id": parent.id,
                "claim_id": "lease:other",
                "package_id": "pkg:other",
                "package_status": "verified",
                "disclosed_assets": [{"asset_id": hidden_id}],
            },
            "artifact": {
                "kind": "report",
                "parents": [hidden_id],
                "verification": "ok",
            },
            "slices": [
                {
                    "source_asset_id": sealed_asset.id,
                    "replacement_asset_id": disclosed_id,
                    "range_spec": "lines:1-1",
                    "valid": True,
                }
            ],
            "acceptance": {
                "contract_id": child.id,
                "root_contract_id": parent.id,
                "producer_contract_id": parent.id,
                "producer_root_contract_id": parent.id,
                "producer_domain_id": "domain:other",
                "cross_root": True,
                "mode": "mechanical",
                "asset_id": sealed_asset.id,
                "selected": True,
                "status": "satisfied",
                "shape_matches": True,
                "matches_requirements": True,
                "eligible": True,
                "evidence_asset_ids": [hidden_id, disclosed_id],
                "rubric_asset_ids": [hidden_id],
                "reviews": [
                    {
                        "attestation_id": "att:1",
                        "verdict": "accept",
                        "reviewer": {
                            "actor_id": "actor:reviewer",
                            "candidate_id": "cand:rev",
                            "contract_id": parent.id,
                            "package_status": "verified",
                        },
                    }
                ],
            },
            "semantic_support": "not_evaluated",
        },
        contract_id=child.id,
        disclosed_assets={
            sealed_asset.id: sealed_asset,
            disclosed_id: temp_sqlite_store.get_asset(disclosed_id),
        },
    )
    assert scoped_trace["producer"] == {
        "contract_id": None,
        "claim_id": None,
        "package_id": None,
        "package_status": "out_of_scope",
        "disclosed_assets": [],
    }
    assert scoped_trace["artifact"] == {"verification": "unavailable"}
    assert scoped_trace["slices"] == []
    acc = scoped_trace["acceptance"]
    for leaked in (
        "root_contract_id",
        "producer_contract_id",
        "producer_root_contract_id",
        "producer_domain_id",
        "cross_root",
        "status",
        "shape_matches",
        "matches_requirements",
        "eligible",
    ):
        assert leaked not in acc
    assert acc["evidence_asset_ids"] == [disclosed_id]
    assert acc["rubric_asset_ids"] == []
    assert acc["reviews"][0]["reviewer"]["package_status"] == "out_of_scope"
    assert "actor:reviewer" not in str(scoped_trace)

    # 3. Lineage drops nested revision/watermark, diagnostics, and global issues.
    scoped_lin = insp._scope_lineage_to_worker(
        {
            "selected_contract_id": child.id,
            "domain_id": "d",
            "covered_relations": ["containment"],
            "contract_ids": [parent.id, child.id],
            "contracts": [
                {
                    "contract_id": child.id,
                    "parent_id": parent.id,
                    "name": "child",
                    "origin": "human",
                    "task": {
                        "contract_id": child.id,
                        "qualification_pending_outputs": {
                            "hidden": hidden_id,
                            "visible": disclosed_id,
                        },
                        "failure_details": [
                            {
                                "contract_id": child.id,
                                "status": "failed",
                                "category": "worker",
                                "related_tool_failures": [
                                    {"source_contract_id": parent.id}
                                ],
                                "observation_asset_ids": [hidden_id],
                            }
                        ],
                        "historical_assignment": {"worker_id": "other"},
                        "token_usage": [{"secret": 1}],
                        "rejection_count": 5,
                        "projection_hash": "leak",
                    },
                }
            ],
            "source_diagnostics": [
                {"contract_id": child.id, "schedule_records": [{"revision": 99}]}
            ],
            "issues": [
                {"code": "duplicate_runtime_record_id", "record_id": "r1"},
                {
                    "code": "containment_parent_unverified",
                    "parent_contract_id": parent.id,
                },
            ],
        },
        contract_id=child.id,
        disclosed_ids=frozenset({disclosed_id}),
    )
    _assert_no_forbidden_keys(scoped_lin)
    assert scoped_lin["source_diagnostics"] == []
    assert scoped_lin["issues"] == []
    assert parent.id not in str(scoped_lin)
    assert hidden_id not in str(scoped_lin)
    task = scoped_lin["contracts"][0]["task"]
    assert task["qualification_pending_outputs"] == {"visible": disclosed_id}
    assert task["failure_details"] == [
        {"contract_id": child.id, "status": "failed", "category": "worker"}
    ]
    assert task["historical_assignment"] is None
    assert task["token_usage"] == []
    assert task["rejection_count"] == 0
    assert "projection_hash" not in task

    # 4. Operator trace with missing contract_id returns contract_not_found.
    missing_contract = read_asset_trace(
        temp_sqlite_store, disclosed_id, op, contract_id="task:does-not-exist"
    )
    assert missing_contract.outcome is Outcome.BUSINESS_FAILURE
    assert missing_contract.error_code == "contract_not_found"

    # 5. Operator check_integrity=True checks consistency cleanly.
    checked = read_task_views(temp_sqlite_store, child.id, op, check_integrity=True)
    assert checked.outcome is Outcome.COMMITTED
    assert checked.data["view"]["integrity"]["consistent"] is True
