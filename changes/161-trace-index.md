# Share the append-only trace index

Status: Completed on dev.

Memory and JSONL trace adapters now index the first entry for each event ID
and the latest entry per Contract. Appending a new entry no longer scans all
earlier events. Replaying the same effective payload preserves the first
timestamp, sequence and parent chain. A conflicting payload still fails.
Opening a JSONL export rebuilds these indexes without appending to the file.

Python callers should use `append` or `new_entry` to add events.
`MemoryTraceStore.entries` now returns a list snapshot. Mutating that list
has no effect on the Store. SQLite remains the authority for committed facts.
A JSONL export cannot establish completion or recovery.
