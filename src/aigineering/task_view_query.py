"""Immutable, single-snapshot inputs for aggregate task-view queries."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field
from functools import cached_property
from types import MappingProxyType

from aigineering.core.claim_assignments import ASSIGNMENT_FACT
from aigineering.plugins.task_priority import PRIORITY_FACT
from aigineering.core.projection_context import EffectProjectionContext
from aigineering.core.projection_store_view import (
    ProjectionStoreView,
    matching_task_facts,
)
from aigineering.core.runtime_projection import RuntimeProjection

_TASK_STATUS_FACT_TYPES = frozenset(
    {
        "attempt.closed",
        "lifecycle.terminal",
        "output.qualified",
        ASSIGNMENT_FACT,
        PRIORITY_FACT,
    }
)


def _freeze_groups(groups):
    return MappingProxyType({key: tuple(values) for key, values in groups.items()})


class TaskViewQueryMismatch(ValueError):
    """A query context was reused with a different Store snapshot."""


@dataclass(frozen=True)
class TaskViewQueryContext:
    """Frozen query inputs and narrow reader from one operational snapshot."""

    _matches_store: Callable[[object], bool] = field(repr=False)
    domain_id: str | None
    revision: int
    runtime_records: tuple
    contracts: tuple
    assets: tuple
    registrations: tuple
    effect_projection: EffectProjectionContext
    _traces: Mapping = field(repr=False, compare=False)
    runtime_projection: RuntimeProjection = field(init=False, repr=False, compare=False)
    _assets_by_name: Mapping = field(init=False, repr=False, compare=False)
    _assets_by_id: Mapping = field(init=False, repr=False, compare=False)
    _contracts_by_id: Mapping = field(init=False, repr=False, compare=False)
    _contracts_by_parent: Mapping = field(init=False, repr=False, compare=False)
    _status_facts_by_contract: Mapping = field(init=False, repr=False, compare=False)
    _commits_by_asset: Mapping = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        assets_by_id = {}
        assets_by_name = defaultdict(list)
        for asset in self.assets:
            assets_by_id[asset.id] = asset
            assets_by_name[asset.name].append(asset)
        contracts_by_id = {}
        contracts_by_parent = defaultdict(list)
        for contract in self.contracts:
            contracts_by_id[contract.id] = contract
            if contract.parent_id is not None:
                contracts_by_parent[contract.parent_id].append(contract)
        status_facts_by_contract = defaultdict(list)
        commits_by_asset = defaultdict(list)
        for _, record in self.runtime_records:
            if record.record_type in _TASK_STATUS_FACT_TYPES:
                status_facts_by_contract[record.payload.get("contract_id")].append(
                    record
                )
            elif record.record_type == "asset.committed":
                commits_by_asset[record.payload["asset"]["id"]].append(record)
        for name, index in (
            ("_assets_by_id", MappingProxyType(assets_by_id)),
            ("_contracts_by_id", MappingProxyType(contracts_by_id)),
            ("_assets_by_name", _freeze_groups(assets_by_name)),
            ("_contracts_by_parent", _freeze_groups(contracts_by_parent)),
            ("_status_facts_by_contract", _freeze_groups(status_facts_by_contract)),
            ("_commits_by_asset", _freeze_groups(commits_by_asset)),
        ):
            object.__setattr__(self, name, index)
        object.__setattr__(
            self,
            "runtime_projection",
            RuntimeProjection(
                self,
                self,
                runtime_records=self.runtime_records,
                available_names=frozenset(self._assets_by_name),
            ),
        )

    @cached_property
    def disclosure_store(self) -> ProjectionStoreView:
        return ProjectionStoreView(self.effect_projection)

    def scan_runtime_records(
        self, *, after_revision=0, through_revision=None, record_type=None
    ):
        return [
            (revision, record)
            for revision, record in self.runtime_records
            if revision > after_revision
            and (through_revision is None or revision <= through_revision)
            and (record_type is None or record.record_type == record_type)
        ]

    def get_all_contracts(self):
        return list(self.contracts)

    def get_contract(self, contract_id):
        return self._contracts_by_id.get(contract_id)

    def get_child_contracts(self, parent_id):
        return list(self._contracts_by_parent.get(parent_id, ()))

    def read_task_facts(self, contract_id, record_types):
        if _TASK_STATUS_FACT_TYPES.issuperset(record_types):
            return tuple(
                record
                for record in self._status_facts_by_contract.get(contract_id, ())
                if record.record_type in record_types
            )
        return matching_task_facts(
            (record for _, record in self.runtime_records), contract_id, record_types
        )

    def read_asset_commit_facts(self, asset_id):
        return self._commits_by_asset.get(asset_id, ())

    def get_all_assets(self):
        return list(self.assets)

    def get_asset(self, asset_id):
        return self._assets_by_id.get(asset_id)

    def get_assets_by_name(self, name):
        return list(self._assets_by_name.get(name, ()))

    def has_asset_named(self, name):
        return name in self._assets_by_name

    def get_worker_registrations(self):
        return list(self.registrations)

    def get_by_contract(self, contract_id):
        return list(self._traces.get(contract_id, ()))

    def require_match(self, store, *, projection_context=None):
        if not self._matches_store(store):
            raise TaskViewQueryMismatch("task-view query belongs to a different Store")
        if store.get_runtime_revision() != self.revision:
            raise TaskViewQueryMismatch("task-view query Store revision has changed")
        if (
            self.domain_id is not None
            and getattr(store, "domain_id", self.domain_id) != self.domain_id
        ):
            raise TaskViewQueryMismatch("task-view query belongs to a different domain")
        if (
            projection_context is not None
            and projection_context is not self.effect_projection
        ):
            raise TaskViewQueryMismatch(
                "task-view projection context does not match its query snapshot"
            )


def load_task_view_query_context(store) -> TaskViewQueryContext:
    """Capture each persisted fact family once from a fixed read snapshot."""
    read_scope = getattr(store, "read_snapshot", None)
    if read_scope is None:
        read_scope = getattr(store, "read_transaction", nullcontext)
    with read_scope():
        return _load_task_view_query_context(store)


def _load_task_view_query_context(store) -> TaskViewQueryContext:
    """Read task-view inputs inside the caller's read snapshot."""
    revision = store.get_runtime_revision()
    runtime_records = tuple(store.scan_runtime_records())
    if any(item_revision > revision for item_revision, _ in runtime_records):
        raise TaskViewQueryMismatch("runtime scan exceeds the captured revision")
    from aigineering.core.domain import GENESIS_RECORD_TYPE
    from aigineering.protocol.candidate import genesis_manifest_from_dict

    genesis = [
        record
        for _record_revision, record in runtime_records
        if record.record_type == GENESIS_RECORD_TYPE
    ]
    if len(genesis) > 1:
        raise TaskViewQueryMismatch("snapshot contains more than one Genesis record")
    domain_id = (
        genesis_manifest_from_dict(genesis[0].payload["manifest"]).id
        if genesis
        else None
    )
    contracts = tuple(store.get_all_contracts())
    assets = tuple(store.get_all_assets())
    registrations = tuple(store.get_worker_registrations())
    traces = tuple(store.get_all())
    claim_ids = frozenset(store.get_claim_history_contract_ids()) | frozenset(
        str(record.payload.get("contract_id", ""))
        for _record_revision, record in runtime_records
        if record.record_type == "claim.granted" and record.payload.get("contract_id")
    )
    if store.get_runtime_revision() != revision:
        raise TaskViewQueryMismatch("source Store changed while capturing its snapshot")
    effect_projection = EffectProjectionContext(
        contracts=contracts,
        assets=assets,
        runtime_records=tuple(record for _, record in runtime_records),
        registrations=registrations,
        claim_history_contract_ids=claim_ids,
    )
    trace_index = defaultdict(list)
    for entry in traces:
        trace_index[entry.contract_id].append(entry)
    return TaskViewQueryContext(
        _matches_store=lambda supplied: supplied is store,
        domain_id=domain_id,
        revision=revision,
        runtime_records=runtime_records,
        contracts=contracts,
        assets=assets,
        registrations=registrations,
        effect_projection=effect_projection,
        _traces=_freeze_groups(trace_index),
    )
