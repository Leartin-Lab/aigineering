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
reported. A migration failure rolls back the schema transaction, keeping the
original schema version and facts while retaining the completed pre-upgrade
backup for recovery and retry. After migration the schema version is checked,
and a backup restored to an independent path can be upgraded explicitly and
verified with the current runtime through replay, read-only audit, integrity
checks, materialization rebuild and reconstruction verification.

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

This change covers the explicit offline upgrade path only. Normal runtime
Store opening and schema migration policy are unchanged by this change; the
offline entry remains `open_store_for_offline_upgrade`.
