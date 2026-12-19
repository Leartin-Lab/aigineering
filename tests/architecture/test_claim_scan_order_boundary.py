from __future__ import annotations

import inspect

from aigineering import runtime


def test_scan_order_hook_is_runtime_only_and_optional():
    source = inspect.getsource(runtime)
    signature = inspect.signature(runtime.claim_next_package)
    parameter = signature.parameters["order_contract_ids"]

    assert parameter.default is None
    assert "priority" not in source.lower()
    assert "aigineering.plugins.task_priority" not in source
    assert "_reorder_routed_contracts" in source


def test_candidate_discovery_is_between_maintenance_and_canonical_checks():
    source = inspect.getsource(runtime.claim_next_package)
    assert (
        source.index("authenticate_worker_command(")
        < source.index("process_expired_claims(")
        < source.index("get_claim_candidate_ids")
        < source.index("project_claim_view(")
        < source.index("compute_disclosure(")
        < source.index("store.claim_contract(")
    )
    assert "redis" not in inspect.getsource(runtime).lower()
