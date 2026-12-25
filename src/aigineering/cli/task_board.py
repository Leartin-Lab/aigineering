"""Fact-projected task board commands."""

from __future__ import annotations

from pathlib import Path
from sqlite3 import Error as SQLiteError

import click

from aigineering.adapters.redis_query import QueryProjectionUnavailable
from aigineering.app.runtime_env import (
    collaboration_service,
    persistent_store,
    query_projection,
    require_collaboration,
)
from aigineering.cli._common import (
    WORKSPACE_INIT_MESSAGE,
    _output_json,
    _persistent_snapshot,
)
from aigineering.cli.task_acceptance import acceptance_guidance
from aigineering.cli._retry_result import emit_retry_error, emit_retry_success
from aigineering.cli._task_batch import (
    BatchCollection,
    collect_task_batch,
    emit_batch,
    new_batch_key_base,
    preflight_task_batch,
    validate_batch_key,
    validate_task_ids,
)
from aigineering.core.domain import load_genesis
from aigineering.core.output_satisfaction import selected_output_assets
from aigineering.protocol.wire import contract_to_dict
from aigineering.app.runtime_env import RedisSyncPending
from aigineering.app.task_ops import RetryPublicationRejected
from aigineering.local_signing import retry_local_task_result
from aigineering.task_views import (
    contract_tree_ids,
    project_task_status,
)
from aigineering.app.view_query import (
    TaskViewQueryMismatch,
    load_task_view_query_context,
)


def register_task_board_commands(task_group: click.Group) -> None:
    """Register unified board and task lifecycle commands on ``task``."""
    for command in (
        task_list,
        task_board,
        task_stats,
        task_show,
        task_result,
        task_cancel,
        task_retry,
    ):
        task_group.add_command(command)


def _snapshot_context():
    """Open one read snapshot, synchronize events, and read its index."""
    store = _persistent_snapshot()
    try:
        collaboration_service(store).sync()
        projection = query_projection(store)
        contracts = projection.get_all_contracts()
        revision = store.get_runtime_revision()
        return store, projection, contracts, revision
    except Exception:
        store.close()
        raise


def _close_context(context) -> None:
    if context is not None:
        context[0].close()


def _exact_snapshot_context():
    """Open one read snapshot, sync events, and freeze its query context."""
    store = _persistent_snapshot()
    try:
        collaboration_service(store).sync()
        return store, load_task_view_query_context(store)
    except Exception:
        store.close()
        raise


def _retry_snapshot_context():
    """Open the publication Store and freeze one read snapshot from it."""
    require_collaboration()
    store = persistent_store()
    try:
        collaboration_service(store).sync()
        return store, load_task_view_query_context(store)
    except Exception:
        store.close()
        raise


def _retry_batch_context():
    """Open one frozen read snapshot for batch retry preflight and validation."""
    require_collaboration()
    store = _persistent_snapshot()
    try:
        load_genesis(store)
        collaboration_service(store).sync()
        return load_task_view_query_context(store)
    finally:
        store.close()


def _emit_success(data, revision: int, as_json: bool) -> None:
    if as_json:
        _output_json({"ok": True, "data": data, "revision": revision})


def _emit_failure(
    message: str,
    revision: int | None,
    as_json: bool,
    *,
    code: str = "task_error",
    exit_code: int = 1,
) -> None:
    if as_json:
        _output_json(
            {
                "ok": False,
                "error": {"code": code, "message": message},
                "revision": revision,
            }
        )
        raise click.exceptions.Exit(exit_code)
    if exit_code == 2:
        raise click.UsageError(message)
    raise click.ClickException(message)


def _safe_error(prefix: str, exc: BaseException) -> str:
    """Report failure class without interpolating store/Redis exception text."""
    return f"{prefix} ({type(exc).__name__})"


def _emit_internal_error(
    message: str, exc: BaseException, revision, as_json: bool
) -> None:
    if as_json:
        _output_json(
            {
                "ok": False,
                "error": {"code": "internal_error", "message": message},
                "revision": revision,
            }
        )
        raise click.exceptions.Exit(1) from exc
    raise click.ClickException(message) from exc


def _root_id(contract, by_id: dict[str, object]) -> str:
    current = contract
    seen: set[str] = set()
    while current.parent_id and current.parent_id in by_id and current.id not in seen:
        seen.add(current.id)
        current = by_id[current.parent_id]
    return current.id


def _safe_status(
    contract, store, *, projection_context=None, query_context=None
) -> dict:
    status = project_task_status(
        contract,
        store,
        projection_context=projection_context,
        query_context=query_context,
    )
    return {
        "contract_id": contract.id,
        "name": contract.name,
        "status": status["status"],
        "terminal": status["terminal"],
        "ok": status["ok"],
        "outputs_satisfied": status["outputs_satisfied"],
        "blockers": list(status["blockers"]),
        "budget_remaining": status["budget_remaining"],
        "asserted_outputs": dict(status["outputs"]),
        "output_semantics": (
            "canonical policy-qualified output selection"
            if status["status"] == "completed"
            else "task-view asset-name assertions; not acceptance qualification"
        ),
        "recoveries": list(status["recoveries"]),
        "rejection_count": status["rejection_count"],
        "trace_event_count": status["trace_event_count"],
        "failure_details": list(status.get("failure_details", ())),
        "reported_failure_candidates_truncated": status.get(
            "reported_failure_candidates_truncated", False
        ),
    }


def _cards(store, contracts, query_context) -> list[dict]:
    by_id = {contract.id: contract for contract in contracts}
    cards = []
    for contract in sorted(contracts, key=lambda item: item.id):
        status = _safe_status(
            contract,
            store,
            projection_context=query_context.effect_projection,
            query_context=query_context,
        )
        cards.append(
            {
                "contract_id": contract.id,
                "root_contract_id": _root_id(contract, by_id),
                "parent_id": contract.parent_id,
                "name": contract.name,
                "status": status["status"],
                "terminal": status["terminal"],
                "blockers": status["blockers"],
                "budget_remaining": status["budget_remaining"],
                "outputs_satisfied": status["outputs_satisfied"],
                "recoveries": status["recoveries"],
                "failure_details": status["failure_details"],
                "reported_failure_candidates_truncated": status[
                    "reported_failure_candidates_truncated"
                ],
            }
        )
    return cards


class _UnknownRoot(LookupError):
    """The requested root is absent from the query snapshot."""


def _select_cards(cards, contracts, *, statuses, root_id):
    if root_id is not None and not any(
        contract.id == root_id for contract in contracts
    ):
        raise _UnknownRoot(f"Contract {root_id!r} does not exist")
    selected = cards
    if statuses:
        selected = [item for item in selected if item["status"] in statuses]
    if root_id is not None:
        selected_ids = contract_tree_ids(contracts, root_id)
        selected = [item for item in selected if item["contract_id"] in selected_ids]
    return selected


def _fetch_cards(store, projection, contracts, revision: int) -> list[dict]:
    """Project the full board from one revision-bearing fact snapshot."""
    query_context = load_task_view_query_context(store)
    if query_context.revision != revision:
        raise TaskViewQueryMismatch("task board revision changed during query setup")
    source_contracts = {item.id: item for item in query_context.contracts}
    supplied_contracts = {item.id: item for item in contracts}
    if (
        len(supplied_contracts) != len(contracts)
        or supplied_contracts != source_contracts
    ):
        raise TaskViewQueryMismatch(
            "task board Contract index differs from its snapshot"
        )
    # ``contracts`` is the already-read query index from _snapshot_context.
    # Compare complete values without another index lookup or order assumption.
    del projection
    return _cards(store, contracts, query_context)


def _read_failure(exc, revision, as_json, *, result=False):
    if isinstance(exc, FileNotFoundError) and revision is None:
        _emit_failure(
            WORKSPACE_INIT_MESSAGE, None, as_json, code="workspace_uninitialized"
        )
    code = "result_unavailable" if result else "query_unavailable"
    if isinstance(exc, QueryProjectionUnavailable):
        code = "redis_unavailable"
    label = "Task result unavailable" if result else "Task query unavailable"
    _emit_failure(_safe_error(label, exc), revision, as_json, code=code)


def _query_cards(*, as_json, statuses=(), root_id=None):
    """Open, project, select, and close one revision-bound task query."""
    context = None
    try:
        context = _snapshot_context()
        store, projection, contracts, revision = context
        cards = _fetch_cards(store, projection, contracts, revision)
        selected = _select_cards(cards, contracts, statuses=statuses, root_id=root_id)
        return cards, selected, revision
    except _UnknownRoot as exc:
        _emit_failure(str(exc), context[3], as_json, code="not_found")
    except click.exceptions.Exit:
        raise
    except (OSError, RuntimeError, ValueError, SQLiteError, LookupError) as exc:
        _read_failure(exc, context[3] if context else None, as_json)
    finally:
        _close_context(context)


root_option = click.option(
    "--root",
    "root_id",
    default=None,
    help="Exact root Contract ID; include its descendants.",
)


@click.command("list")
@click.option(
    "--status",
    "statuses",
    multiple=True,
    type=click.Choice(
        (
            "ready",
            "blocked",
            "blocked_capability",
            "blocked_delegation",
            "claimed",
            "submitted",
            "expanded",
            "completed",
            "failed",
            "cancelled",
            "unreachable",
            "stalled",
        )
    ),
    help="Filter by projected status (repeatable).",
)
@root_option
@click.option(
    "--limit", type=click.IntRange(min=1, max=1000), default=50, show_default=True
)
@click.option("--json", "as_json", is_flag=True, help="Output a JSON envelope.")
def task_list(
    statuses: tuple[str, ...],
    root_id: str | None,
    limit: int,
    as_json: bool,
) -> None:
    """List task summaries from the query index and committed task facts."""
    cards, matching, revision = _query_cards(
        as_json=as_json, statuses=statuses, root_id=root_id
    )
    selected = matching[:limit]
    if as_json:
        _emit_success(
            {
                "tasks": selected,
                "total": len(cards),
                "matching_total": len(matching),
                "limit": limit,
                "has_more": len(matching) > len(selected),
            },
            revision,
            True,
        )
    elif not selected:
        click.echo("No tasks found.")
    else:
        for item in selected:
            click.echo(
                f"{item['contract_id']}  {item['status']:<20} "
                f"{item['name']}  budget={item['budget_remaining']}"
            )
        if len(matching) > len(selected):
            click.echo(f"Showing {len(selected)} of {len(matching)} matching tasks.")


@click.command("board")
@root_option
@click.option("--json", "as_json", is_flag=True, help="Output a JSON envelope.")
def task_board(root_id: str | None, as_json: bool) -> None:
    """Show a Kanban-style grouping of projected task states."""
    _cards_result, selected, revision = _query_cards(as_json=as_json, root_id=root_id)
    columns: dict[str, list[dict]] = {}
    for item in selected:
        columns.setdefault(item["status"], []).append(item)
    data = {"columns": dict(sorted(columns.items())), "total": len(selected)}
    if as_json:
        _emit_success(data, revision, True)
        return
    for status, rows in sorted(columns.items()):
        click.echo(f"{status} ({len(rows)})")
        for row in rows:
            click.echo(f"  {row['contract_id']}  {row['name']}")


@click.command("stats")
@click.option("--json", "as_json", is_flag=True, help="Output a JSON envelope.")
def task_stats(as_json: bool) -> None:
    """Count tasks by projected status."""
    cards, _selected, revision = _query_cards(as_json=as_json)
    counts: dict[str, int] = {}
    for item in cards:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    data = {"total": len(cards), "by_status": dict(sorted(counts.items()))}
    if as_json:
        _emit_success(data, revision, True)
    else:
        click.echo(f"tasks: {len(cards)}")
        for status, count in sorted(counts.items()):
            click.echo(f"{status:<24} {count}")


@click.command("show")
@click.argument("contract_id")
@click.option("--json", "as_json", is_flag=True, help="Output a JSON envelope.")
def task_show(contract_id: str, as_json: bool) -> None:
    """Show task projection, Contract fields, children, and recovery IDs."""
    context = None
    revision = None
    try:
        context = _exact_snapshot_context()
        store, query_context = context
        revision = query_context.revision
        contract = query_context.get_contract(contract_id)
        if contract is None:
            _emit_failure(
                f"Contract {contract_id!r} does not exist",
                revision,
                as_json,
                code="not_found",
            )
        status = _safe_status(
            contract,
            store,
            projection_context=query_context.effect_projection,
            query_context=query_context,
        )
        data = {
            "task": status,
            "contract": {
                "contract_id": contract.id,
                "parent_id": contract.parent_id,
                "origin": contract.origin,
                "name": contract.name,
                "description": contract.description,
                "inputs": list(contract.inputs),
                "outputs": list(contract.outputs),
                "activation": contract.activation,
                "budget": contract.budget,
                "tool_scope": list(contract.tool_scope),
                "labels": list(contract.labels),
                "worker_capabilities": list(contract.worker_capabilities),
                "worker_pools": list(contract.worker_pools),
                "delegation_capabilities": list(contract.delegation_capabilities),
                "delegation_pools": list(contract.delegation_pools),
            },
            "children": sorted(
                item.id for item in query_context.get_child_contracts(contract.id)
            ),
            "recovery_contract_ids": status["recoveries"],
        }
    except click.exceptions.Exit:
        raise
    except (OSError, RuntimeError, ValueError, SQLiteError, LookupError) as exc:
        _read_failure(exc, revision, as_json)
    finally:
        _close_context(context)
    if as_json:
        _emit_success(data, revision, True)
    else:
        click.echo(f"{contract.id}  {status['status']}  {contract.name}")
        click.echo(f"parent: {contract.parent_id or '-'}")
        click.echo(f"inputs: {list(contract.inputs)}")
        click.echo(f"outputs: {list(contract.outputs)}")
        click.echo(f"activation: {contract.activation or '-'}")
        click.echo(
            f"budget: {contract.budget} (remaining {status['budget_remaining']})"
        )
        click.echo(f"blockers: {status['blockers']}")
        click.echo(f"children: {data['children']}")
        click.echo(f"recoveries: {data['recovery_contract_ids']}")


def _qualified_outputs(
    contract, query_context, *, output_names: tuple[str, ...] = ()
) -> list[dict]:
    satisfied = selected_output_assets(contract, query_context)
    if not set(contract.outputs).issubset(satisfied):
        raise ValueError("task outputs are not all committed and policy-qualified")
    selected: list[dict] = []
    for output_name in contract.outputs:
        if output_names and output_name not in output_names:
            continue
        asset = satisfied[output_name]
        if (
            asset.disclosure_view != "original"
            or asset.tombstoned
            or not asset.promptable
        ):
            raise ValueError(f"output {output_name!r} has no exportable original Asset")
        selected.append(
            {
                "name": output_name,
                "asset_id": asset.id,
                "content_type": asset.content_type,
                "origin": asset.origin,
                "created_by": asset.created_by,
                "content_bytes": len(asset.content.encode("utf-8")),
                "content_hash": asset.content_hash,
                "_content": asset.content,
            }
        )
    return selected


@click.command("result")
@click.argument("contract_id")
@click.option(
    "--output",
    "output_names",
    multiple=True,
    help="Select a declared output name (repeatable).",
)
@click.option(
    "--to",
    "destination",
    type=click.Path(path_type=Path),
    default=None,
    help="Write one selected output without overwriting a file.",
)
@click.option("--json", "as_json", is_flag=True, help="Output a JSON envelope.")
def task_result(
    contract_id: str,
    output_names: tuple[str, ...],
    destination: Path | None,
    as_json: bool,
) -> None:
    """Inspect or export outputs after projected completion and policy qualification."""
    context = None
    revision = None
    try:
        context = _exact_snapshot_context()
        store, query_context = context
        revision = query_context.revision
        contract = query_context.get_contract(contract_id)
        if contract is None:
            _emit_failure(
                f"Contract {contract_id!r} does not exist",
                revision,
                as_json,
                code="not_found",
            )
        if not contract.outputs:
            _emit_failure(
                "task declares no business outputs",
                revision,
                as_json,
                code="no_outputs",
            )
        status = project_task_status(
            contract,
            store,
            check_integrity=True,
            projection_context=query_context.effect_projection,
            query_context=query_context,
        )
        if not status.get("integrity", {}).get("consistent", False):
            _emit_failure(
                "task fact and view integrity check failed",
                revision,
                as_json,
                code="integrity_failed",
            )
        if status["status"] != "completed" or not status["outputs_satisfied"]:
            _emit_failure(
                acceptance_guidance(status)
                or "task is not completed with all declared outputs satisfied",
                revision,
                as_json,
                code="not_completed",
            )
        if output_names and (
            len(set(output_names)) != len(output_names)
            or not set(output_names) <= set(contract.outputs)
        ):
            _emit_failure(
                "--output must name each selected declared output at most once",
                revision,
                as_json,
                code="invalid_output",
                exit_code=2,
            )
        selected = _qualified_outputs(
            contract, query_context, output_names=output_names
        )
        if destination is not None and len(selected) != 1:
            _emit_failure(
                "--to requires exactly one selected output; use --output NAME",
                revision,
                as_json,
                code="invalid_output",
                exit_code=2,
            )
        written = None
        if destination is not None:
            content = selected[0]["_content"]
            try:
                with destination.open("xb") as stream:
                    stream.write(content.encode("utf-8"))
            except FileExistsError:
                _emit_failure(
                    f"output path already exists: {destination}",
                    revision,
                    as_json,
                    code="output_exists",
                )
            except OSError:
                _emit_failure(
                    "could not write output file",
                    revision,
                    as_json,
                    code="output_write_failed",
                )
            written = str(destination)
        metadata = [
            {key: value for key, value in item.items() if key != "_content"}
            for item in selected
        ]
        data = {
            "contract_id": contract.id,
            "status": status["status"],
            "outputs": metadata,
            "written_path": written,
        }
    except click.exceptions.Exit:
        raise
    except (OSError, RuntimeError, ValueError, SQLiteError, LookupError) as exc:
        _read_failure(exc, revision, as_json, result=True)
    finally:
        _close_context(context)
    if as_json:
        _emit_success(data, revision, True)
    else:
        for item in metadata:
            click.echo(
                f"{item['name']}  {item['asset_id']}  {item['content_bytes']} bytes"
            )
        if written:
            click.echo(f"Wrote output to {written}")


@click.command("cancel")
@click.argument("contract_ids", nargs=-1, required=True)
@click.option("--reason", required=True, help="Stable operator cancellation reason.")
@click.option(
    "--idempotency-key", default=None, help="Candidate replay key or bulk base key."
)
@click.option("--json", "as_json", is_flag=True, help="Output a JSON envelope.")
def task_cancel(
    contract_ids: tuple[str, ...],
    reason: str,
    idempotency_key: str | None,
    as_json: bool,
) -> None:
    """Cancel unfinished tasks by publishing signed Candidates."""
    from aigineering.cli._common import _persistent_store
    from aigineering.app.task_ops import CancelPublicationRejected
    from aigineering.local_signing import publish_task_cancel

    try:
        ids = validate_task_ids(contract_ids)
        if not reason.strip():
            raise ValueError("--reason must not be empty or whitespace")
        reason.encode("utf-8", errors="strict")
        validate_batch_key(idempotency_key)
    except ValueError as exc:
        _emit_failure(
            str(exc),
            None,
            as_json,
            code="invalid_reason" if not reason.strip() else "invalid_input",
            exit_code=2,
        )
    if len(ids) == 1:
        store = persistent_store()
        revision = None
        try:
            collaboration_service(store).sync()
            data, revision = publish_task_cancel(
                store, ids[0], reason, idempotency_key=idempotency_key
            )
        except LookupError as exc:
            if type(exc) is LookupError:
                _emit_failure(str(exc), revision, as_json, code="not_found")
            _emit_internal_error(
                _safe_error("Task cancellation failed", exc), exc, revision, as_json
            )
        except CancelPublicationRejected as exc:
            if as_json:
                _output_json(
                    {
                        "ok": False,
                        "error": {
                            "code": "cancel_rejected",
                            "message": str(exc),
                        },
                        "candidate_accepted": False,
                        "facts_retained": True,
                        "data": exc.data,
                        "revision": exc.revision,
                    }
                )
                raise click.exceptions.Exit(1) from exc
            raise click.ClickException(
                _cancel_rejection_human_message(exc.data, str(exc))
            ) from exc
        except ValueError as exc:
            _emit_internal_error(
                _safe_error("Task cancellation failed", exc), exc, revision, as_json
            )
        except RedisSyncPending as exc:
            if as_json:
                has_operation_result = exc.decision is not None or exc.data is not None
                if not has_operation_result:
                    _output_json(
                        {
                            "ok": False,
                            "error": {
                                "code": "redis_sync_pending",
                                "message": (
                                    "Redis synchronization failed before "
                                    "cancellation "
                                    "publication; no operation was attempted."
                                ),
                                "facts_retained": False,
                            },
                        }
                    )
                    raise click.exceptions.Exit(1) from exc
                operation_revision = exc.revision
                if type(operation_revision) is not int:
                    operation_revision = store.get_runtime_revision()
                _output_json(
                    {
                        "ok": False,
                        "error": {
                            "code": "redis_sync_pending",
                            "message": str(exc),
                            "facts_retained": True,
                            "candidate_accepted": exc.accepted,
                        },
                        "data": exc.data,
                        "revision": operation_revision,
                    }
                )
                raise click.exceptions.Exit(1) from exc
            message = str(exc)
            if exc.decision is None and exc.data is None:
                message = (
                    "Redis synchronization failed before cancellation "
                    "publication; "
                    "no operation was attempted."
                )
            if exc.accepted is False:
                message = _cancel_rejection_human_message(exc.data, message)
            raise click.ClickException(message) from exc
        except QueryProjectionUnavailable:
            raise
        except Exception as exc:
            _emit_internal_error(
                _safe_error("Task cancellation failed", exc), exc, revision, as_json
            )
        finally:
            store.close()
        if as_json:
            _emit_success(data, revision, True)
        else:
            click.echo(f"Task cancelled: {ids[0]} ({reason.strip()})")
        return
    base = idempotency_key or new_batch_key_base("cancel")
    try:
        preflight_task_batch(_persistent_snapshot)
    except QueryProjectionUnavailable as exc:
        _emit_failure(
            _safe_error("Task batch preflight failed", exc),
            None,
            as_json,
            code="redis_unavailable",
        )
    except FileNotFoundError:
        _emit_failure(
            WORKSPACE_INIT_MESSAGE,
            None,
            as_json,
            code="workspace_uninitialized",
        )
    except Exception as exc:
        _emit_internal_error(
            _safe_error("Task batch preflight failed", exc), exc, None, as_json
        )

    def invoke(contract_id, key):
        store = _persistent_store()
        try:
            return publish_task_cancel(store, contract_id, reason, idempotency_key=key)
        finally:
            store.close()

    collection = collect_task_batch(
        ids,
        action="cancel",
        batch_key_base=base,
        invoke=invoke,
        expected_rejection_types=(CancelPublicationRejected,),
        rejection_result=lambda exc: (exc.data, exc.revision),
        include_operation_revision=True,
    )
    emit_batch(collection, as_json=as_json, emit_json=_output_json)


def _cancel_rejection_human_message(data: object, message: str) -> str:
    """Add a verified durable rejection reference to human cancellation errors."""
    if not isinstance(data, dict):
        return message
    record_id = data.get("rejection_record_id")
    if (
        isinstance(record_id, str)
        and len(record_id) == len("record:") + 64
        and record_id.startswith("record:")
        and all(character in "0123456789abcdef" for character in record_id[7:])
    ):
        return f"{message} (rejection audit record {record_id})"
    return message


_RETRY_SNAPSHOT_CONFLICT_MESSAGE = (
    "Task retry snapshot unavailable (TaskViewQueryMismatch)"
)


class _RetrySnapshotConflict(Exception):
    """One batch retry target no longer matches its frozen snapshot row."""

    def __init__(self, revision: int):
        super().__init__(_RETRY_SNAPSHOT_CONFLICT_MESSAGE)
        self.revision = revision


def _retry_contract_matches(live, frozen) -> bool:
    """Compare complete serialized Contract values, not object identity."""
    return contract_to_dict(live) == contract_to_dict(frozen)


def _retry_batch_rejection_result(exc):
    """Map expected batch rejection types to the shared per-item row shape."""
    if isinstance(exc, _RetrySnapshotConflict):
        return None, exc.revision
    return exc.data, exc.revision


def _is_retry_snapshot_conflict_row(row) -> bool:
    """Recognize only the placeholder row emitted for a snapshot conflict."""
    if not isinstance(row, dict):
        return False
    if row.get("ok") is not False or row.get("outcome") != "rejected":
        return False
    if row.get("candidate_accepted") is not None:
        return False
    if row.get("command_attempted") is not False:
        return False
    missing_conflict_keys = (
        "data" not in row
        and "facts_retained" not in row
        and "fact_ids" not in row
        and "candidate_id" not in row
        and "idempotency_key" not in row
        and "relay_pending" not in row
    )
    if not missing_conflict_keys:
        return False
    error = row.get("error")
    return (
        isinstance(error, dict)
        and error.get("code") == "rejected"
        and error.get("message") == _RETRY_SNAPSHOT_CONFLICT_MESSAGE
    )


def _normalize_retry_batch_collection(
    collection: BatchCollection, revision: int
) -> BatchCollection:
    """Rewrite conflict placeholders and recompute exact batch counts."""
    results = []
    normalized = False
    for row in collection.data.get("results", ()):
        if _is_retry_snapshot_conflict_row(row):
            normalized = True
            results.append(
                {
                    "contract_id": row["contract_id"],
                    "ok": False,
                    "outcome": "not_attempted",
                    "candidate_accepted": None,
                    "command_attempted": False,
                    "error": {
                        "code": "query_unavailable",
                        "message": _RETRY_SNAPSHOT_CONFLICT_MESSAGE,
                    },
                    "revision": revision,
                }
            )
        else:
            results.append(row)
    if not normalized:
        return collection
    succeeded = sum(row.get("outcome") == "accepted" for row in results)
    pending = sum(row.get("outcome") == "redis_sync_pending" for row in results)
    unknown = sum(row.get("outcome") == "outcome_unknown" for row in results)
    not_attempted = sum(row.get("outcome") == "not_attempted" for row in results)
    data = dict(collection.data)
    data.update(
        results=results,
        success_count=succeeded,
        failed_count=len(results) - succeeded,
        pending_count=pending,
        unknown_count=unknown,
        not_attempted_count=not_attempted,
    )
    return BatchCollection(data, collection.revision, collection.unexpected)


@click.command("retry")
@click.argument("contract_ids", nargs=-1, required=True)
@click.option("--json", "as_json", is_flag=True, help="Output a JSON envelope.")
def task_retry(contract_ids: tuple[str, ...], as_json: bool) -> None:
    """Publish a signed security-equivalent retry Contract."""
    if len(contract_ids) > 1:
        _task_retry_batch(contract_ids, as_json)
        return
    contract_id = contract_ids[0]
    store = None
    query_context = None
    try:
        store, query_context = _retry_snapshot_context()
        frozen = query_context.get_contract(contract_id)
        if frozen is None:
            raise LookupError(f"Contract {contract_id!r} does not exist")
        if store.get_runtime_revision() != query_context.revision:
            raise TaskViewQueryMismatch(
                "retry Store revision changed since the frozen snapshot"
            )
        live = store.get_contract(contract_id)
        if live is None:
            raise LookupError(f"Contract '{contract_id}' not found")
        if not _retry_contract_matches(live, frozen):
            raise TaskViewQueryMismatch(
                "retry target Contract differs from frozen snapshot"
            )
        data, revision = retry_local_task_result(
            store, contract_id, frozen_contract=frozen
        )
    except TaskViewQueryMismatch as exc:
        _emit_failure(
            _safe_error("Task retry snapshot unavailable", exc),
            query_context.revision if query_context is not None else None,
            as_json,
            code="query_unavailable",
        )
    except Exception as exc:
        emit_retry_error(exc, as_json=as_json)
    finally:
        if store is not None:
            store.close()
    emit_retry_success(data, revision, as_json=as_json)


def _task_retry_batch(contract_ids: tuple[str, ...], as_json: bool) -> None:
    try:
        ids = validate_task_ids(contract_ids)
    except ValueError as exc:
        _emit_failure(str(exc), None, as_json, code="invalid_input")
        return
    correlation_id = new_batch_key_base("retry-correlation")
    try:
        query_context = _retry_batch_context()
    except FileNotFoundError:
        _emit_failure(
            "Initialize this workspace before retrying tasks.",
            None,
            as_json,
            code="workspace_not_initialized",
        )
    except (click.ClickException, click.exceptions.Exit):
        raise
    except (RedisSyncPending, QueryProjectionUnavailable):
        _emit_failure(
            "Required Redis collaboration is unavailable.",
            None,
            as_json,
            code="redis_unavailable",
        )
    except Exception as exc:
        _emit_internal_error(
            _safe_error("Task batch preflight failed", exc), exc, None, as_json
        )
    publication_store = None
    try:
        try:
            publication_store = persistent_store()
            if publication_store.get_runtime_revision() != query_context.revision:
                raise TaskViewQueryMismatch(
                    "retry Store revision changed since the frozen snapshot"
                )
        except TaskViewQueryMismatch as exc:
            _emit_failure(
                _safe_error("Task retry snapshot unavailable", exc),
                query_context.revision,
                as_json,
                code="query_unavailable",
            )
        except FileNotFoundError:
            _emit_failure(
                "Initialize this workspace before retrying tasks.",
                None,
                as_json,
                code="workspace_not_initialized",
            )
        except (RedisSyncPending, QueryProjectionUnavailable):
            _emit_failure(
                "Required Redis collaboration is unavailable.",
                None,
                as_json,
                code="redis_unavailable",
            )
        except Exception as exc:
            _emit_internal_error(
                _safe_error("Task batch preflight failed", exc), exc, None, as_json
            )

        def invoke(contract_id: str, _key: str | None) -> tuple[dict, int]:
            frozen = query_context.get_contract(contract_id)
            if frozen is None:
                raise LookupError(f"Contract {contract_id!r} does not exist")
            live = publication_store.get_contract(contract_id)
            if live is None:
                raise LookupError(f"Contract '{contract_id}' not found")
            try:
                if not _retry_contract_matches(live, frozen):
                    raise TaskViewQueryMismatch(
                        "retry target Contract differs from frozen snapshot"
                    )
                return retry_local_task_result(
                    publication_store, contract_id, frozen_contract=frozen
                )
            except TaskViewQueryMismatch as exc:
                raise _RetrySnapshotConflict(query_context.revision) from exc

        collection = collect_task_batch(
            ids,
            action="retry",
            batch_key_base=correlation_id,
            key_for_target=lambda _contract_id: None,
            invoke=invoke,
            expected_rejection_types=(
                RetryPublicationRejected,
                _RetrySnapshotConflict,
            ),
            rejection_result=_retry_batch_rejection_result,
            include_operation_revision=True,
            batch_field="batch_correlation_id",
        )
    finally:
        if publication_store is not None:
            publication_store.close()
    collection = _normalize_retry_batch_collection(collection, query_context.revision)
    emit_batch(collection, as_json=as_json, emit_json=_output_json)


# Bulk retry validates the entire target set before required Redis access.
# The single- and multi-target callback branches preflight explicitly.
task_retry.callback._redis_protected = True
