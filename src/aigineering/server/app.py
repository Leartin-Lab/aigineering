"""FastAPI application for the Aigineering API server."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from aigineering import __version__
from aigineering.auto_collaboration import observe_relay
from aigineering.task_acceptance import ContractNotFound, read_task_acceptance
from aigineering.asset_publication import slice_publication_effects
from aigineering.application import (
    find_trace_for_session as _find_trace_for_session,
    latest_session_file as _latest_session_file,
    persistent_store as _persistent_store,
    query_projection,
    query_store,
    IncompatibleStoreSchema,
    collaboration_backend,
    collaboration_status,
    require_redis,
    redis_collaboration_service as collaboration_service,
    require_collaboration,
)
from aigineering.adapters.redis_query import QueryProjectionUnavailable
from aigineering.runtime_services import (
    RedisSyncPending,
    claim_next_application_package,
    sync_runtime,
    sync_worker_command,
)
from aigineering.runtime import (
    WorkerSubmissionCommitError,
    submit_worker_proposal_with_decision,
)

from aigineering.core.commitment import CandidateCommitRejected, CandidateCommitter
from aigineering.core.disclosure import redact_for_disclosure
from aigineering.core.worker_coordination import (
    authenticate_worker_command,
    parse_worker_command_payload,
)
from aigineering.protocol.candidate import (
    candidate_proposal_from_dict,
)
from aigineering.protocol.effect_builders import replacement_claim_effect
from aigineering.protocol.immutability import deep_thaw

app = FastAPI(title="Aigineering API", version=__version__)


@app.middleware("http")
async def relay_notice(request, call_next):
    with observe_relay() as notice:
        response = await call_next(request)
    if notice:
        response.headers["X-Aig-Relay"] = "pending"
        response.headers["X-Aig-Relay-Reason"] = notice["reason"]
        response.headers["X-Aig-Revision"] = str(notice["revision"])
        for name in ("candidate", "receipt", "head", "claim", "rejection"):
            value = notice.get(f"{name}_id")
            if (
                isinstance(value, str)
                and value.isascii()
                and value.isprintable()
                and len(value) <= 256
            ):
                response.headers[f"X-Aig-{name}"] = value
    return response


@contextmanager
def _request_reader():
    """Keep the read transaction on the endpoint thread, including its exit."""
    require_collaboration()
    try:
        with query_store() as store:
            yield store
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="workspace_uninitialized") from exc


@app.exception_handler(IncompatibleStoreSchema)
async def incompatible_store(_request, _error):
    return JSONResponse(
        status_code=409, content={"detail": "incompatible_store_schema"}
    )


@app.get("/contracts/{contract_id}/acceptance")
def contract_acceptance(contract_id: str):
    try:
        with _request_reader() as store:
            return read_task_acceptance(store, contract_id)
    except (LookupError, ValueError, TypeError) as exc:
        if isinstance(exc, ContractNotFound):
            raise HTTPException(status_code=404, detail="contract_not_found") from exc
        raise HTTPException(
            status_code=409, detail="invalid_acceptance_history"
        ) from exc


@app.get("/collaboration/status")
def selected_collaboration_status():
    try:
        with query_store() as store:
            return collaboration_status(store)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=404, detail="Workspace not initialized"
        ) from exc


@app.exception_handler(QueryProjectionUnavailable)
async def redis_failure(_request, error: QueryProjectionUnavailable):
    pending = isinstance(error, RedisSyncPending)
    details = error.committed_identifiers() if pending else {}
    return JSONResponse(
        status_code=503,
        content={
            "ok": False,
            "error": "redis_sync_pending" if pending else "redis_unavailable",
            "facts_retained": pending,
            "candidate_accepted": error.accepted if pending else None,
            **details,
        },
    )


@app.get("/health/redis")
def redis_health():
    """Probe required infrastructure without creating a workspace Store."""
    require_redis()
    return {
        "ok": True,
        "backend": "redis",
        "required": collaboration_backend() == "redis",
    }


@app.get("/readiness/redis")
def redis_readiness():
    """Check relay freshness without mutating or silently repairing the workspace."""
    from aigineering.core.sqlite_store import SQLiteStore

    require_redis()
    try:
        store = SQLiteStore.snapshot_from_path(".aig/store.db")
    except (OSError, RuntimeError, ValueError):
        return JSONResponse(
            status_code=503, content={"ok": False, "reason": "store_unavailable"}
        )
    try:
        status = collaboration_service(store).status()
        status["ok"] = bool(status.get("available") and status.get("current"))
        return JSONResponse(status_code=200 if status["ok"] else 503, content=status)
    finally:
        store.close()


# ── Request / response models ────────────────────────────────────────────────


class CandidateEffectRequest(BaseModel):
    effect_type: str
    payload: dict
    atomic_group: str = ""


class CandidateClaimBindingRequest(BaseModel):
    contract_id: str
    claim_id: str
    claim_epoch: int
    package_id: str


class CandidateProposalRequest(BaseModel):
    id: str
    domain_id: str
    actor_id: str
    key_id: str
    signature_kind: str
    signature: str
    effects: list[CandidateEffectRequest]
    causal_parents: list[str] = Field(default_factory=list)
    idempotency_key: str = ""
    claim_binding: CandidateClaimBindingRequest | None = None
    metadata: dict = Field(default_factory=dict)
    protocol_version: int = 1


class AssetSliceCandidateRequest(CandidateProposalRequest):
    range: str = ""


class AssetResponse(BaseModel):
    id: str
    name: str
    content: str
    content_type: str
    origin: str
    trust_tier: str
    promptable: bool
    disclosure_view: str
    definition_hash: str
    content_hash: str


class ContractResponse(BaseModel):
    id: str
    parent_id: str | None
    name: str
    description: str
    inputs: list[str]
    outputs: list[str]
    activation: str
    budget: int
    labels: list[str]
    tool_scope: list[str]
    context_asset_ids: list[str]
    worker_capabilities: list[str]
    worker_pools: list[str]
    delegation_capabilities: list[str]
    delegation_pools: list[str]
    origin: str
    minting_authority: list[str]
    sensitive_input_policy: dict | None
    acceptance_policy: dict | None


class SessionResponse(BaseModel):
    id: str
    root_contract_id: str
    contract_ids: list[str]
    asset_ids: list[str]
    trace_ids: list[str]
    created_at: str


class TraceEntryResponse(BaseModel):
    id: str
    contract_id: str
    event_type: str
    authority_result: Optional[str] = None
    timestamp: str


class ReplacementClaimResponse(BaseModel):
    id: str
    source_asset_id: str
    replacement_asset_id: str
    definition_hash: str
    claim_type: str
    signed_by: str
    lineage_id: str
    derivation_version: str
    range_spec: str


# ── Endpoints ────────────────────────────────────────────────────────────────


def _asset_response(asset) -> AssetResponse:
    asset = redact_for_disclosure(asset)
    return AssetResponse(
        id=asset.id,
        name=asset.name,
        content=asset.content,
        content_type=asset.content_type,
        origin=asset.origin,
        trust_tier=asset.trust_tier,
        promptable=asset.promptable,
        disclosure_view=asset.disclosure_view,
        definition_hash=asset.definition_hash,
        content_hash=asset.content_hash,
    )


def _contract_response(contract) -> ContractResponse:
    return ContractResponse(
        id=contract.id,
        parent_id=contract.parent_id,
        name=contract.name,
        description=contract.description,
        inputs=list(contract.inputs),
        outputs=list(contract.outputs),
        activation=contract.activation,
        budget=contract.budget,
        labels=list(contract.labels),
        tool_scope=list(contract.tool_scope),
        context_asset_ids=list(contract.context_asset_ids),
        worker_capabilities=list(contract.worker_capabilities),
        worker_pools=list(contract.worker_pools),
        delegation_capabilities=list(contract.delegation_capabilities),
        delegation_pools=list(contract.delegation_pools),
        origin=contract.origin,
        minting_authority=list(contract.minting_authority),
        sensitive_input_policy=(
            deep_thaw(contract.sensitive_input_policy)
            if contract.sensitive_input_policy is not None
            else None
        ),
        acceptance_policy=(
            deep_thaw(contract.acceptance_policy)
            if contract.acceptance_policy is not None
            else None
        ),
    )


def _trace_response(entry) -> TraceEntryResponse:
    return TraceEntryResponse(
        id=entry.id,
        contract_id=entry.contract_id,
        event_type=entry.event_type,
        authority_result=entry.authority_result,
        timestamp=entry.timestamp,
    )


def _replacement_claim_response(claim) -> ReplacementClaimResponse:
    return ReplacementClaimResponse(
        id=claim.id,
        source_asset_id=claim.source_asset_id,
        replacement_asset_id=claim.replacement_asset_id,
        definition_hash=claim.definition_hash,
        claim_type=claim.claim_type,
        signed_by=claim.signed_by,
        lineage_id=claim.lineage_id,
        derivation_version=claim.derivation_version,
        range_spec=claim.range_spec,
    )


def _request_store() -> Iterator:
    """Own exactly one operational Store connection for one HTTP request."""
    require_collaboration()
    store = _persistent_store()
    try:
        yield store
    finally:
        store.close()


def _commit_candidate_request(
    body: CandidateProposalRequest, store, *, validate_fresh=None
):
    try:
        candidate = candidate_proposal_from_dict(body.model_dump())
        decision = CandidateCommitter(store, store).commit(
            candidate, validate_fresh=validate_fresh
        )
        sync_runtime(store, decision=decision)
        return decision
    except LookupError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _rejection_reason(decision) -> str:
    for record in decision.runtime_records:
        if record.record_type.endswith("rejected"):
            return str(record.payload["reason"])
    return "Candidate rejected"


def _require_single_effect(body: CandidateProposalRequest, effect_type: str) -> None:
    if len(body.effects) != 1 or body.effects[0].effect_type != effect_type:
        raise HTTPException(
            status_code=422,
            detail=f"resource endpoint requires one {effect_type} effect",
        )


@app.post("/candidates")
def commit_candidate(body: CandidateProposalRequest, store=Depends(_request_store)):
    """Authenticate and commit one typed Candidate through the common boundary."""
    decision = _commit_candidate_request(body, store)
    return {
        "accepted": decision.accepted,
        "assets": [_asset_response(asset).model_dump() for asset in decision.assets],
        "candidate_id": decision.candidate_id,
        "contract": (
            _contract_response(decision.contract).model_dump()
            if decision.contract is not None
            else None
        ),
        "record_ids": [record.id for record in decision.runtime_records],
        "record_types": [record.record_type for record in decision.runtime_records],
        "rejection_reason": None if decision.accepted else _rejection_reason(decision),
    }


@app.post("/contracts", response_model=ContractResponse, status_code=201)
def create_contract(body: CandidateProposalRequest, store=Depends(_request_store)):
    """Commit exactly one signed ``contract.declare`` Candidate."""
    _require_single_effect(body, "contract.declare")
    decision = _commit_candidate_request(body, store)
    if not decision.accepted:
        raise HTTPException(status_code=422, detail=_rejection_reason(decision))
    if decision.contract is None or decision.assets:
        raise HTTPException(
            status_code=422,
            detail="POST /contracts requires one contract.declare effect",
        )

    return _contract_response(decision.contract)


@app.post("/assets", response_model=AssetResponse, status_code=201)
def create_asset(body: CandidateProposalRequest, store=Depends(_request_store)):
    """Commit exactly one signed ``asset.propose`` Candidate."""
    _require_single_effect(body, "asset.propose")
    decision = _commit_candidate_request(body, store)
    if not decision.accepted:
        raise HTTPException(status_code=422, detail=_rejection_reason(decision))
    if len(decision.assets) != 1 or decision.contract is not None:
        raise HTTPException(
            status_code=422,
            detail="POST /assets requires one asset.propose effect",
        )

    return _asset_response(decision.assets[0])


@app.get("/contracts", response_model=list[ContractResponse])
def list_contracts():
    """List contracts in the runtime store."""
    with _request_reader() as store:
        return [
            _contract_response(c) for c in query_projection(store).get_all_contracts()
        ]


@app.get("/assets", response_model=list[AssetResponse])
def list_assets():
    """List assets in the runtime store."""
    with _request_reader() as store:
        return [_asset_response(a) for a in query_projection(store).get_all_assets()]


@app.get("/assets/{name}/versions", response_model=list[AssetResponse])
def get_asset_versions(name: str):
    """List all versions of an asset by name."""
    with _request_reader() as store:
        versions = sorted(
            query_projection(store).get_assets_by_name(name),
            key=lambda asset: asset.content_hash,
        )
        if not versions:
            raise HTTPException(status_code=404, detail=f"No asset named '{name}'")
        return [_asset_response(a) for a in versions]


@app.post("/assets/{name}/slice", response_model=AssetResponse, status_code=201)
def slice_asset(
    name: str,
    body: AssetSliceCandidateRequest,
    store=Depends(_request_store),
):
    """Commit a signed slice and its exact source relation together."""
    effect_types = tuple(effect.effect_type for effect in body.effects)
    legacy = effect_types == ("asset.propose",)
    if not legacy and effect_types != ("asset.propose", "asset.relate"):
        raise HTTPException(
            status_code=422,
            detail="slice requires an asset.propose followed by an asset.relate",
        )
    proposed = body.effects[0].payload.get("asset")
    if (
        not isinstance(proposed, dict)
        or not isinstance(proposed.get("name"), str)
        or not proposed["name"]
    ):
        raise HTTPException(status_code=422, detail="slice requires asset.name")
    source_id = ""
    range_spec = body.range
    if not legacy:
        relation = body.effects[1].payload
        claim = relation.get("claim")
        index = relation.get("replacement_effect_index")
        if (
            not isinstance(claim, dict)
            or claim.get("claim_type") != "slice"
            or "replacement_asset_id" in claim
            or type(index) is not int
            or index != 0
            or not isinstance(claim.get("source_asset_id"), str)
            or not claim["source_asset_id"]
            or not isinstance(claim.get("range_spec"), str)
        ):
            raise HTTPException(status_code=422, detail="invalid signed slice relation")
        source_id = claim["source_asset_id"]
        range_spec = claim["range_spec"]
        if "range" in body.model_fields_set and body.range != range_spec:
            raise HTTPException(
                status_code=422, detail="range disagrees with signed slice"
            )
    expected_origin = f"slice_of:{name}"
    if range_spec:
        expected_origin = f"{expected_origin}:{range_spec}"
    if proposed.get("origin") != expected_origin:
        raise HTTPException(
            status_code=422,
            detail="signed slice origin disagrees with the request path or range",
        )

    def validate_fresh():
        if legacy:
            raise ValueError("new slices require a signed asset.relate")
        source = store.get_asset(source_id)
        if source is None or source.name != name:
            raise HTTPException(status_code=404, detail="Signed slice source not found")
        expected, _ = slice_publication_effects(
            store, source, slice_name=proposed["name"], range_spec=range_spec
        )
        if any(
            supplied.payload != deep_thaw(effect.payload)
            for supplied, effect in zip(body.effects, expected, strict=True)
        ):
            raise ValueError("signed effects do not match the requested slice")

    decision = _commit_candidate_request(body, store, validate_fresh=validate_fresh)
    if not decision.accepted:
        raise HTTPException(status_code=403, detail=_rejection_reason(decision))
    return _asset_response(decision.assets[0])


@app.post(
    "/replacement-claims",
    response_model=ReplacementClaimResponse,
    status_code=201,
)
def create_replacement_claim(
    body: CandidateProposalRequest, store=Depends(_request_store)
):
    """Create a replacement/slice/summary/redaction claim between two assets."""
    from aigineering.core.asset_versions import (
        create_replacement_claim as make_replacement_claim,
    )

    _require_single_effect(body, "asset.relate")
    proposed = body.effects[0].payload.get("claim")
    if not isinstance(proposed, dict):
        raise HTTPException(status_code=422, detail="asset.relate requires claim")
    source = store.get_asset(str(proposed.get("source_asset_id", "")))
    if source is None:
        raise HTTPException(status_code=404, detail="Source asset not found")
    replacement = store.get_asset(str(proposed.get("replacement_asset_id", "")))
    if replacement is None:
        raise HTTPException(status_code=404, detail="Replacement asset not found")
    try:
        claim = make_replacement_claim(
            source_asset_id=source.id,
            replacement_asset_id=replacement.id,
            definition_hash=str(proposed.get("definition_hash", "")),
            claim_type=str(proposed.get("claim_type", "replacement")),
            lineage_id=str(proposed.get("lineage_id", "")),
            derivation_version=str(proposed.get("derivation_version", "")),
            range_spec=str(proposed.get("range_spec", "")),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if claim.claim_type == "slice":
        from aigineering.core.verification import verify_replacement_claims

        verification = verify_replacement_claims(store, [claim])
        if verification["fail_count"]:
            raise HTTPException(
                status_code=422,
                detail="; ".join(verification["results"][0]["issues"]),
            )
    expected_payload = deep_thaw(replacement_claim_effect(claim).payload)
    if body.effects[0].payload != expected_payload:
        raise HTTPException(
            status_code=422,
            detail="signed asset.relate payload does not match stored assets",
        )
    decision = _commit_candidate_request(body, store)
    if not decision.accepted:
        raise HTTPException(status_code=403, detail=_rejection_reason(decision))
    committed_claim = next(
        (item for item in store.get_claims_for_asset(source.id) if item.id == claim.id),
        None,
    )
    if committed_claim is None:
        raise HTTPException(
            status_code=500,
            detail="Committed replacement claim is missing from the read model",
        )
    return _replacement_claim_response(committed_claim)


@app.get("/replacement-claims", response_model=list[ReplacementClaimResponse])
def list_replacement_claims(
    definition_hash: Optional[str] = Query(None),
    source_asset_id: Optional[str] = Query(None),
):
    """List replacement claims by definition hash or source asset."""
    with _request_reader() as store:
        claims = []
        seen: set[str] = set()

        if definition_hash:
            for claim in store.get_claims_by_definition(definition_hash):
                claims.append(claim)
                seen.add(claim.id)
        if source_asset_id:
            for claim in store.get_claims_for_asset(source_asset_id):
                if claim.id not in seen:
                    claims.append(claim)
                    seen.add(claim.id)
        if not definition_hash and not source_asset_id:
            for asset in store.get_all_assets():
                for claim in store.get_claims_for_asset(asset.id):
                    if claim.id not in seen:
                        claims.append(claim)
                        seen.add(claim.id)
                if asset.definition_hash:
                    for claim in store.get_claims_by_definition(asset.definition_hash):
                        if claim.id not in seen:
                            claims.append(claim)
                            seen.add(claim.id)

        return [_replacement_claim_response(c) for c in claims]


@app.get("/contracts/{contract_id}", response_model=ContractResponse)
def get_contract(contract_id: str):
    """Get a contract by ID."""
    with _request_reader() as store:
        contract = store.get_contract(contract_id)
        if contract is None:
            raise HTTPException(status_code=404, detail="Contract not found")

        return _contract_response(contract)


@app.get("/graph/contents")
def list_graph_contents():
    """List normalized content objects from the disposable query projection."""
    with _request_reader() as store:
        return query_projection(store).get_content_objects()


@app.get("/graph/definitions")
def list_graph_definitions():
    """List signed and explicitly migrated Asset definitions."""
    with _request_reader() as store:
        return query_projection(store).get_asset_definitions()


@app.get("/graph/assertions")
def list_graph_assertions(
    definition_id: str = Query(""),
    content_id: str = Query(""),
):
    """List immutable definition-content assertions."""
    with _request_reader() as store:
        return query_projection(store).get_definition_content_assertions(
            definition_id=definition_id, content_id=content_id
        )


@app.post("/worker/claims")
def claim_worker_package(body: CandidateProposalRequest, store=Depends(_request_store)):
    """Authenticate and atomically claim one disclosure-bound worker package."""
    try:
        candidate = candidate_proposal_from_dict(body.model_dump())
        payload = parse_worker_command_payload(candidate, "worker.claim")
        worker_id = payload["worker_id"]
        contract_id = payload["contract_id"]
        lease_seconds = payload["lease_seconds"]
        claimed = claim_next_application_package(
            store,
            worker_id=worker_id,
            contract_id=contract_id,
            lease_seconds=lease_seconds,
            claim_candidate=candidate,
        )
    except (LookupError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if claimed is None:
        raise HTTPException(status_code=409, detail="No eligible contract available")
    sync_worker_command(
        store,
        claimed.command_ids,
        claim_id=claimed.package.claim_id,
        contract_id=claimed.package.contract_id,
    )
    return json.loads(claimed.package.to_json())


@app.post("/worker/claims/{claim_id}/renew")
def renew_worker_claim(
    claim_id: str,
    body: CandidateProposalRequest,
    store=Depends(_request_store),
):
    """Authenticate and renew one fenced claim on any replica."""
    try:
        command = authenticate_worker_command(
            candidate_proposal_from_dict(body.model_dump()),
            "worker.claim.renew",
            store,
        )
        payload = command.payload
        if payload["claim_id"] != claim_id:
            raise ValueError("renewal Candidate claim_id does not match request path")
        claim_epoch = payload["claim_epoch"]
        lease_seconds = payload["lease_seconds"]
        renewed = store.renew_claim(
            claim_id,
            claim_epoch,
            payload["worker_id"],
            lease_seconds=lease_seconds,
            runtime_records=command.runtime_records,
            claim_candidate=command.candidate,
        )
    except (LookupError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if renewed is None:
        raise HTTPException(status_code=409, detail="Claim renewal was rejected")
    sync_worker_command(
        store,
        command.identifiers,
        claim_id=claim_id,
        contract_id=renewed["contract_id"],
    )
    return renewed


@app.post("/worker/submissions")
def submit_worker_candidate(
    body: CandidateProposalRequest, store=Depends(_request_store)
):
    """Commit a signed and claim-fenced worker Candidate on any replica."""
    try:
        proposal = candidate_proposal_from_dict(body.model_dump())
        result, decision = submit_worker_proposal_with_decision(
            proposal,
            store,
        )
        sync_runtime(store, decision=decision)
        return result
    except WorkerSubmissionCommitError as exc:
        raise HTTPException(
            status_code=503, detail="Worker submission storage unavailable"
        ) from exc
    except CandidateCommitRejected as exc:
        sync_runtime(store, decision=exc.decision)
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/contracts/{contract_id}/run", status_code=410)
def run_contract(contract_id: str):
    """Reject the removed server-side worker impersonation endpoint."""
    del contract_id
    raise HTTPException(
        status_code=410,
        detail="Use /worker/claims and signed /worker/submissions",
    )


@app.get("/trace", response_model=list[TraceEntryResponse])
def get_trace(session_id: Optional[str] = Query(None)):
    """Get trace entries, optionally filtered by session ID."""
    require_collaboration()
    if session_id:
        _, entries = _find_trace_for_session(session_id)
        if entries is None:
            raise HTTPException(status_code=404, detail="Session not found")
    else:
        from aigineering.core.trace import JsonLTraceStore

        try:
            with query_store() as store:
                entries = store.get_all()
        except FileNotFoundError:
            # Session-only workspaces can contain an audit export without a DB.
            entries = []
        if entries:
            return [_trace_response(e) for e in entries]

        latest = _latest_session_file()
        if latest is None:
            return []
        store = JsonLTraceStore(str(latest))
        entries = store.get_all()

    return [_trace_response(e) for e in (entries or [])]


@app.get("/sessions", response_model=list[SessionResponse])
def get_sessions():
    """List all sessions."""
    from aigineering.core.session import SessionStore

    session_store = SessionStore()
    sessions = session_store.list_sessions()

    return [
        SessionResponse(
            id=s.id,
            root_contract_id=s.root_contract_id,
            contract_ids=list(s.contract_ids),
            asset_ids=list(s.asset_ids),
            trace_ids=list(s.trace_ids),
            created_at=s.created_at,
        )
        for s in sessions
    ]


@app.get("/assets/{name}", response_model=list[AssetResponse])
def get_assets(name: str):
    """Get assets by name."""
    with _request_reader() as store:
        assets = query_projection(store).get_assets_by_name(name)
        if not assets:
            raise HTTPException(status_code=404, detail=f"No asset named '{name}'")

        return [_asset_response(a) for a in assets]
