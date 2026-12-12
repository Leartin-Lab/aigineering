"""Task readiness stays a read-only projection over shared policy owners."""

from __future__ import annotations

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def _function(path: str, name: str) -> ast.FunctionDef:
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    return next(
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == name
    )


def _disclosure_alias(path: str) -> str | None:
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    for node in tree.body:
        if not isinstance(node, ast.ImportFrom):
            continue
        if node.module != "aigineering.core.disclosure":
            continue
        for alias in node.names:
            if alias.name == "disclosure_blocker":
                return alias.asname or alias.name
    return None


def test_shared_disclosure_blocker_is_read_only_and_owned_by_core_disclosure():
    tree = ast.parse(
        (ROOT / "src/aigineering/core/disclosure.py").read_text(encoding="utf-8")
    )
    assert any(
        isinstance(node, ast.FunctionDef) and node.name == "disclosure_blocker"
        for node in tree.body
    )
    function = _function("src/aigineering/core/disclosure.py", "disclosure_blocker")
    calls = {
        node.func.attr
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    assert not calls.intersection(
        {
            "add_asset",
            "add_contract",
            "append_runtime_record",
            "commit_ingress_batch",
            "commit_candidate",
            "claim_contract",
            "commit_worker_invocation_failure",
        }
    )


def test_readiness_uses_one_read_transaction_and_shared_disclosure_owner():
    function = _function("src/aigineering/cli/verify.py", "readiness")
    calls = {
        node.func.id
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "check_sufficiency" in calls
    assert _disclosure_alias("src/aigineering/cli/verify.py") in calls
    assert "read_transaction" in {
        node.attr for node in ast.walk(function) if isinstance(node, ast.Attribute)
    }


def test_status_consumes_projected_output_satisfaction_and_shared_disclosure_owner():
    function = _function("src/aigineering/task_views.py", "_status_from_facts")
    calls = {
        node.func.id
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    attributes = {
        node.attr for node in ast.walk(function) if isinstance(node, ast.Attribute)
    }
    assert "outputs_satisfied" in attributes
    assert "all_outputs_satisfied" not in calls
    function = _function("src/aigineering/task_views.py", "project_task_status")
    calls = {
        node.func.id
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert _disclosure_alias("src/aigineering/task_views.py") in calls
