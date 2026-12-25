"""Exact authoritative application reads."""

from __future__ import annotations

import time
from collections.abc import Mapping
from datetime import datetime
from typing import Any, ContextManager, Protocol

from aigineering.app.principals import OperatorPrincipal, WorkerPrincipal
from aigineering.app.results import AppResult, Outcome
from aigineering.core.actor_facts import load_effective_actor_keys
from aigineering.core.disclosure import (
    DisclosurePolicyError,
    compute_disclosure,
    redact_for_disclosure,
)
from aigineering.core.domain import load_genesis
from aigineering.core.store_capabilities import AssetReader
from aigineering.protocol.candidate import GenesisManifest
from aigineering.protocol.runtime_record import RuntimeRecord
from aigineering.protocol.types import Asset, Contract
from aigineering.protocol.wire import asset_to_dict, contract_to_dict


class ContractReadStore(Protocol):
    """App-owned read contract; Store implementations remain private to adapters."""

    def read_snapshot(self) -> ContextManager[None]: ...

    def scan_runtime_records(
        self,
        *,
        after_revision: int = 0,
        through_revision: int | None = None,
        record_type: str | None = None,
        limit: int | None = None,
    ) -> list[tuple[int, RuntimeRecord]]: ...

    def get_contract(self, contract_id: str) -> Contract | None: ...

    def get_worker_registration(self, worker_id: str) -> Any | None: ...

    def get_claim(self, contract_id: str) -> Mapping[str, Any] | None: ...

    def get_runtime_revision(self) -> int: ...


class AssetReadStore(ContractReadStore, AssetReader, Protocol):
    """App-owned exact Asset read surface."""

    def get_asset(self, asset_id: str) -> Asset | None: ...


def get_contract(
    store: ContractReadStore,
    contract_id: str,
    principal: OperatorPrincipal | WorkerPrincipal,
) -> AppResult:
    """Read one Contract in a fixed snapshot after adapter-authenticated identity.

    ``principal`` must come from an authenticated adapter. A remote endpoint must
    never construct it directly from request fields.
    """
    with store.read_snapshot():
        genesis = load_genesis(store)
        if isinstance(principal, OperatorPrincipal):
            if principal.domain_id != genesis.id:
                return _forbidden()
            contract = store.get_contract(contract_id)
            if contract is None:
                return AppResult(
                    Outcome.BUSINESS_FAILURE,
                    error_code="contract_not_found",
                    reason="Contract not found",
                )
            revision = store.get_runtime_revision()
            return AppResult(
                Outcome.COMMITTED,
                data={"contract": contract_to_dict(contract)},
                revision=revision,
            )

        if not isinstance(principal, WorkerPrincipal):
            return _forbidden()
        if (
            principal.domain_id != genesis.id
            or principal.contract_id != contract_id
            or not _worker_claim_is_current(store, principal, genesis)
        ):
            return _forbidden()
        contract = store.get_contract(contract_id)
        if contract is None:
            return _forbidden()
        return AppResult(
            Outcome.COMMITTED,
            data={"contract": contract_to_dict(contract)},
        )


def get_asset(
    store: AssetReadStore,
    asset_id: str,
    principal: OperatorPrincipal | WorkerPrincipal,
) -> AppResult:
    """Read one exact Asset while enforcing claim disclosure and sealed redaction."""
    with store.read_snapshot():
        genesis = load_genesis(store)
        if isinstance(principal, OperatorPrincipal):
            if principal.domain_id != genesis.id:
                return _forbidden()
            asset = store.get_asset(asset_id)
            if asset is None:
                return AppResult(
                    Outcome.BUSINESS_FAILURE,
                    error_code="asset_not_found",
                    reason="Asset not found",
                )
            return AppResult(
                Outcome.COMMITTED,
                data={"asset": asset_to_dict(redact_for_disclosure(asset))},
                revision=store.get_runtime_revision(),
            )

        if not isinstance(principal, WorkerPrincipal):
            return _forbidden()
        if principal.domain_id != genesis.id or not _worker_claim_is_current(
            store, principal, genesis
        ):
            return _forbidden()
        contract = store.get_contract(principal.contract_id)
        if contract is None:
            return _forbidden()
        try:
            disclosed = {
                asset.id: asset for asset in compute_disclosure(contract, store)
            }
        except (DisclosurePolicyError, LookupError, TypeError, ValueError):
            return _forbidden()
        asset = disclosed.get(asset_id)
        if asset is None:
            return _forbidden()
        return AppResult(
            Outcome.COMMITTED,
            data={"asset": asset_to_dict(redact_for_disclosure(asset))},
        )


def get_asset_by_name(
    store: AssetReadStore,
    name: str,
    principal: OperatorPrincipal | WorkerPrincipal,
) -> AppResult:
    """Read all exact-name Assets visible to an authenticated principal.

    The list and its order follow the Store's existing ``get_assets_by_name``
    semantics for Operators and ``compute_disclosure`` order for Workers.
    """
    with store.read_snapshot():
        genesis = load_genesis(store)
        if isinstance(principal, OperatorPrincipal):
            if principal.domain_id != genesis.id:
                return _forbidden()
            assets = store.get_assets_by_name(name)
            if not assets:
                return AppResult(
                    Outcome.BUSINESS_FAILURE,
                    error_code="asset_not_found",
                    reason="Asset not found",
                )
            return AppResult(
                Outcome.COMMITTED,
                data={
                    "assets": [
                        asset_to_dict(redact_for_disclosure(asset)) for asset in assets
                    ]
                },
                revision=store.get_runtime_revision(),
            )

        if not isinstance(principal, WorkerPrincipal):
            return _forbidden()
        if principal.domain_id != genesis.id or not _worker_claim_is_current(
            store, principal, genesis
        ):
            return _forbidden()
        contract = store.get_contract(principal.contract_id)
        if contract is None:
            return _forbidden()
        try:
            assets = [
                asset
                for asset in compute_disclosure(contract, store)
                if asset.name == name
            ]
        except (DisclosurePolicyError, LookupError, TypeError, ValueError):
            return _forbidden()
        if not assets:
            return _forbidden()
        return AppResult(
            Outcome.COMMITTED,
            data={
                "assets": [
                    asset_to_dict(redact_for_disclosure(asset)) for asset in assets
                ]
            },
        )


def _worker_claim_is_current(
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
    if current_key is None or current_key.revoked:
        return False
    claim = store.get_claim(principal.contract_id)
    if (
        claim is None
        or claim["status"] != "active"
        or claim["worker_id"] != principal.worker_id
        or claim["claim_id"] != principal.claim_id
        or claim["epoch"] != principal.epoch
    ):
        return False
    try:
        lease_until = claim["lease_until"]
        if not isinstance(lease_until, str):
            return False
        deadline = datetime.fromisoformat(lease_until)
        if deadline.tzinfo is None or deadline.utcoffset() is None:
            return False
        expires_at = deadline.timestamp()
        return expires_at > time.time()
    except (TypeError, ValueError, OverflowError):
        return False


def _forbidden() -> AppResult:
    return AppResult(
        Outcome.AUTH_REJECTED,
        error_code="forbidden",
        reason="Resource is not available to this principal",
    )
