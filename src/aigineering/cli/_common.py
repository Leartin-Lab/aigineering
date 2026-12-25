"""Shared utility functions for the aig CLI (internal module)."""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import click

from aigineering.core.control_plane import build_control_plane_asset
from aigineering.core.ids import contract_from_fields
from aigineering.core.session import runtime_record_contract_references
from aigineering.app.runtime_env import (
    persistent_store,
    query_projection,
    validate_worker_id,
)
from aigineering.core.session import SessionStore, session_trace_path
from aigineering.cli._candidate import commit_local_effects, require_accepted
from aigineering.local_identity import ensure_local_domain
from aigineering.core.store import StoreProtocol
from aigineering.core.sqlite_store import SQLiteStore
from aigineering.core.store import require_operational_store
from aigineering.core.trace import (
    JsonLTraceStore,
    TraceStoreProtocol,
)
from aigineering.agent.mock import MockWorker
from aigineering.protocol.effect_builders import (
    asset_proposal_effect,
    contract_declaration_effect,
)
from aigineering.protocol.types import Asset, Contract, TraceEntry
from aigineering.protocol.wire import trace_entry_from_dict
from aigineering.task_views import read_contract_tree

json_output_option = click.option(
    "--json",
    "json_output",
    is_flag=True,
    default=False,
    help="Output machine-readable JSON instead of human-readable text.",
)


_QUICK_INPUT_MAX_BYTES = 1_048_576
_QUICK_INPUT_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.:-]*\Z")


def _load_quick_goal_inputs(
    goal: str, input_specs: tuple[str, ...], run_key: str
) -> tuple[list[Asset], str]:
    """Read and validate all goal inputs before the caller opens a Store."""
    sources: list[tuple[str, str]] = [("goal", goal)]
    seen: set[str] = set()
    for spec in input_specs:
        source_name, separator, raw_path = spec.partition("=")
        if not separator or not source_name or not raw_path:
            raise click.BadParameter(
                "expected NAME=PATH with a non-empty asset name and file path",
                param_hint="--input",
            )
        if _QUICK_INPUT_NAME.fullmatch(source_name) is None:
            raise click.BadParameter(
                f"invalid input name {source_name!r}; use letters, digits, '_', '.', ':' or '-'",
                param_hint="--input",
            )
        if source_name in seen:
            raise click.BadParameter(
                f"duplicate input name {source_name!r}", param_hint="--input"
            )
        seen.add(source_name)
        path = Path(raw_path)
        if not path.is_file():
            raise click.BadParameter(
                f"input file is not a regular file: {raw_path}", param_hint="--input"
            )
        try:
            with path.open("rb") as stream:
                data = stream.read(_QUICK_INPUT_MAX_BYTES + 1)
        except OSError as exc:
            raise click.BadParameter(
                f"cannot read input file {raw_path}: {exc.strerror or type(exc).__name__}",
                param_hint="--input",
            ) from exc
        if len(data) > _QUICK_INPUT_MAX_BYTES:
            raise click.BadParameter(
                f"input file exceeds {_QUICK_INPUT_MAX_BYTES} bytes: {raw_path}",
                param_hint="--input",
            )
        try:
            content = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise click.BadParameter(
                f"input file must be valid UTF-8: {raw_path}", param_hint="--input"
            ) from exc
        if not content.strip():
            raise click.BadParameter(
                f"input file is empty: {raw_path}", param_hint="--input"
            )
        sources.append((source_name, content))

    assets: list[Asset] = []
    slot_sources: list[str] = []
    for index, (source_name, content) in enumerate(sources):
        slot = f"aig_input_{run_key}_{index}"
        assets.append(build_control_plane_asset(name=slot, content=content))
        slot_sources.append(f"{slot} (from {source_name})")
    return assets, ", ".join(slot_sources)


@dataclass(frozen=True)
class _RunSessionScope:
    contract_ids: tuple[str, ...]
    asset_ids: tuple[str, ...]
    produced_asset_ids: tuple[str, ...]
    trace_ids: tuple[str, ...]
    unassigned_trace_ids: tuple[str, ...]
    start_revision: int
    end_revision: int
    capture_warnings: tuple[str, ...] = ()
    dispatch_skipped: bool = False


def _session_scope_for_run(
    store: StoreProtocol,
    trace_store: TraceStoreProtocol,
    root_contract_id: str,
    start_revision: int,
    end_revision: int,
) -> _RunSessionScope:
    """Export and describe only this run's root tree and referenced evidence."""
    records = store.scan_runtime_records(
        after_revision=start_revision, through_revision=end_revision
    )
    contracts = read_contract_tree(store, root_contract_id)
    contract_ids = {item.id for item in contracts}

    records_by_id = {record.id: record for _, record in records}

    assets: set[str] = set()
    produced_assets: set[str] = set()
    for contract in contracts:
        assets.update(
            asset_id
            for asset_id in contract.context_asset_ids
            if store.get_asset(asset_id) is not None
        )

    for _, record in records:
        if record.record_type != "asset.committed":
            continue
        raw_asset = record.payload.get("asset")
        if not isinstance(raw_asset, Mapping):
            continue
        asset_id = raw_asset.get("id")
        if raw_asset.get("created_by") in contract_ids and isinstance(asset_id, str):
            if store.get_asset(asset_id) is not None:
                produced_assets.add(asset_id)
                assets.add(asset_id)

    trace_ids: list[str] = []
    unassigned_trace_ids: list[str] = []
    for _, record in records:
        if record.record_type != "trace.recorded":
            continue
        raw_trace = record.payload.get("trace")
        if not isinstance(raw_trace, Mapping):
            continue
        entry = trace_entry_from_dict(dict(raw_trace))
        references = runtime_record_contract_references(record, records_by_id)
        belongs_to_tree = bool(references & contract_ids)
        if not belongs_to_tree:
            if entry.contract_id == "commitment" and not references:
                unassigned_trace_ids.append(entry.id)
            continue
        trace_store.append(entry)
        trace_ids.append(entry.id)
        for asset_id in (*entry.disclosed_assets, *entry.accepted_fragments):
            if store.get_asset(asset_id) is not None:
                assets.add(asset_id)

    return _RunSessionScope(
        contract_ids=tuple(sorted(contract_ids)),
        asset_ids=tuple(sorted(assets)),
        produced_asset_ids=tuple(sorted(produced_assets)),
        trace_ids=tuple(trace_ids),
        unassigned_trace_ids=tuple(unassigned_trace_ids),
        start_revision=start_revision,
        end_revision=end_revision,
    )


def _get_trace_dir() -> Path:
    """Return the trace directory (created lazily on first write)."""
    return Path(".aig/traces")


def _persistent_store() -> SQLiteStore:
    """Create the default local persistent store (SQLite-backed)."""
    return persistent_store()


WORKSPACE_INIT_MESSAGE = (
    "Workspace not initialized. Run 'aig domain init' in this workspace."
)


def _existing_store() -> SQLiteStore:
    """Open a writer only for operations requiring an existing domain."""
    from aigineering.core.domain import load_genesis

    if not Path(".aig/store.db").is_file():
        raise FileNotFoundError(WORKSPACE_INIT_MESSAGE)
    store = _persistent_store()
    try:
        load_genesis(store)
    except LookupError as exc:
        store.close()
        raise FileNotFoundError(WORKSPACE_INIT_MESSAGE) from exc
    except Exception:
        store.close()
        raise
    return store


def _cli_failure(code, message, as_json, *, exit_code=1, **details):
    """Emit one safe, callback-owned failure without changing Click parsing."""
    if as_json:
        _output_json({"ok": False, "error": code, "message": message, **details})
        raise click.exceptions.Exit(exit_code)
    if exit_code == 2:
        raise click.UsageError(message)
    raise click.ClickException(message)


def _persistent_snapshot(db_path: str | Path = ".aig/store.db") -> SQLiteStore:
    """Open a read-only snapshot of the configured local SQLite Store."""
    return SQLiteStore.snapshot_from_path(db_path)


def _query_projection(store: StoreProtocol):
    """Return the configured read-only query projection."""
    return query_projection(store)


def _session_id() -> str:
    """Return a nanosecond-timestamp session identifier to avoid same-second collisions."""
    return f"session_{time.time_ns()}"


def _latest_session_file() -> Optional[Path]:
    """Return the newest session_*.jsonl file in the trace dir, or None."""
    return latest_session_file(str(_get_trace_dir()))


def _build_asset_name_map(entries: list[TraceEntry]) -> dict[str, str]:
    """Build an asset-id → asset-name mapping from projection entries."""
    name_map: dict[str, str] = {}
    for entry in entries:
        if entry.event_type == "projection":
            names = entry.accepted_asset_names or []
            frags = entry.accepted_fragments or []
            for i, aid in enumerate(frags):
                if i < len(names):
                    name_map[aid] = names[i]
    return name_map


def _asset_names_for(
    asset_ids: list[str],
    resolver: StoreProtocol | dict[str, str],
) -> list[str]:
    """Resolve asset IDs to names via a store or an id→name dict."""
    if isinstance(resolver, dict):
        return [resolver.get(aid, aid) for aid in asset_ids]
    return [
        (resolver.get_asset(aid).name if resolver.get_asset(aid) else aid)
        for aid in asset_ids
    ]


def _parse_rejected_fragment(rf: str) -> tuple[str, str]:
    """Parse a rejected_fragment string to extract category and display text.

    Format: "[category] name: reason" or legacy "name: reason".
    Returns (category, rest_of_text).
    """
    if rf.startswith("[") and "]" in rf:
        end = rf.index("]")
        return rf[1:end], rf[end + 1 :].strip()
    return "unknown", rf


def _find_trace_for_session(
    session_id: str,
    sessions_dir: str = ".aig/sessions",
    traces_dir: str = ".aig/traces",
) -> tuple[Optional[JsonLTraceStore], Optional[list[TraceEntry]]]:
    """Find the trace file matching a session manifest."""
    return find_trace_for_session(session_id, sessions_dir, traces_dir)


def _run_demo(
    goal: str,
    trace_store: TraceStoreProtocol | None = None,
    store: StoreProtocol | None = None,
    worker_kind: str = "llm",
    model: Optional[str] = None,
    base_url: str = "https://api.openai.com/v1",
    save_config: bool = False,
    timeout: float = 60.0,
    max_retries: int = 3,
    max_output_tokens: int = 2048,
    thinking_mode: str | None = None,
    response_format: str | None = None,
    capabilities: frozenset[str] | None = None,
    behavior_labels: tuple[str, ...] = (),
    quick_inputs: list[Asset] | None = None,
    quick_input_description: str | None = None,
    raise_on_incomplete: bool = True,
    worker_id: str | None = None,
    capture_db_path: str | None = None,
) -> tuple[StoreProtocol, TraceStoreProtocol, Contract, _RunSessionScope]:
    """Run a bounded quick-goal task graph through the normal Worker pool."""
    if store is None:
        store = SQLiteStore(":memory:")
    store = require_operational_store(store)
    if trace_store is None:
        trace_store = store

    start_revision = store.get_runtime_revision()

    try:
        ensure_local_domain(store)
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    publication_id = uuid.uuid4().hex
    output_name = f"final_report_{publication_id}"

    try:
        identity_options = {"worker_id": worker_id} if worker_id is not None else {}
        worker = build_worker(
            worker_kind,
            model=model,
            base_url=base_url,
            timeout=timeout,
            max_retries=max_retries,
            max_output_tokens=max_output_tokens,
            thinking_mode=thinking_mode,
            response_format=response_format,
            capabilities=capabilities,
            **identity_options,
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    if isinstance(worker, MockWorker):
        raw_output = f"{output_name}: Report content for goal '{goal}'"
        worker.set_output("build_report", raw_output)

    effects = []
    if save_config and worker_kind == "llm" and model:
        from aigineering.core.capability_descriptors import (
            create_provider_config_snapshot,
        )

        config_asset = create_provider_config_snapshot(
            provider_name="openai",
            base_url=base_url,
            model=model,
            timeout=timeout,
            max_retries=max_retries,
            capabilities=tuple(capabilities or ()),
            max_output_tokens=max_output_tokens,
            thinking_mode=thinking_mode,
            response_format=response_format,
        )
        effects.append(asset_proposal_effect(config_asset))

    if quick_inputs is None:
        input_assets = [
            build_control_plane_asset(
                name="data_file", content="Sample data for report generation"
            ),
            build_control_plane_asset(
                name="citation_db", content="Sample citation database"
            ),
        ]
        input_description = "Sample data and citation assets from `aig demo`."
    else:
        input_assets = quick_inputs
        input_description = quick_input_description or "User-provided goal inputs."

    contract = contract_from_fields(
        name="build_report",
        description=(
            f"Goal: {goal}\nInput slots: {input_description}"
            if quick_inputs is not None
            else f"Build a report for goal: {goal}\n{input_description}"
        ),
        inputs=[asset.name for asset in input_assets],
        outputs=[output_name],
        activation=" AND ".join(asset.name for asset in input_assets),
        budget=5,
        tool_scope=[],
        labels=list(behavior_labels),
        origin="human",
        acceptance_policy={"mode": "mechanical"},
    )

    effects.append(contract_declaration_effect(contract))
    effects.extend(asset_proposal_effect(asset) for asset in input_assets)
    require_accepted(
        commit_local_effects(
            store,
            tuple(effects),
            idempotency_key=f"demo:{publication_id}",
        )
    )

    from aigineering.runtime import (
        WorkerClaimUnavailable,
        WorkerInvocationError,
        execute_claimed_package,
        run_runtime_maintenance_step,
    )
    from aigineering.local_identity import (
        ensure_local_runtime_publishers,
        ensure_local_worker_host,
    )
    from aigineering.task_views import project_task_status
    from aigineering.app.runtime_env import sync_runtime
    from aigineering.local_fleet import FleetHost, claim_fleet_slot

    host = ensure_local_worker_host(store, worker)
    slot = FleetHost(host)
    publishers = ensure_local_runtime_publishers(store)
    last_submission = "none"
    capture_warnings: list[str] = []
    for _ in range(64):
        run_runtime_maintenance_step(store, candidate_publishers=publishers)
        sync_runtime(store)
        status = project_task_status(contract, store)
        if status["terminal"]:
            break
        claimed = claim_fleet_slot(
            store,
            slot,
            publishers,
            target_contract_id=contract.id,
            request_prefix="quick-run-claim",
        )
        if claimed is None:
            break
        try:
            if capture_db_path is None:
                result = execute_claimed_package(
                    claimed, host, store, trace_store, candidate_publishers=publishers
                )
            else:
                from aigineering.task_logs import execute_captured_package

                result = execute_captured_package(
                    claimed,
                    host,
                    store,
                    db_path=capture_db_path,
                    trace_store=trace_store,
                    candidate_publishers=publishers,
                    warnings=capture_warnings,
                )
        except WorkerClaimUnavailable:
            last_submission = "claim_unavailable"
            break
        except WorkerInvocationError:
            last_submission = "worker_failed"
            continue
        last_submission = str(result.get("status", "unknown"))
    sync_runtime(store)
    status = project_task_status(contract, store)
    if status["status"] != "completed" and raise_on_incomplete:
        raise RuntimeError(
            "demo worker did not complete declared outputs: "
            f"submission={last_submission} "
            f"task={status['status']} "
            f"risks={status.get('silent_failure_risks', [])}"
        )

    # Export from a stable, bounded runtime-record revision window. Contract
    # ownership determines root-tree membership; global trace counts do not.
    snapshot_factory = getattr(store, "snapshot", None)
    scope_store = snapshot_factory() if callable(snapshot_factory) else store
    try:
        end_revision = scope_store.get_runtime_revision()
        scope = _session_scope_for_run(
            scope_store, trace_store, contract.id, start_revision, end_revision
        )
    finally:
        if scope_store is not store:
            scope_store.close()
    if capture_warnings or last_submission == "claim_unavailable":
        from dataclasses import replace

        scope = replace(
            scope,
            capture_warnings=tuple(capture_warnings),
            dispatch_skipped=last_submission == "claim_unavailable",
        )
    return store, trace_store, contract, scope


def _redact_sealed(data: dict) -> dict:
    """Return a copy of *data* with sealed fields redacted.

    Removes ``config_snapshot`` and ``worker_snapshot`` entirely so API keys
    are never leaked into JSON output.
    """
    return {
        k: v for k, v in data.items() if k not in ("config_snapshot", "worker_snapshot")
    }


def _output_json(payload: object) -> None:
    """Write *payload* as indented JSON to stdout."""
    click.echo(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def _cli_result_success(as_json: bool, data: object, revision: int, human: str) -> None:
    if as_json:
        _output_json({"ok": True, "data": data, "revision": revision})
    else:
        click.echo(human)


def _cli_result_failure(code: str, message: str, as_json: bool) -> None:
    if as_json:
        _output_json({"ok": False, "error": {"code": code, "message": message}})
        raise click.exceptions.Exit(1)
    raise click.ClickException(message)


def _cli_json_object_option(value: str | None, option: str) -> dict | None:
    if value is None:
        return None
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as error:
        raise click.UsageError(f"{option} is not valid JSON: {error}") from error
    if not isinstance(parsed, dict):
        raise click.UsageError(f"{option} must be a JSON object")
    return parsed


def _cli_internal_error(exc: Exception, as_json: bool) -> None:
    message = "Unexpected internal task command error."
    if as_json:
        _output_json(
            {"ok": False, "error": {"code": "internal_error", "message": message}}
        )
        raise click.exceptions.Exit(1) from exc
    raise click.ClickException(message) from exc


def build_worker(
    worker_kind: str,
    *,
    model: str | None = None,
    base_url: str | None = None,
    timeout: float = 60.0,
    max_retries: int = 3,
    max_output_tokens: int = 2048,
    thinking_mode: str | None = None,
    response_format: str | None = None,
    capabilities: frozenset[str] | None = None,
    tool_definitions: list[dict[str, object]] | None = None,
    routing_capabilities: frozenset[str] | None = None,
    worker_id: str | None = None,
):
    """Build one configured local worker in the outer CLI shell."""
    if worker_id is not None:
        validate_worker_id(worker_id)
    if worker_kind == "mock":
        return (
            MockWorker(worker_id=worker_id) if worker_id is not None else MockWorker()
        )
    if worker_kind == "llm":
        from aigineering.agent.llm import LLMWorker

        effective_model = model or os.getenv("AIGINEERING_MODEL")
        if not effective_model:
            raise ValueError(
                "LLM execution requires --model or AIGINEERING_MODEL; "
                "use --worker mock only for explicit tests or dry runs"
            )
        return LLMWorker(
            model=effective_model,
            base_url=(
                base_url
                or os.getenv("AIGINEERING_BASE_URL")
                or "https://api.openai.com/v1"
            ),
            timeout=timeout,
            max_retries=max_retries,
            max_output_tokens=max_output_tokens,
            thinking_mode=thinking_mode,
            response_format=response_format,
            capabilities=capabilities or frozenset(),
            tool_definitions=tool_definitions,
            routing_capabilities=routing_capabilities,
            worker_id=worker_id,
        )
    raise ValueError(f"unsupported worker: {worker_kind}")


def latest_session_file(traces_dir: str = ".aig/traces") -> Optional[Path]:
    """Return the newest local JSONL audit export, if one exists."""
    trace_dir = Path(traces_dir)
    if not trace_dir.exists():
        return None
    files = sorted(
        trace_dir.glob("session_*.jsonl"),
        key=lambda path: (path.stat().st_mtime_ns, path.name),
        reverse=True,
    )
    return files[0] if files else None


def find_trace_for_session(
    session_id: str,
    sessions_dir: str = ".aig/sessions",
    traces_dir: str = ".aig/traces",
) -> tuple[Optional[JsonLTraceStore], Optional[list[TraceEntry]]]:
    """Resolve a session manifest to its matching local JSONL audit export."""
    session = SessionStore(sessions_dir=sessions_dir).get_session(session_id)
    if session is None:
        return None, None

    trace_dir = Path(traces_dir)
    trace_ids = set(session.trace_ids)
    direct_path = session_trace_path(trace_dir, session_id)
    if direct_path.exists():
        store = JsonLTraceStore(str(direct_path))
        return store, store.get_all()

    if trace_dir.exists() and trace_ids:
        files = sorted(
            trace_dir.glob("session_*.jsonl"),
            key=lambda path: (path.stat().st_mtime_ns, path.name),
            reverse=True,
        )
        for path in files:
            candidate = JsonLTraceStore(str(path))
            candidate_ids = {entry.id for entry in candidate.get_all()}
            if trace_ids <= candidate_ids or trace_ids & candidate_ids:
                return candidate, candidate.get_all()
    return None, None
