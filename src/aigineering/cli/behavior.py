"""CLI commands for behavior prompt asset injection and inspection.

Behavior assets are lightweight promptable instructions (not executable
skills).  They carry content (e.g. Markdown from a file), trust-tier
metadata, and are resolved via ``behavior:{name}`` labels.
"""

from __future__ import annotations

from pathlib import Path

import click

from aigineering.app.runtime_env import query_store
from aigineering.cli._asset_views import (
    emit_asset_details,
    emit_asset_list,
    emit_injected_asset,
)
from aigineering.cli._common import _persistent_store, _query_projection
from aigineering.cli._candidate import publish_cli_asset
from aigineering.core.control_plane import build_control_plane_asset


BEHAVIOR_PREFIX = "behavior:"


@click.group("behavior")
def behavior_group() -> None:
    """Manage behavior prompt assets (behaviour instructions)."""
    pass


@behavior_group.command("add")
@click.option(
    "--name", required=True, help="Behavior name (stored as behavior:<name>)."
)
@click.option(
    "--file",
    "file_path",
    type=click.Path(exists=True),
    required=True,
    help="Path to a Markdown (or text) file with the behaviour content.",
)
@click.option(
    "--trust-tier",
    default="human",
    show_default=True,
    help="Trust tier for the behaviour asset.",
)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON.")
def behavior_add(
    name: str,
    file_path: str,
    trust_tier: str,
    as_json: bool,
) -> None:
    """Add a behaviour prompt asset from a file.

    The asset is stored under the name ``behavior:<name>`` so that
    contracts labelled with ``behavior:<name>`` receive it during
    disclosure.
    """
    asset_name = f"{BEHAVIOR_PREFIX}{name}"
    content = Path(file_path).read_text()

    store = _persistent_store()
    try:
        proposal = build_control_plane_asset(
            name=asset_name,
            content=content,
            origin="human",
            trust_tier=trust_tier,
            source_uri=str(Path(file_path).resolve()),
            promptable=True,
            content_type="text",
        )
        asset = publish_cli_asset(store, proposal, "asset")[0]
    except (LookupError, ValueError) as e:
        raise click.ClickException(str(e)) from e

    emit_injected_asset(asset, as_json, source=file_path)


@behavior_group.command("list")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON.")
def behavior_list(as_json: bool) -> None:
    """List all behaviour prompt assets in the store."""
    with query_store() as store:
        all_assets = _query_projection(store).get_all_assets()
    behavior_assets = [a for a in all_assets if a.name.startswith(BEHAVIOR_PREFIX)]

    emit_asset_list(
        behavior_assets, as_json, noun="behaviour assets", prefix=BEHAVIOR_PREFIX
    )


@behavior_group.command("show")
@click.argument("name")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON.")
def behavior_show(name: str, as_json: bool) -> None:
    """Show a behaviour prompt asset by name.

    NAME may be given with or without the ``behavior:`` prefix.
    """
    if not name.startswith(BEHAVIOR_PREFIX):
        name = f"{BEHAVIOR_PREFIX}{name}"

    with query_store() as store:
        matches = _query_projection(store).get_assets_by_name(name)
    if not matches:
        raise click.ClickException(f"No behaviour asset named '{name}'")

    emit_asset_details(matches[0], as_json, behavior=True)
