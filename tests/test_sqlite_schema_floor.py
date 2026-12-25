"""Schema 24 reader floor, pre-WAL precheck and explicit offline upgrade entry."""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from aigineering.core.sqlite_migrations import CURRENT_SCHEMA_VERSION
from aigineering.core.sqlite_store import SQLiteStore
from aigineering.protocol.types import Contract


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _entries(path: Path) -> tuple[str, ...]:
    return tuple(sorted(entry.name for entry in path.parent.iterdir()))


def _immutable_connection(path: Path) -> sqlite3.Connection:
    uri = f"{path.resolve().as_uri()}?mode=ro&immutable=1"
    return sqlite3.connect(uri, uri=True)


def _database_snapshot(path: Path) -> tuple[set[str], tuple[object, ...] | None]:
    connection = _immutable_connection(path)
    try:
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        version: tuple[object, ...] | None = None
        if "schema_version" in tables:
            version = tuple(
                row[0]
                for row in connection.execute("SELECT version FROM schema_version")
            )
        return tables, version
    finally:
        connection.close()


def _native_store(path: Path) -> None:
    with SQLiteStore(str(path)) as store:
        store.add_contract(Contract(id="kept-contract", name="kept"))
    assert not Path(f"{path}-wal").exists()
    assert not Path(f"{path}-shm").exists()


def _execute(
    path: Path, statements: tuple[tuple[str, tuple[object, ...]], ...]
) -> None:
    connection = sqlite3.connect(path)
    try:
        for statement, parameters in statements:
            connection.execute(statement, parameters)
        connection.commit()
    finally:
        connection.close()


def _set_version(path: Path, version: int) -> None:
    _execute(path, (("UPDATE schema_version SET version = ?", (version,)),))


def _private_temp_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    private = tmp_path / "private-tmp"
    private.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(private))
    return private


def _wal_copy_fixture(tmp_path: Path, name: str, version: int | None = None) -> Path:
    source_dir = tmp_path / f"source-{name}"
    source_dir.mkdir()
    source = source_dir / "store.db"
    with SQLiteStore(str(source)) as store:
        store.add_contract(Contract(id="kept-contract", name="kept"))
    copy_dir = tmp_path / f"wal-{name}"
    copy_dir.mkdir()
    copy = copy_dir / "copy.db"
    with SQLiteStore(str(source)) as writer:
        writer.add_contract(Contract(id="wal-contract", name="wal-contract"))
        if version is not None:
            with writer._conn:
                writer._conn.execute(
                    "UPDATE schema_version SET version = ?", (version,)
                )
        wal = Path(f"{source}-wal")
        assert wal.is_file() and wal.stat().st_size > 0
        shutil.copyfile(source, copy)
        shutil.copyfile(wal, Path(f"{copy}-wal"))
    assert not Path(f"{copy}-shm").exists()
    return copy


def _raw_future_database(path: Path, version: int) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE schema_version (version INTEGER PRIMARY KEY, applied_at TEXT)"
        )
        connection.execute(
            "INSERT INTO schema_version VALUES (?, 'future')", (version,)
        )
        connection.commit()
    finally:
        connection.close()


def _assert_rejected_without_modification(
    path: Path, *, read_only: bool = False, message: str = ""
) -> None:
    from aigineering.core.sqlite_store import UnsupportedSchemaVersionError

    before_sha = _sha256(path)
    before_entries = _entries(path)
    before_tables, before_version = _database_snapshot(path)
    with pytest.raises(UnsupportedSchemaVersionError) as info:
        SQLiteStore(str(path), read_only=read_only)
    error = info.value
    assert isinstance(error, ValueError)
    assert isinstance(error, RuntimeError)
    lowered = str(error).lower()
    assert "back up" in lowered
    assert "offline" in lowered
    if message:
        assert message in str(error)
    assert _sha256(path) == before_sha
    assert _entries(path) == before_entries
    for suffix in ("-wal", "-shm"):
        sidecar_name = f"{path.name}{suffix}"
        assert Path(f"{path}{suffix}").exists() == (sidecar_name in before_entries)
    assert _database_snapshot(path) == (before_tables, before_version)


def test_min_supported_schema_version_matches_current() -> None:
    from aigineering.core.sqlite_migrations import MIN_SUPPORTED_SCHEMA_VERSION

    assert MIN_SUPPORTED_SCHEMA_VERSION == 24
    assert CURRENT_SCHEMA_VERSION == 24


def test_is_supported_schema_version_truth_table() -> None:
    from aigineering.core.sqlite_migrations import is_supported_schema_version

    assert is_supported_schema_version(23) is False
    assert is_supported_schema_version(24) is True
    assert is_supported_schema_version(25) is False
    assert is_supported_schema_version(0) is False
    assert is_supported_schema_version(-1) is False
    assert is_supported_schema_version(None) is False  # type: ignore[arg-type]
    assert is_supported_schema_version("24") is False  # type: ignore[arg-type]
    assert is_supported_schema_version(True) is False  # type: ignore[arg-type]
    assert is_supported_schema_version(24.0) is False  # type: ignore[arg-type]


def test_supported_schema_version_migrator_contract(tmp_path: Path) -> None:
    from aigineering.core.sqlite_migrations import (
        SQLiteMigrator,
        UnsupportedSchemaVersionError,
        _supported_schema_version,
    )

    path = tmp_path / "current.db"
    _native_store(path)
    connection = sqlite3.connect(path)
    try:
        result = _supported_schema_version(SQLiteMigrator(connection, None))
        assert type(result) is int
        assert result == 24
    finally:
        connection.close()

    _set_version(path, CURRENT_SCHEMA_VERSION + 1)
    connection = sqlite3.connect(path)
    try:
        with pytest.raises(
            UnsupportedSchemaVersionError, match="newer than supported"
        ) as info:
            _supported_schema_version(SQLiteMigrator(connection, None))
        assert isinstance(info.value, RuntimeError)
    finally:
        connection.close()


@pytest.mark.parametrize("old_version", [1, 13, 21, 23])
def test_existing_old_schema_rejected_without_modification(
    tmp_path: Path, old_version: int
) -> None:
    path = tmp_path / f"old-{old_version}.db"
    _native_store(path)
    _set_version(path, old_version)
    _assert_rejected_without_modification(path)
    _assert_rejected_without_modification(path, read_only=True)


def test_ordinary_open_rejects_old_schema_without_calling_migration_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aigineering.core.sqlite_migrations import SQLiteMigrator
    from aigineering.core.sqlite_store import UnsupportedSchemaVersionError

    path = tmp_path / "ordinary-old.db"
    _native_store(path)
    _set_version(path, 23)
    before_sha = _sha256(path)
    calls: list[int] = []

    def record_migration(migrator: SQLiteMigrator, current: int) -> None:
        calls.append(current)

    monkeypatch.setattr(SQLiteMigrator, "run_migrations", record_migration)
    with pytest.raises(UnsupportedSchemaVersionError, match="offline upgrade"):
        SQLiteStore(str(path))

    assert calls == []
    assert _sha256(path) == before_sha


@pytest.mark.parametrize("wal_mode", [True, False])
def test_future_schema_rejected_without_modification(
    tmp_path: Path, wal_mode: bool
) -> None:
    path = tmp_path / f"future-{wal_mode}.db"
    if wal_mode:
        _native_store(path)
        _set_version(path, CURRENT_SCHEMA_VERSION + 1)
    else:
        _raw_future_database(path, CURRENT_SCHEMA_VERSION + 1)
    _assert_rejected_without_modification(path, message="newer than supported")
    _assert_rejected_without_modification(
        path, read_only=True, message="newer than supported"
    )


@pytest.mark.parametrize(
    "statements",
    [
        (("DROP TABLE schema_version", ()),),
        (("DELETE FROM schema_version", ()),),
        (
            ("DROP TABLE schema_version", ()),
            (
                "CREATE TABLE schema_version "
                "(version TEXT PRIMARY KEY, applied_at TEXT)",
                (),
            ),
            (
                "INSERT INTO schema_version (version, applied_at) "
                "VALUES ('not-an-integer', 'legacy')",
                (),
            ),
        ),
    ],
    ids=["missing-table", "empty-version-table", "non-integer-version"],
)
def test_missing_or_non_integer_version_rejected_without_modification(
    tmp_path: Path, statements: tuple[tuple[str, tuple[object, ...]], ...]
) -> None:
    path = tmp_path / "malformed.db"
    _native_store(path)
    _execute(path, statements)
    _assert_rejected_without_modification(path)
    _assert_rejected_without_modification(path, read_only=True)


def test_new_database_initializes_at_current_schema(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "deeper" / "store.db"
    assert not path.parent.exists()
    with SQLiteStore(str(path)) as store:
        assert store.schema_version == CURRENT_SCHEMA_VERSION == 24
        store.add_contract(Contract(id="fresh", name="fresh"))
    assert path.parent.is_dir()
    with SQLiteStore(str(path)) as reopened:
        assert reopened.get_contract("fresh").name == "fresh"


def test_native_schema_24_opens_and_read_only_check_leaves_file_unchanged(
    tmp_path: Path,
) -> None:
    path = tmp_path / "native.db"
    _native_store(path)
    before_sha = _sha256(path)
    with SQLiteStore(str(path)) as store:
        assert store.schema_version == 24
        assert store.get_contract("kept-contract").name == "kept"
    assert _sha256(path) == before_sha

    before_entries = _entries(path)
    with SQLiteStore(str(path), read_only=True) as reader:
        reader._validate_read_schema()
        assert reader.get_contract("kept-contract").name == "kept"
    assert _sha256(path) == before_sha
    assert _entries(path) == before_entries


@pytest.mark.parametrize(
    "statements",
    [
        (("UPDATE schema_version SET version = 23", ()),),
        (("UPDATE schema_version SET version = 25", ()),),
        (("DELETE FROM schema_version", ()),),
        (
            ("DROP TABLE schema_version", ()),
            (
                "CREATE TABLE schema_version "
                "(version TEXT PRIMARY KEY, applied_at TEXT)",
                (),
            ),
            (
                "INSERT INTO schema_version (version, applied_at) "
                "VALUES ('bad', 'legacy')",
                (),
            ),
        ),
    ],
    ids=["old", "future", "empty", "non-integer"],
)
def test_validate_read_schema_raises_unsupported_schema_version_error(
    tmp_path: Path, statements: tuple[tuple[str, tuple[object, ...]], ...]
) -> None:
    from aigineering.core.sqlite_store import UnsupportedSchemaVersionError

    path = tmp_path / "read-check.db"
    _native_store(path)
    store = SQLiteStore(str(path))
    try:
        for statement, parameters in statements:
            store._conn.execute(statement, parameters)
        store._conn.commit()
        with pytest.raises(UnsupportedSchemaVersionError) as info:
            store._validate_read_schema()
        assert isinstance(info.value, ValueError)
    finally:
        store.close()


@pytest.mark.parametrize("old_version", [21, 23])
def test_offline_upgrade_entry_migrates_legacy_and_preserves_facts(
    tmp_path: Path, old_version: int
) -> None:
    from aigineering.core.sqlite_store import open_store_for_offline_upgrade

    path = tmp_path / f"legacy-{old_version}.db"
    _native_store(path)
    _set_version(path, old_version)
    before_sha = _sha256(path)
    with pytest.raises(ValueError):
        SQLiteStore(str(path))
    assert _sha256(path) == before_sha

    migrated = open_store_for_offline_upgrade(path)
    try:
        assert migrated.schema_version == CURRENT_SCHEMA_VERSION
        assert migrated.get_contract("kept-contract").name == "kept"
    finally:
        migrated.close()
    with SQLiteStore(str(path)) as reopened:
        assert reopened.schema_version == CURRENT_SCHEMA_VERSION
        assert reopened.get_contract("kept-contract").name == "kept"


def test_offline_upgrade_entry_accepts_current_without_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aigineering.core.sqlite_migrations import SQLiteMigrator
    from aigineering.core.sqlite_store import open_store_for_offline_upgrade

    path = tmp_path / "current.db"
    _native_store(path)
    calls: list[int] = []
    original = SQLiteMigrator.run_migrations

    def record(migrator, current):
        calls.append(current)
        return original(migrator, current)

    monkeypatch.setattr(SQLiteMigrator, "run_migrations", record)
    with open_store_for_offline_upgrade(path) as store:
        assert store.schema_version == CURRENT_SCHEMA_VERSION
        assert store.get_contract("kept-contract").name == "kept"
    assert calls == []


@pytest.mark.parametrize(
    "statements",
    [
        (("DROP TABLE schema_version", ()),),
        (("DELETE FROM schema_version", ()),),
        (
            ("DROP TABLE schema_version", ()),
            (
                "CREATE TABLE schema_version "
                "(version TEXT PRIMARY KEY, applied_at TEXT)",
                (),
            ),
            (
                "INSERT INTO schema_version (version, applied_at) "
                "VALUES ('bad', 'legacy')",
                (),
            ),
        ),
        (("UPDATE schema_version SET version = 0", ()),),
        (("UPDATE schema_version SET version = 25", ()),),
    ],
    ids=["missing-table", "empty", "non-integer", "zero", "future"],
)
def test_offline_upgrade_entry_rejects_uninitialized_or_future_versions(
    tmp_path: Path, statements: tuple[tuple[str, tuple[object, ...]], ...]
) -> None:
    from aigineering.core.sqlite_store import (
        UnsupportedSchemaVersionError,
        open_store_for_offline_upgrade,
    )

    path = tmp_path / "reject.db"
    _native_store(path)
    _execute(path, statements)
    before_sha = _sha256(path)
    before_entries = _entries(path)
    with pytest.raises(UnsupportedSchemaVersionError) as info:
        open_store_for_offline_upgrade(path)
    assert isinstance(info.value, ValueError)
    assert _sha256(path) == before_sha
    assert _entries(path) == before_entries


def test_offline_upgrade_entry_rejects_missing_path_without_creating_it(
    tmp_path: Path,
) -> None:
    from aigineering.core.sqlite_store import (
        UnsupportedSchemaVersionError,
        open_store_for_offline_upgrade,
    )

    path = tmp_path / "missing" / "store.db"
    with pytest.raises(UnsupportedSchemaVersionError):
        open_store_for_offline_upgrade(path)
    assert not path.exists()
    assert not path.parent.exists()


def test_upgrade_local_store_uses_explicit_offline_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import aigineering.runtime_upgrade as runtime_upgrade

    path = tmp_path / ".aig" / "store.db"
    path.parent.mkdir()
    _native_store(path)
    _set_version(path, 23)
    calls: list[Path] = []
    original = runtime_upgrade.open_store_for_offline_upgrade

    def record(db_path):
        calls.append(Path(db_path))
        return original(db_path)

    monkeypatch.setattr(runtime_upgrade, "open_store_for_offline_upgrade", record)
    result = runtime_upgrade.upgrade_local_store(path)
    assert calls == [path]
    assert result["from_version"] == 23
    assert result["to_version"] == CURRENT_SCHEMA_VERSION


def test_upgrade_local_store_rejects_future_without_touching_file(
    tmp_path: Path,
) -> None:
    from aigineering.core.sqlite_store import UnsupportedSchemaVersionError
    from aigineering.runtime_upgrade import upgrade_local_store

    path = tmp_path / "future.db"
    _native_store(path)
    _set_version(path, CURRENT_SCHEMA_VERSION + 1)
    before_sha = _sha256(path)
    before_entries = _entries(path)
    with pytest.raises(UnsupportedSchemaVersionError, match="newer than supported"):
        upgrade_local_store(path)
    assert _sha256(path) == before_sha
    assert _entries(path) == before_entries
    assert not (path.parent / "backups").exists()


@pytest.mark.parametrize("read_only", [False, True], ids=["writable", "read-only"])
@pytest.mark.parametrize("version", [23, 25])
def test_pending_wal_without_shm_rejected_without_sidecars(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: int,
    read_only: bool,
) -> None:
    from aigineering.core.sqlite_migrations import read_schema_version_readonly

    private = _private_temp_directory(tmp_path, monkeypatch)
    path = _wal_copy_fixture(tmp_path, f"v{version}-{read_only}", version)
    assert read_schema_version_readonly(path) == version
    assert list(private.iterdir()) == []
    message = "newer than supported" if version > CURRENT_SCHEMA_VERSION else ""
    _assert_rejected_without_modification(path, read_only=read_only, message=message)
    assert list(private.iterdir()) == []


def test_clean_store_precheck_and_readonly_open_use_immutable_without_sidecars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aigineering.core.sqlite_migrations import read_schema_version_readonly

    path = tmp_path / "clean.db"
    _native_store(path)
    before_entries = _entries(path)
    calls: list[object] = []
    original = sqlite3.connect

    def record(*args, **kwargs):
        calls.append(args[0] if args else kwargs.get("database"))
        return original(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", record)
    assert read_schema_version_readonly(path) == 24
    readonly_uris = [
        str(uri) for uri in calls if isinstance(uri, str) and "mode=ro" in uri
    ]
    assert readonly_uris
    assert all("immutable=1" in uri for uri in readonly_uris)
    assert _entries(path) == before_entries

    calls.clear()
    with SQLiteStore(str(path), read_only=True) as store:
        assert store.get_contract("kept-contract").name == "kept"
    readonly_uris = [
        str(uri) for uri in calls if isinstance(uri, str) and "mode=ro" in uri
    ]
    assert readonly_uris
    assert all("immutable=1" in uri for uri in readonly_uris)
    assert _entries(path) == before_entries


def test_read_only_audit_with_pending_wal_leaves_source_directory_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    private = _private_temp_directory(tmp_path, monkeypatch)
    path = _wal_copy_fixture(tmp_path, "audit")
    before_sha = _sha256(path)
    before_entries = _entries(path)

    with SQLiteStore(str(path), read_only=True) as reader:
        reader._validate_read_schema()
        assert reader.get_contract("wal-contract").name == "wal-contract"
    assert _sha256(path) == before_sha
    assert _entries(path) == before_entries
    assert not Path(f"{path}-shm").exists()
    assert list(private.iterdir()) == []

    snapshot = SQLiteStore.snapshot_from_path(path)
    try:
        assert snapshot.get_contract("wal-contract").name == "wal-contract"
    finally:
        snapshot.close()
    assert _sha256(path) == before_sha
    assert _entries(path) == before_entries
    assert not Path(f"{path}-shm").exists()
    assert list(private.iterdir()) == []


def test_live_wal_with_shm_precheck_uses_live_mode_ro_without_copying_sidecars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aigineering.core.sqlite_migrations import read_schema_version_readonly

    path = tmp_path / "live.db"
    _native_store(path)
    private = _private_temp_directory(tmp_path, monkeypatch)
    writer = SQLiteStore(str(path))
    try:
        writer.add_contract(Contract(id="live-contract", name="live-contract"))
        assert Path(f"{path}-wal").stat().st_size > 0
        before_entries = _entries(path)
        before_sha = _sha256(path)
        calls: list[object] = []
        original = sqlite3.connect

        def record(*args, **kwargs):
            calls.append(args[0] if args else kwargs.get("database"))
            return original(*args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", record)
        assert read_schema_version_readonly(path) == 24
        readonly_uris = [
            str(uri) for uri in calls if isinstance(uri, str) and "mode=ro" in uri
        ]
        assert readonly_uris
        assert all("immutable=1" not in uri for uri in readonly_uris)
        assert all(str(path.resolve().as_uri()) in uri for uri in readonly_uris)
        assert _entries(path) == before_entries
        assert _sha256(path) == before_sha
        assert list(private.iterdir()) == []
    finally:
        writer.close()
    with SQLiteStore(str(path)) as reader:
        assert reader.get_contract("live-contract").name == "live-contract"


class _SchemaStoreProbe:
    """Minimal Store collaborator for direct schema-initialization checks."""

    def __init__(self, *, allow_offline_upgrade: bool = False) -> None:
        self._allow_offline_upgrade = allow_offline_upgrade
        self.rebuilds = 0

    def get_all_contracts(self):
        return ()

    def get_all_assets(self):
        return ()

    def get_all(self):
        return ()

    def get_worker_registrations(self):
        return ()

    def scan_runtime_records(self, record_type=None):
        return ()

    def _rebuild_asset_graph_projection(self) -> None:
        self.rebuilds += 1


class _PeerCommitBeforeLockConnection(sqlite3.Connection):
    """Run a peer transaction immediately before BEGIN IMMEDIATE."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.peer_before_lock = None
        self.before_lock_calls = 0

    def execute(self, sql, parameters=(), /):
        if sql == "BEGIN IMMEDIATE" and self.peer_before_lock is not None:
            peer = self.peer_before_lock
            self.peer_before_lock = None
            self.before_lock_calls += 1
            peer()
        return super().execute(sql, parameters)


def _peer_interleaved_connection(path: Path, peer) -> sqlite3.Connection:
    connection = sqlite3.connect(str(path), factory=_PeerCommitBeforeLockConnection)
    connection.row_factory = sqlite3.Row
    connection.peer_before_lock = peer
    return connection


def _peer_commit(path: Path, statements: tuple[str, ...]) -> None:
    peer = sqlite3.connect(str(path))
    try:
        for statement in statements:
            peer.execute(statement)
        peer.commit()
    finally:
        peer.close()


def _sqlite_master_rows(connection: sqlite3.Connection) -> list[tuple]:
    return [
        tuple(row)
        for row in connection.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
        )
    ]


_USER_OBJECT_STATEMENTS = [
    pytest.param(
        (
            "CREATE TABLE legacy_facts (id TEXT PRIMARY KEY, body TEXT)",
            "INSERT INTO legacy_facts (id, body) VALUES ('f1', 'kept')",
        ),
        id="user-table",
    ),
    pytest.param(
        ("CREATE VIEW legacy_view AS SELECT 1 AS value",),
        id="user-view",
    ),
    pytest.param(
        (
            "CREATE TABLE sqliteFacts (body TEXT)",
            "INSERT INTO sqliteFacts (body) VALUES ('kept')",
        ),
        id="sqlite-prefix-table",
    ),
    pytest.param(
        ("CREATE VIEW SQLiteView AS SELECT 1 AS value",),
        id="uppercase-prefix-view",
    ),
    pytest.param(
        (
            "CREATE TABLE SQLiteItems (body TEXT)",
            "INSERT INTO SQLiteItems (body) VALUES ('kept')",
            "CREATE INDEX sqliteIdx ON SQLiteItems (body)",
        ),
        id="user-index",
    ),
    pytest.param(
        (
            "CREATE TABLE sqliteLog (body TEXT)",
            "INSERT INTO sqliteLog (body) VALUES ('kept')",
            "CREATE TRIGGER sqliteLogTrigger AFTER INSERT ON sqliteLog "
            "BEGIN SELECT 1; END",
        ),
        id="user-trigger",
    ),
]


@pytest.mark.parametrize("statements", _USER_OBJECT_STATEMENTS)
def test_non_empty_database_without_version_table_rejected_unchanged(
    tmp_path: Path, statements: tuple[str, ...]
) -> None:
    path = tmp_path / "no-version.db"
    _execute(path, tuple((statement, ()) for statement in statements))
    _assert_rejected_without_modification(
        path, message="missing or non-integer schema version"
    )
    _assert_rejected_without_modification(
        path, read_only=True, message="missing or non-integer schema version"
    )


@pytest.mark.parametrize("statements", _USER_OBJECT_STATEMENTS)
def test_initialize_sqlite_schema_rejects_user_objects_without_version_table(
    statements: tuple[str, ...],
) -> None:
    from aigineering.core.sqlite_migrations import (
        UnsupportedSchemaVersionError as MigrationUnsupportedSchemaVersionError,
        initialize_sqlite_schema,
    )

    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    try:
        for statement in statements:
            connection.execute(statement)
        connection.commit()
        before = _sqlite_master_rows(connection)
        with pytest.raises(
            MigrationUnsupportedSchemaVersionError,
            match="missing or non-integer schema version",
        ):
            initialize_sqlite_schema(connection, _SchemaStoreProbe())
        assert _sqlite_master_rows(connection) == before
        assert (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                "AND name = 'schema_version'"
            ).fetchone()
            is None
        )
    finally:
        connection.close()


def test_internal_only_database_initializes_as_fresh() -> None:
    from aigineering.core.sqlite_migrations import initialize_sqlite_schema

    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("CREATE TABLE auto (id INTEGER PRIMARY KEY AUTOINCREMENT)")
        connection.execute("DROP TABLE auto")
        connection.commit()
        internal_names = [
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        ]
        assert internal_names == ["sqlite_sequence"]
        probe = _SchemaStoreProbe()
        initialize_sqlite_schema(connection, probe)
        rows = connection.execute("SELECT version FROM schema_version").fetchall()
        assert [row["version"] for row in rows] == [CURRENT_SCHEMA_VERSION]
        tables = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert {"assets", "contracts", "runtime_records"} <= tables
        assert probe.rebuilds == 1
    finally:
        connection.close()


def test_initialize_rechecks_user_objects_committed_before_writer_lock(
    tmp_path: Path,
) -> None:
    from aigineering.core.sqlite_migrations import (
        UnsupportedSchemaVersionError as MigrationUnsupportedSchemaVersionError,
        initialize_sqlite_schema,
    )

    path = tmp_path / "race-user-object.db"

    def peer() -> None:
        _peer_commit(
            path,
            (
                "CREATE TABLE legacy_facts (id TEXT PRIMARY KEY, body TEXT)",
                "INSERT INTO legacy_facts (id, body) VALUES ('f1', 'kept')",
            ),
        )

    connection = _peer_interleaved_connection(path, peer)
    try:
        with pytest.raises(
            MigrationUnsupportedSchemaVersionError,
            match="missing or non-integer schema version",
        ):
            initialize_sqlite_schema(connection, _SchemaStoreProbe())
        assert connection.before_lock_calls == 1
        assert (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                "AND name = 'schema_version'"
            ).fetchone()
            is None
        )
        tables = [
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            )
        ]
        assert tables == ["legacy_facts"]
        rows = connection.execute("SELECT id, body FROM legacy_facts").fetchall()
        assert [tuple(row) for row in rows] == [("f1", "kept")]
    finally:
        connection.close()


def test_initialize_rechecks_old_schema_committed_before_writer_lock(
    tmp_path: Path,
) -> None:
    from aigineering.core.sqlite_migrations import (
        UnsupportedSchemaVersionError as MigrationUnsupportedSchemaVersionError,
        initialize_sqlite_schema,
    )

    path = tmp_path / "race-old-version.db"

    def peer() -> None:
        _peer_commit(
            path,
            (
                "CREATE TABLE schema_version "
                "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)",
                "INSERT INTO schema_version (version, applied_at) "
                "VALUES (23, 'legacy')",
                "CREATE TABLE legacy_facts (id TEXT PRIMARY KEY, body TEXT)",
                "INSERT INTO legacy_facts (id, body) VALUES ('f1', 'kept')",
            ),
        )

    connection = _peer_interleaved_connection(path, peer)
    try:
        with pytest.raises(
            MigrationUnsupportedSchemaVersionError,
            match="older than the supported minimum",
        ):
            initialize_sqlite_schema(
                connection, _SchemaStoreProbe(allow_offline_upgrade=False)
            )
        assert connection.before_lock_calls == 1
        versions = [
            row["version"]
            for row in connection.execute("SELECT version FROM schema_version")
        ]
        assert versions == [23]
        tables = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert "asset_contents" not in tables
        assert "asset_definitions" not in tables
        rows = connection.execute("SELECT id, body FROM legacy_facts").fetchall()
        assert [tuple(row) for row in rows] == [("f1", "kept")]
    finally:
        connection.close()


def test_initialize_migrates_marked_offline_old_schema_committed_before_lock(
    tmp_path: Path,
) -> None:
    from aigineering.core.sqlite_migrations import initialize_sqlite_schema

    path = tmp_path / "race-marked-old-version.db"

    def peer() -> None:
        _peer_commit(
            path,
            (
                "CREATE TABLE schema_version "
                "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)",
                "INSERT INTO schema_version (version, applied_at) "
                "VALUES (23, 'legacy')",
                "CREATE TABLE legacy_facts (id TEXT PRIMARY KEY, body TEXT)",
                "INSERT INTO legacy_facts (id, body) VALUES ('f1', 'kept')",
            ),
        )

    probe = _SchemaStoreProbe(allow_offline_upgrade=True)
    connection = _peer_interleaved_connection(path, peer)
    try:
        initialize_sqlite_schema(connection, probe)
        assert connection.before_lock_calls == 1
        versions = [
            row["version"]
            for row in connection.execute("SELECT version FROM schema_version")
        ]
        assert versions == [CURRENT_SCHEMA_VERSION]
        tables = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert {"assets", "contracts", "runtime_records"} <= tables
        rows = connection.execute("SELECT id, body FROM legacy_facts").fetchall()
        assert [tuple(row) for row in rows] == [("f1", "kept")]
        assert probe.rebuilds == 1
    finally:
        connection.close()


def test_initialize_accepts_current_schema_committed_before_lock_without_restamp(
    tmp_path: Path,
) -> None:
    from aigineering.core.sqlite_migrations import initialize_sqlite_schema

    path = tmp_path / "race-current-version.db"

    def peer() -> None:
        _peer_commit(
            path,
            (
                "CREATE TABLE schema_version "
                "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)",
                "INSERT INTO schema_version (version, applied_at) "
                "VALUES (24, 'original')",
                "CREATE TABLE legacy_facts (id TEXT PRIMARY KEY, body TEXT)",
                "INSERT INTO legacy_facts (id, body) VALUES ('f1', 'kept')",
            ),
        )

    probe = _SchemaStoreProbe()
    connection = _peer_interleaved_connection(path, peer)
    try:
        initialize_sqlite_schema(connection, probe)
        assert connection.before_lock_calls == 1
        rows = connection.execute(
            "SELECT version, applied_at FROM schema_version"
        ).fetchall()
        assert [tuple(row) for row in rows] == [(CURRENT_SCHEMA_VERSION, "original")]
        facts = connection.execute("SELECT id, body FROM legacy_facts").fetchall()
        assert [tuple(row) for row in facts] == [("f1", "kept")]
        assert probe.rebuilds == 0
    finally:
        connection.close()


def test_concurrent_first_open_same_new_database_initializes_once(
    tmp_path: Path,
) -> None:
    path = tmp_path / "concurrent-new.db"
    workers = 4
    barrier = Barrier(workers)

    def open_and_write(index: int) -> int:
        barrier.wait(timeout=5)
        with SQLiteStore(str(path)) as store:
            store.add_contract(Contract(id=f"contract-{index}", name="concurrent"))
            return store.schema_version

    with ThreadPoolExecutor(max_workers=workers) as executor:
        versions = list(executor.map(open_and_write, range(workers)))
    assert versions == [CURRENT_SCHEMA_VERSION] * workers
    with SQLiteStore(str(path)) as reopened:
        assert sorted(contract.id for contract in reopened.get_all_contracts()) == [
            f"contract-{index}" for index in range(workers)
        ]


def test_concurrent_offline_upgrade_opens_same_old_database_migrates_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aigineering.core.sqlite_migrations import SQLiteMigrator
    from aigineering.core.sqlite_store import open_store_for_offline_upgrade

    path = tmp_path / "concurrent-old.db"
    with SQLiteStore(str(path)) as store:
        store.add_contract(Contract(id="kept-contract", name="kept"))
    old_version = 21
    _set_version(path, old_version)

    migrated: list[int] = []
    original = SQLiteMigrator.run_migrations

    def record(migrator, current):
        migrated.append(current)
        return original(migrator, current)

    monkeypatch.setattr(SQLiteMigrator, "run_migrations", record)
    workers = 4
    barrier = Barrier(workers)

    def open_offline(_index: int) -> tuple[int, str]:
        barrier.wait(timeout=5)
        with open_store_for_offline_upgrade(path) as store:
            return store.schema_version, store.get_contract("kept-contract").name

    with ThreadPoolExecutor(max_workers=workers) as executor:
        results = list(executor.map(open_offline, range(workers)))
    assert results == [(CURRENT_SCHEMA_VERSION, "kept")] * workers
    assert migrated == [old_version]


def test_active_empty_wal_with_shm_precheck_reads_original_in_ro_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aigineering.core.sqlite_migrations import read_schema_version_readonly

    path = tmp_path / "empty-wal.db"
    _native_store(path)
    private = _private_temp_directory(tmp_path, monkeypatch)
    writer = SQLiteStore(str(path))
    try:
        writer.add_contract(Contract(id="empty-wal-contract", name="empty-wal"))
        writer._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        wal = Path(f"{path}-wal")
        assert wal.exists() and wal.stat().st_size == 0
        assert Path(f"{path}-shm").exists()
        before_entries = _entries(path)
        before_sha = _sha256(path)
        calls: list[object] = []
        original = sqlite3.connect

        def record(*args, **kwargs):
            calls.append(args[0] if args else kwargs.get("database"))
            return original(*args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", record)
        assert read_schema_version_readonly(path) == CURRENT_SCHEMA_VERSION
        readonly_uris = [
            str(uri) for uri in calls if isinstance(uri, str) and "mode=ro" in uri
        ]
        assert readonly_uris
        assert all("immutable=1" not in uri for uri in readonly_uris)
        assert all(str(path.resolve().as_uri()) in uri for uri in readonly_uris)
        assert _entries(path) == before_entries
        assert _sha256(path) == before_sha
        assert list(private.iterdir()) == []
    finally:
        writer.close()
