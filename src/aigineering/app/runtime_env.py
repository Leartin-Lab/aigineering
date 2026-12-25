"""Neutral workspace Store, collaboration relay, and durable-member helpers.

This module intentionally excludes model factories (LLMWorker/MockWorker),
local private-key loading (local_identity), CLI modules, and runtime execution
orchestration so ``aigineering.app`` stays free of outer-shell dependencies.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from typing import TYPE_CHECKING

from aigineering.adapters.redis_query import QueryProjectionUnavailable
from aigineering.auto_collaboration import (
    AutoCollaborationService,
    pending_notice,
    retry_window,
)
from aigineering.core.commitment import CommitmentDecision
from aigineering.core.query_projection import StoreQueryProjection
from aigineering.core.sqlite_store import SQLiteStore
from aigineering.protocol.runtime_record import (
    RuntimeRecord,
    runtime_record_effective_payload,
)
from aigineering.redis_collaboration import (
    DEFAULT_REDIS_URL,
    RedisCollaborationService,
    RedisCollaborationUnavailable,
)

if TYPE_CHECKING:
    from aigineering.core.worker_coordination import WorkerCommandIds


class IncompatibleStoreSchema(Exception):
    """The workspace cannot be inspected by this version of the reader."""


def effective_redis_url(redis_url: str | None = None) -> str:
    """Resolve the effective Redis endpoint URL without exposing secrets."""
    return redis_url or os.getenv("AIGINEERING_REDIS_URL") or DEFAULT_REDIS_URL


def require_redis(redis_url: str | None = None):
    """Connect to the required Redis service with a bounded health check."""
    selected_url = effective_redis_url(redis_url)
    try:
        from aigineering.adapters.redis_query import redis_client, redis_errors

        errors = redis_errors()
    except (ImportError, RuntimeError, TypeError, ValueError) as exc:
        raise RedisCollaborationUnavailable(
            "Redis collaboration service unavailable; check Redis installation and health"
        ) from exc
    try:
        client = redis_client(selected_url)
        if not client.ping():
            raise RedisCollaborationUnavailable(
                "Redis collaboration service unavailable; check Redis health"
            )
        return client
    except RedisCollaborationUnavailable:
        raise
    except errors as exc:
        # Never include redis-py exception text: it may echo connection details.
        raise RedisCollaborationUnavailable(
            "Redis collaboration service unavailable; check Redis installation and health"
        ) from exc
    except (RuntimeError, TypeError, ValueError) as exc:
        raise RedisCollaborationUnavailable(
            "Redis collaboration service unavailable; check Redis installation and health"
        ) from exc


def collaboration_backend(redis_url: str | None = None) -> str:
    """Select a local Store or a strictly configured Redis relay."""
    if redis_url is not None:
        return "redis"
    mode = os.getenv("AIGINEERING_COLLABORATION", "").strip()
    if mode not in ("", "local", "redis", "auto"):
        raise RedisCollaborationUnavailable(
            "AIGINEERING_COLLABORATION must be local, redis or auto",
            reason="invalid_configuration",
        )
    if mode:
        return mode
    return "redis" if os.getenv("AIGINEERING_REDIS_URL") else "local"


def require_collaboration() -> None:
    """Check the selected collaboration backend before any operational write."""
    mode = collaboration_backend()
    if mode == "redis":
        require_redis()
    elif mode == "auto":
        retry_window(effective_redis_url()).attempt(require_redis)


def collaboration_service(store, *, redis_url: str | None = None):
    """Use the same backend for operational reads, synchronization and waiting."""
    mode = collaboration_backend(redis_url)
    if mode == "auto":
        endpoint = effective_redis_url()
        return AutoCollaborationService(
            store,
            retry_window(endpoint),
            lambda: redis_collaboration_service(store, redis_url=endpoint),
        )
    if mode == "local":
        from aigineering.local_collaboration import LocalCollaborationService

        return LocalCollaborationService(store)
    return redis_collaboration_service(store, redis_url=redis_url)


def redis_collaboration_service(store, *, redis_url: str | None = None):
    """Open the relay explicitly, including for Redis administration."""
    from aigineering.adapters.redis_query import redis_errors
    from aigineering.core.domain import load_genesis

    client = require_redis(redis_url)
    try:
        genesis = load_genesis(store)
        domain_id = genesis.id
    except (AttributeError, LookupError):
        domain_id = None
    return RedisCollaborationService(
        store,
        client,
        domain_id=domain_id,
        redis_errors=redis_errors(),
    )


def derive_relay_status(mode: str, status: dict | None = None) -> dict:
    """Map raw relay status into the shared application status fields."""
    if mode == "local":
        return {
            "mode": "local",
            "backend": "sqlite",
            "pending": False,
            "watermark": None,
            "lag": None,
            "reason": "",
            "relay_available": None,
            "current": True,
        }
    raw = status or {}
    available = bool(raw.get("available"))
    current = bool(raw.get("current"))
    reason = str(raw.get("reason", ""))
    keep_progress = available and (current or reason == "revision_lag")
    return {
        "mode": mode,
        "backend": "redis" if mode == "redis" else "sqlite",
        "pending": not current,
        "watermark": raw.get("watermark") if keep_progress else None,
        "lag": raw.get("lag") if keep_progress else None,
        "reason": reason,
        "relay_available": available,
        "current": current,
    }


def collaboration_status(store) -> dict:
    """Inspect the selected feed without publishing records or advancing a cursor."""
    mode = collaboration_backend()
    revision = store.get_runtime_revision()
    if mode == "local":
        mapped = derive_relay_status(mode)
        mapped.pop("current")
        mapped.pop("relay_available")
        return {"authoritative_revision": revision, **mapped}
    try:
        status = redis_collaboration_service(store).status()
    except RedisCollaborationUnavailable as exc:
        status = {"available": False, "reason": exc.reason}
    mapped = derive_relay_status(mode, status)
    mapped.pop("current")
    return {"authoritative_revision": revision, **mapped}


def persistent_store(
    db_path: str = ".aig/store.db", *, read_only: bool = False
) -> SQLiteStore:
    """Open the default local operational StorePort."""
    return SQLiteStore(db_path=db_path, read_only=read_only)


@contextmanager
def query_store(db_path: str = ".aig/store.db"):
    """Pin one read-only SQLite transaction for a complete local query."""
    try:
        store = persistent_store(db_path=db_path, read_only=True)
    except ValueError as exc:
        raise IncompatibleStoreSchema(
            "Incompatible workspace schema. Back up the Store and use a compatible reader."
        ) from exc
    with store, store.read_transaction():
        yield store


def query_projection(store, *, redis_url: str | None = None, strict: bool = True):
    """Use the selected backend for CLI and HTTP read views."""
    if collaboration_backend(redis_url) != "redis":
        return StoreQueryProjection(store)
    return redis_query_projection(store, redis_url=redis_url, strict=strict)


def redis_query_projection(store, *, redis_url: str | None = None, strict: bool = True):
    """Build the Redis read view, respecting explicit library fallback settings."""
    from aigineering.adapters.redis_query import (
        RedisQueryProjection,
        redis_client,
        redis_errors,
    )
    from aigineering.core.domain import load_genesis

    selected_url = effective_redis_url(redis_url)
    client = require_redis(selected_url) if strict else redis_client(selected_url)
    try:
        genesis = load_genesis(store)
    except (AttributeError, LookupError):
        if not strict:
            return StoreQueryProjection(
                store,
                redis_configured=True,
                reason="domain_uninitialized",
            )
        raise RedisCollaborationUnavailable(
            "Redis collaboration domain_uninitialized; run 'aig domain init'"
        )
    return RedisQueryProjection(
        store,
        client,
        domain_id=genesis.id,
        redis_errors=redis_errors(),
        strict=strict,
    )


def validate_worker_id(worker_id: str) -> None:
    """Validate an explicit local execution identity before provisioning it."""
    if not isinstance(worker_id, str) or not worker_id.strip():
        raise ValueError("worker ID must be non-empty text")
    try:
        encoded = worker_id.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise ValueError("worker ID must be valid UTF-8") from exc
    if len(encoded) > 256:
        raise ValueError("worker ID exceeds 256 UTF-8 bytes")


class RedisSyncPending(QueryProjectionUnavailable):
    """SQLite committed a decision, but its operational relay is pending."""

    def __init__(
        self,
        *,
        accepted: bool | None = None,
        decision: CommitmentDecision | None = None,
        data: dict | None = None,
        identifiers: dict | None = None,
        revision: int | None = None,
        reason: str = "redis_unavailable",
    ) -> None:
        super().__init__(
            "Redis synchronization pending; committed facts are retained. "
            "Restore Redis and run 'aig redis sync' before continuing."
        )
        self.accepted = accepted
        self.decision = decision
        self.data = data
        self.identifiers = identifiers
        self.revision = revision
        self.reason = reason

    def committed_identifiers(self) -> dict:
        """Render only exact SQLite identifiers, without signed material."""
        identifiers = dict(self.identifiers or {})
        if self.revision is not None:
            identifiers["revision"] = self.revision
        if self.decision is None:
            return identifiers
        decision = self.decision
        asset_ids = dict.fromkeys(asset.id for asset in decision.assets)
        contract_ids = dict.fromkeys(contract.id for contract in decision.contracts)
        for record in decision.runtime_records:
            if (
                record.record_type == "candidate.received"
                and record.payload.get("candidate_id") == decision.candidate_id
            ):
                identifiers["candidate_id"] = decision.candidate_id
                identifiers["receipt_id"] = record.id
            elif (
                record.record_type == "candidate.committed"
                and record.payload.get("candidate_id") == decision.candidate_id
            ):
                identifiers["head_id"] = record.id
            elif record.record_type in {
                "candidate.rejected",
                "candidate.authentication_rejected",
            }:
                identifiers["rejection_id"] = record.id
            elif record.record_type == "asset.attested":
                asset_ids[record.payload["asset_id"]] = None
                contract_ids[record.payload["contract_id"]] = None
            elif record.record_type == "lifecycle.terminal":
                contract_ids[record.payload["contract_id"]] = None
            elif record.record_type == "claim.submitted":
                identifiers["claim_id"] = record.payload["claim_id"]
                contract_ids[record.payload["contract_id"]] = None
            elif record.record_type == "replacement.claimed":
                identifiers.setdefault("replacement_claim_ids", []).append(
                    record.payload["claim"]["id"]
                )
        if asset_ids:
            identifiers["asset_ids"] = list(asset_ids)
        if contract_ids:
            identifiers["contract_ids"] = list(contract_ids)
        return identifiers


def sync_runtime(
    store,
    *,
    accepted: bool | None = None,
    decision: CommitmentDecision | None = None,
    identifiers: dict | None = None,
) -> None:
    """Relay committed facts without pretending that Redis shares the transaction."""
    try:
        if collaboration_service(store).sync() is not False:
            return
    except QueryProjectionUnavailable as exc:
        raise RedisSyncPending(
            accepted=decision.accepted if decision is not None else accepted,
            decision=decision,
            identifiers=identifiers,
            revision=(
                store.get_runtime_revision()
                if decision is not None or identifiers
                else None
            ),
            reason=getattr(exc, "reason", "redis_unavailable"),
        ) from exc
    if decision is not None or identifiers:
        pending = RedisSyncPending(decision=decision, identifiers=identifiers)
        pending_notice(store.get_runtime_revision(), **pending.committed_identifiers())


def sync_worker_command(
    store, ids: WorkerCommandIds, *, claim_id: str, contract_id: str
) -> None:
    """Relay an accepted claim or renewal using only the verified command IDs."""
    sync_runtime(
        store,
        accepted=True,
        identifiers={
            "candidate_id": ids.candidate_id,
            "receipt_id": ids.receipt_id,
            "operation_record_id": ids.operation_record_id,
            "claim_id": claim_id,
            "contract_ids": [contract_id],
        },
    )


def order_application_contract_ids(store, contract_ids):
    """Keep the declared application scope in its existing stable order."""
    return tuple(contract_ids)


def require_accepted(decision: CommitmentDecision) -> CommitmentDecision:
    """Return an accepted decision or raise with the recorded rejection reason."""
    if decision.accepted:
        return decision
    rejection = next(
        (
            record
            for record in decision.runtime_records
            if record.record_type.endswith("rejected")
        ),
        None,
    )
    if rejection is None:
        raise ValueError("Candidate was not accepted and produced no rejection record")
    raise ValueError(str(rejection.payload.get("reason", "Candidate was rejected")))


def verify_durable_candidate_member(
    store, decision, member: RuntimeRecord
) -> RuntimeRecord:
    """Verify one returned Candidate output against its exact receipt and head."""
    if not isinstance(decision, CommitmentDecision) or not decision.accepted:
        raise ValueError("Candidate decision did not accept an output")
    receipts = tuple(
        record
        for record in decision.runtime_records
        if record.record_type == "candidate.received"
        and record.payload.get("candidate_id") == decision.candidate_id
    )
    heads = tuple(
        record
        for record in decision.runtime_records
        if record.record_type == "candidate.committed"
        and record.payload.get("candidate_id") == decision.candidate_id
    )
    if len(receipts) != 1 or len(heads) != 1:
        raise RuntimeError("accepted Candidate result has no unique receipt and head")
    receipt, head = receipts[0], heads[0]
    committed_ids = tuple(head.payload.get("committed_record_ids", ()))
    if (
        receipt.id not in head.causal_parents
        or member.id not in committed_ids
        or member.id not in head.causal_parents
    ):
        raise RuntimeError(
            "Candidate output is not a member of its exact committed head"
        )
    for expected in (receipt, member, head):
        durable = store.get_runtime_record(expected.id)
        if (
            durable is None
            or durable.id != expected.id
            or durable.record_type != expected.record_type
            or durable.schema_version != expected.schema_version
            or runtime_record_effective_payload(durable)
            != runtime_record_effective_payload(expected)
        ):
            raise RuntimeError("accepted Candidate result is not durably identical")
    return store.get_runtime_record(member.id)


def verify_durable_rejection_member(store, decision) -> RuntimeRecord:
    """Return the exact durable rejection fact from this non-accepted decision."""
    if not isinstance(decision, CommitmentDecision) or decision.accepted:
        raise ValueError("Candidate decision is not a rejection")
    matches = tuple(
        record
        for record in decision.runtime_records
        if record.record_type
        in {
            "candidate.rejected",
            "candidate.authentication_rejected",
        }
    )
    if len(matches) != 1:
        raise RuntimeError("rejected Candidate decision has no unique rejection fact")
    expected = matches[0]
    durable = store.get_runtime_record(expected.id)
    if (
        durable is None
        or durable.id != expected.id
        or durable.record_type != expected.record_type
        or durable.schema_version != expected.schema_version
        or runtime_record_effective_payload(durable)
        != runtime_record_effective_payload(expected)
    ):
        raise RuntimeError("Candidate rejection is not durably identical")
    return durable
