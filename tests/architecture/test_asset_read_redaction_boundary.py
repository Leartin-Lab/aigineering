"""Public Asset inspection shares the canonical disclosure projection."""

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def _function(source: str, name: str) -> ast.FunctionDef:
    tree = ast.parse(source)
    return next(
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == name
    )


def test_cli_and_http_asset_reads_use_the_canonical_redaction_owner():
    directory = ROOT / "src/aigineering/cli"
    for module, command in (("asset", "asset_show"), ("behavior", "behavior_show")):
        source = (directory / f"{module}.py").read_text()
        function = ast.unparse(_function(source, command))
        assert "emit_asset_details(" in function
        assert ".content" not in function
        assert "click.echo(" not in function
        assert "_output_json(" not in function

    views = (directory / "_asset_views.py").read_text()
    renderer = _function(views, "emit_asset_details")
    assert "from aigineering.core.disclosure import redact_for_disclosure" in views
    assert ast.unparse(renderer.body[0]) == "asset = redact_for_disclosure(asset)"
    assert "asset.disclosure_view" in ast.unparse(renderer)

    server_source = (ROOT / "src/aigineering/server/app.py").read_text()
    http_function = ast.unparse(_function(server_source, "_asset_response"))
    assert (
        "from aigineering.core.disclosure import redact_for_disclosure" in server_source
    )
    assert "redact_for_disclosure(asset)" in http_function
    assert "disclosure_view=asset.disclosure_view" in http_function


def test_descriptor_views_share_disclosure_before_json_decoding():
    directory = ROOT / "src/aigineering/cli"
    views = (directory / "_asset_views.py").read_text()
    owner = _function(views, "descriptor_content")
    calls = {
        ast.unparse(node.func): node.lineno
        for node in ast.walk(owner)
        if isinstance(node, ast.Call)
    }
    assert calls["redact_for_disclosure"] < calls["json.loads"]
    for module in ("capability", "mcp", "skill"):
        source = (directory / f"{module}.py").read_text()
        assert "descriptor_content(" in source
        assert not any(
            isinstance(node, ast.Attribute) and node.attr == "content"
            for node in ast.walk(ast.parse(source))
        )
