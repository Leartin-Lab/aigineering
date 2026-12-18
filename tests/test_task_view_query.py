"""Snapshot binding and immutable input guarantees for aggregate task views."""

from __future__ import annotations

import pytest

from aigineering.core.projection_context import EffectProjectionContext
from aigineering.protocol.runtime_record import create_runtime_record
from aigineering.task_view_query import (
    TaskViewQueryMismatch,
    load_task_view_query_context,
)
from test_cli_task_board import _signed_fixture


def test_query_context_preserves_real_revision_order_and_is_read_only(
    tmp_path, monkeypatch
):
    _root, _child, _services, open_store = _signed_fixture(tmp_path, monkeypatch)
    store = open_store()
    try:
        contract = store.get_all_contracts()[0]
        store.new_entry(contract.id, "query-order-first")
        store.new_entry(contract.id, "query-order-second")
        source_records = tuple(store.scan_runtime_records())
        context = load_task_view_query_context(store)
        assert context.revision == store.get_runtime_revision()
        assert context.runtime_records == source_records
        assert context.effect_projection.runtime_records == tuple(
            record for _, record in source_records
        )
        assert tuple(
            entry
            for contract in context.contracts
            for entry in context.get_by_contract(contract.id)
        ) == tuple(
            entry
            for contract in context.contracts
            for entry in store.get_by_contract(contract.id)
        )
        assert context.domain_id is not None
        assert not hasattr(context, "append_runtime_record")
        assert not hasattr(context, "commit_ingress_batch")
        assert not hasattr(context, "source_store")
        assert not hasattr(context, "read_store")
        assert context == context
        assert "TaskViewQueryContext" in repr(context)
        with pytest.raises(AttributeError):
            context.runtime_records = ()
        original = context.get_all_contracts()
        original.clear()
        assert context.get_all_contracts() == list(context.contracts)
        assert context.get_contract(contract.id) == contract
    finally:
        store.close()


def test_query_context_rejects_other_store_changed_revision_and_mixed_projection(
    tmp_path, monkeypatch
):
    _root, _child, _services, open_store = _signed_fixture(tmp_path, monkeypatch)
    store = open_store()
    other = open_store()
    try:
        context = load_task_view_query_context(store)
        with pytest.raises(TaskViewQueryMismatch, match="different Store"):
            context.require_match(other)
        with pytest.raises(TaskViewQueryMismatch, match="projection context"):
            context.require_match(store, projection_context=EffectProjectionContext())
        store.append_runtime_record(create_runtime_record("query.test.marker", {}))
        with pytest.raises(TaskViewQueryMismatch, match="revision has changed"):
            context.require_match(store)
    finally:
        other.close()
        store.close()


def test_query_context_rejects_change_during_claim_history_read(tmp_path, monkeypatch):
    _root, _child, _services, open_store = _signed_fixture(tmp_path, monkeypatch)
    store = open_store()
    original = store.get_claim_history_contract_ids

    def append_during_claim_history_read():
        claim_ids = original()
        store.append_runtime_record(
            create_runtime_record("query.test.concurrent_marker", {})
        )
        return claim_ids

    store.get_claim_history_contract_ids = append_during_claim_history_read
    try:
        with pytest.raises(TaskViewQueryMismatch, match="changed while capturing"):
            load_task_view_query_context(store)
    finally:
        store.close()


def test_snapshot_skips_absent_history_and_keeps_indexed_asset_facts(
    tmp_path, monkeypatch
):
    from aigineering import task_views

    _root, _child, _services, open_store = _signed_fixture(tmp_path, monkeypatch)
    with open_store() as store:
        context = load_task_view_query_context(store)
        contract = context.contracts[0]
        expected = task_views.project_task_status(contract, store)
        for asset in context.assets:
            assert context.read_asset_commit_facts(
                asset.id
            ) == store.read_asset_commit_facts(asset.id)

        def unexpected(*args, **kwargs):
            pytest.fail("no history to validate")

        monkeypatch.setattr(task_views, "assignment_head", unexpected)
        monkeypatch.setattr(task_views, "task_priority_histories", unexpected)
        assert (
            task_views.project_task_status(contract, store, query_context=context)
            == expected
        )


def test_snapshot_and_projection_preserve_distinct_read_order_and_fact_edges():
    from aigineering.protocol.types import Asset, Contract
    from aigineering.task_view_query import TaskViewQueryContext

    assets = (
        Asset("a", "name", "first"),
        Asset("b", "other", "second"),
        Asset("a", "name", "last"),
    )
    contracts = (Contract("r"), Contract("a", "r"), Contract("b", "r"))
    rows = (
        (4, create_runtime_record("contract.declared", {"contract": {"id": "a"}})),
        (
            7,
            create_runtime_record(
                "allowance.returned",
                {"from_contract_id": "a", "source_contract_id": "r"},
            ),
        ),
        (8, create_runtime_record("allowance.reserved", {"source_contract_id": "a"})),
        (12, create_runtime_record("attempt.closed", {"contract_id": "a"})),
        (18, create_runtime_record("attempt.closed", {"contract_id": "b"})),
    )
    facts = tuple(record for _, record in rows)
    query = TaskViewQueryContext(
        _matches_store=lambda _: False,
        domain_id=None,
        revision=18,
        runtime_records=rows,
        contracts=contracts,
        assets=assets,
        registrations=(),
        _traces={},
        effect_projection=EffectProjectionContext(
            assets=assets, contracts=contracts, runtime_records=facts
        ),
    )
    view = query.disclosure_store
    assert query.get_asset("a") == assets[-1]
    assert view.get_asset("a") == assets[0]
    assert view.get_assets_by_ids(("b", "a", "b")) == list(assets)
    assert query.get_child_contracts("r") == list(contracts[1:])
    assert query.get_child_contracts(None) == []
    assert query.scan_runtime_records(after_revision=4, through_revision=8) == list(
        rows[1:3]
    )
    assert view.scan_runtime_records() == list(enumerate(facts, start=1))
    kinds = tuple(record.record_type for record in facts)
    for reader in (query, view):
        reader.get_assets_by_name("name").clear()
        assert reader.get_assets_by_name("name") == [assets[0], assets[-1]]
        assert reader.read_task_facts("a", kinds) == facts[:-1]
        assert reader.read_task_facts("r", kinds) == (facts[1],)
        assert reader.read_task_facts("a", ("attempt.closed",)) == (facts[3],)
