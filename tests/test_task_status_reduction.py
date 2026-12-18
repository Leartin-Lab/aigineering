"""Status diagnostics share one projection per task without reordering results."""

from collections import Counter
from unittest.mock import patch

from aigineering.core.lifecycle_facts import create_terminal_record
from aigineering.core.runtime_projection import RuntimeProjection
from aigineering.protocol.types import Contract
from aigineering.task_view_query import load_task_view_query_context
from aigineering.task_views import project_task_status
from conftest import candidate_runtime


def _branches(store):
    runtime = candidate_runtime(store)

    def declare(name, budget, parent=None):
        return runtime.accept_contract(
            Contract(
                id="",
                name=name,
                outputs=(name + "-result",),
                budget=budget,
                parent_id=parent.id if parent else None,
                origin="plan" if parent else "user",
            )
        )

    root = declare("root", 40)
    left, right = declare("left", 10, root), declare("right", 10, root)
    children = [
        left,
        right,
        declare("a", 2, left),
        declare("b", 2, left),
        declare("c", 2, right),
    ]
    for task in children:
        store.append_runtime_record(create_terminal_record(task.id, "cancelled"))
        store.new_entry(
            task.id, "tool_executed", usage_metadata={"error_type": task.name}
        )
    return root, children


def test_branch_diagnostics_share_projection_and_keep_distinct_orders(
    temp_sqlite_store, monkeypatch
):
    store = temp_sqlite_store
    root, children = _branches(store)
    snapshot = load_task_view_query_context(store)
    counts = Counter()
    original = RuntimeProjection.contract_view

    def counted(self, contract):
        counts[contract.id] += 1
        return original(self, contract)

    monkeypatch.setattr(RuntimeProjection, "contract_view", counted)
    with patch.object(
        store, "scan_runtime_records", wraps=store.scan_runtime_records
    ) as scans:
        with patch.object(store, "get_contract", wraps=store.get_contract) as parents:
            direct = project_task_status(root, store)
            parents.assert_not_called()
        details = direct["failure_details"]
        assert [item["name"] for item in details] == ["left", "right", "a", "b", "c"]
        assert [e["error_type"] for e in details[0]["related_tool_failures"]] == [
            "b",
            "a",
        ]
        assert [risk["message"] for risk in direct["silent_failure_risks"]] == [
            f"descendant task {task.id} ({task.name}) is cancelled"
            for task in (children[i] for i in (0, 1, 4, 2, 3))
        ]
        expected = Counter(item.id for item in [root, *children])
        assert counts == expected
        assert scans.call_count <= 2
        scans.reset_mock()
        counts.clear()
        assert project_task_status(root, store, query_context=snapshot) == direct
        assert counts == expected
        scans.assert_not_called()

    nested = project_task_status(children[0], store)
    assert [item["name"] for item in nested["failure_details"]] == ["left", "a", "b"]
    assert not nested["silent_failure_risks"]
    assert [
        error["error_type"]
        for error in nested["failure_details"][0]["related_tool_failures"]
    ] == ["right", "c", "b", "a"]
    assert not nested["failure_details"][1]["related_tool_failures"]
    assert not nested["failure_details"][2]["related_tool_failures"]
