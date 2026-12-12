from pathlib import Path


def test_acceptance_view_is_read_only_and_does_not_expose_asset_content():
    source = Path("src/aigineering/task_acceptance.py").read_text()
    assert "store.add_" not in source
    assert '"content"' not in source
    assert "read_task_facts" in source
    assert "selected_output_assets" in source
