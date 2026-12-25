"""Cursor-bounded event reading and waiting with strict Worker isolation."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import re
import time
from collections.abc import Mapping
from typing import Any

from aigineering.app.principals import OperatorPrincipal, WorkerPrincipal
from aigineering.app.reads import AssetReadStore, _forbidden, _worker_claim_is_current
from aigineering.app.results import AppResult, Outcome
from aigineering.app.status import _claim_closure_matches_worker
from aigineering.core.disclosure import (
    DisclosurePolicyError,
    compute_disclosure,
    validate_disclosure_policy_in_pages,
)
from aigineering.core.domain import load_genesis
from aigineering.core.publication_history import committed_candidate_decision
from aigineering.core.session import RuntimeRecordReferenceContext
from aigineering.local_collaboration import _PageHeads, _PageRecords
from aigineering.protocol.runtime_record import validate_runtime_record
from aigineering.redis_collaboration import _record_contract_ids, _record_worker_ids

DISCLOSURE_PROJECTION_VERSION = 1
_RAW_SCAN_PAGE_SIZE = 64
MAX_EVENT_LIMIT = 1000
MAX_WAIT_SECONDS = 60.0
_MAX_CURSOR_LENGTH = 4096
_BASE64URL_TOKEN = re.compile(r"[A-Za-z0-9_-]+\Z")

# Exact WP-1 §3.2 allowlist for Worker-visible event types.
WORKER_EVENT_ALLOWLIST = frozenset(
    {
        "contract.declared",
        "asset.committed",
        "asset.attested",
        "output.qualified",
        "claim.granted",
        "claim.renewed",
        "claim.submitted",
        "claim.released",
        "claim.expired",
        "worker.claim.requested",
        "worker.claim.renew.requested",
        "candidate.received",
        "candidate.committed",
        "candidate.rejected",
        "attempt.closed",
        "worker.invocation_failed",
        "lifecycle.terminal",
        "worker_failure.recovery_scheduled",
        "worker_failure.recovery_unavailable",
        "candidate_rejection.recovery_scheduled",
        "candidate_rejection.recovery_unavailable",
        "claim_expiration.recovery_scheduled",
        "claim_expiration.recovery_unavailable",
    }
)

_CLAIM_LIFECYCLE_TYPES = frozenset(
    {
        "claim.granted",
        "claim.renewed",
        "claim.submitted",
        "claim.released",
        "claim.expired",
    }
)

_CLAIM_BOUND_TYPES = frozenset(
    {
        *_CLAIM_LIFECYCLE_TYPES,
        "worker.claim.renew.requested",
        "candidate.received",
        "candidate.rejected",
        "attempt.closed",
        "worker.invocation_failed",
    }
)

_RECOVERY_TYPES = frozenset(
    {
        "worker_failure.recovery_scheduled",
        "worker_failure.recovery_unavailable",
        "candidate_rejection.recovery_scheduled",
        "candidate_rejection.recovery_unavailable",
        "claim_expiration.recovery_scheduled",
        "claim_expiration.recovery_unavailable",
    }
)


def read_events(
    store: AssetReadStore,
    principal: OperatorPrincipal | WorkerPrincipal,
    *,
    after_revision: int = 0,
    contract_id: str | None = None,
    cursor: str | None = None,
    limit: int = 100,
) -> AppResult:
    """Read a bounded page of events scoped strictly to the caller."""
    if type(limit) is not int or limit < 1 or limit > MAX_EVENT_LIMIT:
        return AppResult(
            Outcome.BUSINESS_FAILURE,
            error_code="invalid_limit",
            reason="limit must be a positive integer within the configured bound",
        )
    if isinstance(principal, OperatorPrincipal):
        if cursor is not None:
            return AppResult(
                Outcome.BUSINESS_FAILURE,
                error_code="invalid_request",
                reason="Operator event reads use after_revision, not cursor",
            )
        if type(after_revision) is not int or after_revision < 0:
            return AppResult(
                Outcome.BUSINESS_FAILURE,
                error_code="invalid_request",
                reason="after_revision must be a non-negative integer",
            )
        if contract_id is not None and (
            not isinstance(contract_id, str) or not contract_id.strip()
        ):
            return AppResult(
                Outcome.BUSINESS_FAILURE,
                error_code="invalid_request",
                reason="contract_id must be a non-empty string when provided",
            )
        return _read_operator_events(
            store,
            principal,
            after_revision=after_revision,
            contract_id=contract_id,
            limit=limit,
        )
    if not isinstance(principal, WorkerPrincipal):
        return _forbidden()
    if type(after_revision) is not int or after_revision != 0:
        return _forbidden()
    return _read_worker_events(
        store,
        principal,
        contract_id=contract_id,
        cursor=cursor,
        limit=limit,
    )


def wait_events(
    store: AssetReadStore,
    principal: OperatorPrincipal | WorkerPrincipal,
    *,
    after_revision: int = 0,
    contract_id: str | None = None,
    cursor: str | None = None,
    limit: int = 100,
    timeout: float = 0.0,
) -> AppResult:
    """Wait up to *timeout* seconds for visible events without hidden wakes."""
    if (
        type(timeout) not in (int, float)
        or not math.isfinite(timeout)
        or timeout < 0
        or timeout > MAX_WAIT_SECONDS
    ):
        return AppResult(
            Outcome.BUSINESS_FAILURE,
            error_code="invalid_request",
            reason="timeout must be a finite non-negative number within bounds",
        )
    deadline = time.monotonic() + float(timeout)
    delay = 0.01
    while True:
        result = read_events(
            store,
            principal,
            after_revision=after_revision,
            contract_id=contract_id,
            cursor=cursor,
            limit=limit,
        )
        if result.outcome is not Outcome.COMMITTED:
            return result
        data = result.data or {}
        if data.get("events") or data.get("gap"):
            return result
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return result
        time.sleep(min(delay, remaining))
        delay = min(0.25, delay * 2)


def _read_operator_events(
    store: AssetReadStore,
    principal: OperatorPrincipal,
    *,
    after_revision: int,
    contract_id: str | None,
    limit: int,
) -> AppResult:
    with store.read_snapshot():
        genesis = load_genesis(store)
        if principal.domain_id != genesis.id:
            return _forbidden()
        authoritative_revision = store.get_runtime_revision()
        if after_revision > authoritative_revision:
            return AppResult(
                Outcome.COMMITTED,
                data={
                    "events": [],
                    "next_revision": after_revision,
                    "authoritative_revision": authoritative_revision,
                    "gap": True,
                    "snapshot_required": True,
                    "gap_reason": "cursor_ahead",
                },
                revision=authoritative_revision,
            )
        collected: list[dict[str, Any]] = []
        scan_after = after_revision
        while len(collected) < limit and scan_after < authoritative_revision:
            rows = store.scan_runtime_records(
                after_revision=scan_after,
                through_revision=authoritative_revision,
                limit=_RAW_SCAN_PAGE_SIZE,
            )
            if not rows:
                break
            records = _PageRecords(store, rows)
            context = RuntimeRecordReferenceContext(records, _PageHeads(records), False)
            for revision, record in rows:
                contract_ids = _safe_contract_ids(record, context)
                worker_ids = _safe_worker_ids(record, context)
                if contract_id is not None and contract_id not in contract_ids:
                    continue
                collected.append(
                    {
                        "stream_id": f"{revision}-0",
                        "revision": revision,
                        "record_id": record.id,
                        "record_type": record.record_type,
                        "contract_ids": contract_ids,
                        "worker_ids": worker_ids,
                    }
                )
                if len(collected) >= limit:
                    break
            last_revision = rows[-1][0]
            if last_revision <= scan_after or len(rows) < _RAW_SCAN_PAGE_SIZE:
                break
            scan_after = last_revision
        next_revision = collected[-1]["revision"] if collected else after_revision
        return AppResult(
            Outcome.COMMITTED,
            data={
                "events": collected,
                "next_revision": next_revision,
                "authoritative_revision": authoritative_revision,
                "gap": False,
                "snapshot_required": False,
                "gap_reason": None,
            },
            revision=authoritative_revision,
        )


def _read_worker_events(
    store: AssetReadStore,
    principal: WorkerPrincipal,
    *,
    contract_id: str | None,
    cursor: str | None,
    limit: int,
) -> AppResult:
    if (
        not isinstance(contract_id, str)
        or not contract_id.strip()
        or contract_id != principal.contract_id
    ):
        return _forbidden()
    with store.read_snapshot():
        genesis = load_genesis(store)
        if principal.domain_id != genesis.id or not _worker_claim_is_current(
            store, principal, genesis
        ):
            return _forbidden()
        contract = store.get_contract(principal.contract_id)
        if contract is None:
            return _forbidden()
        upper_revision = store.get_runtime_revision()
        disclosed_visible_ids = _worker_visible_asset_ids(
            store, contract, through_revision=upper_revision
        )
        if disclosed_visible_ids is None:
            return _forbidden()

        scope_digest = _worker_scope_digest(principal)
        start_cursor = _encode_worker_cursor(scope_digest, "")
        if cursor is None:
            anchor_id = ""
            input_cursor = start_cursor
        else:
            decoded = _decode_worker_cursor(cursor)
            if decoded is None or decoded["scope"] != scope_digest:
                return _forbidden()
            if decoded["version"] != DISCLOSURE_PROJECTION_VERSION:
                return AppResult(
                    Outcome.COMMITTED,
                    data={
                        "events": [],
                        "next_cursor": start_cursor,
                        "gap": True,
                        "snapshot_required": True,
                        "gap_reason": "projection_version_mismatch",
                    },
                )
            anchor_id = decoded["anchor"]
            input_cursor = cursor

        scan_after = 0
        if anchor_id:
            found_revision = _locate_worker_anchor_revision(
                store,
                principal,
                anchor_id=anchor_id,
                through_revision=upper_revision,
                disclosed_visible_ids=disclosed_visible_ids,
            )
            if found_revision is None:
                return AppResult(
                    Outcome.COMMITTED,
                    data={
                        "events": [],
                        "next_cursor": start_cursor,
                        "gap": True,
                        "snapshot_required": True,
                        "gap_reason": "anchor_unrecoverable",
                    },
                )
            scan_after = found_revision

        visible: list[dict[str, Any]] = []
        while len(visible) < limit and scan_after < upper_revision:
            rows = store.scan_runtime_records(
                after_revision=scan_after,
                through_revision=upper_revision,
                limit=_RAW_SCAN_PAGE_SIZE,
            )
            if not rows:
                break
            records = _PageRecords(store, rows)
            context = RuntimeRecordReferenceContext(records, _PageHeads(records), False)
            for _revision, record in rows:
                if _is_record_visible_to_worker(
                    store,
                    record,
                    context,
                    principal,
                    disclosed_visible_ids=disclosed_visible_ids,
                ):
                    visible.append(
                        {
                            "event_id": record.id,
                            "record_type": record.record_type,
                            "contract_id": principal.contract_id,
                        }
                    )
                    if len(visible) >= limit:
                        break
            last_revision = rows[-1][0]
            if last_revision <= scan_after or len(rows) < _RAW_SCAN_PAGE_SIZE:
                break
            scan_after = last_revision

        next_cursor = (
            _encode_worker_cursor(scope_digest, visible[-1]["event_id"])
            if visible
            else input_cursor
        )
        return AppResult(
            Outcome.COMMITTED,
            data={
                "events": visible,
                "next_cursor": next_cursor,
                "gap": False,
                "snapshot_required": False,
                "gap_reason": None,
            },
        )


def _worker_visible_asset_ids(
    store: AssetReadStore, contract: Any, *, through_revision: int
) -> frozenset[str] | None:
    try:
        validate_disclosure_policy_in_pages(
            contract,
            store,
            through_revision=through_revision,
            page_size=_RAW_SCAN_PAGE_SIZE,
        )
        assets = compute_disclosure(contract, store)
    except (DisclosurePolicyError, LookupError, TypeError, ValueError):
        return None
    return frozenset(
        asset.id
        for asset in assets
        if asset.disclosure_view == "original"
        and asset.promptable
        and not asset.tombstoned
    )


def _locate_worker_anchor_revision(
    store: AssetReadStore,
    principal: WorkerPrincipal,
    *,
    anchor_id: str,
    through_revision: int,
    disclosed_visible_ids: frozenset[str],
) -> int | None:
    scan_after = 0
    while scan_after < through_revision:
        rows = store.scan_runtime_records(
            after_revision=scan_after,
            through_revision=through_revision,
            limit=_RAW_SCAN_PAGE_SIZE,
        )
        if not rows:
            return None
        records = _PageRecords(store, rows)
        context = RuntimeRecordReferenceContext(records, _PageHeads(records), False)
        for revision, record in rows:
            if record.id == anchor_id:
                if _is_record_visible_to_worker(
                    store,
                    record,
                    context,
                    principal,
                    disclosed_visible_ids=disclosed_visible_ids,
                ):
                    return revision
                return None
        last_revision = rows[-1][0]
        if last_revision <= scan_after or len(rows) < _RAW_SCAN_PAGE_SIZE:
            return None
        scan_after = last_revision
    return None


def _is_record_visible_to_worker(
    store: AssetReadStore,
    record: Any,
    context: RuntimeRecordReferenceContext,
    principal: WorkerPrincipal,
    *,
    disclosed_visible_ids: frozenset[str],
) -> bool:
    record_type = record.record_type
    if record_type not in WORKER_EVENT_ALLOWLIST:
        return False
    contract_ids = _safe_contract_ids(record, context)
    if contract_ids != [principal.contract_id]:
        return False
    payload = record.payload if isinstance(record.payload, Mapping) else {}

    if record_type == "candidate.rejected":
        return _rejected_or_attempt_visible_to_worker(
            store, record, context, principal, allow_rejection_parent=False
        )

    if record_type == "attempt.closed":
        return _rejected_or_attempt_visible_to_worker(
            store, record, context, principal, allow_rejection_parent=True
        )

    if record_type in _CLAIM_BOUND_TYPES:
        return _matches_claim_scope(record_type, payload, principal)

    if record_type == "worker.claim.requested":
        return (
            payload.get("contract_id") == principal.contract_id
            and payload.get("worker_id") == principal.worker_id
            and payload.get("key_id") == principal.key_id
        )

    if record_type == "candidate.committed":
        return _candidate_head_visible_to_worker(
            store,
            record.id,
            payload,
            principal,
            disclosed_visible_ids=disclosed_visible_ids,
        )

    if record_type == "contract.declared":
        declared = payload.get("contract")
        return (
            isinstance(declared, Mapping)
            and declared.get("id") == principal.contract_id
        )

    if record_type == "lifecycle.terminal":
        return payload.get("contract_id") == principal.contract_id

    if record_type in _RECOVERY_TYPES:
        # Recovery scheduling/unavailability facts have no claim-actor/key
        # binding proof in their own payload; fail closed for Workers.
        return False

    if record_type == "asset.committed":
        return _asset_committed_visible(payload, disclosed_visible_ids)

    if record_type in {"asset.attested", "output.qualified"}:
        return _asset_evidence_visible(payload, disclosed_visible_ids)

    return False


def _asset_committed_visible(
    payload: Mapping[str, Any], disclosed_visible_ids: frozenset[str]
) -> bool:
    asset = payload.get("asset")
    if not isinstance(asset, Mapping):
        return False
    asset_id = asset.get("id")
    return isinstance(asset_id, str) and asset_id in disclosed_visible_ids


def _asset_evidence_visible(
    payload: Mapping[str, Any], disclosed_visible_ids: frozenset[str]
) -> bool:
    target_id = payload.get("asset_id")
    if not isinstance(target_id, str) or target_id not in disclosed_visible_ids:
        return False
    for key in ("evidence_asset_ids", "rubric_asset_ids"):
        if key in payload:
            values = payload.get(key)
            if not isinstance(values, (list, tuple)) or any(
                not isinstance(item, str) or item not in disclosed_visible_ids
                for item in values
            ):
                return False
    return True


def _matches_claim_scope(
    record_type: str, payload: Mapping[str, Any], principal: WorkerPrincipal
) -> bool:
    if payload.get("claim_id") != principal.claim_id:
        return False
    if record_type in _CLAIM_LIFECYCLE_TYPES:
        return (
            payload.get("worker_id") == principal.worker_id
            and type(payload.get("epoch")) is int
            and payload.get("epoch") == principal.epoch
        )
    if record_type == "worker.claim.renew.requested":
        return (
            payload.get("worker_id") == principal.worker_id
            and payload.get("key_id") == principal.key_id
            and type(payload.get("claim_epoch")) is int
            and payload.get("claim_epoch") == principal.epoch
        )
    if record_type == "worker.invocation_failed":
        if (
            payload.get("contract_id") != principal.contract_id
            or payload.get("worker_id") != principal.worker_id
        ):
            return False
    elif record_type == "candidate.received":
        if (
            payload.get("domain_id") != principal.domain_id
            or payload.get("contract_id") != principal.contract_id
            or payload.get("actor_id") != principal.actor_id
            or payload.get("key_id") != principal.key_id
        ):
            return False
    if "worker_id" in payload and payload.get("worker_id") != principal.worker_id:
        return False
    for epoch_key in ("epoch", "claim_epoch"):
        if epoch_key in payload:
            value = payload.get(epoch_key)
            if type(value) is not int or value != principal.epoch:
                return False
    return True


def _lookup_record(
    store: AssetReadStore, context: RuntimeRecordReferenceContext, record_id: str
) -> Any | None:
    record = context.records_by_id.get(record_id)
    if record is None:
        record = store.get_runtime_record(record_id)
    return record


def _rejected_or_attempt_visible_to_worker(
    store: AssetReadStore,
    record: Any,
    context: RuntimeRecordReferenceContext,
    principal: WorkerPrincipal,
    *,
    allow_rejection_parent: bool,
) -> bool:
    payload = record.payload if isinstance(record.payload, Mapping) else {}
    candidate_id = payload.get("candidate_id")
    if (
        not isinstance(candidate_id, str)
        or not candidate_id
        or payload.get("contract_id") != principal.contract_id
        or payload.get("claim_id") != principal.claim_id
    ):
        return False
    parents = tuple(getattr(record, "causal_parents", ()))
    if len(parents) != 1 or not isinstance(parents[0], str):
        return False
    parent = _lookup_record(store, context, parents[0])
    if parent is None:
        return False
    try:
        validate_runtime_record(parent)
    except (KeyError, TypeError, ValueError):
        return False
    if allow_rejection_parent and parent.record_type == "candidate.rejected":
        rej_payload = parent.payload if isinstance(parent.payload, Mapping) else {}
        if (
            rej_payload.get("candidate_id") != candidate_id
            or rej_payload.get("contract_id") != principal.contract_id
            or rej_payload.get("claim_id") != principal.claim_id
        ):
            return False
        rej_parents = tuple(getattr(parent, "causal_parents", ()))
        if len(rej_parents) != 1 or not isinstance(rej_parents[0], str):
            return False
        parent = _lookup_record(store, context, rej_parents[0])
        if parent is None:
            return False
        try:
            validate_runtime_record(parent)
        except (KeyError, TypeError, ValueError):
            return False
    if parent.record_type != "candidate.received":
        return False
    rp = parent.payload if isinstance(parent.payload, Mapping) else {}
    if rp.get("candidate_id") != candidate_id:
        return False
    return _matches_claim_scope("candidate.received", rp, principal)


def _candidate_head_visible_to_worker(
    store: AssetReadStore,
    head_record_id: str,
    payload: Mapping[str, Any],
    principal: WorkerPrincipal,
    *,
    disclosed_visible_ids: frozenset[str],
) -> bool:
    candidate_id = payload.get("candidate_id")
    if not isinstance(candidate_id, str) or not candidate_id:
        return False
    try:
        history = tuple(store.read_candidate_publication(candidate_id))
    except (KeyError, TypeError, ValueError):
        return False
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
    if len(receipts) != 1 or len(heads) != 1 or heads[0].id != head_record_id:
        return False
    receipt = receipts[0]
    try:
        validate_runtime_record(receipt)
        decision = committed_candidate_decision(receipt, history)
    except (KeyError, TypeError, ValueError):
        return False
    rp = receipt.payload if isinstance(receipt.payload, Mapping) else {}
    if not _matches_claim_scope("candidate.received", rp, principal):
        return False
    if not _claim_closure_matches_worker(
        store,
        principal,
        candidate_id=candidate_id,
        receipt_id=receipt.id,
        closure_records=decision.runtime_records,
    ):
        return False
    for row in decision.runtime_records:
        row_payload = row.payload if isinstance(row.payload, Mapping) else {}
        if row.record_type == "asset.committed":
            if not _asset_committed_visible(row_payload, disclosed_visible_ids):
                return False
        elif row.record_type in {"asset.attested", "output.qualified"}:
            if not _asset_evidence_visible(row_payload, disclosed_visible_ids):
                return False
        elif row.record_type == "contract.declared":
            declared = row_payload.get("contract")
            if (
                not isinstance(declared, Mapping)
                or declared.get("id") != principal.contract_id
            ):
                return False
    return True


def _safe_contract_ids(
    record: Any, context: RuntimeRecordReferenceContext
) -> list[str]:
    try:
        return list(_record_contract_ids(record, context))
    except (KeyError, TypeError, ValueError):
        return []


def _safe_worker_ids(record: Any, context: RuntimeRecordReferenceContext) -> list[str]:
    try:
        return list(_record_worker_ids(record, context))
    except (KeyError, TypeError, ValueError):
        return []


def _worker_scope_digest(principal: WorkerPrincipal) -> str:
    # Intentionally excludes through_revision and any global position.
    encoded = json.dumps(
        {
            "domain_id": principal.domain_id,
            "worker_id": principal.worker_id,
            "contract_id": principal.contract_id,
            "claim_id": principal.claim_id,
            "epoch": principal.epoch,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _encode_worker_cursor(scope_digest: str, anchor_id: str) -> str:
    raw = json.dumps(
        {
            "v": DISCLOSURE_PROJECTION_VERSION,
            "s": scope_digest,
            "a": anchor_id,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_worker_cursor(token: str) -> dict[str, Any] | None:
    if (
        not isinstance(token, str)
        or not token
        or len(token) > _MAX_CURSOR_LENGTH
        or _BASE64URL_TOKEN.fullmatch(token) is None
    ):
        return None
    padding = "=" * (-len(token) % 4)
    try:
        raw = base64.urlsafe_b64decode((token + padding).encode("ascii"))
        if base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=") != token:
            return None
        decoded = json.loads(raw.decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, ValueError, TypeError):
        return None
    if not isinstance(decoded, Mapping) or set(decoded) != {"v", "s", "a"}:
        return None
    version = decoded["v"]
    scope = decoded["s"]
    anchor = decoded["a"]
    if (
        type(version) is not int
        or version < 1
        or not isinstance(scope, str)
        or not scope
        or not isinstance(anchor, str)
    ):
        return None
    return {"version": version, "scope": scope, "anchor": anchor}
