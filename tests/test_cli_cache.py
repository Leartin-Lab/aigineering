"""Redis maintenance and the retired cache alias."""

from __future__ import annotations

import json

from click.testing import CliRunner

from aigineering.adapters.redis_query import QueryProjectionUnavailable
from aigineering.cli import redis as redis_cli
from aigineering.cli.main import cli


def test_redis_status_and_retired_alias(monkeypatch):
    monkeypatch.setenv("AIGINEERING_COLLABORATION", "redis")
    monkeypatch.setattr(redis_cli, "require_redis", lambda: object())
    runner = CliRunner()
    with runner.isolated_filesystem():
        redis_result = runner.invoke(cli, ["redis", "status", "--json"])
        cache_result = runner.invoke(cli, ["cache", "status", "--json"])

    assert redis_result.exit_code == 0
    assert json.loads(redis_result.output)["required"] is True
    assert cache_result.exit_code == 2
    assert "No such command" in cache_result.output


def test_redis_status_reports_required_outage_without_secrets(monkeypatch):
    monkeypatch.setenv("AIGINEERING_COLLABORATION", "redis")

    def unavailable():
        raise QueryProjectionUnavailable("Redis collaboration service unavailable")

    monkeypatch.setattr(redis_cli, "require_redis", unavailable)
    result = CliRunner().invoke(cli, ["redis", "status", "--json"])

    assert result.exit_code != 0
    payload = json.loads(result.output)
    assert payload["reason"] == "redis_unavailable"
    assert payload["required"] is True
    assert "redis://" not in result.output


def test_redis_maintenance_commands_are_discoverable():
    result = CliRunner().invoke(cli, ["redis", "--help"])
    assert result.exit_code == 0
    for command in ("status", "sync", "rebuild"):
        assert command in result.output
