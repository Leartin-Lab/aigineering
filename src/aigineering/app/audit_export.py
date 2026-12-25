"""Read-only workspace audit, diagnostics, and redacted export operations."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from aigineering.app.principals import OperatorPrincipal, WorkerPrincipal
from aigineering.app.reads import _forbidden
from aigineering.app.results import AppResult, Outcome
from aigineering.core.disclosure import (
    DisclosurePolicyError,
    REDACTED_CONTENT,
    compute_disclosure,
    redact_for_disclosure,
)
from aigineering.core.domain import load_genesis
from aigineering.core.integrity import check_store_integrity
from aigineering.protocol.types import Asset, ReplacementClaim
from aigineering.protocol.wire import asset_to_dict, contract_to_dict
from aigineering.task_diagnostics import (
    TaskDiagnosticError,
    task_diagnostics as _task_diagnostics,
)

_EXPORT_CLAIM_PAGE_SIZE = 200


def audit_workspace(
    store: Any,
    principal: OperatorPrincipal | WorkerPrincipal,
) -> AppResult:
    """Run a strictly read-only integrity audit without migrating or repairing."""
    with store.read_snapshot():
        genesis = load_genesis(store)
        if not isinstance(principal, OperatorPrincipal) or (
            principal.domain_id != genesis.id
        ):
            return _forbidden()
        revision_before = store.get_runtime_revision()
    db_path = _sqlite_file_path(store)
    wal_path = _wal_sidecar_path(db_path) if db_path is not None else None
    sha_before = _file_sha256(db_path) if db_path is not None else None
    wal_before = (
        _file_sha256(wal_path) if wal_path is not None and wal_path.is_file() else None
    )
    report = check_store_integrity(store)
    sha_after = _file_sha256(db_path) if db_path is not None else None
    wal_after = (
        _file_sha256(wal_path) if wal_path is not None and wal_path.is_file() else None
    )
    revision_after = store.get_runtime_revision()
    db_unchanged: bool | None = (
        (
            sha_before == sha_after
            and wal_before == wal_after
            and revision_before == revision_after
        )
        if sha_before is not None and sha_after is not None
        else None
    )
    return AppResult(
        Outcome.COMMITTED,
        data={
            "report": report,
            "db_unchanged": db_unchanged,
            "db_sha256_before": sha_before,
            "db_sha256_after": sha_after,
            "wal_sha256_before": wal_before,
            "wal_sha256_after": wal_after,
            "db_unchanged_scope": "main_db_and_wal_sidecar",
            "revision_unchanged": revision_before == revision_after,
        },
        revision=revision_after,
    )


def read_diagnostics(
    store: Any,
    contract_id: str,
    claim_id: str,
    principal: OperatorPrincipal | WorkerPrincipal,
    *,
    limit: int = 20,
    cursor: str | None = None,
) -> AppResult:
    """Read claim-attempt diagnostics for Operators within one SQLite snapshot."""
    with store.read_snapshot():
        genesis = load_genesis(store)
        if not isinstance(principal, OperatorPrincipal) or (
            principal.domain_id != genesis.id
        ):
            return _forbidden()
        if not isinstance(contract_id, str) or not contract_id.strip():
            return AppResult(
                Outcome.BUSINESS_FAILURE,
                error_code="invalid_request",
                reason="contract_id must be a non-empty string",
            )
        if cursor is not None and not isinstance(cursor, str):
            return AppResult(
                Outcome.BUSINESS_FAILURE,
                error_code="invalid_cursor",
                reason="cursor must be a string",
            )
        revision = store.get_runtime_revision()
        try:
            raw = _task_diagnostics(
                store,
                contract_id,
                claim_id,
                limit=limit,
                cursor=cursor,
            )
        except TaskDiagnosticError as exc:
            return AppResult(
                Outcome.BUSINESS_FAILURE,
                error_code=exc.code,
                reason="Task diagnostics are unavailable",
            )
        except (LookupError, TypeError, ValueError):
            return AppResult(
                Outcome.BUSINESS_FAILURE,
                error_code="diagnostics_unavailable",
                reason="Task diagnostics are unavailable",
            )
        data = dict(raw.get("data", {}))
        data.pop("revision", None)
        reported_revision = (
            raw["revision"] if type(raw.get("revision")) is int else revision
        )
        return AppResult(
            Outcome.COMMITTED,
            data={"diagnostics": data},
            revision=reported_revision,
        )


def export_workspace(
    store: Any,
    principal: OperatorPrincipal | WorkerPrincipal,
) -> AppResult:
    """Export one redacted, same-snapshot workspace bundle for Operators only."""
    with store.read_snapshot():
        genesis = load_genesis(store)
        if not isinstance(principal, OperatorPrincipal) or (
            principal.domain_id != genesis.id
        ):
            return _forbidden()
        revision = store.get_runtime_revision()
        contracts = sorted(store.get_all_contracts(), key=lambda c: c.id)
        assets = sorted(store.get_all_assets(), key=lambda a: a.id)
        claims = _all_replacement_claims_in_snapshot(store)
        registrations = sorted(
            store.get_worker_registrations(), key=lambda r: r.worker_id
        )
        bundle = {
            "format_version": 1,
            "domain_id": genesis.id,
            "contracts": [contract_to_dict(contract) for contract in contracts],
            "assets": [_redacted_asset_dict(asset) for asset in assets],
            "replacement_claims": [_claim_dict(claim) for claim in claims],
            "worker_registrations": [
                {
                    "worker_id": reg.worker_id,
                    "actor_id": reg.actor_id,
                    "key_id": reg.key_id,
                    "enabled": bool(reg.enabled),
                    "capabilities": list(reg.capabilities),
                    "pools": list(reg.pools),
                    "version": reg.version,
                    "capacity": reg.capacity,
                }
                for reg in registrations
            ],
        }
        digest = _canonical_digest(bundle)
        return AppResult(
            Outcome.COMMITTED,
            data={"export": bundle, "digest": digest},
            revision=revision,
        )


def export_task(
    store: Any,
    contract_id: str,
    principal: OperatorPrincipal | WorkerPrincipal,
) -> AppResult:
    """Export one redacted, same-snapshot task bundle for Operators only."""
    with store.read_snapshot():
        genesis = load_genesis(store)
        if not isinstance(principal, OperatorPrincipal) or (
            principal.domain_id != genesis.id
        ):
            return _forbidden()
        if not isinstance(contract_id, str) or not contract_id.strip():
            return AppResult(
                Outcome.BUSINESS_FAILURE,
                error_code="invalid_request",
                reason="contract_id must be a non-empty string",
            )
        contract = store.get_contract(contract_id)
        if contract is None:
            return AppResult(
                Outcome.BUSINESS_FAILURE,
                error_code="contract_not_found",
                reason="Contract not found",
            )
        revision = store.get_runtime_revision()
        try:
            assets = sorted(compute_disclosure(contract, store), key=lambda a: a.id)
        except (DisclosurePolicyError, LookupError, TypeError, ValueError):
            return AppResult(
                Outcome.BUSINESS_FAILURE,
                error_code="disclosure_policy_rejected",
                reason="Contract disclosure policy rejected export",
            )
        asset_ids = {asset.id for asset in assets}
        claims = [
            claim
            for claim in _all_replacement_claims_in_snapshot(store)
            if claim.source_asset_id in asset_ids
            and claim.replacement_asset_id in asset_ids
        ]
        bundle = {
            "format_version": 1,
            "domain_id": genesis.id,
            "contract": contract_to_dict(contract),
            "assets": [_redacted_asset_dict(asset) for asset in assets],
            "replacement_claims": [_claim_dict(claim) for claim in claims],
        }
        digest = _canonical_digest(bundle)
        return AppResult(
            Outcome.COMMITTED,
            data={"export": bundle, "digest": digest},
            revision=revision,
        )


def _all_replacement_claims_in_snapshot(
    store: Any,
) -> list[ReplacementClaim]:
    collected: list[ReplacementClaim] = []
    after_id = ""
    while True:
        page = store.get_replacement_claims_page(
            after_id=after_id,
            limit=_EXPORT_CLAIM_PAGE_SIZE,
        )
        if not page:
            break
        collected.extend(page)
        last_id = page[-1].id
        if len(page) < _EXPORT_CLAIM_PAGE_SIZE or last_id == after_id:
            break
        after_id = last_id
    return collected


def _redacted_asset_dict(asset: Asset) -> dict[str, Any]:
    redacted = redact_for_disclosure(asset)
    payload = asset_to_dict(redacted)
    if asset.disclosure_view != "original" or asset.tombstoned or not asset.promptable:
        payload["content"] = REDACTED_CONTENT
    return payload


def _claim_dict(claim: ReplacementClaim) -> dict[str, Any]:
    return {
        "id": claim.id,
        "source_asset_id": claim.source_asset_id,
        "replacement_asset_id": claim.replacement_asset_id,
        "definition_hash": claim.definition_hash,
        "claim_type": claim.claim_type,
        "lineage_id": claim.lineage_id,
        "derivation_version": claim.derivation_version,
        "range_spec": claim.range_spec,
        "signed_by": claim.signed_by,
    }


def _canonical_digest(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _sqlite_file_path(store: Any) -> Path | None:
    raw = (
        getattr(store, "_readonly_source_path", None)
        or getattr(store, "db_path", None)
        or getattr(store, "_db_path", None)
    )
    if not raw or str(raw) == ":memory:":
        return None
    path = Path(str(raw))
    return path if path.is_file() else None


def _wal_sidecar_path(db_path: Path) -> Path:
    return db_path.with_name(f"{db_path.name}-wal")


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()
