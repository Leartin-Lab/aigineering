"""SQLite schema initialization and historical data migrations."""

from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from aigineering.core.activation import activation_names
from aigineering.core.asset_versions import replacement_claim_payload
from aigineering.core.ids import now_iso
from aigineering.core.sqlite_schema import (
    DDL_CREATE_ACTIVATION_REFS,
    DDL_CREATE_DECLARED_OUTPUTS,
    DDL_CREATE_IDEMPOTENCY,
    DDL_CREATE_RUNTIME_LIFECYCLE,
    DDL_CREATE_RUNTIME_RECORDS,
    DDL_CREATE_SCHEMA_VERSION,
    DDL_CREATE_WORKER_CLAIMS,
    DDL_CREATE_WORKER_REGISTRATIONS,
    DDL_CREATE_ASSET_CONTENTS,
    DDL_CREATE_ASSET_DEFINITIONS,
    DDL_CREATE_DEFINITION_CONTENT_ASSERTIONS,
    DDL_INDEXES,
    TABLE_DDL,
)
from aigineering.core.asset_graph_facts import legacy_asset_graph_record
from aigineering.core.worker_routing import worker_registration_record
from aigineering.protocol.runtime_record import create_runtime_record
from aigineering.protocol.wire import (
    asset_to_dict,
    contract_to_dict,
    trace_entry_to_dict,
)

MIN_SUPPORTED_SCHEMA_VERSION = 24
CURRENT_SCHEMA_VERSION = 24


class UnsupportedSchemaVersionError(ValueError, RuntimeError):
    """The database schema version cannot be opened by the default reader."""


def _is_integer_version(version: object) -> bool:
    return isinstance(version, int) and not isinstance(version, bool)


def is_supported_schema_version(version: int) -> bool:
    """Default open range: MIN_SUPPORTED_SCHEMA_VERSION <= version <= CURRENT."""
    return _is_integer_version(version) and (
        MIN_SUPPORTED_SCHEMA_VERSION <= version <= CURRENT_SCHEMA_VERSION
    )


def _future_schema_version_error(version: int) -> UnsupportedSchemaVersionError:
    return UnsupportedSchemaVersionError(
        f"SQLite schema version {version} is newer than supported "
        f"version {CURRENT_SCHEMA_VERSION}. Refusing to open — this build "
        "cannot read a newer database. Back up the Store and use a newer "
        "runtime or the explicit offline upgrade entry after installing it."
    )


def _old_schema_version_error(version: int) -> UnsupportedSchemaVersionError:
    return UnsupportedSchemaVersionError(
        f"SQLite schema version {version} is older than the supported minimum "
        f"version {MIN_SUPPORTED_SCHEMA_VERSION}. Refusing to open — back up "
        "the Store and use the explicit offline upgrade entry "
        "(open_store_for_offline_upgrade) to migrate it first."
    )


def _missing_schema_version_error() -> UnsupportedSchemaVersionError:
    return UnsupportedSchemaVersionError(
        "SQLite database has a missing or non-integer schema version. "
        "Refusing to open — back up the Store, verify the database, and use "
        "the explicit offline upgrade entry only for a supported initialized "
        "Store."
    )


def _uninitialized_schema_version_error() -> UnsupportedSchemaVersionError:
    return UnsupportedSchemaVersionError(
        "SQLite file does not contain a supported initialized Store. "
        "Refusing to open — back up the Store and verify the schema version "
        "before using the explicit offline upgrade entry."
    )


def _unsupported_schema_version_error(version: int) -> UnsupportedSchemaVersionError:
    if _is_integer_version(version) and version > CURRENT_SCHEMA_VERSION:
        return _future_schema_version_error(version)
    if _is_integer_version(version):
        return _old_schema_version_error(version)
    return _missing_schema_version_error()


def _ensure_supported_schema_version(version: int) -> int:
    if not is_supported_schema_version(version):
        raise _unsupported_schema_version_error(version)
    return version


def _ensure_offline_upgrade_schema_version(version: int) -> int:
    if not _is_integer_version(version):
        raise _missing_schema_version_error()
    if version > CURRENT_SCHEMA_VERSION:
        raise _future_schema_version_error(version)
    if version < 1:
        raise _uninitialized_schema_version_error()
    return version


def _strict_schema_version(connection: sqlite3.Connection) -> int:
    try:
        rows = connection.execute("SELECT version FROM schema_version").fetchall()
    except sqlite3.Error as exc:
        raise _missing_schema_version_error() from exc
    if not rows:
        raise _missing_schema_version_error()
    versions = [row[0] for row in rows]
    if any(not _is_integer_version(version) for version in versions):
        raise _missing_schema_version_error()
    return max(versions)


def _has_pending_wal(path: Path) -> bool:
    wal = Path(f"{path}-wal")
    try:
        return wal.is_file() and wal.stat().st_size > 0
    except OSError:
        return False


def _copy_database_for_readonly(path: Path, destination: Path) -> Path:
    """Copy db + WAL only; never open/copy ``-shm`` in-process.

    SQLite WAL locks live on the ``-shm`` inode. Reading or copying that file
    through a plain fd and closing it can drop this process's POSIX record
    locks, letting another connection checkpoint and delete a live WAL. The
    copy is only used when no ``-shm`` exists (so no live SQLite WAL
    connection can be attached), and SQLite rebuilds a private shm for the
    copy from the copied db + WAL.
    """
    copy = destination / path.name
    shutil.copyfile(path, copy)
    wal = Path(f"{path}-wal")
    if wal.is_file():
        shutil.copyfile(wal, Path(f"{copy}-wal"))
    return copy


@contextmanager
def safe_readonly_connection(db_path: str | Path) -> Iterator[sqlite3.Connection]:
    """Open a read-only connection without writing into the source directory.

    A clean Store (no non-empty ``-wal``) opens the original with
    ``immutable=1``; that creates no sidecars and is safe because no pending
    WAL frames exist. When live WAL sidecars exist, open the original with
    ``mode=ro`` so SQLite participates in the existing WAL/SHM lock protocol
    without creating files. Only a pending WAL without ``-shm`` (no live WAL
    connection can exist) is copied into a private temporary directory.
    """
    path = Path(db_path)
    wal = Path(f"{path}-wal")
    shm = Path(f"{path}-shm")
    if shm.exists() and wal.exists():
        connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    elif _has_pending_wal(path):
        with tempfile.TemporaryDirectory(prefix="aigineering-readonly-") as tmp:
            copy = _copy_database_for_readonly(path, Path(tmp))
            connection = sqlite3.connect(f"{copy.resolve().as_uri()}?mode=ro", uri=True)
            try:
                yield connection
            finally:
                connection.close()
        return
    else:
        connection = sqlite3.connect(
            f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True
        )
    try:
        yield connection
    finally:
        connection.close()


def read_schema_version_readonly(db_path: str | Path) -> int:
    """Read the stored version without creating WAL/SHM or modifying the file."""
    try:
        with safe_readonly_connection(db_path) as connection:
            return _strict_schema_version(connection)
    except sqlite3.Error as exc:
        raise _missing_schema_version_error() from exc


class SQLiteMigrator:
    """Own schema evolution while the Store remains one operational facade."""

    def __init__(self, connection: sqlite3.Connection, store) -> None:
        self._conn = connection
        self._store = store

    def create_tables(self) -> None:
        for ddl in TABLE_DDL:
            self._conn.execute(ddl)
        for idx_ddl in DDL_INDEXES:
            self._conn.execute(idx_ddl)

    def current_schema_version(self) -> int:
        cur = self._conn.execute("SELECT MAX(version) FROM schema_version")
        row = cur.fetchone()
        return row[0] if row and row[0] is not None else 0

    def _ensure_contract_columns(self) -> None:
        existing = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(contracts)").fetchall()
        }
        if "minting_authority" not in existing:
            self._conn.execute(
                "ALTER TABLE contracts ADD COLUMN minting_authority TEXT NOT NULL DEFAULT '[]'"
            )
        if "sensitive_input_policy" not in existing:
            self._conn.execute(
                "ALTER TABLE contracts ADD COLUMN sensitive_input_policy TEXT"
            )
        if "worker_capabilities" not in existing:
            self._conn.execute(
                "ALTER TABLE contracts ADD COLUMN worker_capabilities TEXT NOT NULL DEFAULT '[]'"
            )
        if "worker_pools" not in existing:
            self._conn.execute(
                "ALTER TABLE contracts ADD COLUMN worker_pools TEXT NOT NULL DEFAULT '[]'"
            )
        if "acceptance_policy" not in existing:
            self._conn.execute(
                "ALTER TABLE contracts ADD COLUMN acceptance_policy TEXT"
            )
        if "context_asset_ids" not in existing:
            self._conn.execute(
                "ALTER TABLE contracts "
                "ADD COLUMN context_asset_ids TEXT NOT NULL DEFAULT '[]'"
            )
        if "delegation_capabilities" not in existing:
            self._conn.execute(
                "ALTER TABLE contracts "
                "ADD COLUMN delegation_capabilities TEXT NOT NULL DEFAULT '[]'"
            )
        if "delegation_pools" not in existing:
            self._conn.execute(
                "ALTER TABLE contracts "
                "ADD COLUMN delegation_pools TEXT NOT NULL DEFAULT '[]'"
            )

    def _record_schema_version(self, version: int) -> None:
        self._conn.execute("DELETE FROM schema_version")
        self._conn.execute(
            "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)",
            (version, now_iso()),
        )

    def run_migrations(self, current: int) -> None:
        """Apply versioned migrations inside the schema writer transaction."""
        if current < 1:
            self._record_schema_version(1)
        if current < 2:
            self._migrate_to_v2()
            self._record_schema_version(2)
        if current < 3:
            self._migrate_to_v3()
            self._record_schema_version(3)
        if current < 4:
            self._migrate_to_v4()
            self._record_schema_version(4)
        if current < 5:
            self._migrate_to_v5()
            self._record_schema_version(5)
        if current < 6:
            self._migrate_to_v6()
            self._record_schema_version(6)
        if current < 7:
            self._migrate_to_v7()
            self._record_schema_version(7)
        if current < 8:
            self._migrate_to_v8()
            self._record_schema_version(8)
        if current < 9:
            self._migrate_to_v9()
            self._record_schema_version(9)
        if current < 10:
            self._migrate_to_v10()
            self._record_schema_version(10)
        if current < 11:
            self._migrate_to_v11()
            self._record_schema_version(11)
        if current < 12:
            self._migrate_to_v12()
            self._record_schema_version(12)
        if current < 13:
            self._migrate_to_v13()
            self._record_schema_version(13)
        if current < 14:
            self._migrate_to_v14()
            self._record_schema_version(14)
        if current < 15:
            self._migrate_to_v15()
            self._record_schema_version(15)
        if current < 16:
            self._migrate_to_v16()
            self._record_schema_version(16)
        if current < 17:
            self._migrate_to_v17()
            self._record_schema_version(17)
        if current < 18:
            self._migrate_to_v18()
            self._record_schema_version(18)
        if current < 19:
            self._migrate_to_v19()
            self._record_schema_version(19)
        if current < 20:
            self._migrate_to_v20()
            self._record_schema_version(20)
        if current < 21:
            self._migrate_to_v21()
            self._record_schema_version(21)
        if current < 22:
            self._migrate_to_v22()
            self._record_schema_version(22)
        if current < 23:
            self._migrate_to_v23()
            self._record_schema_version(23)
        if current < 24:
            # Complete Candidate heads and receipt-bound claim transitions.
            self._record_schema_version(24)

    def _migrate_to_v17(self) -> None:
        """Separate Contract execution requirements from delegation scope."""
        self._ensure_contract_columns()

    def _migrate_to_v18(self) -> None:
        """Mark readers that enforce input-binding identity versions."""

    def _migrate_to_v19(self) -> None:
        """Gate paired returns and audit historical allowance grant provenance."""
        if self._conn.execute(
            "SELECT 1 FROM runtime_records "
            "WHERE record_type = 'allowance.returned' LIMIT 1"
        ).fetchone():
            raise ValueError(
                "schema 19 upgrade refuses pre-existing allowance.returned facts"
            )
        from aigineering.core.causal_allowance import validate_allowance_grants

        contracts = tuple(self._store.get_all_contracts())
        records = tuple(record for _, record in self._store.scan_runtime_records())
        try:
            validate_allowance_grants(contracts, (), records)
        except ValueError as exc:
            raise ValueError(
                "schema 19 upgrade refuses allowance facts without canonical "
                "Candidate commitment provenance"
            ) from exc

    def _migrate_to_v20(self) -> None:
        """Refuse imported prerequisite facts older readers would ignore."""
        found = self._conn.execute(
            "SELECT record_type FROM runtime_records WHERE record_type IN (?, ?) LIMIT 1",
            ("claim.constraint.placed", "claim.constraint.released"),
        ).fetchone()
        if found is not None:
            raise ValueError(
                "schema 20 upgrade refuses pre-existing claim constraint facts"
            )

    def _migrate_to_v21(self) -> None:
        """Refuse assignment facts written by readers without claim gates."""
        found = self._conn.execute(
            "SELECT record_type FROM runtime_records WHERE record_type = ? LIMIT 1",
            ("claim.assignment.changed",),
        ).fetchone()
        if found is not None:
            raise ValueError(
                "schema 21 upgrade refuses pre-existing task assignment facts"
            )

    def _migrate_to_v22(self) -> None:
        """Fence readers that ignore mechanical output-source policy fields."""

    def _migrate_to_v23(self) -> None:
        """Fence readers lacking declared Asset conditions and completion checks."""

    def _migrate_to_v2(self) -> None:
        """Add 040 transactional worker state and contract authority metadata."""
        self._ensure_contract_columns()
        for ddl in (DDL_CREATE_WORKER_CLAIMS, DDL_CREATE_IDEMPOTENCY):
            self._conn.execute(ddl)
        for idx_ddl in DDL_INDEXES:
            self._conn.execute(idx_ddl)

    def _migrate_to_v3(self) -> None:
        """Persist trace usage metadata for LLM token/cost accounting."""
        existing = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(trace_events)").fetchall()
        }
        if "usage_metadata" not in existing:
            self._conn.execute(
                "ALTER TABLE trace_events ADD COLUMN usage_metadata TEXT"
            )

    def _migrate_to_v4(self) -> None:
        """Add dependency/output index tables and backfill from existing
        contracts so upgraded databases do not return false negatives."""
        for ddl in (
            DDL_CREATE_ACTIVATION_REFS,
            DDL_CREATE_DECLARED_OUTPUTS,
            DDL_CREATE_RUNTIME_LIFECYCLE,
        ):
            self._conn.execute(ddl)
        for idx_ddl in DDL_INDEXES:
            self._conn.execute(idx_ddl)

        # Backfill: register activation refs and declared outputs for every
        # contract already in the database.
        import json as _json

        rows = list(self._conn.execute("SELECT id, activation, outputs FROM contracts"))
        for row in rows:
            contract_id = row["id"]
            activation: str = row["activation"] or ""
            outputs_raw: str = row["outputs"] or "[]"

            for asset_name in activation_names(activation):
                self._conn.execute(
                    "INSERT OR IGNORE INTO contract_activation_refs "
                    "(contract_id, asset_name) VALUES (?, ?)",
                    (contract_id, asset_name),
                )
            try:
                declared = _json.loads(outputs_raw)
                if isinstance(declared, list):
                    for output_name in declared:
                        self._conn.execute(
                            "INSERT OR IGNORE INTO contract_declared_outputs "
                            "(contract_id, output_name) VALUES (?, ?)",
                            (contract_id, str(output_name)),
                        )
            except _json.JSONDecodeError:
                pass

    def _migrate_to_v5(self) -> None:
        """Persist routing constraints and trusted worker registrations."""
        self._ensure_contract_columns()
        self._conn.execute(DDL_CREATE_WORKER_REGISTRATIONS)
        for idx_ddl in DDL_INDEXES:
            self._conn.execute(idx_ddl)

    def _migrate_to_v6(self) -> None:
        """Add and backfill the append-only runtime-record envelope."""
        self._conn.execute(DDL_CREATE_RUNTIME_RECORDS)
        for idx_ddl in DDL_INDEXES:
            self._conn.execute(idx_ddl)
        for contract in self._store.get_all_contracts():
            self._store._insert_runtime_record(
                create_runtime_record(
                    "contract.declared", {"contract": contract_to_dict(contract)}
                )
            )
        for asset in self._store.get_all_assets():
            self._store._insert_runtime_record(
                create_runtime_record(
                    "asset.committed",
                    {"asset": asset_to_dict(asset), "contract_id": asset.created_by},
                )
            )
        for entry in self._store.get_all():
            self._store._insert_runtime_record(
                create_runtime_record(
                    "trace.recorded", {"trace": trace_entry_to_dict(entry)}
                )
            )
        for row in self._conn.execute("SELECT * FROM claims ORDER BY id").fetchall():
            claim = self._store._row_to_replacement_claim(row)
            self._store._insert_runtime_record(
                create_runtime_record(
                    "replacement.claimed",
                    {"claim": replacement_claim_payload(claim)},
                )
            )
        for row in self._conn.execute(
            "SELECT contract_id, idempotency_key, result_json FROM idempotency_records"
        ).fetchall():
            self._store._insert_runtime_record(
                create_runtime_record(
                    "idempotency.bound",
                    {
                        "contract_id": row["contract_id"],
                        "key": row["idempotency_key"],
                        "result": json.loads(row["result_json"]),
                    },
                )
            )
        for registration in self._store.get_worker_registrations():
            self._store._insert_runtime_record(worker_registration_record(registration))

    def _migrate_to_v7(self) -> None:
        """Add monotonic fencing epochs to the derived claim head."""
        columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(worker_claims)")
        }
        if "epoch" not in columns:
            self._conn.execute(
                "ALTER TABLE worker_claims ADD COLUMN epoch INTEGER NOT NULL DEFAULT 1"
            )
        rows = self._conn.execute(
            "SELECT * FROM worker_claims ORDER BY rowid"
        ).fetchall()
        for row in rows:
            granted = create_runtime_record(
                "claim.granted",
                {
                    "claim_id": row["claim_id"],
                    "contract_id": row["contract_id"],
                    "epoch": int(row["epoch"]),
                    "lease_until": row["lease_until"],
                    "package_id": row["package_id"],
                    "worker_id": row["worker_id"],
                },
                recorded_at=row["created_at"],
            )
            self._store._insert_runtime_record(granted)
            if row["status"] == "submitted":
                self._store._insert_runtime_record(
                    create_runtime_record(
                        "claim.submitted",
                        {
                            "claim_id": row["claim_id"],
                            "contract_id": row["contract_id"],
                            "epoch": int(row["epoch"]),
                            "package_id": row["package_id"],
                            "worker_id": row["worker_id"],
                        },
                        causal_parents=[granted.id],
                        recorded_at=row["updated_at"],
                    )
                )

    def _migrate_to_v8(self) -> None:
        """Enforce exactly one immutable Genesis record per Store."""
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_runtime_records_one_genesis "
            "ON runtime_records(record_type) WHERE record_type = 'domain.genesis'"
        )

    def _migrate_to_v9(self) -> None:
        """Enforce one immutable terminal fact per Contract."""
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS "
            "idx_runtime_records_one_terminal_per_contract "
            "ON runtime_records(json_extract(payload_json, '$.contract_id')) "
            "WHERE record_type = 'lifecycle.terminal'"
        )

    def _migrate_to_v10(self) -> None:
        """Prevent actor/key identities from being rebound to new public keys."""
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_runtime_records_one_actor_key "
            "ON runtime_records("
            "json_extract(payload_json, '$.actor_id'), "
            "json_extract(payload_json, '$.key_id')) "
            "WHERE record_type = 'actor.authorized'"
        )

    def _migrate_to_v11(self) -> None:
        """Make actor-key revocation a single immutable decision."""
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS "
            "idx_runtime_records_one_actor_revocation "
            "ON runtime_records("
            "json_extract(payload_json, '$.actor_id'), "
            "json_extract(payload_json, '$.key_id')) "
            "WHERE record_type = 'actor.revoked'"
        )

    def _migrate_to_v12(self) -> None:
        """Bind the worker routing projection to Candidate actor keys."""
        columns = {
            row[1]
            for row in self._conn.execute("PRAGMA table_info(worker_registrations)")
        }
        if "actor_id" not in columns:
            self._conn.execute(
                "ALTER TABLE worker_registrations "
                "ADD COLUMN actor_id TEXT NOT NULL DEFAULT ''"
            )
        if "key_id" not in columns:
            self._conn.execute(
                "ALTER TABLE worker_registrations "
                "ADD COLUMN key_id TEXT NOT NULL DEFAULT ''"
            )

    def _migrate_to_v13(self) -> None:
        """Persist Contract-bound output acceptance policy."""
        self._ensure_contract_columns()

    def _migrate_to_v14(self) -> None:
        """Add rebuildable definition/content graph indexes and legacy facts."""
        for ddl in (
            DDL_CREATE_ASSET_CONTENTS,
            DDL_CREATE_ASSET_DEFINITIONS,
            DDL_CREATE_DEFINITION_CONTENT_ASSERTIONS,
        ):
            self._conn.execute(ddl)
        for index in DDL_INDEXES:
            self._conn.execute(index)

        genesis_records = self._store.scan_runtime_records(record_type="domain.genesis")
        domain_id = (
            str(genesis_records[0][1].payload["manifest"]["id"])
            if genesis_records
            else "legacy:unbound"
        )
        asset_records = {
            str(record.payload["asset"]["id"]): record.id
            for _, record in self._store.scan_runtime_records(
                record_type="asset.committed"
            )
        }
        for asset in self._store.get_all_assets():
            record = legacy_asset_graph_record(
                asset,
                domain_id=domain_id,
                causal_parent=asset_records.get(asset.id, ""),
            )
            self._store._insert_runtime_record(record)

    def _migrate_to_v15(self) -> None:
        """Bind exact context Asset references into v4 Contracts."""
        self._ensure_contract_columns()

    def _migrate_to_v16(self) -> None:
        """Persist deterministic derivation evidence for slice claims."""
        columns = {
            row["name"] for row in self._conn.execute("PRAGMA table_info(claims)")
        }
        if "derivation_version" not in columns:
            self._conn.execute(
                "ALTER TABLE claims ADD COLUMN derivation_version "
                "TEXT NOT NULL DEFAULT ''"
            )
        if "range_spec" not in columns:
            self._conn.execute(
                "ALTER TABLE claims ADD COLUMN range_spec TEXT NOT NULL DEFAULT ''"
            )


def _supported_schema_version(migrator: SQLiteMigrator) -> int:
    current = migrator.current_schema_version()
    if not _is_integer_version(current):
        raise _missing_schema_version_error()
    if current > CURRENT_SCHEMA_VERSION:
        raise _future_schema_version_error(current)
    return current


def _has_user_schema_objects(connection: sqlite3.Connection) -> bool:
    """Return whether any non-internal SQLite schema object already exists.

    GLOB is case-sensitive and treats ``_`` literally, so only SQLite's own
    lowercase ``sqlite_*`` internal objects (including autoindexes and
    ``sqlite_sequence``) are ignored.
    """
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name IS NOT NULL "
        "AND name NOT GLOB 'sqlite_*' LIMIT 1"
    ).fetchone()
    return row is not None


def _initialize_schema_locked(connection: sqlite3.Connection, store) -> None:
    """Decide and apply schema initialization under the writer lock."""
    migrator = SQLiteMigrator(connection, store)
    version_table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'"
    ).fetchone()
    if version_table is None:
        if _has_user_schema_objects(connection):
            raise _missing_schema_version_error()
        current = 0
        connection.execute(DDL_CREATE_SCHEMA_VERSION)
    else:
        current = _strict_schema_version(connection)
        if current > CURRENT_SCHEMA_VERSION:
            raise _future_schema_version_error(current)
        if current < 1:
            raise _missing_schema_version_error()
        if current < MIN_SUPPORTED_SCHEMA_VERSION and not getattr(
            store, "_allow_offline_upgrade", False
        ):
            raise _old_schema_version_error(current)
    if current == CURRENT_SCHEMA_VERSION:
        migrator.create_tables()
        return
    migrator.create_tables()
    migrator.run_migrations(current)
    store._rebuild_asset_graph_projection()


def initialize_sqlite_schema(connection: sqlite3.Connection, store) -> None:
    """Create or upgrade the Store in one writer transaction."""
    migrator = SQLiteMigrator(connection, store)
    version_table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'"
    ).fetchone()
    if version_table is not None:
        # Advisory pre-lock validation for an existing version table; the
        # writer transaction below re-reads all schema state before deciding.
        _supported_schema_version(migrator)
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        _initialize_schema_locked(connection, store)


def current_schema_version(connection: sqlite3.Connection) -> int:
    """Read the applied schema version without exposing migration internals."""
    return SQLiteMigrator(connection, None).current_schema_version()
