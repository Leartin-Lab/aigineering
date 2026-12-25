"""Application status, domain-binding, and Candidate reconciliation queries."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from aigineering.app.principals import OperatorPrincipal, WorkerPrincipal
from aigineering.app.reads import (
    ContractReadStore,
    _forbidden,
    _worker_claim_is_current,
)
from aigineering.app.results import AppResult, Outcome
from aigineering.core.actor_facts import load_effective_actor_keys
from aigineering.core.domain import load_genesis
from aigineering.core.publication_history import (
    committed_candidate_decision,
    read_effect_types,
)
from aigineering.protocol.candidate import GenesisManifest
from aigineering.protocol.runtime_record import validate_runtime_record

_REQUIRED_STATUS_KEYS = frozenset(
    {
        "mode",
        "backend",
        "pending",
        "watermark",
        "lag",
        "reason",
        "relay_available",
    }
)


def collaboration_status(
    store: ContractReadStore,
    principal: OperatorPrincipal | WorkerPrincipal,
    *,
    status_reader: Callable[[ContractReadStore], Mapping[str, Any]] | None = None,
) -> AppResult:
    """Return read-only workspace collaboration status for Operators only."""
    with store.read_snapshot():
        genesis = load_genesis(store)
        if not isinstance(principal, OperatorPrincipal) or (
            principal.domain_id != genesis.id
        ):
            return _forbidden()
        revision = store.get_runtime_revision()
    if status_reader is not None:
        try:
            raw = status_reader(store)
        except Exception:
            return AppResult(
                Outcome.UNKNOWN_ERROR,
                error_code="collaboration_status_unavailable",
                message="Collaboration status is unavailable",
            )
        if not isinstance(raw, Mapping) or not _REQUIRED_STATUS_KEYS <= set(raw):
            return AppResult(
                Outcome.UNKNOWN_ERROR,
                error_code="collaboration_status_unavailable",
                message="Collaboration status is unavailable",
            )
        mode = str(raw["mode"])
        backend = str(raw["backend"])
        data = {
            "mode": mode,
            "backend": backend,
            "authoritative_revision": revision,
            "pending": bool(raw["pending"]),
            "watermark": raw["watermark"],
            "lag": raw["lag"],
            "reason": str(raw["reason"]),
            "relay_available": raw["relay_available"],
        }
        return AppResult(Outcome.COMMITTED, data=data, revision=revision)

    from aigineering.app.runtime_env import collaboration_backend
    from aigineering.redis_collaboration import RedisCollaborationUnavailable

    try:
        effective_mode = collaboration_backend()
    except RedisCollaborationUnavailable:
        return AppResult(
            Outcome.COMMITTED,
            data={
                "mode": "invalid",
                "backend": "sqlite",
                "authoritative_revision": revision,
                "pending": True,
                "watermark": None,
                "lag": None,
                "reason": "invalid_configuration",
                "relay_available": False,
            },
            revision=revision,
        )
    backend = "redis" if effective_mode == "redis" else "sqlite"
    data = {
        "mode": effective_mode,
        "backend": backend,
        "authoritative_revision": revision,
        "pending": effective_mode != "local",
        "watermark": None,
        "lag": None,
        "reason": "" if effective_mode == "local" else "relay_status_unavailable",
        "relay_available": None if effective_mode == "local" else False,
    }
    return AppResult(Outcome.COMMITTED, data=data, revision=revision)


def get_domain_binding(
    store: ContractReadStore,
    principal: OperatorPrincipal | WorkerPrincipal,
) -> AppResult:
    """Return a read-only domain and claim-binding summary for the caller."""
    with store.read_snapshot():
        genesis = load_genesis(store)
        if isinstance(principal, OperatorPrincipal):
            if principal.domain_id != genesis.id:
                return _forbidden()
            revision = store.get_runtime_revision()
            return AppResult(
                Outcome.COMMITTED,
                data={
                    "principal_kind": "operator",
                    "domain_id": genesis.id,
                },
                revision=revision,
            )
        if not isinstance(principal, WorkerPrincipal):
            return _forbidden()
        if principal.domain_id != genesis.id or not _worker_claim_is_current(
            store, principal, genesis
        ):
            return _forbidden()
        contract = store.get_contract(principal.contract_id)
        registration = store.get_worker_registration(principal.worker_id)
        claim = store.get_claim(principal.contract_id)
        if contract is None or registration is None or claim is None:
            return _forbidden()
        root_contract_id = _root_contract_id(store, contract)
        return AppResult(
            Outcome.COMMITTED,
            data={
                "principal_kind": "worker",
                "domain_id": genesis.id,
                "contract_id": contract.id,
                "root_contract_id": root_contract_id,
                "claim_id": claim["claim_id"],
                "claim_epoch": claim["epoch"],
                "package_id": claim.get("package_id"),
                "worker_id": registration.worker_id,
                "registration_version": registration.version,
            },
        )


def reconcile_candidate(
    store: ContractReadStore,
    candidate_id: str,
    principal: OperatorPrincipal | WorkerPrincipal,
) -> AppResult:
    """Return a committed Candidate audit summary scoped strictly to the caller."""
    with store.read_snapshot():
        genesis = load_genesis(store)
        if isinstance(principal, OperatorPrincipal):
            if principal.domain_id != genesis.id:
                return _forbidden()
            if not isinstance(candidate_id, str) or not candidate_id.strip():
                return AppResult(
                    Outcome.BUSINESS_FAILURE,
                    error_code="invalid_request",
                    reason="candidate_id must be a non-empty string",
                )
            revision = store.get_runtime_revision()
            summary = _committed_candidate_summary(
                store, candidate_id, domain_id=genesis.id
            )
            if summary is None:
                return AppResult(
                    Outcome.BUSINESS_FAILURE,
                    error_code="candidate_not_found",
                    reason="Committed Candidate not found",
                )
            return AppResult(
                Outcome.COMMITTED,
                data=summary,
                revision=revision,
            )

        if not isinstance(principal, WorkerPrincipal):
            return _forbidden()
        if (
            not isinstance(candidate_id, str)
            or not candidate_id.strip()
            or principal.domain_id != genesis.id
            or not _worker_registration_is_current(store, principal, genesis)
        ):
            return _forbidden()
        summary = _committed_candidate_summary(
            store,
            candidate_id,
            domain_id=genesis.id,
            worker_principal=principal,
        )
        if summary is None:
            return _forbidden()
        return AppResult(Outcome.COMMITTED, data=summary)


def _worker_registration_is_current(
    store: ContractReadStore,
    principal: WorkerPrincipal,
    genesis: GenesisManifest,
) -> bool:
    registration = store.get_worker_registration(principal.worker_id)
    if (
        registration is None
        or not registration.enabled
        or registration.actor_id != principal.actor_id
        or registration.key_id != principal.key_id
    ):
        return False
    current_key = next(
        (
            key
            for key in load_effective_actor_keys(store, genesis)
            if key.actor_id == principal.actor_id and key.key_id == principal.key_id
        ),
        None,
    )
    return current_key is not None and not current_key.revoked


def _committed_candidate_summary(
    store: ContractReadStore,
    candidate_id: str,
    *,
    domain_id: str,
    worker_principal: WorkerPrincipal | None = None,
) -> dict[str, Any] | None:
    try:
        history = tuple(store.read_candidate_publication(candidate_id))
    except (KeyError, TypeError, ValueError):
        return None
    if not history:
        return None
    receipts = tuple(
        row
        for row in history
        if row.record_type == "candidate.received"
        and row.payload.get("candidate_id") == candidate_id
    )
    heads = tuple(
        row
        for row in history
        if row.record_type == "candidate.committed"
        and row.payload.get("candidate_id") == candidate_id
    )
    if len(receipts) != 1 or len(heads) != 1:
        return None
    receipt, head = receipts[0], heads[0]
    try:
        validate_runtime_record(receipt)
        decision = committed_candidate_decision(receipt, history)
        effect_types = read_effect_types(receipt.payload)
    except (KeyError, TypeError, ValueError):
        return None
    if receipt.payload.get("domain_id") != domain_id:
        return None

    receipt_contract_id = receipt.payload.get("contract_id")
    receipt_claim_id = receipt.payload.get("claim_id")
    if worker_principal is not None:
        if (
            receipt_contract_id != worker_principal.contract_id
            or receipt_claim_id != worker_principal.claim_id
            or receipt.payload.get("actor_id") != worker_principal.actor_id
            or receipt.payload.get("key_id") != worker_principal.key_id
            or not _claim_closure_matches_worker(
                store,
                worker_principal,
                candidate_id=candidate_id,
                receipt_id=receipt.id,
                closure_records=decision.runtime_records,
            )
        ):
            return None

    contract_ids = list(
        dict.fromkeys(
            [contract.id for contract in decision.contracts]
            + (
                [receipt_contract_id]
                if isinstance(receipt_contract_id, str) and receipt_contract_id
                else []
            )
        )
    )
    summary: dict[str, Any] = {
        "candidate_id": candidate_id,
        "committed": True,
        "receipt_id": receipt.id,
        "head_id": head.id,
        "actor_id": receipt.payload.get("actor_id"),
        "key_id": receipt.payload.get("key_id"),
        "effect_types": list(effect_types),
        "contract_ids": contract_ids,
        "asset_ids": [asset.id for asset in decision.assets],
    }
    if isinstance(receipt_claim_id, str) and receipt_claim_id:
        summary["claim_id"] = receipt_claim_id
    return summary


def _claim_closure_matches_worker(
    store: ContractReadStore,
    principal: WorkerPrincipal,
    *,
    candidate_id: str,
    receipt_id: str,
    closure_records: tuple[Any, ...],
) -> bool:
    grants = tuple(
        row
        for row in store.read_task_facts(principal.contract_id, ("claim.granted",))
        if row.record_type == "claim.granted"
        and row.payload.get("claim_id") == principal.claim_id
    )
    if len(grants) != 1:
        return False
    grant = grants[0]
    try:
        validate_runtime_record(grant)
    except (KeyError, TypeError, ValueError):
        return False
    if (
        grant.payload.get("contract_id") != principal.contract_id
        or grant.payload.get("worker_id") != principal.worker_id
        or type(grant.payload.get("epoch")) is not int
        or grant.payload.get("epoch") != principal.epoch
    ):
        return False
    package_id = grant.payload.get("package_id")
    if not isinstance(package_id, str) or not package_id:
        return False
    submissions = tuple(
        row for row in closure_records if row.record_type == "claim.submitted"
    )
    if len(submissions) != 1:
        return False
    submitted = submissions[0]
    try:
        validate_runtime_record(submitted)
    except (KeyError, TypeError, ValueError):
        return False
    parents = tuple(submitted.causal_parents)
    return (
        grant.id in parents
        and receipt_id in parents
        and submitted.payload.get("candidate_id") == candidate_id
        and submitted.payload.get("contract_id") == principal.contract_id
        and submitted.payload.get("claim_id") == principal.claim_id
        and submitted.payload.get("worker_id") == principal.worker_id
        and submitted.payload.get("package_id") == package_id
        and type(submitted.payload.get("epoch")) is int
        and submitted.payload.get("epoch") == principal.epoch
    )


def _root_contract_id(store: ContractReadStore, contract: Any) -> str:
    current = contract
    seen = {contract.id}
    while current.parent_id:
        if current.parent_id in seen:
            break
        parent = store.get_contract(current.parent_id)
        if parent is None:
            return current.parent_id
        seen.add(parent.id)
        current = parent
    return current.id
