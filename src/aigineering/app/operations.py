"""Signed Candidate operations exposed by the application boundary."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from typing import Any
from typing import Protocol as TypingProtocol

from aigineering.adapters.redis_query import QueryProjectionUnavailable
from aigineering.app.results import AppResult, Outcome
from aigineering.core.commitment import CandidateCommitRejected, CandidateCommitter
from aigineering.protocol.candidate import (
    ActorKey,
    CandidateEffect,
    CandidateProposal,
    GenesisManifest,
)
from aigineering.protocol.effect_builders import contract_cancellation_effect
from aigineering.protocol.runtime_record import RuntimeRecord
from aigineering.protocol.signing import Signer
from aigineering.protocol.types import Asset, Contract


class CancellationDecision(TypingProtocol):
    """Public shape of a committed Candidate decision used by app operations."""

    accepted: bool
    candidate_id: str
    replayed: bool
    runtime_records: Sequence[RuntimeRecord]
    assets: Sequence[Asset]
    contracts: Sequence[Contract]


class CancellationPublisher(TypingProtocol):
    """App-owned publisher contract; implementations must use Candidate admission."""

    actor_key: ActorKey
    signer: Signer

    def publish(
        self,
        effects: tuple[CandidateEffect, ...],
        *,
        idempotency_key: str,
        causal_parents: tuple[str, ...] = (),
    ) -> CancellationDecision: ...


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

    return _decision_result(decision, collaboration=collaboration)


def cancel_task(
    publisher: CancellationPublisher,
    contract_id: str,
    reason: str,
    *,
    idempotency_key: str | None = None,
    collaboration: Any = None,
) -> AppResult:
    """Publish one authorized cancellation through the ordinary Candidate path."""
    if not isinstance(contract_id, str) or not contract_id.strip():
        raise ValueError("contract_id must be a non-empty string")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("reason must not be empty or whitespace")
    normalized_reason = reason.strip()
    try:
        normalized_reason.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise ValueError("reason must be valid UTF-8") from exc
    if idempotency_key is None:
        key = (
            f"task-cancel:{contract_id}:"
            f"{hashlib.sha256(normalized_reason.encode()).hexdigest()}"
        )
    elif not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise ValueError("idempotency key must not be blank")
    else:
        key = idempotency_key

    if (
        publisher.actor_key.kind != publisher.signer.kind
        or publisher.actor_key.public_key != publisher.signer.signer_id
    ):
        return AppResult(
            Outcome.AUTH_REJECTED,
            error_code="signer_key_mismatch",
            reason="Publisher signer is not authorized by its actor key",
        )
    try:
        decision = publisher.publish(
            (contract_cancellation_effect(contract_id, normalized_reason),),
            idempotency_key=key,
            causal_parents=(contract_id,),
        )
    except CandidateCommitRejected as exc:
        decision = exc.decision
    except ValueError:
        return AppResult(
            Outcome.BUSINESS_FAILURE,
            error_code="candidate_rejected",
            reason="Cancellation was rejected",
        )
    except Exception:
        return AppResult(
            Outcome.UNKNOWN_ERROR,
            error_code="result_unknown",
            message="Cancellation publication result is unknown",
        )
    return _decision_result(
        decision,
        collaboration=collaboration,
        classify_capability_rejection_as_auth=True,
    )


def _decision_result(
    decision,
    *,
    collaboration=None,
    classify_capability_rejection_as_auth=False,
) -> AppResult:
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
        rejection_reason = (
            str(rejection.payload.get("reason", "")) if rejection is not None else ""
        )
        unauthorized = rejection_reason.startswith("actor lacks required capability")
        return AppResult(
            (
                Outcome.AUTH_REJECTED
                if (unauthorized and classify_capability_rejection_as_auth)
                or not authenticated
                else Outcome.BUSINESS_FAILURE
            ),
            error_code=(
                "forbidden"
                if unauthorized and classify_capability_rejection_as_auth
                else (
                    "candidate_rejected" if authenticated else "authentication_rejected"
                )
            ),
            reason="Actor is not authorized" if unauthorized else "Candidate rejected",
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
