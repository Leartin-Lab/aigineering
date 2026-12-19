"""Exact query prefixes across pinned, independent SQLite readers."""

from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from aigineering.adapters.redis_query import (
    QueryProjectionUnavailable,
    RedisQueryProjection,
)
from aigineering.core.sqlite_store import SQLiteStore


def _seed(path):
    with SQLiteStore(path) as writer, writer._conn:
        writer._conn.executemany(
            """INSERT INTO runtime_records
               (revision,record_id,record_type,schema_version,payload_json,recorded_at)
               VALUES(?,?,'fixture',1,'{"v":1}','display')""",
            ((n, str(n)) for n in range(1, 521) if n != 256),
        )


def _fingerprint(store, domain, revision=520):
    return RedisQueryProjection(store, None, domain_id=domain)._prefix_fingerprint(
        revision
    )


def test_only_pinned_readers_share_exact_windows(tmp_path, monkeypatch):
    path = tmp_path / "data"
    _seed(path)
    domain = uuid4().hex
    with SQLiteStore(path) as writer:
        reference = _fingerprint(writer, domain)
        with SQLiteStore(path, read_only=True) as reader, reader.read_transaction():
            assert _fingerprint(reader, domain) == reference
        calls = []
        scan = SQLiteStore.scan_runtime_records

        def counted(self, **options):
            calls.append((options["after_revision"], options["through_revision"]))
            return scan(self, **options)

        monkeypatch.setattr(SQLiteStore, "scan_runtime_records", counted)
        with SQLiteStore(path, read_only=True) as reader:
            with reader.read_transaction():
                assert _fingerprint(reader, domain) == reference
                assert not calls
                assert _fingerprint(reader, domain, 512) != reference
                assert not calls
                with pytest.raises(QueryProjectionUnavailable, match="terminal"):
                    _fingerprint(reader, domain, 256)
                assert _fingerprint(reader, domain + "x") != reference
                assert calls == [(0, 256), (255, 512), (512, 520)]
            calls.clear()
            assert _fingerprint(reader, domain) == reference
            assert len(calls) == 3
        calls.clear()
        with writer.read_transaction():
            assert _fingerprint(writer, domain) == reference
        assert len(calls) == 3


def test_reader_reused_across_concurrent_changes_rechecks_prefix(tmp_path):
    path = tmp_path / "data"
    _seed(path)
    domain = uuid4().hex
    with SQLiteStore(path) as writer, SQLiteStore(path, read_only=True) as reader:
        projection = RedisQueryProjection(reader, None, domain_id=domain)
        with reader.read_transaction():
            before = projection._prefix_fingerprint(520)
            with writer._conn:
                writer._conn.execute(
                    """UPDATE runtime_records SET payload_json='{"v":2}' WHERE revision=7"""
                )
            assert _fingerprint(reader, domain) == before
        reference = _fingerprint(writer, domain)
        assert reference != before
        with reader.read_transaction():
            assert projection._prefix_fingerprint(520) == reference
        with writer._conn:
            writer._conn.execute("UPDATE runtime_records SET recorded_at='other'")
            writer._conn.execute("DELETE FROM runtime_records WHERE revision>512")
        with reader.read_transaction():
            with pytest.raises(QueryProjectionUnavailable, match="source changed"):
                projection._prefix_fingerprint(520)
            assert projection._prefix_fingerprint(512) == _fingerprint(
                writer, domain, 512
            )


def test_separate_readers_prove_their_own_domain_and_source(tmp_path):
    paths = [tmp_path / name for name in ("left", "right")]
    domain = uuid4().hex
    for path in paths:
        _seed(path)
    with SQLiteStore(paths[1]) as other, other._conn:
        other._conn.execute("DELETE FROM runtime_records WHERE revision=12")

    def fingerprint(i):
        with (
            SQLiteStore(paths[i % 2], read_only=True) as store,
            store.read_transaction(),
        ):
            return _fingerprint(store, domain)

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(fingerprint, range(32)))
    assert len(set(results[::2])) == len(set(results[1::2])) == 1
    assert results[0] != results[1]


def test_window_evidence_cannot_escape_or_cross_a_read_transaction(tmp_path):
    path = tmp_path / "data"
    _seed(path)
    with SQLiteStore(path, read_only=True) as reader:
        with reader.read_transaction():
            snapshot = reader.pinned_read_snapshot()
            assert reader.runtime_window_digest(snapshot, 0, 520)
        with reader.read_transaction():
            with pytest.raises(RuntimeError, match="pinned"):
                reader.runtime_window_digest(snapshot, 0, 520)
        with pytest.raises(RuntimeError, match="pinned"):
            reader.runtime_window_digest(None, 0, 520)
