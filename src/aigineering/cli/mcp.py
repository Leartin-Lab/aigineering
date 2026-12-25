"""CLI commands for MCP capability descriptor assets."""

from __future__ import annotations

import click

from aigineering.app.runtime_env import query_store
from aigineering.cli._common import _output_json, _persistent_store, _query_projection
from aigineering.cli._asset_views import (
    asset_summary,
    descriptor_content,
    emit_asset_list,
)
from aigineering.cli.capability import (
    descriptor_trust_option,
    read_json_object,
    print_descriptor,
)
from aigineering.cli._candidate import publish_cli_asset
from aigineering.core.capability_descriptors import (
    create_mcp_descriptor,
    verify_descriptor,
)

MCP_PREFIX = "_mcp_"


@click.group("mcp")
def mcp_group() -> None:
    """Manage MCP capability descriptor assets."""
    pass


def _mcp_summary(asset):
    return {**asset_summary(asset), "source_uri": asset.source_uri}


@mcp_group.command("add")
@click.option("--name", required=True, help="MCP server descriptor name.")
@click.option("--source-uri", required=True, help="Public MCP source URI.")
@descriptor_trust_option
@click.option("--tool-name", default="", help="Optional MCP tool name.")
@click.option(
    "--input-schema-json",
    type=click.Path(exists=True),
    default=None,
    help="JSON Schema file for tool input.",
)
@click.option(
    "--output-schema-json",
    type=click.Path(exists=True),
    default=None,
    help="JSON Schema file for tool output.",
)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON.")
def mcp_add(
    name: str,
    source_uri: str,
    trust_tier: str,
    tool_name: str,
    input_schema_json: str | None,
    output_schema_json: str | None,
    as_json: bool,
) -> None:
    """Publish MCP capability metadata as an Asset; no transport is provided.

    Private transport credentials must not be placed in the descriptor. Store
    only public capability metadata and a source URI. This command does not
    connect to the described server or execute its tools.
    """
    input_schema = (
        read_json_object(input_schema_json) if input_schema_json is not None else None
    )
    output_schema = (
        read_json_object(output_schema_json) if output_schema_json is not None else None
    )
    descriptor = create_mcp_descriptor(
        name=name,
        source_uri=source_uri,
        trust_tier=trust_tier,
        tool_name=tool_name,
        input_schema=input_schema,
        output_schema=output_schema,
    )
    if not verify_descriptor(descriptor, kind="mcp"):
        raise click.ClickException(
            "MCP descriptor failed trust gate; use trust_tier >= configured."
        )

    store = _persistent_store()
    try:
        publish_cli_asset(store, descriptor, "mcp")
    except (LookupError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc

    if as_json:
        _output_json(_mcp_summary(descriptor))
    else:
        click.echo(
            f"MCP descriptor injected: {descriptor.name} ({descriptor.id[:16]}...)"
        )
        click.echo(f"  trust_tier: {descriptor.trust_tier}")
        click.echo(f"  source_uri: {descriptor.source_uri}")


@mcp_group.command("list")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON.")
def mcp_list(as_json: bool) -> None:
    """List MCP descriptor assets."""
    with query_store() as store:
        descriptors = [
            a
            for a in _query_projection(store).get_all_assets()
            if a.name.startswith(MCP_PREFIX)
        ]

    emit_asset_list(
        descriptors,
        as_json,
        noun="MCP descriptors",
        prefix=MCP_PREFIX,
        row=_mcp_summary,
    )


@mcp_group.command("show")
@click.argument("name")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON.")
def mcp_show(name: str, as_json: bool) -> None:
    """Show an MCP descriptor by name."""
    if not name.startswith(MCP_PREFIX):
        name = f"{MCP_PREFIX}{name}"

    with query_store() as store:
        matches = _query_projection(store).get_assets_by_name(name)
    if not matches:
        raise click.ClickException(f"No MCP descriptor named '{name}'")

    descriptor = matches[0]
    content = descriptor_content(descriptor)
    if as_json:
        _output_json(
            {
                "id": descriptor.id,
                "name": descriptor.name,
                "content": content,
                "trust_tier": descriptor.trust_tier,
                "source_uri": descriptor.source_uri,
                "definition_hash": descriptor.definition_hash,
                "content_hash": descriptor.content_hash,
            }
        )
        return

    print_descriptor(descriptor, content)
