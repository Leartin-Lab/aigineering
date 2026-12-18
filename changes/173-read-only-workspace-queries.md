# Read-only workspace queries

Status: implemented on dev.

CLI graph, Asset, descriptor, method and artifact inspections and replacement
and hash checks use an existing, read-only SQLite Store. HTTP GETs over the
same workspace, including Contract and trace reads, also avoid opening a
writer. Queries pin one read transaction across related lookups. HTTP handlers
open and release it on the same thread. The configured collaboration backend
and its strict Redis preflight remain in effect.

The query path rejects incompatible schemas with `incompatible_store_schema`
(HTTP 409) and leaves the database untouched. Missing Stores yield
`workspace_uninitialized` for graph and Asset queries (HTTP 404). A session
trace can still be read without creating a database. Back up the Store and
stop older Workers before a deliberate upgrade.

See [reader boundaries](../docs/boundary-invariants.md) and
[query tests](../tests/test_query_store.py).
