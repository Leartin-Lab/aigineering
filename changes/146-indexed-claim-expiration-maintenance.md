# Indexed claim expiration maintenance

Expiration maintenance now enumerates indexed active claim heads, resolves each
immutable grant by claim ID, and replays only typed `claim.expired` facts. A
targeted declaration lookup preserves the list of newly published recoveries
without scanning unrelated runtime history. Expiration still uses the observed
deadline and writer-side claim ID, epoch, status, and exact-deadline fence; a
failed compare-and-swap leaves the claim untouched.

Focused growth coverage adds 500 unrelated runtime facts and asserts that
maintenance performs no full history scan or Contract enumeration. It also
checks that SQLite selects the active-claim and exact-grant indexes. This is a
deterministic fixture check, not a live-provider or production workload result.
In a separate in-memory SQLite comparison with 10,000 unrelated Contracts,
10,000 unrelated history rows, and 20 active claims, seven read-path samples
had a 137.812 ms baseline median and a 0.057 ms candidate median. The baseline
reproduced the old all-history, all-Contract, per-Contract claim lookup; the
candidate used indexed active claims, exact grant lookups, and typed expiration
replay. This synthetic timing excludes expiration commits, recovery publication,
Redis relay, concurrency, and Worker execution.
