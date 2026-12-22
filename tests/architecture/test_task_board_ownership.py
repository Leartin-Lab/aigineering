"""The task board owns views and delegates all writes to signed Candidates."""

import ast
from pathlib import Path


SOURCE = Path(__file__).parents[2] / "src/aigineering/cli/task_board.py"
PUBLICATION = Path(__file__).parents[2] / "src/aigineering/task_publication.py"
QUERY = Path(__file__).parents[2] / "src/aigineering/task_view_query.py"
VIEWS = Path(__file__).parents[2] / "src/aigineering/task_views.py"


def _imports(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            yield node.module or ""


def _function(tree, name):
    return next(
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == name
    )


def test_task_board_reads_shared_views_without_owning_runtime_or_storage():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    imports = tuple(_imports(tree))
    assert "aigineering.task_views" in imports
    assert "aigineering.application" in imports
    assert not any(
        token in module
        for module in imports
        for token in (
            "sqlite_store",
            "local_fleet",
            "worker_host",
            "scheduler",
            "queue",
        )
    )
    assert "aigineering.core.sqlite_store" not in imports

    for name in ("task_list", "task_board", "task_stats", "task_show", "task_result"):
        source = ast.unparse(_function(tree, name))
        assert "commit_local_effect" not in source
        assert "publish_effect" not in source


def test_mutating_commands_only_submit_canonical_candidate_effects():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    cancel = ast.unparse(_function(tree, "task_cancel"))
    retry = ast.unparse(_function(tree, "task_retry"))
    assert "publish_task_cancel" in cancel
    assert "contract_cancellation_effect" not in cancel
    assert "retry_local_task_result" in retry
    assert "commit_local_effect" not in retry
    assert "contract_declaration_effect" not in retry
    assert "reset" not in cancel.lower()
    assert "reset" not in retry.lower()

    publication_tree = ast.parse(PUBLICATION.read_text(encoding="utf-8"))
    shared_retry = ast.unparse(
        _function(publication_tree, "_retry_local_task_operation")
    )
    assert "commit_local_effect" in shared_retry
    assert "retry:{original.id}:{proposed.id}" in shared_retry
    shared_cancel = ast.unparse(_function(publication_tree, "publish_task_cancel"))
    assert "commit_local_effects" in shared_cancel
    assert "contract_cancellation_effect" in shared_cancel


def test_aggregate_task_views_reuse_one_explicit_read_snapshot():
    board_tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    fetch = ast.unparse(_function(board_tree, "_fetch_cards"))
    assert "load_task_view_query_context" in fetch
    assert "load_effect_projection_context" not in fetch
    assert "query_context.revision != revision" in fetch
    assert "supplied_contracts != source_contracts" in fetch
    assert "projection.get_all_contracts()" not in fetch

    query_tree = ast.parse(QUERY.read_text(encoding="utf-8"))
    query_imports = tuple(_imports(query_tree))
    assert not any("sqlite_store" in module for module in query_imports)
    assert not any("StoreProtocol" in module for module in query_imports)
    assert not any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "__getattr__"
        for node in query_tree.body
    )
    query_source = QUERY.read_text(encoding="utf-8")
    assert "store.scan_runtime_records()" in query_source
    assert "enumerate(" not in query_source
    assert "runtime_records=runtime_records" in query_source

    views_tree = ast.parse(VIEWS.read_text(encoding="utf-8"))
    status = ast.unparse(_function(views_tree, "project_task_status"))
    assert status.index("require_operational_store(store)") < status.index(
        "query_context.require_match"
    )
    assert "check_store_integrity(original_store)" in status
    assert "_failure_details(contract, store, states, get_children)" in status
    assert (
        "_descendant_failure_risks(contract, store, states, get_children, recovery_map, projection_context)"
        in status
    )
    for helper in ("_failure_details", "_descendant_failure_risks"):
        body = ast.unparse(_function(views_tree, helper))
        assert ".contract_view(" not in body and ".get_all_contracts(" not in body
    descendant_risks = ast.unparse(_function(views_tree, "_descendant_failure_risks"))
    assert (
        "_submitted_independent_output_assets(child, store, projection_context)"
        in descendant_risks
    )


def test_exact_task_reads_and_retry_share_one_frozen_sqlite_query_context():
    source_text = SOURCE.read_text(encoding="utf-8")
    tree = ast.parse(source_text)

    for helper in (
        "_exact_snapshot_context",
        "_retry_snapshot_context",
        "_retry_batch_context",
    ):
        body = ast.unparse(_function(tree, helper))
        assert "load_task_view_query_context(store)" in body
        assert "query_projection" not in body

    show = ast.unparse(_function(tree, "task_show"))
    assert "_exact_snapshot_context" in show
    assert "projection_context=query_context.effect_projection" in show
    assert "query_context=query_context" in show
    assert "get_child_contracts" in show
    assert "query_projection" not in show
    assert "projection.get_all_contracts" not in show

    result = ast.unparse(_function(tree, "task_result"))
    assert "_exact_snapshot_context" in result
    assert "check_integrity=True" in result
    assert "projection_context=query_context.effect_projection" in result
    assert "query_context=query_context" in result
    assert "_qualified_outputs(contract, query_context" in result
    assert "query_projection" not in result
    assert "projection.get_all_contracts" not in result

    qualified = ast.unparse(_function(tree, "_qualified_outputs"))
    assert "selected_output_assets(contract, query_context)" in qualified

    retry = ast.unparse(_function(tree, "task_retry"))
    assert "_retry_snapshot_context" in retry
    assert "retry_local_task_result" in retry
    assert "query_context.get_contract(contract_id)" in retry
    assert "get_runtime_revision() != query_context.revision" in retry
    assert "query_projection" not in retry
    assert "projection.get_contract" not in retry

    batch = ast.unparse(_function(tree, "_task_retry_batch"))
    assert "_retry_batch_context" in batch
    assert "query_context.get_contract(contract_id)" in batch
    assert "retry_local_task_result" in batch
    assert "query_projection" not in batch
    assert "preflight_task_batch" not in batch
    assert "task_retry.callback._redis_protected = True" in source_text
