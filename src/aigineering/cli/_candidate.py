"""Publish local CLI Candidates through the shared commitment owner."""

from aigineering.local_publication import (
    commit_local_effect,
    commit_local_effects,
    require_accepted,
)
from aigineering.protocol.effect_builders import asset_proposal_effect
from aigineering.protocol.types import Asset

__all__ = [
    "publish_cli_asset",
    "commit_local_effect",
    "commit_local_effects",
    "require_accepted",
]


def publish_cli_asset(store, asset: Asset, namespace: str):
    """Publish one proposal, preserving each command's replay namespace."""
    return require_accepted(
        commit_local_effect(
            store,
            asset_proposal_effect(asset),
            idempotency_key=f"{namespace}:{asset.id}",
        )
    ).assets
