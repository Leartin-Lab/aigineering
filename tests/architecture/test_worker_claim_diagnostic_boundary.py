"""The CLI renders routing diagnostics collected by the shared claim operation."""

import ast
from pathlib import Path


def test_worker_next_delegates_the_claim_and_its_capability_diagnostics():
    source = Path(__file__).parents[2] / "src/aigineering/cli/worker.py"
    worker_next = next(
        node
        for node in ast.parse(source.read_text()).body
        if isinstance(node, ast.FunctionDef) and node.name == "worker_next"
    )
    calls = [node for node in ast.walk(worker_next) if isinstance(node, ast.Call)]
    claims = [
        call
        for call in calls
        if isinstance(call.func, ast.Name)
        and call.func.id == "claim_next_application_package"
    ]
    assert len(claims) == 1
    assert any(arg.arg == "blocked_capability_ids" for arg in claims[0].keywords)
    assert not any(
        isinstance(call.func, ast.Attribute) and call.func.attr == "get_all_contracts"
        for call in calls
    )
