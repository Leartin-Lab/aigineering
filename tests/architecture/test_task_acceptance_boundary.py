from pathlib import Path


def test_acceptance_view_is_read_only_and_does_not_expose_asset_content():
    source = Path("src/aigineering/task_acceptance.py").read_text()
    assert "store.add_" not in source
    assert '"content"' not in source
    assert "read_task_facts" in source
    assert "selected_output_assets" in source


def test_producer_evidence_is_shared_and_indexed():
    root = Path("src/aigineering")
    proof = (root / "asset_provenance.py").read_text()
    assert "validate_asset_publication(" in proof
    assert "validate_claim_submission(" in proof
    assert "validate_output_producer(" in proof
    for module in ("asset_trace.py", "task_acceptance.py"):
        source = (root / module).read_text()
        assert "asset_production(store, asset)" in source
        for forbidden in (
            "scan_runtime_records(",
            "get_all_assets(",
            "get_all_contracts(",
            "asset.source_uri",
            "asset.created_by",
        ):
            assert forbidden not in source + proof
