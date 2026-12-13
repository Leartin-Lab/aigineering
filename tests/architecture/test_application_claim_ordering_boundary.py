from __future__ import annotations

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
ENTRYPOINTS = (
    "src/aigineering/cli/worker.py",
    "src/aigineering/cli/run.py",
    "src/aigineering/cli/_common.py",
    "src/aigineering/local_fleet.py",
    "src/aigineering/agent/engine_worker.py",
    "src/aigineering/methods/service.py",
    "src/aigineering/server/app.py",
)


def _source(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def test_operational_application_claims_use_shared_ordering_boundary():
    for path in ENTRYPOINTS:
        tree = ast.parse(_source(path))
        imported_runtime_claim = any(
            isinstance(node, ast.ImportFrom)
            and node.module == "aigineering.runtime"
            and any(alias.name == "claim_next_package" for alias in node.names)
            for node in ast.walk(tree)
        )
        assert not imported_runtime_claim, path
        if path.endswith(("/cli/run.py", "/cli/_common.py")):
            assert "claim_next_application_package" not in _source(path)
        else:
            assert "claim_next_application_package" in _source(path), path


def test_fleet_pulls_keep_the_slot_until_shared_selection():
    for path, functions in (
        (
            "src/aigineering/local_fleet.py",
            ("run_local_cycle", "_run_slot"),
        ),
        ("src/aigineering/cli/run.py", ("_run_target_pool",)),
        ("src/aigineering/cli/_common.py", ("_run_demo",)),
    ):
        tree = ast.parse(_source(path))
        owners = {
            node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)
        }
        for name in functions:
            calls = [
                node
                for node in ast.walk(owners[name])
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            ]
            assert not any(
                call.func.id == "claim_next_application_package" for call in calls
            )
            pulls = [call for call in calls if call.func.id == "claim_fleet_slot"]
            assert len(pulls) == 1
            # Passing only slot.host discards the operator's routing filter.
            assert isinstance(pulls[0].args[1], ast.Name)


def test_bounded_and_persistent_workers_share_the_same_pull_loop():
    module = ast.parse(_source("src/aigineering/local_fleet.py"))
    functions = {
        node.name: node for node in module.body if isinstance(node, ast.FunctionDef)
    }
    for owner in ("run_local_fleet", "run_persistent_local_fleet"):
        launches = [
            node
            for node in ast.walk(functions[owner])
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "submit"
        ]
        assert len(launches) == 1
        assert ast.unparse(launches[0].args[0]) == "_run_slot"
