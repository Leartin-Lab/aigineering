"""Static adapter failures must survive the diagnostic allowlist."""

import ast
from pathlib import Path

from aigineering.task_diagnostics import _safe_category


def test_worker_adapters_keep_literal_failure_codes():
    for adapter in ("llm", "tool_worker"):
        tree = ast.parse(Path(f"src/aigineering/agent/{adapter}.py").read_text())
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "WorkerExecutionError"
                and node.args
                and isinstance(node.args[0], ast.Constant)
            ):
                code = node.args[0].value
                assert _safe_category(f"worker_error:{code}") == code
    assert _safe_category("worker_error:UNTRUSTED_DETAIL") == "unknown"
