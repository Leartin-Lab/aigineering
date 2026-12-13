# Scope Asset queries to the requested identities

SQLite queries for an Asset name, definition or existing ID read matching
materializations and graph endpoints under one connection lock and read
snapshot. The join uses IDs from the graph payloads so stale
lookup columns cannot substitute another row's content. Expression indexes on
the definition name, endpoint IDs and assertion references support that join.
Compatible indexes are installed on writable open.
Read-only opens without those indexes retain the full view to avoid
joining unindexed tables.

The [graph projection](004-signed-definition-content-graph.md) retains
precedence by Asset ID before filtering. Multiple signed assertions over the
same endpoints stay distinct. Ordinary proposals and signed assertions share
an ID prefix, so the scoped path checks the ordinary rows against indexed
commit facts in one batch. An uncertain match or missing ID can require the
full view, including historical assertions without a materialized Asset.
Adapters without scoped inputs continue to use that full view.

The full [query snapshot](../src/aigineering/core/query_projection.py)
reads each graph family once for both the Asset view and the serialized graph.
The snapshot schema, digest format, authority and task eligibility stay the
same. A query never repairs a projection.

[Regression cases](../tests/test_asset_graph_protocol.py) include concurrent
publication, conflicting materializations, migration and multi-assertion reads.
