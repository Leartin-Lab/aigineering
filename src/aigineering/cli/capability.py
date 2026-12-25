"""CLI commands for non-MCP capability descriptor assets."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import click

from aigineering.app.runtime_env import query_store
from aigineering.cli._asset_views import descriptor_content, emit_asset_list
from aigineering.cli._common import _output_json, _persistent_store, _query_projection
from aigineering.cli._candidate import publish_cli_asset
from aigineering.core.capability_descriptors import (
    create_memory_descriptor,
    create_persona_descriptor,
    create_tool_descriptor,
    verify_descriptor,
)
from aigineering.core.tool_schema import (
    DEFAULT_MAX_OUTPUT_BYTES,
    validate_schema_document,
)
from aigineering.protocol.types import ToolSpec

_PREFIXES = (
    "_tool_capability_",
    "_memory_capability_",
    "_persona_capability_",
)


descriptor_trust_option = click.option(
    "--trust-tier",
    default="configured",
    show_default=True,
    help="Trust tier for the descriptor.",
)


@click.group("capability")
def capability_group() -> None:
    """Manage tool, memory, and persona capability descriptors."""
    pass


def read_json_object(path: str) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text())
    except json.JSONDecodeError as e:
        raise click.UsageError(f"{path} is not valid JSON: {e}") from e
    if not isinstance(data, dict):
        raise click.UsageError(f"{path} must contain a JSON object")
    return data


def _store_descriptor(descriptor, kind: str):
    if not verify_descriptor(descriptor, kind=kind):
        raise click.ClickException(
            "Capability descriptor failed trust gate; use trust_tier >= configured."
        )
    store = _persistent_store()
    try:
        assets = publish_cli_asset(store, descriptor, f"capability:{kind}")
        if len(assets) != 1:
            raise ValueError("accepted capability publication returned no descriptor")
        return assets[0]
    except (LookupError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc


def _descriptor_json(asset) -> dict[str, object]:
    return {
        "id": asset.id,
        "name": asset.name,
        "trust_tier": asset.trust_tier,
        "source_uri": asset.source_uri,
        "content": descriptor_content(asset),
        "definition_hash": asset.definition_hash,
        "content_hash": asset.content_hash,
    }


@capability_group.command("add-tool")
@click.option("--name", required=True, help="Tool capability name.")
@click.option("--description", default="", help="Tool description.")
@click.option(
    "--input-schema-json",
    required=True,
    type=click.Path(exists=True),
    help="JSON Schema file for tool input.",
)
@click.option(
    "--output-schema-json",
    type=click.Path(exists=True),
    default=None,
    help="Optional JSON Schema file for tool output.",
)
@click.option(
    "--version",
    default="0.1.0",
    show_default=True,
    help="Tool contract version.",
)
@click.option(
    "--max-output-bytes",
    type=click.IntRange(min=1),
    default=DEFAULT_MAX_OUTPUT_BYTES,
    show_default=True,
    help="Maximum UTF-8 result size.",
)
@descriptor_trust_option
@click.option("--source-uri", default="", help="Public source URI.")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON.")
def add_tool(
    name: str,
    description: str,
    input_schema_json: str,
    output_schema_json: str | None,
    version: str,
    max_output_bytes: int,
    trust_tier: str,
    source_uri: str,
    as_json: bool,
) -> None:
    """Create a tool capability descriptor."""
    input_schema = read_json_object(input_schema_json)
    output_schema = read_json_object(output_schema_json) if output_schema_json else {}
    try:
        validate_schema_document(input_schema, path="$.input_schema")
        validate_schema_document(output_schema, path="$.output_schema")
        ToolSpec(
            name=name,
            input_schema=input_schema,
            output_schema=output_schema,
            version=version,
            max_output_bytes=max_output_bytes,
        )
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc

    descriptor = create_tool_descriptor(
        name=name,
        description=description,
        input_schema=input_schema,
        trust_tier=trust_tier,
        source_uri=source_uri,
        output_schema=output_schema,
        version=version,
        max_output_bytes=max_output_bytes,
    )
    descriptor = _store_descriptor(descriptor, "tool")
    _emit_descriptor(descriptor, as_json)


@capability_group.command("add-memory")
@click.option("--name", required=True, help="Memory capability name.")
@click.option("--source-uri", required=True, help="Public memory source URI.")
@descriptor_trust_option
@click.option("--json", "as_json", is_flag=True, help="Output as JSON.")
def add_memory(name: str, source_uri: str, trust_tier: str, as_json: bool) -> None:
    """Create a memory capability descriptor."""
    descriptor = create_memory_descriptor(
        name=name,
        source_uri=source_uri,
        trust_tier=trust_tier,
    )
    descriptor = _store_descriptor(descriptor, "memory")
    _emit_descriptor(descriptor, as_json)


@capability_group.command("add-persona")
@click.option("--name", required=True, help="Persona capability name.")
@click.option(
    "--file",
    "file_path",
    required=True,
    type=click.Path(exists=True),
    help="Persona text file.",
)
@descriptor_trust_option
@click.option("--json", "as_json", is_flag=True, help="Output as JSON.")
def add_persona(
    name: str,
    file_path: str,
    trust_tier: str,
    as_json: bool,
) -> None:
    """Create a persona capability descriptor."""
    descriptor = create_persona_descriptor(
        name=name,
        content=Path(file_path).read_text(),
        trust_tier=trust_tier,
    )
    descriptor = _store_descriptor(descriptor, "persona")
    _emit_descriptor(descriptor, as_json)


@capability_group.command("list")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON.")
def list_capabilities(as_json: bool) -> None:
    """List tool, memory, and persona capability descriptors."""
    with query_store() as store:
        descriptors = sorted(
            (
                asset
                for asset in _query_projection(store).get_all_assets()
                if asset.name.startswith(_PREFIXES)
            ),
            key=lambda asset: (asset.name, asset.id),
        )

    emit_asset_list(
        descriptors, as_json, noun="capability descriptors", row=_descriptor_json
    )


@capability_group.command("show")
@click.argument("name", required=False)
@click.option(
    "--id", "descriptor_id", default=None, help="Select one exact descriptor ID."
)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON.")
def show_capability(name: str | None, descriptor_id: str | None, as_json: bool) -> None:
    """Show a capability descriptor by logical name, storage name, or exact ID."""
    if (name is None) == (descriptor_id is None):
        raise click.UsageError("provide exactly one of NAME or --id")
    if descriptor_id is not None and not descriptor_id.strip():
        raise click.UsageError("--id must be a non-empty descriptor ID")

    with query_store() as store:
        projection = _query_projection(store)
        if descriptor_id is not None:
            asset = projection.get_asset(descriptor_id)
            if (
                asset is None
                or asset.id != descriptor_id
                or not asset.name.startswith(_PREFIXES)
            ):
                raise click.ClickException(
                    f"No capability descriptor with ID '{descriptor_id}'"
                )
            matches = [asset]
        else:
            assert name is not None
            if name.startswith(_PREFIXES):
                matches = [
                    a for a in projection.get_assets_by_name(name) if a.name == name
                ]
            else:
                # The local projection assembles graph Assets on every query.
                # Resolve all three candidate names in one consistent view.
                names = {prefix + name for prefix in _PREFIXES}
                matches = [a for a in projection.get_all_assets() if a.name in names]
            if not matches:
                raise click.ClickException(f"No capability descriptor named '{name}'")
    if len(matches) > 1:
        choices = "\n".join(
            f"  {asset.name} version={_descriptor_version(asset)} id={asset.id}"
            for asset in sorted(matches, key=lambda item: (item.name, item.id))
        )
        raise click.ClickException(
            f"Capability selector is ambiguous; select one descriptor with --id:\n{choices}"
        )
    _emit_descriptor(matches[0], as_json)


def _descriptor_version(asset) -> str:
    try:
        content = descriptor_content(asset)
    except (TypeError, ValueError):
        return "unknown"
    version = content.get("version") if isinstance(content, dict) else None
    return version if isinstance(version, str) else "unknown"


def _emit_descriptor(asset, as_json: bool) -> None:
    data = _descriptor_json(asset)
    if as_json:
        _output_json(data)
        return

    print_descriptor(asset, data["content"])


def print_descriptor(asset, content) -> None:
    click.echo(f"id:              {asset.id}")
    click.echo(f"name:            {asset.name}")
    click.echo(f"trust_tier:      {asset.trust_tier}")
    click.echo(f"source_uri:      {asset.source_uri}")
    click.echo(f"definition_hash: {asset.definition_hash}")
    click.echo(f"content_hash:    {asset.content_hash}")
    click.echo("--- descriptor ---")
    click.echo(json.dumps(content, ensure_ascii=False, indent=2, sort_keys=True))
