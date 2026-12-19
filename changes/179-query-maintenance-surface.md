# 179. Use Redis maintenance commands and typed projection reads

Implemented on dev. Replace `aig cache status`, `aig cache sync` and
`aig cache rebuild` with `aig redis status`, `aig redis sync` and
`aig redis rebuild`. Options, exit status and JSON responses are unchanged.

The query adapters no longer expose `memoize_json`. Use their Contract,
Asset and graph readers for indexed lookups. Derive task status through
the task view owner from a consistent Store snapshot. Existing Redis
generations remain readable. Full replacement cleans up obsolete view keys.
SQLite remains authoritative for all facts and claims.

`aig recover` lists historical recovery requests in a read-only transaction.
A missing Store yields the existing empty result without creating a workspace.
An incompatible schema returns an error without upgrading the database.
Explicit cancellation and recreation still use signed Candidates. A fresh
combined action commits both effects atomically for each source.
