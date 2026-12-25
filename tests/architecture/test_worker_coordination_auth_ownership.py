"""Operational Worker entry points keep Candidate authentication ownership."""

from __future__ import annotations

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def _tree(path: str) -> ast.Module:
    return ast.parse((ROOT / path).read_text(encoding="utf-8"))


def test_claim_and_renew_writer_apis_accept_original_candidate():
    tree = _tree("src/aigineering/core/sqlite_store.py")
    functions = {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    for name in ("claim_contract", "renew_claim"):
        function = functions[name]
        names = {arg.arg for arg in function.args.args + function.args.kwonlyargs}
        assert "claim_candidate" in names


def test_all_operational_claim_next_calls_supply_or_derive_a_candidate():
    files = (
        "src/aigineering/server/app.py",
        "src/aigineering/local_fleet.py",
        "src/aigineering/agent/engine_worker.py",
        "src/aigineering/methods/service.py",
        "src/aigineering/cli/run.py",
        "src/aigineering/cli/_common.py",
        "src/aigineering/cli/worker.py",
    )
    for path in files:
        tree = _tree(path)
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "claim_next_application_package"
        ]
        if path.endswith(("/cli/_common.py", "/cli/run.py")):
            assert not calls, "CLI must delegate claim authorization to the cycle owner"
            delegated = {
                node.func.id
                for node in ast.walk(tree)
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            }
            assert "claim_fleet_slot" in delegated
            if path.endswith("/cli/run.py"):
                assert "run_local_cycle" in delegated
            continue
        if path.endswith("/local_fleet.py"):
            owner = next(
                node
                for node in tree.body
                if isinstance(node, ast.FunctionDef) and node.name == "claim_fleet_slot"
            )
            assert any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "order_application_contract_ids"
                for node in ast.walk(owner)
            )
            assert all(call in set(ast.walk(owner)) for call in calls)
        if path.endswith("/server/app.py"):
            assert "claim_package(" in (ROOT / path).read_text(encoding="utf-8")
            continue
        assert calls, f"expected shared application claim call in {path}"
        for call in calls:
            keywords = {item.arg: item.value for item in call.keywords}
            assert "claim_candidate" in keywords, (path, call.lineno)


def test_coordination_auth_core_does_not_import_plugin_implementations():
    tree = _tree("src/aigineering/core/worker_coordination.py")
    imports = [
        node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    ]
    assert not any(module.startswith("aigineering.plugins") for module in imports)


def test_writer_times_lease_after_signed_command_revalidation():
    tree = _tree("src/aigineering/core/sqlite_store.py")
    for method, validator in (
        ("claim_contract", "validate_worker_claim_candidate"),
        ("renew_claim", "validate_worker_renewal_candidate"),
    ):
        function = next(
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef) and n.name == method
        )
        calls = [n for n in ast.walk(function) if isinstance(n, ast.Call)]
        (begin,) = [
            n.lineno
            for n in calls
            if n.args and ast.unparse(n.args[0]) == "'BEGIN IMMEDIATE'"
        ]
        (auth,) = [n.lineno for n in calls if ast.unparse(n.func) == validator]
        (clock,) = [n.lineno for n in calls if ast.unparse(n.func) == "datetime.now"]
        assert begin < auth < clock


def test_worker_submission_uses_transaction_outcome_and_claims_share_relay():
    def calls(path, name):
        function = next(
            node
            for node in _tree("src/aigineering/" + path).body
            if isinstance(node, ast.FunctionDef) and node.name == name
        )
        return {
            ast.unparse(call.func)
            for call in ast.walk(function)
            if isinstance(call, ast.Call)
        }

    submit = calls("runtime.py", "submit_worker_proposal_with_decision")
    assert not any(call.endswith(".scan_runtime_records") for call in submit)
    for path, name in (
        ("cli/worker.py", "worker_next"),
        ("server/app.py", "claim_worker_package"),
        ("server/app.py", "renew_worker_claim"),
    ):
        found = calls(path, name)
        if path == "server/app.py":
            assert {"claim_package", "renew_claim"} & found
        else:
            assert "sync_worker_command" in found
