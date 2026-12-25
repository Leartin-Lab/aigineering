"""An unreachable optional relay never changes SQLite decisions or signs work."""

import json
import os

import pytest
from click.testing import CliRunner

from aigineering.app import runtime_env as application
from aigineering.cli.main import cli
from aigineering.core.sqlite_store import SQLiteStore
from aigineering.redis_collaboration import RedisCollaborationUnavailable


@pytest.fixture
def automatic(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AIGINEERING_COLLABORATION", "auto")
    monkeypatch.setenv(
        "AIGINEERING_REDIS_URL", f"redis://private:secret@localhost:1/{tmp_path.name}"
    )
    monkeypatch.setenv("AIG_ACTOR_KEY_FILE", str(tmp_path / "keys/root.ed25519"))
    return CliRunner()


def command(runner, *args):
    result = runner.invoke(cli, [*args, "--json"])
    assert result.exit_code == 0, (result.stdout, result.stderr, result.exception)
    return json.loads(result.stdout)


def offline(*args, **kwargs):
    raise RedisCollaborationUnavailable("secret") from ConnectionRefusedError("secret")


def test_outage_backoff_commit_identity_and_catchup(automatic, monkeypatch):
    url = os.environ.get("AIG_REDIS_TEST_URL")
    if not url:
        pytest.skip("set AIG_REDIS_TEST_URL for isolated catch-up")
    from aigineering import auto_collaboration

    monkeypatch.setenv("AIGINEERING_REDIS_URL", url)
    now = [1000.0]
    monkeypatch.setattr(auto_collaboration, "monotonic", lambda: now[0])
    attempts = []
    with monkeypatch.context() as patch:

        def unavailable(*args, **kwargs):
            attempts.append(True)
            offline()

        patch.setattr(application, "require_redis", unavailable)
        command(automatic, "domain", "init")
        published = automatic.invoke(
            cli, ["task", "create", "--name", "offline", "--output", "report", "--json"]
        )
        assert published.exit_code == 0, published.stdout
        task = json.loads(published.stdout)["contract_id"]
        assert "secret" not in published.output
        assert "relay_pending" in published.stderr and task in published.stderr
        assert "receipt_id" in published.stderr and "head_id" in published.stderr
        command(automatic, "task", "board")
        assert len(attempts) == 1
        diagnostic = command(automatic, "collaboration", "status")
        assert diagnostic["mode"] == "auto" and diagnostic["pending"]
        assert diagnostic["watermark"] is None
        local = command(automatic, "task", "events", task)
        command(automatic, "run", "--task", task, "--worker", "mock")
        assert command(automatic, "task", "status", task)["status"] == "completed"
    now[0] += 60
    with SQLiteStore(".aig/store.db", read_only=True) as store:
        revision = store.get_runtime_revision()
    current = command(automatic, "task", "events", task)
    assert current["data"][: len(local["data"])] == local["data"]
    status = command(automatic, "collaboration", "status")
    assert status["watermark"] == revision and status["pending"] is False
    monkeypatch.setenv("AIGINEERING_COLLABORATION", "redis")
    assert command(automatic, "task", "events", task) == current
    with SQLiteStore(".aig/store.db", read_only=True) as store:
        assert store.get_runtime_revision() == revision


def test_local_status_and_auto_http_failure_after_commit(automatic, monkeypatch):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from aigineering.server.app import app
    from aigineering.core.domain import load_genesis
    from aigineering.local_identity import load_actor_signer
    from aigineering.protocol.candidate import (
        candidate_proposal_to_dict,
        create_candidate_proposal,
    )
    from aigineering.protocol.effect_builders import contract_declaration_effect
    from aigineering.app.task_ops import prepare_task_contract

    monkeypatch.setenv("AIGINEERING_COLLABORATION", "local")
    command(automatic, "domain", "init")
    assert command(automatic, "collaboration", "status")["pending"] is False
    with SQLiteStore(".aig/store.db", read_only=True) as store:
        genesis = load_genesis(store)
    key = genesis.root_keys[0]
    task = prepare_task_contract(
        {"outputs": ("result",), "name": "example", "budget": 3}
    )
    candidate = create_candidate_proposal(
        domain_id=genesis.id,
        actor_id=key.actor_id,
        key_id=key.key_id,
        effects=(contract_declaration_effect(task),),
        signer=load_actor_signer(),
        idempotency_key="auto-test",
    )
    monkeypatch.setenv("AIGINEERING_COLLABORATION", "auto")
    monkeypatch.setattr(application, "require_redis", lambda *args: object())

    class Interrupted:
        status = staticmethod(offline)

        def sync(self):
            offline()

    monkeypatch.setattr(
        application, "redis_collaboration_service", lambda *_a, **_k: Interrupted()
    )
    monkeypatch.setenv("AIGINEERING_OPERATOR_TOKEN", "test-op-token")
    op_headers = {"Authorization": "Bearer test-op-token"}
    with TestClient(app) as client:
        response = client.post("/contracts", json=candidate_proposal_to_dict(candidate))
        assert response.status_code == 503, response.text
        body = response.json()
        assert body["outcome"] == "pending_relay"
        assert body["code"] == "redis_sync_pending"
        assert body["relay_pending"] is True
        assert body["facts_retained"] is True
        assert body["candidate_accepted"] is True
        assert body["identifiers"]["candidate_id"] == candidate.id
        assert "secret" not in response.text
        assert "secret" not in str(response.headers)
        selected = body["identifiers"]["contract_ids"][0]
        assert (
            client.get("/contracts/" + selected, headers=op_headers).status_code == 200
        )
        assert (
            client.get("/collaboration/status", headers=op_headers).json()["data"][
                "pending"
            ]
            is True
        )
    with SQLiteStore(".aig/store.db", read_only=True) as store:
        assert store.get_contract(selected) is not None


@pytest.mark.parametrize(
    "reason",
    [
        "source_diverged",
        "projection_inconsistent",
        "metadata_invalid",
        "schema_mismatch",
    ],
)
def test_auto_does_not_hide_corrupt_feed(automatic, monkeypatch, reason):
    monkeypatch.setenv("AIGINEERING_COLLABORATION", "local")
    command(automatic, "domain", "init")
    monkeypatch.setenv("AIGINEERING_COLLABORATION", "auto")

    class Broken:
        def sync(self):
            raise RedisCollaborationUnavailable("Invalid relay", reason=reason)

    monkeypatch.setattr(
        application, "redis_collaboration_service", lambda *_a, **_k: Broken()
    )
    with SQLiteStore(".aig/store.db", read_only=True) as store:
        with pytest.raises(RedisCollaborationUnavailable) as exc:
            application.collaboration_service(store).sync()
        assert exc.value.reason == reason


def test_auto_does_not_hide_bad_credentials_or_configuration(automatic, monkeypatch):
    from redis.exceptions import AuthenticationError

    def denied(*args):
        raise RedisCollaborationUnavailable(
            "Invalid credentials"
        ) from AuthenticationError("secret")

    monkeypatch.setattr(application, "require_redis", denied)
    result = automatic.invoke(cli, ["domain", "init", "--json"])
    assert result.exit_code == 1
    assert "secret" not in result.output
    assert not os.path.exists(".aig/store.db")
