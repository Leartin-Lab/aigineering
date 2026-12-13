# Resolve signed graph endpoints once per batch

The [primitive batch](137-closed-primitive-task-runtime.md) resolves new
assertions against historical publications and all endpoints in the same
Candidate. It keeps only referenced endpoint values and skips that lookup for
batches without assertions. Assertion order, including which missing endpoint
is reported first, and the order of committed members are unchanged.

SQLite independently checks each signed assertion against explicit definition
and content publications with two non-unique expression indexes. Migrated
content can share an ID with a later explicit publication. Its first projection
row alone cannot establish whether that publication exists.

This leaves the [graph identities](004-signed-definition-content-graph.md),
signature checks, namespace authority and replay unchanged. The change removes
two typed history reads per assertion in the SQLite writer. Loading the initial
projection context can still read full history.

See the [graph protocol regressions](../tests/test_asset_graph_protocol.py).
