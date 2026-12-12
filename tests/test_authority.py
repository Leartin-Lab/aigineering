"""Protected namespaces use the same authority check as effect projection."""

import pytest
from fixtures.signed_output import signed_output

from aigineering.core.authority import (
    RESERVED_PREFIXES,
    validate_reserved_name_authority,
)
from aigineering.core.commitment import CandidateCommitter
from aigineering.core.control_plane import build_control_plane_contract


@pytest.mark.parametrize("prefix", sorted(RESERVED_PREFIXES))
def test_every_reserved_prefix_requires_exact_authority(prefix):
    name = f"{prefix}test_asset"
    for protected in (name, prefix.rstrip("_")):
        with pytest.raises(ValueError, match="reserved Asset name"):
            validate_reserved_name_authority(
                protected, ("worker.submit",), (protected + "-other",)
            )
        validate_reserved_name_authority(protected, ("worker.submit",), (protected,))
        validate_reserved_name_authority(protected, ("asset.publish.protected",))


@pytest.mark.parametrize(
    "name",
    [
        "_fail_context_contract",
        "_tool_obs_test",
        "_tool_call_test",
        "_sys_secret",
        "_mcp_system",
    ],
)
def test_worker_cannot_mix_protected_names_into_ordinary_output(
    temp_sqlite_store, name
):
    store = temp_sqlite_store
    proposal = signed_output(store, f"report: ok\n{name}: hidden")
    decision = CandidateCommitter(store, store).commit(proposal)
    assert not decision.accepted and not store.get_all_assets()
    (rejection,) = (
        r for r in decision.runtime_records if r.record_type == "candidate.rejected"
    )
    assert "reserved Asset name" in rejection.payload["reason"]
    assert name in rejection.payload["reason"]


@pytest.mark.parametrize(
    "policy", [{}, {"minimum_trust_tier": "observed"}, {"reserved_prefixes": []}]
)
def test_input_policy_cannot_relax_output_authority(policy):
    with pytest.raises(ValueError, match="protected prefix"):
        build_control_plane_contract(
            name="ordinary", outputs=("_sys_config",), sensitive_input_policy=policy
        )
