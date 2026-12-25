"""WP-3A anti-backflow AST dependency boundaries (including local imports)."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "aigineering"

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


def _all_imports(path: Path) -> list[tuple[int, str]]:
    """Collect every import in a module, including function-body local imports."""
    rel = path.relative_to(ROOT / "src")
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
    tree = ast.parse(sample.read_text(encoding="utf-8"))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            found.extend(_resolve_import_from("aigineering.app.probe", node))
    assert any(_matches(n, RETIRED_MODULES) for n in found)
    assert any(_matches(n, FORBIDDEN_IN_APP) for n in found)
