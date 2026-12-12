# Use one transactional Store implementation

Status: Completed on dev.

The dictionary-backed `aigineering.core.store.MemoryStore` has been removed.
It duplicated fact insertion, rollback and projection indexes without the
operational claim fences used by Workers. Tests now exercise SQLite in memory
and on disk. File-backed tests also cover reopening and reconstruction.

## Python migration

Use a fresh connection for an isolated, disposable domain.

```python
from aigineering.core.sqlite_store import SQLiteStore

with SQLiteStore(":memory:") as store:
    assert store.get_all_contracts() == []
```

An in-memory SQLite connection has the operational Store interface. Code
testing a missing capability should supply a narrow adapter. Worker operations
still require registration, valid signatures and the usual claim checks.
Use a file path for independent connections or persistence beyond close.

The unused SQLite helpers `upsert_runtime_lifecycle`, `get_runtime_lifecycle`
and `get_orphaned_runtimes` have also been removed. The runtime did not
maintain these heartbeats. Existing tables and rows are untouched. A process
heartbeat cannot establish claim ownership or task completion.
