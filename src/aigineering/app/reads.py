"""Exact authoritative application reads."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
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
    disclosed_asset_candidates,
    redact_for_disclosure,
    validate_disclosure_policy_in_pages,
)
from aigineering.core.domain import load_genesis
from aigineering.core.store_capabilities import AssetReader
from aigineering.protocol.candidate import GenesisManifest
from aigineering.protocol.runtime_record import RuntimeRecord
from aigineering.protocol.types import Asset, Contract, ReplacementClaim
from aigineering.protocol.wire import asset_to_dict, contract_to_dict
from aigineering.task_acceptance import ContractNotFound, read_task_acceptance

ASSET_VERSION_SCAN_PAGE_SIZE = 64
MAX_ASSET_VERSION_PAGE_SIZE = 500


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

    def get_contracts_page(
        self, *, after_id: str = "", limit: int
    ) -> list[Contract]: ...

    def get_worker_registration(self, worker_id: str) -> Any | None: ...

    def get_claim(self, contract_id: str) -> Mapping[str, Any] | None: ...

    def get_runtime_revision(self) -> int: ...

    def read_task_facts(
        self, contract_id: str, record_types: tuple[str, ...]
    ) -> tuple[RuntimeRecord, ...]: ...

    def get_runtime_record(self, record_id: str) -> RuntimeRecord | None: ...

    def read_candidate_publication(
        self, candidate_id: str
    ) -> tuple[RuntimeRecord, ...]: ...


class AssetReadStore(ContractReadStore, AssetReader, Protocol):
    """App-owned exact Asset read surface."""

    def get_asset(self, asset_id: str) -> Asset | None: ...

    def get_asset_versions_page(
        self,
        name: str,
        *,
        after: tuple[str, str] | None,
        through_revision: int,
        limit: int,
    ) -> list[Asset]: ...

    def get_asset_version_anchor(
        self,
        name: str,
        anchor: tuple[str, str],
        *,
        through_revision: int,
    ) -> Asset | None: ...

    def get_assets_page(
        self,
        *,
        after: tuple[str, str] | None,
        through_revision: int,
        limit: int,
    ) -> list[Asset]: ...

    def get_asset_browse_anchor(
        self, anchor: tuple[str, str], *, through_revision: int
    ) -> Asset | None: ...

    def get_replacement_claims_page(
        self,
        *,
        after_id: str = "",
        definition_hash: str | None = None,
        source_asset_id: str | None = None,
        limit: int,
        include_after: bool = False,
    ) -> list[ReplacementClaim]: ...

    def get_claims_for_replacement_asset_page(
        self,
        asset_id: str,
        *,
        after_claim_id: str = "",
        limit: int,
    ) -> list[ReplacementClaim]: ...


def read_acceptance(
    store: AssetReadStore,
    contract_id: str,
    principal: OperatorPrincipal | WorkerPrincipal,
) -> AppResult:
    """Read one Contract's canonical acceptance view within one SQLite snapshot."""
    with store.read_snapshot():
        genesis = load_genesis(store)
        if isinstance(principal, OperatorPrincipal):
            if principal.domain_id != genesis.id:
                return _forbidden()
            worker = False
        elif isinstance(principal, WorkerPrincipal):
            if (
                principal.domain_id != genesis.id
                or principal.contract_id != contract_id
                or not _worker_claim_is_current(store, principal, genesis)
            ):
                return _forbidden()
            worker = True
        else:
            return _forbidden()

        contract = store.get_contract(contract_id)
        if contract is None:
            if worker:
                return _forbidden()
            return AppResult(
                Outcome.BUSINESS_FAILURE,
                error_code="contract_not_found",
                reason="Contract not found",
            )

        revision = store.get_runtime_revision()
        if worker:
            try:
                validate_disclosure_policy_in_pages(
                    contract,
                    store,
                    through_revision=revision,
                    page_size=ASSET_VERSION_SCAN_PAGE_SIZE,
                )
            except (DisclosurePolicyError, LookupError, TypeError, ValueError):
                return _forbidden()

        try:
            view = read_task_acceptance(store, contract_id)
            if (
                not isinstance(view, dict)
                or view.get("domain_id") != genesis.id
                or type(view.get("revision")) is not int
                or view["revision"] != revision
            ):
                raise ValueError("acceptance view is inconsistent")
            if worker:
                view = _scope_acceptance_view_to_worker(store, contract, view)
        except ContractNotFound:
            if worker:
                return _forbidden()
            return _acceptance_unavailable()
        except (LookupError, TypeError, ValueError):
            if worker:
                return _forbidden()
            return _acceptance_unavailable()

        view.pop("revision", None)
        return AppResult(
            Outcome.COMMITTED,
            data={"acceptance": view},
            revision=None if worker else revision,
        )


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


def get_asset_versions(
    store: AssetReadStore,
    name: str,
    principal: OperatorPrincipal | WorkerPrincipal,
    *,
    limit: int,
    cursor: str | None = None,
) -> AppResult:
    """Read a bounded exact-name version page from one fixed snapshot."""
    with store.read_snapshot():
        genesis = load_genesis(store)
        if isinstance(principal, OperatorPrincipal):
            if principal.domain_id != genesis.id:
                return _forbidden()
            scope = _asset_version_scope(principal)
            contract = None
        elif isinstance(principal, WorkerPrincipal):
            if principal.domain_id != genesis.id or not _worker_claim_is_current(
                store, principal, genesis
            ):
                return _forbidden()
            contract = store.get_contract(principal.contract_id)
            if contract is None:
                return _forbidden()
            scope = _asset_version_scope(principal)
        else:
            return _forbidden()

        if not isinstance(name, str) or not name.strip():
            return AppResult(
                Outcome.BUSINESS_FAILURE,
                error_code="invalid_argument",
                reason="Asset name must not be empty",
            )
        if type(limit) is not int or not 1 <= limit <= MAX_ASSET_VERSION_PAGE_SIZE:
            return AppResult(
                Outcome.BUSINESS_FAILURE,
                error_code="invalid_limit",
                reason="Asset version page limit is invalid",
            )

        through_revision = store.get_runtime_revision()
        after: tuple[str, str] | None = None
        if cursor is not None:
            decoded = _decode_asset_version_cursor(cursor)
            if (
                decoded is None
                or decoded["name_hash"] != _cursor_digest(name)
                or decoded["scope_hash"]
                != _cursor_digest(
                    json.dumps(scope, sort_keys=True, separators=(",", ":"))
                )
            ):
                return _invalid_asset_version_cursor()
            after = decoded["after"]

        if contract is not None:
            try:
                validate_disclosure_policy_in_pages(
                    contract,
                    store,
                    through_revision=through_revision,
                    page_size=ASSET_VERSION_SCAN_PAGE_SIZE,
                )
            except (DisclosurePolicyError, LookupError, TypeError, ValueError):
                return _forbidden()
            if after is not None:
                anchor = store.get_asset_version_anchor(
                    name,
                    after,
                    through_revision=through_revision,
                )
                if anchor is None or not disclosed_asset_candidates(
                    contract, (anchor,)
                ):
                    return _forbidden()

        if contract is None:
            try:
                versions = store.get_asset_versions_page(
                    name,
                    after=after,
                    through_revision=through_revision,
                    limit=limit,
                )
            except ValueError:
                return _invalid_asset_version_cursor()
            next_cursor = (
                _encode_asset_version_cursor(
                    name,
                    (versions[-1].content_hash, versions[-1].id),
                    scope,
                )
                if versions
                else cursor
            )
            return AppResult(
                Outcome.COMMITTED,
                data={
                    "entries": [
                        asset_to_dict(redact_for_disclosure(asset))
                        for asset in versions
                    ],
                    "observed_revision": through_revision,
                    "next_cursor": next_cursor,
                },
            )

        visible: list[Asset] = []
        raw_after = after
        while len(visible) < limit:
            try:
                raw_page = store.get_asset_versions_page(
                    name,
                    after=raw_after,
                    through_revision=through_revision,
                    limit=ASSET_VERSION_SCAN_PAGE_SIZE,
                )
            except ValueError:
                return _invalid_asset_version_cursor()
            if not raw_page:
                break
            visible.extend(disclosed_asset_candidates(contract, raw_page))
            raw_last = raw_page[-1]
            raw_after = (raw_last.content_hash, raw_last.id)
            if len(visible) >= limit:
                del visible[limit:]
                break
            if len(raw_page) < ASSET_VERSION_SCAN_PAGE_SIZE:
                break
        next_cursor = (
            _encode_asset_version_cursor(
                name,
                (visible[-1].content_hash, visible[-1].id),
                scope,
            )
            if visible
            else cursor
        )
        if not visible and cursor is None:
            return _forbidden()
        return AppResult(
            Outcome.COMMITTED,
            data={
                "entries": [
                    asset_to_dict(redact_for_disclosure(asset)) for asset in visible
                ],
                "next_cursor": next_cursor,
            },
        )


def list_contracts(
    store: ContractReadStore,
    principal: OperatorPrincipal | WorkerPrincipal,
    *,
    limit: int,
    cursor: str | None = None,
) -> AppResult:
    """Browse Contracts without enumerating the Worker-visible contract set."""
    with store.read_snapshot():
        genesis = load_genesis(store)
        if not isinstance(principal, (OperatorPrincipal, WorkerPrincipal)):
            return _forbidden()
        if principal.domain_id != genesis.id:
            return _forbidden()
        worker_contract = None
        if isinstance(principal, WorkerPrincipal):
            if not _worker_claim_is_current(store, principal, genesis):
                return _forbidden()
            worker_contract = store.get_contract(principal.contract_id)
            if worker_contract is None:
                return _forbidden()
        if type(limit) is not int or not 1 <= limit <= MAX_ASSET_VERSION_PAGE_SIZE:
            return _invalid_limit()

        scope = _asset_version_scope(principal)
        query = {}
        anchor_id = ""
        if cursor is not None:
            decoded = _decode_browse_cursor("list_contracts", query, scope, cursor)
            if decoded is None or not isinstance(decoded, str):
                return _invalid_browse_cursor()
            anchor_id = decoded
        if worker_contract is not None:
            if anchor_id and anchor_id != worker_contract.id:
                return _forbidden()
            entries = [] if anchor_id else [worker_contract]
            revision = None
        else:
            if anchor_id and store.get_contract(anchor_id) is None:
                return _invalid_browse_cursor()
            entries = store.get_contracts_page(after_id=anchor_id, limit=limit)
            revision = store.get_runtime_revision()
        next_cursor = (
            _encode_browse_cursor("list_contracts", query, scope, entries[-1].id)
            if entries
            else cursor
        )
        data = {
            "entries": [contract_to_dict(contract) for contract in entries],
            "next_cursor": next_cursor,
        }
        if revision is not None:
            data["observed_revision"] = revision
        return AppResult(Outcome.COMMITTED, data=data)


def list_assets(
    store: AssetReadStore,
    principal: OperatorPrincipal | WorkerPrincipal,
    *,
    limit: int,
    cursor: str | None = None,
) -> AppResult:
    """Browse Assets with bounded disclosure filtering for Workers."""
    with store.read_snapshot():
        genesis = load_genesis(store)
        if isinstance(principal, OperatorPrincipal):
            if principal.domain_id != genesis.id:
                return _forbidden()
            contract = None
        elif isinstance(principal, WorkerPrincipal):
            if principal.domain_id != genesis.id or not _worker_claim_is_current(
                store, principal, genesis
            ):
                return _forbidden()
            contract = store.get_contract(principal.contract_id)
            if contract is None:
                return _forbidden()
        else:
            return _forbidden()
        if type(limit) is not int or not 1 <= limit <= MAX_ASSET_VERSION_PAGE_SIZE:
            return _invalid_limit()

        scope = _asset_version_scope(principal)
        query = {}
        after: tuple[str, str] | None = None
        if cursor is not None:
            decoded = _decode_browse_cursor("list_assets", query, scope, cursor)
            if (
                not isinstance(decoded, list)
                or len(decoded) != 2
                or not all(isinstance(value, str) and value for value in decoded)
            ):
                return _invalid_browse_cursor()
            after = (decoded[0], decoded[1])
        through_revision = store.get_runtime_revision()
        if contract is not None:
            try:
                validate_disclosure_policy_in_pages(
                    contract,
                    store,
                    through_revision=through_revision,
                    page_size=ASSET_VERSION_SCAN_PAGE_SIZE,
                )
            except (DisclosurePolicyError, LookupError, TypeError, ValueError):
                return _forbidden()
            if after is not None:
                anchor = store.get_asset_browse_anchor(
                    after, through_revision=through_revision
                )
                if anchor is None or not disclosed_asset_candidates(
                    contract, (anchor,)
                ):
                    return _forbidden()
        elif after is not None:
            anchor = store.get_asset_browse_anchor(
                after, through_revision=through_revision
            )
            if anchor is None:
                return _invalid_browse_cursor()

        if contract is None:
            entries = store.get_assets_page(
                after=after,
                through_revision=through_revision,
                limit=limit,
            )
            next_cursor = (
                _encode_browse_cursor(
                    "list_assets",
                    query,
                    scope,
                    [entries[-1].content_hash, entries[-1].id],
                )
                if entries
                else cursor
            )
            return AppResult(
                Outcome.COMMITTED,
                data={
                    "entries": [
                        asset_to_dict(redact_for_disclosure(asset)) for asset in entries
                    ],
                    "observed_revision": through_revision,
                    "next_cursor": next_cursor,
                },
            )

        visible: list[Asset] = []
        raw_after = after
        while len(visible) < limit:
            raw_page = store.get_assets_page(
                after=raw_after,
                through_revision=through_revision,
                limit=ASSET_VERSION_SCAN_PAGE_SIZE,
            )
            if not raw_page:
                break
            visible.extend(disclosed_asset_candidates(contract, raw_page))
            raw_after = (raw_page[-1].content_hash, raw_page[-1].id)
            if len(visible) >= limit:
                del visible[limit:]
                break
            if len(raw_page) < ASSET_VERSION_SCAN_PAGE_SIZE:
                break
        next_cursor = (
            _encode_browse_cursor(
                "list_assets",
                query,
                scope,
                [visible[-1].content_hash, visible[-1].id],
            )
            if visible
            else cursor
        )
        return AppResult(
            Outcome.COMMITTED,
            data={
                "entries": [
                    asset_to_dict(redact_for_disclosure(asset)) for asset in visible
                ],
                "next_cursor": next_cursor,
            },
        )


def list_replacement_claims(
    store: AssetReadStore,
    principal: OperatorPrincipal | WorkerPrincipal,
    *,
    limit: int,
    cursor: str | None = None,
    definition_hash: str | None = None,
    source_asset_id: str | None = None,
) -> AppResult:
    """Browse replacement claims without exposing hidden endpoint relationships."""
    with store.read_snapshot():
        genesis = load_genesis(store)
        if isinstance(principal, OperatorPrincipal):
            if principal.domain_id != genesis.id:
                return _forbidden()
            contract = None
        elif isinstance(principal, WorkerPrincipal):
            if principal.domain_id != genesis.id or not _worker_claim_is_current(
                store, principal, genesis
            ):
                return _forbidden()
            contract = store.get_contract(principal.contract_id)
            if contract is None:
                return _forbidden()
        else:
            return _forbidden()
        if type(limit) is not int or not 1 <= limit <= MAX_ASSET_VERSION_PAGE_SIZE:
            return _invalid_limit()
        if any(
            value is not None and not isinstance(value, str)
            for value in (definition_hash, source_asset_id)
        ):
            return AppResult(
                Outcome.BUSINESS_FAILURE,
                error_code="invalid_argument",
                reason="Replacement claim filters must be text",
            )
        definition_hash = definition_hash or None
        source_asset_id = source_asset_id or None
        query = {
            "definition_hash": definition_hash,
            "source_asset_id": source_asset_id,
        }
        scope = _asset_version_scope(principal)
        after_id = ""
        if cursor is not None:
            decoded = _decode_browse_cursor(
                "list_replacement_claims", query, scope, cursor
            )
            if not isinstance(decoded, str):
                return _invalid_browse_cursor()
            after_id = decoded

        through_revision = store.get_runtime_revision()
        if contract is not None:
            try:
                validate_disclosure_policy_in_pages(
                    contract,
                    store,
                    through_revision=through_revision,
                    page_size=ASSET_VERSION_SCAN_PAGE_SIZE,
                )
            except (DisclosurePolicyError, LookupError, TypeError, ValueError):
                return _forbidden()
        if after_id:
            anchors = store.get_replacement_claims_page(
                after_id=after_id,
                definition_hash=definition_hash,
                source_asset_id=source_asset_id,
                limit=1,
                include_after=True,
            )
            if not anchors or anchors[0].id != after_id:
                if contract is None:
                    return _invalid_browse_cursor()
                return _forbidden()
            if contract is not None and not _claim_is_disclosed(
                store, contract, anchors[0]
            ):
                return _forbidden()

        if contract is None:
            claims = store.get_replacement_claims_page(
                after_id=after_id,
                definition_hash=definition_hash,
                source_asset_id=source_asset_id,
                limit=limit,
            )
            next_cursor = (
                _encode_browse_cursor(
                    "list_replacement_claims", query, scope, claims[-1].id
                )
                if claims
                else cursor
            )
            return AppResult(
                Outcome.COMMITTED,
                data={
                    "entries": [_replacement_claim_to_dict(claim) for claim in claims],
                    "observed_revision": through_revision,
                    "next_cursor": next_cursor,
                },
            )

        visible: list[ReplacementClaim] = []
        raw_after = after_id
        while len(visible) < limit:
            claims = store.get_replacement_claims_page(
                after_id=raw_after,
                definition_hash=definition_hash,
                source_asset_id=source_asset_id,
                limit=ASSET_VERSION_SCAN_PAGE_SIZE,
            )
            if not claims:
                break
            visible.extend(
                claim for claim in claims if _claim_is_disclosed(store, contract, claim)
            )
            raw_after = claims[-1].id
            if len(visible) >= limit:
                del visible[limit:]
                break
            if len(claims) < ASSET_VERSION_SCAN_PAGE_SIZE:
                break
        next_cursor = (
            _encode_browse_cursor(
                "list_replacement_claims", query, scope, visible[-1].id
            )
            if visible
            else cursor
        )
        return AppResult(
            Outcome.COMMITTED,
            data={
                "entries": [_replacement_claim_to_dict(claim) for claim in visible],
                "next_cursor": next_cursor,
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


def _scope_acceptance_view_to_worker(
    store: AssetReadStore, contract: Contract, view: dict
) -> dict:
    outputs = view.get("outputs")
    if not isinstance(outputs, list):
        raise ValueError("acceptance outputs are malformed")
    asset_ids: set[str] = set()
    for output in outputs:
        if not isinstance(output, dict):
            raise ValueError("acceptance output slot is malformed")
        for key in ("evidence_asset_ids", "rubric_asset_ids"):
            values = output.get(key)
            if not isinstance(values, list) or not all(
                isinstance(asset_id, str) for asset_id in values
            ):
                raise ValueError("acceptance references are malformed")
            asset_ids.update(values)
        candidates = output.get("candidates")
        if not isinstance(candidates, list):
            raise ValueError("acceptance candidates are malformed")
        for candidate in candidates:
            if not isinstance(candidate, dict) or not isinstance(
                candidate.get("asset_id"), str
            ):
                raise ValueError("acceptance candidate is malformed")
            asset_ids.add(candidate["asset_id"])
        selected_id = output.get("asset_id")
        if selected_id is not None:
            if not isinstance(selected_id, str):
                raise ValueError("selected acceptance Asset ID is malformed")
            asset_ids.add(selected_id)

    visible_ids: set[str] = set()
    for asset_id in asset_ids:
        asset = store.get_asset(asset_id)
        if asset is not None and disclosed_asset_candidates(contract, (asset,)):
            visible_ids.add(asset_id)

    for output in outputs:
        output["evidence_asset_ids"] = [
            asset_id
            for asset_id in output["evidence_asset_ids"]
            if asset_id in visible_ids
        ]
        output["rubric_asset_ids"] = [
            asset_id
            for asset_id in output["rubric_asset_ids"]
            if asset_id in visible_ids
        ]
        selected_id = output.get("asset_id")
        if selected_id is not None and selected_id not in visible_ids:
            output["asset_id"] = None
        candidates = []
        for source_candidate in output["candidates"]:
            if source_candidate["asset_id"] not in visible_ids:
                continue
            candidate = dict(source_candidate)
            asset = store.get_asset(candidate["asset_id"])
            # Acceptance predicates may depend on sealed Asset content. Do not
            # expose a content-derived boolean to a Worker, even for a visible
            # Asset whose body is sealed.
            candidate["shape_matches"] = None
            candidate["matches_requirements"] = None
            candidate["eligible"] = None
            selected_id = output.get("asset_id")
            if (
                asset is not None
                and asset.disclosure_view == "sealed"
                and candidate["asset_id"] != selected_id
                and candidate.get("qualification_id") is None
            ):
                # The canonical view's status can encode a content-shape
                # predicate. Keep an unqualified sealed candidate neutral.
                candidate["status"] = "pending"
            producer_contract_id = candidate.get("producer_contract_id")
            producer_root_contract_id = candidate.get("producer_root_contract_id")
            if producer_contract_id != contract.id:
                candidate["producer_contract_id"] = None
                candidate["producer_root_contract_id"] = None
                candidate["cross_root"] = None
            elif producer_root_contract_id != contract.id:
                candidate["producer_root_contract_id"] = None
                candidate["cross_root"] = None
            if candidate.get("producer_domain_id") != view["domain_id"]:
                candidate["producer_domain_id"] = None
            candidates.append(candidate)
        output["candidates"] = candidates
        selected_id = output.get("asset_id")
        if selected_id is not None and selected_id in visible_ids:
            output["status"] = "satisfied"
        else:
            output["asset_id"] = None
            if not candidates:
                output["status"] = "missing"
            elif any(candidate.get("status") == "pending" for candidate in candidates):
                output["status"] = "pending"
            elif any(candidate.get("status") == "rejected" for candidate in candidates):
                output["status"] = "rejected"
            else:
                output["status"] = "ineligible"
        output["next_action"] = (
            None
            if output["status"] == "satisfied"
            else "review_output"
            if output["status"] == "pending"
            else "publish_output"
        )
    if view.get("root_contract_id") != contract.id:
        view["root_contract_id"] = None
    return view


def _asset_version_scope(principal: OperatorPrincipal | WorkerPrincipal) -> dict:
    if isinstance(principal, OperatorPrincipal):
        return {"kind": "operator", "domain_id": principal.domain_id}
    return {
        "kind": "worker",
        "domain_id": principal.domain_id,
        "worker_id": principal.worker_id,
        "actor_id": principal.actor_id,
        "key_id": principal.key_id,
        "contract_id": principal.contract_id,
        "claim_id": principal.claim_id,
        "epoch": principal.epoch,
    }


def _encode_browse_cursor(
    operation: str, query: dict, scope: dict, anchor: str | list[str]
) -> str:
    value = {
        "version": 1,
        "operation": operation,
        "query_hash": _cursor_digest(
            json.dumps(query, sort_keys=True, separators=(",", ":"))
        ),
        "scope_hash": _cursor_digest(
            json.dumps(scope, sort_keys=True, separators=(",", ":"))
        ),
        "anchor": anchor,
    }
    payload = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_browse_cursor(
    operation: str, query: dict, scope: dict, cursor: str
) -> str | list[str] | None:
    if not isinstance(cursor, str) or not cursor or len(cursor) > 4096:
        return None
    try:
        encoded = cursor.encode("ascii")
        payload = base64.b64decode(
            encoded + b"=" * (-len(encoded) % 4),
            altchars=b"-_",
            validate=True,
        )
        value = json.loads(payload.decode("utf-8"))
    except (
        UnicodeEncodeError,
        UnicodeDecodeError,
        ValueError,
        TypeError,
        binascii.Error,
    ):
        return None
    if (
        not isinstance(value, dict)
        or set(value) != {"version", "operation", "query_hash", "scope_hash", "anchor"}
        or type(value.get("version")) is not int
        or value["version"] != 1
        or value.get("operation") != operation
        or value.get("query_hash")
        != _cursor_digest(json.dumps(query, sort_keys=True, separators=(",", ":")))
        or value.get("scope_hash")
        != _cursor_digest(json.dumps(scope, sort_keys=True, separators=(",", ":")))
    ):
        return None
    anchor = value["anchor"]
    if isinstance(anchor, str) and anchor:
        return anchor
    if (
        isinstance(anchor, list)
        and len(anchor) == 2
        and all(isinstance(item, str) and item for item in anchor)
    ):
        return anchor
    return None


def _claim_is_disclosed(
    store: AssetReadStore, contract: Contract, claim: ReplacementClaim
) -> bool:
    source = store.get_asset(claim.source_asset_id)
    replacement = store.get_asset(claim.replacement_asset_id)
    if source is None or replacement is None:
        return False
    visible_ids = {
        asset.id
        for asset in disclosed_asset_candidates(contract, (source, replacement))
    }
    return source.id in visible_ids and replacement.id in visible_ids


def _replacement_claim_to_dict(claim: ReplacementClaim) -> dict[str, str]:
    # Match the established public claim fields; provenance_seal is intentionally
    # excluded from read responses.
    return {
        "id": claim.id,
        "source_asset_id": claim.source_asset_id,
        "replacement_asset_id": claim.replacement_asset_id,
        "definition_hash": claim.definition_hash,
        "claim_type": claim.claim_type,
        "signed_by": claim.signed_by,
        "lineage_id": claim.lineage_id,
        "derivation_version": claim.derivation_version,
        "range_spec": claim.range_spec,
    }


def _encode_asset_version_cursor(
    name: str,
    after: tuple[str, str],
    scope: dict,
) -> str:
    payload = json.dumps(
        {
            "version": 1,
            "name_hash": _cursor_digest(name),
            "after": list(after),
            "scope_hash": _cursor_digest(
                json.dumps(scope, sort_keys=True, separators=(",", ":"))
            ),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_asset_version_cursor(cursor: str) -> dict | None:
    if not isinstance(cursor, str) or not cursor or len(cursor) > 4096:
        return None
    try:
        encoded = cursor.encode("ascii")
        payload = base64.b64decode(
            encoded + b"=" * (-len(encoded) % 4),
            altchars=b"-_",
            validate=True,
        )
        value = json.loads(payload.decode("utf-8"))
    except (
        UnicodeEncodeError,
        UnicodeDecodeError,
        ValueError,
        TypeError,
        binascii.Error,
    ):
        return None
    if (
        not isinstance(value, dict)
        or set(value) != {"version", "name_hash", "after", "scope_hash"}
        or type(value.get("version")) is not int
        or value["version"] != 1
        or not isinstance(value.get("name_hash"), str)
        or len(value["name_hash"]) != 64
        or not isinstance(value.get("after"), list)
        or len(value["after"]) != 2
        or not all(isinstance(item, str) and item for item in value["after"])
        or not isinstance(value.get("scope_hash"), str)
        or len(value["scope_hash"]) != 64
    ):
        return None
    return {
        "name_hash": value["name_hash"],
        "after": (value["after"][0], value["after"][1]),
        "scope_hash": value["scope_hash"],
    }


def _cursor_digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _invalid_asset_version_cursor() -> AppResult:
    return AppResult(
        Outcome.BUSINESS_FAILURE,
        error_code="invalid_cursor",
        reason="Asset version cursor is invalid for this query",
    )


def _invalid_browse_cursor() -> AppResult:
    return AppResult(
        Outcome.BUSINESS_FAILURE,
        error_code="invalid_cursor",
        reason="Browse cursor is invalid for this query",
    )


def _invalid_limit() -> AppResult:
    return AppResult(
        Outcome.BUSINESS_FAILURE,
        error_code="invalid_limit",
        reason="Browse page limit is invalid",
    )


def _acceptance_unavailable() -> AppResult:
    return AppResult(
        Outcome.BUSINESS_FAILURE,
        error_code="acceptance_unavailable",
        reason="Acceptance evidence is unavailable or inconsistent",
    )


def _forbidden() -> AppResult:
    return AppResult(
        Outcome.AUTH_REJECTED,
        error_code="forbidden",
        reason="Resource is not available to this principal",
    )
