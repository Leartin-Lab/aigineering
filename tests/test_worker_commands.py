"""Tests for worker operational commands: package and submit."""

import json
import sqlite3
from pathlib import Path

import pytest

from click.testing import CliRunner
from conftest import candidate_runtime, hosted_worker

from aigineering.cli.main import cli
from aigineering.agent.worker import WorkerHost
from aigineering.core.ids import (
    hash_asset_content,
    hash_asset_definition,
    hash_contract_v3,
)
from aigineering.core.provenance import sign_asset
from aigineering.core.disclosure import compute_disclosure
from aigineering.core.signing import Ed25519Signer
from aigineering.core.sqlite_store import CURRENT_SCHEMA_VERSION, SQLiteStore
from aigineering.core.domain import load_genesis
from aigineering.core.trace import create_entry
from aigineering.core.candidate_publisher import CandidatePublisher
from aigineering.core.worker_routing import WorkerRegistration
from aigineering.local_identity import (
    ensure_local_domain,
    ensure_local_worker_host,
    load_actor_signer,
)
from aigineering.protocol.candidate import (
    ActorKey,
    CandidateClaimBinding,
    candidate_proposal_to_dict,
    create_candidate_proposal,
)
from aigineering.protocol.actions import parse_action
from aigineering.protocol.envelope import CandidateEnvelope
from aigineering.protocol.effect_builders import (
    actor_authorization_effect,
    claim_bound_output_effects,
    contract_declaration_effect,
    worker_claim_effect,
    worker_registration_effect,
)
from aigineering.plugins import (
    StagedPlanningPlugin,
    StagedReplanningPlugin,
    TaskDelegationPlugin,
)
from aigineering.plugins.base import PluginRequest
from aigineering.protocol.package import WorkerPackage
from aigineering.protocol.types import Asset, Contract, TraceEntry
from aigineering.protocol.types import Candidate
from aigineering.runtime import (
    claim_next_package,
    execute_claimed_package,
)


def _seed_contract(store: SQLiteStore) -> Contract:
    """Add a test contract and return it."""
    fields = {
        "name": "test_contract",
        "description": "A test contract",
        "inputs": ("input1",),
        "outputs": ("final_report",),
        "activation": "input1",
        "budget": 5,
        "tool_scope": (),
        "labels": (),
        "origin": "human",
    }
    contract = Contract(id=hash_contract_v3(**fields), **fields)
    genesis = ensure_local_domain(store)
    signer = load_actor_signer()
    authority_key = next(
        item
        for item in genesis.root_keys
        if item.public_key == signer.signer_id and not item.revoked
    )
    decision = CandidatePublisher(store, store, genesis, authority_key, signer).publish(
        (contract_declaration_effect(contract),),
        idempotency_key=f"worker-command-contract:{contract.id}",
    )
    assert decision.accepted, decision.runtime_records
    return contract


def test_worker_register_publishes_signed_candidate():
    runner = CliRunner()
    with runner.isolated_filesystem():
        assert runner.invoke(cli, ["domain", "init"]).exit_code == 0
        signer = Ed25519Signer()
        result = runner.invoke(
            cli,
            [
                "worker",
                "register",
                "--worker-id",
                "llm:vision",
                "--key-id",
                "vision-1",
                "--public-key",
                signer.signer_id,
                "--capability",
                "vision",
                "--pool",
                "advanced",
                "--version",
                "2",
                "--json",
            ],
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["version"] == "2"
        store = SQLiteStore(".aig/store.db")
        registration = store.get_worker_registration("llm:vision")
        assert registration is not None
        assert registration.capabilities == ("vision",)
        assert registration.pools == ("advanced",)
        assert registration.actor_id == "llm:vision"
        assert registration.key_id == "vision-1"
        record_types = {
            record.record_type for _, record in store.scan_runtime_records()
        }
        assert {
            "actor.authorized",
            "candidate.received",
            "candidate.committed",
            "worker.registered",
        } <= record_types
        store.close()


def test_worker_reregistration_reuses_exact_actor_key_and_rejects_rebinding():
    runner = CliRunner()
    with runner.isolated_filesystem():
        assert runner.invoke(cli, ["domain", "init"]).exit_code == 0
        signer = Ed25519Signer()
        base = [
            "worker",
            "register",
            "--worker-id",
            "worker:stable",
            "--key-id",
            "stable-1",
            "--public-key",
            signer.signer_id,
            "--json",
        ]
        assert runner.invoke(cli, [*base, "--version", "1"]).exit_code == 0
        second = runner.invoke(cli, [*base, "--version", "2"])
        assert second.exit_code == 0, second.output

        rebinding = runner.invoke(
            cli,
            [
                *base[:-3],
                "--public-key",
                Ed25519Signer().signer_id,
                "--json",
                "--version",
                "3",
            ],
        )
        assert rebinding.exit_code != 0
        assert "already exists or is revoked" in rebinding.output

        store = SQLiteStore(".aig/store.db")
        assert store.get_worker_registration("worker:stable").version == "2"
        assert len(store.scan_runtime_records(record_type="actor.authorized")) == 1
        store.close()


def _seed_contract_with_asset(store: SQLiteStore) -> tuple[Contract, Asset]:
    """Add a test contract and an input asset, return both."""
    contract = _seed_contract(store)
    asset = sign_asset(
        Asset(
            id=hash_asset_content("input1", "test input content"),
            name="input1",
            content="test input content",
            definition_hash=hash_asset_definition("input1"),
            content_hash=hash_asset_content("input1", "test input content"),
            origin="human",
            trust_tier="human",
        )
    )
    store.add_asset(asset)
    return contract, asset


def _seed_continuation_with_method_context(
    store: SQLiteStore,
    *,
    disclosure_view: str = "original",
) -> tuple[Contract, Contract, Asset]:
    """Add parent, continuation, and durable method context observation."""
    from aigineering.cli._candidate import commit_local_effects, require_accepted
    from aigineering.protocol.effect_builders import asset_proposal_effect
    from aigineering.core.ids import contract_identity_v3
    from dataclasses import replace

    ensure_local_domain(store)
    obs_name = "_tool_obs_contract_parent"
    parent = Contract(
        id="contract_parent",
        name="root",
        outputs=["report"],
        activation="",
        budget=5,
    )
    parent = replace(parent, id=contract_identity_v3(parent))
    continuation = Contract(
        id="contract_continue",
        parent_id=parent.id,
        name="root.tool.continue",
        inputs=(obs_name,),
        outputs=["report"],
        activation="",
        budget=4,
        origin="continuation",
    )
    obs = sign_asset(
        Asset(
            id=hash_asset_content(obs_name, "value:x"),
            name=obs_name,
            content="value:x",
            definition_hash=hash_asset_definition(obs_name),
            content_hash=hash_asset_content(obs_name, "value:x"),
            origin="system",
            trust_tier="system",
            created_by="tool_contract",
            disclosure_view=disclosure_view,
        )
    )
    continuation = replace(continuation, id=contract_identity_v3(continuation))
    decision = require_accepted(
        commit_local_effects(
            store,
            (
                contract_declaration_effect(parent),
                contract_declaration_effect(continuation),
                asset_proposal_effect(obs),
            ),
            idempotency_key="fixture-tool-continuation",
        )
    )
    committed_obs = next(asset for asset in decision.assets if asset.name == obs_name)
    return parent, continuation, committed_obs


_CLI_WORKER_SIGNER = Ed25519Signer()
_CLI_CLAIM_SEQUENCE = 0


def _ensure_cli_worker_identity(runner: CliRunner) -> None:
    store = SQLiteStore(".aig/store.db")
    try:
        load_genesis(store)
    except LookupError:
        assert runner.invoke(cli, ["domain", "init"]).exit_code == 0
    if store.get_worker_registration("cli-worker") is None:
        result = runner.invoke(
            cli,
            [
                "worker",
                "register",
                "--worker-id",
                "cli-worker",
                "--key-id",
                "cli-worker-1",
                "--public-key",
                _CLI_WORKER_SIGNER.signer_id,
                "--json",
            ],
        )
        assert result.exit_code == 0, result.output


def _cli_claim_candidate_json(contract_id: str | None = None) -> str:
    global _CLI_CLAIM_SEQUENCE
    _CLI_CLAIM_SEQUENCE += 1
    store = SQLiteStore(".aig/store.db")
    try:
        genesis = load_genesis(store)
        registration = store.get_worker_registration("cli-worker")
        assert registration is not None
        candidate = create_candidate_proposal(
            domain_id=genesis.id,
            actor_id=registration.actor_id,
            key_id=registration.key_id,
            effects=(
                worker_claim_effect(
                    registration.worker_id,
                    contract_id=contract_id,
                    lease_seconds=60,
                ),
            ),
            signer=_CLI_WORKER_SIGNER,
            idempotency_key=f"cli-worker-test-claim-{_CLI_CLAIM_SEQUENCE}",
        )
        return json.dumps(candidate_proposal_to_dict(candidate), sort_keys=True)
    finally:
        store.close()


def _signed_worker_candidate_json(envelope: CandidateEnvelope) -> str:
    store = SQLiteStore(".aig/store.db")
    genesis = load_genesis(store)
    contract = store.get_contract(envelope.contract_id)
    if contract is None:
        contract = Contract(id=envelope.contract_id, outputs=("result",))
    raw = envelope.raw_output
    if not raw.lstrip().startswith("/"):
        name, separator, content = raw.partition(":")
        raw = "/exec " + json.dumps({"outputs": {name.strip(): content.strip()}})
    action = parse_action(raw)
    parsed_envelope = CandidateEnvelope(
        contract_id=envelope.contract_id,
        worker_id=envelope.worker_id,
        raw_output=raw,
        parsed_action=(
            {"type": "exec", "outputs": dict(action.outputs)}
            if action.type == "exec"
            else {"type": action.type, "payload": dict(action.payload)}
        ),
        package_id=envelope.package_id,
        claim_id=envelope.claim_id,
        claim_epoch=envelope.claim_epoch,
        idempotency_key=envelope.idempotency_key,
    )
    if action.type in {"plan", "replan"}:
        plugin = (
            StagedPlanningPlugin()
            if action.type == "plan"
            else StagedReplanningPlugin()
        )
        effects = plugin.propose(
            PluginRequest(
                parent=contract,
                allowance=contract.budget,
                parameters=action.payload,
            )
        ).effects
    elif action.type in {"tool", "fail", "retry"}:
        effects = (
            TaskDelegationPlugin()
            .propose_claimed(contract, action, allowance=contract.budget)
            .effects
        )
    else:
        effects = claim_bound_output_effects(parsed_envelope)
    binding = (
        CandidateClaimBinding(
            envelope.contract_id,
            envelope.claim_id,
            envelope.claim_epoch,
            envelope.package_id,
        )
        if envelope.claim_id
        else None
    )
    candidate = create_candidate_proposal(
        domain_id=genesis.id,
        actor_id=envelope.worker_id,
        key_id="cli-worker-1",
        effects=effects,
        signer=_CLI_WORKER_SIGNER,
        idempotency_key=envelope.idempotency_key,
        claim_binding=binding,
    )
    return json.dumps(candidate_proposal_to_dict(candidate))


def _valid_candidate_json(runner: CliRunner, contract_id: str) -> str:
    """Build a signed but unclaimed worker Candidate."""
    _ensure_cli_worker_identity(runner)
    envelope = CandidateEnvelope(
        contract_id=contract_id,
        worker_id="cli-worker",
        raw_output="final_report: This is the report content",
        idempotency_key=f"idem-{contract_id}",
    )
    return _signed_worker_candidate_json(envelope)


def _claimed_package(runner: CliRunner) -> dict:
    """Claim the next ready contract through the operational worker protocol."""
    _ensure_cli_worker_identity(runner)
    result = runner.invoke(
        cli,
        ["worker", "next", "--candidate", _cli_claim_candidate_json(), "--json"],
    )
    assert result.exit_code == 0, f"stderr: {result.output}"
    data = json.loads(result.output)
    assert data is not None
    assert data["claim_id"]
    assert data["package_id"]
    return data


def _candidate_json_from_package(
    pkg_data: dict,
    raw_output: str = "final_report: This is the report content",
    idempotency_key: str | None = None,
) -> str:
    """Build a signed Candidate bound to a worker package claim."""
    envelope = CandidateEnvelope(
        contract_id=pkg_data["contract_id"],
        worker_id="cli-worker",
        raw_output=raw_output,
        package_id=pkg_data.get("package_id", ""),
        claim_id=pkg_data.get("claim_id", ""),
        claim_epoch=int(pkg_data.get("claim_epoch", 0)),
        idempotency_key=(
            f"idem-{pkg_data['contract_id']}"
            if idempotency_key is None
            else idempotency_key
        ),
    )
    return _signed_worker_candidate_json(envelope)


# ---------------------------------------------------------------------------
# Worker package tests
# ---------------------------------------------------------------------------


def test_worker_package_creation():
    """Unclaimed package command returns a non-submittable operator preview."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        store = SQLiteStore(".aig/store.db")
        contract, asset = _seed_contract_with_asset(store)

        result = runner.invoke(
            cli, ["worker", "package", "--contract", contract.id, "--json"]
        )

        assert result.exit_code == 0, f"stderr: {result.output}"

        data = json.loads(result.output)
        assert data["contract_id"] == contract.id
        assert isinstance(data["contract"], dict)
        assert data["contract"]["name"] == "test_contract"
        assert data["view"] == "operator_package_preview"
        assert data["submittable"] is False
        assert "package_id" not in data
        assert "claim_id" not in data
        assert isinstance(data["disclosed_assets"], list)
        assert len(data["disclosed_assets"]) == 1
        assert data["disclosed_assets"][0]["name"] == "input1"
        assert "content" not in data["disclosed_assets"][0]
        assert asset.content not in result.output
        assert data["tool_scope"] == []
        assert data["budget_remaining"] == 5


def test_worker_package_missing_contract():
    """aig worker package --contract <nonexistent> reports error."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        assert runner.invoke(cli, ["domain", "init"]).exit_code == 0
        result = runner.invoke(
            cli, ["worker", "package", "--contract", "nonexistent", "--json"]
        )
        assert result.exit_code == 1
        data = json.loads(result.output)
        assert "error" in data
        assert "not found" in data["error"]


def test_worker_package_includes_continuation_method_context():
    """Operator preview includes only method-context metadata."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        store = SQLiteStore(".aig/store.db")
        _parent, continuation, obs = _seed_continuation_with_method_context(store)

        result = runner.invoke(
            cli, ["worker", "package", "--contract", continuation.id, "--json"]
        )

        assert result.exit_code == 0, f"stderr: {result.output}"
        data = json.loads(result.output)
        assert data["contract_id"] == continuation.id
        assert [a["name"] for a in data["disclosed_assets"]] == [obs.name]
        assert "content" not in data["disclosed_assets"][0]
        assert obs.content not in result.output


def test_method_context_asset_lookup_uses_relation_target_query():
    store = SQLiteStore(":memory:")
    try:
        _parent, continuation, obs = _seed_continuation_with_method_context(store)
        store.append_trace_entry(
            TraceEntry(
                id="evt_context_prepared",
                contract_id="contract_parent",
                event_type="method_continuation_context_prepared",
                relation_type="tool",
                relation_target=continuation.id,
                disclosed_assets=[obs.id, "missing-asset", obs.id],
            )
        )

        def fail_get_all():
            raise AssertionError("disclosure must not read Trace")

        store.get_all = fail_get_all
        assets = compute_disclosure(continuation, store)
        assert [asset.id for asset in assets] == [obs.id]
    finally:
        store.close()


def test_method_context_survives_file_reopen_and_materialization_rebuild(tmp_path):
    path = tmp_path / "store.db"
    store = SQLiteStore(str(path))
    setup = candidate_runtime(store)
    contract = setup.accept_contract(
        Contract(
            id="context-root",
            name="root",
            inputs=("original", "redacted"),
            outputs=["report"],
        )
    )
    original = setup.accept_asset(
        Asset(
            id="context-original", name="original", content="visible", origin="system"
        )
    )
    redacted = setup.accept_asset(
        Asset(
            id="context-redacted",
            name="redacted",
            content="secret",
            origin="system",
            disclosure_view="redacted",
        )
    )
    store.append_trace_entry(
        create_entry(
            contract.id,
            "method_continuation_scheduled",
            sequence=100,
            relation_target=contract.id,
            disclosed_assets=[original.id, "missing-asset", original.id],
        )
    )
    store.append_trace_entry(
        create_entry(
            contract.id,
            "method_continuation_context_prepared",
            sequence=101,
            relation_target=contract.id,
            disclosed_assets=[redacted.id],
        )
    )
    store.append_trace_entry(
        create_entry(
            contract.id,
            "other_event",
            sequence=102,
            relation_target=contract.id,
            disclosed_assets=["should-not-be-read"],
        )
    )

    def snapshot(current_store):
        current_contract = current_store.get_contract(contract.id)
        assert current_contract is not None
        assets = compute_disclosure(current_contract, current_store)
        return (
            [(asset.id, asset.name, asset.content) for asset in assets],
            current_store.runtime_materialization_digest(),
            current_store.schema_version,
        )

    before = snapshot(store)
    assert before[0] == [
        (original.id, original.name, original.content),
        (redacted.id, redacted.name, "[redacted]"),
    ]
    assert before[2] == CURRENT_SCHEMA_VERSION
    store.close()

    reopened = SQLiteStore(str(path))
    try:
        after_reopen = snapshot(reopened)
        assert after_reopen == before
        rebuilt_digest = reopened.rebuild_runtime_materializations()
        after_rebuild = snapshot(reopened)
        assert rebuilt_digest == before[1]
        assert after_rebuild == before
    finally:
        reopened.close()


def test_worker_package_never_emits_method_context_content():
    runner = CliRunner()
    with runner.isolated_filesystem():
        store = SQLiteStore(".aig/store.db")
        _parent, continuation, obs = _seed_continuation_with_method_context(
            store, disclosure_view="redacted"
        )

        result = runner.invoke(
            cli, ["worker", "package", "--contract", continuation.id, "--json"]
        )
        assert result.exit_code == 0, result.output
        context = json.loads(result.output)["disclosed_assets"]
        assert context[0]["id"] == obs.id
        assert "content" not in context[0]
        assert "value:x" not in result.output


# ---------------------------------------------------------------------------
# Worker submit tests
# ---------------------------------------------------------------------------


def test_submit_creates_projection_assets():
    """claim-bound submit creates assets in store and returns accepted status."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        store = SQLiteStore(".aig/store.db")
        contract, asset = _seed_contract_with_asset(store)

        pkg_data = _claimed_package(runner)
        envelope_json = _candidate_json_from_package(pkg_data)
        result = runner.invoke(cli, ["worker", "submit", "--json", envelope_json])

        assert result.exit_code == 0, f"stderr: {result.output}"

        data = json.loads(result.output)
        assert data["contract_id"] == contract.id
        assert data["status"] == "accepted"
        assert not data["duplicate"]
        assert data["accepted"] == ["final_report"]

        # Verify asset is actually in the store
        stored = SQLiteStore(".aig/store.db")
        assets = stored.get_assets_by_name("final_report")
        assert len(assets) == 1
        assert assets[0].name == "final_report"
        records = [record for _, record in stored.scan_runtime_records()]
        record_types = [record.record_type for record in records]
        assert "candidate.received" in record_types
        assert "asset.committed" in record_types
        assert "allowance.extinguished" in record_types
        assert "lifecycle.terminal" in record_types
        committed_asset = next(
            record
            for record in records
            if record.record_type == "asset.committed"
            and record.payload.get("asset", {}).get("name") == "final_report"
        )
        receipt = next(
            record
            for record in records
            if record.record_type == "candidate.received"
            and record.id in committed_asset.causal_parents
        )
        assert committed_asset.causal_parents == (receipt.id,)
        claim_submitted = next(
            record for record in records if record.record_type == "claim.submitted"
        )
        candidate_committed = next(
            record
            for record in records
            if record.record_type == "candidate.committed"
            and record.payload.get("candidate_id") == receipt.payload["candidate_id"]
        )
        assert claim_submitted.id in candidate_committed.payload["committed_record_ids"]


def test_submit_rejects_tampered_signed_worker_candidate(monkeypatch):
    runner = CliRunner()
    # This is a focused CLI/SQLite commitment regression; keep Redis relay
    # availability outside its scope without changing the production path.
    monkeypatch.setattr(
        "aigineering.cli.worker.sync_runtime", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        "aigineering.cli.domain.sync_runtime", lambda *args, **kwargs: None
    )
    # CLI infrastructure preflight is outside this SQLite/submit regression.
    monkeypatch.setattr(
        "aigineering.cli.infrastructure.require_collaboration", lambda: None
    )
    with runner.isolated_filesystem():
        store = SQLiteStore(".aig/store.db")
        contract, _asset = _seed_contract_with_asset(store)
        genesis = load_genesis(store)
        root_signer = load_actor_signer()
        root_key = next(
            key
            for key in genesis.root_keys
            if key.public_key == root_signer.signer_id and not key.revoked
        )
        worker_key = ActorKey(
            "cli-worker",
            "cli-worker-1",
            _CLI_WORKER_SIGNER.kind,
            _CLI_WORKER_SIGNER.signer_id,
            ("worker.submit",),
        )
        registration = WorkerRegistration(
            "cli-worker", actor_id="cli-worker", key_id="cli-worker-1"
        )
        registered = CandidatePublisher(
            store, store, genesis, root_key, root_signer
        ).publish(
            (
                actor_authorization_effect(worker_key),
                worker_registration_effect(registration),
            ),
            idempotency_key="register-cli-worker-auth-rejection-test",
        )
        assert registered.accepted

        class ClaimOnlyWorker:
            worker_id = "cli-worker"

        host = WorkerHost(
            ClaimOnlyWorker(), genesis, worker_key, _CLI_WORKER_SIGNER, "1"
        )
        claim_candidate = host.claim_candidate(
            request_id="tampered-submit-auth-rejection-claim",
            contract_id=contract.id,
            lease_seconds=60,
        )
        claimed = claim_next_package(
            store,
            worker_id="cli-worker",
            lease_seconds=60,
            contract_id=contract.id,
            claim_candidate=claim_candidate,
        )
        assert claimed is not None
        pkg_data = json.loads(claimed.package.to_json())
        store.close()
        candidate = json.loads(_candidate_json_from_package(pkg_data))
        candidate["effects"][0]["payload"]["asset"]["content"] = (
            "tampered after signing"
        )

        result = runner.invoke(
            cli, ["worker", "submit", "--json", json.dumps(candidate)]
        )

        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["status"] == "rejected"
        assert any(
            "content id" in reason or "signature" in reason
            for reason in data["rejected"]
        )
        persisted = SQLiteStore(".aig/store.db")
        assert persisted.get_assets_by_name("final_report") == []
        assert persisted.get_claim(contract.id)["status"] == "active"
        assert persisted.scan_runtime_records(
            record_type="candidate.authentication_rejected"
        )
        assert persisted.get_by_event_type("candidate_authentication_rejected")
        assert not persisted.scan_runtime_records(record_type="attempt.closed")
        assert not any(
            record.payload.get("contract_id") == contract.id
            for _, record in persisted.scan_runtime_records(
                record_type="lifecycle.terminal"
            )
        )
        assert not any(
            record.payload.get("contract_id") == contract.id
            for _, record in persisted.scan_runtime_records(
                record_type="allowance.extinguished"
            )
        )


def test_submit_without_claim_rejected_for_sqlite_store():
    """SQLite operational submit is claim-bound and rejects unclaimed envelopes."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        store = SQLiteStore(".aig/store.db")
        contract, asset = _seed_contract_with_asset(store)

        envelope_json = _valid_candidate_json(runner, contract.id)
        result = runner.invoke(cli, ["worker", "submit", "--json", envelope_json])

        assert result.exit_code != 0
        data = json.loads(result.output)
        assert data["status"] == "error"
        assert "requires an explicit claim binding" in data["error"]
        stored = SQLiteStore(".aig/store.db")
        assert stored.get_assets_by_name("final_report") == []


def test_idempotent_duplicate_submit():
    """Same idempotency key twice returns identical cached result, no duplicate assets."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        store = SQLiteStore(".aig/store.db")
        contract, asset = _seed_contract_with_asset(store)

        pkg_data = _claimed_package(runner)
        idem_key = "idem-abc-123"
        envelope_json = _candidate_json_from_package(pkg_data, idempotency_key=idem_key)

        # First submit
        result1 = runner.invoke(
            cli,
            [
                "worker",
                "submit",
                "--json",
                envelope_json,
                "--idempotency-key",
                idem_key,
            ],
        )
        assert result1.exit_code == 0
        data1 = json.loads(result1.output)
        assert data1["status"] == "accepted"
        assert not data1["duplicate"]

        # Second submit with same key
        result2 = runner.invoke(
            cli,
            [
                "worker",
                "submit",
                "--json",
                envelope_json,
                "--idempotency-key",
                idem_key,
            ],
        )
        assert result2.exit_code == 0
        data2 = json.loads(result2.output)
        # Candidate identity supplies replay idempotence without a second
        # mutable response cache.
        assert data2["accepted"] == data1["accepted"]
        assert data2["status"] == data1["status"]

        # Verify only one asset exists (not duplicated)
        stored = SQLiteStore(".aig/store.db")
        assets = stored.get_assets_by_name("final_report")
        assert len(assets) == 1


def test_different_key_conflict():
    """Different idempotency key after existing submission returns conflict error."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        store = SQLiteStore(".aig/store.db")
        contract, asset = _seed_contract_with_asset(store)

        pkg_data = _claimed_package(runner)
        candidate_a = _candidate_json_from_package(pkg_data, idempotency_key="key-A")

        # First submit with key A
        result1 = runner.invoke(
            cli,
            ["worker", "submit", "--json", candidate_a, "--idempotency-key", "key-A"],
        )
        assert result1.exit_code == 0

        # Second submit with key B → conflict
        candidate_b = _candidate_json_from_package(pkg_data, idempotency_key="key-B")
        result2 = runner.invoke(
            cli,
            ["worker", "submit", "--json", candidate_b, "--idempotency-key", "key-B"],
        )
        assert result2.exit_code != 0
        data2 = json.loads(result2.output)
        assert data2.get("status") == "error"
        assert "active worker claim predicate failed" in data2.get("error", "")


def test_signed_submit_requires_idempotency_key(monkeypatch):
    """A claim-bound proposal without key is audited before claim effects."""
    runner = CliRunner()
    monkeypatch.setattr(
        "aigineering.cli.infrastructure.require_collaboration", lambda: None
    )
    monkeypatch.setattr(
        "aigineering.cli.worker.sync_runtime", lambda *args, **kwargs: None
    )
    with runner.isolated_filesystem():
        store = SQLiteStore(".aig/store.db")
        contract, asset = _seed_contract_with_asset(store)
        genesis = load_genesis(store)
        root_signer = load_actor_signer()
        root_key = next(
            key
            for key in genesis.root_keys
            if key.public_key == root_signer.signer_id and not key.revoked
        )
        worker_key = ActorKey(
            "cli-worker",
            "cli-worker-1",
            _CLI_WORKER_SIGNER.kind,
            _CLI_WORKER_SIGNER.signer_id,
            ("worker.submit",),
        )
        registration = WorkerRegistration(
            "cli-worker", actor_id="cli-worker", key_id="cli-worker-1"
        )
        registered = CandidatePublisher(
            store, store, genesis, root_key, root_signer
        ).publish(
            (
                actor_authorization_effect(worker_key),
                worker_registration_effect(registration),
            ),
            idempotency_key="register-cli-worker-idempotency-rejection-test",
        )
        assert registered.accepted

        class ClaimOnlyWorker:
            worker_id = "cli-worker"

        host = WorkerHost(
            ClaimOnlyWorker(), genesis, worker_key, _CLI_WORKER_SIGNER, "1"
        )
        claimed = claim_next_package(
            store,
            worker_id="cli-worker",
            lease_seconds=60,
            contract_id=contract.id,
            claim_candidate=host.claim_candidate(
                request_id="cli-worker-missing-idempotency-claim",
                contract_id=contract.id,
                lease_seconds=60,
            ),
        )
        assert claimed is not None
        pkg_data = json.loads(claimed.package.to_json())
        store.close()
        envelope_json = _candidate_json_from_package(pkg_data, idempotency_key="")

        result = runner.invoke(cli, ["worker", "submit", "--json", envelope_json])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "rejected"
        assert any("idempotency_key" in reason for reason in data["rejected"])
        persisted = SQLiteStore(".aig/store.db")
        try:
            assert persisted.get_claim(contract.id)["status"] == "active"
            assert persisted.scan_runtime_records(
                record_type="candidate.authentication_rejected"
            )
            assert not persisted.scan_runtime_records(record_type="attempt.closed")
            assert not persisted.scan_runtime_records(record_type="lifecycle.terminal")
            assert not persisted.scan_runtime_records(
                record_type="allowance.extinguished"
            )
        finally:
            persisted.close()


def test_sealed_config_not_in_output():
    """Submit output JSON never contains config_snapshot or worker_snapshot."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        store = SQLiteStore(".aig/store.db")
        contract, asset = _seed_contract_with_asset(store)

        pkg_data = _claimed_package(runner)
        envelope_json = _candidate_json_from_package(pkg_data)
        result = runner.invoke(cli, ["worker", "submit", "--json", envelope_json])

        assert result.exit_code == 0

        data = json.loads(result.output)
        output_str = json.dumps(data)
        assert "config_snapshot" not in output_str
        assert "worker_snapshot" not in output_str

        # Also check nested accepted_assets for sealed fields
        for a in data.get("accepted_assets", []):
            a_str = json.dumps(a)
            assert "config_snapshot" not in a_str


def test_submit_invalid_envelope():
    """Submit with invalid envelope JSON returns error."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        result = runner.invoke(cli, ["worker", "submit", "--json", "not valid json"])
        assert result.exit_code != 0
        data = json.loads(result.output)
        assert "error" in data


def test_submit_missing_contract():
    """Submit to nonexistent contract returns error."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        _ensure_cli_worker_identity(runner)
        envelope = CandidateEnvelope(
            contract_id="nonexistent_contract",
            worker_id="cli-worker",
            raw_output="result: ok",
            package_id="pkg:missing",
            claim_id="claim:missing",
            claim_epoch=1,
            idempotency_key="missing-contract",
        )
        result = runner.invoke(
            cli,
            ["worker", "submit", "--json", _signed_worker_candidate_json(envelope)],
        )
        assert result.exit_code != 0
        data = json.loads(result.output)
        assert "error" in data
        assert "unknown claim" in data["error"]


def test_submit_rejected_candidate():
    """Submit candidate with undeclared output returns rejected status."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        store = SQLiteStore(".aig/store.db")
        contract, asset = _seed_contract_with_asset(store)

        pkg_data = _claimed_package(runner)
        # Output "secret_data" is not in contract.outputs ["final_report"]
        bad_envelope = CandidateEnvelope(
            contract_id=contract.id,
            worker_id="cli-worker",
            raw_output="secret_data: hidden result",
            package_id=pkg_data["package_id"],
            claim_id=pkg_data["claim_id"],
            claim_epoch=pkg_data["claim_epoch"],
            idempotency_key="rejected-candidate",
        )
        result = runner.invoke(
            cli,
            ["worker", "submit", "--json", _signed_worker_candidate_json(bad_envelope)],
        )

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "rejected"
        assert data["accepted"] == []
        assert data["rejected"]


def test_submit_rejected_preserves_trace():
    """Rejected submissions still record a trace entry."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        store = SQLiteStore(".aig/store.db")
        contract, asset = _seed_contract_with_asset(store)

        pkg_data = _claimed_package(runner)
        bad_envelope = CandidateEnvelope(
            contract_id=contract.id,
            worker_id="cli-worker",
            raw_output="undeclared: bad",
            package_id=pkg_data["package_id"],
            claim_id=pkg_data["claim_id"],
            claim_epoch=pkg_data["claim_epoch"],
            idempotency_key="rejected-trace",
        )
        result = runner.invoke(
            cli,
            ["worker", "submit", "--json", _signed_worker_candidate_json(bad_envelope)],
        )

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "rejected"
        assert data["rejected"]

        stored = SQLiteStore(".aig/store.db")
        trace_entries = stored.get_trace_events(contract.id)
        assert len(trace_entries) >= 1
        event_types = [entry.event_type for entry in trace_entries]
        assert "failed" in event_types
        assert stored.get_by_event_type("candidate_rejected")


# ---------------------------------------------------------------------------
# Worker next tests
# ---------------------------------------------------------------------------


def test_worker_next_returns_package():
    """aig worker next --json returns a WorkerPackage for a ready contract."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        store = SQLiteStore(".aig/store.db")
        contract, asset = _seed_contract_with_asset(store)
        _ensure_cli_worker_identity(runner)

        result = runner.invoke(
            cli,
            ["worker", "next", "--candidate", _cli_claim_candidate_json(), "--json"],
        )

        assert result.exit_code == 0, f"stderr: {result.output}"

        data = json.loads(result.output)
        # Should return a package, not null
        assert data is not None
        assert data["contract_id"] == contract.id
        assert isinstance(data["contract"], dict)
        assert data["contract"]["name"] == "test_contract"
        assert isinstance(data["disclosed_assets"], list)
        assert len(data["disclosed_assets"]) == 1
        assert data["disclosed_assets"][0]["name"] == "input1"
        assert data["budget_remaining"] == contract.budget
        assert data["claim_id"]
        assert data["lease_until"]

        # Round-trip deserialization
        pkg = WorkerPackage.from_json(json.dumps(data))
        assert pkg.contract_id == contract.id

        persisted = SQLiteStore(".aig/store.db")
        claim = persisted.get_claim(contract.id)
        assert claim is not None
        assert claim["status"] == "active"
        assert claim["package_id"] == pkg.package_id

        second = runner.invoke(
            cli,
            ["worker", "next", "--candidate", _cli_claim_candidate_json(), "--json"],
        )
        assert second.exit_code == 0, f"stderr: {second.output}"
        assert json.loads(second.output) is None


def test_worker_next_accepts_signed_external_worker_and_rejects_flag_override():
    runner = CliRunner()
    with runner.isolated_filesystem():
        assert runner.invoke(cli, ["domain", "init"]).exit_code == 0
        store = SQLiteStore(".aig/store.db")
        contract, _asset = _seed_contract_with_asset(store)
        store.close()
        remote_signer = Ed25519Signer()
        registration = runner.invoke(
            cli,
            [
                "worker",
                "register",
                "--worker-id",
                "remote-worker",
                "--key-id",
                "remote-worker-key",
                "--public-key",
                remote_signer.signer_id,
                "--json",
            ],
        )
        assert registration.exit_code == 0, registration.output
        before_identity_files = set(Path(".aig/identity").rglob("*.ed25519"))

        store = SQLiteStore(".aig/store.db")
        genesis = load_genesis(store)
        candidate = create_candidate_proposal(
            domain_id=genesis.id,
            actor_id="remote-worker",
            key_id="remote-worker-key",
            effects=(
                worker_claim_effect(
                    "remote-worker", contract_id=contract.id, lease_seconds=30
                ),
            ),
            signer=remote_signer,
            idempotency_key="remote-worker-claim",
        )
        candidate_json = json.dumps(candidate_proposal_to_dict(candidate))
        store.close()

        mismatch = runner.invoke(
            cli,
            [
                "worker",
                "next",
                "--candidate",
                candidate_json,
                "--worker-id",
                "some-other-worker",
                "--json",
            ],
        )
        assert mismatch.exit_code != 0
        assert "conflicts with the signed Candidate" in mismatch.output

        result = runner.invoke(
            cli, ["worker", "next", "--candidate", candidate_json, "--json"]
        )
        assert result.exit_code == 0, result.output
        package = json.loads(result.output)
        assert package["contract_id"] == contract.id
        assert package["claim_id"]
        assert set(Path(".aig/identity").rglob("*.ed25519")) == before_identity_files


def test_worker_next_refuses_foreign_registered_worker_without_local_signer():
    runner = CliRunner()
    with runner.isolated_filesystem():
        assert runner.invoke(cli, ["domain", "init"]).exit_code == 0
        signer = Ed25519Signer()
        registered = runner.invoke(
            cli,
            [
                "worker",
                "register",
                "--worker-id",
                "remote-worker",
                "--key-id",
                "remote-worker-key",
                "--public-key",
                signer.signer_id,
                "--json",
            ],
        )
        assert registered.exit_code == 0, registered.output
        before_keys = set(Path(".aig/identity").glob("*.ed25519"))

        result = runner.invoke(
            cli,
            ["worker", "next", "--worker-id", "remote-worker", "--json"],
        )

        assert result.exit_code == 1
        error = json.loads(result.output)
        assert error["status"] == "error"
        assert "provide a signed Worker Candidate" in error["error"]
        assert "Traceback" not in result.output
        assert set(Path(".aig/identity").glob("*.ed25519")) == before_keys


def test_worker_next_returns_continuation_with_method_context():
    """worker next exposes continuation method context from durable trace."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        store = SQLiteStore(".aig/store.db")
        _parent, continuation, obs = _seed_continuation_with_method_context(store)
        _ensure_cli_worker_identity(runner)

        result = runner.invoke(
            cli,
            [
                "worker",
                "next",
                "--contract",
                continuation.id,
                "--candidate",
                _cli_claim_candidate_json(continuation.id),
                "--json",
            ],
        )

        assert result.exit_code == 0, f"stderr: {result.output}"
        data = json.loads(result.output)
        assert data["contract_id"] == continuation.id
        assert [a["name"] for a in data["disclosed_assets"]] == [obs.name]
        assert data["claim_id"]

        persisted = SQLiteStore(".aig/store.db")
        claim = persisted.get_claim(continuation.id)
        assert claim is not None
        assert claim["package_id"] == data["package_id"]


def test_local_worker_invocation_receives_continuation_method_context(
    tmp_path, monkeypatch
):
    """Built-in workers and external WorkerPackages receive equivalent context."""

    class CapturingWorker:
        worker_id = "local-worker"

        def __init__(self) -> None:
            self.assets: list[Asset] = []

        def invoke(self, contract, disclosed_assets):
            self.assets = list(disclosed_assets)
            return Candidate(
                worker_id="local-worker",
                raw_output='/exec {"outputs":{"report":"grounded result"}}',
            )

    monkeypatch.chdir(tmp_path)
    store = SQLiteStore(":memory:")
    _parent, continuation, obs = _seed_continuation_with_method_context(store)
    store.get_all = lambda: (_ for _ in ()).throw(
        AssertionError("continuation context must not scan the full trace")
    )
    worker = CapturingWorker()
    host = ensure_local_worker_host(store, worker)
    claimed = claim_next_package(
        store, worker_id=host.worker_id, contract_id=continuation.id
    )
    assert claimed is not None

    result = execute_claimed_package(claimed, host, store)

    assert result["status"] == "accepted"
    assert [(asset.name, asset.content) for asset in worker.assets] == [
        (obs.name, obs.content)
    ]
    store.close()


def test_local_worker_usage_metadata_reaches_candidate_receipt_and_task_trace(
    tmp_path, monkeypatch
):
    class UsageWorker:
        worker_id = "local-worker"

        def invoke(self, contract, disclosed_assets):
            del contract, disclosed_assets
            return Candidate(
                worker_id=self.worker_id,
                raw_output='/exec {"outputs":{"final_report":"done"}}',
                metadata={"model": "test-model", "total_tokens": 17},
            )

    monkeypatch.chdir(tmp_path)
    store = SQLiteStore(":memory:")
    contract, _asset = _seed_contract_with_asset(store)
    genesis = load_genesis(store)
    authority_signer = load_actor_signer()
    authority_key = next(
        item
        for item in genesis.root_keys
        if item.public_key == authority_signer.signer_id and not item.revoked
    )
    host = hosted_worker(
        store,
        UsageWorker(),
        genesis=genesis,
        authority_key=authority_key,
        authority_signer=authority_signer,
    )
    claimed = claim_next_package(
        store, worker_id=host.worker_id, contract_id=contract.id
    )
    assert claimed is not None

    execute_claimed_package(claimed, host, store)

    candidate_record = store.scan_runtime_records(record_type="candidate.received")[-1][
        1
    ]
    assert dict(candidate_record.payload["metadata"]) == {
        "model": "test-model",
        "total_tokens": 17,
    }
    usage_entries = [
        entry
        for entry in store.get_by_contract(contract.id)
        if entry.usage_metadata is not None
    ]
    assert len(usage_entries) == 1
    assert dict(usage_entries[0].usage_metadata or {}) == {
        "model": "test-model",
        "total_tokens": 17,
    }
    store.close()


def test_worker_next_null_when_idle():
    """aig worker next --json returns null when no ready contracts exist."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        # No contracts in store → null
        assert runner.invoke(cli, ["domain", "init"]).exit_code == 0
        result = runner.invoke(cli, ["worker", "next", "--json"])
        assert result.exit_code == 0

        data = json.loads(result.output)
        assert data is None


def test_worker_next_reports_sensitive_policy_block_without_claim_or_content():
    runner = CliRunner()
    with runner.isolated_filesystem():
        store = SQLiteStore(".aig/store.db")
        assert runner.invoke(cli, ["domain", "init"]).exit_code == 0
        asset = sign_asset(
            Asset(
                id=hash_asset_content("sensitive", "private-value"),
                name="sensitive",
                content="private-value",
                origin="human",
                trust_tier="untrusted",
            )
        )
        contract = Contract(
            id="contract:sensitive",
            name="sensitive",
            inputs=("sensitive",),
            outputs=("result",),
            activation="sensitive",
            budget=1,
            sensitive_input_policy={"required_trust_tier": "observed"},
        )
        store.add_asset(asset)
        store.add_contract(contract)

        result = runner.invoke(
            cli,
            ["worker", "next", "--contract", contract.id, "--json"],
        )

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "policy_blocked"
        assert data["contract_id"] == contract.id
        assert "private-value" not in result.output
        persisted = SQLiteStore(".aig/store.db")
        assert persisted.get_claim(contract.id) is None
        assert persisted.get_by_event_type("disclosure_policy_rejected")


def test_worker_next_skips_completed_contract():
    """worker next does not return a contract whose outputs are all satisfied."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        store = SQLiteStore(".aig/store.db")
        contract, asset = _seed_contract_with_asset(store)

        # Submit once to satisfy the output
        pkg_data = _claimed_package(runner)
        envelope_json = _candidate_json_from_package(pkg_data)
        runner.invoke(cli, ["worker", "submit", "--json", envelope_json])

        # Now next should return null (contract completed)
        result = runner.invoke(
            cli,
            ["worker", "next", "--candidate", _cli_claim_candidate_json(), "--json"],
        )
        assert result.exit_code == 0

        data = json.loads(result.output)
        assert data is None


def test_worker_next_submit_full_cycle():
    """Full cycle: next → submit → trace entries include projection and complete."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        store = SQLiteStore(".aig/store.db")
        contract, asset = _seed_contract_with_asset(store)

        # ── Step 1: worker next — get a package ─────────────────────────
        pkg_data = _claimed_package(runner)
        assert pkg_data is not None
        assert pkg_data["contract_id"] == contract.id

        # ── Step 2: worker submit — send candidate result ───────────────
        envelope_json = _candidate_json_from_package(pkg_data)
        result = runner.invoke(cli, ["worker", "submit", "--json", envelope_json])
        assert result.exit_code == 0
        submit_data = json.loads(result.output)
        assert submit_data["status"] == "accepted"
        assert submit_data["accepted"] == ["final_report"]

        # ── Step 3: verify trace entries ────────────────────────────────
        stored = SQLiteStore(".aig/store.db")
        event_types = [e.event_type for e in stored.get_trace_events(contract.id)]
        assert "output_satisfied" in event_types, f"trace events: {event_types}"
        assert "complete" in event_types, f"trace events: {event_types}"

        # ── Step 4: next after completion returns null ──────────────────
        result = runner.invoke(
            cli,
            ["worker", "next", "--candidate", _cli_claim_candidate_json(), "--json"],
        )
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data is None


def test_worker_submit_uses_shared_method_submission_path():
    """CLI and HTTP signed submissions must schedule methods identically."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        store = SQLiteStore(".aig/store.db")
        contract, _asset = _seed_contract_with_asset(store)
        package = _claimed_package(runner)
        candidate_json = _candidate_json_from_package(
            package,
            raw_output='/plan {"reason":"split the work"}',
        )

        result = runner.invoke(cli, ["worker", "submit", "--json", candidate_json])

        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["status"] == "task_delegated"
        assert payload["method"] == "task_expansion"
        assert len(payload["child_contract_ids"]) == 3
        persisted = SQLiteStore(".aig/store.db")
        children = [
            persisted.get_contract(child_id)
            for child_id in payload["child_contract_ids"]
        ]
        assert all(child is not None for child in children)
        assert all(child.parent_id == contract.id for child in children)
        assert all(child.origin == "plugin" for child in children)


def test_no_push_semantics():
    """Verify no push_work or dispatch_work functions exist in the codebase."""
    import os

    src_dir = os.path.join(
        os.path.dirname(os.path.dirname(__file__)), "src", "aigineering"
    )

    forbidden = {"push_work", "dispatch_work", "push_contract", "auto_assign"}

    for root, dirs, files in os.walk(src_dir):
        # Skip __pycache__
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for fname in files:
            if not fname.endswith(".py"):
                continue
            fpath = os.path.join(root, fname)
            with open(fpath, "r", encoding="utf-8") as f:
                content = f.read()
            for term in forbidden:
                assert term not in content, f"Found push semantic '{term}' in {fpath}"


@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize("external", [False, True])
def test_worker_next_pending_reports_exact_grant(
    tmp_path, monkeypatch, deferred, external
):
    from aigineering.adapters.redis_query import QueryProjectionUnavailable

    runner = CliRunner()
    monkeypatch.chdir(tmp_path)
    with SQLiteStore(".aig/store.db") as store:
        contract, _ = _seed_contract_with_asset(store)
    args = ["worker", "next", "--json"]
    if external:
        _ensure_cli_worker_identity(runner)
        args += ["--candidate", _cli_claim_candidate_json()]
    else:
        # Finish local registration before interrupting the grant relay.
        from aigineering.local_identity import ensure_local_worker_host
        from aigineering.cli.worker import _PullOnlyWorker

        with SQLiteStore(".aig/store.db") as store:
            ensure_local_worker_host(
                store, _PullOnlyWorker("cli-worker"), pull_only=True
            )

    class Interrupted:
        def sync(self):
            if deferred:
                return False
            raise QueryProjectionUnavailable("relay interrupted")

    monkeypatch.setattr(
        "aigineering.runtime_services.collaboration_service", lambda _: Interrupted()
    )
    result = runner.invoke(cli, args)
    assert result.exit_code == (0 if deferred else 1), result.output
    payload = json.loads(result.stderr if deferred else result.stdout)
    if deferred:
        assert payload["event"] == "relay_pending"
        assert json.loads(result.stdout)["claim_id"] == payload["claim_id"]
    else:
        assert payload["error"] == "redis_sync_pending"
        assert payload["candidate_accepted"] and payload["facts_retained"]
        assert "test input content" not in result.stdout
    with SQLiteStore(".aig/store.db") as store:
        assert payload["revision"] == store.get_runtime_revision()
        assert payload["contract_ids"] == [contract.id]
        assert payload["claim_id"] == store.get_claim(contract.id)["claim_id"]
        receipt = store.get_runtime_record(payload["receipt_id"])
        request = store.get_runtime_record(payload["operation_record_id"])
        assert request.record_type == "worker.claim.requested"
        assert request.causal_parents == (receipt.id,)
        assert receipt.payload["candidate_id"] == payload["candidate_id"]
        assert receipt.payload["signature"] not in result.output


@pytest.mark.parametrize("failure", [sqlite3.OperationalError, sqlite3.IntegrityError])
def test_worker_submit_storage_failure_preserves_claim_and_redacts(
    tmp_path, monkeypatch, failure
):
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    with SQLiteStore(".aig/store.db") as store:
        contract, _ = _seed_contract_with_asset(store)
        submission = _candidate_json_from_package(_claimed_package(runner))

        def unavailable(*args, **kwargs):
            raise failure("private storage diagnostic")

        if failure is sqlite3.IntegrityError:
            with sqlite3.connect(".aig/store.db") as db:
                db.execute("""CREATE TRIGGER fail_submission BEFORE UPDATE ON worker_claims
                              WHEN NEW.status = 'submitted'
                              BEGIN SELECT RAISE(ABORT, 'private storage diagnostic'); END""")
            db.close()
        else:
            monkeypatch.setattr(
                "aigineering.runtime.CandidateCommitter.commit", unavailable
            )
        before = store.get_runtime_revision()
        result = runner.invoke(cli, ["worker", "submit", "--json", submission])
        assert store.get_runtime_revision() == before
        assert not store.get_assets_by_name("final_report")
        assert result.exit_code == 1
        assert (
            json.loads(result.output)["error"]
            == "Worker submission storage unavailable"
        )
        assert store.get_claim(contract.id)["status"] == "active"
        assert not store.scan_runtime_records(record_type="candidate.rejected")
        assert not store.scan_runtime_records(
            record_type="candidate.authentication_rejected"
        )
