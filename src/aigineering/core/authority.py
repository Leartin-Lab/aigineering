"""Authority checker — the commitment boundary."""

from __future__ import annotations

RESERVED_PREFIXES: frozenset[str] = frozenset(
    {
        "_sys_",
        "_skill_",
        "_memory_",
        "_soul_",
        "_mcp_",
        "_tool_obs_",
        "_tool_call_",
        "_tool_capability_",
        "_plan_result_",
        "_replan_result_",
        "_fail_result_",
        "_fail_context_",
        "_sufficiency_result_",
        "_file_content_",
        "_method_ctx_",
        "_context_overflow_report_",
        "_label_missing_",
        "_provider_config_",
        "_replan_report_",
        "_fail_report_",
        "_retry_",
        "_persona_",
        "_north_star_",
    }
)


def matched_reserved_prefix(
    name: str, prefixes: frozenset[str] = RESERVED_PREFIXES
) -> str | None:
    """Return the canonical reserved prefix matched by *name*, if any."""
    for prefix in prefixes:
        if name.startswith(prefix):
            return prefix
        if prefix.endswith("_") and name == prefix.rstrip("_"):
            return prefix
    return None


def validate_reserved_name_authority(
    name: str,
    actor_capabilities: tuple[str, ...] | frozenset[str],
    delegated_names: tuple[str, ...] | frozenset[str] = (),
) -> None:
    """Require protected publication authority for a reserved asset name."""
    if (
        matched_reserved_prefix(name) is not None
        and "asset.publish.protected" not in actor_capabilities
        and name not in delegated_names
    ):
        raise ValueError(
            f"reserved Asset name {name!r} requires 'asset.publish.protected' "
            "or exact parent minting authority"
        )


def _is_protected_name(name: str) -> bool:
    return matched_reserved_prefix(name) is not None


class ReservedNamespaceError(ValueError):
    """Raised when an asset name collides with a reserved runtime prefix."""

    def __init__(self, name: str, prefix: str) -> None:
        self.name = name
        self.prefix = prefix
        super().__init__(
            f"Asset name {name!r} collides with reserved prefix {prefix!r}"
        )
