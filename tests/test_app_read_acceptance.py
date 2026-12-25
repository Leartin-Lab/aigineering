from conftest import candidate_runtime, hosted_worker

from aigineering.agent.mock import MockWorker
from aigineering.app import (
    OperatorPrincipal,
    Outcome,
    WorkerPrincipal,
    read_acceptance,
)
from aigineering.core.disclosure import compute_disclosure
from aigineering.protocol.identity import contract_from_fields
from aigineering.protocol.types import Asset
from aigineering.runtime import claim_next_package


def _contract(setup, name, *, inputs=(), labels=(), policy=None):
    contract = contract_from_fields(
        name=name,
        description="",
        inputs=inputs,
        outputs=("result",),
        activation="",
        budget=3,
        tool_scope=(),
        labels=labels,
        sensitive_input_policy=None,
        acceptance_policy=policy,
        origin="human",
    )
    return setup.accept_contract(contract)


def _worker_principal(store, setup, contract, worker_id):
    worker = MockWorker(worker_id=worker_id)
    host = hosted_worker(
        store,
        worker,
        genesis=setup.genesis,
        authority_key=setup.actor_key,
        authority_signer=setup.signer,
    )
    claimed = claim_next_package(
        store,
        worker_id=worker_id,
        contract_id=contract.id,
        claim_candidate=host.claim_candidate(
            request_id=f"acceptance-claim-{worker_id}",
            contract_id=contract.id,
        ),
    )
    assert claimed is not None
    return WorkerPrincipal(
        domain_id=setup.genesis.id,
        worker_id=worker_id,
        actor_id=host.actor_key.actor_id,
        key_id=host.actor_key.key_id,
        contract_id=contract.id,
        claim_id=claimed.package.claim_id,
        epoch=claimed.package.claim_epoch,
    )


def test_operator_acceptance_preserves_slot_proof_and_authoritative_revision(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    output = setup.accept_asset(
        Asset(id="", name="result", content="accepted output", promptable=True)
    )
    contract = _contract(setup, "operator acceptance")

    result = read_acceptance(
        temp_sqlite_store,
        contract.id,
        OperatorPrincipal(setup.genesis.id),
    )

    assert result.outcome is Outcome.COMMITTED
    assert result.revision == temp_sqlite_store.get_runtime_revision()
    assert "revision" not in result.data["acceptance"]
    slot = result.data["acceptance"]["outputs"][0]
    assert slot["output_name"] == "result"
    assert slot["status"] == "satisfied"
    assert slot["asset_id"] == output.id
    assert slot["status"] == "satisfied"
    assert [candidate["asset_id"] for candidate in slot["candidates"]] == [output.id]
    assert "evidence_asset_ids" in slot
    assert "rubric_asset_ids" in slot


def test_worker_acceptance_preserves_visible_pending_status_without_global_revision(
    temp_sqlite_store, monkeypatch
):
    setup = candidate_runtime(temp_sqlite_store)
    contract = _contract(
        setup,
        "worker acceptance",
        inputs=(),
        labels=("result",),
        policy={"mode": "independent", "policy_version": "v1"},
    )
    principal = _worker_principal(
        temp_sqlite_store, setup, contract, "acceptance-visible-worker"
    )
    output = setup.accept_asset(
        Asset(
            id="",
            name="result",
            content="sealed result body",
            promptable=True,
            disclosure_view="sealed",
        )
    )

    result = read_acceptance(temp_sqlite_store, contract.id, principal)
    disclosed = compute_disclosure(contract, temp_sqlite_store)
    slot = result.data["acceptance"]["outputs"][0]

    assert result.outcome is Outcome.COMMITTED
    assert result.revision is None
    assert "revision" not in result.data["acceptance"]
    assert "revision" not in result.as_dict()
    assert {asset.id for asset in disclosed} == {output.id}
    assert slot["asset_id"] is None
    assert slot["status"] == "pending"
    assert slot["next_action"] == "review_output"
    assert [candidate["asset_id"] for candidate in slot["candidates"]] == [output.id]
    assert "sealed result body" not in str(result.as_dict())
    assert all("content" not in candidate for candidate in slot["candidates"])
    assert slot["candidates"][0]["shape_matches"] is None
    assert slot["candidates"][0]["matches_requirements"] is None
    assert slot["candidates"][0]["eligible"] is None

    import aigineering.app.reads as app_reads

    original_read = app_reads.read_task_acceptance

    def with_content_predicates(store, contract_id):
        view = original_read(store, contract_id)
        slot = view["outputs"][0]
        candidate = slot["candidates"][0]
        candidate["shape_matches"] = True
        candidate["matches_requirements"] = True
        candidate["eligible"] = True
        candidate["status"] = "satisfied"
        slot["status"] = "satisfied"
        slot["asset_id"] = output.id
        slot["next_action"] = None
        return view

    monkeypatch.setattr(app_reads, "read_task_acceptance", with_content_predicates)
    scrubbed = read_acceptance(temp_sqlite_store, contract.id, principal)
    scrubbed_candidate = scrubbed.data["acceptance"]["outputs"][0]["candidates"][0]
    assert scrubbed_candidate["shape_matches"] is None
    assert scrubbed_candidate["matches_requirements"] is None
    assert scrubbed_candidate["eligible"] is None
    scrubbed_slot = scrubbed.data["acceptance"]["outputs"][0]
    assert scrubbed_slot["asset_id"] == output.id
    assert scrubbed_slot["status"] == "satisfied"
    assert scrubbed_slot["next_action"] is None


def test_sealed_candidate_content_predicates_are_indistinguishable_to_worker(
    temp_sqlite_store, monkeypatch
):
    import aigineering.app.reads as app_reads

    setup = candidate_runtime(temp_sqlite_store)
    contract = _contract(
        setup,
        "sealed shape probe",
        inputs=(),
        labels=("result",),
        policy={
            "mode": "independent",
            "policy_version": "v1",
            "output_shapes": {"result": "nonempty_string"},
        },
    )
    principal = _worker_principal(
        temp_sqlite_store, setup, contract, "sealed-shape-worker"
    )
    asset = setup.accept_asset(
        Asset(
            id="",
            name="result",
            content="sealed body",
            promptable=True,
            disclosure_view="sealed",
        )
    )

    status = {"candidate": "pending"}
    original_read = app_reads.read_task_acceptance

    def candidate_view(store, contract_id):
        view = original_read(store, contract_id)
        slot = view["outputs"][0]
        slot["candidates"][0]["status"] = status["candidate"]
        slot["status"] = status["candidate"]
        slot["next_action"] = (
            "review_output" if status["candidate"] == "pending" else "publish_output"
        )
        return view

    monkeypatch.setattr(app_reads, "read_task_acceptance", candidate_view)
    pending = read_acceptance(temp_sqlite_store, contract.id, principal)
    status["candidate"] = "ineligible"
    ineligible = read_acceptance(temp_sqlite_store, contract.id, principal)

    assert asset.id in {
        item.id for item in compute_disclosure(contract, temp_sqlite_store)
    }
    assert pending.outcome is Outcome.COMMITTED
    assert pending.as_dict() == ineligible.as_dict()
    slot = pending.data["acceptance"]["outputs"][0]
    assert slot["status"] == "pending"
    assert slot["next_action"] == "review_output"
    assert slot["candidates"][0]["status"] == "pending"


def test_worker_acceptance_filters_out_of_scope_candidates_and_evidence(
    temp_sqlite_store, monkeypatch
):
    setup = candidate_runtime(temp_sqlite_store)
    visible_input = setup.accept_asset(
        Asset(
            id="",
            name="visible-input",
            content="visible input",
            promptable=True,
        )
    )
    hidden_output = setup.accept_asset(
        Asset(
            id="",
            name="result",
            content="private output",
            promptable=True,
            disclosure_view="sealed",
        )
    )
    hidden_evidence = setup.accept_asset(
        Asset(
            id="",
            name="hidden-evidence",
            content="private evidence",
            promptable=True,
            disclosure_view="sealed",
        )
    )
    hidden_rubric = setup.accept_asset(
        Asset(
            id="",
            name="hidden-rubric",
            content="private rubric",
            promptable=True,
            disclosure_view="sealed",
        )
    )
    contract = _contract(
        setup,
        "filtered acceptance",
        inputs=("visible-input",),
        policy={
            "mode": "independent",
            "policy_version": "v1",
            "evidence_asset_ids": [hidden_evidence.id],
            "rubric_asset_ids": [hidden_rubric.id],
            "verifier_capabilities": ["review"],
        },
    )
    principal = _worker_principal(
        temp_sqlite_store, setup, contract, "acceptance-filter-worker"
    )

    result = read_acceptance(temp_sqlite_store, contract.id, principal)
    slot = result.data["acceptance"]["outputs"][0]
    disclosed_ids = {
        asset.id for asset in compute_disclosure(contract, temp_sqlite_store)
    }

    assert result.outcome is Outcome.COMMITTED
    assert disclosed_ids == {visible_input.id}
    assert slot["status"] == "missing"
    assert slot["asset_id"] is None
    assert slot["candidates"] == []
    assert slot["next_action"] == "publish_output"
    assert slot["evidence_asset_ids"] == []
    assert slot["rubric_asset_ids"] == []
    for hidden_id in (hidden_output.id, hidden_evidence.id, hidden_rubric.id):
        assert hidden_id not in str(result.as_dict())
    for private_value in ("private output", "private evidence", "private rubric"):
        assert private_value not in str(result.as_dict())

    import aigineering.app.reads as app_reads

    def no_candidate_view(store, contract_id):
        return {
            "contract_id": contract_id,
            "domain_id": setup.genesis.id,
            "root_contract_id": contract_id,
            "revision": store.get_runtime_revision(),
            "mode": "independent",
            "outputs": [
                {
                    "output_name": "result",
                    "status": "missing",
                    "asset_id": None,
                    "policy_id": None,
                    "evidence_asset_ids": [],
                    "rubric_asset_ids": [],
                    "verifier_capabilities": ["review"],
                    "candidates": [],
                    "next_action": "publish_output",
                }
            ],
        }

    monkeypatch.setattr(app_reads, "read_task_acceptance", no_candidate_view)
    absent = read_acceptance(temp_sqlite_store, contract.id, principal)
    monkeypatch.undo()

    absent_slot = absent.data["acceptance"]["outputs"][0]
    assert (
        slot["status"],
        slot["next_action"],
        slot["asset_id"],
        slot["candidates"],
    ) == (
        absent_slot["status"],
        absent_slot["next_action"],
        absent_slot["asset_id"],
        absent_slot["candidates"],
    )


def test_acceptance_rejects_non_bound_and_invalid_worker_claim_without_distinction(
    temp_sqlite_store,
):
    setup = candidate_runtime(temp_sqlite_store)
    contract = _contract(setup, "bound acceptance")
    other = _contract(setup, "other acceptance")
    principal = _worker_principal(
        temp_sqlite_store, setup, contract, "acceptance-binding-worker"
    )

    non_bound = read_acceptance(temp_sqlite_store, other.id, principal)
    invalid_claim = read_acceptance(
        temp_sqlite_store,
        contract.id,
        WorkerPrincipal(
            domain_id=principal.domain_id,
            worker_id=principal.worker_id,
            actor_id=principal.actor_id,
            key_id=principal.key_id,
            contract_id=principal.contract_id,
            claim_id=principal.claim_id,
            epoch=principal.epoch + 1,
        ),
    )

    assert non_bound.outcome is Outcome.AUTH_REJECTED
    assert non_bound.as_dict() == invalid_claim.as_dict()


def test_acceptance_missing_contract_and_damaged_proof_are_safe_business_errors(
    temp_sqlite_store, monkeypatch
):
    import aigineering.app.reads as app_reads

    setup = candidate_runtime(temp_sqlite_store)
    contract = _contract(setup, "damaged acceptance proof")
    operator = OperatorPrincipal(setup.genesis.id)
    worker = _worker_principal(
        temp_sqlite_store, setup, contract, "damaged-acceptance-worker"
    )
    missing = read_acceptance(temp_sqlite_store, "missing-contract", operator)

    def damaged_proof(_store, _contract_id):
        raise ValueError("private publication witness detail")

    monkeypatch.setattr(app_reads, "read_task_acceptance", damaged_proof)
    damaged = read_acceptance(temp_sqlite_store, contract.id, operator)
    worker_damaged = read_acceptance(temp_sqlite_store, contract.id, worker)
    worker_forbidden = read_acceptance(
        temp_sqlite_store,
        contract.id,
        WorkerPrincipal(
            domain_id=worker.domain_id,
            worker_id=worker.worker_id,
            actor_id=worker.actor_id,
            key_id=worker.key_id,
            contract_id=worker.contract_id,
            claim_id=worker.claim_id,
            epoch=worker.epoch + 1,
        ),
    )

    assert missing.outcome is Outcome.BUSINESS_FAILURE
    assert missing.error_code == "contract_not_found"
    assert damaged.outcome is Outcome.BUSINESS_FAILURE
    assert damaged.error_code == "acceptance_unavailable"
    assert "private publication witness detail" not in str(damaged.as_dict())
    assert worker_damaged.outcome is Outcome.AUTH_REJECTED
    assert worker_damaged.as_dict() == worker_forbidden.as_dict()
