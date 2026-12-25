"""Explicit offline schema upgrade service for an existing local SQLite Store."""

from __future__ import annotations

import errno
import os
import re
import sqlite3
import stat
import time
from pathlib import Path

from aigineering.core.sqlite_migrations import (
    CURRENT_SCHEMA_VERSION,
    _ensure_offline_upgrade_schema_version,
    read_schema_version_readonly,
    safe_readonly_connection,
)
from aigineering.core.sqlite_store import open_store_for_offline_upgrade

_FAILURE_META_ATTR = "_aigineering_upgrade_failure"
_BACKUP_NAME_PATTERN = re.compile(r"\Aschema-[0-9]+-[0-9]+\.db\Z")

_COMMON_HINT = (
    "Stop all old writers and ensure the Store is offline and quiescent "
    "before retrying the offline upgrade."
)

_ERRNO_REASONS = {
    errno.ENOENT: "store_missing",
    errno.EACCES: "permission_denied",
    errno.EPERM: "permission_denied",
    errno.EEXIST: "backup_exists",
    errno.ENOTDIR: "invalid_path",
    errno.EISDIR: "invalid_path",
    errno.ENOSPC: "disk_full",
    errno.EROFS: "read_only_filesystem",
    errno.EIO: "io_error",
    errno.ELOOP: "invalid_path",
}

# Fixed, path-free failure policy. Every public upgrade failure selects one of
# these entries; raw exception text, filenames and SQL never enter output.
_FAILURE_POLICIES: dict[str, tuple[str, tuple[str, ...]]] = {
    "store_missing": (
        "SQLite Store file or required path does not exist.",
        ("Confirm the Store file path before retrying.",),
    ),
    "store_not_regular_file": (
        "SQLite Store path is not a regular file.",
        ("Point the upgrade at the regular SQLite Store file.",),
    ),
    "schema_invalid": (
        "SQLite Store schema is missing or malformed; refusing to upgrade.",
        ("Verify the database is an initialized SQLite Store.",),
    ),
    "schema_future": (
        "SQLite Store schema is newer than this runtime supports; refusing to upgrade.",
        ("Use a newer runtime for this Store instead of opening it with this build.",),
    ),
    "schema_uninitialized": (
        "SQLite Store is not an initialized supported Store; refusing to upgrade.",
        ("Verify the database path points to an initialized SQLite Store.",),
    ),
    "backup_exists": (
        "Backup target already exists; refusing to overwrite it.",
        ("Keep the existing backup and choose a fresh backup directory.",),
    ),
    "backup_directory_unsafe": (
        "Backup directory permissions are too broad; refusing to use it.",
        ("Use a private backup directory accessible only to its owner.",),
    ),
    "backup_failed": (
        "Backup creation failed; no migration was started.",
        ("Check the backup location and available space.",),
    ),
    "migration_failed": (
        "Schema migration failed; the source Store was rolled back and the "
        "pre-upgrade backup was kept.",
        ("Keep the pre-upgrade backup, resolve the condition, and retry.",),
    ),
    "post_upgrade_verification_failed": (
        "Schema migration completed, but post-upgrade verification failed; "
        "the pre-upgrade backup was kept.",
        ("Inspect the Store and retain the pre-upgrade backup for recovery.",),
    ),
    "post_upgrade_close_failed": (
        "Schema migration completed, but closing the Store failed; "
        "the pre-upgrade backup was kept.",
        ("Inspect the Store and retain the pre-upgrade backup for recovery.",),
    ),
    "permission_denied": (
        "Permission denied while accessing the Store or backup location.",
        ("Fix file or directory permissions.",),
    ),
    "invalid_path": (
        "A Store or backup path component is invalid.",
        ("Verify the Store path and backup directory.",),
    ),
    "disk_full": (
        "No space left on device while backing up or upgrading the Store.",
        ("Free disk space before retrying.",),
    ),
    "read_only_filesystem": (
        "The filesystem is read-only; backup or upgrade cannot be written.",
        ("Use a writable filesystem before retrying.",),
    ),
    "io_error": (
        "Input/output error while backing up or upgrading the Store.",
        ("Check storage health before retrying.",),
    ),
    "upgrade_failed": (
        "Offline Store upgrade failed.",
        ("Verify the Store and retry the offline upgrade.",),
    ),
}

_CLEANUP_WARNING = "backup_cleanup_failed"
_SAFE_WARNINGS = {_CLEANUP_WARNING, "store_close_failed"}


def _annotate_failure(
    exc: BaseException,
    *,
    explicit_reason: str | None = None,
    fallback_reason: str | None = None,
    backup_name: str | None = None,
    cleanup_failed: bool = False,
    warning: str | None = None,
) -> None:
    meta = _failure_metadata(exc)
    if not isinstance(meta, dict):
        meta = {}
    if explicit_reason in _FAILURE_POLICIES:
        meta["explicit_reason"] = explicit_reason
    if (
        fallback_reason in _FAILURE_POLICIES
        and "fallback_reason" not in meta
        and "explicit_reason" not in meta
    ):
        meta["fallback_reason"] = fallback_reason
    if (
        isinstance(backup_name, str)
        and _BACKUP_NAME_PATTERN.fullmatch(backup_name)
        and "backup_name" not in meta
    ):
        meta["backup_name"] = backup_name
    if cleanup_failed:
        warnings = meta.get("warnings")
        if not isinstance(warnings, list):
            warnings = []
        if _CLEANUP_WARNING not in warnings:
            warnings.append(_CLEANUP_WARNING)
        meta["warnings"] = warnings
    if warning in _SAFE_WARNINGS:
        warnings = meta.get("warnings")
        if not isinstance(warnings, list):
            warnings = []
        if warning not in warnings:
            warnings.append(warning)
        meta["warnings"] = warnings
    setattr(exc, _FAILURE_META_ATTR, meta)


def _failure_metadata(exc: BaseException) -> dict[str, object]:
    """Read only our metadata from the base exception dictionary."""
    try:
        attributes = object.__getattribute__(exc, "__dict__")
    except (AttributeError, TypeError):
        return {}
    if not isinstance(attributes, dict):
        return {}
    meta = attributes.get(_FAILURE_META_ATTR)
    return meta if isinstance(meta, dict) else {}


def _errno_failure_reason(exc: OSError) -> str | None:
    try:
        code = OSError.errno.__get__(exc, type(exc))
    except (AttributeError, TypeError):
        code = None
    if isinstance(code, int) and not isinstance(code, bool):
        return _ERRNO_REASONS.get(code)
    return None


def describe_upgrade_failure(exc: BaseException) -> dict[str, object]:
    """Return a fixed, whitelist-only failure description for CLI reporting.

    The raw exception message is never inspected or returned. Only controlled
    metadata attached by this module, exception type and numeric ``errno``
    select the reason.
    """
    meta = _failure_metadata(exc)

    reason: str | None = None
    explicit = meta.get("explicit_reason")
    if isinstance(exc, OSError):
        if explicit in _FAILURE_POLICIES:
            reason = explicit
        else:
            reason = _errno_failure_reason(exc)
        if reason is None:
            reason = "upgrade_failed"
    else:
        if explicit in _FAILURE_POLICIES:
            reason = explicit
        else:
            fallback = meta.get("fallback_reason")
            if fallback in _FAILURE_POLICIES:
                reason = fallback
    if reason is None:
        reason = "upgrade_failed"

    message, specific_hints = _FAILURE_POLICIES[reason]
    failure: dict[str, object] = {
        "reason": reason,
        "message": message,
        "hints": [*specific_hints, _COMMON_HINT],
    }
    backup_name = meta.get("backup_name")
    if isinstance(backup_name, str) and _BACKUP_NAME_PATTERN.fullmatch(backup_name):
        failure["backup"] = backup_name
    warnings = meta.get("warnings")
    if isinstance(warnings, list):
        safe_warnings = [warning for warning in warnings if warning in _SAFE_WARNINGS]
        if safe_warnings:
            failure["warnings"] = safe_warnings
    return failure


def _read_schema_version(path: Path) -> int:
    return read_schema_version_readonly(path)


def _read_runtime_revision(path: Path) -> int:
    try:
        with safe_readonly_connection(path) as connection:
            row = connection.execute(
                "SELECT COALESCE(MAX(revision), 0) FROM runtime_records"
            ).fetchone()
            return int(row[0]) if row is not None else 0
    except sqlite3.Error as exc:
        raise ValueError(
            "current SQLite schema is missing runtime revision data"
        ) from exc


def _copy_database_with_backup_api(
    source: sqlite3.Connection, destination: sqlite3.Connection
) -> None:
    """Copy one transaction-consistent database through SQLite's Backup API."""
    source.backup(destination)


def _create_backup(source_path: Path, backup_dir: Path, schema_version: int) -> Path:
    backup_path = backup_dir / f"schema-{schema_version}-{time.time_ns()}.db"
    created_dir = not backup_dir.exists()
    backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if backup_path.exists():
        raise FileExistsError(errno.EEXIST, "backup target already exists")
    if os.name != "nt":
        if created_dir:
            os.chmod(backup_dir, 0o700)
        elif stat.S_IMODE(backup_dir.stat().st_mode) & 0o077:
            error = PermissionError("backup directory permissions are too broad")
            _annotate_failure(error, explicit_reason="backup_directory_unsafe")
            raise error
    descriptor = os.open(
        backup_path,
        os.O_CREAT | os.O_EXCL | os.O_RDWR,
        0o600,
    )
    os.close(descriptor)

    destination: sqlite3.Connection | None = None
    try:
        os.chmod(backup_path, 0o600)
        with safe_readonly_connection(source_path) as source:
            destination = sqlite3.connect(backup_path)
            _copy_database_with_backup_api(source, destination)
            destination.commit()
            destination.close()
            destination = None
        return backup_path
    except BaseException as exc:
        if destination is not None:
            try:
                destination.close()
            except Exception:
                pass
            destination = None
        cleanup_failed = False
        try:
            backup_path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            cleanup_failed = True
        if isinstance(exc, Exception):
            _annotate_failure(
                exc,
                backup_name=backup_path.name,
                cleanup_failed=cleanup_failed,
            )
        raise


def upgrade_local_store(
    db_path: str | Path = ".aig/store.db",
    *,
    backup_dir: str | Path | None = None,
) -> dict[str, int | str | None]:
    """Back up and migrate an existing regular Store without resetting facts.

    Callers must stop every old writer and leave the Store offline and
    quiescent before running this offline upgrade. Future, missing, malformed
    and unsupported Stores are rejected before a backup is created or a
    writable Store is opened. A migration error leaves the completed
    pre-migration backup available for recovery.
    """
    path = Path(db_path)
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        error = FileNotFoundError(f"SQLite Store does not exist at {path}")
        _annotate_failure(error, explicit_reason="store_missing")
        raise error from None
    if not stat.S_ISREG(mode):
        error = ValueError(f"SQLite Store path is not a regular file: {path}")
        _annotate_failure(error, explicit_reason="store_not_regular_file")
        raise error

    try:
        stored_version = _read_schema_version(path)
    except Exception as exc:
        _annotate_failure(exc, explicit_reason="schema_invalid")
        raise
    try:
        from_version = _ensure_offline_upgrade_schema_version(stored_version)
    except Exception as exc:
        if not isinstance(stored_version, int) or isinstance(stored_version, bool):
            reason = "schema_invalid"
        elif stored_version > CURRENT_SCHEMA_VERSION:
            reason = "schema_future"
        else:
            reason = "schema_uninitialized"
        _annotate_failure(exc, explicit_reason=reason)
        raise

    if from_version == CURRENT_SCHEMA_VERSION:
        try:
            revision = _read_runtime_revision(path)
        except Exception as exc:
            _annotate_failure(exc, explicit_reason="schema_invalid")
            raise
        return {
            "from_version": from_version,
            "to_version": CURRENT_SCHEMA_VERSION,
            "backup": None,
            "revision": revision,
        }

    selected_backup_dir = (
        Path(backup_dir) if backup_dir is not None else path.parent / "backups"
    )
    try:
        backup_path = _create_backup(path, selected_backup_dir, from_version)
    except BaseException as exc:
        if isinstance(exc, Exception):
            _annotate_failure(exc, fallback_reason="backup_failed")
        raise

    try:
        store = open_store_for_offline_upgrade(path)
    except BaseException as exc:
        if isinstance(exc, Exception):
            _annotate_failure(
                exc,
                explicit_reason="migration_failed",
                backup_name=backup_path.name,
            )
        raise
    verification_error: BaseException | None = None
    to_version: int | None = None
    revision: int | None = None
    try:
        to_version = store.schema_version
        if to_version != CURRENT_SCHEMA_VERSION:
            error = RuntimeError(
                f"SQLite migration stopped at schema {to_version}; expected "
                f"{CURRENT_SCHEMA_VERSION}"
            )
            _annotate_failure(
                error,
                explicit_reason="post_upgrade_verification_failed",
                backup_name=backup_path.name,
            )
            raise error
        revision = store.get_runtime_revision()
    except BaseException as exc:
        if isinstance(exc, Exception):
            _annotate_failure(
                exc,
                explicit_reason="post_upgrade_verification_failed",
                backup_name=backup_path.name,
            )
        verification_error = exc

    try:
        store.close()
    except BaseException as close_error:
        if verification_error is not None:
            if isinstance(verification_error, Exception):
                _annotate_failure(
                    verification_error,
                    backup_name=backup_path.name,
                    warning="store_close_failed",
                )
        else:
            if isinstance(close_error, Exception):
                _annotate_failure(
                    close_error,
                    explicit_reason="post_upgrade_close_failed",
                    backup_name=backup_path.name,
                )
            verification_error = close_error

    if verification_error is not None:
        raise verification_error
    assert to_version is not None
    assert revision is not None
    return {
        "from_version": from_version,
        "to_version": to_version,
        "backup": str(backup_path),
        "revision": revision,
    }
