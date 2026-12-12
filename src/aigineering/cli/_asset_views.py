"""Shared CLI Asset rendering with canonical disclosure for content reads."""

import json

import click

from aigineering.cli._common import _output_json
from aigineering.core.disclosure import redact_for_disclosure
from aigineering.protocol.types import Asset


def asset_summary(asset: Asset) -> dict:
    return {"id": asset.id, "name": asset.name, "trust_tier": asset.trust_tier}


def emit_injected_asset(
    asset: Asset, as_json: bool, *, source: str | None = None
) -> None:
    if as_json:
        _output_json(asset_summary(asset))
        return
    label = "Asset" if source is None else "Behaviour asset"
    click.echo(f"{label} injected: {asset.name} ({asset.id[:16]}...)")
    click.echo(f"  trust_tier: {asset.trust_tier}")
    if source is not None:
        click.echo(f"  source:     {source}")


def _asset_row(asset: Asset) -> dict:
    return {**asset_summary(asset), "origin": asset.origin}


def emit_asset_list(
    assets, as_json: bool, *, noun="assets", prefix="", row=_asset_row
) -> None:
    if as_json:
        _output_json([row(asset) for asset in assets])
    elif not assets:
        click.echo(f"No {noun} found.")
    else:
        for asset in assets:
            name = asset.name.removeprefix(prefix)
            click.echo(f"{asset.id[:20]:<22} {asset.trust_tier:<12} {name}")


def emit_asset_details(asset: Asset, as_json: bool, *, behavior: bool = False) -> None:
    asset = redact_for_disclosure(asset)
    if as_json:
        data = {
            "id": asset.id,
            "name": asset.name,
            "content": asset.content,
            "content_type": asset.content_type,
            "origin": asset.origin,
            "trust_tier": asset.trust_tier,
            "source_uri": asset.source_uri,
            "promptable": asset.promptable,
        }
        if not behavior:
            data["disclosure_view"] = asset.disclosure_view
        data.update(
            signed_by=asset.signed_by,
            definition_hash=asset.definition_hash,
            content_hash=asset.content_hash,
        )
        _output_json(data)
        return
    click.echo(f"id:              {asset.id}")
    click.echo(f"name:            {asset.name}")
    click.echo(f"origin:          {asset.origin}")
    click.echo(f"trust_tier:      {asset.trust_tier}")
    click.echo(f"promptable:      {asset.promptable}")
    if not behavior:
        click.echo(f"disclosure_view: {asset.disclosure_view}")
    click.echo(f"definition_hash: {asset.definition_hash}")
    click.echo(f"content_hash:    {asset.content_hash}")
    if behavior:
        click.echo(f"source_uri:      {asset.source_uri}")
    click.echo("--- content ---")
    click.echo(asset.content)


def descriptor_content(asset: Asset) -> object:
    """Only decode original content. A hidden descriptor has no visible fields."""
    asset = redact_for_disclosure(asset)
    if asset.disclosure_view != "original":
        return asset.content
    return json.loads(asset.content)
