"""Dual-transport end-to-end integration tests: real server.app + WorkerClient."""

from __future__ import annotations

import importlib.util
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

import httpx
import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient

from aigineering.app import Outcome, publish_candidate
from aigineering.client import (
    HttpTransport,
    LocalAppTransport,
    WorkerBusinessFailure,
    WorkerClient,
)
from aigineering.core.control_plane import build_control_plane_contract
from aigineering.core.domain import initialize_genesis
from aigineering.core.signing import Ed25519Signer
from aigineering.core.sqlite_store import SQLiteStore
from aigineering.core.worker_routing import WorkerRegistration
from aigineering.protocol.candidate import (
    ActorKey,
    GenesisManifest,
    candidate_proposal_to_dict,
    create_candidate_proposal,
    create_genesis_manifest,
)
from aigineering.protocol.effect_builders import (
    actor_authorization_effect,
    contract_declaration_effect,
    worker_registration_effect,
)
from aigineering.protocol.types import Contract
from aigineering.server.app import app

REPO_ROOT = Path(__file__).resolve().parents[1]
QUICKSTART_PATH = REPO_ROOT / "examples" / "worker_client_quickstart.py"
_REVISION_KEYS = frozenset({"revision", "observed_revision", "authoritative_revision"})


@dataclass
class _RecordedExchange:
    method: str
    url: str
    request_headers: dict[str, str]
    status_code: int | None
    response_headers: dict[str, str]
    response_json: Any
    dropped: bool = False


class _RecordingClient:
    """Wrap FastAPI TestClient to record raw exchanges and optionally drop responses."""

    def __init__(self, inner: TestClient) -> None:
        self._inner = inner
        self.exchanges: list[_RecordedExchange] = []
        self._drop_once_path: str | None = None

    def drop_next_response(self, path_suffix: str) -> None:
        self._drop_once_path = path_suffix

    def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        req_headers = {
            k.lower(): str(v) for k, v in (kwargs.get("headers") or {}).items()
        }
        response = self._inner.request(method, url, **kwargs)
        try:
            body = response.json()
        except ValueError:
            body = None
        resp_headers = {k.lower(): v for k, v in response.headers.items()}
        should_drop = self._drop_once_path is not None and url.endswith(
            self._drop_once_path
        )
        self.exchanges.append(
            _RecordedExchange(
                method=method.upper(),
                url=url,
                request_headers=req_headers,
                status_code=response.status_code,
                response_headers=resp_headers,
                response_json=body,
                dropped=should_drop,
            )
        )
        if should_drop:
            self._drop_once_path = None
            raise httpx.ReadTimeout("simulated response loss after server commit")
        return response


@dataclass
class _Workspace:
    db_path: Path
    genesis: GenesisManifest
    root_signer: Ed25519Signer
    worker_signer: Ed25519Signer
    worker_key: ActorKey
    contract: Contract
    raw_client: TestClient
    recording_client: _RecordingClient


def _assert_no_revision_leaked(value: Any) -> None:
    if isinstance(value, dict):
        leaked = _REVISION_KEYS.intersection(value.keys())
        assert not leaked, f"revision key(s) leaked in worker payload: {sorted(leaked)}"
        for item in value.values():
            _assert_no_revision_leaked(item)
    elif isinstance(value, list):
        for item in value:
            _assert_no_revision_leaked(item)


def _assert_no_revision_in_exchange(exchange: _RecordedExchange) -> None:
    assert "x-aig-revision" not in exchange.response_headers
    _assert_no_revision_leaked(exchange.response_json)


def _bootstrap_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    contract_name: str = "cross-task",
    domain_id: str = "cross-check-domain",
    worker_id: str = "worker:cross-1",
    budget: int = 4,
) -> _Workspace:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AIGINEERING_COLLABORATION", "local")
    monkeypatch.delenv("AIGINEERING_OPERATOR_TOKEN", raising=False)

    db_path = tmp_path / ".aig" / "store.db"
    root_signer = Ed25519Signer()
    genesis = create_genesis_manifest(
        domain_id,
        [
            ActorKey(
                "operator:root",
                "root-1",
                root_signer.kind,
                root_signer.signer_id,
                (
                    "actor.authorize",
                    "asset.publish",
                    "contract.publish",
                    "worker.register",
                ),
            )
        ],
        "policy:cross-check",
    )
    worker_signer = Ed25519Signer()
    worker_key = ActorKey(
        worker_id,
        "wk-1",
        worker_signer.kind,
        worker_signer.signer_id,
        ("worker.submit",),
    )
    reg = WorkerRegistration(worker_id, actor_id=worker_id, key_id=worker_key.key_id)
    contract = build_control_plane_contract(
        name=contract_name,
        inputs=(),
        outputs=(f"{contract_name}-out",),
        budget=budget,
    )
    with SQLiteStore(str(db_path)) as store:
        initialize_genesis(store, genesis)
        worker_setup = create_candidate_proposal(
            domain_id=genesis.id,
            actor_id="operator:root",
            key_id="root-1",
            effects=(
                actor_authorization_effect(worker_key),
                worker_registration_effect(reg),
            ),
            signer=root_signer,
            idempotency_key=f"reg:{worker_id}",
        )
        reg_result = publish_candidate(store, worker_setup, genesis=genesis)
        assert reg_result.outcome is Outcome.COMMITTED, reg_result.reason
        contract_setup = create_candidate_proposal(
            domain_id=genesis.id,
            actor_id="operator:root",
            key_id="root-1",
            effects=(contract_declaration_effect(contract),),
            signer=root_signer,
            idempotency_key=f"contract:{contract_name}",
        )
        contract_result = publish_candidate(store, contract_setup, genesis=genesis)
        assert contract_result.outcome is Outcome.COMMITTED, contract_result.reason

    raw_client = TestClient(app)
    recording_client = _RecordingClient(raw_client)
    return _Workspace(
        db_path=db_path,
        genesis=genesis,
        root_signer=root_signer,
        worker_signer=worker_signer,
        worker_key=worker_key,
        contract=contract,
        raw_client=raw_client,
        recording_client=recording_client,
    )


def _make_http_transport(ws: _Workspace) -> HttpTransport:
    return HttpTransport(
        "http://testserver",
        client=ws.recording_client,
        signer=ws.worker_signer,
    )


def _load_quickstart():
    spec = importlib.util.spec_from_file_location(
        "worker_client_quickstart_under_test", QUICKSTART_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_dual_transport_claim_background_renewal_and_commit_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    http_dir = tmp_path / "http"
    local_dir = tmp_path / "local"
    http_dir.mkdir()
    local_dir.mkdir()

    # 1. Real server.app + HttpTransport
    http_ws = _bootstrap_workspace(http_dir, monkeypatch, contract_name="loop")
    http_transport = _make_http_transport(http_ws)
    http_client = WorkerClient(
        http_transport,
        http_ws.worker_signer,
        http_ws.worker_key.actor_id,
        domain_id=http_ws.genesis.id,
        actor_key=http_ws.worker_key,
        lease_seconds=2,
        renewal_interval=0.05,
    )
    http_handle = http_client.claim(contract_id=http_ws.contract.id)
    assert http_handle.claimed
    assert http_handle.outcome is Outcome.COMMITTED
    initial_http_lease = http_handle.lease_until
    with http_handle:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if (
                http_handle.last_renewal_result is not None
                and http_handle.last_renewal_result.outcome is Outcome.COMMITTED
                and http_handle.lease_until != initial_http_lease
            ):
                break
            time.sleep(0.02)
    assert http_handle.last_renewal_result is not None
    assert http_handle.last_renewal_result.outcome is Outcome.COMMITTED
    http_result = http_client.submit_outputs(
        http_handle, {http_ws.contract.outputs[0]: "done-loop"}
    )

    # 2. LocalAppTransport cross-check
    local_ws = _bootstrap_workspace(local_dir, monkeypatch, contract_name="loop")
    with SQLiteStore(str(local_ws.db_path)) as local_store:
        local_transport = LocalAppTransport(local_store, genesis=local_ws.genesis)
        local_client = WorkerClient(
            local_transport,
            local_ws.worker_signer,
            local_ws.worker_key.actor_id,
            domain_id=local_ws.genesis.id,
            actor_key=local_ws.worker_key,
            lease_seconds=2,
            renewal_interval=0.05,
        )
        local_handle = local_client.claim(contract_id=local_ws.contract.id)
        assert local_handle.claimed
        assert local_handle.outcome is Outcome.COMMITTED
        initial_local_lease = local_handle.lease_until
        with local_handle:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if (
                    local_handle.last_renewal_result is not None
                    and local_handle.last_renewal_result.outcome is Outcome.COMMITTED
                    and local_handle.lease_until != initial_local_lease
                ):
                    break
                time.sleep(0.02)
        assert local_handle.last_renewal_result is not None
        assert local_handle.last_renewal_result.outcome is Outcome.COMMITTED
        local_result = local_client.submit_outputs(
            local_handle, {local_ws.contract.outputs[0]: "done-loop"}
        )

    # Cross-check parity
    assert http_result.outcome is local_result.outcome is Outcome.COMMITTED
    assert http_result.ok is local_result.ok is True
    assert http_result.error_code is local_result.error_code is None
    assert http_result.revision is None
    assert {k for k in ("candidate_id", "receipt_id", "head_id", "asset_ids")}.issubset(
        http_result.identifiers.keys()
    )
    assert set(http_result.identifiers.keys()) == set(local_result.identifiers.keys())

    methods_paths = [
        (ex.method, ex.url.removeprefix("http://testserver"), ex.status_code)
        for ex in http_ws.recording_client.exchanges
    ]
    assert methods_paths[0] == ("POST", "/worker/claims", 200)
    assert any(
        method == "POST"
        and path == f"/worker/claims/{quote(http_handle.claim_id, safe='')}/renew"
        and unquote(path) == f"/worker/claims/{http_handle.claim_id}/renew"
        and status == 200
        for method, path, status in methods_paths
    )
    assert methods_paths[-1] == ("POST", "/worker/submissions", 200)
    for exchange in http_ws.recording_client.exchanges:
        _assert_no_revision_in_exchange(exchange)
        assert "authorization" not in exchange.request_headers


def test_dual_transport_business_failure_fail_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _failing_handler(_claim):
        raise WorkerBusinessFailure("missing prerequisite evidence")

    http_dir = tmp_path / "http"
    local_dir = tmp_path / "local"
    http_dir.mkdir()
    local_dir.mkdir()

    http_ws = _bootstrap_workspace(http_dir, monkeypatch, contract_name="fail-case")
    http_client = WorkerClient(
        _make_http_transport(http_ws),
        http_ws.worker_signer,
        http_ws.worker_key.actor_id,
        domain_id=http_ws.genesis.id,
        actor_key=http_ws.worker_key,
    )
    http_res = http_client.run_once(_failing_handler, contract_id=http_ws.contract.id)

    local_ws = _bootstrap_workspace(local_dir, monkeypatch, contract_name="fail-case")
    with SQLiteStore(str(local_ws.db_path)) as local_store:
        local_client = WorkerClient(
            LocalAppTransport(local_store, genesis=local_ws.genesis),
            local_ws.worker_signer,
            local_ws.worker_key.actor_id,
            domain_id=local_ws.genesis.id,
            actor_key=local_ws.worker_key,
        )
        local_res = local_client.run_once(
            _failing_handler, contract_id=local_ws.contract.id
        )

    assert http_res.outcome is local_res.outcome is Outcome.BUSINESS_FAILURE
    assert http_res.ok is local_res.ok is False
    assert http_res.error_code == local_res.error_code == "business_fail"
    assert http_res.revision is None
    assert (
        http_res.data["business_method"] == local_res.data["business_method"] == "fail"
    )
    assert "missing prerequisite evidence" not in json.dumps(http_res.as_dict())
    assert "missing prerequisite evidence" not in json.dumps(local_res.as_dict())

    submit_ex = http_ws.recording_client.exchanges[-1]
    assert submit_ex.method == "POST"
    assert submit_ex.url.endswith("/worker/submissions")
    assert submit_ex.status_code == 422
    assert submit_ex.response_json["outcome"] == Outcome.BUSINESS_FAILURE.value
    for exchange in http_ws.recording_client.exchanges:
        _assert_no_revision_in_exchange(exchange)


def test_dual_transport_response_loss_reconcile_aigworker_and_exact_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    http_dir = tmp_path / "http"
    local_dir = tmp_path / "local"
    http_dir.mkdir()
    local_dir.mkdir()

    # 1. Real server.app: drop POST /worker/submissions response after commit
    http_ws = _bootstrap_workspace(http_dir, monkeypatch, contract_name="reconcile")
    http_client = WorkerClient(
        _make_http_transport(http_ws),
        http_ws.worker_signer,
        http_ws.worker_key.actor_id,
        domain_id=http_ws.genesis.id,
        actor_key=http_ws.worker_key,
    )
    http_handle = http_client.claim(contract_id=http_ws.contract.id)
    assert http_handle.claimed

    http_ws.recording_client.drop_next_response("/worker/submissions")
    lost_result = http_client.submit_outputs(
        http_handle, {http_ws.contract.outputs[0]: "recovered-output"}
    )
    assert lost_result.outcome is Outcome.UNKNOWN_ERROR
    candidate = http_client.last_candidate
    original_bytes = http_client.last_candidate_bytes
    assert candidate is not None and original_bytes is not None
    assert lost_result.identifiers["candidate_id"] == candidate.id

    dropped_ex = http_ws.recording_client.exchanges[-1]
    assert dropped_ex.dropped is True
    assert dropped_ex.status_code == 200
    assert dropped_ex.url.endswith("/worker/submissions")

    # Reconcile via real GET /candidates/{candidate_id} with AigWorker Ed25519 signature (no Operator token)
    sign_calls = 0
    real_sign = http_ws.worker_signer.sign

    def _counting_sign(payload: bytes) -> str:
        nonlocal sign_calls
        sign_calls += 1
        return real_sign(payload)

    monkeypatch.setattr(http_ws.worker_signer, "sign", _counting_sign)

    reconcile_http = http_client.reconcile(candidate.id, claim=http_handle)
    assert sign_calls == 1  # exactly one AigWorker request signature
    assert reconcile_http.outcome is Outcome.COMMITTED
    assert reconcile_http.ok is True
    assert reconcile_http.revision is None
    assert reconcile_http.data["candidate_id"] == candidate.id
    assert reconcile_http.data["committed"] is True

    reconcile_ex = http_ws.recording_client.exchanges[-1]
    assert reconcile_ex.method == "GET"
    assert (
        reconcile_ex.url
        == f"http://testserver/candidates/{quote(candidate.id, safe='')}"
    )
    assert reconcile_ex.status_code == 200
    auth_header = reconcile_ex.request_headers.get("authorization", "")
    assert auth_header.startswith("AigWorker ")
    assert "bearer " not in auth_header.lower()
    _assert_no_revision_in_exchange(reconcile_ex)

    # Exact replay of the original signed CandidateProposal (zero re-signing)
    sign_calls = 0
    replay_http = http_client.replay(candidate, claim=http_handle)
    assert sign_calls == 0
    assert replay_http.outcome is Outcome.COMMITTED
    assert replay_http.ok is True
    assert replay_http.revision is None
    assert (
        json.dumps(
            candidate_proposal_to_dict(candidate), sort_keys=True, ensure_ascii=False
        ).encode("utf-8")
        == original_bytes
    )
    assert replay_http.identifiers["receipt_id"] == reconcile_http.data["receipt_id"]
    assert replay_http.identifiers["head_id"] == reconcile_http.data["head_id"]

    replay_ex = http_ws.recording_client.exchanges[-1]
    assert replay_ex.method == "POST"
    assert replay_ex.url.endswith("/worker/submissions")
    assert replay_ex.status_code == 200
    _assert_no_revision_in_exchange(replay_ex)

    # 2. LocalAppTransport cross-check for reconcile + exact replay
    local_ws = _bootstrap_workspace(local_dir, monkeypatch, contract_name="reconcile")
    with SQLiteStore(str(local_ws.db_path)) as local_store:
        local_client = WorkerClient(
            LocalAppTransport(local_store, genesis=local_ws.genesis),
            local_ws.worker_signer,
            local_ws.worker_key.actor_id,
            domain_id=local_ws.genesis.id,
            actor_key=local_ws.worker_key,
        )
        local_handle = local_client.claim(contract_id=local_ws.contract.id)
        assert local_handle.claimed
        local_submit = local_client.submit_outputs(
            local_handle, {local_ws.contract.outputs[0]: "recovered-output"}
        )
        assert local_submit.outcome is Outcome.COMMITTED
        local_candidate = local_client.last_candidate
        assert local_candidate is not None

        local_reconcile = local_client.reconcile(local_candidate.id, claim=local_handle)
        local_sign_calls = 0
        local_real_sign = local_ws.worker_signer.sign

        def _counting_local_sign(payload: bytes) -> str:
            nonlocal local_sign_calls
            local_sign_calls += 1
            return local_real_sign(payload)

        monkeypatch.setattr(local_ws.worker_signer, "sign", _counting_local_sign)
        local_replay = local_client.replay(local_candidate, claim=local_handle)
        assert local_sign_calls == 0

    assert local_reconcile.outcome is Outcome.COMMITTED
    assert local_replay.outcome is Outcome.COMMITTED
    assert local_replay.identifiers["receipt_id"] == local_reconcile.data["receipt_id"]
    assert local_replay.identifiers["head_id"] == local_reconcile.data["head_id"]
    assert set(reconcile_http.data.keys()) == set(local_reconcile.data.keys())
    _assert_no_revision_leaked(reconcile_http.data)
    assert set(replay_http.identifiers.keys()) == set(local_replay.identifiers.keys())


def test_quickstart_example_runs_against_real_server_and_local_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lines = QUICKSTART_PATH.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 18
    quickstart = _load_quickstart()

    http_dir = tmp_path / "http"
    local_dir = tmp_path / "local"
    http_dir.mkdir()
    local_dir.mkdir()

    http_ws = _bootstrap_workspace(http_dir, monkeypatch, contract_name="quickstart")
    http_result = quickstart.run_worker(
        _make_http_transport(http_ws),
        http_ws.worker_signer,
        http_ws.worker_key,
        http_ws.genesis.id,
    )
    assert http_result.outcome is Outcome.COMMITTED
    assert http_result.ok is True
    assert http_result.revision is None
    assert [
        (ex.method, ex.url.removeprefix("http://testserver"), ex.status_code)
        for ex in http_ws.recording_client.exchanges
    ] == [
        ("POST", "/worker/claims", 200),
        ("POST", "/worker/submissions", 200),
    ]
    for exchange in http_ws.recording_client.exchanges:
        _assert_no_revision_in_exchange(exchange)

    local_ws = _bootstrap_workspace(local_dir, monkeypatch, contract_name="quickstart")
    with SQLiteStore(str(local_ws.db_path)) as local_store:
        local_result = quickstart.run_worker(
            LocalAppTransport(local_store, genesis=local_ws.genesis),
            local_ws.worker_signer,
            local_ws.worker_key,
            local_ws.genesis.id,
        )
    assert local_result.outcome is http_result.outcome is Outcome.COMMITTED
    assert local_result.ok is http_result.ok is True
    assert set(http_result.identifiers.keys()) == set(local_result.identifiers.keys())
