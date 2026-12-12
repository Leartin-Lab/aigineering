"""Keep retired unsigned decisions and detached execution ledgers out of the runtime."""

from pathlib import Path

from aigineering.core import authority
from aigineering.protocol import types


def test_legacy_projection_and_side_ledgers_stay_removed():
    core = Path(authority.__file__).parent
    for module in ("projection.py", "trace_manager.py", "idempotency_store.py"):
        assert not (core / module).exists()
    assert not hasattr(authority, "check_authority")
    for name in (
        "ProjectionResult",
        "ProjectionStatus",
        "RejectedCandidate",
        "RejectionCategory",
    ):
        assert not hasattr(types, name)
