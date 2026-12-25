"""Signed Candidate operations exposed by the application boundary."""

from __future__ import annotations

from typing import Any

from aigineering.adapters.redis_query import QueryProjectionUnavailable
from aigineering.app.results import AppResult, Outcome
from aigineering.core.commitment import CandidateCommitRejected, CandidateCommitter
from aigineering.protocol.candidate import CandidateProposal, GenesisManifest


def publish_candidate(
    store: Any,
    candidate: CandidateProposal,
    *,
    genesis: GenesisManifest | None = None,
    collaboration: Any = None,
) -> AppResult:
    """Admit one signed Candidate and optionally relay its committed facts.

    SQLite remains the authority: the relay is invoked only after the
    ``CandidateCommitter`` returns, and a relay failure reports pending rather
    than inviting callers to sign and submit a replacement Candidate.
    """
    try:
        decision = CandidateCommitter(store, store).commit(candidate, genesis)
    except CandidateCommitRejected as exc:
        decision = exc.decision
    except Exception:
        return AppResult(
            Outcome.UNKNOWN_ERROR,
            error_code="result_unknown",
            message="Candidate publication result is unknown",
            identifiers={"candidate_id": candidate.id},
        )

    identifiers = _decision_identifiers(decision)
    if not decision.accepted:
        rejection = next(
            (
                record
                for record in decision.runtime_records
                if record.record_type
                in {
                    "candidate.rejected",
                    "candidate.authentication_rejected",
                }
            ),
            None,
        )
        if rejection is not None:
            identifiers["rejection_id"] = rejection.id
        authenticated = rejection is not None and (
            rejection.record_type == "candidate.rejected"
        )
        return AppResult(
            Outcome.BUSINESS_FAILURE if authenticated else Outcome.AUTH_REJECTED,
            error_code=(
                "candidate_rejected" if authenticated else "authentication_rejected"
            ),
            reason="Candidate rejected",
            identifiers=identifiers,
        )

    if collaboration is not None:
        try:
            synchronized = collaboration.sync()
        except QueryProjectionUnavailable:
            return AppResult(
                Outcome.PENDING_RELAY,
                error_code="redis_sync_pending",
                reason="relay_unavailable",
                identifiers=identifiers,
            )
        if synchronized is False:
            return AppResult(
                Outcome.PENDING_RELAY,
                error_code="redis_sync_pending",
                reason="relay_not_current",
                identifiers=identifiers,
            )

    return AppResult(
        Outcome.COMMITTED,
        data={"replayed": decision.replayed},
        identifiers=identifiers,
    )


def _decision_identifiers(decision) -> dict[str, Any]:
    identifiers: dict[str, Any] = {"candidate_id": decision.candidate_id}
    for record in decision.runtime_records:
        if (
            record.record_type == "candidate.received"
            and record.payload.get("candidate_id") == decision.candidate_id
        ):
            identifiers["receipt_id"] = record.id
        elif (
            record.record_type == "candidate.committed"
            and record.payload.get("candidate_id") == decision.candidate_id
        ):
            identifiers["head_id"] = record.id
        elif record.record_type == "claim.submitted":
            identifiers["claim_id"] = record.payload["claim_id"]
        elif record.record_type == "lifecycle.terminal":
            identifiers.setdefault("contract_ids", []).append(
                record.payload["contract_id"]
            )
    if decision.assets:
        identifiers["asset_ids"] = [asset.id for asset in decision.assets]
    if decision.contracts:
        identifiers["contract_ids"] = list(
            dict.fromkeys(
                identifiers.get("contract_ids", ())
                + [contract.id for contract in decision.contracts]
            )
        )
    return identifiers
