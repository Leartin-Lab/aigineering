from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_acceptance_view_is_read_only_and_does_not_expose_asset_content():
    source = (ROOT / "src/aigineering/app/acceptance.py").read_text()
    assert "store.add_" not in source
    assert '"content"' not in source
    assert "read_task_facts" in source
    assert "selected_output_assets" in source


def test_producer_evidence_is_shared_and_indexed():
    root = ROOT / "src/aigineering"
    proof = (root / "app/acceptance.py").read_text()
    assert "validate_asset_publication(" in proof
    assert "validate_claim_submission(" in proof
    assert "validate_output_producer(" in proof
    for module in ("asset_trace.py", "app/acceptance.py"):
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
