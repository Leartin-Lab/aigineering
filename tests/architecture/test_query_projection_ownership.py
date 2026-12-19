"""Redis query generations use the shared SQLite snapshot owner."""

from __future__ import annotations

import ast
from pathlib import Path


def test_core_query_projection_uses_read_owners_not_storage_or_redis_adapters():
    module = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "aigineering"
        / "core"
        / "query_projection.py"
    )
    source = module.read_text()
    tree = ast.parse(source)
    forbidden_modules = {
        "aigineering.core.sqlite_store",
        "aigineering.adapters.redis_query",
    }
    assert not any(
        (isinstance(node, ast.ImportFrom) and node.module in forbidden_modules)
        or (
            isinstance(node, ast.Import)
            and any(alias.name in forbidden_modules for alias in node.names)
        )
        for node in tree.body
    )
    forbidden_calls = {"execute", "executemany", "executescript", "backup"}
    assert not any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in forbidden_calls
        for node in ast.walk(tree)
    )


def test_cross_request_prefix_reuse_stays_inside_read_only_sqlite_snapshots():
    import inspect
    from aigineering.adapters.redis_query import RedisQueryProjection
    from aigineering.core.sqlite_store import SQLiteStore

    select = inspect.getsource(RedisQueryProjection._prefix_fingerprint)
    assert "type(self._store) is SQLiteStore" in select
    assert select.index("pinned_read_snapshot(") < select.index(
        "return self._prefix_tip_digest"
    )
    window = inspect.getsource(RedisQueryProjection._prefix_window)
    assert window.index("runtime_window_digest(") < window.index("_PREFIX_WINDOWS.get(")
    source = inspect.getsource(SQLiteStore.runtime_window_digest)
    assert source.index("pinned_read_snapshot(") < source.index("SELECT revision")
    assert "redis" not in source.lower()
