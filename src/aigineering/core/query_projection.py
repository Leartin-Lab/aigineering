"""Read-only projections derived from an authoritative Store."""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, Protocol

from aigineering.core.ids import canonical_json, compute_content_hash
from aigineering.core.asset_graph_facts import asset_from_graph_values
from aigineering.core.store_capabilities import (
    AssetReader,
    ContractReader,
    RuntimeRecordReader,
)
from aigineering.protocol.types import Asset, Contract
from aigineering.protocol.wire import (
    asset_to_dict,
    contract_from_dict,
    contract_to_dict,
)

QUERY_PROJECTION_SCHEMA = "v3"


class QueryProjection(Protocol):
    """Read surface that cannot mutate authoritative runtime facts."""

    def get_asset(self, asset_id: str) -> Asset | None: ...
    def get_assets_by_name(self, name: str) -> list[Asset]: ...
    def get_assets_by_definition(self, definition_hash: str) -> list[Asset]: ...
    def get_all_assets(self) -> list[Asset]: ...
    def get_contract(self, contract_id: str) -> Contract | None: ...
    def get_all_contracts(self) -> list[Contract]: ...
    def get_content_objects(self) -> list[dict]: ...
    def get_asset_definitions(self) -> list[dict]: ...
    def get_definition_content_assertions(
        self, *, definition_id: str = "", content_id: str = ""
    ) -> list[dict]: ...
    def memoize_json(
        self, view_name: str, identity: str, build: Callable[[], dict[str, Any]]
    ) -> dict[str, Any]: ...


class QuerySnapshotReader(AssetReader, ContractReader, RuntimeRecordReader, Protocol):
    """Authoritative read capabilities needed to build query projections."""


class SnapshotQueryReader(QuerySnapshotReader, Protocol):
    """A read surface that can provide a consistent, independently closable copy."""

    def snapshot(self) -> ClosableQuerySnapshotReader: ...


class ClosableQuerySnapshotReader(QuerySnapshotReader, Protocol):
    """A consistent read copy owned by one query snapshot build."""

    def close(self) -> None: ...


def _graph_rows(contents, definitions, assertions):
    by_content = {item["id"]: item for item in contents}
    by_definition = {item["id"]: item for item in definitions}
    for edge in assertions:
        if edge.get("schema_version") == 1:
            content = by_content.get(edge["content_id"])
            definition = by_definition.get(edge["definition_id"])
            if content is not None and definition is not None:
                yield content, definition, edge


def _graph_overlay(rows):
    for content, definition, edge in rows:
        if all(item.get("schema_version") == 1 for item in (content, definition, edge)):
            asset = asset_from_graph_values(content, definition, edge)
            yield asset.id, asset


def _merge_assets(direct, overlay):
    values = {asset.id: asset for asset in direct}
    values.update(overlay)
    return [values[key] for key in sorted(values)]


def _all_assets(store, graph):
    return _merge_assets(store.get_all_assets(), _graph_overlay(_graph_rows(*graph)))


def _read_graph(store):
    return (
        store.get_content_objects(),
        store.get_asset_definitions(),
        store.get_definition_content_assertions(),
    )


class StoreQueryProjection:
    """Authoritative fallback using the Store's existing read surface."""

    def __init__(
        self,
        store: QuerySnapshotReader,
        *,
        redis_configured: bool = False,
        reason: str = "",
    ) -> None:
        self._store = store
        self._redis_configured = redis_configured
        self._reason = reason

    def get_asset(self, asset_id: str) -> Asset | None:
        return next(iter(self._assets("id", asset_id)), None)

    def get_assets_by_name(self, name: str) -> list[Asset]:
        return self._assets("name", name)

    def get_assets_by_definition(self, definition_hash: str) -> list[Asset]:
        return self._assets("definition_hash", definition_hash)

    def get_all_assets(self) -> list[Asset]:
        return self._assets()

    def _assets(self, field: str = "", value: str = "") -> list[Asset]:
        select = getattr(self._store, "asset_query_inputs", None)
        with select(field, value) if callable(select) else nullcontext() as inputs:
            if inputs is not None:
                direct, rows = inputs
                overlay = dict(_graph_overlay(rows))
                if all(
                    a.id in overlay
                    or not a.definition_hash.startswith("definition:v1:")
                    for a in direct
                ):
                    assets = _merge_assets(direct, overlay)
                else:
                    inputs = None
            if inputs is None:
                assets = _all_assets(self._store, _read_graph(self._store))
            return (
                [a for a in assets if getattr(a, field) == value] if field else assets
            )

    def get_contract(self, contract_id: str) -> Contract | None:
        return self._store.get_contract(contract_id)

    def get_all_contracts(self) -> list[Contract]:
        return self._store.get_all_contracts()

    def get_content_objects(self) -> list[dict]:
        return self._store.get_content_objects()

    def get_asset_definitions(self) -> list[dict]:
        return self._store.get_asset_definitions()

    def get_definition_content_assertions(
        self, *, definition_id: str = "", content_id: str = ""
    ) -> list[dict]:
        return self._store.get_definition_content_assertions(
            definition_id=definition_id, content_id=content_id
        )

    def memoize_json(
        self, view_name: str, identity: str, build: Callable[[], dict[str, Any]]
    ) -> dict[str, Any]:
        del view_name, identity
        return build()

    def status(self) -> dict[str, object]:
        revision = (
            int(self._store.get_runtime_revision())
            if hasattr(self._store, "get_runtime_revision")
            else 0
        )
        return {
            "authoritative_revision": revision,
            "available": True,
            "backend": "sqlite",
            "configured": self._redis_configured,
            "current": True,
            "reason": self._reason,
        }


@dataclass(frozen=True)
class QuerySnapshot:
    """Canonical immutable payload used to build any disposable query cache."""

    domain_id: str
    revision: int
    assets: tuple[tuple[str, str], ...]
    contracts: tuple[tuple[str, str], ...]
    asset_names: tuple[tuple[str, tuple[str, ...]], ...]
    asset_definitions: tuple[tuple[str, tuple[str, ...]], ...]
    contents: tuple[tuple[str, str], ...]
    signed_definitions: tuple[tuple[str, str], ...]
    assertions: tuple[tuple[str, str], ...]
    digest: str


def _wire_json(value: dict[str, object]) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def build_query_snapshot(
    store: SnapshotQueryReader, *, domain_id: str
) -> QuerySnapshot:
    """Build one deterministic snapshot from a single owned Store copy."""
    snapshot_factory = getattr(store, "snapshot", None)
    if not callable(snapshot_factory):
        raise TypeError("query snapshot source must provide a consistent snapshot")
    snapshot_store = snapshot_factory()
    if snapshot_store is store:
        raise TypeError("query snapshot source must return an independent snapshot")
    close_snapshot = getattr(snapshot_store, "close", None)
    if not callable(close_snapshot):
        raise TypeError("query snapshot must be independently closable")
    try:
        return _build_query_snapshot_from_store(snapshot_store, domain_id=domain_id)
    finally:
        close_snapshot()


def _build_query_snapshot_from_store(
    store: QuerySnapshotReader, *, domain_id: str
) -> QuerySnapshot:
    contents, definitions, assertions = _read_graph(store)
    assets = _all_assets(store, (contents, definitions, assertions))
    contracts = sorted(store.get_all_contracts(), key=lambda contract: contract.id)

    def wire_rows(values):
        return tuple((str(item["id"]), _wire_json(item)) for item in values)

    def asset_index(field):
        index: dict[str, list[str]] = {}
        for asset in assets:
            index.setdefault(getattr(asset, field), []).append(asset.id)
        return tuple((key, tuple(ids)) for key, ids in sorted(index.items()))

    payload = {
        "asset_definitions": asset_index("definition_hash"),
        "asset_names": asset_index("name"),
        "assets": wire_rows(map(asset_to_dict, assets)),
        "contracts": wire_rows(map(contract_to_dict, contracts)),
        "contents": wire_rows(contents),
        "signed_definitions": wire_rows(definitions),
        "assertions": wire_rows(assertions),
        "domain_id": domain_id,
        "revision": int(store.get_runtime_revision()),
    }
    digest = compute_content_hash(
        canonical_json(dict(payload, schema=QUERY_PROJECTION_SCHEMA))
    )
    return QuerySnapshot(**payload, digest=digest)


def asset_from_query_json(payload: str) -> Asset:
    return Asset(**json.loads(payload))


def contract_from_query_json(payload: str) -> Contract:
    return contract_from_dict(json.loads(payload))
