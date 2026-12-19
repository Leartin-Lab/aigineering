# 182. Reuse verified query prefix windows across readers

A pinned, read-only SQLite transaction can reuse the query fingerprint of a
previously decoded runtime record window. Each lookup reads the ordered raw
rows again. The key binds their typed digest, the revision bounds and the
incoming domain-specific prefix. A match yields the last actual revision
and its canonical fingerprint. An interior gap is allowed. A missing final
revision still fails verification.

The process holds at most 256 such entries, containing only bounds and
digests. A different transaction invalidates the reader's local shortcuts.
Writable and unpinned connections use the original per-adapter algorithm.
The first read of a window pays for both raw verification and decoding.
The relay still proves its event stream separately. No Redis data enters
the SQLite source proof.
