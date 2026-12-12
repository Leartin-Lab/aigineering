"""Signed Worker output is accepted or rejected as one complete batch."""

from dataclasses import FrozenInstanceError

import pytest
from fixtures.signed_output import signed_output

from aigineering.core.commitment import CandidateCommitter


@pytest.mark.parametrize(
    "raw",
    [
        '/exec {"outputs":{"a":"one","b":"two"}}',
        "a: one\nb: two",
    ],
)
def test_all_declared_outputs_share_a_signed_decision(temp_sqlite_store, raw):
    store = temp_sqlite_store
    proposal = signed_output(store, raw, outputs=("a", "b"))
    before = store.get_runtime_revision()
    assert not store.get_all_assets()
    decision = CandidateCommitter(store, store).commit(proposal)
    assert decision.accepted
    assert {a.name: a.content for a in decision.assets} == {"a": "one", "b": "two"}
    assert store.get_runtime_revision() > before
    assert all(store.get_asset(a.id) == a for a in decision.assets)
    assert (
        sum(r.record_type == "candidate.committed" for r in decision.runtime_records)
        == 1
    )
    with pytest.raises(FrozenInstanceError):
        decision.accepted = False


@pytest.mark.parametrize(
    "raw",
    [
        '/exec {"outputs":{"a":"one"}}',
        '/exec {"outputs":{"x":"undeclared"}}',
        '/exec {"outputs":{"a":"one","b":"two","x":"undeclared"}}',
        "a: valid\nb: valid\nx: undeclared",
    ],
)
def test_mismatched_output_set_rejects_entire_batch(temp_sqlite_store, raw):
    store = temp_sqlite_store
    proposal = signed_output(store, raw, outputs=("a", "b"))
    decision = CandidateCommitter(store, store).commit(proposal)
    assert not decision.accepted and not decision.assets
    assert not store.get_all_assets()
    (rejection,) = (
        r for r in decision.runtime_records if r.record_type == "candidate.rejected"
    )
    assert "exactly all declared outputs" in rejection.payload["reason"]
    assert store.get_runtime_record(rejection.id) == rejection
    assert not store.scan_runtime_records(record_type="asset.content.published")


@pytest.mark.parametrize(
    "raw, parsed, reason",
    [
        ("", None, "raw_output is required"),
        ("no colon here", None, "requires non-empty outputs"),
        ("/unsupported {}", None, "unsupported worker action"),
        (
            "/exec {}",
            {"type": "exec", "outputs": {"report": 123}},
            "must map strings to strings",
        ),
    ],
)
def test_malformed_worker_reply_never_becomes_output(
    temp_sqlite_store, raw, parsed, reason
):
    with pytest.raises(ValueError, match=reason):
        signed_output(temp_sqlite_store, raw, parsed=parsed)
    assert not temp_sqlite_store.get_all_assets()


def test_plan_action_only_proposes_tasks(temp_sqlite_store):
    proposal = signed_output(temp_sqlite_store, '/plan {"reason":"decompose"}')
    assert {effect.effect_type for effect in proposal.effects} == {"contract.declare"}
    assert not temp_sqlite_store.get_all_assets()
