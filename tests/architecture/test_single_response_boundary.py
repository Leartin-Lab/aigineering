from pathlib import Path


def test_single_response_mode_is_owned_by_llm_adapter_and_fleet_config():
    source = Path("src/aigineering/agent/llm.py").read_text()
    fleet = Path("src/aigineering/fleet_config.py").read_text()
    assert "single_response" in source
    assert "single_response" in fleet
    assert "parse_action(normalized_content)" in source
