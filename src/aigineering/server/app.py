"""FastAPI application for the Aigineering API server.

All business operations delegate strictly to ``aigineering.app`` with identity
and disclosure enforced per WP-1 §3. Static Operator credentials are read-only;
every state-changing operation requires an Ed25519-signed CandidateProposal.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Optional

from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse

from aigineering import __version__
from aigineering.adapters.redis_query import QueryProjectionUnavailable
from aigineering.app import (
    AppResult,
    OperatorPrincipal,
    Outcome,
    WorkerPrincipal,
    audit_workspace,
    claim_package,
    collaboration_status,
    export_task,
    export_workspace,
    fund_recovery,
    get_asset_by_name,
    get_asset_versions,
    get_contract,
    list_assets,
    list_contracts,
    list_replacement_claims,
    publish_asset,
    publish_candidate,
    publish_contract,
    publish_replacement_claim,
    publish_slice,
    read_acceptance,
    read_events,
    reconcile_candidate,
    renew_claim,
    retry_task,
    submit_candidate,
    wait_events,
)
from aigineering.auto_collaboration import observe_relay
from aigineering.server.adapter import (
    IncompatibleStoreSchema,
    check_redis_health,
    make_collaboration,
    open_store,
    query_store,
    read_redacted_sessions,
    read_redacted_trace,
    read_relay_status,
    require_collaboration,
    result_response,
    runtime_claim_next_package,
)
from aigineering.server.auth import (
    HttpAuthError,
    candidate_has_worker_identity,
    is_authenticated_worker_candidate,
    parse_signed_candidate_body,
    preflight_read_auth,
    reject_static_operator_write,
    reject_worker_management_header,
    resolve_operator_only,
    resolve_operator_token_without_store,
    resolve_read_principal,
)

app = FastAPI(title="Aigineering API", version=__version__)


# ── Middleware & exception handlers ──────────────────────────────────────────


@app.middleware("http")
async def relay_notice(request: Request, call_next):
    with observe_relay() as notice:
        response = await call_next(request)
    is_worker = bool(
        getattr(request.state, "is_worker", False)
        or request.url.path.startswith("/worker/")
        or request.headers.get("authorization", "").strip().startswith("AigWorker ")
    )
    if notice:
        response.headers["X-Aig-Relay"] = "pending"
        response.headers["X-Aig-Relay-Reason"] = notice["reason"]
        if not is_worker:
            response.headers["X-Aig-Revision"] = str(notice["revision"])
        for name in ("receipt", "head", "claim", "rejection"):
            value = notice.get(f"{name}_id")
            if (
                isinstance(value, str)
                and value.isascii()
                and value.isprintable()
                and len(value) <= 256
            ):
                response.headers[f"X-Aig-{name}"] = value
        candidate_id = notice.get("candidate_id")
        if (
            "receipt_id" in notice
            and isinstance(candidate_id, str)
            and candidate_id.isascii()
            and candidate_id.isprintable()
            and len(candidate_id) <= 256
        ):
            response.headers["X-Aig-candidate"] = candidate_id
    return response


@app.exception_handler(HttpAuthError)
async def auth_error_handler(_request: Request, error: HttpAuthError):
    return JSONResponse(
        status_code=error.status_code,
        content={
            "ok": False,
            "outcome": Outcome.AUTH_REJECTED.value,
            "code": error.error_code,
            "error_code": error.error_code,
            "reason": error.reason,
        },
    )


@app.exception_handler(IncompatibleStoreSchema)
async def incompatible_store(_request: Request, _error: IncompatibleStoreSchema):
    return JSONResponse(
        status_code=409,
        content={
            "ok": False,
            "outcome": Outcome.BUSINESS_FAILURE.value,
            "code": "incompatible_store_schema",
            "error_code": "incompatible_store_schema",
            "reason": "Incompatible workspace store schema",
        },
    )


@app.exception_handler(QueryProjectionUnavailable)
async def redis_failure(_request: Request, _error: QueryProjectionUnavailable):
    return JSONResponse(
        status_code=503,
        content={
            "ok": False,
            "outcome": Outcome.UNKNOWN_ERROR.value,
            "code": "redis_unavailable",
            "error_code": "redis_unavailable",
            "facts_retained": False,
            "candidate_accepted": None,
        },
    )


class _WorkspaceMissingError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@app.exception_handler(_WorkspaceMissingError)
async def workspace_missing_handler(_request: Request, error: _WorkspaceMissingError):
    return JSONResponse(
        status_code=404,
        content={
            "ok": False,
            "outcome": Outcome.BUSINESS_FAILURE.value,
            "code": error.code,
            "error_code": error.code,
            "reason": "Workspace is not initialized",
        },
    )


# ── Store lifecycle & request helpers ────────────────────────────────────────


@contextmanager
def _request_reader(request: Request, *, operator_only: bool = False) -> Iterator[Any]:
    """Authenticate headers before touching disk, then pin a read-only Store."""
    preflight_read_auth(request, operator_only=operator_only)
    require_collaboration()
    try:
        with query_store() as store:
            yield store
    except FileNotFoundError as exc:
        raise _WorkspaceMissingError("workspace_uninitialized") from exc


@contextmanager
def _request_store_cm() -> Iterator[Any]:
    """Open and close one operational Store on the endpoint thread."""
    require_collaboration()
    store = open_store(read_only=False)
    try:
        yield store
    finally:
        store.close()


async def _read_json_body(request: Request) -> Any:
    try:
        return await request.json()
    except Exception as exc:
        raise HttpAuthError(
            401, "unauthenticated", "Signed Candidate JSON body required"
        ) from exc


def _is_worker(principal: OperatorPrincipal | WorkerPrincipal) -> bool:
    return isinstance(principal, WorkerPrincipal)


def _business_error(code: str, reason: str, *, status_code: int = 422) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "ok": False,
            "outcome": Outcome.BUSINESS_FAILURE.value,
            "code": code,
            "error_code": code,
            "reason": reason,
        },
    )


def _validate_slice_request_envelope(
    name: str, raw_body: dict[str, Any]
) -> tuple[dict[str, Any], str | None]:
    """Strip optional HTTP-only ``range`` field and check path/range alignment."""
    candidate_dict = dict(raw_body)
    has_range = "range" in candidate_dict
    range_param = candidate_dict.pop("range", None)
    if has_range and not isinstance(range_param, str):
        return candidate_dict, "range must be a string"

    effects = candidate_dict.get("effects")
    if isinstance(effects, list) and len(effects) == 2:
        propose, relate = effects
        proposed_asset = (
            propose.get("payload", {}).get("asset")
            if isinstance(propose, dict) and isinstance(propose.get("payload"), dict)
            else None
        )
        claim = (
            relate.get("payload", {}).get("claim")
            if isinstance(relate, dict) and isinstance(relate.get("payload"), dict)
            else None
        )
        if isinstance(claim, dict) and isinstance(claim.get("range_spec"), str):
            range_spec = claim["range_spec"]
            if has_range and range_param != range_spec:
                return candidate_dict, "range disagrees with signed slice"
            expected_origin = (
                f"slice_of:{name}:{range_spec}" if range_spec else f"slice_of:{name}"
            )
            if (
                isinstance(proposed_asset, dict)
                and proposed_asset.get("origin") != expected_origin
            ):
                return (
                    candidate_dict,
                    "signed slice origin disagrees with the request path or range",
                )
    return candidate_dict, None


def _check_management_worker_rejection(
    request: Request, store: Any, candidate: Any
) -> JSONResponse | None:
    if is_authenticated_worker_candidate(store, candidate):
        request.state.is_worker = True
        return JSONResponse(
            status_code=403,
            content={
                "ok": False,
                "outcome": Outcome.AUTH_REJECTED.value,
                "code": "forbidden",
                "error_code": "forbidden",
                "reason": "Worker credentials cannot invoke management operations",
            },
        )
    return None


# ── Infrastructure & collaboration routes ────────────────────────────────────


@app.get("/health/redis")
def redis_health():
    """Probe required Redis infrastructure without creating a workspace Store."""
    return check_redis_health()


@app.get("/readiness/redis")
def redis_readiness(request: Request):
    """Report relay freshness for authenticated Operators without mutating facts."""
    with _request_reader(request, operator_only=True) as store:
        with store.read_snapshot():
            principal = resolve_operator_only(request, store)
        result = collaboration_status(store, principal, status_reader=read_relay_status)
        if result.outcome is Outcome.COMMITTED and isinstance(result.data, dict):
            relay_ok = bool(
                result.data.get("relay_available") and not result.data.get("pending")
            )
            enriched = AppResult(
                Outcome.COMMITTED,
                data={**result.data, "ok": relay_ok},
                revision=result.revision,
            )
            return result_response(
                enriched,
                is_worker=False,
                status_code=200 if relay_ok else 503,
            )
        return result_response(result, is_worker=False)


@app.get("/collaboration/status")
def selected_collaboration_status(request: Request):
    """Return workspace collaboration status for authenticated Operators only."""
    with _request_reader(request, operator_only=True) as store:
        with store.read_snapshot():
            principal = resolve_operator_only(request, store)
        result = collaboration_status(store, principal, status_reader=read_relay_status)
        return result_response(result, is_worker=False)


# ── Read-only browse, exact query, audit & export routes ─────────────────────


@app.get("/contracts")
def http_list_contracts(
    request: Request,
    limit: int = Query(50),
    cursor: Optional[str] = Query(None),
):
    """List contracts with bounded pagination scoped to the caller."""
    with _request_reader(request) as store:
        with store.read_snapshot():
            principal = resolve_read_principal(request, store)
        result = list_contracts(store, principal, limit=limit, cursor=cursor)
        return result_response(result, is_worker=_is_worker(principal))


@app.get("/contracts/{contract_id}")
def http_get_contract(request: Request, contract_id: str):
    """Read one exact Contract scoped to the caller."""
    with _request_reader(request) as store:
        with store.read_snapshot():
            principal = resolve_read_principal(request, store)
        result = get_contract(store, contract_id, principal)
        return result_response(result, is_worker=_is_worker(principal))


@app.get("/contracts/{contract_id}/acceptance")
def contract_acceptance(request: Request, contract_id: str):
    """Read one Contract's canonical acceptance view scoped to the caller."""
    with _request_reader(request) as store:
        with store.read_snapshot():
            principal = resolve_read_principal(request, store)
        result = read_acceptance(store, contract_id, principal)
        return result_response(result, is_worker=_is_worker(principal))


@app.get("/assets")
def http_list_assets(
    request: Request,
    limit: int = Query(50),
    cursor: Optional[str] = Query(None),
):
    """List assets with bounded pagination, auth, and sealed redaction."""
    with _request_reader(request) as store:
        with store.read_snapshot():
            principal = resolve_read_principal(request, store)
        result = list_assets(store, principal, limit=limit, cursor=cursor)
        return result_response(result, is_worker=_is_worker(principal))


@app.get("/assets/{name}/versions")
def http_get_asset_versions(
    request: Request,
    name: str,
    limit: int = Query(50),
    cursor: Optional[str] = Query(None),
):
    """List exact-name asset versions with bounded pagination and redaction."""
    with _request_reader(request) as store:
        with store.read_snapshot():
            principal = resolve_read_principal(request, store)
        result = get_asset_versions(store, name, principal, limit=limit, cursor=cursor)
        return result_response(result, is_worker=_is_worker(principal))


@app.get("/assets/{name}")
def http_get_assets(request: Request, name: str):
    """Read exact-name assets visible to the authenticated principal."""
    with _request_reader(request) as store:
        with store.read_snapshot():
            principal = resolve_read_principal(request, store)
        result = get_asset_by_name(store, name, principal)
        return result_response(result, is_worker=_is_worker(principal))


@app.get("/replacement-claims")
def http_list_replacement_claims(
    request: Request,
    definition_hash: Optional[str] = Query(None),
    source_asset_id: Optional[str] = Query(None),
    limit: int = Query(50),
    cursor: Optional[str] = Query(None),
):
    """List replacement claims with bounded pagination and dual-endpoint disclosure."""
    with _request_reader(request) as store:
        with store.read_snapshot():
            principal = resolve_read_principal(request, store)
        result = list_replacement_claims(
            store,
            principal,
            limit=limit,
            cursor=cursor,
            definition_hash=definition_hash,
            source_asset_id=source_asset_id,
        )
        return result_response(result, is_worker=_is_worker(principal))


@app.get("/candidates/{candidate_id}")
def http_reconcile_candidate(request: Request, candidate_id: str):
    """Reconcile a committed Candidate summary scoped strictly to the caller."""
    with _request_reader(request) as store:
        with store.read_snapshot():
            principal = resolve_read_principal(request, store)
        result = reconcile_candidate(store, candidate_id, principal)
        return result_response(result, is_worker=_is_worker(principal))


@app.get("/events")
def http_read_events(
    request: Request,
    after_revision: int = Query(0),
    contract_id: Optional[str] = Query(None),
    cursor: Optional[str] = Query(None),
    limit: int = Query(100),
    wait: float = Query(0.0),
):
    """Read or wait on cursor-bounded events scoped strictly to the caller."""
    with _request_reader(request) as store:
        with store.read_snapshot():
            principal = resolve_read_principal(request, store)
        if wait > 0:
            result = wait_events(
                store,
                principal,
                after_revision=after_revision,
                contract_id=contract_id,
                cursor=cursor,
                limit=limit,
                timeout=wait,
            )
        else:
            result = read_events(
                store,
                principal,
                after_revision=after_revision,
                contract_id=contract_id,
                cursor=cursor,
                limit=limit,
            )
        return result_response(result, is_worker=_is_worker(principal))


@app.get("/audit")
def http_audit_workspace(request: Request):
    """Run a strictly read-only integrity audit for authenticated Operators."""
    with _request_reader(request, operator_only=True) as store:
        with store.read_snapshot():
            principal = resolve_operator_only(request, store)
        result = audit_workspace(store, principal)
        return result_response(result, is_worker=False)


@app.get("/export")
def http_export_workspace(
    request: Request,
    contract_id: Optional[str] = Query(None),
):
    """Export a same-snapshot redacted bundle (Operator only; Workers receive 403)."""
    with _request_reader(request) as store:
        with store.read_snapshot():
            principal = resolve_read_principal(request, store)
        if contract_id is not None:
            result = export_task(store, contract_id, principal)
        else:
            result = export_workspace(store, principal)
        return result_response(result, is_worker=_is_worker(principal))


@app.get("/trace")
def get_trace(request: Request, session_id: Optional[str] = Query(None)):
    """Read allowlisted trace entries for authenticated Operators only."""
    preflight_read_auth(request, operator_only=True)
    require_collaboration()
    entries = None
    try:
        with query_store() as store:
            with store.read_snapshot():
                resolve_operator_only(request, store)
                try:
                    entries = read_redacted_trace(store, session_id=session_id)
                except ValueError:
                    return _business_error("invalid_session_id", "Invalid session ID")
    except FileNotFoundError:
        resolve_operator_token_without_store(request)
        try:
            entries = read_redacted_trace(None, session_id=session_id)
        except ValueError:
            return _business_error("invalid_session_id", "Invalid session ID")
    if entries is None:
        return _business_error(
            "session_not_found", "Session not found", status_code=404
        )
    return JSONResponse(
        status_code=200,
        content={
            "ok": True,
            "outcome": Outcome.COMMITTED.value,
            "code": "committed",
            "data": {"entries": entries},
        },
    )


@app.get("/sessions")
def get_sessions(request: Request):
    """List allowlisted session manifests for authenticated Operators only."""
    preflight_read_auth(request, operator_only=True)
    require_collaboration()
    try:
        with query_store() as store:
            with store.read_snapshot():
                resolve_operator_only(request, store)
    except FileNotFoundError:
        resolve_operator_token_without_store(request)
    return JSONResponse(
        status_code=200,
        content={
            "ok": True,
            "outcome": Outcome.COMMITTED.value,
            "code": "committed",
            "data": {"sessions": read_redacted_sessions()},
        },
    )


# ── Signed Candidate write & management routes ───────────────────────────────


@app.post("/candidates")
def commit_candidate(request: Request, raw_body: Any = Depends(_read_json_body)):
    """Authenticate and commit one typed signed Candidate through ``app``."""
    reject_static_operator_write(request)
    try:
        candidate = parse_signed_candidate_body(raw_body)
    except ValueError as exc:
        return _business_error("invalid_candidate", str(exc))
    with _request_store_cm() as store:
        is_worker = candidate_has_worker_identity(store, candidate)
        request.state.is_worker = is_worker
        result = publish_candidate(
            store,
            candidate,
            collaboration=make_collaboration(store),
        )
        return result_response(result, is_worker=is_worker)


@app.post("/contracts")
def create_contract(request: Request, raw_body: Any = Depends(_read_json_body)):
    """Commit exactly one signed ``contract.declare`` Candidate."""
    reject_static_operator_write(request)
    try:
        candidate = parse_signed_candidate_body(raw_body)
    except ValueError as exc:
        return _business_error("invalid_candidate", str(exc))
    with _request_store_cm() as store:
        is_worker = candidate_has_worker_identity(store, candidate)
        request.state.is_worker = is_worker
        result = publish_contract(
            store,
            candidate,
            collaboration=make_collaboration(store),
        )
        return result_response(result, is_worker=is_worker)


@app.post("/assets")
def create_asset(request: Request, raw_body: Any = Depends(_read_json_body)):
    """Commit exactly one signed ``asset.propose`` Candidate."""
    reject_static_operator_write(request)
    try:
        candidate = parse_signed_candidate_body(raw_body)
    except ValueError as exc:
        return _business_error("invalid_candidate", str(exc))
    with _request_store_cm() as store:
        is_worker = candidate_has_worker_identity(store, candidate)
        request.state.is_worker = is_worker
        result = publish_asset(
            store,
            candidate,
            collaboration=make_collaboration(store),
        )
        return result_response(result, is_worker=is_worker)


@app.post("/assets/{name}/slice")
def slice_asset(
    name: str,
    request: Request,
    raw_body: Any = Depends(_read_json_body),
):
    """Commit a signed slice Asset and its exact source relation together."""
    reject_static_operator_write(request)
    if not isinstance(raw_body, dict):
        raise HttpAuthError(401, "unauthenticated", "Signed Candidate required")
    candidate_body, envelope_error = _validate_slice_request_envelope(name, raw_body)
    try:
        candidate = parse_signed_candidate_body(candidate_body)
    except ValueError as exc:
        return _business_error("invalid_candidate", str(exc))
    if envelope_error is not None:
        return _business_error("invalid_slice_request", envelope_error)
    with _request_store_cm() as store:
        is_worker = candidate_has_worker_identity(store, candidate)
        request.state.is_worker = is_worker
        result = publish_slice(
            store,
            candidate,
            collaboration=make_collaboration(store),
        )
        return result_response(result, is_worker=is_worker)


@app.post("/replacement-claims")
def create_replacement_claim(
    request: Request, raw_body: Any = Depends(_read_json_body)
):
    """Commit one signed ``asset.relate`` replacement claim."""
    reject_static_operator_write(request)
    try:
        candidate = parse_signed_candidate_body(raw_body)
    except ValueError as exc:
        return _business_error("invalid_candidate", str(exc))
    with _request_store_cm() as store:
        is_worker = candidate_has_worker_identity(store, candidate)
        request.state.is_worker = is_worker
        result = publish_replacement_claim(
            store,
            candidate,
            collaboration=make_collaboration(store),
        )
        return result_response(result, is_worker=is_worker)


@app.post("/tasks/{contract_id}/cancel")
def http_cancel_task(
    contract_id: str,
    request: Request,
    raw_body: Any = Depends(_read_json_body),
):
    """Commit one authorized non-Worker signed ``contract.cancel`` Candidate."""
    reject_static_operator_write(request)
    reject_worker_management_header(request)
    try:
        candidate = parse_signed_candidate_body(raw_body)
    except ValueError as exc:
        return _business_error("invalid_candidate", str(exc))
    with _request_store_cm() as store:
        error_response = _check_management_worker_rejection(request, store, candidate)
        if error_response is not None:
            return error_response
        if (
            len(candidate.effects) != 1
            or candidate.effects[0].effect_type != "contract.cancel"
        ):
            return _business_error(
                "invalid_effects",
                "cancel endpoint requires one contract.cancel effect",
            )
        if candidate.effects[0].payload.get("contract_id") != contract_id:
            return _business_error(
                "contract_id_mismatch",
                "signed cancellation contract_id does not match request path",
            )
        result = publish_candidate(
            store,
            candidate,
            collaboration=make_collaboration(store),
        )
        return result_response(result, is_worker=False)


@app.post("/tasks/{contract_id}/retry")
def http_retry_task(
    contract_id: str,
    request: Request,
    raw_body: Any = Depends(_read_json_body),
):
    """Commit one authorized non-Worker signed retry successor Candidate."""
    reject_static_operator_write(request)
    reject_worker_management_header(request)
    try:
        candidate = parse_signed_candidate_body(raw_body)
    except ValueError as exc:
        return _business_error("invalid_candidate", str(exc))
    with _request_store_cm() as store:
        error_response = _check_management_worker_rejection(request, store, candidate)
        if error_response is not None:
            return error_response
        result = retry_task(
            store,
            contract_id,
            candidate,
            collaboration=make_collaboration(store),
        )
        return result_response(result, is_worker=False)


@app.post("/tasks/{contract_id}/fund-recovery")
def http_fund_recovery(
    contract_id: str,
    request: Request,
    raw_body: Any = Depends(_read_json_body),
):
    """Commit one operator-signed funded recovery successor root Candidate."""
    reject_static_operator_write(request)
    reject_worker_management_header(request)
    try:
        candidate = parse_signed_candidate_body(raw_body)
    except ValueError as exc:
        return _business_error("invalid_candidate", str(exc))
    with _request_store_cm() as store:
        error_response = _check_management_worker_rejection(request, store, candidate)
        if error_response is not None:
            return error_response
        result = fund_recovery(
            store,
            contract_id,
            candidate,
            collaboration=make_collaboration(store),
        )
        return result_response(result, is_worker=False)


# ── Worker coordination & submission routes ──────────────────────────────────


@app.post("/worker/claims")
def claim_worker_package(request: Request, raw_body: Any = Depends(_read_json_body)):
    """Authenticate and atomically claim one disclosure-bound WorkerPackage."""
    request.state.is_worker = True
    reject_static_operator_write(request)
    try:
        candidate = parse_signed_candidate_body(raw_body)
    except ValueError as exc:
        return _business_error("invalid_candidate", str(exc))
    with _request_store_cm() as store:
        result = claim_package(
            store,
            candidate,
            claim_next=runtime_claim_next_package,
            collaboration=make_collaboration(store),
        )
        return result_response(result, is_worker=True)


@app.post("/worker/claims/{claim_id}/renew")
def renew_worker_claim(
    claim_id: str,
    request: Request,
    raw_body: Any = Depends(_read_json_body),
):
    """Authenticate and renew one fenced claim with epoch/key validation."""
    request.state.is_worker = True
    reject_static_operator_write(request)
    try:
        candidate = parse_signed_candidate_body(raw_body)
    except ValueError as exc:
        return _business_error("invalid_candidate", str(exc))
    with _request_store_cm() as store:
        result = renew_claim(
            store,
            candidate,
            claim_id=claim_id,
            collaboration=make_collaboration(store),
        )
        return result_response(result, is_worker=True)


@app.post("/worker/submissions")
def submit_worker_candidate(request: Request, raw_body: Any = Depends(_read_json_body)):
    """Commit a signed and claim-fenced Worker Candidate."""
    request.state.is_worker = True
    reject_static_operator_write(request)
    try:
        candidate = parse_signed_candidate_body(raw_body)
    except ValueError as exc:
        return _business_error("invalid_candidate", str(exc))
    with _request_store_cm() as store:
        result = submit_candidate(
            store,
            candidate,
            collaboration=make_collaboration(store),
        )
        return result_response(result, is_worker=True)
