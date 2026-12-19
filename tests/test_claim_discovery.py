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
        candidates = [
            store.get_contract(cid) for cid in store.get_claim_candidate_ids()
        ]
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
            before = other.get_claim_candidate_ids()
            setup.accept_asset(build_control_plane_asset(name="late", content="two"))
            assert other.get_claim_candidate_ids() == before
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
            assert store.get_claim_candidate_ids() == (task.id,)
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
        assert reader.get_claim_candidate_ids() == ("waiting", "available")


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


def test_open_signed_pull_filters_before_projection_but_preserves_hook_scope(
    tmp_path, monkeypatch
):
    from aigineering import runtime
    from aigineering.runtime_services import claim_next_application_package
    from test_claim_scan_order import _environment

    store, _, host = _environment(tmp_path)
    with store:
        for i in range(100):
            store.add_contract(_task(f"idle-{i}", ("waiting",)))
        store.add_contract(_task("human", worker_capabilities=("human",)))
        store.add_contract(_task("report"))
        observed = []
        original = runtime.project_claim_view

        def counted(db, contract):
            observed.append(contract.id)
            return original(db, contract)

        monkeypatch.setattr(runtime, "project_claim_view", counted)

        def pull(request, **kw):
            return claim_next_application_package(
                store,
                worker_id=host.worker_id,
                claim_candidate=host.claim_candidate(
                    request_id=request, contract_id=None
                ),
                **kw,
            )

        with monkeypatch.context() as guard:
            guard.setattr(
                store, "get_all_contracts", lambda: pytest.fail("full domain read")
            )
            claimed = pull("open")
            assert claimed.contract.id == "report"
            assert observed == ["report"]
            guard.setattr(
                store, "get_claim_candidate_ids", lambda: pytest.fail("no capacity")
            )
            assert pull("saturated") is None


def test_custom_order_hook_keeps_blocked_contracts(tmp_path):
    from test_claim_scan_order import _environment, _claim

    store, _, host = _environment(tmp_path)
    with store:
        store.add_contract(_task("idle", ("waiting",)))
        store.add_contract(_task("report"))
        calls = []

        def order(ids):
            calls.append(ids)
            return ids

        assert _claim(store, host, order_contract_ids=order).contract.id == "report"
        assert calls == [("idle", "report")]


def test_blocked_route_diagnostics_are_still_exact(tmp_path):
    from test_claim_scan_order import _environment
    from aigineering.runtime_services import claim_next_application_package

    store, _, host = _environment(tmp_path)
    with store:
        for name, needs in (("blocked", ("waiting",)), ("human", ()), ("more", ())):
            store.add_contract(_task(name, needs, worker_capabilities=("human",)))
        blocked = []
        assert (
            claim_next_application_package(
                store,
                worker_id=host.worker_id,
                claim_candidate=host.claim_candidate(
                    request_id="blocked", contract_id=None
                ),
                blocked_capability_ids=blocked,
            )
            is None
        )
        assert blocked == ["human", "more"]


def test_shadow_preserves_disclosure_rejection_without_logging(temp_sqlite_store):
    from aigineering.core.disclosure import DisclosurePolicyError
    from aigineering.runtime import claim_next_package

    store = temp_sqlite_store
    setup = candidate_runtime(store)
    setup.accept_asset(build_control_plane_asset(name="input", content="value"))
    store.add_contract(
        _task(
            "sensitive",
            ("input",),
            sensitive_input_policy={"required_definition_hashes": ["absent"]},
        )
    )
    assert _shadow(store, WorkerRegistration("test"))[1] == (
        [],
        [],
        [("sensitive", "disclosure_rejected")],
    )
    with pytest.raises(DisclosurePolicyError, match="absent"):
        claim_next_package(store, worker_id="test")
    assert store.get_claim("sensitive") is None


def test_open_pulls_racing_after_discovery_share_one_claim(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from aigineering.runtime_services import claim_next_application_package
    from test_claim_scan_order import _environment

    store, _, host = _environment(tmp_path)
    with store:
        store.add_contract(_task("one"))
        barrier = Barrier(2)

        def pull(number):
            with SQLiteStore(tmp_path / "claim-scan-order.sqlite") as db:
                discover = db.get_claim_candidate_ids

                def race():
                    candidates = discover()
                    assert candidates == ("one",)
                    barrier.wait(timeout=10)
                    return candidates

                monkeypatch.setattr(db, "get_claim_candidate_ids", race)
                return claim_next_application_package(
                    db,
                    worker_id=host.worker_id,
                    claim_candidate=host.claim_candidate(
                        request_id=f"racer-{number}", contract_id=None
                    ),
                )

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(pull, range(2)))
        assert [item.contract.id for item in results if item] == ["one"]
        assert store.get_worker_registration(host.worker_id).active_claims == 1


def test_open_pull_reads_only_until_first_match(tmp_path, monkeypatch):
    from test_claim_scan_order import _environment, _claim

    store, _, host = _environment(tmp_path)
    with store:
        store.add_contract(_task("first"))
        store.add_contract(_task("later"))
        original = store.get_contract

        def selected(cid):
            assert cid != "later"
            return original(cid)

        monkeypatch.setattr(store, "get_contract", selected)
        assert _claim(store, host).contract.id == "first"
