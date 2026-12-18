"""Local event paging and wakeups must use the same facts as the relay."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from aigineering.core.sqlite_store import SQLiteStore
from aigineering.local_collaboration import LocalCollaborationService
from aigineering.protocol.runtime_record import create_runtime_record
from aigineering.redis_collaboration import RedisCollaborationService
from aigineering.task_publication import prepare_task_contract
from tests.conftest import candidate_runtime


@pytest.mark.parametrize("page_size", [1, 2, 4, 20])
def test_single_record_pages_match_full_relay_capture(monkeypatch, page_size):
    with SQLiteStore(":memory:") as store:
        task = candidate_runtime(store).accept_contract(
            prepare_task_contract(
                {"outputs": ("result",), "name": "private description", "budget": 5}
            )
        )
        parent = create_runtime_record(
            "claim.granted", {"worker_id": "worker:one", "contract_id": task.id}
        )
        store.append_runtime_record(parent)
        store.append_runtime_record(
            create_runtime_record("claim.renewed", {}, causal_parents=(parent.id,))
        )
        service = LocalCollaborationService(store)
        relay = RedisCollaborationService(
            store, None, domain_id="test", redis_errors=()
        )
        before, entries = relay._capture_events(store)
        expected = relay._parse_entries(list(relay._iter_events(entries)))
        original = store.scan_runtime_records

        def bounded(**kwargs):
            assert kwargs["limit"] == page_size
            return original(**kwargs)

        monkeypatch.setattr(store, "scan_runtime_records", bounded)
        cursor = 0
        assert any(
            task.id in item["contract_ids"]
            for item in expected
            if item["record_type"] == "trace.recorded"
        )
        assert expected[-1]["worker_ids"] == ("worker:one",)
        for offset in range(0, len(expected), page_size):
            page = service.events(cursor, count=page_size)
            assert page == expected[offset : offset + page_size]
            assert "private description" not in json.dumps(page)
            cursor = page[-1]["revision"]
        assert service.events(cursor, count=page_size) == []
        assert service.wait(cursor, timeout=0) == []
        assert store.get_runtime_revision() == before


def test_local_wait_observes_another_connection_without_holding_a_transaction(
    tmp_path, monkeypatch
):
    path = tmp_path / "events.db"
    with SQLiteStore(path) as writer, SQLiteStore(path, read_only=True) as reader:
        started = Event()
        read_revision = reader.get_runtime_revision

        def observe():
            current = read_revision()
            started.set()
            return current

        monkeypatch.setattr(reader, "get_runtime_revision", observe)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                LocalCollaborationService(reader).wait, writer.get_runtime_revision(), 2
            )
            assert started.wait(1)
            record = create_runtime_record("test.event", {"n": 1})
            writer.append_runtime_record(record)
            assert future.result(timeout=3)[0]["record_id"] == record.id


def test_local_feed_rejects_invalid_cursors_and_unbounded_waits():
    with SQLiteStore(":memory:") as store:
        service = LocalCollaborationService(store)
        for invalid in (True, -1, 1.5):
            with pytest.raises(ValueError):
                service.events(invalid)
        for timeout in (True, -1, float("nan"), float("inf")):
            with pytest.raises(ValueError):
                service.wait(0, timeout)
        with pytest.raises(ValueError):
            store.scan_runtime_records(limit=0)
