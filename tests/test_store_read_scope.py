"""A bounded reader holds the connection but not SQLite's writer lock."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from conftest import candidate_runtime
from aigineering.core.sqlite_store import SQLiteStore
from aigineering.protocol.types import Asset


def _assert_transaction_active(store: SQLiteStore) -> None:
    with pytest.raises(RuntimeError, match="own transaction"):
        with store.read_transaction():
            pytest.fail("a transaction was already active")


def _assert_no_open_transaction(store: SQLiteStore) -> None:
    with store.read_transaction():
        pass


def test_read_scope_releases_on_exception_and_preserves_outer_transaction():
    with SQLiteStore() as store:
        with pytest.raises(LookupError):
            with store.read_transaction():
                _assert_transaction_active(store)
                raise LookupError("consumer failed")
        _assert_no_open_transaction(store)
        with store.read_transaction():
            with pytest.raises(RuntimeError, match="own transaction"):
                with store.read_transaction():
                    pytest.fail("nested scope entered")
            _assert_transaction_active(store)
        with store.candidate_transaction():
            with pytest.raises(RuntimeError, match="own transaction"):
                with store.read_transaction():
                    pytest.fail("reader joined writer")
            _assert_transaction_active(store)


def test_read_snapshot_joins_active_transaction_and_releases_own_snapshot():
    with SQLiteStore() as store:
        with store.read_transaction():
            with store.read_snapshot():
                _assert_transaction_active(store)
            _assert_transaction_active(store)
        _assert_no_open_transaction(store)
        with store.read_snapshot():
            with pytest.raises(RuntimeError, match="own transaction"):
                with store.read_transaction():
                    pytest.fail("nested read transaction entered")
            _assert_transaction_active(store)
        _assert_no_open_transaction(store)
        with pytest.raises(LookupError):
            with store.read_snapshot():
                _assert_transaction_active(store)
                raise LookupError("snapshot failed")
        _assert_no_open_transaction(store)
        with store.candidate_transaction():
            with store.read_snapshot():
                _assert_transaction_active(store)
            _assert_transaction_active(store)
        _assert_no_open_transaction(store)


def test_read_scope_holds_shared_connection_for_entire_interval():
    with SQLiteStore() as store:
        setup = candidate_runtime(store)
        entered, finished = Event(), Event()

        def writer():
            entered.set()
            asset = setup.accept_asset(
                Asset(id="ignored", name="result", content="value")
            )
            finished.set()
            return asset

        with ThreadPoolExecutor(max_workers=1) as pool:
            with store.read_transaction():
                revision = store.get_runtime_revision()
                pending = pool.submit(writer)
                assert entered.wait(5)
                assert not finished.wait(0.05)
                assert store.get_runtime_revision() == revision
            assert pending.result(timeout=5).content == "value"
        _assert_no_open_transaction(store)


def test_read_scope_is_stable_while_other_connection_publishes(tmp_path):
    path = tmp_path / "concurrent.sqlite"
    with SQLiteStore(path) as store:
        setup = candidate_runtime(store)
        with SQLiteStore(path) as other:
            publisher = candidate_runtime(
                other,
                genesis=setup.genesis,
                actor_key=setup.actor_key,
                signer=setup.signer,
            )
            with store.read_transaction():
                revision = store.get_runtime_revision()
                asset = publisher.accept_asset(
                    Asset(id="ignored", name="result", content="value")
                )
                assert store.get_runtime_revision() == revision
                assert store.get_asset(asset.id) is None
            assert store.get_asset(asset.id) == asset
