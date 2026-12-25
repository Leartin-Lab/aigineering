"""Workspace inspection must never initialize or upgrade the fact store."""

import json
import sqlite3
from pathlib import Path

import pytest
from click.testing import CliRunner

from aigineering.cli.main import cli
from aigineering.core.sqlite_store import SQLiteStore


@pytest.fixture(params=["missing", "old"])
def workspace(request, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AIGINEERING_COLLABORATION", "local")
    path = Path(".aig/store.db")
    if request.param == "missing":
        yield "workspace_uninitialized"
        assert not path.parent.exists()
        return
    # Keep a usable file and change only the schema fence, so a writer could
    # silently upgrade this database instead of rejecting the read.
    with SQLiteStore(str(path)):
        pass
    db = sqlite3.connect(path)
    with db:
        db.execute("UPDATE schema_version SET version=21")
    db.close()
    before = path.read_bytes()
    yield "incompatible_store_schema"
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "args",
    [
        "task acceptance id",
        "graph contents",
        "graph definitions",
        "graph assertions",
        "asset ls",
        "asset show item",
        "asset versions item",
        "asset lineage item",
        "asset trace id",
        "skill list",
        "mcp list",
        "mcp show item",
        "capability list",
        "capability show item",
        "behavior list",
        "behavior show item",
        "method show id",
        "method inspect id",
        "verify hash --definition-hash id",
        "verify replacements",
    ],
)
def test_cli_read_errors_are_structured_and_leave_workspace_alone(workspace, args):
    result = CliRunner().invoke(cli, [*args.split(), "--json"])
    assert result.exit_code == 1
    assert json.loads(result.stdout)["error"] == workspace


def test_recovery_listing_preserves_workspace_and_empty_result(workspace):
    result = CliRunner().invoke(cli, ["recover", "--json"])
    if workspace == "workspace_uninitialized":
        assert result.exit_code == 0
        assert json.loads(result.stdout) == {
            "recovery_required": [],
            "cancelled": [],
            "recreated": [],
        }
    else:
        assert result.exit_code == 1
        assert json.loads(result.stdout)["error"] == workspace


@pytest.mark.parametrize("args", ["show id", "lineage id", "export id --output report"])
def test_artifact_inspection_does_not_upgrade_store(workspace, args):
    result = CliRunner().invoke(cli, ["artifact", *args.split()])
    assert result.exit_code == 1
    assert "Error:" in result.output
    assert not Path("report").exists()


@pytest.mark.parametrize(
    "path",
    [
        "/graph/contents",
        "/graph/definitions",
        "/graph/assertions",
    ],
)
def test_deleted_graph_routes_return_404(workspace, path, client):
    response = client.get(path, headers={"Authorization": "Bearer test-op-token"})
    assert response.status_code == 404


@pytest.mark.parametrize(
    "path",
    [
        "/assets",
        "/assets/name",
        "/assets/name/versions",
        "/contracts",
        "/contracts/id",
        "/contracts/id/acceptance",
        "/replacement-claims",
    ],
)
def test_http_read_errors_preserve_workspace(workspace, path, client):
    response = client.get(path, headers={"Authorization": "Bearer test-op-token"})
    assert response.status_code == (
        404 if workspace == "workspace_uninitialized" else 409
    )
    body = response.json()
    assert body["outcome"] == "business_failure"
    assert body["code"] == workspace


def test_query_store_pins_read_only_revision_during_another_commit(
    tmp_path, monkeypatch
):
    from conftest import candidate_runtime
    from aigineering.app.runtime_env import query_store
    from aigineering.core.control_plane import build_control_plane_asset

    monkeypatch.chdir(tmp_path)
    with SQLiteStore(".aig/store.db") as writer:
        runtime = candidate_runtime(writer)
        with query_store() as reader:
            before = reader.get_runtime_revision()
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                reader._conn.execute("DELETE FROM assets WHERE 0")
            published = runtime.accept_asset(
                build_control_plane_asset(name="concurrent", content="next")
            )
            assert writer.get_runtime_revision() > before
            assert reader.get_runtime_revision() == before
            assert reader.get_asset(published.id) is None
        with query_store() as reader:
            assert reader.get_asset(published.id) == published


@pytest.fixture
def client(monkeypatch):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from aigineering.server.app import app

    monkeypatch.setenv("AIGINEERING_OPERATOR_TOKEN", "test-op-token")
    return TestClient(app)


def test_trace_retains_session_only_fallback_but_rejects_incompatible_store(
    workspace, client
):
    response = client.get("/trace", headers={"Authorization": "Bearer test-op-token"})
    if workspace == "workspace_uninitialized":
        assert response.status_code == 200
        assert response.json()["ok"] is True
        assert response.json()["data"]["entries"] == []
    else:
        assert response.status_code == 409
        assert response.json()["code"] == workspace


def test_strict_graph_reads_still_require_relay(tmp_path, monkeypatch, client):
    from aigineering.redis_collaboration import RedisCollaborationUnavailable

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AIGINEERING_COLLABORATION", "redis")

    def unavailable():
        raise RedisCollaborationUnavailable("unavailable")

    monkeypatch.setattr("aigineering.app.runtime_env.require_redis", unavailable)
    result = CliRunner().invoke(cli, ["graph", "definitions", "--json"])
    assert result.exit_code == 1
    assert json.loads(result.stdout)["error"] == "redis_unavailable"
    response = client.get(
        "/contracts", headers={"Authorization": "Bearer test-op-token"}
    )
    assert response.status_code == 503
    assert response.json()["code"] == "redis_unavailable"
    assert not Path(".aig").exists()
