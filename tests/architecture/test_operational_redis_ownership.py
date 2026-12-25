"""Operational coordination stays outside the commitment kernel."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_shared_task_views_do_not_import_cli_or_publish_effects():
    source = (ROOT / "src/aigineering/task_views.py").read_text(encoding="utf-8")
    assert "from aigineering.cli" not in source
    assert "commit_local_effect" not in source
    assert "append_runtime_record(" not in source


def test_redis_relay_uses_records_and_never_decides_claims():
    source = (ROOT / "src/aigineering/redis_collaboration.py").read_text(
        encoding="utf-8"
    )
    assert "scan_runtime_records(" in source
    for forbidden in (
        "claim_next_package(",
        "commit_ingress_batch(",
        "publish_effects(",
        "add_contract(",
    ):
        assert forbidden not in source


def test_execution_entries_sync_after_commit_and_use_redis_wakes():
    source = (ROOT / "src/aigineering/local_fleet.py").read_text(encoding="utf-8")
    assert "sync_runtime(store)" in source
    assert "collaboration_service(store).wait(" in source
    assert "read_contract_tree(store, target_contract_id)" in source


def test_local_collaboration_is_read_only_and_backend_selection_is_central():
    import tomllib

    package = ROOT / "src/aigineering"
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]
    assert all(not dep.startswith("redis") for dep in project["dependencies"])
    assert any(
        dep.startswith("redis") for dep in project["optional-dependencies"]["redis"]
    )
    for path in package.rglob("*.py"):
        if path != package / "app" / "runtime_env.py":
            assert "AIGINEERING_COLLABORATION" not in path.read_text(
                encoding="utf-8"
            ), path
    local = (package / "local_collaboration.py").read_text(encoding="utf-8")
    for forbidden in (
        "append_runtime_record(",
        "commit_ingress_batch(",
        "claim_next_package(",
        "publish_effects(",
        "add_contract(",
        "import redis",
        "get_all_contracts(",
    ):
        assert forbidden not in local


def test_optional_relay_inherits_local_reads_and_cannot_create_work():
    from aigineering.auto_collaboration import AutoCollaborationService
    from aigineering.local_collaboration import LocalCollaborationService

    assert AutoCollaborationService.wait is LocalCollaborationService.wait
    source = (ROOT / "src/aigineering/auto_collaboration.py").read_text()
    for forbidden in (
        "claim_next_package(",
        "commit_ingress_batch(",
        "publish_effects(",
        "append_runtime_record(",
        "CandidateCommitter",
    ):
        assert forbidden not in source
