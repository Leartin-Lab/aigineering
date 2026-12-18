"""CLI renderer for Contract output acceptance."""

import shlex

import click

from aigineering.application import persistent_store
from aigineering.cli._common import _output_json
from aigineering.task_acceptance import ContractNotFound, read_task_acceptance


def acceptance_command(contract_id):
    return f"aig task acceptance {shlex.quote(contract_id)} --json"


def acceptance_guidance(status):
    """Point to the frozen policy without inferring a verdict or rerunning a claim."""
    if (
        "qualification:independent_acceptance" not in status.get("blockers", ())
        or status.get("terminal")
        or (status.get("integrity") or {}).get("consistent") is False
    ):
        return None
    command = acceptance_command(status["contract_id"])
    return (
        f"Outputs await independent qualification. Inspect exact outputs, evidence and decisions with `{command}`. "
        "Do not rerun or reset a submitted claim."
    )


def register_task_acceptance_command(group):
    @group.command("acceptance")
    @click.argument("contract_id")
    @click.option("--json", "as_json", is_flag=True, help="Print the full JSON view.")
    def acceptance(contract_id, as_json):
        """Inspect exact output acceptance for CONTRACT_ID."""
        try:
            with persistent_store(read_only=True) as store, store.read_transaction():
                view = read_task_acceptance(store, contract_id)
        except (LookupError, ValueError, TypeError) as exc:
            error = (
                "contract_not_found"
                if isinstance(exc, ContractNotFound)
                else "invalid_acceptance_history"
            )
            if as_json:
                _output_json({"ok": False, "error": error})
                raise click.exceptions.Exit(1) from exc
            raise click.ClickException(error) from exc
        if as_json:
            _output_json(view)
        else:
            click.echo(f"Contract {view['contract_id']} ({view['mode']})")
            for output in view["outputs"]:
                click.echo(f"{output['output_name']}: {output['status']}")
                if output["next_action"]:
                    click.echo(f"  next: {output['next_action']}")
                for evidence_id in output["evidence_asset_ids"]:
                    click.echo(f"  evidence: {evidence_id}")
                for item in output["candidates"]:
                    click.echo(
                        f"  {item['asset_id']} {item['status']} by {item['producer_actor_id']}"
                    )
                    if item["source"] == "claim":
                        relation = {
                            True: "cross-root",
                            False: "same root",
                            None: "root unknown",
                        }
                        click.echo(
                            f"    producer: {item['producer_contract_id']} ({relation[item['cross_root']]})"
                        )
                    else:
                        click.echo(f"    source: {item['source']}")
                    for verdict in ("accepted", "rejected"):
                        for actor in item[f"{verdict}_verifier_actor_ids"]:
                            click.echo(f"    {verdict} by {actor}")
