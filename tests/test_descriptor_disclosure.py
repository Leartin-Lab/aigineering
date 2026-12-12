"""Descriptor inspection cannot parse or expose hidden Asset content."""

from dataclasses import replace
import json

from click.testing import CliRunner
import pytest

from aigineering.cli.main import cli
from aigineering.core.capability_descriptors import (
    create_mcp_descriptor,
    create_skill_descriptor,
    create_tool_descriptor,
)
from aigineering.core.sqlite_store import SQLiteStore
from conftest import candidate_runtime


@pytest.mark.parametrize("view", ["original", "redacted", "transformed"])
def test_descriptor_disclosure_applies_before_decoding_and_selection(view, monkeypatch):
    runner = CliRunner()
    monkeypatch.setenv("AIGINEERING_COLLABORATION", "local")
    with runner.isolated_filesystem(), SQLiteStore(".aig/store.db") as store:
        publisher = candidate_runtime(store)
        tool = create_tool_descriptor("review", "tool-marker", {}, version="1.2.345")
        mcp = create_mcp_descriptor("review", "urn:review", tool_name="mcp-marker")
        skill = create_skill_descriptor("review", "body")
        body_hash = json.loads(skill.content)["content_hash"]
        for asset in (tool, mcp, skill):
            publisher.accept_asset(replace(asset, disclosure_view=view))
        before = store.get_runtime_revision()
        visible = view == "original"
        for kind, marker in (("capability", "tool-marker"), ("mcp", "mcp-marker")):
            for flags in ([], ["--json"]):
                result = runner.invoke(cli, [kind, "show", "review", *flags])
                assert result.exit_code == 0, result.output
                assert (marker in result.output) == visible
                if not visible:
                    assert "[redacted]" in result.output
            if not visible:
                assert json.loads(result.output)["content"] == "[redacted]"
        listed = runner.invoke(cli, ["capability", "list", "--json"])
        assert listed.exit_code == 0, listed.output
        assert ("tool-marker" in listed.output) == visible
        skills = runner.invoke(cli, ["skill", "list", "--json"])
        assert skills.exit_code == 0, skills.output
        row = json.loads(skills.output)[0]
        assert row["skill"] == ("review" if visible else skill.name)
        assert row["content_hash"] == (body_hash if visible else "")
        assert store.get_runtime_revision() == before

        publisher.accept_asset(create_tool_descriptor("review", "other", {}))
        ambiguous = runner.invoke(cli, ["capability", "show", "review"])
        assert ambiguous.exit_code == 1
        assert "ambiguous" in ambiguous.output
        assert ("version=1.2.345" in ambiguous.output) == visible
        assert ("version=unknown" in ambiguous.output) == (not visible)
