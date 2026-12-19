# 181. Apply graph deltas to Redis query generations

Implemented on dev. Content, definition, assertion and legacy migration facts
advance the watched query generation in place. A new endpoint also revisits
earlier assertions that reference it. Only a complete version-one triple
projects a graph Asset. Graph values take precedence over direct Assets with
the same ID. Conflicting cached values require a new snapshot so old name and
definition memberships cannot survive a replacement. An advancing source
during endpoint reads forces a retry.

Filtered assertion reads on generations of up to 128 assertions use the
definition or content set, intersecting both when supplied. A Redis script
checks membership, counts and payload checksums across the generation before
returning selected rows. Larger or unfiltered reads check all rows and sets
on the client in batches. This bounds script row count. Validation remains
linear and the wider checks can increase latency and transferred bytes.

Checksums detect cache damage. SQLite owns the facts and the exact source
prefix remains required. A delta requires all five predecessor
counts, including explicit zeros. Missing counts, missing proofs in an older
generation or a failed integrity check trigger a verified rebuild.
Strict mode reports persistent failure. Existing Store schemas and signed records are unchanged.
