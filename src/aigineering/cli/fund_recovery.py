"""Explicit operator-funded recovery declaration command."""

from __future__ import annotations

import click

from aigineering.cli._common import _output_json, _persistent_store
from aigineering.app.runtime_env import RedisSyncPending
from aigineering.app.task_ops import FundedRecoveryPublicationRejected
from aigineering.local_signing import funded_recovery_local_result


@click.command("fund-recovery")
@click.option(
    "--contract", "source_id", required=True, help="Exact unmet source Contract ID."
)
@click.option(
    "--budget", type=click.IntRange(min=1), required=True, help="New root allowance."
)
@click.option(
    "--request-id",
    required=True,
    help="Stable operator request identity (ASCII letters, digits, '_' or '-').",
)
@click.option("--json", "as_json", is_flag=True, help="Output machine-readable JSON.")
def fund_recovery(source_id: str, budget: int, request_id: str, as_json: bool) -> None:
    """Authorize a new signed root Contract for an exhausted obligation."""
    store = _persistent_store()
    try:
        data, revision = funded_recovery_local_result(
            store, source_id, budget=budget, request_id=request_id
        )
    except FundedRecoveryPublicationRejected as exc:
        if as_json:
            _output_json(
                {
                    "ok": False,
                    "error": "rejected",
                    "data": exc.data,
                    "revision": exc.revision,
                }
            )
            raise click.exceptions.Exit(1)
        raise click.ClickException(str(exc)) from exc
    except RedisSyncPending as exc:
        data = exc.data
        revision = getattr(exc, "revision", None)
        if as_json:
            _output_json(
                {
                    "ok": False,
                    "error": "redis_sync_pending",
                    "candidate_accepted": exc.accepted,
                    "facts_retained": exc.accepted is not None,
                    "data": data,
                    "revision": revision,
                }
            )
            raise click.exceptions.Exit(1)
        raise click.ClickException(
            "Redis synchronization is pending; SQLite commitment facts are retained"
        ) from exc
    except (LookupError, TypeError, ValueError) as exc:
        if as_json:
            code = "not_found" if isinstance(exc, LookupError) else "invalid_request"
            _output_json(
                {
                    "ok": False,
                    "error": {"code": code, "message": str(exc)},
                    "facts_retained": False,
                }
            )
            raise click.exceptions.Exit(2)
        raise click.ClickException(str(exc)) from exc
    finally:
        store.close()
    if as_json:
        _output_json({"ok": True, "data": data, "revision": revision})
    else:
        click.echo(f"Funded successor created: {data['successor_contract_id']}")
        click.echo(f"  Source: {data['source_contract_id']}")
        click.echo(f"  Budget: {data['budget']}")
        click.echo(f"  Request: {data['request_id']}")
        click.echo(f"  Candidate: {data['candidate_id']}")
