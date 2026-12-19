"""Compare discovery with exhaustive evaluation in one read-only snapshot."""

from dataclasses import replace

import pytest

from aigineering.core.control_plane import build_control_plane_asset
from aigineering.core.disclosure import disclosure_blocker
from aigineering.core.lifecycle_facts import create_terminal_record
from aigineering.core.runtime_projection import project_claim_view
from aigineering.core.sqlite_store import SQLiteStore
from aigineering.core.worker_routing import WorkerRegistration
from aigineering.protocol.types import Contract
from aigineering.runtime import _worker_can_claim
from conftest import candidate_runtime


def _shadow(store, worker):
    def assess(contracts):
        ready, mismatches, blocked = [], [], []
        for task in contracts:
            if not project_claim_view(store, task).enabled:
                continue
            reason = disclosure_blocker(task, store)
            if _worker_can_claim(task, worker):
                if reason is None:
                    ready.append(task.id)
                else:
                    blocked.append((task.id, reason))
            elif (
                reason is None
                and worker.enabled
                and worker.active_claims < worker.capacity
            ):
                mismatches.append(task.id)
        return ready, mismatches, blocked

    before = store._conn.total_changes
    with store.read_transaction():
        expected = assess(store.get_all_contracts())
        candidates = store.get_claim_candidates()
        assert assess(candidates) == expected
    assert store._conn.total_changes == before
    return [task.id for task in candidates], expected


def _task(name, inputs=(), **fields):
    return Contract(
        id=name, name=name, inputs=inputs, outputs=(f"out.{name}",), budget=2, **fields
    )


def test_discovery_tracks_required_names_without_assuming_activation_or_output(
    tmp_path,
):
    path = tmp_path / "domain.db"
    worker = WorkerRegistration("test")
    with SQLiteStore(path) as store:
        setup = candidate_runtime(store)
        for task in (
            _task("first", ("late", "early")),
            _task("other", ("early", "late")),
            _task("alternate", activation="early OR absent"),
            _task("external", worker_capabilities=("human",)),
            _task("disabled", activation="absent"),
            _task("last"),
        ):
            store.add_contract(task)
        assert _shadow(store, worker)[1] == (["last"], ["external"], [])
        setup.accept_asset(build_control_plane_asset(name="early", content="one"))
        assert _shadow(store, worker)[1][0] == ["alternate", "last"]
        with SQLiteStore(path) as other, other.read_transaction():
            before = other.get_claim_candidates()
            setup.accept_asset(build_control_plane_asset(name="late", content="two"))
            assert other.get_claim_candidates() == before
        assert _shadow(store, worker)[1][0] == ["first", "other", "alternate", "last"]
        store.append_runtime_record(create_terminal_record("first", "failed"))
        store.append_runtime_record(create_terminal_record("last", "cancelled"))
        assert _shadow(store, worker)[1][0] == ["first", "other", "alternate"]
        assert not _shadow(store, replace(worker, enabled=False))[1][0]
        assert not _shadow(store, replace(worker, active_claims=1))[1][0]
    with SQLiteStore(path, read_only=True) as reopened:
        assert _shadow(reopened, worker)[1][0] == ["first", "other", "alternate"]


@pytest.mark.parametrize("name", ["存在", "a\x00b", "𝔸", "a.b"])
def test_discovery_matches_exact_sqlite_names_and_rollback(temp_sqlite_store, name):
    store = temp_sqlite_store
    task = _task("exact", (name,))
    store.add_contract(task)
    assert not _shadow(store, WorkerRegistration("test"))[1][0]
    with pytest.raises(RuntimeError, match="rollback"):
        with store._conn:
            store._conn.execute(
                "INSERT INTO assets(id,name,content) VALUES('a',?, 'ok')", (name,)
            )
            assert store.get_claim_candidates() == [task]
            raise RuntimeError("rollback")
    assert not _shadow(store, WorkerRegistration("test"))[1][0]


def test_discovery_preserves_selection_on_legacy_reader(tmp_path):
    path = tmp_path / "old.db"
    with SQLiteStore(path) as store:
        store.add_contract(_task("waiting", ("absent",)))
        store.add_contract(_task("available"))
        store._conn.execute("DROP INDEX idx_contracts_first_input")
    with SQLiteStore(path, read_only=True) as reader:
        assert _shadow(reader, WorkerRegistration("test"))[1][0] == ["available"]
        assert reader.get_claim_candidates() == reader.get_all_contracts()


def test_input_index_seeks_and_does_not_rely_on_activation_references(
    temp_sqlite_store,
):
    from aigineering.core.sqlite_store import _CLAIM_CANDIDATES

    store = temp_sqlite_store
    plan = [
        row[3] for row in store._conn.execute("EXPLAIN QUERY PLAN " + _CLAIM_CANDIDATES)
    ]
    assert (
        sum("SEARCH" in row and "idx_contracts_first_input" in row for row in plan) == 2
    ), plan
    assert any("idx_runtime_records_contract_type" in row for row in plan), plan
    for i in range(103):
        store.add_contract(_task(f"blocked-{i}", ("missing",)))
    store.add_contract(_task("result"))
    assert _shadow(store, WorkerRegistration("test")) == (
        ["result"],
        (["result"], [], []),
    )


def test_discovery_does_not_drop_unfulfilled_task_with_a_shared_output(
    temp_sqlite_store,
):
    store = temp_sqlite_store
    setup = candidate_runtime(store)
    worker = WorkerRegistration("test")
    source = setup.accept_contract(_task("source"))
    other = setup.accept_contract(replace(_task("other"), outputs=source.outputs))
    waiting = setup.accept_contract(_task("waiting", source.outputs))
    assert _shadow(store, worker)[1][0] == [source.id, other.id]
    setup.accept_asset(build_control_plane_asset(name=source.outputs[0], content="ok"))
    assert _shadow(store, worker) == ([waiting.id], ([waiting.id], [], []))
