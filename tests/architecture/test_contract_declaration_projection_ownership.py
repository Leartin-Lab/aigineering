"""The bounded declaration reader stays an optional Store adapter concern."""

from aigineering.core.store import CandidateCommitStore, StoreProtocol


def test_projection_reader_is_optional_and_not_a_required_store_protocol_member():
    assert "read_contract_declaration_projection_inputs" not in StoreProtocol.__dict__
    assert "read_contract_declaration_projection_inputs" not in (
        CandidateCommitStore.__dict__
    )


def test_effect_projectors_do_not_query_the_store_for_projection_inputs():
    import inspect

    from aigineering.core import effect_projectors

    source = inspect.getsource(effect_projectors)
    assert "read_contract_declaration_projection_inputs" not in source
    assert "get_all_contracts(" not in source
    assert "scan_runtime_records(" not in source


def test_read_hints_and_output_matching_share_pure_helpers_without_projectors():
    import ast
    import inspect

    from aigineering.core import (
        acceptance,
        declaration_bindings,
        effect_projectors,
        output_satisfaction,
        output_shape,
        projection_context,
        proposal_fields,
    )

    forbidden = {"acceptance", "effect_projectors"}
    for owner in (
        output_shape,
        output_satisfaction,
        declaration_bindings,
        projection_context,
        proposal_fields,
    ):
        for node in ast.walk(ast.parse(inspect.getsource(owner))):
            if isinstance(node, ast.ImportFrom):
                assert forbidden.isdisjoint((node.module or "").split(".")), owner
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    assert forbidden.isdisjoint(alias.name.split(".")), owner

    for owner in (acceptance, output_satisfaction):
        assert owner.validate_output_shape is output_shape.validate_output_shape
    parse = proposal_fields.contract_from_payload
    assert projection_context.contract_from_payload is parse
    for owner in (effect_projectors, declaration_bindings):
        assert owner._contract_from_payload is parse
        assert owner.proposed_asset_creator is proposal_fields.proposed_asset_creator
        assert owner.proposed_asset_identity is proposal_fields.proposed_asset_identity
