"""Maintenance replays only facts that represent real unfinished work."""

from aigineering import runtime


def test_runtime_maintenance_only_processes_failures_and_rejections(monkeypatch):
    calls = []
    store = object()
    publishers = object()

    def worker_failures(actual_store, *, candidate_publishers=None):
        calls.append(("worker_failures", actual_store, candidate_publishers))
        return ["failed-contract"]

    def rejected_submissions(actual_store, *, candidate_publishers=None):
        calls.append(("rejected_submissions", actual_store, candidate_publishers))
        return ["rejected-contract"]

    monkeypatch.setattr(runtime, "process_worker_failures", worker_failures)
    monkeypatch.setattr(runtime, "process_rejected_submissions", rejected_submissions)

    result = runtime.run_runtime_maintenance_step(
        store, candidate_publishers=publishers
    )

    assert calls == [
        ("worker_failures", store, publishers),
        ("rejected_submissions", store, publishers),
    ]
    assert result.worker_failures == ("failed-contract",)
    assert result.rejected_submissions == ("rejected-contract",)
    assert not hasattr(result, "task_completions")


def test_maintenance_has_no_postcompletion_dispatch_or_completion_result():
    import ast
    from pathlib import Path

    source = Path("src/aigineering/runtime.py").read_text()
    tree = ast.parse(source)
    maintenance = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "run_runtime_maintenance_step"
    )
    called = {
        node.func.id
        for node in ast.walk(maintenance)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert called - {"tuple"} == {
        "process_worker_failures",
        "process_rejected_submissions",
        "RuntimeMaintenanceResult",
    }
    assert "process_task_completions" not in source
    assert "TaskCompletionContext" not in source
    assert "TaskCompletionProjector" not in source


def test_idle_maintenance_only_reads_possible_sources(tmp_path, monkeypatch):
    from aigineering.core.sqlite_store import SQLiteStore
    from aigineering.protocol.runtime_record import create_runtime_record

    with SQLiteStore(str(tmp_path / "idle.db")) as store:
        for i in range(80):
            store.append_runtime_record(
                create_runtime_record("trace.recorded", {"index": i})
            )
        store.append_runtime_record(
            create_runtime_record("projection.decided", {"status": "accepted"})
        )
        store.append_runtime_record(
            create_runtime_record("candidate.rejected", {"candidate_id": "unbound"})
        )
        revision = store.get_runtime_revision()
        scan = store.scan_runtime_records
        reads = []

        def count(**kwargs):
            rows = scan(**kwargs)
            reads.append(
                (kwargs.get("record_type"), kwargs.get("through_revision"), len(rows))
            )
            return rows

        monkeypatch.setattr(store, "scan_runtime_records", count)
        assert runtime.run_runtime_maintenance_step(
            store
        ) == runtime.RuntimeMaintenanceResult((), ())
        assert sorted(reads) == [
            ("candidate.rejected", revision, 1),
            ("projection.decided", revision, 1),
            ("worker.invocation_failed", revision, 0),
        ]
        assert store.get_runtime_revision() == revision


def test_rejection_stage_takes_fresh_bound_and_revisits_late_records(
    tmp_path, monkeypatch
):
    import pytest
    from aigineering.core.sqlite_store import SQLiteStore
    from aigineering.protocol.runtime_record import create_runtime_record

    path = str(tmp_path / "between.db")
    with SQLiteStore(path) as store, SQLiteStore(path) as other:

        def rejection(contract):
            return create_runtime_record(
                "projection.decided",
                {
                    "contract_id": contract,
                    "candidate_id": "missing",
                    "status": "rejected",
                },
            )

        scan = store.scan_runtime_records

        def interleave(**kwargs):
            kind = kwargs.get("record_type")
            if kind == "worker.invocation_failed":
                other.append_runtime_record(rejection("between"))
            return scan(**kwargs)

        monkeypatch.setattr(store, "scan_runtime_records", interleave)
        with pytest.raises(RuntimeError, match="between"):
            runtime.run_runtime_maintenance_step(store)

    with SQLiteStore(str(tmp_path / "late.db")) as store:
        scan = store.scan_runtime_records

        def late(**kwargs):
            monkeypatch.setattr(store, "scan_runtime_records", scan)
            store.append_runtime_record(rejection("late"))
            return scan(**kwargs)

        monkeypatch.setattr(store, "scan_runtime_records", late)
        assert runtime.process_rejected_submissions(store) == []
        with pytest.raises(RuntimeError, match="late"):
            runtime.process_rejected_submissions(store)


def test_mixed_rejections_keep_log_order_across_reopen(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import pytest

    from aigineering.core.sqlite_store import SQLiteStore
    from aigineering.protocol.runtime_record import create_runtime_record
    from aigineering.protocol.types import Contract

    path = str(tmp_path / "mixed.db")
    task = Contract(id="task:mixed", outputs=("report",), budget=1)
    sources = []
    with SQLiteStore(path) as store:
        store.add_contract(task)
        for index, (receipt_type, kind) in enumerate(
            (
                ("worker.output.received", "projection.decided"),
                ("candidate.received", "candidate.rejected"),
                ("candidate.received", "projection.decided"),
            )
        ):
            binding = {"candidate_id": f"c{index}", "contract_id": task.id}
            receipt = create_runtime_record(
                receipt_type, {**binding, "raw_output": f"raw{index}"}
            )
            store.append_runtime_record(receipt)
            source = create_runtime_record(
                kind,
                {**binding, "status": "rejected", "rejections": ()},
                causal_parents=(receipt.id,),
            )
            store.append_runtime_record(source)
            sources.append((source.id, f"raw{index}"))

    observed = []

    def schedule(contract, raw, rejections, store, *, source_record_ids, **kwargs):
        observed.append((source_record_ids[0], raw))
        return SimpleNamespace(contract=None)

    monkeypatch.setattr(runtime, "_schedule_rejected_recovery", schedule)
    with SQLiteStore(path) as reopened:
        before = reopened.get_runtime_revision()
        assert runtime.process_rejected_submissions(reopened) == []
        assert observed == sources
        assert reopened.get_runtime_revision() == before

        observed.clear()
        reopened.append_runtime_record(
            create_runtime_record(
                "projection.decided",
                {
                    "candidate_id": {"malformed": True},
                    "contract_id": task.id,
                    "status": "rejected",
                    "rejections": (),
                },
            )
        )
        with pytest.raises(RuntimeError, match="no replayable raw Candidate evidence"):
            runtime.process_rejected_submissions(reopened)
        assert observed == sources
