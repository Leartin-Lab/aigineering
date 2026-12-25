from collections.abc import Mapping

import pytest

from aigineering.app import AppResult, Outcome


def test_app_result_preserves_five_outcome_semantics_and_scopes_revision():
    committed = AppResult(Outcome.COMMITTED, data={"asset_ids": ["a"]}, revision=7)
    assert committed.ok
    assert committed.as_dict()["revision"] == 7
    assert "revision" not in committed.as_dict(include_revision=False)

    supplied_ids = {"candidate_id": "c", "receipt_id": "r"}
    pending = AppResult(Outcome.PENDING_RELAY, identifiers=supplied_ids)
    supplied_ids["candidate_id"] = "changed"
    assert not pending.ok
    assert pending.as_dict()["relay_pending"] is True
    assert pending.as_dict()["identifiers"]["candidate_id"] == "c"
    assert pending.revision is None
    assert pending.identifiers["receipt_id"] == "r"
    assert isinstance(pending.identifiers, Mapping)
    with pytest.raises(TypeError):
        pending.identifiers["candidate_id"] = "changed"
    rendered_ids = pending.as_dict()["identifiers"]
    rendered_ids["candidate_id"] = "changed"
    assert pending.identifiers["candidate_id"] == "c"

    for outcome in (
        Outcome.BUSINESS_FAILURE,
        Outcome.AUTH_REJECTED,
        Outcome.UNKNOWN_ERROR,
    ):
        failure = AppResult(
            outcome,
            error_code="rejected",
            identifiers={"rejection_id": "r1"},
        )
        rendered = failure.as_dict()
        assert not failure.ok
        assert rendered["outcome"] == outcome.value
        assert rendered["error_code"] == "rejected"
        assert rendered["identifiers"] == {"rejection_id": "r1"}


def test_unknown_result_requires_error_code_and_pending_flag_is_not_reusable():
    with pytest.raises(ValueError, match="requires an error_code"):
        AppResult(Outcome.UNKNOWN_ERROR)
    with pytest.raises(ValueError, match="only valid"):
        AppResult(Outcome.COMMITTED, relay_pending=True)
