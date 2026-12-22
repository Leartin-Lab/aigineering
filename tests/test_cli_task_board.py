"""Deterministic task-board CLI coverage over signed committed fixtures."""

from __future__ import annotations

import json
from copy import copy
from dataclasses import replace
from inspect import unwrap
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from aigineering.cli import task_board as board
from aigineering.core.control_plane import (
    build_control_plane_asset,
    build_control_plane_contract,
)
from aigineering.core.acceptance import acceptance_policy_id
from aigineering.core.commitment import CandidateCommitter
from aigineering.core.domain import initialize_genesis
from aigineering.core.signing import Ed25519Signer
from aigineering.core.sqlite_store import SQLiteStore
from aigineering.core.worker_routing import WorkerRegistration
from aigineering.protocol.candidate import (
    ActorKey,
    create_candidate_proposal,
    create_genesis_manifest,
)
from aigineering.core.output_satisfaction import selected_output_assets
from aigineering.protocol.runtime_record import create_runtime_record
from aigineering.task_views import project_task_status
from aigineering.task_view_query import load_task_view_query_context
from aigineering.protocol.effect_builders import (
    asset_attestation_effect,
    asset_proposal_effect,
    contract_declaration_effect,
    worker_registration_effect,
)
from aigineering.protocol.types import Candidate
from aigineering.runtime import claim_next_package, execute_claimed_package
from aigineering.agent.worker import WorkerHost
from aigineering.runtime_services import RedisSyncPending
from conftest import candidate_runtime


class _Projection:
    def __init__(self, store):
        self.store = store

    def get_all_contracts(self):
        return self.store.get_all_contracts()

    def get_contract(self, contract_id):
        return self.store.get_contract(contract_id)


class _Collaboration:
    def __init__(self):
        self.sync_count = 0

    def sync(self):
        self.sync_count += 1


def _candidate(genesis, actor_id, key_id, signer, effect, nonce):
    return create_candidate_proposal(
        domain_id=genesis.id,
        actor_id=actor_id,
        key_id=key_id,
        effects=(effect,),
        signer=signer,
        idempotency_key=nonce,
    )


def _cli_group():
    import click

    group = click.Group("task")
    board.register_task_board_commands(group)
    # ``protect_commands`` may wrap the module-level Commands when the main CLI
    # is imported. These tests exercise the leaf callback contract directly,
    # so use local shallow copies and unwrap only the copies.
    group.commands = {
        name: _unwrapped_command(command) for name, command in group.commands.items()
    }
    return group


def _unwrapped_command(command):
    local = copy(command)
    local.callback = unwrap(local.callback)
    return local


def _signed_fixture(
    tmp_path,
    monkeypatch,
    *,
    output_content=None,
    promptable=True,
    legacy_output_semantics=False,
):
    db_path = tmp_path / "board.sqlite"
    setup = SQLiteStore(db_path=str(db_path))
    publisher = candidate_runtime(setup)
    parent = publisher.accept_contract(
        build_control_plane_contract(
            outputs=("result",), name="research", description="Find evidence."
        )
    )
    child = publisher.accept_contract(
        build_control_plane_contract(
            name="write report",
            description="Write a report.",
            outputs=("report",),
            budget=3,
            **(
                {"acceptance_policy": {"mode": "mechanical"}}
                if legacy_output_semantics
                else {}
            ),
        )
    )
    if output_content is not None:
        publisher.accept_asset(
            build_control_plane_asset(
                name="report", content=output_content, promptable=promptable
            )
        )
    setup.close()

    services = _attach_cli(monkeypatch, db_path)

    def open_store():
        return SQLiteStore(db_path=str(db_path))

    return parent, child, services, open_store


def _attach_cli(monkeypatch, db_path):
    services = []

    def open_store():
        return SQLiteStore(db_path=str(db_path))

    def collaboration(store):
        service = _Collaboration()
        services.append(service)
        return service

    monkeypatch.setattr(board, "_persistent_snapshot", open_store)
    monkeypatch.setattr(board, "persistent_store", open_store)
    monkeypatch.setattr(board, "require_collaboration", lambda: None)
    monkeypatch.setattr(board, "collaboration_service", collaboration)
    monkeypatch.setattr(board, "query_projection", lambda store: _Projection(store))
    return services


def _invoke(args):
    return CliRunner().invoke(_cli_group(), args)


def test_list_board_stats_and_show_use_signed_committed_facts(tmp_path, monkeypatch):
    root, child, services, _open_store = _signed_fixture(tmp_path, monkeypatch)

    listed = _invoke(["list", "--root", root.id, "--json"])
    assert listed.exit_code == 0, listed.output
    envelope = json.loads(listed.output)
    assert envelope["ok"] is True
    assert [item["contract_id"] for item in envelope["data"]["tasks"]] == [root.id]
    assert envelope["revision"] > 0

    board_result = _invoke(["board", "--json"])
    assert board_result.exit_code == 0, board_result.output
    assert json.loads(board_result.output)["data"]["total"] == 2
    assert all(
        "priority" not in row and "assignment" not in row
        for rows in json.loads(board_result.output)["data"]["columns"].values()
        for row in rows
    )

    stats = _invoke(["stats", "--json"])
    assert stats.exit_code == 0, stats.output
    assert json.loads(stats.output)["data"]["total"] == 2

    shown = _invoke(["show", child.id, "--json"])
    assert shown.exit_code == 0, shown.output
    data = json.loads(shown.output)["data"]
    assert data["contract"]["contract_id"] == child.id
    assert data["task"]["output_semantics"].startswith(
        "task-view asset-name assertions"
    )
    assert "children" in data and "recovery_contract_ids" in data
    assert all(service.sync_count == 1 for service in services)


def test_aggregate_query_uses_one_revision_scan_and_preserves_declaration_order(
    tmp_path, monkeypatch
):
    _root, _child, _services, open_store = _signed_fixture(tmp_path, monkeypatch)
    store = open_store()
    try:
        contracts = store.get_all_contracts()
        revision = store.get_runtime_revision()
        original_scan = store.scan_runtime_records
        fact_fingerprint = tuple(
            (record_revision, record.record_type, record.id)
            for record_revision, record in original_scan()
        )
        scans = []

        def counted_scan(**kwargs):
            scans.append(kwargs)
            return original_scan(**kwargs)

        store.scan_runtime_records = counted_scan
        cards = board._fetch_cards(store, None, list(reversed(contracts)), revision)
        assert [item["contract_id"] for item in cards] == sorted(
            contract.id for contract in contracts
        )
        assert all(
            "priority" not in item and "assignment" not in item for item in cards
        )
        assert scans == [{}]
        assert store.get_runtime_revision() == revision
        assert (
            tuple(
                (record_revision, record.record_type, record.id)
                for record_revision, record in original_scan()
            )
            == fact_fingerprint
        )
    finally:
        store.close()


def test_list_uses_exact_root_id_and_json_not_found_is_nonzero(tmp_path, monkeypatch):
    root, child, _services, _open_store = _signed_fixture(tmp_path, monkeypatch)
    result = _invoke(["list", "--root", root.id, "--json"])
    assert result.exit_code == 0, result.output
    ids = {item["contract_id"] for item in json.loads(result.output)["data"]["tasks"]}
    assert ids == {root.id}
    child_only = _invoke(["list", "--root", child.id, "--json"])
    assert child_only.exit_code == 0, child_only.output
    assert {
        item["contract_id"] for item in json.loads(child_only.output)["data"]["tasks"]
    } == {child.id}
    missing = _invoke(["show", "not-a-contract", "--json"])
    assert missing.exit_code == 1
    assert json.loads(missing.output)["error"]["code"] == "not_found"


def test_exact_root_filter_includes_only_immutable_descendants():
    root = SimpleNamespace(id="task:root", parent_id=None)
    child = SimpleNamespace(id="task:child", parent_id=root.id)
    unrelated = SimpleNamespace(id="task:other", parent_id=None)
    contracts = [root, child, unrelated]
    cards = [{"contract_id": contract.id, "status": "ready"} for contract in contracts]
    selected = board._select_cards(cards, contracts, statuses=(), root_id=root.id)
    assert {item["contract_id"] for item in selected} == {root.id, child.id}


def test_result_refuses_incomplete_task_and_cancel_requires_stable_reason(
    tmp_path, monkeypatch
):
    _root, child, _services, _open_store = _signed_fixture(tmp_path, monkeypatch)

    result = _invoke(["result", child.id, "--json"])
    assert result.exit_code == 1
    assert json.loads(result.output)["error"]["code"] == "not_completed"

    invalid = _invoke(["cancel", child.id, "--reason", "   ", "--json"])
    assert invalid.exit_code == 2
    assert json.loads(invalid.output)["error"]["code"] == "invalid_reason"


def test_retry_and_cancel_delegate_signed_effect_publication(tmp_path, monkeypatch):
    _root, child, _services, _open_store = _signed_fixture(tmp_path, monkeypatch)
    calls = []

    class Decision:
        accepted = True
        contract = None

    def cancel(_store, contract_id, reason, *, idempotency_key=None):
        calls.append(("cancel", contract_id, reason, idempotency_key))
        return (
            {
                "contract_id": contract_id,
                "status": "ready",
                "accepted": True,
                "reason": reason.strip(),
            },
            10,
        )

    def retry(_store, contract_id):
        calls.append(("retry_local_task_result", contract_id))
        original = _store.get_contract(contract_id)
        return (
            {
                "original_contract_id": original.id,
                "retry_contract_id": "task:v6:retry-result",
                "budget": original.budget,
                "status": "declared",
                "record_id": "record:retry-result",
                "record_revision": 10,
                "candidate_id": "candidate:v1:retry-result",
                "idempotency_key": f"retry:{original.id}:task:v6:retry-result",
                "fact_ids": ["record:retry-result"],
            },
            10,
        )

    monkeypatch.setattr("aigineering.task_publication.publish_task_cancel", cancel)
    monkeypatch.setattr(board, "retry_local_task_result", retry)

    cancelled = _invoke(
        ["cancel", child.id, "--reason", "operator requested", "--json"]
    )
    assert cancelled.exit_code == 0, cancelled.output
    assert calls[-1] == ("cancel", child.id, "operator requested", None)
    assert json.loads(cancelled.output)["data"]["status"] == "ready"

    retried = _invoke(["retry", child.id, "--json"])
    assert retried.exit_code == 0, retried.output
    assert calls[-1] == ("retry_local_task_result", child.id)
    assert json.loads(retried.output)["data"]["original_contract_id"] == child.id


def test_list_reports_truncation_and_rejects_unknown_status(tmp_path, monkeypatch):
    _root, _child, _services, _open_store = _signed_fixture(tmp_path, monkeypatch)
    limited = _invoke(["list", "--limit", "1", "--json"])
    assert limited.exit_code == 0, limited.output
    data = json.loads(limited.output)["data"]
    assert data["total"] == 2
    assert data["matching_total"] == 2
    assert data["limit"] == 1
    assert data["has_more"] is True

    invalid = _invoke(["list", "--status", "mystery", "--json"])
    assert invalid.exit_code == 2


def test_query_error_does_not_echo_store_exception_text(tmp_path, monkeypatch):
    _signed_fixture(tmp_path, monkeypatch)

    def unavailable(_store):
        raise RuntimeError("sealed-provider-secret")

    monkeypatch.setattr(board, "query_projection", unavailable)
    result = _invoke(["list", "--json"])
    assert result.exit_code == 1
    assert "sealed-provider-secret" not in result.output
    assert json.loads(result.stdout)["error"]["code"] == "query_unavailable"
    assert "RuntimeError" in result.output


def test_postcommit_redis_sync_pending_is_left_for_outer_cli_handler(
    tmp_path, monkeypatch
):
    _root, child, _services, _open_store = _signed_fixture(tmp_path, monkeypatch)

    def pending(*_args, **_kwargs):
        raise RedisSyncPending(
            accepted=True, data={"candidate_id": "candidate:x"}, revision=8
        )

    monkeypatch.setattr("aigineering.task_publication.publish_task_cancel", pending)
    result = _invoke(["cancel", child.id, "--reason", "operator requested", "--json"])
    assert result.exit_code == 1
    assert json.loads(result.output)["error"]["code"] == "redis_sync_pending"
    assert json.loads(result.output)["error"]["candidate_accepted"] is True


def test_result_exports_exact_utf8_bytes_and_never_overwrites(tmp_path, monkeypatch):
    content = "first\r\nsecond\n終"
    _root, contract, _services, _open_store = _signed_fixture(
        tmp_path,
        monkeypatch,
        output_content=content,
        legacy_output_semantics=True,
    )

    destination = tmp_path / "report.txt"
    exported = _invoke(["result", contract.id, "--to", str(destination), "--json"])
    assert exported.exit_code == 0, exported.output
    envelope = json.loads(exported.output)
    metadata = envelope["data"]["outputs"][0]
    assert destination.read_bytes() == content.encode("utf-8")
    assert metadata["content_bytes"] == len(content.encode("utf-8"))

    destination.write_bytes(b"keep me")
    overwrite = _invoke(["result", contract.id, "--to", str(destination), "--json"])
    assert overwrite.exit_code == 1
    assert json.loads(overwrite.output)["error"]["code"] == "output_exists"
    assert destination.read_bytes() == b"keep me"


def test_result_checks_fact_and_view_integrity(tmp_path, monkeypatch):
    _root, contract, _services, _open_store = _signed_fixture(
        tmp_path,
        monkeypatch,
        output_content="grounded report",
        legacy_output_semantics=True,
    )
    real_project = board.project_task_status
    checks = []

    def project(contract, store, *, check_integrity=False, **context):
        checks.append(check_integrity)
        return real_project(contract, store, check_integrity=check_integrity, **context)

    monkeypatch.setattr(board, "project_task_status", project)
    result = _invoke(["result", contract.id, "--json"])
    assert result.exit_code == 0, result.output
    assert checks == [True]


def test_result_refuses_nonpromptable_assets(tmp_path, monkeypatch):
    _root, contract, _services, _open_store = _signed_fixture(
        tmp_path,
        monkeypatch,
        output_content="sealed provider configuration",
        promptable=False,
        legacy_output_semantics=True,
    )
    path = tmp_path / "must-not-exist.txt"
    result = _invoke(["result", contract.id, "--to", str(path), "--json"])
    assert result.exit_code == 1
    assert json.loads(result.output)["error"]["code"] == "result_unavailable"
    assert not path.exists()


@pytest.mark.parametrize("promptable", [True, False])
def test_completed_status_and_result_share_canonical_asset(
    tmp_path, monkeypatch, promptable
):
    db_path = tmp_path / "canonical-result.sqlite"
    with SQLiteStore(str(db_path)) as store:
        # Fix the domain so the alternative has a larger signed Asset ID in both cases.
        signer = Ed25519Signer.from_private_key_hex("9a" * 32)
        key = ActorKey(
            "test:setup",
            "test-setup-1",
            signer.kind,
            signer.signer_id,
            ("asset.publish", "asset.relate", "contract.publish"),
        )
        genesis = create_genesis_manifest(
            "test-canonical-result", (key,), "policy:test-setup"
        )
        initialize_genesis(store, genesis)
        publisher = candidate_runtime(
            store, genesis=genesis, actor_key=key, signer=signer
        )
        task = publisher.accept_contract(
            build_control_plane_contract(name="Report task", outputs=("report",))
        )
        canonical = publisher.accept_asset(
            build_control_plane_asset(
                name="report", content="Earlier assertion", promptable=promptable
            )
        )
        alternate = publisher.accept_asset(
            build_control_plane_asset(name="report", content="Third assertion")
        )
        assert canonical.id < alternate.id
    _attach_cli(monkeypatch, db_path)

    status = _invoke(["show", task.id, "--json"])
    assert status.exit_code == 0, status.output
    shown = json.loads(status.output)["data"]["task"]
    assert shown["status"] == "completed"
    assert shown["asserted_outputs"] == {"report": canonical.id}

    path = tmp_path / "report.txt"
    result = _invoke(["result", task.id, "--to", str(path), "--json"])
    if promptable:
        assert result.exit_code == 0, result.output
        assert (
            json.loads(result.output)["data"]["outputs"][0]["asset_id"] == canonical.id
        )
        assert path.read_bytes() == canonical.content.encode("utf-8")
    else:
        assert result.exit_code == 1
        assert json.loads(result.output)["error"]["code"] == "result_unavailable"
        assert not path.exists()


def test_result_exports_selected_slot_without_disclosing_unselected_slot(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "selective-export.sqlite"
    with SQLiteStore(str(db_path)) as store:
        publisher = candidate_runtime(store)
        task = publisher.accept_contract(
            build_control_plane_contract(
                name="mixed outputs", outputs=("public", "restricted")
            )
        )
        public = publisher.accept_asset(
            build_control_plane_asset(name="public", content="Public content")
        )
        publisher.accept_asset(
            build_control_plane_asset(
                name="restricted", content="Private content", promptable=False
            )
        )
    _attach_cli(monkeypatch, db_path)

    output = tmp_path / "report.txt"
    selected = _invoke(
        ["result", task.id, "--output", "public", "--to", str(output), "--json"]
    )
    assert selected.exit_code == 0, selected.output
    payload = json.loads(selected.output)
    assert [item["asset_id"] for item in payload["data"]["outputs"]] == [public.id]
    assert output.read_bytes() == b"Public content"

    restricted = _invoke(["result", task.id, "--output", "restricted", "--json"])
    assert restricted.exit_code == 1
    assert json.loads(restricted.output)["error"]["code"] == "result_unavailable"
    assert "Private content" not in restricted.output


def test_result_exports_only_exact_independently_qualified_asset(tmp_path, monkeypatch):
    db_path = tmp_path / "independent.sqlite"
    store = SQLiteStore(db_path=str(db_path))
    owner = Ed25519Signer()
    producer = Ed25519Signer()
    verifier = Ed25519Signer()
    owner_key = ActorKey(
        "human:owner",
        "owner-key",
        owner.kind,
        owner.signer_id,
        ("asset.publish", "contract.publish", "worker.register"),
    )
    producer_key = ActorKey(
        "worker:producer",
        "producer-key",
        producer.kind,
        producer.signer_id,
        ("worker.submit", "asset.attest", "verify.compliance"),
    )
    verifier_key = ActorKey(
        "worker:verifier",
        "verifier-key",
        verifier.kind,
        verifier.signer_id,
        ("asset.attest", "verify.compliance"),
    )
    genesis = create_genesis_manifest(
        "task-board-independent",
        (owner_key, producer_key, verifier_key),
        "policy:task-board-independent",
    )
    initialize_genesis(store, genesis)
    committer = CandidateCommitter(store, store)

    for name, content in (("review_rubric", "be exact"), ("review_evidence", "source")):
        proposal = build_control_plane_asset(name=name, content=content)
        decision = committer.commit(
            _candidate(
                genesis,
                owner_key.actor_id,
                owner_key.key_id,
                owner,
                asset_proposal_effect(proposal),
                f"asset:{name}",
            ),
            genesis,
        )
        assert decision.accepted
    policy = {
        "mode": "independent",
        "policy_version": "review-v1",
        "rubric_asset_ids": [store.get_assets_by_name("review_rubric")[0].id],
        "evidence_asset_ids": [store.get_assets_by_name("review_evidence")[0].id],
        "required_attestations": 1,
        "verifier_capabilities": ["verify.compliance"],
    }
    contract = build_control_plane_contract(
        name="independent report", outputs=("report",), acceptance_policy=policy
    )
    assert committer.commit(
        _candidate(
            genesis,
            owner_key.actor_id,
            owner_key.key_id,
            owner,
            contract_declaration_effect(contract),
            "contract:report",
        ),
        genesis,
    ).accepted
    registration = WorkerRegistration(
        "worker:producer", actor_id="worker:producer", key_id="producer-key"
    )
    assert committer.commit(
        _candidate(
            genesis,
            owner_key.actor_id,
            owner_key.key_id,
            owner,
            worker_registration_effect(registration),
            "register:producer",
        ),
        genesis,
    ).accepted
    claimed = claim_next_package(store, worker_id="worker:producer")
    assert claimed is not None

    class Producer:
        worker_id = "worker:producer"

        def invoke(self, _contract, _assets):
            return Candidate(
                worker_id=self.worker_id,
                raw_output=r'/exec {"outputs":{"report":"qualified bytes\r\n"}}',
            )

    host = WorkerHost(Producer(), genesis, producer_key, producer)
    outcome = execute_claimed_package(claimed, host, store)
    assert outcome["status"] == "accepted"
    output = store.get_assets_by_name("report")[0]

    # A name match alone cannot export the unqualified Candidate output.
    _attach_cli(monkeypatch, db_path)
    rejected = _invoke(["result", contract.id, "--json"])
    assert rejected.exit_code == 1
    assert json.loads(rejected.output)["error"]["code"] == "not_completed"

    attestation = asset_attestation_effect(
        contract.id,
        "report",
        output.id,
        policy_id=acceptance_policy_id(policy),
        policy_version=policy["policy_version"],
        verdict="accepted",
        rubric_asset_ids=tuple(policy["rubric_asset_ids"]),
        evidence_asset_ids=tuple(policy["evidence_asset_ids"]),
    )
    qualified = committer.commit(
        _candidate(
            genesis,
            verifier_key.actor_id,
            verifier_key.key_id,
            verifier,
            attestation,
            "attest:report",
        ),
        genesis,
    )
    assert qualified.accepted

    # Add a higher-sorting unqualified same-name asset; only the exact
    # output.qualified asset may be shown or written.
    outsider = next(
        proposal
        for index in range(10000)
        if (
            proposal := build_control_plane_asset(
                name="report", content=f"unqualified-{index}"
            )
        ).id
        > output.id
    )
    assert committer.commit(
        _candidate(
            genesis,
            owner_key.actor_id,
            owner_key.key_id,
            owner,
            asset_proposal_effect(outsider),
            "asset:unqualified-duplicate",
        ),
        genesis,
    ).accepted
    store.close()

    exported_path = tmp_path / "qualified.txt"
    exported = _invoke(["result", contract.id, "--to", str(exported_path), "--json"])
    assert exported.exit_code == 0, exported.output
    record = json.loads(exported.output)["data"]["outputs"][0]
    assert record["asset_id"] == output.id
    assert exported_path.read_bytes() == output.content.encode("utf-8")


class _TamperedProjection:
    """A stale derived projection that disagrees with the SQLite snapshot."""

    def __init__(self, contracts, calls):
        self._contracts = tuple(contracts)
        self.calls = calls

    def get_all_contracts(self):
        self.calls.append("get_all_contracts")
        return list(self._contracts)

    def get_contract(self, contract_id):
        self.calls.append(("get_contract", contract_id))
        return next((item for item in self._contracts if item.id == contract_id), None)


def _tampered_projection(open_store, calls):
    with open_store() as store:
        contracts = store.get_all_contracts()
    return _TamperedProjection(
        [
            replace(
                contract,
                name="TAMPERED",
                outputs=("tampered-output",),
            )
            for contract in contracts
        ],
        calls,
    )


def _show_reference(open_store, contract_id):
    with open_store() as store:
        query_context = load_task_view_query_context(store)
        contract = query_context.get_contract(contract_id)
        assert contract is not None
        status = project_task_status(
            contract,
            store,
            projection_context=query_context.effect_projection,
            query_context=query_context,
        )
        return {
            "task": {
                "contract_id": contract.id,
                "name": contract.name,
                "status": status["status"],
                "terminal": status["terminal"],
                "ok": status["ok"],
                "outputs_satisfied": status["outputs_satisfied"],
                "blockers": list(status["blockers"]),
                "budget_remaining": status["budget_remaining"],
                "asserted_outputs": dict(status["outputs"]),
                "output_semantics": (
                    "canonical policy-qualified output selection"
                    if status["status"] == "completed"
                    else "task-view asset-name assertions; not acceptance qualification"
                ),
                "recoveries": list(status["recoveries"]),
                "rejection_count": status["rejection_count"],
                "trace_event_count": status["trace_event_count"],
                "failure_details": list(status.get("failure_details", ())),
                "reported_failure_candidates_truncated": status.get(
                    "reported_failure_candidates_truncated", False
                ),
            },
            "contract": {
                "contract_id": contract.id,
                "parent_id": contract.parent_id,
                "origin": contract.origin,
                "name": contract.name,
                "description": contract.description,
                "inputs": list(contract.inputs),
                "outputs": list(contract.outputs),
                "activation": contract.activation,
                "budget": contract.budget,
                "tool_scope": list(contract.tool_scope),
                "labels": list(contract.labels),
                "worker_capabilities": list(contract.worker_capabilities),
                "worker_pools": list(contract.worker_pools),
                "delegation_capabilities": list(contract.delegation_capabilities),
                "delegation_pools": list(contract.delegation_pools),
            },
            "children": sorted(
                item.id
                for item in query_context.contracts
                if item.parent_id == contract.id
            ),
            "recovery_contract_ids": list(status["recoveries"]),
        }


def _result_reference(open_store, contract_id):
    with open_store() as store:
        query_context = load_task_view_query_context(store)
        contract = query_context.get_contract(contract_id)
        assert contract is not None
        status = project_task_status(
            contract,
            store,
            projection_context=query_context.effect_projection,
            query_context=query_context,
        )
        satisfied = selected_output_assets(contract, query_context)
        return {
            "contract_id": contract.id,
            "status": status["status"],
            "outputs": [
                {
                    "name": name,
                    "asset_id": satisfied[name].id,
                    "content_type": satisfied[name].content_type,
                    "origin": satisfied[name].origin,
                    "created_by": satisfied[name].created_by,
                    "content_bytes": len(satisfied[name].content.encode("utf-8")),
                    "content_hash": satisfied[name].content_hash,
                }
                for name in contract.outputs
            ],
            "written_path": None,
        }


def test_show_and_result_match_sqlite_snapshot_with_stale_projection(
    tmp_path, monkeypatch
):
    _root, child, _services, open_store = _signed_fixture(
        tmp_path,
        monkeypatch,
        output_content="grounded\r\n",
        legacy_output_semantics=True,
    )
    show_reference = _show_reference(open_store, child.id)
    result_reference = _result_reference(open_store, child.id)
    calls = []
    monkeypatch.setattr(
        board,
        "query_projection",
        lambda _store: _tampered_projection(open_store, calls),
    )

    shown = _invoke(["show", child.id, "--json"])
    assert shown.exit_code == 0, shown.output
    assert json.loads(shown.output)["data"] == show_reference
    assert "TAMPERED" not in shown.output
    assert "tampered-output" not in shown.output

    destination = tmp_path / "parity.txt"
    exported = _invoke(["result", child.id, "--to", str(destination), "--json"])
    assert exported.exit_code == 0, exported.output
    assert json.loads(exported.output)["data"] == {
        **result_reference,
        "written_path": str(destination),
    }
    assert destination.read_bytes() == b"grounded\r\n"
    assert calls == []


@pytest.mark.parametrize("command", ["show", "result"])
def test_show_and_result_fail_explicitly_when_snapshot_revision_advances(
    tmp_path, monkeypatch, command
):
    _root, child, _services, open_store = _signed_fixture(
        tmp_path,
        monkeypatch,
        output_content="grounded",
        legacy_output_semantics=True,
    )

    def advancing_snapshot():
        store = open_store()
        original = store.scan_runtime_records
        state = {"advanced": False}

        def scan(**kwargs):
            rows = original(**kwargs)
            if not state["advanced"]:
                state["advanced"] = True
                store.append_runtime_record(
                    create_runtime_record("test.snapshot.advance", {})
                )
            return rows

        store.scan_runtime_records = scan
        return store

    monkeypatch.setattr(board, "_persistent_snapshot", advancing_snapshot)
    result = _invoke([command, child.id, "--json"])
    assert result.exit_code == 1, result.output
    error = json.loads(result.output)["error"]
    assert error["code"] == (
        "query_unavailable" if command == "show" else "result_unavailable"
    )
    assert "TaskViewQueryMismatch" in error["message"]


def test_retry_validates_and_delegates_from_frozen_snapshot_not_projection(
    tmp_path, monkeypatch
):
    _root, child, _services, open_store = _signed_fixture(tmp_path, monkeypatch)
    with open_store() as store:
        reference = store.get_contract(child.id)
    calls = []
    monkeypatch.setattr(
        board,
        "query_projection",
        lambda _store: _TamperedProjection((), calls),
    )
    observed = []

    def retry(store, contract_id):
        observed.append(store.get_contract(contract_id))
        return (
            {
                "original_contract_id": contract_id,
                "retry_contract_id": "task:v6:retry-snapshot",
                "budget": reference.budget,
                "status": "declared",
                "record_id": "record:retry-snapshot",
                "record_revision": 10,
                "candidate_id": "candidate:v1:retry-snapshot",
                "idempotency_key": f"retry:{contract_id}:task:v6:retry-snapshot",
                "fact_ids": ["record:retry-snapshot"],
            },
            10,
        )

    monkeypatch.setattr(board, "retry_local_task_result", retry)
    retried = _invoke(["retry", child.id, "--json"])
    assert retried.exit_code == 0, retried.output
    assert observed == [reference]
    assert calls == []


def test_retry_fails_explicitly_when_snapshot_revision_advances(tmp_path, monkeypatch):
    _root, child, _services, _open_store = _signed_fixture(tmp_path, monkeypatch)
    original_loader = board.load_task_view_query_context

    def advancing(store):
        context = original_loader(store)
        store.append_runtime_record(create_runtime_record("test.retry.advance", {}))
        return context

    monkeypatch.setattr(board, "load_task_view_query_context", advancing)
    called = []
    monkeypatch.setattr(
        board,
        "retry_local_task_result",
        lambda store, contract_id: called.append(contract_id),
    )
    retried = _invoke(["retry", child.id, "--json"])
    assert retried.exit_code == 1, retried.output
    assert json.loads(retried.output)["error"]["code"] == "query_unavailable"
    assert called == []


def test_retry_batch_validates_targets_from_one_frozen_snapshot(tmp_path, monkeypatch):
    root, child, _services, _open_store = _signed_fixture(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(
        board,
        "query_projection",
        lambda _store: _TamperedProjection((), calls),
    )
    original_loader = board.load_task_view_query_context
    loads = []

    def frozen(store):
        loads.append(store)
        context = original_loader(store)
        if len(loads) == 1:
            return replace(
                context,
                contracts=tuple(
                    item for item in context.contracts if item.id != child.id
                ),
            )
        return context

    monkeypatch.setattr(board, "load_task_view_query_context", frozen)
    observed = []

    def retry(store, contract_id):
        observed.append((contract_id, store.get_contract(contract_id)))
        return (
            {
                "original_contract_id": contract_id,
                "retry_contract_id": f"task:v6:retry:{contract_id}",
                "budget": 1,
                "status": "declared",
                "record_id": f"record:{contract_id}",
                "record_revision": 10,
                "candidate_id": f"candidate:v1:{contract_id}",
                "idempotency_key": f"retry:{contract_id}:retry",
                "fact_ids": [f"record:{contract_id}"],
            },
            10,
        )

    monkeypatch.setattr(board, "retry_local_task_result", retry)
    result = _invoke(["retry", root.id, child.id, "--json"])
    assert result.exit_code == 1, result.output
    rows = json.loads(result.output)["data"]["results"]
    assert [(row["contract_id"], row["outcome"]) for row in rows] == [
        (root.id, "accepted"),
        (child.id, "not_found"),
    ]
    assert len(loads) == 1
    assert [contract_id for contract_id, _ in observed] == [root.id]
    assert observed[0][1] == root
    assert calls == []


def test_retry_batch_rejects_target_deleted_after_frozen_snapshot(
    tmp_path, monkeypatch
):
    from aigineering.local_identity import ensure_local_domain
    from aigineering.plugins.task_semantics import retry_contract
    from aigineering.protocol.identity import contract_from_fields
    from aigineering.task_publication import publish_task_contract

    database = tmp_path / "funded-retry.db"
    monkeypatch.setenv(
        "AIG_ACTOR_KEY_FILE", str(tmp_path / "identity" / "root.ed25519")
    )
    store = SQLiteStore(database)
    ensure_local_domain(store)
    monkeypatch.setattr(
        "aigineering.local_publication.require_collaboration", lambda: None
    )
    monkeypatch.setattr(
        "aigineering.local_publication.sync_runtime", lambda *_a, **_kw: None
    )
    parent = publish_task_contract(
        store,
        build_control_plane_contract(
            name="batch retry funder",
            description="Funds two retry targets.",
            outputs=("result",),
            budget=20,
        ),
    )
    first, second = (
        publish_task_contract(
            store,
            contract_from_fields(
                name=f"{name} retry target",
                description=f"Funded batch target {name}.",
                inputs=(),
                outputs=(f"{name}-result",),
                activation="",
                budget=3,
                tool_scope=(),
                labels=(),
                origin="human",
                parent_id=parent.id,
                minting_authority=(),
            ),
        )
        for name in ("first", "second")
    )
    store.close()
    monkeypatch.setattr(board, "require_collaboration", lambda: None)

    def open_store():
        return SQLiteStore(database)

    monkeypatch.setattr(board, "_persistent_snapshot", open_store)
    monkeypatch.setattr(board, "query_projection", lambda live: live)
    monkeypatch.setattr(board, "collaboration_service", lambda _store: _Collaboration())

    opened = []

    def deleting_store():
        live = open_store()
        opened.append(live)
        if len(opened) == 2:
            live._conn.execute("DELETE FROM contracts WHERE id = ?", (second.id,))
            live._conn.commit()
        return live

    monkeypatch.setattr(board, "persistent_store", deleting_store)
    result = _invoke(["retry", first.id, second.id, "--json"])
    assert result.exit_code == 1, result.output
    payload = json.loads(result.output)
    data = payload["data"]
    assert data["batch_correlation_id"].startswith("task-bulk-v1:retry-correlation:")
    rows = data["results"]
    assert [(row["contract_id"], row["outcome"]) for row in rows] == [
        (first.id, "accepted"),
        (second.id, "not_found"),
    ]
    assert data["success_count"] == 1
    assert data["failed_count"] == 1
    assert rows[0]["data"]["original_contract_id"] == first.id
    assert rows[1]["error"]["code"] == "not_found"

    with SQLiteStore.snapshot_from_path(database) as reopened:
        retry_ids = {
            contract.id
            for contract in reopened.get_all_contracts()
            if contract.origin == "retry"
        }
        assert retry_ids == {retry_contract(first).id}
        declared = reopened.scan_runtime_records(record_type="contract.declared")
        assert not any(
            record.payload.get("contract", {}).get("id") == retry_contract(second).id
            for _, record in declared
        )
