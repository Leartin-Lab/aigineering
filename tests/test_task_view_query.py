"""Snapshot binding and immutable input guarantees for aggregate task views."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from conftest import candidate_runtime

from aigineering.core.projection_context import EffectProjectionContext
from aigineering.core.sqlite_store import SQLiteStore
from aigineering.protocol.runtime_record import create_runtime_record
from aigineering.protocol.types import Asset
from aigineering.task_view_query import (
    TaskViewQueryMismatch,
    load_task_view_query_context,
)
from test_cli_task_board import _signed_fixture


def _assert_no_open_transaction(store: SQLiteStore) -> None:
    with store.read_transaction():
        pass


def _concurrent_store_pair(tmp_path):
    path = tmp_path / "concurrent-query.sqlite"
    store = SQLiteStore(path)
    setup = candidate_runtime(store)
    other = SQLiteStore(path)
    publisher = candidate_runtime(
        other,
        genesis=setup.genesis,
        actor_key=setup.actor_key,
        signer=setup.signer,
    )
    return store, other, publisher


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


def test_query_context_keeps_one_snapshot_when_independent_connection_commits(
    tmp_path, monkeypatch
):
    store, other, publisher = _concurrent_store_pair(tmp_path)
    try:
        revision = store.get_runtime_revision()
        original = store.get_claim_history_contract_ids
        published = []

        def commit_during_capture():
            claim_ids = original()
            published.append(
                publisher.accept_asset(
                    Asset(id="ignored", name="result", content="concurrent")
                )
            )
            return claim_ids

        monkeypatch.setattr(
            store, "get_claim_history_contract_ids", commit_during_capture
        )
        context = load_task_view_query_context(store)
        asset = published[0]
        assert context.revision == revision
        assert context.get_asset(asset.id) is None
        assert all(item <= context.revision for item, _ in context.runtime_records)
        assert tuple(record for _, record in context.runtime_records) == (
            context.effect_projection.runtime_records
        )
        assert store.get_asset(asset.id) == asset
        assert store.get_runtime_revision() > context.revision
        with store.read_transaction():
            assert store.get_asset(asset.id) == asset
    finally:
        other.close()
        store.close()


def test_query_context_read_snapshot_does_not_block_independent_writer(
    tmp_path, monkeypatch
):
    store, other, publisher = _concurrent_store_pair(tmp_path)
    try:
        revision = store.get_runtime_revision()
        original = store.get_claim_history_contract_ids
        started, finished = Event(), Event()
        published = []

        def writer():
            started.set()
            published.append(
                publisher.accept_asset(
                    Asset(id="ignored", name="result", content="threaded")
                )
            )
            finished.set()

        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = []

            def wait_for_concurrent_commit():
                claim_ids = original()
                pending.append(pool.submit(writer))
                assert started.wait(5)
                assert finished.wait(5)
                pending[0].result(timeout=5)
                return claim_ids

            monkeypatch.setattr(
                store, "get_claim_history_contract_ids", wait_for_concurrent_commit
            )
            context = load_task_view_query_context(store)
        asset = published[0]
        assert context.revision == revision
        assert context.get_asset(asset.id) is None
        assert store.get_asset(asset.id) == asset
    finally:
        other.close()
        store.close()


def test_query_context_reuses_outer_transaction_and_releases_own_snapshot(
    tmp_path, monkeypatch
):
    store, other, publisher = _concurrent_store_pair(tmp_path)
    try:
        revision = store.get_runtime_revision()
        original = store.get_claim_history_contract_ids
        published = []

        def commit_during_outer_snapshot():
            claim_ids = original()
            published.append(
                publisher.accept_asset(
                    Asset(id="ignored", name="result", content="outer")
                )
            )
            return claim_ids

        monkeypatch.setattr(
            store, "get_claim_history_contract_ids", commit_during_outer_snapshot
        )
        with store.read_transaction():
            context = load_task_view_query_context(store)
            assert context.revision == revision
            assert store.get_runtime_revision() == revision
        asset = published[0]
        assert context.get_asset(asset.id) is None
        assert store.get_runtime_revision() > context.revision
        assert store.get_asset(asset.id) == asset

        def fail_capture():
            raise LookupError("capture failed")

        monkeypatch.setattr(store, "get_claim_history_contract_ids", fail_capture)
        with pytest.raises(LookupError, match="capture failed"):
            load_task_view_query_context(store)
        _assert_no_open_transaction(store)
        with store.read_transaction():
            assert store.get_asset(asset.id) == asset
        _assert_no_open_transaction(store)
    finally:
        other.close()
        store.close()


def test_query_context_holds_snapshot_on_memory_and_read_only_stores(tmp_path):
    with SQLiteStore() as memory:
        memory_setup = candidate_runtime(memory)
        memory_setup.accept_asset(Asset(id="ignored", name="memory", content="value"))
        revision = memory.get_runtime_revision()
        assert load_task_view_query_context(memory).revision == revision
        _assert_no_open_transaction(memory)
        with memory.read_transaction():
            assert load_task_view_query_context(memory).revision == revision
        _assert_no_open_transaction(memory)

    path = tmp_path / "read-only-query.sqlite"
    with SQLiteStore(path) as writable:
        setup = candidate_runtime(writable)
        setup.accept_asset(Asset(id="ignored", name="disk", content="value"))
        revision = writable.get_runtime_revision()
    with SQLiteStore(path, read_only=True) as reader:
        assert load_task_view_query_context(reader).revision == revision
        _assert_no_open_transaction(reader)
        with reader.read_transaction():
            assert load_task_view_query_context(reader).revision == revision
        _assert_no_open_transaction(reader)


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
