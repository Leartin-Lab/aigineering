"""The task board owns views and delegates all writes to signed Candidates."""

import ast
from pathlib import Path


SOURCE = Path(__file__).parents[2] / "src/aigineering/cli/task_board.py"
PUBLICATION = Path(__file__).parents[2] / "src/aigineering/app/operations.py"
QUERY = Path(__file__).parents[2] / "src/aigineering/app/view_query.py"
LOCAL_SIGNING = Path(__file__).parents[2] / "src/aigineering/local_signing.py"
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
    assert "aigineering.app.runtime_env" in imports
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
    shared_retry = ast.unparse(_function(publication_tree, "run_retry_task_operation"))
    assert "commit_effect" in shared_retry
    assert "retry:{original.id}:{proposed.id}" in shared_retry
    shared_cancel = ast.unparse(
        _function(publication_tree, "run_task_cancel_operation")
    )
    assert "commit_effects" in shared_cancel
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
    assert "query_context.get_contract(contract_id)" in retry
    assert "get_runtime_revision() != query_context.revision" in retry
    assert "store.get_contract(contract_id)" in retry
    assert "_retry_contract_matches(live, frozen)" in retry
    assert (
        "retry_local_task_result(store, contract_id, frozen_contract=frozen)" in retry
    )
    assert "query_projection" not in retry
    assert "projection.get_contract" not in retry

    batch = ast.unparse(_function(tree, "_task_retry_batch"))
    assert "_retry_batch_context" in batch
    assert "query_context.get_contract(contract_id)" in batch
    assert "publication_store.get_contract(contract_id)" in batch
    assert "_retry_contract_matches(live, frozen)" in batch
    assert (
        "retry_local_task_result(publication_store, contract_id, frozen_contract=frozen)"
        in batch
    )
    assert "publication_store = persistent_store()" in batch
    assert "RetryPublicationRejected" in batch
    assert "_RetrySnapshotConflict" in batch
    assert "_normalize_retry_batch_collection" in batch
    assert "BatchCollection" in ast.unparse(tree)
    assert "query_projection" not in batch
    assert "preflight_task_batch" not in batch
    assert "task_retry.callback._redis_protected = True" in source_text
    assert "validate_task_ids(contract_ids)" in batch
    assert batch.index("validate_task_ids(contract_ids)") < batch.index(
        "_retry_batch_context()"
    )

    matches = ast.unparse(_function(tree, "_retry_contract_matches"))
    assert "contract_to_dict(live) == contract_to_dict(frozen)" in matches

    conflict_row = ast.unparse(_function(tree, "_is_retry_snapshot_conflict_row"))
    assert '"data" not in row' in source_text
    assert "error.get('code') == 'rejected'" in conflict_row
    assert "_RETRY_SNAPSHOT_CONFLICT_MESSAGE" in conflict_row
    assert "class _RetrySnapshotConflict(Exception):" in source_text
    assert "Task retry snapshot unavailable (TaskViewQueryMismatch)" in source_text

    normalize = ast.unparse(_function(tree, "_normalize_retry_batch_collection"))
    assert "Task retry snapshot unavailable (TaskViewQueryMismatch)" in source_text
    assert "not_attempted" in normalize
    assert "query_unavailable" in normalize
    assert "'revision': revision" in normalize
    assert "success_count=succeeded" in normalize
    assert "failed_count=len(results) - succeeded" in normalize
    assert "not_attempted_count=not_attempted" in normalize
    assert (
        "BatchCollection(data, collection.revision, collection.unexpected)" in normalize
    )
    assert "__getattr__" not in source_text
    assert "StoreProtocol" not in source_text


def test_retry_frozen_contract_arguments_are_keyword_only_and_service_owned():
    publication_text = PUBLICATION.read_text(encoding="utf-8")
    tree = ast.parse(publication_text)
    signing_tree = ast.parse(LOCAL_SIGNING.read_text(encoding="utf-8"))
    result_fn = _function(signing_tree, "retry_local_task_result")
    operation_fn = _function(tree, "run_retry_task_operation")

    for function in (result_fn, operation_fn):
        positional = [
            arg.arg for arg in (*function.args.posonlyargs, *function.args.args)
        ]
        assert "frozen_contract" not in positional
        keyword_names = [arg.arg for arg in function.args.kwonlyargs]
        assert "frozen_contract" in keyword_names
        frozen_index = keyword_names.index("frozen_contract")
        frozen_arg = function.args.kwonlyargs[frozen_index]
        assert ast.unparse(frozen_arg.annotation) == "Contract | None"
        assert ast.unparse(function.args.kw_defaults[frozen_index]) == "None"

    result_source = ast.unparse(result_fn)
    assert "run_retry_task_operation(" in result_source
    assert "frozen_contract=frozen_contract" in result_source

    operation_source = ast.unparse(operation_fn)
    assert "if frozen_contract is None:" in operation_source
    assert "original = store.get_contract(contract_id)" in operation_source
    assert "if frozen_contract.id != contract_id:" in operation_source
    assert "frozen contract ID does not match target contract_id" in operation_source
    assert "original = frozen_contract" in operation_source
    assert "proposed = retry_contract(original)" in operation_source
    assert "key = f'retry:{original.id}:{proposed.id}'" in operation_source
    assert "effect = contract_declaration_effect(proposed)" in operation_source
    assert "causal_parents=(original.id,)" in operation_source

    live_lookup_branch = operation_fn.body[1]
    assert isinstance(live_lookup_branch, ast.If)
    assert ast.unparse(live_lookup_branch.test) == "frozen_contract is None"
    assert "store.get_contract(contract_id)" in ast.unparse(live_lookup_branch.body)
    assert "store.get_contract" not in ast.unparse(live_lookup_branch.orelse)
    get_contract_calls = [
        node
        for node in ast.walk(operation_fn)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get_contract"
    ]
    assert len(get_contract_calls) == 1

    collector_text = (
        Path(__file__).parents[2] / "src/aigineering/cli/_task_batch.py"
    ).read_text(encoding="utf-8")
    assert "_RetrySnapshotConflict" not in collector_text
    assert "Task retry snapshot unavailable" not in collector_text
    assert "query_unavailable" not in collector_text
