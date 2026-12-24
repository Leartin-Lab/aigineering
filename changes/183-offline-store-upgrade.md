# 183. Offline SQLite Store upgrade with backup-first recovery

`aig domain upgrade` and `upgrade_local_store` explicitly migrate an existing
local SQLite Store to schema 24. Callers must stop all old writers and leave
the Store offline and quiescent before running the upgrade; command help and
failure hints state this precondition. The upgrade rejects a missing path,
non-regular source path, malformed or uninitialized database, and future or
unsupported schema version before creating a backup or opening a writable
connection, leaving the source file and directory unchanged. An already-current
Store is a no-op: it reports no backup, creates no backup directory, and leaves
the source bytes and directory entries unchanged. The revision lookup for this
no-op uses the same sidecar-safe read-only connection policy, so it does not
create source `-wal` or `-shm` files.

Backups are created first with SQLite's standard Backup API through the
read-only safe connection strategy. The copy is transaction-consistent and
includes committed WAL content without raw file copying or writing sidecars
into the source directory. Backup targets are created exclusively under
`schema-<from>-<timestamp>.db` names; an existing target is refused instead of
overwritten. POSIX backup files are owner read/write (0600) and newly created
backup directories are owner-only (0700). An existing POSIX backup directory
with group/other permissions is refused without changing its mode or contents;
an existing private directory is reused. Windows does not enforce POSIX mode
bits and uses the platform's available permission behavior.

A backup failure starts no migration and leaves the source untouched. Any
incomplete backup created by the attempt is removed; if removal fails, the
main error is preserved and a fixed `backup_cleanup_failed` warning is
reported. An exception raised by `open_store_for_offline_upgrade` during
migration rolls back the schema transaction, keeping the original schema
version and facts while retaining the completed pre-upgrade backup for recovery
and retry. Once that call returns, the migration transaction has ended; a later
schema/revision verification failure does not claim rollback and instead
reports that post-upgrade verification failed, includes the validated backup
basename, and keeps the backup. A Store close failure is classified separately
with the same backup location. If close also fails while a verification
exception is already active, the verification failure remains primary and a
fixed `store_close_failed` warning is added. A backup restored to an
independent path can be upgraded explicitly and verified with the current
runtime through replay, read-only audit, integrity checks, materialization
rebuild and reconstruction verification.

CLI success exits 0 and keeps the existing JSON (`{"ok": true, "data": ...}`)
and text output contract. Failures exit 1. JSON errors keep the
`upgrade_failed` code and add fixed whitelist `reason`, `message`, `hints`,
an optional validated generated backup basename, and fixed `warnings` entries.
The Click `--help` synopsis and option help explicitly state the stop-writers
and offline/quiescent precondition. Text output reports the same fixed
categories and hints. Raw exception text,
`strerror`, absolute paths, SQL, credentials and sealed values never appear in
command output; no traceback is printed, and `KeyboardInterrupt`/`SystemExit`
are not swallowed. Numeric `OSError` errno values map to fixed whitelist
reasons for missing paths, permissions, existing backups, invalid paths, disk
space, read-only filesystems, I/O failures and link loops; unknown or
non-integer errno values and unexpected exceptions fall back to
`upgrade_failed`. The direct Python API keeps its exception types and messages
while attaching controlled safe metadata for CLI classification.

Ordinary `SQLiteStore` opening does not migrate an existing Store below schema
24. It rejects the old version before writable open/WAL changes and directs the
caller to the explicit offline upgrade entry. Fresh databases initialize
directly at schema 24; native and explicitly upgraded schema 24 Stores open
normally. An existing database with user schema objects but no valid
`schema_version` fails closed. Fresh initialization rechecks the schema under
`BEGIN IMMEDIATE` before creating schema, so concurrent first opens do not act
on stale pre-lock observations. Historical migration steps remain available to
that new-database initializer and the explicitly selected offline upgrade path;
ordinary opening cannot use them to migrate an existing old Store.

Platform qualification for this change is scoped to the Python/SQLite
file-Store path: Windows local Store creation, reopen, audit, explicit offline
upgrade and reconstruction without Redis; Linux container deployment and
Redis-backed operation are validated separately from the Ubuntu CI runner.
This scope does not qualify the POSIX-only Fleet service or real-time task-log
process-group capture on Windows; those optional process-control surfaces retain
their narrower platform requirements. A Windows CI runner alone does not prove
behavior under every ordinary-user policy, including symlink privilege
configuration. CI configuration and local runs are not remote runner evidence;
the actual matrix results are recorded separately.
