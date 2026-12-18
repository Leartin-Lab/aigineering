"""Pure Contract admission policy shared by Candidate and compatibility paths."""

from __future__ import annotations

from collections.abc import Mapping

from aigineering.core.activation import validate_execution_activation
from aigineering.core.authority import matched_reserved_prefix
from aigineering.core.ids import validate_contract_identity
from aigineering.core.input_bindings import (
    input_asset_bindings,
    validate_input_asset_binding_targets,
)
from aigineering.core.output_satisfaction import validate_output_requirements
from aigineering.protocol.types import Contract


def validate_acceptance_policy(contract: Contract) -> None:
    policy = contract.acceptance_policy
    if policy is None:
        return
    if not isinstance(policy, Mapping):
        raise ValueError("Contract acceptance_policy must be an object")
    validate_output_requirements(contract)
    mode = policy.get("mode")
    if mode not in {"mechanical", "independent"}:
        raise ValueError(
            "Contract acceptance_policy.mode must be 'mechanical' or 'independent'"
        )
    if mode == "independent":
        if "output_source" in policy:
            raise ValueError(
                "independent acceptance_policy cannot declare output_source"
            )
        policy_version = policy.get("policy_version")
        if not isinstance(policy_version, str) or not policy_version:
            raise ValueError(
                "independent acceptance_policy.policy_version must be a string"
            )
    elif "output_source" in policy:
        output_source = policy.get("output_source")
        if output_source != "contract_tree" or not isinstance(output_source, str):
            raise ValueError(
                "mechanical acceptance_policy.output_source must be 'contract_tree'"
            )
    required = policy.get("required_attestations", 1)
    if required != 1 or isinstance(required, bool):
        raise ValueError(
            "v0.5 Contract acceptance_policy.required_attestations must equal 1"
        )
    for field_name in (
        "verifier_capabilities",
        "rubric_asset_ids",
        "evidence_asset_ids",
    ):
        values = policy.get(field_name, ())
        if not isinstance(values, (list, tuple)) or not all(
            isinstance(value, str) and value for value in values
        ):
            raise ValueError(f"Contract acceptance_policy.{field_name} must be strings")
        if tuple(values) != tuple(sorted(set(values))):
            raise ValueError(
                f"Contract acceptance_policy.{field_name} must be sorted and unique"
            )


def validate_contract_commitment(
    contract: Contract,
    *,
    require_canonical_v3: bool = True,
    assets: tuple | list | None = None,
) -> None:
    if require_canonical_v3 and not contract.id.startswith(
        ("task:v3:", "task:v4:", "task:v5:", "task:v6:")
    ):
        raise ValueError(
            "Candidate contracts require a canonical task:v3 identity "
            "or newer canonical identity"
        )
    validate_contract_identity(contract)
    input_asset_bindings(contract.sensitive_input_policy)
    if assets is not None:
        validate_input_asset_binding_targets(contract, assets)
    validate_acceptance_policy(contract)
    validate_execution_activation(contract.activation)
    for output_name in contract.outputs:
        prefix = matched_reserved_prefix(output_name)
        if prefix is not None and output_name not in contract.minting_authority:
            raise ValueError(
                f"Contract output {output_name!r} uses protected prefix {prefix!r} "
                "without minting authority"
            )


def declaration_outputs(outputs: object) -> tuple[str, ...]:
    """Reject scalar strings before a sequence conversion can split them."""
    if not isinstance(outputs, (list, tuple)) or not all(
        isinstance(name, str) for name in outputs
    ):
        raise ValueError("Contract outputs must be an array of names")
    return tuple(outputs)


def validate_task_declaration(
    contract: Contract, *, assets: tuple | list | None = None
) -> None:
    """Validate new work without applying today's output rules to historical evidence."""
    validate_contract_commitment(contract, assets=assets)
    if not contract.outputs or any(
        not isinstance(name, str) or not name or name.strip() != name
        for name in contract.outputs
    ):
        raise ValueError(
            "Declare at least one output. Names must be nonempty with no leading or trailing whitespace."
        )
    if len(set(contract.outputs)) != len(contract.outputs):
        raise ValueError("Each output name must be unique")
