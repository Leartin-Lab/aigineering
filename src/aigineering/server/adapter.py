"""Thin HTTP-boundary infrastructure adapter for the Aigineering server.

This module owns only process-level Store opening, optional Redis relay
construction, infrastructure health probing, read-only session/trace listing
(strictly field-allowlisted), and unified WP-1 §3.3 HTTP response serialization.
All task/asset/claim business logic lives in ``aigineering.app``.
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from fastapi.responses import JSONResponse

from aigineering.adapters.redis_query import (
    QueryProjectionUnavailable,
    redis_client,
    redis_errors,
)
from aigineering.app import AppResult, Outcome
from aigineering.core.domain import load_genesis
from aigineering.core.session import SessionStore, session_trace_path
from aigineering.core.sqlite_store import SQLiteStore
from aigineering.core.trace import JsonLTraceStore
from aigineering.local_collaboration import LocalCollaborationService
from aigineering.redis_collaboration import (
    DEFAULT_REDIS_URL,
    RedisCollaborationService,
    RedisCollaborationUnavailable,
)
from aigineering.runtime import claim_next_package as runtime_claim_next_package

__all__ = [
    "IncompatibleStoreSchema",
    "check_redis_health",
    "collaboration_backend",
    "make_collaboration",
    "open_store",
    "query_store",
    "read_redacted_sessions",
    "read_redacted_trace",
    "read_relay_status",
    "require_collaboration",
    "require_redis",
    "result_response",
    "runtime_claim_next_package",
    "status_code_for_result",
]

_NOT_FOUND_CODES = frozenset(
    {"contract_not_found", "asset_not_found", "candidate_not_found"}
)
_CONFLICT_CODES = frozenset(
    {
        "no_eligible_contract",
        "claim_renewal_rejected",
        "snapshot_changed",
        "acceptance_unavailable",
        "invalid_acceptance_history",
        "incompatible_store_schema",
    }
)
_UNAUTH_CODES = frozenset({"unauthenticated", "authentication_rejected"})


class IncompatibleStoreSchema(Exception):
    """The workspace Store schema is incompatible with this reader."""


def _effective_redis_url(redis_url: str | None = None) -> str:
    return redis_url or os.getenv("AIGINEERING_REDIS_URL") or DEFAULT_REDIS_URL


def collaboration_backend(redis_url: str | None = None) -> str:
    """Select the configured collaboration mode without mutating state."""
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


def require_redis(redis_url: str | None = None):
    """Verify Redis connectivity without disclosing connection details."""
    selected_url = _effective_redis_url(redis_url)
    try:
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
        raise RedisCollaborationUnavailable(
            "Redis collaboration service unavailable; check Redis installation and health"
        ) from exc
    except (RuntimeError, TypeError, ValueError) as exc:
        raise RedisCollaborationUnavailable(
            "Redis collaboration service unavailable; check Redis installation and health"
        ) from exc


def require_collaboration() -> str:
    """Validate the configured collaboration backend before servicing a request."""
    mode = collaboration_backend()
    if mode == "redis":
        require_redis()
    elif mode == "auto":
        try:
            require_redis()
        except QueryProjectionUnavailable:
            # Explicit auto mode allows SQLite-backed execution with deferred relay.
            pass
    return mode


def check_redis_health() -> dict[str, Any]:
    """Probe Redis infrastructure without opening or creating a workspace Store."""
    require_redis()
    return {
        "ok": True,
        "backend": "redis",
        "required": collaboration_backend() == "redis",
    }


def open_store(db_path: str = ".aig/store.db", *, read_only: bool = False):
    """Open one operational or read-only Store handle for a single request."""
    try:
        return SQLiteStore(db_path=db_path, read_only=read_only)
    except ValueError as exc:
        raise IncompatibleStoreSchema("incompatible_store_schema") from exc


@contextmanager
def query_store(db_path: str = ".aig/store.db") -> Iterator[Any]:
    """Open a read-only Store handle pinned for one request."""
    store = open_store(db_path=db_path, read_only=True)
    with store:
        yield store


def _redis_service(store: Any, *, redis_url: str | None = None):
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


class _AutoSyncAdapter:
    """Minimal auto-mode relay wrapper passed into ``aigineering.app``."""

    def __init__(self, store: Any, endpoint: str) -> None:
        self._store = store
        self._endpoint = endpoint

    def sync(self) -> bool:
        try:
            service = _redis_service(self._store, redis_url=self._endpoint)
            result = service.sync()
        except QueryProjectionUnavailable:
            return False
        return result is not False


def make_collaboration(store: Any, *, redis_url: str | None = None):
    """Build the relay adapter expected by ``aigineering.app`` write operations."""
    mode = collaboration_backend(redis_url)
    if mode == "local":
        return LocalCollaborationService(store)
    if mode == "auto":
        return _AutoSyncAdapter(store, _effective_redis_url(redis_url))
    return _redis_service(store, redis_url=redis_url)


def read_relay_status(store: Any) -> dict[str, Any]:
    """Inspect relay readiness without syncing, rebuilding, or mutating facts."""
    mode = collaboration_backend()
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
    try:
        status = _redis_service(store).status()
    except QueryProjectionUnavailable as exc:
        status = {
            "available": False,
            "current": False,
            "reason": getattr(exc, "reason", "redis_unavailable"),
            "watermark": None,
            "lag": None,
        }
    available = bool(status.get("available"))
    current = bool(status.get("current"))
    reason = str(status.get("reason", ""))
    keep_progress = available and (current or reason == "revision_lag")
    return {
        "mode": mode,
        "backend": "redis" if mode == "redis" else "sqlite",
        "pending": not current,
        "watermark": status.get("watermark") if keep_progress else None,
        "lag": status.get("lag") if keep_progress else None,
        "reason": reason,
        "relay_available": available,
        "current": current,
    }


def _latest_session_file(traces_dir: str = ".aig/traces") -> Path | None:
    trace_dir = Path(traces_dir)
    if not trace_dir.exists():
        return None
    files = sorted(
        trace_dir.glob("session_*.jsonl"),
        key=lambda path: (path.stat().st_mtime_ns, path.name),
        reverse=True,
    )
    return files[0] if files else None


def _find_trace_for_session(
    session_id: str,
    *,
    sessions_dir: str = ".aig/sessions",
    traces_dir: str = ".aig/traces",
) -> list[Any] | None:
    session = SessionStore(sessions_dir=sessions_dir).get_session(session_id)
    if session is None:
        return None
    trace_dir = Path(traces_dir)
    direct = session_trace_path(trace_dir, session_id)
    if direct.exists():
        return JsonLTraceStore(str(direct)).get_all()
    trace_ids = set(session.trace_ids)
    if trace_dir.exists() and trace_ids:
        files = sorted(
            trace_dir.glob("session_*.jsonl"),
            key=lambda path: (path.stat().st_mtime_ns, path.name),
            reverse=True,
        )
        for path in files:
            entries = JsonLTraceStore(str(path)).get_all()
            if {entry.id for entry in entries} & trace_ids:
                return entries
    return None


def read_redacted_sessions(sessions_dir: str = ".aig/sessions") -> list[dict[str, Any]]:
    """Return strictly allowlisted session manifests (never config/worker snapshots)."""
    sessions = SessionStore(sessions_dir=sessions_dir).list_sessions()
    return [
        {
            "id": session.id,
            "root_contract_id": session.root_contract_id,
            "contract_ids": list(session.contract_ids),
            "asset_ids": list(session.asset_ids),
            "trace_ids": list(session.trace_ids),
            "created_at": session.created_at,
        }
        for session in sessions
    ]


def read_redacted_trace(
    store: Any | None = None,
    *,
    session_id: str | None = None,
    sessions_dir: str = ".aig/sessions",
    traces_dir: str = ".aig/traces",
) -> list[dict[str, Any]] | None:
    """Return strictly allowlisted trace entries without raw payloads or sealed data."""
    if session_id is not None:
        entries = _find_trace_for_session(
            session_id, sessions_dir=sessions_dir, traces_dir=traces_dir
        )
        if entries is None:
            return None
    else:
        entries = list(store.get_all()) if store is not None else []
        if not entries:
            latest = _latest_session_file(traces_dir=traces_dir)
            entries = (
                JsonLTraceStore(str(latest)).get_all() if latest is not None else []
            )
    return [
        {
            "id": entry.id,
            "contract_id": entry.contract_id,
            "event_type": entry.event_type,
            "authority_result": entry.authority_result,
            "timestamp": entry.timestamp,
        }
        for entry in entries
    ]


def _strip_revisions(value: Any) -> Any:
    """Recursively remove global revision keys from Worker-facing JSON payloads."""
    if isinstance(value, Mapping):
        return {
            key: _strip_revisions(item)
            for key, item in value.items()
            if key not in {"revision", "observed_revision", "authoritative_revision"}
        }
    if isinstance(value, list):
        return [_strip_revisions(item) for item in value]
    return value


def status_code_for_result(result: AppResult) -> int:
    """Map an ``AppResult`` outcome to its canonical WP-1 §3.3 HTTP status."""
    outcome = result.outcome
    code = result.error_code or ""
    if outcome is Outcome.COMMITTED:
        return 200
    if outcome is Outcome.PENDING_RELAY:
        return 503
    if outcome is Outcome.UNKNOWN_ERROR:
        return 503
    if outcome is Outcome.AUTH_REJECTED:
        return 401 if code in _UNAUTH_CODES else 403
    if outcome is Outcome.BUSINESS_FAILURE:
        if code in _NOT_FOUND_CODES:
            return 404
        if code in _CONFLICT_CODES:
            return 409
        return 422
    return 500


def result_response(
    result: AppResult,
    *,
    is_worker: bool = False,
    status_code: int | None = None,
) -> JSONResponse:
    """Render one ``AppResult`` into the unified WP-1 §3.3 JSON envelope."""
    resolved_status = (
        status_code if status_code is not None else status_code_for_result(result)
    )
    code = result.error_code or (
        "committed"
        if result.outcome is Outcome.COMMITTED
        else "result_unknown"
        if result.outcome is Outcome.UNKNOWN_ERROR
        else result.outcome.value
    )
    payload: dict[str, Any] = {
        "ok": result.ok,
        "outcome": result.outcome.value,
        "code": code,
    }
    if result.data is not None:
        payload["data"] = _strip_revisions(result.data) if is_worker else result.data
    if result.error_code is not None:
        payload["error_code"] = result.error_code
    if result.reason is not None:
        payload["reason"] = result.reason
    if result.message is not None:
        payload["message"] = result.message
    if not is_worker and result.revision is not None:
        payload["revision"] = result.revision

    identifiers = dict(result.identifiers) if result.identifiers else {}
    if result.outcome is Outcome.PENDING_RELAY:
        payload["relay_pending"] = True
        payload["facts_retained"] = True
        data_dict = result.data if isinstance(result.data, Mapping) else {}
        accepted = bool(
            data_dict.get("candidate_accepted")
            or "receipt_id" in identifiers
            or "head_id" in identifiers
            or "operation_record_id" in identifiers
        )
        payload["candidate_accepted"] = accepted
        if not accepted and "rejection_id" in identifiers:
            # Authentication rejection is audit-only; never echo an unverified candidate_id.
            identifiers.pop("candidate_id", None)
    elif (
        result.outcome is Outcome.AUTH_REJECTED
        and result.error_code in _UNAUTH_CODES
        and "rejection_id" in identifiers
    ):
        identifiers.pop("candidate_id", None)

    if identifiers:
        payload["identifiers"] = identifiers
    return JSONResponse(status_code=resolved_status, content=payload)
