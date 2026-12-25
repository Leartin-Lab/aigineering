"""Tests for the synchronous WorkerClient SDK, dual transports, and quickstart."""

from __future__ import annotations

import ast
import base64
import binascii
import importlib.util
import json
import threading
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx
import pytest

from conftest import candidate_runtime, hosted_worker

from aigineering.agent.mock import MockWorker
from aigineering.app import (
    AppResult,
    Outcome,
    WorkerPrincipal,
    claim_package as app_claim_package,
    reconcile_candidate as app_reconcile_candidate,
    renew_claim as app_renew_claim,
    submit_candidate as app_submit_candidate,
)
from aigineering.client import (
    ClaimLeaseKeeper,
    HttpTransport,
    LocalAppTransport,
    WorkerBusinessFailure,
    WorkerClient,
    build_worker_auth_header,
    classify_http_response,
)
from aigineering.core.actor_facts import load_effective_actor_keys
from aigineering.core.domain import load_genesis
from aigineering.core.signing import DeterministicSigner, Ed25519Signer, Ed25519Verifier
from aigineering.protocol.candidate import (
    ActorKey,
    CandidateProposal,
    candidate_proposal_from_dict,
    create_candidate_proposal,
)
from aigineering.protocol.effect_builders import (
    actor_revocation_effect,
    worker_claim_effect,
)
from aigineering.protocol.types import Asset, Contract
from aigineering.runtime import claim_next_package

REPO_ROOT = Path(__file__).resolve().parents[1]
CLIENT_ROOT = REPO_ROOT / "src" / "aigineering" / "client"
EXAMPLE_PATH = REPO_ROOT / "examples" / "worker_client_quickstart.py"


class _PendingRelay:
    def __init__(self, *, fail: bool = False) -> None:
        self.calls = 0
        self.fail = fail

    def sync(self) -> bool:
        self.calls += 1
        if self.fail:
            raise RuntimeError("relay down")
        return False


def _make_world(
    store,
    *,
    name: str = "task",
    inputs: tuple[str, ...] = (),
    budget: int = 4,
    worker_id: str = "worker:sdk",
    capacity: int = 2,
):
    setup = candidate_runtime(store)
    contract = setup.accept_contract(
        Contract(
            id="",
            name=name,
            inputs=inputs,
            outputs=(f"{name}-out",),
            budget=budget,
        )
    )
    host = hosted_worker(
        store,
        MockWorker(worker_id=worker_id),
        genesis=setup.genesis,
        authority_key=setup.actor_key,
        authority_signer=setup.signer,
    )
    reg = store.get_worker_registration(worker_id)
    assert reg is not None
    if reg.capacity != capacity:
        setup.register_worker(replace(reg, capacity=capacity, version="2"))
    return setup, contract, host


_WORKER_AUTH_KEYS = frozenset(
    {
        "domain_id",
        "worker_id",
        "actor_id",
        "key_id",
        "contract_id",
        "claim_id",
        "epoch",
        "method",
        "path",
        "query",
        "timestamp",
    }
)


def _verify_aig_worker_header(
    request: httpx.Request, store: Any, *, now: float | None = None
) -> WorkerPrincipal | httpx.Response:
    """Strictly verify WP-3B's ``Authorization: AigWorker ...`` header."""
    raw = request.headers.get("authorization", "")
    if not raw:
        return httpx.Response(
            401,
            json={
                "ok": False,
                "outcome": Outcome.AUTH_REJECTED.value,
                "code": "unauthenticated",
                "error_code": "unauthenticated",
                "reason": "Authentication required",
            },
        )
    parts = raw.strip().split(" ", 1)
    if len(parts) != 2 or parts[0] != "AigWorker" or "." not in parts[1]:
        return httpx.Response(
            401,
            json={
                "ok": False,
                "outcome": Outcome.AUTH_REJECTED.value,
                "code": "unauthenticated",
                "error_code": "unauthenticated",
                "reason": "Malformed worker credential",
            },
        )
    payload_b64, signature = parts[1].strip().split(".", 1)
    if not payload_b64 or not signature.startswith("ed25519:"):
        return httpx.Response(
            401,
            json={
                "ok": False,
                "outcome": Outcome.AUTH_REJECTED.value,
                "code": "unauthenticated",
                "error_code": "unauthenticated",
                "reason": "Malformed worker credential",
            },
        )
    padding = "=" * (-len(payload_b64) % 4)
    try:
        payload_bytes = base64.urlsafe_b64decode(
            (payload_b64 + padding).encode("ascii")
        )
        if (
            base64.urlsafe_b64encode(payload_bytes).decode("ascii").rstrip("=")
            != payload_b64
        ):
            raise ValueError("non-canonical base64url")
        claims = json.loads(payload_bytes.decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, ValueError, TypeError):
        return httpx.Response(
            401,
            json={
                "ok": False,
                "outcome": Outcome.AUTH_REJECTED.value,
                "code": "unauthenticated",
                "error_code": "unauthenticated",
                "reason": "Malformed worker credential",
            },
        )
    if not isinstance(claims, dict) or set(claims) != _WORKER_AUTH_KEYS:
        return httpx.Response(
            401,
            json={
                "ok": False,
                "outcome": Outcome.AUTH_REJECTED.value,
                "code": "unauthenticated",
                "error_code": "unauthenticated",
                "reason": "Malformed worker credential",
            },
        )
    for field in (
        "domain_id",
        "worker_id",
        "actor_id",
        "key_id",
        "contract_id",
        "claim_id",
        "method",
        "path",
    ):
        if not isinstance(claims[field], str) or not claims[field].strip():
            return httpx.Response(
                401,
                json={
                    "ok": False,
                    "outcome": Outcome.AUTH_REJECTED.value,
                    "code": "unauthenticated",
                    "error_code": "unauthenticated",
                    "reason": "Malformed worker credential",
                },
            )
    if (
        not isinstance(claims["query"], str)
        or type(claims["epoch"]) is not int
        or claims["epoch"] < 1
        or type(claims["timestamp"]) is not int
    ):
        return httpx.Response(
            401,
            json={
                "ok": False,
                "outcome": Outcome.AUTH_REJECTED.value,
                "code": "unauthenticated",
                "error_code": "unauthenticated",
                "reason": "Malformed worker credential",
            },
        )
    current_time = time.time() if now is None else now
    if abs(current_time - claims["timestamp"]) > 300:
        return httpx.Response(
            401,
            json={
                "ok": False,
                "outcome": Outcome.AUTH_REJECTED.value,
                "code": "unauthenticated",
                "error_code": "unauthenticated",
                "reason": "Worker credential expired",
            },
        )
    # Match Starlette/FastAPI percent-decoded request.url.path and canonical query.
    decoded_path = unquote(request.url.path)
    canonical_query = "&".join(
        f"{key}={value}" for key, value in sorted(request.url.params.multi_items())
    )
    if (
        claims["method"].upper() != request.method.upper()
        or claims["path"] != decoded_path
        or claims["query"] != canonical_query
    ):
        return httpx.Response(
            401,
            json={
                "ok": False,
                "outcome": Outcome.AUTH_REJECTED.value,
                "code": "unauthenticated",
                "error_code": "unauthenticated",
                "reason": "Worker credential does not match request",
            },
        )
    genesis = load_genesis(store)
    if claims["domain_id"] != genesis.id:
        return httpx.Response(
            403,
            json={
                "ok": False,
                "outcome": Outcome.AUTH_REJECTED.value,
                "code": "forbidden",
                "error_code": "forbidden",
                "reason": "Cross-domain access is forbidden",
            },
        )
    actor_key = next(
        (
            key
            for key in load_effective_actor_keys(store, genesis)
            if key.actor_id == claims["actor_id"] and key.key_id == claims["key_id"]
        ),
        None,
    )
    if (
        actor_key is None
        or actor_key.revoked
        or actor_key.kind != "ed25519"
        or not Ed25519Verifier().verify(payload_bytes, signature, actor_key.public_key)
    ):
        return httpx.Response(
            401,
            json={
                "ok": False,
                "outcome": Outcome.AUTH_REJECTED.value,
                "code": "unauthenticated",
                "error_code": "unauthenticated",
                "reason": "Worker credential verification failed",
            },
        )
    if (
        "worker.submit" not in actor_key.capabilities
        or claims["worker_id"] != claims["actor_id"]
    ):
        return httpx.Response(
            403,
            json={
                "ok": False,
                "outcome": Outcome.AUTH_REJECTED.value,
                "code": "forbidden",
                "error_code": "forbidden",
                "reason": "Principal lacks worker authorization",
            },
        )
    registration = store.get_worker_registration(claims["worker_id"])
    if (
        registration is None
        or not registration.enabled
        or registration.actor_id != claims["actor_id"]
        or registration.key_id != claims["key_id"]
    ):
        return httpx.Response(
            403,
            json={
                "ok": False,
                "outcome": Outcome.AUTH_REJECTED.value,
                "code": "forbidden",
                "error_code": "forbidden",
                "reason": "Worker registration is disabled or mismatched",
            },
        )
    return WorkerPrincipal(
        domain_id=genesis.id,
        worker_id=claims["worker_id"],
        actor_id=claims["actor_id"],
        key_id=claims["key_id"],
        contract_id=claims["contract_id"],
        claim_id=claims["claim_id"],
        epoch=claims["epoch"],
    )


def _http_bridge_transport(
    store,
    *,
    genesis,
    worker_id: str,
    actor_key: ActorKey,
    collaboration: Any = None,
    recorded_requests: list[httpx.Request] | None = None,
    inject_revision_leak: bool = False,
    on_submit: Any = None,
    status_override: dict[str, int] | None = None,
) -> tuple[HttpTransport, httpx.Client]:
    """Minimal WP-1 §3.2/§3.3 HTTP mock backed by real `aigineering.app` ops."""
    del worker_id, actor_key

    def _json_response(
        result: AppResult, *, default_ok_status: int = 200
    ) -> httpx.Response:
        if result.outcome is Outcome.COMMITTED:
            status = default_ok_status
        elif result.outcome is Outcome.PENDING_RELAY:
            status = 503
        elif result.outcome is Outcome.AUTH_REJECTED:
            status = 401 if result.error_code == "authentication_rejected" else 403
        elif result.outcome is Outcome.BUSINESS_FAILURE:
            status = (
                409
                if result.error_code
                in {"no_eligible_contract", "claim_renewal_rejected"}
                else 422
            )
        else:
            status = 503
        payload = result.as_dict(include_revision=False)
        payload["code"] = result.error_code or result.outcome.value
        if result.outcome is Outcome.PENDING_RELAY:
            payload["facts_retained"] = True
            payload["candidate_accepted"] = True
        headers: dict[str, str] = {}
        if inject_revision_leak:
            payload["revision"] = 999
            headers["X-Aig-Revision"] = "999"
        return httpx.Response(status, json=payload, headers=headers)

    def _handle(request: httpx.Request) -> httpx.Response:
        if recorded_requests is not None:
            recorded_requests.append(request)
        path = request.url.path
        if request.method == "POST" and path == "/worker/claims":
            cand = candidate_proposal_from_dict(json.loads(request.content))
            res = app_claim_package(
                store,
                cand,
                claim_next=claim_next_package,
                collaboration=collaboration,
                genesis=genesis,
            )
            return _json_response(res)
        if (
            request.method == "POST"
            and path.startswith("/worker/claims/")
            and path.endswith("/renew")
        ):
            claim_id = unquote(path[len("/worker/claims/") : -len("/renew")])
            cand = candidate_proposal_from_dict(json.loads(request.content))
            res = app_renew_claim(
                store,
                cand,
                claim_id=claim_id,
                collaboration=collaboration,
                genesis=genesis,
            )
            return _json_response(res)
        if request.method == "POST" and path == "/worker/submissions":
            cand = candidate_proposal_from_dict(json.loads(request.content))
            if on_submit is not None:
                override = on_submit(cand, request)
                if override is not None:
                    return override
            res = app_submit_candidate(
                store, cand, collaboration=collaboration, genesis=genesis
            )
            status = (
                status_override.get(res.outcome.value, 200)
                if status_override and res.outcome is Outcome.COMMITTED
                else 200
            )
            return _json_response(res, default_ok_status=status)
        if request.method == "GET" and path.startswith("/candidates/"):
            candidate_id = unquote(path[len("/candidates/") :])
            verified = _verify_aig_worker_header(request, store)
            if isinstance(verified, httpx.Response):
                return verified
            res = app_reconcile_candidate(store, candidate_id, verified)
            return _json_response(res)
        return httpx.Response(404, json={"detail": "not_found"})

    http_client = httpx.Client(
        transport=httpx.MockTransport(_handle), base_url="http://aig.test"
    )
    return HttpTransport("http://aig.test", client=http_client), http_client


def _load_example_module():
    spec = importlib.util.spec_from_file_location(
        "worker_client_quickstart", EXAMPLE_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _assert_no_forbidden_imports(root: Path) -> list[str]:
    forbidden_prefixes = (
        "aigineering.cli",
        "aigineering.server",
        "aigineering.local_identity",
        "aigineering.local_fleet",
        "aigineering.fleet_service",
        "aigineering.business",
        "aigineering.agent.llm",
        "openai",
        "anthropic",
    )
    forbidden_names = {"SQLiteStore", "generate_keypair"}
    found: list[str] = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(REPO_ROOT / "src").with_suffix("")
        module = ".".join(rel.parts)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if any(
                        alias.name == p or alias.name.startswith(f"{p}.")
                        for p in forbidden_prefixes
                    ):
                        found.append(f"{path}:{node.lineno}:{alias.name}")
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0:
                    base = node.module.split(".") if node.module else []
                else:
                    pkg = module.split(".")[:-1]
                    base = pkg[: len(pkg) - (node.level - 1)]
                    if node.module:
                        base.extend(node.module.split("."))
                for alias in node.names:
                    qualified = (
                        ".".join(base)
                        if alias.name == "*"
                        else ".".join((*base, alias.name))
                    )
                    if alias.name in forbidden_names or any(
                        qualified == p or qualified.startswith(f"{p}.")
                        for p in forbidden_prefixes
                    ):
                        found.append(f"{path}:{node.lineno}:{qualified}")
    return found


def test_client_package_has_no_forbidden_imports():
    py_files = list(CLIENT_ROOT.rglob("*.py"))
    assert py_files
    assert _assert_no_forbidden_imports(CLIENT_ROOT) == []


def test_constructor_requires_explicit_valid_signer_and_identity(temp_sqlite_store):
    setup, _contract, host = _make_world(temp_sqlite_store)
    transport = LocalAppTransport(temp_sqlite_store, genesis=setup.genesis)

    with pytest.raises(ValueError, match="Signer"):
        WorkerClient(
            transport,
            None,  # type: ignore[arg-type]
            host.worker_id,
            actor_key=host.actor_key,
        )
    with pytest.raises(ValueError, match="non-deterministic"):
        WorkerClient(
            transport,
            DeterministicSigner("worker:sdk"),
            host.worker_id,
            key_id="k1",
        )
    with pytest.raises(ValueError, match="actor_key or key_id"):
        WorkerClient(transport, host.signer, host.worker_id)
    with pytest.raises(ValueError, match="does not match actor_key"):
        WorkerClient(
            transport,
            Ed25519Signer(),
            host.worker_id,
            actor_key=host.actor_key,
        )
    with pytest.raises(ValueError, match="worker_id"):
        WorkerClient(
            transport,
            host.signer,
            "   ",
            actor_key=host.actor_key,
        )
    with pytest.raises(ValueError, match="lease_seconds"):
        WorkerClient(
            transport,
            host.signer,
            host.worker_id,
            actor_key=host.actor_key,
            lease_seconds=0,
        )
    with pytest.raises(ValueError, match="lease_seconds"):
        WorkerClient(
            transport,
            host.signer,
            host.worker_id,
            actor_key=host.actor_key,
            lease_seconds=True,  # type: ignore[arg-type]
        )
    # Missing domain_id fails cleanly before claiming (HTTP transport has no domain_id).
    http_client = httpx.Client(
        transport=httpx.MockTransport(lambda _r: httpx.Response(500)),
        base_url="http://aig.test",
    )
    try:
        client = WorkerClient(
            HttpTransport("http://aig.test", client=http_client),
            host.signer,
            host.worker_id,
            actor_key=host.actor_key,
        )
        with pytest.raises(ValueError, match="domain_id"):
            client.claim()
    finally:
        http_client.close()


def test_http_transport_never_receives_private_key_and_strips_revision(
    temp_sqlite_store,
):
    setup, _contract, host = _make_world(temp_sqlite_store, name="wire")
    requests: list[httpx.Request] = []
    transport, http_client = _http_bridge_transport(
        temp_sqlite_store,
        genesis=setup.genesis,
        worker_id=host.worker_id,
        actor_key=host.actor_key,
        recorded_requests=requests,
        inject_revision_leak=True,
    )
    try:
        client = WorkerClient(
            transport,
            host.signer,
            host.worker_id,
            domain_id=setup.genesis.id,
            actor_key=host.actor_key,
        )
        result = client.run_once(lambda c: {c.contract.outputs[0]: "safe-value"})
        assert result.outcome is Outcome.COMMITTED
        assert result.revision is None
        assert "revision" not in result.as_dict()
        reconciled = client.reconcile(result.identifiers["candidate_id"])
        assert reconciled.outcome is Outcome.COMMITTED
        assert reconciled.revision is None
        assert "revision" not in reconciled.as_dict()
        assert [req.url.path for req in requests] == [
            "/worker/claims",
            "/worker/submissions",
            f"/candidates/{result.identifiers['candidate_id']}",
        ]
        reconcile_auth = requests[2].headers.get("authorization", "")
        assert reconcile_auth.startswith("AigWorker ")
        private_hex = host.signer.private_key_hex
        for req in requests:
            body_text = req.content.decode("utf-8")
            assert private_hex not in body_text
            assert private_hex not in str(dict(req.headers))
            assert "private_key" not in body_text
    finally:
        http_client.close()


def test_http_reconcile_aig_worker_auth_rejects_missing_and_tampered_headers(
    temp_sqlite_store,
):
    setup, contract, host = _make_world(temp_sqlite_store, name="reconcile-auth")
    transport, http_client = _http_bridge_transport(
        temp_sqlite_store,
        genesis=setup.genesis,
        worker_id=host.worker_id,
        actor_key=host.actor_key,
    )
    try:
        client = WorkerClient(
            transport,
            host.signer,
            host.worker_id,
            domain_id=setup.genesis.id,
            actor_key=host.actor_key,
        )
        handle = client.claim(contract_id=contract.id)
        assert handle.claimed
        submitted = client.submit_outputs(handle, {contract.outputs[0]: "verified"})
        assert submitted.outcome is Outcome.COMMITTED
        candidate_id = submitted.identifiers["candidate_id"]
        principal = WorkerPrincipal(
            domain_id=setup.genesis.id,
            worker_id=host.worker_id,
            actor_id=host.actor_key.actor_id,
            key_id=host.actor_key.key_id,
            contract_id=handle.contract_id,
            claim_id=handle.claim_id,
            epoch=handle.claim_epoch,
        )

        # Valid signed header via WorkerClient succeeds with no Operator token.
        ok = client.reconcile(candidate_id, claim=handle)
        assert ok.outcome is Outcome.COMMITTED
        assert ok.data["candidate_id"] == candidate_id

        # Missing Authorization header returns 401 unauthenticated.
        missing = transport.reconcile_candidate(candidate_id)
        assert missing.outcome is Outcome.AUTH_REJECTED
        assert missing.error_code == "unauthenticated"

        # Tampered payload bytes or wrong signature fails verification (401).
        valid_header = build_worker_auth_header(
            principal,
            host.signer,
            method="GET",
            path=f"/candidates/{candidate_id}",
            query="",
        )
        b64, sig = valid_header.split(" ", 1)[1].split(".", 1)
        tampered_claims = json.loads(
            base64.urlsafe_b64decode((b64 + "=" * (-len(b64) % 4)).encode("ascii"))
        )
        tampered_claims["epoch"] += 1
        tampered_b64 = (
            base64.urlsafe_b64encode(
                json.dumps(
                    tampered_claims, sort_keys=True, separators=(",", ":")
                ).encode("utf-8")
            )
            .decode("ascii")
            .rstrip("=")
        )
        tampered_transport = HttpTransport(
            "http://aig.test",
            client=http_client,
            headers={"Authorization": f"AigWorker {tampered_b64}.{sig}"},
        )
        tampered = tampered_transport.reconcile_candidate(candidate_id)
        assert tampered.outcome is Outcome.AUTH_REJECTED
        assert tampered.error_code == "unauthenticated"

        # Wrong path binding fails verification (401).
        wrong_path = build_worker_auth_header(
            principal,
            host.signer,
            method="GET",
            path="/candidates/other-id",
            query="",
        )
        wrong_path_transport = HttpTransport(
            "http://aig.test",
            client=http_client,
            headers={"Authorization": wrong_path},
        )
        bad_path = wrong_path_transport.reconcile_candidate(candidate_id)
        assert bad_path.outcome is Outcome.AUTH_REJECTED
        assert bad_path.error_code == "unauthenticated"

        # Wrong Ed25519 signer fails verification (401).
        stranger = transport.reconcile_candidate(
            candidate_id, principal=principal, signer=Ed25519Signer()
        )
        assert stranger.outcome is Outcome.AUTH_REJECTED
        assert stranger.error_code == "unauthenticated"

        # Expired timestamp fails verification (401).
        expired_header = build_worker_auth_header(
            principal,
            host.signer,
            method="GET",
            path=f"/candidates/{candidate_id}",
            query="",
            timestamp=int(time.time()) - 600,
        )
        expired_transport = HttpTransport(
            "http://aig.test",
            client=http_client,
            headers={"Authorization": expired_header},
        )
        expired = expired_transport.reconcile_candidate(candidate_id)
        assert expired.outcome is Outcome.AUTH_REJECTED
        assert expired.error_code == "unauthenticated"

        # Existing lowercase Authorization header is overridden cleanly (no duplicates).
        override_transport = HttpTransport(
            "http://aig.test",
            client=http_client,
            headers={"authorization": "Bearer stale-operator-token"},
        )
        overridden = override_transport.reconcile_candidate(
            candidate_id, principal=principal, signer=host.signer
        )
        assert overridden.outcome is Outcome.COMMITTED
    finally:
        http_client.close()


def test_build_worker_auth_header_matches_wp3b_canonical_wire_format(
    temp_sqlite_store,
):
    setup, contract, host = _make_world(temp_sqlite_store, name="wire-format")
    principal = WorkerPrincipal(
        domain_id=setup.genesis.id,
        worker_id=host.worker_id,
        actor_id=host.actor_key.actor_id,
        key_id=host.actor_key.key_id,
        contract_id=contract.id,
        claim_id="claim-1",
        epoch=1,
    )
    header = build_worker_auth_header(
        principal,
        host.signer,
        method="get",
        path="/candidates/candidate:v1:abc",
        query="",
        timestamp=1_700_000_000,
    )
    scheme, token = header.split(" ", 1)
    assert scheme == "AigWorker"
    b64, sig = token.split(".", 1)
    assert "=" not in b64
    assert sig.startswith("ed25519:")
    raw = base64.urlsafe_b64decode((b64 + "=" * (-len(b64) % 4)).encode("ascii"))
    claims = json.loads(raw.decode("utf-8"))
    assert claims == {
        "domain_id": setup.genesis.id,
        "worker_id": host.worker_id,
        "actor_id": host.actor_key.actor_id,
        "key_id": host.actor_key.key_id,
        "contract_id": contract.id,
        "claim_id": "claim-1",
        "epoch": 1,
        "method": "GET",
        "path": "/candidates/candidate:v1:abc",
        "query": "",
        "timestamp": 1_700_000_000,
    }
    assert Ed25519Verifier().verify(raw, sig, host.actor_key.public_key)
    with pytest.raises(ValueError, match="Ed25519"):
        build_worker_auth_header(
            principal,
            DeterministicSigner("worker:sdk"),
            method="GET",
            path="/candidates/x",
        )
    with pytest.raises(ValueError, match="Ed25519"):
        HttpTransport("http://aig.test", signer=DeterministicSigner("worker:sdk"))


@pytest.mark.parametrize("mode", ["local", "http"])
def test_dual_transport_five_outcomes_and_exact_replay(temp_sqlite_store, mode: str):
    setup, contract, host = _make_world(temp_sqlite_store, name=f"outcomes-{mode}")
    relay_holder: list[Any] = [None]
    http_client = None
    if mode == "local":

        class _SwitchRelay:
            def sync(self) -> bool:
                if relay_holder[0] is None:
                    return True
                return relay_holder[0].sync()

        transport = LocalAppTransport(
            temp_sqlite_store, genesis=setup.genesis, collaboration=_SwitchRelay()
        )
    else:

        class _SwitchRelay:
            def sync(self) -> bool:
                if relay_holder[0] is None:
                    return True
                return relay_holder[0].sync()

        transport, http_client = _http_bridge_transport(
            temp_sqlite_store,
            genesis=setup.genesis,
            worker_id=host.worker_id,
            actor_key=host.actor_key,
            collaboration=_SwitchRelay(),
        )
    try:
        client = WorkerClient(
            transport,
            host.signer,
            host.worker_id,
            domain_id=setup.genesis.id,
            actor_key=host.actor_key,
        )

        # 1. COMMITTED
        committed = client.run_once(
            lambda c: {c.contract.outputs[0]: f"ok-{mode}"}, contract_id=contract.id
        )
        assert committed.outcome is Outcome.COMMITTED
        assert committed.revision is None
        assert committed.identifiers["candidate_id"]
        assert committed.identifiers["receipt_id"]
        assert committed.identifiers["head_id"]
        assert committed.identifiers["claim_id"]
        assert committed.identifiers["asset_ids"]
        reconciled = client.reconcile(committed.identifiers["candidate_id"])
        assert reconciled.outcome is Outcome.COMMITTED
        assert reconciled.data["committed"] is True
        assert reconciled.data["candidate_id"] == committed.identifiers["candidate_id"]
        assert reconciled.revision is None

        # 2. BUSINESS_FAILURE (no eligible contract after completion)
        no_work = client.run_once(lambda c: {c.contract.outputs[0]: "unused"})
        assert no_work.outcome is Outcome.BUSINESS_FAILURE
        assert no_work.error_code == "no_eligible_contract"

        # 3. BUSINESS_FAILURE (explicit signed /fail) + exact replay
        fail_contract = setup.accept_contract(
            Contract(
                id="",
                name=f"fail-{mode}",
                outputs=(f"fail-{mode}-out",),
                budget=4,
            )
        )
        fail_handle = client.claim(contract_id=fail_contract.id)
        assert fail_handle.claimed
        fail_result = client.fail(fail_handle, "sealed business detail")
        assert fail_result.outcome is Outcome.BUSINESS_FAILURE
        assert fail_result.error_code == "business_fail"
        assert fail_result.data["business_method"] == "fail"
        assert fail_result.data["candidate_accepted"] is True
        assert fail_result.data["facts_retained"] is True
        assert fail_result.identifiers["receipt_id"]
        assert fail_result.identifiers["head_id"]
        assert "sealed business detail" not in str(fail_result.as_dict())
        assert fail_handle.last_candidate is not None
        replayed_fail = client.replay(fail_handle.last_candidate)
        assert replayed_fail.outcome is Outcome.BUSINESS_FAILURE
        assert replayed_fail.data["duplicate"] is True
        assert replayed_fail.identifiers == fail_result.identifiers

        # 4. PENDING_RELAY (SQLite committed, relay pending, preserves exact IDs)
        pending_contract = setup.accept_contract(
            Contract(
                id="",
                name=f"pending-{mode}",
                outputs=(f"pending-{mode}-out",),
                budget=4,
            )
        )
        pending_handle = client.claim(contract_id=pending_contract.id)
        assert pending_handle.claimed
        relay_holder[0] = _PendingRelay()
        pending = client.submit_outputs(
            pending_handle, {pending_contract.outputs[0]: "retained"}
        )
        assert pending.outcome is Outcome.PENDING_RELAY
        assert pending.relay_pending is True
        assert pending.error_code == "redis_sync_pending"
        assert pending.revision is None
        assert pending.identifiers["candidate_id"] == pending_handle.last_candidate.id
        assert pending.identifiers["receipt_id"]
        assert pending.identifiers["head_id"]
        assert pending.identifiers["claim_id"] == pending_handle.claim_id
        assert pending.data["facts_retained"] is True
        assert pending.data["candidate_accepted"] is True

        # Pending on claim returns PENDING_RELAY directly in run_once without running handler
        claim_pending_contract = setup.accept_contract(
            Contract(
                id="",
                name=f"claim-pending-{mode}",
                outputs=(f"claim-pending-{mode}-out",),
                budget=4,
            )
        )
        handler_called = False

        def _should_not_run(_claim):
            nonlocal handler_called
            handler_called = True
            return {claim_pending_contract.outputs[0]: "x"}

        claim_pending = client.run_once(
            _should_not_run, contract_id=claim_pending_contract.id
        )
        assert claim_pending.outcome is Outcome.PENDING_RELAY
        assert claim_pending.relay_pending is True
        assert claim_pending.identifiers["claim_id"]
        assert handler_called is False

        # 5. AUTH_REJECTED (bad domain / revoked key)
        relay_holder[0] = None
        bad_domain_client = WorkerClient(
            transport,
            host.signer,
            host.worker_id,
            domain_id="wrong-domain",
            actor_key=host.actor_key,
        )
        auth_fail = bad_domain_client.claim()
        assert not auth_fail.claimed
        assert auth_fail.outcome is Outcome.AUTH_REJECTED
    finally:
        if http_client is not None:
            http_client.close()


def test_unknown_error_preserves_original_signed_candidate_and_replays_without_resign(
    temp_sqlite_store,
):
    setup, contract, host = _make_world(temp_sqlite_store, name="replay-unknown")
    attempts = 0
    seen_ids: list[str] = []
    seen_signatures: list[str] = []

    def _flaky_submit(cand: CandidateProposal, _req: httpx.Request):
        nonlocal attempts
        attempts += 1
        seen_ids.append(cand.id)
        seen_signatures.append(cand.signature)
        if attempts == 1:
            # Server actually committed before the response timed out!
            app_submit_candidate(temp_sqlite_store, cand, genesis=setup.genesis)
            raise httpx.ReadTimeout("simulated network timeout")
        return None  # Let normal bridge replay the exact signed Candidate

    transport, http_client = _http_bridge_transport(
        temp_sqlite_store,
        genesis=setup.genesis,
        worker_id=host.worker_id,
        actor_key=host.actor_key,
        on_submit=_flaky_submit,
    )
    sign_calls = 0
    orig_sign = host.signer.sign

    def _counting_sign(data: bytes) -> str:
        nonlocal sign_calls
        sign_calls += 1
        return orig_sign(data)

    host.signer.sign = _counting_sign  # type: ignore[method-assign]
    try:
        client = WorkerClient(
            transport,
            host.signer,
            host.worker_id,
            domain_id=setup.genesis.id,
            actor_key=host.actor_key,
        )
        handle = client.claim(contract_id=contract.id)
        assert handle.claimed
        first = client.submit_outputs(handle, {contract.outputs[0]: "once-only"})
        assert first.outcome is Outcome.UNKNOWN_ERROR
        assert first.error_code == "result_unknown"
        assert handle.last_candidate is not None
        assert handle.last_candidate_bytes is not None
        assert first.identifiers["candidate_id"] == handle.last_candidate.id
        sign_calls_before_reconcile = sign_calls

        # Reconcile signs the AigWorker HTTP header and sees the committed candidate.
        reconciled = client.reconcile(handle.last_candidate.id, claim=handle)
        assert reconciled.outcome is Outcome.COMMITTED
        assert reconciled.data["candidate_id"] == handle.last_candidate.id
        assert sign_calls == sign_calls_before_reconcile + 1
        sign_calls_before_replay = sign_calls

        # Exact replay sends the ORIGINAL signed Candidate with zero extra signing.
        replayed = client.replay(handle.last_candidate, claim=handle)
        assert replayed.outcome is Outcome.COMMITTED
        assert replayed.data["duplicate"] is True
        assert sign_calls == sign_calls_before_replay
        assert seen_ids == [handle.last_candidate.id, handle.last_candidate.id]
        assert seen_signatures == [
            handle.last_candidate.signature,
            handle.last_candidate.signature,
        ]
    finally:
        http_client.close()


def test_run_once_worker_business_failure_submits_signed_fail(temp_sqlite_store):
    setup, contract, host = _make_world(temp_sqlite_store, name="biz-exc")
    client = WorkerClient(
        LocalAppTransport(temp_sqlite_store, genesis=setup.genesis),
        host.signer,
        host.worker_id,
        actor_key=host.actor_key,
    )

    def _handler(_claim):
        raise WorkerBusinessFailure("cannot fulfill input")

    res = client.run_once(_handler, contract_id=contract.id)
    assert res.outcome is Outcome.BUSINESS_FAILURE
    assert res.error_code == "business_fail"
    assert res.data["business_method"] == "fail"
    assert "cannot fulfill input" not in str(res.as_dict())


def test_single_renewal_thread_and_concurrent_start_is_idempotent():
    started = threading.Event()
    calls = 0
    calls_lock = threading.Lock()

    def _renew() -> AppResult:
        nonlocal calls
        with calls_lock:
            calls += 1
        started.set()
        return AppResult(
            Outcome.COMMITTED, data={"lease_until": "2099-01-01T00:00:00+00:00"}
        )

    keeper = ClaimLeaseKeeper(renew_fn=_renew, lease_seconds=60, interval=0.02)
    results: list[bool] = []
    barrier = threading.Barrier(6)

    def _start() -> None:
        barrier.wait(timeout=2)
        results.append(keeper.start())

    threads = [threading.Thread(target=_start) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=2)

    assert results.count(True) == 1
    assert results.count(False) == 5
    assert started.wait(timeout=2)
    assert keeper.stop(timeout=2) is True
    assert keeper.running is False
    # Never restarts after stopping.
    assert keeper.start() is False
    assert calls >= 1


def test_lease_loss_notifies_and_blocks_final_submission(temp_sqlite_store):
    setup, contract, host = _make_world(temp_sqlite_store, name="lease-lost")
    lost_results: list[AppResult] = []
    submit_called = False

    class _WrappingTransport(LocalAppTransport):
        def renew_claim(self, claim_id: str, candidate: CandidateProposal) -> AppResult:
            return AppResult(
                Outcome.AUTH_REJECTED,
                error_code="authentication_rejected",
                reason="key revoked",
                identifiers={"claim_id": claim_id},
            )

        def submit_candidate(self, candidate: CandidateProposal) -> AppResult:
            nonlocal submit_called
            submit_called = True
            return super().submit_candidate(candidate)

    def _noisy_callback(result: AppResult) -> None:
        lost_results.append(result)
        raise RuntimeError("callback bug must not hang thread")

    client = WorkerClient(
        _WrappingTransport(temp_sqlite_store, genesis=setup.genesis),
        host.signer,
        host.worker_id,
        actor_key=host.actor_key,
        renewal_interval=0.02,
        on_lease_lost=_noisy_callback,
    )

    def _handler(claim):
        assert claim.lease_lost_event.wait(timeout=2)
        return {claim.contract.outputs[0]: "should-not-submit"}

    result = client.run_once(_handler, contract_id=contract.id)
    assert result.outcome is Outcome.AUTH_REJECTED
    assert result.data["lease_lost"] is True
    assert result.identifiers["claim_id"]
    assert len(lost_results) == 1
    assert submit_called is False


def test_renewal_pending_relay_updates_lease_and_continues():
    renewed_events: list[AppResult] = []
    count = 0

    def _renew() -> AppResult:
        nonlocal count
        count += 1
        return AppResult(
            Outcome.PENDING_RELAY,
            data={"lease_until": f"2099-01-01T00:00:0{count}+00:00"},
            error_code="redis_sync_pending",
            reason="relay_not_current",
        )

    done = threading.Event()

    def _on_renewed(res: AppResult) -> None:
        renewed_events.append(res)
        if len(renewed_events) >= 2:
            done.set()

    keeper = ClaimLeaseKeeper(
        renew_fn=_renew,
        lease_seconds=60,
        interval=0.02,
        on_lease_renewed=_on_renewed,
    )
    assert keeper.start() is True
    assert done.wait(timeout=2)
    assert keeper.lost is False
    assert keeper.stop(timeout=2) is True
    assert all(ev.outcome is Outcome.PENDING_RELAY for ev in renewed_events)


def test_stop_timeout_refuses_concurrent_submit(temp_sqlite_store):
    setup, contract, host = _make_world(temp_sqlite_store, name="stop-timeout")
    in_renew = threading.Event()
    release_renew = threading.Event()
    submit_called = False

    class _HangingRenewTransport(LocalAppTransport):
        def renew_claim(self, claim_id: str, candidate: CandidateProposal) -> AppResult:
            in_renew.set()
            release_renew.wait(timeout=3)
            return AppResult(Outcome.COMMITTED, data={"claim_id": claim_id})

        def submit_candidate(self, candidate: CandidateProposal) -> AppResult:
            nonlocal submit_called
            submit_called = True
            return super().submit_candidate(candidate)

    client = WorkerClient(
        _HangingRenewTransport(temp_sqlite_store, genesis=setup.genesis),
        host.signer,
        host.worker_id,
        actor_key=host.actor_key,
        renewal_interval=0.02,
        stop_timeout=0.05,
    )
    try:

        def _handler(claim):
            assert in_renew.wait(timeout=2)
            return {claim.contract.outputs[0]: "unsafe-concurrent"}

        result = client.run_once(_handler, contract_id=contract.id)
        assert result.outcome is Outcome.UNKNOWN_ERROR
        assert result.error_code == "lease_keeper_stop_timeout"
        assert submit_called is False
    finally:
        release_renew.set()
        if client.last_claim is not None:
            assert client.last_claim.stop_renewal(timeout=2) is True


def test_local_transport_revoked_key_is_auth_rejected(temp_sqlite_store):
    signer = Ed25519Signer()
    admin = ActorKey(
        "test:revoker",
        "admin-k1",
        signer.kind,
        signer.signer_id,
        ("actor.authorize", "actor.revoke", "contract.publish", "worker.register"),
    )
    from aigineering.core.domain import initialize_genesis
    from aigineering.protocol.candidate import create_genesis_manifest

    genesis = create_genesis_manifest("sdk-revoke", (admin,), "policy:sdk-revoke")
    initialize_genesis(temp_sqlite_store, genesis)
    setup = candidate_runtime(
        temp_sqlite_store, genesis=genesis, actor_key=admin, signer=signer
    )
    host = hosted_worker(
        temp_sqlite_store,
        MockWorker(worker_id="worker:revoked"),
        genesis=genesis,
        authority_key=admin,
        authority_signer=signer,
    )
    decision = setup.publisher.publish(
        (
            actor_revocation_effect(
                host.actor_key.actor_id, host.actor_key.key_id, "rotated"
            ),
        ),
        idempotency_key="revoke-worker",
    )
    assert decision.accepted
    client = WorkerClient(
        LocalAppTransport(temp_sqlite_store, genesis=genesis),
        host.signer,
        host.worker_id,
        actor_key=host.actor_key,
    )
    handle = client.claim()
    assert not handle.claimed
    assert handle.outcome is Outcome.AUTH_REJECTED


def test_http_response_classifier_covers_all_wp1_rules():
    # Committed 200
    ok = classify_http_response(
        200,
        json.dumps(
            {
                "ok": True,
                "outcome": "committed",
                "code": "committed",
                "identifiers": {"candidate_id": "c1", "receipt_id": "r1"},
                "revision": 42,
            }
        ),
    )
    assert ok.outcome is Outcome.COMMITTED
    assert ok.error_code is None
    assert ok.revision is None
    assert ok.identifiers == {"candidate_id": "c1", "receipt_id": "r1"}

    # Pending relay 503 with top-level flags & IDs
    pending = classify_http_response(
        503,
        json.dumps(
            {
                "ok": False,
                "outcome": "pending_relay",
                "code": "redis_sync_pending",
                "facts_retained": True,
                "candidate_accepted": True,
                "candidate_id": "c2",
                "receipt_id": "r2",
                "head_id": "h2",
                "revision": 43,
            }
        ),
    )
    assert pending.outcome is Outcome.PENDING_RELAY
    assert pending.relay_pending is True
    assert pending.revision is None
    assert pending.data == {"facts_retained": True, "candidate_accepted": True}
    assert pending.identifiers == {
        "candidate_id": "c2",
        "receipt_id": "r2",
        "head_id": "h2",
    }

    # Authenticated business rejection 422 is NOT auth_rejected
    biz = classify_http_response(
        422,
        json.dumps(
            {
                "ok": False,
                "outcome": "business_failure",
                "code": "candidate_rejected",
                "reason": "policy failed",
                "rejection_id": "rej1",
            }
        ),
    )
    assert biz.outcome is Outcome.BUSINESS_FAILURE
    assert biz.error_code == "candidate_rejected"
    assert biz.identifiers["rejection_id"] == "rej1"

    # Auth rejection 401/403
    unauth = classify_http_response(401, json.dumps({"detail": "missing token"}))
    assert unauth.outcome is Outcome.AUTH_REJECTED
    assert unauth.error_code == "unauthenticated"
    forbid = classify_http_response(403, json.dumps({"detail": "forbidden"}))
    assert forbid.outcome is Outcome.AUTH_REJECTED
    assert forbid.error_code == "forbidden"

    # Unknown 500, malformed 200, and inconsistent committed status
    srv_err = classify_http_response(502, "bad gateway", candidate_id="c3")
    assert srv_err.outcome is Outcome.UNKNOWN_ERROR
    assert srv_err.identifiers == {"candidate_id": "c3"}
    malformed = classify_http_response(200, "not-json", candidate_id="c4")
    assert malformed.outcome is Outcome.UNKNOWN_ERROR
    assert malformed.error_code == "invalid_response"
    assert malformed.identifiers == {"candidate_id": "c4"}
    inconsistent = classify_http_response(
        503,
        json.dumps({"ok": True, "outcome": "committed", "code": "committed"}),
        candidate_id="c5",
    )
    assert inconsistent.outcome is Outcome.UNKNOWN_ERROR
    assert inconsistent.identifiers == {"candidate_id": "c5"}


def test_http_transport_stdlib_urllib_roundtrip_and_validation(temp_sqlite_store):
    with pytest.raises(ValueError, match="base_url"):
        HttpTransport("ftp://example.com")
    with pytest.raises(ValueError, match="timeout"):
        HttpTransport("http://127.0.0.1:1", timeout=0)

    setup, contract, host = _make_world(temp_sqlite_store, name="urllib")
    received_paths: list[str] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, _format: str, *_args: Any) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802
            received_paths.append(self.path)
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            cand = candidate_proposal_from_dict(json.loads(raw))
            if self.path == "/worker/claims":
                res = app_claim_package(
                    temp_sqlite_store,
                    cand,
                    claim_next=claim_next_package,
                    genesis=setup.genesis,
                )
            elif self.path == "/worker/submissions":
                res = app_submit_candidate(
                    temp_sqlite_store, cand, genesis=setup.genesis
                )
            else:
                self.send_response(404)
                self.end_headers()
                return
            status = 200 if res.outcome is Outcome.COMMITTED else 422
            payload = res.as_dict(include_revision=False)
            payload["code"] = res.error_code or res.outcome.value
            data = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        transport = HttpTransport(f"http://127.0.0.1:{port}", timeout=5.0)
        client = WorkerClient(
            transport,
            host.signer,
            host.worker_id,
            domain_id=setup.genesis.id,
            actor_key=host.actor_key,
        )
        result = client.run_once(
            lambda c: {c.contract.outputs[0]: "urllib-ok"}, contract_id=contract.id
        )
        assert result.outcome is Outcome.COMMITTED
        assert received_paths == ["/worker/claims", "/worker/submissions"]
        # Verify stdlib handles connection refused cleanly as UNKNOWN_ERROR.
        dead = HttpTransport(f"http://127.0.0.1:{port}", timeout=1.0)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    claim_cand = create_candidate_proposal(
        domain_id=setup.genesis.id,
        actor_id=host.actor_key.actor_id,
        key_id=host.actor_key.key_id,
        effects=(worker_claim_effect(host.worker_id, lease_seconds=30),),
        signer=host.signer,
        idempotency_key="dead-claim",
    )
    dead_res = dead.claim_package(claim_cand)
    assert dead_res.outcome is Outcome.UNKNOWN_ERROR
    assert dead_res.identifiers == {"candidate_id": claim_cand.id}


def test_quickstart_example_is_10_to_20_lines_and_runs_dual_transport(
    temp_sqlite_store,
):
    lines = EXAMPLE_PATH.read_text(encoding="utf-8").splitlines()
    assert 10 <= len(lines) <= 20
    module = _load_example_module()

    setup, c_local, host = _make_world(temp_sqlite_store, name="example-local")
    local_res = module.run_worker(
        LocalAppTransport(temp_sqlite_store, genesis=setup.genesis),
        host.signer,
        host.actor_key,
        setup.genesis.id,
    )
    assert local_res.outcome is Outcome.COMMITTED
    assert (
        temp_sqlite_store.get_asset(local_res.identifiers["asset_ids"][0]).content
        == "done"
    )

    c_http = setup.accept_contract(
        Contract(
            id="",
            name="example-http",
            inputs=(),
            outputs=("example-http-out",),
            budget=4,
        )
    )
    transport, http_client = _http_bridge_transport(
        temp_sqlite_store,
        genesis=setup.genesis,
        worker_id=host.worker_id,
        actor_key=host.actor_key,
    )
    try:
        http_res = module.run_worker(
            transport, host.signer, host.actor_key, setup.genesis.id
        )
        assert http_res.outcome is Outcome.COMMITTED
        assert c_local.id != c_http.id
        assert (
            temp_sqlite_store.get_asset(http_res.identifiers["asset_ids"][0]).content
            == "done"
        )
    finally:
        http_client.close()


def test_sealed_asset_remains_redacted_in_claim_handle(temp_sqlite_store):
    setup, contract, host = _make_world(
        temp_sqlite_store, name="sealed-client", inputs=("secret-doc",)
    )
    setup.accept_asset(
        Asset(
            id="",
            name="secret-doc",
            content="TOP-SECRET-CONTENT",
            promptable=True,
            disclosure_view="sealed",
        )
    )
    client = WorkerClient(
        LocalAppTransport(temp_sqlite_store, genesis=setup.genesis),
        host.signer,
        host.worker_id,
        actor_key=host.actor_key,
    )
    with client.claim(contract_id=contract.id) as handle:
        assert handle.claimed
        assert len(handle.disclosed_assets) == 1
        assert handle.disclosed_assets[0].content == "[redacted]"
        assert "TOP-SECRET-CONTENT" not in str(handle.result.as_dict())
        res = client.submit_outputs(handle, {contract.outputs[0]: "ack"})
        assert res.outcome is Outcome.COMMITTED


def test_real_timer_no_zombie_threads_after_run_once(temp_sqlite_store):
    setup, contract, host = _make_world(temp_sqlite_store, name="no-zombie")
    before = {t.ident for t in threading.enumerate()}
    client = WorkerClient(
        LocalAppTransport(temp_sqlite_store, genesis=setup.genesis),
        host.signer,
        host.worker_id,
        actor_key=host.actor_key,
        renewal_interval=0.02,
    )

    def _handler(claim):
        time.sleep(0.08)
        return {claim.contract.outputs[0]: "slept"}

    res = client.run_once(_handler, contract_id=contract.id)
    assert res.outcome is Outcome.COMMITTED
    assert client.last_claim is not None
    assert client.last_claim.lease_until
    after = {
        t.ident for t in threading.enumerate() if t.name == "aig-claim-lease-keeper"
    }
    assert not (after - before)
