"""CLI commands for contract injection and inspection (control-plane ingress)."""

from __future__ import annotations

import click

from aigineering.cli._declaration import POLICY_OPTIONS, declaration_options
from aigineering.cli._common import (
    _cli_failure,
    _cli_json_object_option as _parse_json_object,
    _output_json,
    _persistent_snapshot,
    _persistent_store,
    _query_projection,
)
from aigineering.core.domain import load_genesis
from aigineering.app.task_ops import prepare_task_contract
from aigineering.local_signing import publish_task_contract


@click.group("contract")
def contract_group() -> None:
    """Inject and inspect contracts through the control plane."""
    pass


@contract_group.command("add")
@click.option("--name", required=True, help="Contract name.")
@declaration_options(task=False)
def contract_add(as_json: bool, **fields) -> None:
    """Inject a contract into the runtime store."""
    for field, option in POLICY_OPTIONS:
        fields[field] = _parse_json_object(fields[field], option)
    try:
        contract = prepare_task_contract(fields)
    except (LookupError, TypeError, ValueError) as e:
        _cli_failure("invalid_task", str(e), as_json)

    store = _persistent_store()
    try:
        contract = publish_task_contract(store, contract)
    except (LookupError, TypeError, ValueError) as e:
        raise click.ClickException(str(e)) from e
    finally:
        store.close()

    if as_json:
        _output_json({"id": contract.id, "name": contract.name})
    else:
        click.echo(f"Contract injected: {contract.name} ({contract.id})")


@contract_group.command("ls")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON.")
def contract_list(as_json: bool) -> None:
    """List contracts in the store."""
    store = _contract_snapshot()
    try:
        all_contracts = _query_projection(store).get_all_contracts()
    finally:
        store.close()
    if as_json:
        _output_json([{"id": c.id, "name": c.name} for c in all_contracts])
    else:
        if not all_contracts:
            click.echo("No contracts found.")
        for c in all_contracts:
            click.echo(f"{c.id[:30]:<32} {c.name}")


@contract_group.command("show")
@click.argument("contract_id")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON.")
def contract_show(contract_id: str, as_json: bool) -> None:
    """Show contract details by ID."""
    store = _contract_snapshot()
    try:
        contract = _query_projection(store).get_contract(contract_id)
    finally:
        store.close()
    if contract is None:
        raise click.ClickException(f"No contract with id '{contract_id}'")

    if as_json:
        _output_json(
            {
                "id": contract.id,
                "name": contract.name,
                "inputs": list(contract.inputs),
                "outputs": list(contract.outputs),
                "activation": contract.activation,
                "budget": contract.budget,
                "acceptance_policy": contract.acceptance_policy,
                "labels": list(contract.labels),
                "tool_scope": list(contract.tool_scope),
            }
        )
    else:
        click.echo(f"id:         {contract.id}")
        click.echo(f"name:       {contract.name}")
        click.echo(f"inputs:     {list(contract.inputs)}")
        click.echo(f"outputs:    {list(contract.outputs)}")
        click.echo(f"activation: {contract.activation}")
        click.echo(f"budget:     {contract.budget}")
        click.echo(f"acceptance: {contract.acceptance_policy}")
        click.echo(f"labels:     {list(contract.labels)}")


@contract_group.command("run")
@click.argument("contract_id")
def contract_run(contract_id: str) -> None:
    """Deprecated direct execution entry."""
    raise click.ClickException(
        "aig contract run is deprecated. Use 'aig run --task "
        f"{contract_id} --worker <mock|llm>' or 'aig run --once'."
    )


def _contract_snapshot():
    try:
        store = _persistent_snapshot()
    except FileNotFoundError as error:
        raise click.ClickException(
            "Local domain is not initialized; run 'aig domain init'."
        ) from error
    try:
        load_genesis(store)
    except LookupError as error:
        store.close()
        raise click.ClickException(
            "Local domain is not initialized; run 'aig domain init'."
        ) from error
    except Exception:
        store.close()
        raise
    return store
