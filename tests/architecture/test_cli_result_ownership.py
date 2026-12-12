"""Task command result formatting has one CLI-only owner."""

import ast
import importlib
from pathlib import Path


ROOT = Path(__file__).parents[2]

_ALIASES = {
    "task_history": {
        "_failure": "_cli_result_failure",
        "_success": "_cli_result_success",
        "_internal_error": "_cli_internal_error",
    },
    "task": {"_parse_json_object": "_cli_json_object_option"},
    "contract": {"_parse_json_object": "_cli_json_object_option"},
}


def _tree(relative: str) -> ast.Module:
    return ast.parse((ROOT / relative).read_text(encoding="utf-8"))


def _function(tree: ast.Module, name: str) -> ast.FunctionDef:
    return next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == name
    )


def test_task_cli_modules_import_their_shared_result_owner():
    common = importlib.import_module("aigineering.cli._common")
    for module_name, aliases in _ALIASES.items():
        module = importlib.import_module(f"aigineering.cli.{module_name}")
        for local_name, common_name in aliases.items():
            assert getattr(module, local_name) is getattr(common, common_name)


def test_shared_result_helpers_do_not_acquire_or_publish_runtime_state():
    tree = _tree("src/aigineering/cli/_common.py")
    helper_names = {
        common_name for aliases in _ALIASES.values() for common_name in aliases.values()
    }
    helpers = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in helper_names
    ]
    assert {helper.name for helper in helpers} == helper_names

    forbidden = {
        "CandidatePublisher",
        "Store",
        "SQLiteStore",
        "commit_local_effect",
        "commit_local_effects",
        "ensure_local_domain",
        "persistent_snapshot",
        "persistent_store",
        "publish",
        "sign",
    }
    for helper in helpers:
        names = {node.id for node in ast.walk(helper) if isinstance(node, ast.Name)} | {
            node.attr for node in ast.walk(helper) if isinstance(node, ast.Attribute)
        }
        assert names.isdisjoint(forbidden), helper.name


def test_history_commands_cannot_open_a_writer_or_publish():
    tree = _tree("src/aigineering/cli/task_history.py")
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    assert "_persistent_snapshot" in names
    assert names.isdisjoint(
        {"_persistent_store", "persistent_store", "SQLiteStore", "commit_local_effects"}
    )
    assert (
        sum(
            isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name)
            and n.func.id == "_persistent_snapshot"
            for n in ast.walk(tree)
        )
        == 1
    )
