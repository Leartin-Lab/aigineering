"""Offline Store upgrade safety, backup recovery and CLI output boundaries."""

from __future__ import annotations

import errno
import hashlib
import inspect
import json
import os
import re
import shutil
import sqlite3
import stat
from pathlib import Path

import pytest
from click.testing import CliRunner
from conftest import candidate_runtime

import aigineering.runtime_upgrade as runtime_upgrade
from aigineering.cli.domain import domain_group
from aigineering.core.control_plane import build_control_plane_contract
from aigineering.core.integrity import check_store_integrity
from aigineering.core.replay import replay_session
from aigineering.core.session import SessionStore, session_trace_path
from aigineering.core.sqlite_migrations import CURRENT_SCHEMA_VERSION, SQLiteMigrator
from aigineering.core.sqlite_store import SQLiteStore
from aigineering.diagnostics import verify_reconstruction
from aigineering.protocol.types import Asset, Session
from aigineering.protocol.wire import trace_entry_to_dict

BACKUP_NAME = re.compile(r"schema-[0-9]+-[0-9]+\.db\Z")
SECRET_MARKERS = (
    "/private/abs/path/store.db",
    "SELECT * FROM sealed_values",
    "password=hunter2",
    "sealed:SENTINEL",
    "PRIVATE_RAW_EXCEPTION",
)


def _signed_store(path: Path) -> tuple[Path, tuple[str, ...]]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with SQLiteStore(str(path)) as store:
        setup = candidate_runtime(store)
        setup.accept_asset(
            Asset(id="ignored", name="upgrade-evidence", content="signed source")
        )
        setup.accept_contract(
            build_control_plane_contract(
                name="upgrade-task",
                description="A signed Contract preserved through schema migration.",
                inputs=("upgrade-evidence",),
                outputs=("upgrade-result",),
                budget=3,
            )
        )
        ids = tuple(record.id for _revision, record in store.scan_runtime_records())
    return path, ids


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _entries(directory: Path) -> tuple[str, ...]:
    return tuple(sorted(entry.name for entry in directory.iterdir()))


def _immutable_connection(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)


def _schema_version(path: Path) -> int:
    connection = _immutable_connection(path)
    try:
        row = connection.execute("SELECT MAX(version) FROM schema_version").fetchone()
        assert row is not None
        return int(row[0])
    finally:
        connection.close()


def _table_rows(path: Path, table: str) -> list[tuple[object, ...]]:
    connection = _immutable_connection(path)
    try:
        return connection.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
    finally:
        connection.close()


def _record_ids(path: Path) -> tuple[str, ...]:
    connection = _immutable_connection(path)
    try:
        return tuple(
            str(row[0])
            for row in connection.execute(
                "SELECT record_id FROM runtime_records ORDER BY revision"
            )
        )
    finally:
        connection.close()


def _set_schema_version(path: Path, version: int) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute("UPDATE schema_version SET version = ?", (version,))
        connection.commit()
    finally:
        connection.close()


def _publish_replay_fixture(trace_entries, root: Path) -> tuple[str, str, str]:
    session_id = "session_offline_upgrade"
    sessions_dir = root / "sessions"
    traces_dir = root / "traces"
    session = Session(
        id=session_id,
        root_contract_id=trace_entries[0].contract_id,
        trace_ids=tuple(entry.id for entry in trace_entries),
    )
    SessionStore(str(sessions_dir)).create_session(session)
    trace_path = session_trace_path(traces_dir, session_id)
    trace_path.parent.mkdir(parents=True, exist_ok=True)
    trace_path.write_text(
        "".join(
            json.dumps(trace_entry_to_dict(entry)) + "\n" for entry in trace_entries
        ),
        encoding="utf-8",
    )
    return session_id, str(sessions_dir), str(traces_dir)


def _assert_no_secret_leak(output: str, *extra: str) -> None:
    leaked = (*SECRET_MARKERS, *extra)
    for marker in leaked:
        assert marker not in output


def _backup_failure_message() -> str:
    return (
        f"PRIVATE_RAW_EXCEPTION {SECRET_MARKERS[0]} {SECRET_MARKERS[1]} "
        f"{SECRET_MARKERS[2]} {SECRET_MARKERS[3]}"
    )


def test_current_schema_upgrade_is_noop_and_leaves_source_untouched(tmp_path):
    database, _ids = _signed_store(tmp_path / ".aig" / "store.db")
    before_hash = _sha256(database)
    before_entries = _entries(database.parent)

    result = runtime_upgrade.upgrade_local_store(database)

    assert result["from_version"] == CURRENT_SCHEMA_VERSION
    assert result["to_version"] == CURRENT_SCHEMA_VERSION
    assert result["backup"] is None
    assert result["revision"] > 0
    assert _sha256(database) == before_hash
    assert _entries(database.parent) == before_entries
    assert not (database.parent / "backups").exists()
    assert not Path(f"{database}-wal").exists()
    assert not Path(f"{database}-shm").exists()


def test_default_current_schema_noop_keeps_directory_entries_unchanged(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    database, _ids = _signed_store(tmp_path / ".aig" / "store.db")
    before_hash = _sha256(database)
    before_entries = _entries(database.parent)

    result = runtime_upgrade.upgrade_local_store()

    assert result["backup"] is None
    assert _sha256(database) == before_hash
    assert _entries(database.parent) == before_entries
    assert not Path(f"{database}-wal").exists()
    assert not Path(f"{database}-shm").exists()


def test_backup_is_restorable_and_restored_copy_replays_audits_rebuilds(
    tmp_path, monkeypatch
):
    database, original_ids = _signed_store(tmp_path / ".aig" / "store.db")
    snapshot = SQLiteStore.snapshot_from_path(database)
    try:
        assets_before = snapshot.get_all_assets()
        contracts_before = snapshot.get_all_contracts()
        revision_before = snapshot.get_runtime_revision()
        trace_entries = snapshot.get_all()
    finally:
        snapshot.close()
    assert trace_entries
    before_rows = {
        table: _table_rows(database, table)
        for table in ("assets", "contracts", "runtime_records", "trace_events")
    }

    old_version = 21
    _set_schema_version(database, old_version)
    result = runtime_upgrade.upgrade_local_store(database)

    assert result["from_version"] == old_version
    assert result["to_version"] == CURRENT_SCHEMA_VERSION
    backup_path = Path(str(result["backup"]))
    assert BACKUP_NAME.fullmatch(backup_path.name)
    assert backup_path.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(backup_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(backup_path.parent.stat().st_mode) == 0o700
    assert _schema_version(backup_path) == old_version
    assert _record_ids(backup_path) == original_ids
    for table, rows in before_rows.items():
        assert _table_rows(backup_path, table) == rows

    with SQLiteStore(str(database), read_only=True) as store:
        assert store.schema_version == CURRENT_SCHEMA_VERSION
        assert store.get_all_assets() == assets_before
        assert store.get_all_contracts() == contracts_before
        assert store.get_runtime_revision() == revision_before
        assert tuple(record.id for _, record in store.scan_runtime_records()) == (
            original_ids
        )
        assert store.audit_publication_index() == ()
        assert store.audit_allowance_checkpoints() == ()
        integrity = check_store_integrity(store)
        assert integrity["consistent"] is True
        assert integrity["materializations_match"] is True

    reconstruction = verify_reconstruction(database, tmp_path / "reconstruction")
    assert reconstruction["status"] == "passed"
    assert reconstruction["records_unchanged"] is True
    assert reconstruction["before_digest"] == reconstruction["after_digest"]

    restored_dir = tmp_path / "restored"
    restored_dir.mkdir()
    restored = restored_dir / "store.db"
    shutil.copyfile(backup_path, restored)
    assert _schema_version(restored) == old_version
    assert _record_ids(restored) == original_ids

    session_id, sessions_dir, traces_dir = _publish_replay_fixture(
        trace_entries, tmp_path / "replay"
    )
    restored_upgrade = runtime_upgrade.upgrade_local_store(restored)
    assert restored_upgrade["from_version"] == old_version
    assert restored_upgrade["to_version"] == CURRENT_SCHEMA_VERSION
    assert _schema_version(restored) == CURRENT_SCHEMA_VERSION

    with SQLiteStore(str(restored), read_only=True) as store:
        assert store.get_all_assets() == assets_before
        assert store.get_all_contracts() == contracts_before
        assert store.get_runtime_revision() == revision_before
        assert tuple(record.id for _, record in store.scan_runtime_records()) == (
            original_ids
        )
        assert store.audit_publication_index() == ()
        assert store.audit_allowance_checkpoints() == ()
        integrity = check_store_integrity(store)
        assert integrity["consistent"] is True
        assert integrity["materializations_match"] is True

    replay = replay_session(
        session_id,
        sessions_dir=sessions_dir,
        traces_dir=traces_dir,
        store_dir=str(tmp_path / "replay" / "no-legacy-store"),
        sqlite_path=str(restored),
    )
    assert replay["consistent"] is True
    assert replay["integrity"]["consistent"] is True
    assert replay["trace_mismatches"] is None
    assert replay["missing_asset_ids"] is None

    restored_snapshot = SQLiteStore.snapshot_from_path(restored)
    try:
        digest = restored_snapshot.runtime_materialization_digest()
        assert restored_snapshot.rebuild_runtime_materializations(strict=True) == digest
        assert restored_snapshot.runtime_materialization_digest() == digest
    finally:
        restored_snapshot.close()
    restored_reconstruction = verify_reconstruction(
        restored, tmp_path / "restored-reconstruction"
    )
    assert restored_reconstruction["status"] == "passed"
    assert restored_reconstruction["records_unchanged"] is True


def test_backup_includes_committed_wal_content_and_leaves_no_source_sidecars(
    tmp_path,
):
    source, original_ids = _signed_store(tmp_path / "source" / "store.db")
    connection = sqlite3.connect(source)
    try:
        connection.execute(
            "UPDATE schema_version SET version = ?", (CURRENT_SCHEMA_VERSION - 1,)
        )
        connection.commit()
        wal = Path(f"{source}-wal")
        assert wal.is_file() and wal.stat().st_size > 0
        copy_dir = tmp_path / "pending-wal"
        copy_dir.mkdir()
        copy = copy_dir / "store.db"
        shutil.copyfile(source, copy)
        shutil.copyfile(wal, Path(f"{copy}-wal"))
    finally:
        connection.close()
    assert Path(f"{copy}-wal").is_file()
    assert not Path(f"{copy}-shm").exists()

    result = runtime_upgrade.upgrade_local_store(copy)

    backup_path = Path(str(result["backup"]))
    assert _schema_version(backup_path) == CURRENT_SCHEMA_VERSION - 1
    assert _record_ids(backup_path) == original_ids
    assert _schema_version(copy) == CURRENT_SCHEMA_VERSION
    assert _record_ids(copy) == original_ids
    assert not Path(f"{copy}-wal").exists()
    assert not Path(f"{copy}-shm").exists()


def test_backup_failure_cleans_partial_file_and_does_not_start_migration(
    tmp_path, monkeypatch
):
    database, original_ids = _signed_store(tmp_path / ".aig" / "store.db")
    old_version = CURRENT_SCHEMA_VERSION - 1
    _set_schema_version(database, old_version)
    before_hash = _sha256(database)
    before_entries = _entries(database.parent)
    migration_calls: list[Path] = []

    def fail_backup(_source, _destination):
        raise OSError(errno.ENOSPC, _backup_failure_message())

    def fail_open(path):
        migration_calls.append(Path(path))
        raise AssertionError("migration must not start after backup failure")

    monkeypatch.setattr(runtime_upgrade, "_copy_database_with_backup_api", fail_backup)
    monkeypatch.setattr(runtime_upgrade, "open_store_for_offline_upgrade", fail_open)

    with pytest.raises(OSError):
        runtime_upgrade.upgrade_local_store(database)

    assert migration_calls == []
    assert _sha256(database) == before_hash
    assert _schema_version(database) == old_version
    assert _record_ids(database) == original_ids
    backups_dir = database.parent / "backups"
    assert tuple(backups_dir.iterdir()) == ()
    assert not Path(f"{database}-wal").exists()
    assert not Path(f"{database}-shm").exists()
    assert _entries(database.parent) == tuple(sorted((*before_entries, "backups")))


def test_backup_cleanup_failure_preserves_main_error_and_reports_safe_warning(
    tmp_path, monkeypatch
):
    database, original_ids = _signed_store(tmp_path / ".aig" / "store.db")
    old_version = CURRENT_SCHEMA_VERSION - 1
    _set_schema_version(database, old_version)
    before_hash = _sha256(database)
    backups_dir = database.parent / "backups"

    def fail_backup(_source, _destination):
        raise RuntimeError(_backup_failure_message())

    original_unlink = Path.unlink

    def fail_unlink(self, *args, **kwargs):
        if self.resolve().parent == backups_dir.resolve():
            raise PermissionError(errno.EACCES, "cleanup secret")
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(runtime_upgrade, "_copy_database_with_backup_api", fail_backup)
    monkeypatch.setattr(Path, "unlink", fail_unlink)

    with pytest.raises(RuntimeError, match="PRIVATE_RAW_EXCEPTION") as info:
        runtime_upgrade.upgrade_local_store(database)

    failure = runtime_upgrade.describe_upgrade_failure(info.value)
    assert failure["reason"] == "backup_failed"
    assert failure["warnings"] == ["backup_cleanup_failed"]
    assert isinstance(failure.get("backup"), str)
    assert BACKUP_NAME.fullmatch(str(failure["backup"]))
    assert str(database) not in json.dumps(failure)
    for marker in SECRET_MARKERS:
        assert marker not in json.dumps(failure)
    leftover = backups_dir / str(failure["backup"])
    assert leftover.is_file()
    assert _sha256(database) == before_hash
    assert _schema_version(database) == old_version
    assert _record_ids(database) == original_ids


def test_post_migration_revision_failure_reports_committed_schema_and_backup(
    tmp_path, monkeypatch
):
    database, original_ids = _signed_store(tmp_path / ".aig" / "store.db")
    old_version = CURRENT_SCHEMA_VERSION - 1
    _set_schema_version(database, old_version)
    monkeypatch.chdir(tmp_path)

    def fail_revision(_store):
        raise RuntimeError(
            "PRIVATE_RAW_EXCEPTION /private/abs/path/store.db "
            "SELECT * FROM sealed_values password=hunter2 sealed:SENTINEL"
        )

    monkeypatch.setattr(SQLiteStore, "get_runtime_revision", fail_revision)
    runner = CliRunner()
    result = runner.invoke(domain_group, ["upgrade", "--json"])

    assert result.exit_code == 1
    payload = json.loads(result.output)
    error = payload["error"]
    assert error["reason"] == "post_upgrade_verification_failed"
    assert error["message"] == (
        "Schema migration completed, but post-upgrade verification failed; "
        "the pre-upgrade backup was kept."
    )
    assert "rolled back" not in error["message"].lower()
    assert BACKUP_NAME.fullmatch(error["backup"])
    backup = database.parent / "backups" / error["backup"]
    assert _schema_version(backup) == old_version
    assert _schema_version(database) == CURRENT_SCHEMA_VERSION
    assert _record_ids(database) == original_ids
    _assert_no_secret_leak(result.output, str(tmp_path))


def test_store_close_failure_reports_committed_schema_and_backup(tmp_path, monkeypatch):
    database, original_ids = _signed_store(tmp_path / ".aig" / "store.db")
    old_version = CURRENT_SCHEMA_VERSION - 1
    _set_schema_version(database, old_version)
    original_close = SQLiteStore.close
    close_calls = 0

    def fail_close(store):
        nonlocal close_calls
        close_calls += 1
        original_close(store)
        if close_calls == 1:
            raise RuntimeError(
                "PRIVATE_RAW_EXCEPTION /private/abs/path/store.db "
                "password=hunter2 sealed:SENTINEL"
            )

    monkeypatch.setattr(SQLiteStore, "close", fail_close)
    with pytest.raises(RuntimeError) as info:
        runtime_upgrade.upgrade_local_store(database)

    failure = runtime_upgrade.describe_upgrade_failure(info.value)
    assert failure["reason"] == "post_upgrade_close_failed"
    assert failure["message"] == (
        "Schema migration completed, but closing the Store failed; "
        "the pre-upgrade backup was kept."
    )
    assert BACKUP_NAME.fullmatch(str(failure["backup"]))
    backup = database.parent / "backups" / str(failure["backup"])
    assert _schema_version(backup) == old_version
    assert _schema_version(database) == CURRENT_SCHEMA_VERSION
    assert _record_ids(database) == original_ids


def test_revision_failure_remains_primary_when_store_close_also_fails(
    tmp_path, monkeypatch
):
    database, original_ids = _signed_store(tmp_path / ".aig" / "store.db")
    old_version = CURRENT_SCHEMA_VERSION - 1
    _set_schema_version(database, old_version)
    original_close = SQLiteStore.close

    def fail_revision(_store):
        raise RuntimeError("primary revision failure secret")

    def close_and_fail(store):
        original_close(store)
        raise RuntimeError("secondary close failure secret")

    monkeypatch.setattr(SQLiteStore, "get_runtime_revision", fail_revision)
    monkeypatch.setattr(SQLiteStore, "close", close_and_fail)
    with pytest.raises(RuntimeError, match="primary revision failure secret") as info:
        runtime_upgrade.upgrade_local_store(database)

    failure = runtime_upgrade.describe_upgrade_failure(info.value)
    assert failure["reason"] == "post_upgrade_verification_failed"
    assert failure["warnings"] == ["store_close_failed"]
    assert BACKUP_NAME.fullmatch(str(failure["backup"]))
    backup = database.parent / "backups" / str(failure["backup"])
    assert _schema_version(backup) == old_version
    assert _schema_version(database) == CURRENT_SCHEMA_VERSION
    assert _record_ids(database) == original_ids


def test_existing_backup_target_is_refused_not_overwritten(tmp_path, monkeypatch):
    database, original_ids = _signed_store(tmp_path / ".aig" / "store.db")
    old_version = CURRENT_SCHEMA_VERSION - 1
    _set_schema_version(database, old_version)
    backups_dir = database.parent / "backups"
    backups_dir.mkdir()
    timestamp = 1700000000000000000
    target = backups_dir / f"schema-{old_version}-{timestamp}.db"
    target.write_bytes(b"existing backup sentinel")
    migration_calls: list[Path] = []

    class FixedTime:
        @staticmethod
        def time_ns() -> int:
            return timestamp

    def fail_open(path):
        migration_calls.append(Path(path))
        raise AssertionError("migration must not start when backup exists")

    monkeypatch.setattr(runtime_upgrade, "time", FixedTime)
    monkeypatch.setattr(runtime_upgrade, "open_store_for_offline_upgrade", fail_open)

    with pytest.raises(FileExistsError):
        runtime_upgrade.upgrade_local_store(database)

    assert migration_calls == []
    assert target.read_bytes() == b"existing backup sentinel"
    assert tuple(backups_dir.iterdir()) == (target,)
    assert _schema_version(database) == old_version
    assert _record_ids(database) == original_ids

    runner = CliRunner()
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(domain_group, ["upgrade", "--json"])
    assert result.exit_code == 1
    payload = json.loads(result.output)
    error = payload["error"]
    assert payload["ok"] is False
    assert error["code"] == "upgrade_failed"
    assert error["reason"] == "backup_exists"
    assert error["message"] == (
        "Backup target already exists; refusing to overwrite it."
    )
    assert error["hints"]
    assert "backup" not in error
    assert target.read_bytes() == b"existing backup sentinel"
    assert migration_calls == []
    _assert_no_secret_leak(result.output, str(tmp_path))


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode-bit contract")
def test_existing_broad_backup_directory_is_rejected_without_modification(
    tmp_path,
):
    database, original_ids = _signed_store(tmp_path / ".aig" / "store.db")
    old_version = CURRENT_SCHEMA_VERSION - 1
    _set_schema_version(database, old_version)
    backups_dir = database.parent / "backups"
    backups_dir.mkdir(mode=0o777)
    os.chmod(backups_dir, 0o777)
    target = backups_dir / "preserve-me.db"
    target.write_bytes(b"existing content")
    before_mode = stat.S_IMODE(backups_dir.stat().st_mode)
    before_entries = _entries(backups_dir)
    before_source_hash = _sha256(database)

    with pytest.raises(PermissionError) as info:
        runtime_upgrade.upgrade_local_store(database)

    failure = runtime_upgrade.describe_upgrade_failure(info.value)
    assert failure["reason"] == "backup_directory_unsafe"
    assert failure["message"] == (
        "Backup directory permissions are too broad; refusing to use it."
    )
    assert stat.S_IMODE(backups_dir.stat().st_mode) == before_mode
    assert _entries(backups_dir) == before_entries
    assert target.read_bytes() == b"existing content"
    assert _sha256(database) == before_source_hash
    assert _schema_version(database) == old_version
    assert _record_ids(database) == original_ids


@pytest.mark.parametrize("as_json", [True, False], ids=["json", "text"])
def test_cli_missing_store_is_rejected_before_creating_directories(
    tmp_path, monkeypatch, as_json
):
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    args = ["upgrade", "--json"] if as_json else ["upgrade"]

    result = runner.invoke(domain_group, args)

    assert result.exit_code == 1
    assert not (tmp_path / ".aig").exists()
    if as_json:
        payload = json.loads(result.output)
        error = payload["error"]
        assert payload["ok"] is False
        assert error["code"] == "upgrade_failed"
        assert error["reason"] == "store_missing"
        assert error["message"]
        assert error["hints"]
    else:
        assert "store_missing" in result.output
        assert "Error:" in result.output
    assert "Traceback" not in result.output
    _assert_no_secret_leak(result.output, str(tmp_path))


def test_cli_rejects_future_and_malformed_stores_without_modification(
    tmp_path, monkeypatch
):
    runner = CliRunner()
    monkeypatch.chdir(tmp_path)

    future_dir = tmp_path / "future"
    future_dir.mkdir()
    future_db = future_dir / ".aig" / "store.db"
    _signed_store(future_db)
    _set_schema_version(future_db, CURRENT_SCHEMA_VERSION + 1)
    future_hash = _sha256(future_db)
    future_entries = _entries(future_dir)
    with monkeypatch.context() as patch:
        patch.chdir(future_dir)
        result = runner.invoke(domain_group, ["upgrade", "--json"])
    assert result.exit_code == 1
    payload = json.loads(result.output)
    error = payload["error"]
    assert error["reason"] == "schema_future"
    assert error["message"] == (
        "SQLite Store schema is newer than this runtime supports; refusing to upgrade."
    )
    assert _sha256(future_db) == future_hash
    assert _entries(future_dir) == future_entries
    assert not (future_dir / "backups").exists()
    _assert_no_secret_leak(result.output, str(tmp_path))

    malformed_dir = tmp_path / "malformed"
    malformed_dir.mkdir()
    malformed_db = malformed_dir / ".aig" / "store.db"
    malformed_db.parent.mkdir()
    malformed_db.write_bytes(
        b"not a sqlite database PRIVATE_RAW_EXCEPTION /private/abs/path/store.db"
    )
    malformed_hash = _sha256(malformed_db)
    malformed_entries = _entries(malformed_dir)
    with monkeypatch.context() as patch:
        patch.chdir(malformed_dir)
        result = runner.invoke(domain_group, ["upgrade"])
    assert result.exit_code == 1
    assert "schema_invalid" in result.output
    assert "Error:" in result.output
    assert _sha256(malformed_db) == malformed_hash
    assert _entries(malformed_dir) == malformed_entries
    assert not (malformed_dir / "backups").exists()
    _assert_no_secret_leak(result.output, str(tmp_path))


def test_cli_rejects_non_regular_store_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    target = tmp_path / ".aig" / "store.db"
    target.mkdir(parents=True)
    runner = CliRunner()

    result = runner.invoke(domain_group, ["upgrade", "--json"])

    assert result.exit_code == 1
    error = json.loads(result.output)["error"]
    assert error["reason"] == "store_not_regular_file"
    assert target.is_dir()
    assert not (target.parent / "backups").exists()
    _assert_no_secret_leak(result.output, str(tmp_path))


def test_cli_rejects_uninitialized_schema_version_without_modification(
    tmp_path, monkeypatch
):
    database, _ids = _signed_store(tmp_path / ".aig" / "store.db")
    _set_schema_version(database, 0)
    before_hash = _sha256(database)
    before_entries = _entries(database.parent)
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()

    result = runner.invoke(domain_group, ["upgrade", "--json"])

    assert result.exit_code == 1
    error = json.loads(result.output)["error"]
    assert error["reason"] == "schema_uninitialized"
    assert _sha256(database) == before_hash
    assert _entries(database.parent) == before_entries
    assert not (database.parent / "backups").exists()
    _assert_no_secret_leak(result.output, str(tmp_path))


@pytest.mark.parametrize(
    ("failure", "expected_reason"),
    [
        (
            lambda: FileNotFoundError(errno.ENOENT, _backup_failure_message()),
            "store_missing",
        ),
        (
            lambda: FileExistsError(errno.EEXIST, _backup_failure_message()),
            "backup_exists",
        ),
        (
            lambda: PermissionError(errno.EACCES, _backup_failure_message()),
            "permission_denied",
        ),
        (
            lambda: PermissionError(errno.EPERM, _backup_failure_message()),
            "permission_denied",
        ),
        (lambda: OSError(errno.ENOSPC, _backup_failure_message()), "disk_full"),
        (
            lambda: OSError(errno.EROFS, _backup_failure_message()),
            "read_only_filesystem",
        ),
        (lambda: OSError(errno.EIO, _backup_failure_message()), "io_error"),
        (lambda: OSError(errno.ELOOP, _backup_failure_message()), "invalid_path"),
        (lambda: OSError(errno.ENOTDIR, _backup_failure_message()), "invalid_path"),
        (lambda: OSError(errno.EISDIR, _backup_failure_message()), "invalid_path"),
        (lambda: OSError(424242, _backup_failure_message()), "upgrade_failed"),
        (lambda: OSError("PRIVATE_RAW_EXCEPTION"), "upgrade_failed"),
    ],
)
def test_cli_maps_errno_whitelist_and_fallbacks_without_leaking(
    tmp_path, monkeypatch, failure, expected_reason
):
    database, _ids = _signed_store(tmp_path / ".aig" / "store.db")
    _set_schema_version(database, CURRENT_SCHEMA_VERSION - 1)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        runtime_upgrade,
        "_copy_database_with_backup_api",
        lambda _source, _destination: (_ for _ in ()).throw(failure()),
    )
    runner = CliRunner()

    json_result = runner.invoke(domain_group, ["upgrade", "--json"])
    text_result = runner.invoke(domain_group, ["upgrade"])

    assert json_result.exit_code == text_result.exit_code == 1
    payload = json.loads(json_result.output)
    error = payload["error"]
    assert payload["ok"] is False
    assert error["code"] == "upgrade_failed"
    assert error["reason"] == expected_reason
    assert isinstance(error["message"], str) and error["message"]
    assert error["hints"]
    assert expected_reason in text_result.output
    assert "Traceback" not in json_result.output
    assert "Traceback" not in text_result.output
    _assert_no_secret_leak(json_result.output, str(tmp_path))
    _assert_no_secret_leak(text_result.output, str(tmp_path))


def test_cli_unexpected_exception_uses_fixed_upgrade_failed_without_leaking(
    tmp_path, monkeypatch
):
    runner = CliRunner()

    def fail_unexpected():
        raise ValueError(
            "PRIVATE_RAW_EXCEPTION /private/abs/path/store.db SELECT * FROM sealed_values "
            "password=hunter2 sealed:SENTINEL"
        )

    monkeypatch.setattr("aigineering.cli.domain.upgrade_local_store", fail_unexpected)
    json_result = runner.invoke(domain_group, ["upgrade", "--json"])
    text_result = runner.invoke(domain_group, ["upgrade"])

    assert json_result.exit_code == text_result.exit_code == 1
    error = json.loads(json_result.output)["error"]
    assert error["reason"] == "upgrade_failed"
    assert error["message"] == "Offline Store upgrade failed."
    assert "upgrade_failed" in text_result.output
    assert "Traceback" not in json_result.output
    assert "Traceback" not in text_result.output
    _assert_no_secret_leak(json_result.output, str(tmp_path))
    _assert_no_secret_leak(text_result.output, str(tmp_path))


def test_cli_unannotated_runtime_error_uses_fixed_message_without_leaking(
    monkeypatch, tmp_path
):
    def fail_unexpectedly():
        raise RuntimeError(
            "PRIVATE_RAW_EXCEPTION /private/abs/path/store.db "
            "SELECT * FROM sealed_values password=hunter2 sealed:SENTINEL"
        )

    monkeypatch.setattr("aigineering.cli.domain.upgrade_local_store", fail_unexpectedly)
    runner = CliRunner()
    json_result = runner.invoke(domain_group, ["upgrade", "--json"])
    text_result = runner.invoke(domain_group, ["upgrade"])

    assert json_result.exit_code == text_result.exit_code == 1
    error = json.loads(json_result.output)["error"]
    assert error["reason"] == "upgrade_failed"
    assert error["message"] == "Offline Store upgrade failed."
    assert "PRIVATE_RAW_EXCEPTION" not in json_result.output
    assert "PRIVATE_RAW_EXCEPTION" not in text_result.output
    _assert_no_secret_leak(json_result.output, str(tmp_path))
    _assert_no_secret_leak(text_result.output, str(tmp_path))


@pytest.mark.parametrize("as_json", [True, False], ids=["json", "text"])
def test_cli_migration_failure_keeps_backup_allows_retry_and_never_leaks(
    tmp_path, monkeypatch, as_json
):
    database, original_ids = _signed_store(tmp_path / ".aig" / "store.db")
    old_version = CURRENT_SCHEMA_VERSION - 1
    _set_schema_version(database, old_version)
    before_rows = {
        table: _table_rows(database, table)
        for table in ("assets", "contracts", "runtime_records")
    }
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    args = ["upgrade", "--json"] if as_json else ["upgrade"]
    failure_name = "_record_schema_version"
    original_migration = getattr(SQLiteMigrator, failure_name)

    def fail_migration(self, version):
        if version == CURRENT_SCHEMA_VERSION:
            raise RuntimeError(
                "PRIVATE_RAW_EXCEPTION /private/abs/path/store.db "
                "SELECT * FROM sealed_values password=hunter2 sealed:SENTINEL"
            )
        return original_migration(self, version)

    with monkeypatch.context() as patch:
        patch.setattr(SQLiteMigrator, failure_name, fail_migration)
        result = runner.invoke(domain_group, args)

    assert result.exit_code == 1
    assert "Traceback" not in result.output
    _assert_no_secret_leak(result.output, str(tmp_path))
    backups = tuple((database.parent / "backups").glob(f"schema-{old_version}-*.db"))
    assert len(backups) == 1
    assert BACKUP_NAME.fullmatch(backups[0].name)
    assert _schema_version(backups[0]) == old_version
    assert _schema_version(database) == old_version
    assert _record_ids(database) == original_ids
    for table, rows in before_rows.items():
        assert _table_rows(database, table) == rows
    if as_json:
        error = json.loads(result.output)["error"]
        assert error["code"] == "upgrade_failed"
        assert error["reason"] == "migration_failed"
        assert error["backup"] == backups[0].name
        assert "warnings" not in error
        assert error["message"] == (
            "Schema migration failed; the source Store was rolled back and the "
            "pre-upgrade backup was kept."
        )
        assert error["hints"]
    else:
        assert "migration_failed" in result.output
        assert backups[0].name in result.output
        assert "Error:" in result.output
        assert str(backups[0].parent) not in result.output

    retry = runner.invoke(domain_group, args)
    assert retry.exit_code == 0, retry.output
    if as_json:
        retry_payload = json.loads(retry.output)
        assert retry_payload["ok"] is True
        assert retry_payload["data"]["from_version"] == old_version
        assert retry_payload["data"]["to_version"] == CURRENT_SCHEMA_VERSION
    else:
        assert "SQLite schema upgraded" in retry.output
    assert _schema_version(database) == CURRENT_SCHEMA_VERSION
    assert _record_ids(database) == original_ids


def test_cli_backup_failure_keeps_source_and_reports_safe_cleanup_warning(
    tmp_path, monkeypatch
):
    database, original_ids = _signed_store(tmp_path / ".aig" / "store.db")
    old_version = CURRENT_SCHEMA_VERSION - 1
    _set_schema_version(database, old_version)
    before_hash = _sha256(database)
    backups_dir = database.parent / "backups"
    migration_calls: list[Path] = []

    def fail_backup(_source, _destination):
        raise RuntimeError(_backup_failure_message())

    original_unlink = Path.unlink

    def fail_unlink(self, *args, **kwargs):
        if self.resolve().parent == backups_dir.resolve():
            raise PermissionError(errno.EACCES, "cleanup secret")
        return original_unlink(self, *args, **kwargs)

    def fail_open(path):
        migration_calls.append(Path(path))
        raise AssertionError("migration must not start")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runtime_upgrade, "_copy_database_with_backup_api", fail_backup)
    monkeypatch.setattr(Path, "unlink", fail_unlink)
    monkeypatch.setattr(runtime_upgrade, "open_store_for_offline_upgrade", fail_open)
    runner = CliRunner()

    json_result = runner.invoke(domain_group, ["upgrade", "--json"])
    assert json_result.exit_code == 1
    error = json.loads(json_result.output)["error"]
    assert error["code"] == "upgrade_failed"
    assert error["reason"] == "backup_failed"
    assert error["warnings"] == ["backup_cleanup_failed"]
    assert BACKUP_NAME.fullmatch(error["backup"])
    assert "Traceback" not in json_result.output
    _assert_no_secret_leak(json_result.output, str(tmp_path))

    text_result = runner.invoke(domain_group, ["upgrade"])
    assert text_result.exit_code == 1
    assert "backup_failed" in text_result.output
    assert "backup_cleanup_failed" in text_result.output
    assert "Traceback" not in text_result.output
    _assert_no_secret_leak(text_result.output, str(tmp_path))

    assert migration_calls == []
    assert _sha256(database) == before_hash
    assert _schema_version(database) == old_version
    assert _record_ids(database) == original_ids


def test_domain_upgrade_help_requires_stopping_old_writers():
    runner = CliRunner()
    result = runner.invoke(domain_group, ["upgrade", "--help"])

    assert result.exit_code == 0, result.output
    assert "existing local SQLite Store" in result.output
    lowered = result.output.lower()
    assert "--json" in lowered
    assert "stop old writers first" in lowered
    assert "offline/quiescent" in lowered


@pytest.mark.parametrize("exception_type", [KeyboardInterrupt, SystemExit])
def test_cli_does_not_swallow_keyboard_interrupt_or_system_exit(
    monkeypatch, exception_type
):
    def fail_interrupt():
        raise exception_type()

    monkeypatch.setattr("aigineering.cli.domain.upgrade_local_store", fail_interrupt)
    command = domain_group.commands["upgrade"]
    assert command.callback is not None
    callback = inspect.unwrap(command.callback)
    with pytest.raises(exception_type):
        callback(as_json=True)
