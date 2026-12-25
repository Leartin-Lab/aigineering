"""CLI commands for loading skill descriptor/content assets."""

from __future__ import annotations

import json

import click

from aigineering.app.runtime_env import query_store
from aigineering.cli._common import _output_json, _persistent_store, _query_projection
from aigineering.cli._asset_views import descriptor_content
from aigineering.cli._candidate import publish_cli_asset
from aigineering.core.skill_loader import SkillLoader


@click.group("skill")
def skill_group() -> None:
    """Load and inspect skill assets."""


@skill_group.command("load")
@click.argument("directory", type=click.Path(exists=True, file_okay=False))
@click.option("--json", "as_json", is_flag=True, help="Output as JSON.")
def skill_load(directory: str, as_json: bool) -> None:
    """Load skills from DIRECTORY into the local store."""
    store = _persistent_store()
    loader = SkillLoader()
    try:
        manifests = loader.scan([directory])
        assets = []
        for asset in loader.build_assets():
            assets.extend(publish_cli_asset(store, asset, "skill"))
    except ValueError as e:
        raise click.ClickException(str(e)) from e

    result = {
        "loaded_manifests": [m.name for m in manifests],
        "asset_ids": [a.id for a in assets],
        "asset_names": [a.name for a in assets],
    }
    if as_json:
        _output_json(result)
    else:
        click.echo(f"Loaded {len(manifests)} skill(s).")
        for name in result["asset_names"]:
            click.echo(f"  {name}")


@skill_group.command("list")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON.")
def skill_list(as_json: bool) -> None:
    """List skill capability descriptors in the local store."""
    with query_store() as store:
        skills = [
            a
            for a in _query_projection(store).get_all_assets()
            if a.name.startswith("_skill_capability_")
        ]
    result = []
    for asset in skills:
        try:
            content = descriptor_content(asset)
        except json.JSONDecodeError:
            content = {}
        if not isinstance(content, dict):
            content = {}
        result.append(
            {
                "id": asset.id,
                "name": asset.name,
                "skill": content.get("name", asset.name),
                "trust_tier": asset.trust_tier,
                "content_hash": content.get("content_hash", ""),
            }
        )

    if as_json:
        _output_json(result)
    else:
        if not result:
            click.echo("No skills found.")
            return
        for row in result:
            click.echo(f"{row['id'][:20]:<22} {row['trust_tier']:<12} {row['skill']}")
