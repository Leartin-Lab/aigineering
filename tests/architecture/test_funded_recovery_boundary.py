"""The funded-recovery marker stays inside mandatory Candidate admission."""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def test_funded_recovery_purpose_is_committer_owned_and_origin_is_fenced():
    commitment = (ROOT / "src/aigineering/core/commitment.py").read_text()
    projection = (ROOT / "src/aigineering/core/effect_projection.py").read_text()
    feature = (ROOT / "src/aigineering/core/funded_recovery.py").read_text()
    assert 'purpose == "operator-funded-recovery"' in commitment
    assert "validate_funded_recovery_candidate(self._store, candidate)" in commitment
    assert "actor lacks required capability 'contract.publish'" in commitment
    assert "FUNDED_RECOVERY_ORIGIN" in projection
    assert "FUNDED_RECOVERY_PURPOSE" in projection
    assert "read_funded_recovery_receipts" in feature
    assert "validate_published_member" in feature
