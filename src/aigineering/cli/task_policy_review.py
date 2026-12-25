"""Commands for requesting and recording policy-bound task reviews."""

from __future__ import annotations

from copy import copy
from pathlib import Path

import click

from aigineering.app.runtime_env import (
    RedisSyncPending,
    collaboration_service,
    require_collaboration,
)
from aigineering.cli._common import (
    _output_json,
    _persistent_snapshot,
    _persistent_store,
)
from aigineering.core.domain import load_genesis
from aigineering.local_identity import (
    ensure_local_plugin_publisher,
    load_actor_signer,
)
from aigineering.task_policy_review import (
    DECISION_PLUGIN,
    REQUEST_CAPABILITIES,
    REQUEST_PLUGIN,
    publish_task_review_decision,
    publish_task_review_request,
    task_review_records,
    validate_task_review_decision,
    validate_task_review_request,
)


def _failure(
    code: str, message: str, as_json: bool, *, next_step: str | None = None
) -> None:
    if as_json:
        payload = {"ok": False, "error": {"code": code, "message": message}}
        if next_step:
            payload["next_step"] = next_step
        _output_json(payload)
        raise click.exceptions.Exit(1)
    raise click.ClickException(message)


def _redis_pending(exc: RedisSyncPending, as_json: bool) -> None:
    facts_retained = exc.accepted is True or (
        exc.accepted is False and exc.decision is not None
    )
    if as_json:
        _output_json(
            {
                "ok": False,
                "error": "redis_sync_pending",
                "message": "Required Redis synchronization is pending.",
                "candidate_accepted": exc.accepted,
                "facts_retained": facts_retained,
            }
        )
        raise click.exceptions.Exit(1) from exc
    raise click.ClickException("Required Redis synchronization is pending.") from exc


def _review_error_next_step(message: str) -> str | None:
    if "distinct --worker-id" in message:
        return (
            "Request a new bounded review, run its new reviewer Contract with a worker distinct "
            "from the source output producer, then decide with the default operator only for "
            "verify.human policies. The existing report cannot be reattributed."
        )
    if "cannot satisfy source policy capabilities" in message:
        return "Use an already-authorized custom actor/key with the capabilities required by the source policy."
    return None


def _success(
    as_json: bool,
    data: object,
    revision: int,
    human: str,
    *,
    next_step: str | None = None,
) -> None:
    if as_json:
        payload = {"ok": True, "data": data, "revision": revision}
        if next_step:
            payload["next_step"] = next_step
        _output_json(payload)
    else:
        click.echo(human)


def _open_snapshot(as_json: bool):
    try:
        return _persistent_snapshot()
    except FileNotFoundError:
        _failure(
            "workspace_not_initialized", "Initialize this workspace first.", as_json
        )
        raise AssertionError("unreachable")


def _relation(item: dict) -> dict:
    return item.get("relation", item)


def _is_request(item: dict) -> bool:
    return (
        item.get("record_type") == "task.review.requested"
        or _relation(item).get("relation") == "task-review-request"
    )


def _reviewer_run_command(item: dict) -> str:
    relation = _relation(item)
    child = str(
        relation.get("reviewer_contract_id", relation.get("child_contract_id", ""))
    )
    worker_id = f"reviewer:{child[-12:]}"
    return f"aig run --task {child} --worker-id {worker_id}"


def _preflight(snapshot, as_json: bool) -> None:
    try:
        load_genesis(snapshot)
    except LookupError:
        _failure(
            "workspace_not_initialized", "Initialize this workspace first.", as_json
        )
    collaboration_service(snapshot).sync()


def _human_request(item: dict) -> str:
    relation = _relation(item)
    request_id = item.get("asset_id", item.get("record_id", ""))
    child = relation.get("reviewer_contract_id", relation.get("child_contract_id", ""))
    return "\n".join(
        (
            f"Review request Asset {request_id}",
            f"  source: {relation['source_contract_id']}",
            f"  target: {relation['output_name']} → {relation['asset_id']}",
            f"  reviewer task: {child} (budget {relation['budget']} from source allowance)",
            "  Reserved review budget reduces allowance available to later source work.",
            f"  reason: {relation['reason']}",
            f"  run with: {_reviewer_run_command(item)}",
            "  The reviewer must be distinct from the source output producer.",
            "  The reviewer task creates a report; its completion does not accept the source.",
            f"  after the report: aig task review decide {request_id} --report <report-asset-id> --verdict accept --reason '...'; default operator supports verify.human policies only.",
        )
    )


def _human_decision(item: dict) -> str:
    relation = _relation(item)
    decision_id = item.get("asset_id", item.get("record_id", ""))
    lines = [
        f"Review decision Asset {decision_id}",
        f"  source: {relation['source_contract_id']}",
        f"  reviewer task: {relation.get('reviewer_contract_id', relation.get('child_contract_id', ''))}",
        f"  report: {relation['report_asset_id']}",
        f"  verdict: {relation['verdict']} (policy-bound, not a universal truth claim)",
        f"  reason: {relation['reason']}",
    ]
    if relation["verdict"] == "changes":
        lines.append(
            "  source remains unqualified; this command does not create a revision task."
        )
        lines.append("  Any revision needs separately available source allowance.")
    return "\n".join(lines)


def _human_history(items: list[dict], source: str) -> str:
    if not items:
        return f"No review requests or decisions for Contract {source}."
    rendered = []
    for item in items:
        if _is_request(item):
            rendered.append(_human_request(item))
        else:
            rendered.append(_human_decision(item))
    return "\n\n".join(rendered)


@click.command("request-review")
@click.argument("source")
@click.option(
    "--output", "output_name", required=True, help="Exact declared source output slot."
)
@click.option(
    "--asset", "asset_id", required=True, help="Exact committed output Asset ID."
)
@click.option(
    "--reason", required=True, help="Why this output needs independent review."
)
@click.option(
    "--budget",
    type=click.IntRange(min=1, max=1),
    default=1,
    show_default=True,
    help="One allowance unit reserved from the source Contract.",
)
@click.option("--idempotency-key", default=None, help="Signed Candidate replay key.")
@click.option("--json", "as_json", is_flag=True)
def task_request_review(
    source: str,
    output_name: str,
    asset_id: str,
    reason: str,
    budget: int,
    idempotency_key: str | None,
    as_json: bool,
) -> None:
    """Create a bounded ordinary task to review one exact source output."""
    try:
        if not source.strip():
            raise ValueError("source Contract ID must be non-empty")
        if idempotency_key is not None and not idempotency_key.strip():
            raise ValueError("idempotency key must not be blank")
    except ValueError as exc:
        _failure("invalid_input", str(exc), as_json)

    require_collaboration()
    snapshot = _open_snapshot(as_json)
    try:
        _preflight(snapshot, as_json)
        validate_task_review_request(
            snapshot,
            source,
            output_name,
            asset_id,
            reason,
            budget=budget,
            idempotency_key=idempotency_key,
        )
    except LookupError as exc:
        _failure("not_found", str(exc), as_json)
    except ValueError as exc:
        message = str(exc)
        if "no source allowance available" in message:
            _failure(
                "insufficient_allowance",
                message,
                as_json,
                next_step=(
                    f"Inspect source allowance with `aig task audit {source} --json`; "
                    "only use an authorized transition that preserves the existing obligation and budget."
                ),
            )
        _failure(
            "invalid_input",
            message,
            as_json,
            next_step=_review_error_next_step(message),
        )
    finally:
        snapshot.close()

    store = _persistent_store()
    try:
        publisher = ensure_local_plugin_publisher(
            store, REQUEST_PLUGIN, REQUEST_CAPABILITIES
        )
        data, revision = publish_task_review_request(
            store,
            source,
            output_name,
            asset_id,
            reason,
            budget=budget,
            idempotency_key=idempotency_key,
            publisher=publisher,
        )
    except LookupError as exc:
        _failure("not_found", str(exc), as_json)
    except RedisSyncPending as exc:
        _redis_pending(exc, as_json)
    except ValueError as exc:
        _failure("rejected", str(exc), as_json)
    finally:
        store.close()
    _success(
        as_json,
        data,
        revision,
        _human_request(data),
        next_step=(
            f"Run `{_reviewer_run_command(data)}`; then use the request Asset ID with "
            f"`aig task review decide {data['asset_id']} --report <report-asset-id> "
            "--verdict accept --reason '...'`. The default operator supports "
            "verify.human policies only."
        ),
    )


@click.command("reviews")
@click.argument("source")
@click.option("--json", "as_json", is_flag=True)
def task_reviews(source: str, as_json: bool) -> None:
    """List immutable review relation Assets and legacy review history."""
    if not source.strip():
        _failure("invalid_input", "source Contract ID must be non-empty", as_json)
    require_collaboration()
    snapshot = _open_snapshot(as_json)
    try:
        _preflight(snapshot, as_json)
        data, revision = task_review_records(snapshot, source)
    except LookupError as exc:
        _failure("not_found", str(exc), as_json)
    finally:
        snapshot.close()
    _success(as_json, data, revision, _human_history(data, source))


@click.command("decide")
@click.argument("request_id")
@click.option(
    "--report",
    "report_asset_id",
    required=True,
    help="Exact report Asset from the reviewer task.",
)
@click.option(
    "--verdict",
    type=click.Choice(("accept", "changes")),
    required=True,
    help="Policy-bound review decision; accept may qualify the exact source output.",
)
@click.option("--reason", required=True, help="Decision rationale.")
@click.option("--idempotency-key", default=None, help="Signed Candidate replay key.")
@click.option(
    "--actor-id",
    default=None,
    help="Existing authorized domain actor (custom identity tuple); default uses the operator, limited to verify.human policies.",
)
@click.option("--key-id", default=None, help="Existing authorized actor key ID.")
@click.option(
    "--key-file",
    type=click.Path(path_type=str, exists=True, dir_okay=False),
    default=None,
    help="Matching private Ed25519 key file; permissions must be 0600 on POSIX. Custom actors need the capabilities required by the source policy.",
)
@click.option("--json", "as_json", is_flag=True)
def task_review_decide(
    request_id: str,
    report_asset_id: str,
    verdict: str,
    reason: str,
    idempotency_key: str | None,
    actor_id: str | None,
    key_id: str | None,
    key_file: str | None,
    as_json: bool,
) -> None:
    """Publish an ordinary decision Asset and core attestation for an exact report."""
    try:
        if idempotency_key is not None and not idempotency_key.strip():
            raise ValueError("idempotency key must not be blank")
        supplied = (actor_id is not None, key_id is not None, key_file is not None)
        if any(supplied) and not all(supplied):
            raise ValueError(
                "custom decision identity requires --actor-id, --key-id, and --key-file together"
            )
    except ValueError as exc:
        message = str(exc)
        _failure(
            "invalid_input",
            message,
            as_json,
            next_step=_review_error_next_step(message),
        )

    require_collaboration()
    snapshot = _open_snapshot(as_json)
    try:
        signer = load_actor_signer(Path(key_file)) if key_file is not None else None
        _preflight(snapshot, as_json)
        required = validate_task_review_decision(
            snapshot,
            request_id,
            report_asset_id,
            verdict,
            reason,
            idempotency_key=idempotency_key,
            actor_id=actor_id,
            key_id=key_id,
            signer=signer,
        )
    except LookupError as exc:
        _failure("not_found", str(exc), as_json)
    except ValueError as exc:
        message = str(exc)
        _failure(
            "invalid_input",
            message,
            as_json,
            next_step=_review_error_next_step(message),
        )
    finally:
        snapshot.close()

    store = _persistent_store()
    try:
        publisher = (
            ensure_local_plugin_publisher(store, DECISION_PLUGIN, required)
            if actor_id is None
            else None
        )
        data, revision = publish_task_review_decision(
            store,
            request_id,
            report_asset_id,
            verdict,
            reason,
            idempotency_key=idempotency_key,
            actor_id=actor_id,
            key_id=key_id,
            signer=signer,
            publisher=publisher,
        )
    except LookupError as exc:
        _failure("not_found", str(exc), as_json)
    except RedisSyncPending as exc:
        _redis_pending(exc, as_json)
    except ValueError as exc:
        _failure("rejected", str(exc), as_json)
    finally:
        store.close()
    _success(
        as_json,
        data,
        revision,
        _human_decision(data),
        next_step=(
            f"Inspect the source Contract with `aig task audit {_relation(data)['source_contract_id']} --json`."
        ),
    )


def register_task_policy_review_commands(task_group: click.Group) -> None:
    task_group.add_command(copy(task_request_review))
    task_group.add_command(copy(task_reviews))
    review_group = click.Group(
        "review", help="Inspect review history and publish decisions."
    )
    review_group.add_command(copy(task_review_decide))
    task_group.add_command(review_group)
