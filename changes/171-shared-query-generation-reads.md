# Reuse watched Redis generation metadata

Entity and graph lists use the generation counts from the metadata already
read under WATCH. A hot list read keeps the initial generation selection
and the watched check, eliminating the third metadata read. Exact reads,
secondary Asset indexes and full lists share payload decoding. Rebuild and
incremental publication share the object and membership operations.

JSON views and entity queries share active-generation checks and the final
source revision and fingerprint check. Their retry, publication and corruption
handling remain separate. Assertion filters still check the full assertion
index and its payloads, including entries outside the requested filter.
The secondary sets alone cannot show that all entries are present.

See the [projection regressions](../tests/test_redis_query_projection.py)
and [relay policy](../docs/adr/ADR-050-optional-relay-recovery.md).
