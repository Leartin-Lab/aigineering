"""Pool, target, and Fleet share one read-only invocation-failure owner."""

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def _calls(node):
    return {
        call.func.id
        for call in ast.walk(node)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
    }


def test_run_and_fleet_reuse_shared_exact_claim_diagnostics_owner():
    owner_path = ROOT / "src/aigineering/run_failure_diagnostics.py"
    owner = ast.parse(owner_path.read_text())
    owner_imports = {
        alias.name
        for node in ast.walk(owner)
        if isinstance(node, ast.ImportFrom)
        and node.module == "aigineering.task_diagnostics"
        for alias in node.names
    }
    assert owner_imports == {"task_invocation_failure_binding"}
    assert {
        node.name
        for node in ast.walk(owner)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    } == {
        "dispatch_skipped_detail",
        "invocation_failure_detail",
        "format_worker_failure_detail",
        "safe_worker_error_messages",
        "safe_task_rejections",
        "add_output_limit_guidance",
        "worker_next_step",
        "_is_output_limit",
    }
    assert not _calls(owner) & {
        "commit_local_effect",
        "commit_local_effects",
        "submit_worker_proposal",
        "sync_runtime",
    }

    fleet = ast.parse((ROOT / "src/aigineering/local_fleet.py").read_text())
    fleet_imports = {
        alias.name
        for node in ast.walk(fleet)
        if isinstance(node, ast.ImportFrom)
        and node.module == "aigineering.run_failure_diagnostics"
        for alias in node.names
    }
    assert fleet_imports == {
        "format_worker_failure_detail",
        "dispatch_skipped_detail",
        "invocation_failure_detail",
    }
    fleet_calls = _calls(fleet)
    assert "_invocation_failure_detail" in fleet_calls
    assert "_format_worker_failure_detail" in fleet_calls
    assert "task_invocation_failure_binding" not in fleet_calls

    run = ast.parse((ROOT / "src/aigineering/cli/run.py").read_text())
    run_imports = {
        alias.name
        for node in ast.walk(run)
        if isinstance(node, ast.ImportFrom)
        and node.module == "aigineering.run_failure_diagnostics"
        for alias in node.names
    }
    assert run_imports == {
        "format_worker_failure_detail",
        "dispatch_skipped_detail",
        "add_output_limit_guidance",
        "worker_next_step",
        "safe_task_rejections",
        "safe_worker_error_messages",
    }
    owners = {
        node.name: node
        for node in (*fleet.body, *run.body)
        if isinstance(node, ast.FunctionDef)
    }
    for name in ("_run_target_pool", "_run_slot", "run_local_cycle"):
        calls = _calls(owners[name])
        assert "execute_fleet_claim" in calls
        assert not calls & {"execute_captured_package", "invocation_failure_detail"}
    assert {
        "execute_captured_package",
        "dispatch_skipped_detail",
        "_invocation_failure_detail",
    } <= _calls(owners["execute_fleet_claim"])
    run_calls = _calls(run)
    assert "format_worker_failure_detail" in run_calls
    assert "safe_worker_error_messages" in run_calls
    assert "safe_task_rejections" in run_calls
    assert "worker_next_step" in run_calls
    cycle = ast.parse((ROOT / "src/aigineering/cli/_cycle_result.py").read_text())
    assert "worker_next_step" in _calls(cycle)
    assert "add_output_limit_guidance" in run_calls
    assert "task_invocation_failure_binding" not in run_calls
