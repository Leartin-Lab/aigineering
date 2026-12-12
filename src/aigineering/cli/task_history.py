"""Inspect historical task metadata on a single read-only snapshot."""

from __future__ import annotations

import click

from aigineering.adapters.redis_query import QueryProjectionUnavailable
from aigineering.cli._common import (
    _cli_internal_error as _internal_error,
    _cli_result_failure as _failure,
    _cli_result_success as _success,
    _persistent_snapshot,
)
from aigineering.core.domain import load_genesis
from aigineering.task_assignment import task_assignment_records
from aigineering.task_collaboration import (
    task_comment_records,
    task_hold_records,
    task_promotion_records,
)
from aigineering.task_dependencies import task_dependency_records
from aigineering.task_handoff import task_edit_records, task_handoff_records
from aigineering.task_priority import task_priority_records
from aigineering.task_revision import task_revision_records


def _read(reader, contract_id: str, as_json: bool):
    if not contract_id.strip():
        _failure("invalid_input", "Contract ID must be non-empty", as_json)
    try:
        with _persistent_snapshot() as store:
            try:
                load_genesis(store)
            except LookupError:
                _failure(
                    "workspace_not_initialized",
                    "Initialize this workspace first.",
                    as_json,
                )
            if store.get_contract(contract_id) is None:
                _failure("not_found", f"unknown Contract {contract_id!r}", as_json)
            return reader(store, contract_id=contract_id)
    except FileNotFoundError:
        _failure(
            "workspace_not_initialized", "Initialize this workspace first.", as_json
        )
    except (click.ClickException, click.exceptions.Exit, QueryProjectionUnavailable):
        raise
    except Exception as exc:
        _internal_error(exc, as_json)


def _human_assignment(item: dict) -> str:
    worker = item["worker_id"] or "(unassigned)"
    return "\n".join(
        (
            f"Historical assignment {item['record_id']}",
            f"  Contract: {item['contract_id']}",
            f"  recorded Worker: {worker}",
            f"  previous assignment: {item['previous_assignment_id'] or '(none)'}",
            f"  reason: {item['reason']}",
            f"  actor/key: {item['actor_id']} / {item['key_id']}",
        )
    )


@click.command("assignments")
@click.argument("target")
@click.option("--json", "as_json", is_flag=True)
def task_assignments(target: str, as_json: bool) -> None:
    """Show historical assignment records; they do not affect claimability."""
    data, revision = _read(task_assignment_records, target, as_json)
    history = data["history"]
    detail = "\n\n".join(_human_assignment(item) for item in history)
    if not detail:
        detail = f"No assignment history for Contract {target}."
    _success(
        as_json,
        {
            "contract_id": target,
            "historical_worker_id": data["historical_worker_id"],
            "history": history,
            "semantics": "Historical metadata only; it does not affect claimability.",
        },
        revision,
        "Historical assignment metadata only; it does not affect claimability.\n\n"
        + detail,
    )


@click.command("priorities")
@click.argument("contract_id")
@click.option("--json", "as_json", is_flag=True)
def task_priorities(contract_id: str, as_json: bool) -> None:
    """Show historical priority records; priority does not reorder task execution."""
    data, revision = _read(task_priority_records, contract_id, as_json)
    payload = {
        "contract_id": data["contract_id"],
        "historical_priority": data["priority"],
        "historical_head_id": data["head_priority_id"],
        "history": data["history"],
        "semantics": "Historical metadata only; it does not affect execution ordering or claimability.",
    }
    _success(as_json, payload, revision, _history_text(payload))


def _history_text(data: dict) -> str:
    lines = [
        f"Historical priority for {data['contract_id']}: {data['historical_priority']}",
        f"Historical head: {data['historical_head_id'] or '(no fact recorded)'}",
        "Historical metadata only; it does not affect execution ordering or claimability.",
    ]
    for row in data["history"]:
        lines.append(
            f"  {row['record_id']} priority={row['priority']} previous={row['previous_priority_id'] or '(none)'} reason={row['reason']}"
        )
        lines.append(
            f"    actor={row['actor_id']} key={row['key_id']} candidate={row['candidate_id']} revision={row['revision']} recorded_at={row['recorded_at']}"
        )
    return "\n".join(lines)


def _human_record(item: dict) -> str:
    lines = [
        f"Historical dependency record {item['constraint_id']}",
        f"  target: {item['contract_id']}",
        f"  prerequisite: {item['prerequisite_contract_id']}",
        f"  recorded required terminal: {item['required_terminal']}",
        f"  recorded link state: {'active' if item['active'] else 'released'}",
        f"  recorded prerequisite terminal: {item.get('observed_terminal', 'unknown')}",
        f"  reason: {item['reason']}",
    ]
    for release in item.get("release_refs", ()):
        lines.append(f"  release {release['record_id']}: {release['reason']}")
    return "\n".join(lines)


def _human_dependencies_history(items: list[dict], target: str) -> str:
    if not items:
        return f"No dependency links for Contract {target}."
    return "\n\n".join(_human_record(item) for item in items)


@click.command("dependencies")
@click.argument("target")
@click.option("--json", "as_json", is_flag=True)
def task_dependencies(target: str, as_json: bool) -> None:
    """Show historical dependency records; they do not gate current claims."""
    items, revision = _read(task_dependency_records, target, as_json)
    _success(as_json, items, revision, _human_dependencies_history(items, target))


def _human_holds(items: list[dict], contract_id: str) -> str:
    if not items:
        return f"No holds for Contract {contract_id}."
    lines = [f"Holds for Contract {contract_id}:"]
    for item in items:
        state = "recorded active" if item["active"] else "recorded released"
        lines.append(f"Historical {state} hold {item['hold_id']} — {item['reason']}")
        for release in item["release_refs"]:
            lines.append(f"  release {release['record_id']} — {release['reason']}")
    return "\n".join(lines)


@click.command("comments")
@click.argument("contract_id")
@click.option("--after", type=click.IntRange(min=0), default=0, show_default=True)
@click.option("--limit", type=click.IntRange(min=1, max=1000), default=100)
@click.option("--json", "as_json", is_flag=True)
def task_comments(contract_id: str, after: int, limit: int, as_json: bool) -> None:
    """List durable comments for one Contract after a Store revision."""
    comments, revision = _read(task_comment_records, contract_id, as_json)
    selected = [item for item in comments if item["revision"] > after][:limit]
    lines = [f"Comments for Contract {contract_id}:"]
    lines.extend(f"{item['record_id']} — {item['text']}" for item in selected)
    _success(
        as_json,
        selected,
        revision,
        "\n".join(lines) if selected else f"No comments for Contract {contract_id}.",
    )


@click.command("holds")
@click.argument("contract_id")
@click.option("--json", "as_json", is_flag=True)
def task_holds(contract_id: str, as_json: bool) -> None:
    """List historical hold placements and release records for one task."""
    holds, revision = _read(task_hold_records, contract_id, as_json)
    _success(as_json, holds, revision, _human_holds(holds, contract_id))


@click.command("promotions")
@click.argument("contract_id")
@click.option("--json", "as_json", is_flag=True)
def task_promotions(contract_id: str, as_json: bool) -> None:
    """List immutable promotion audit facts for one task."""
    history, revision = _read(task_promotion_records, contract_id, as_json)
    payload = {"contract_id": contract_id, "history": history}
    human = (
        "\n".join(
            f"{item['record_id']} — released {', '.join(item['hold_ids'])}: {item['reason']}"
            for item in history
        )
        if history
        else f"No promotion history for Contract {contract_id}."
    )
    _success(as_json, payload, revision, human)


def _human_revision(item: dict) -> str:
    successor = item["successor_id"]
    lines = [
        f"Revision {item['record_id']}",
        f"  source: {item['contract_id']}",
        f"  successor: {successor}",
        f"  review decision: {item['decision_id']}",
        f"  report: {item['report_asset_id']}",
        f"  budget: {item['budget']}",
        f"  reason: {item['reason']}",
        f"  continue with: aig run --task {successor}",
    ]
    if "assignment_mode" in item:
        lines.extend(
            (
                f"  successor assignment: {item['assignment_mode']} to "
                f"{item.get('worker_id') or '(unassigned)'}",
                f"  source assignment: {item.get('source_assignment_id') or '(none)'}",
                "  successor assignment fact: "
                f"{item.get('assignment_fact_id') or '(none emitted)'}",
            )
        )
    return "\n".join(lines)


def _human_revision_history(items: list[dict], source: str) -> str:
    if not items:
        return f"No revisions from Contract {source}."
    return "\n\n".join(_human_revision(item) for item in items)


@click.command("revisions")
@click.argument("source")
@click.option("--json", "as_json", is_flag=True)
def task_revisions(source: str, as_json: bool) -> None:
    """List immutable revision links published from one source task."""
    items, revision = _read(task_revision_records, source, as_json)
    _success(as_json, items, revision, _human_revision_history(items, source))


def _human_handoff(item: dict) -> str:
    lines = [
        f"Historical handoff {item['record_id']}",
        f"  source: {item['contract_id']}",
        f"  successor: {item['successor_id']}",
        f"  budget: {item['budget']}",
        f"  reason: {item['reason']}",
    ]
    if item.get("completed_outputs"):
        lines.append(f"  completed outputs: {item['completed_outputs']}")
    if item.get("retained_asset_ids"):
        lines.append(f"  retained Assets: {', '.join(item['retained_asset_ids'])}")
    if "source_original_balance" in item:
        lines.extend(
            (
                f"  source original balance: {item['source_original_balance']}",
                f"  returned allowance: {item['returned_allowance']}",
            )
        )
        returns = item.get("return_record_ids", ())
        lines.append("  return records: " + (", ".join(returns) if returns else "none"))
        for returned in item.get("allowance_returns", ()):
            lines.append(
                f"  returned from {returned['donor_contract_id']}: "
                f"{returned['amount']} (fact {returned['record_id']})"
            )
        cancelled = item.get("cancelled_contract_ids", ())
        lines.append(
            "  cancelled descendants: "
            + (", ".join(cancelled) if cancelled else "none")
        )
        cancelled_facts = item.get("cancel_record_ids", ())
        lines.append(
            "  cancellation facts: "
            + (", ".join(cancelled_facts) if cancelled_facts else "none")
        )
        repairs = item.get("repair_contract_ids", ())
        lines.append(
            "  repaired completed descendants: "
            + (", ".join(repairs) if repairs else "none")
        )
        for contract_id, outputs in item.get("repair_output_proofs", {}).items():
            for output in outputs:
                lines.append(
                    f"  repair proof {contract_id}/{output['output_name']}: "
                    f"Assets {', '.join(output['asset_ids'])}; facts "
                    f"{', '.join(output['proof_record_ids']) or 'none'}"
                )
        preserved = item.get("preserved_contract_ids", ())
        lines.append(
            "  preserved verifier branches: "
            + (", ".join(preserved) if preserved else "none")
        )
        for output_name, proof in item.get("retained_output_proofs", {}).items():
            lines.append(
                f"  retained proof {output_name}: Assets "
                f"{', '.join(proof['asset_ids'])}; facts "
                f"{', '.join(proof['proof_record_ids']) or 'none'}"
            )
    return "\n".join(lines)


def _human_handoff_history(items: list[dict], contract_id: str) -> str:
    if not items:
        return f"No handoffs from Contract {contract_id}."
    return "\n\n".join(_human_handoff(item) for item in items)


@click.command("handoffs")
@click.argument("source")
@click.option("--json", "as_json", is_flag=True)
def task_handoffs(source: str, as_json: bool) -> None:
    """List immutable handoff links published from one task."""
    items, revision = _read(task_handoff_records, source, as_json)
    _success(as_json, items, revision, _human_handoff_history(items, source))


def _human_edit_history(items: list[dict], source: str) -> str:
    if not items:
        return f"No edits from Contract {source}."
    return "\n\n".join(
        "\n".join(
            (
                f"Historical task edit {item['record_id']}",
                f"  successor: {item['successor_id']}",
                f"  changed: {', '.join(item['edit']['changed_fields'])}",
                f"  reason: {item['reason']}",
                f"  recorded source assignment: {item['source_assignment_id'] or '(none)'}",
                "  source holds: " + (", ".join(item["source_hold_ids"]) or "none"),
            )
        )
        for item in items
    )


@click.command("edits")
@click.argument("source")
@click.option("--json", "as_json", is_flag=True)
def task_edits(source: str, as_json: bool) -> None:
    """List immutable task edit successors from one source Contract."""
    items, revision = _read(task_edit_records, source, as_json)
    _success(
        as_json,
        items,
        revision,
        _human_edit_history(items, source),
    )


def register_task_history_commands(group: click.Group) -> None:
    for command in (
        task_assignments,
        task_priorities,
        task_dependencies,
        task_comments,
        task_holds,
        task_promotions,
        task_revisions,
        task_handoffs,
        task_edits,
    ):
        group.add_command(command)
