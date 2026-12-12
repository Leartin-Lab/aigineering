"""Single-machine discovery and wakeups over the committed SQLite revision."""

from __future__ import annotations

import math
import time
from collections.abc import Mapping

from aigineering.core.session import RuntimeRecordReferenceContext
from aigineering.redis_collaboration import _record_contract_ids, _record_worker_ids


class _PageIndex(dict):
    # The reference resolvers use get(). Route it through __getitem__ so
    # __missing__ loads off-page facts on every supported Python version.
    get = Mapping.get


class _PageRecords(_PageIndex):
    """Resolve typed causal links outside the page by exact immutable ID."""

    def __init__(self, store, rows):
        super().__init__((record.id, record) for _, record in rows)
        self.store = store

    def __missing__(self, key):
        self[key] = self.store.get_runtime_record(key)
        return self[key]


class _PageHeads(_PageIndex):
    """Commitment traces can name a Candidate whose head is on another page."""

    def __init__(self, records):
        super().__init__()
        self.records = records

    def __missing__(self, key):
        publication = self.records.store.read_candidate_publication(key)
        self.records.update((row.id, row) for row in publication)
        self[key] = tuple(
            (position, row)
            for position, row in enumerate(publication)
            if row.record_type == "candidate.committed"
            and row.payload.get("candidate_id") == key
        )
        return self[key]


class LocalCollaborationService:
    """A bounded read feed. SQLite owns every claim and every state change."""

    def __init__(self, store):
        self._store = store

    def sync(self):
        """Local facts are immediately visible without relay work."""
        return None

    def events(self, after_revision: int = 0, count: int = 100):
        if type(after_revision) is not int or after_revision < 0:
            raise ValueError("after_revision must be a non-negative integer")
        if type(count) is not int or count < 1:
            raise ValueError("count must be a positive integer")
        with self._store.read_transaction():
            rows = self._store.scan_runtime_records(
                after_revision=after_revision, limit=count
            )
            records = _PageRecords(self._store, rows)
            context = RuntimeRecordReferenceContext(records, _PageHeads(records), False)
            return [
                {
                    "stream_id": f"{revision}-0",
                    "revision": revision,
                    "record_id": record.id,
                    "record_type": record.record_type,
                    "contract_ids": _record_contract_ids(record, context),
                    "worker_ids": _record_worker_ids(record, context),
                }
                for revision, record in rows
            ]

    def wait(self, after_revision: int, timeout: float):
        if type(after_revision) is not int or after_revision < 0:
            raise ValueError("after_revision must be a non-negative integer")
        if (
            type(timeout) not in (int, float)
            or not math.isfinite(timeout)
            or timeout < 0
        ):
            raise ValueError("timeout must be a finite non-negative number")
        deadline = time.monotonic() + timeout
        delay = 0.01
        while self._store.get_runtime_revision() <= after_revision:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return []
            time.sleep(min(delay, remaining))
            delay = min(0.25, delay * 2)
        return self.events(after_revision)
