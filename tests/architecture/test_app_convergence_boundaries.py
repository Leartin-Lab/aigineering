"""WP-3A anti-backflow AST dependency boundaries (including local imports)."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "aigineering"
SCRIPTS = ROOT / "scripts"

RETIRED_MODULES = (
    "aigineering.application",
    "aigineering.runtime_services",
    "aigineering.local_publication",
    "aigineering.task_publication",
    "aigineering.task_acceptance",
    "aigineering.task_view_query",
    "aigineering.asset_publication",
    "aigineering.asset_provenance",
)

_RETIRED_TEXT_RE = re.compile(
    r"\b(" + "|".join(re.escape(mod) for mod in RETIRED_MODULES) + r")\b"
)

FORBIDDEN_IN_APP = (
    "aigineering.cli",
    "aigineering.agent.llm",
    "aigineering.agent.mock",
    "openai",
    "aigineering.application",
    "aigineering.runtime",
    "aigineering.local_fleet",
    "aigineering.fleet_service",
    "aigineering.business",
    "aigineering.local_identity",
    "aigineering.local_signing",
    "aigineering.client",
)

FORBIDDEN_IN_SERVER = (
    *RETIRED_MODULES,
    "aigineering.local_signing",
    "aigineering.local_identity",
    "aigineering.core.sqlite_store",
    "aigineering.core.commitment",
    "aigineering.core.worker_coordination",
)


def _resolve_import_from(module: str, node: ast.ImportFrom) -> list[str]:
    if node.level == 0:
        base = node.module or ""
    else:
        parts = module.split(".")[:-1]
        if node.level > len(parts):
            return []
        base_parts = parts[: len(parts) - (node.level - 1)]
        if node.module:
            base_parts.extend(node.module.split("."))
        base = ".".join(base_parts)
    resolved = [base] if base else []
    for alias in node.names:
        if alias.name == "*":
            continue
        resolved.append(f"{base}.{alias.name}" if base else alias.name)
    return resolved


def _all_imports(path: Path, *, base_root: Path | None = None) -> list[tuple[int, str]]:
    """Collect every import in a module, including function-body local imports."""
    rel_base = base_root if base_root is not None else ROOT / "src"
    rel = path.relative_to(rel_base)
    module = ".".join(rel.with_suffix("").parts)
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(rel))
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            for target in _resolve_import_from(module, node):
                found.append((node.lineno, target))
    return found


def _matches(name: str, prefixes: tuple[str, ...]) -> bool:
    return any(name == p or name.startswith(f"{p}.") for p in prefixes)


def test_retired_application_modules_are_deleted() -> None:
    present = [
        mod
        for mod in RETIRED_MODULES
        if (ROOT / "src" / f"{mod.replace('.', '/')}.py").exists()
    ]
    assert present == [], f"retired modules must not exist: {present}"


def test_no_production_code_imports_retired_modules_even_locally() -> None:
    violations = [
        f"{path.relative_to(ROOT)}:{lineno}: {name}"
        for path in sorted(SRC.rglob("*.py"))
        for lineno, name in _all_imports(path)
        if _matches(name, RETIRED_MODULES)
    ]
    assert violations == []


def test_no_scripts_import_or_embed_retired_modules() -> None:
    violations: list[str] = []
    for path in sorted(SCRIPTS.rglob("*.py")):
        rel = path.relative_to(ROOT)
        for lineno, name in _all_imports(path, base_root=ROOT):
            if _matches(name, RETIRED_MODULES):
                violations.append(f"{rel}:{lineno}: import {name}")
        for lineno, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1
        ):
            match = _RETIRED_TEXT_RE.search(line)
            if match:
                violations.append(f"{rel}:{lineno}: ref {match.group(1)}")
    assert violations == [], f"retired module references in scripts/: {violations}"


def test_app_package_has_no_outer_shell_or_reverse_imports() -> None:
    violations = [
        f"{path.relative_to(ROOT)}:{lineno}: {name}"
        for path in sorted((SRC / "app").rglob("*.py"))
        for lineno, name in _all_imports(path)
        if _matches(name, FORBIDDEN_IN_APP)
    ]
    assert violations == []


def test_server_package_does_not_bypass_app_or_import_retired_modules() -> None:
    violations = [
        f"{path.relative_to(ROOT)}:{lineno}: {name}"
        for path in sorted((SRC / "server").rglob("*.py"))
        for lineno, name in _all_imports(path)
        if _matches(name, FORBIDDEN_IN_SERVER)
    ]
    assert violations == []


def test_retry_fund_cancel_write_semantics_have_one_app_owner() -> None:
    ops_path = SRC / "app" / "operations.py"
    ops_source = ops_path.read_text(encoding="utf-8")
    ops_tree = ast.parse(ops_source, filename="app/operations.py")
    ops_defs = {
        node.name for node in ops_tree.body if isinstance(node, ast.FunctionDef)
    }
    assert {
        "retry_task",
        "fund_recovery",
        "cancel_task",
        "run_retry_task_operation",
        "run_funded_recovery_operation",
        "run_task_cancel_operation",
        "_run_local_publication",
        "_verify_retry_witness",
        "_verify_funded_recovery_proof",
    } <= ops_defs

    split_names = {
        "run_retry_task_operation",
        "run_funded_recovery_operation",
        "run_task_cancel_operation",
        "_retry_accepted_result",
        "_funded_recovery_accepted_result",
        "_verify_retry_member",
        "_cancel_accepted_result",
        "_cancel_rejection_result",
    }
    duplicates: list[str] = []
    for path in sorted((SRC / "app").rglob("*.py")):
        if path == ops_path:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name in split_names:
                duplicates.append(
                    f"{path.relative_to(ROOT)}:{node.lineno}: {node.name}"
                )
    assert duplicates == [], f"split retry/fund/cancel owners found: {duplicates}"

    # Historical relation witness verification must remain in task_ops.py.
    task_ops = (SRC / "app" / "task_ops.py").read_text(encoding="utf-8")
    assert "def validate_retry_publication_relations(" in task_ops

    # Relay status mapping and cursor codec remain single shared helpers.
    server_adapter = (SRC / "server" / "adapter.py").read_text(encoding="utf-8")
    assert "derive_relay_status(" in server_adapter
    reads_source = (SRC / "app" / "reads.py").read_text(encoding="utf-8")
    assert reads_source.count("base64.b64decode(") == 1
    assert reads_source.count("base64.urlsafe_b64encode(") == 1


def test_task_policy_review_has_no_local_private_key_loading() -> None:
    review_path = SRC / "task_policy_review.py"
    violations = [
        f"{lineno}: {name}"
        for lineno, name in _all_imports(review_path)
        if _matches(name, ("aigineering.local_identity",))
    ]
    assert violations == []
    source = review_path.read_text(encoding="utf-8")
    assert "load_actor_signer" not in source
    assert "ensure_local_plugin_publisher" not in source


def test_local_import_scanner_catches_function_body_backflow(tmp_path: Path) -> None:
    sample = tmp_path / "src" / "aigineering" / "app" / "probe.py"
    sample.parent.mkdir(parents=True)
    sample.write_text(
        "def run():\n"
        "    from aigineering.task_publication import prepare_task_contract\n"
        "    import aigineering.local_identity as ident\n"
        "    return prepare_task_contract, ident\n",
        encoding="utf-8",
    )
    found = [name for _lineno, name in _all_imports(sample, base_root=tmp_path / "src")]
    assert any(_matches(n, RETIRED_MODULES) for n in found)
    assert any(_matches(n, FORBIDDEN_IN_APP) for n in found)
