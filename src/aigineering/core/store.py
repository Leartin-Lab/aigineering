"""Runtime and transactional store capabilities and projection digests."""

from __future__ import annotations

import json
from typing import Protocol, runtime_checkable

from aigineering.core.ids import compute_content_hash
from aigineering.protocol.types import Asset, Contract
from aigineering.protocol.runtime_record import RuntimeRecord
from aigineering.core.store_capabilities import (
    AssetReader as AssetReader,
    CandidateCommitStore,
    ContractReader as ContractReader,
    RuntimeRecordReader as RuntimeRecordReader,
    TraceReader,
    WorkerClaimStore,
)


@runtime_checkable
class StoreProtocol(CandidateCommitStore, Protocol):
    """Protocol that any store (in-memory or persistent) must satisfy."""

    def add_asset(self, asset: Asset) -> None: ...
    def add_contract(self, contract: Contract) -> None: ...
    def add_replacement_claim(self, claim) -> None: ...
    def register_activation_refs(
        self, contract_id: str, asset_names: set[str]
    ) -> None: ...
    def unregister_activation_refs(self, contract_id: str) -> None: ...
    def register_declared_outputs(
        self, contract_id: str, output_names: set[str]
    ) -> None: ...
    def unregister_declared_outputs(self, contract_id: str) -> None: ...
    def rebuild_projection_indexes(self) -> None: ...
    def append_runtime_record(self, record: RuntimeRecord) -> int: ...
    def get_claim_history_contract_ids(self) -> frozenset[str]: ...
    def commit_replacement_claim(self, claim, trace_entry) -> None: ...


@runtime_checkable
class OperationalStoreProtocol(StoreProtocol, WorkerClaimStore, TraceReader, Protocol):
    """Required transactional surface for claim/package/submit execution."""

    def new_entry(self, contract_id: str, event_type: str, **kwargs): ...
    def get_idempotency(
        self, contract_id: str, idempotency_key: str
    ) -> dict | None: ...
    def has_any_idempotency(self, contract_id: str) -> bool: ...


def require_runtime_store(store: object) -> StoreProtocol:
    """Reject adapters that cannot preserve canonical ingress semantics."""
    if not isinstance(store, StoreProtocol):
        raise TypeError(
            f"{type(store).__name__} does not implement the required runtime StorePort"
        )
    return store


def require_operational_store(store: StoreProtocol) -> OperationalStoreProtocol:
    """Fail startup instead of silently downgrading transactional semantics."""
    if not isinstance(store, OperationalStoreProtocol):
        raise TypeError(
            f"{type(store).__name__} does not implement the required "
            "transactional worker StorePort"
        )
    return store


def _projection_index_digest(
    activation_rows: list[tuple[str, str]], output_rows: list[tuple[str, str]]
) -> str:
    payload = json.dumps(
        {
            "activation": sorted(activation_rows),
            "declared_outputs": sorted(output_rows),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return compute_content_hash(payload)
