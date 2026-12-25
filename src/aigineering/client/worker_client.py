"""Synchronous-first WorkerClient SDK with single-thread lease keeping."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from threading import Event, Lock
from typing import Any
from uuid import uuid4

from aigineering.agent.worker import compile_worker_envelope
from aigineering.app import AppResult, Outcome, WorkerPrincipal
from aigineering.client.lease import ClaimLeaseKeeper
from aigineering.client.transport import WorkerTransport
from aigineering.protocol.candidate import (
    ActorKey,
    CandidateProposal,
    candidate_proposal_to_dict,
    create_candidate_proposal,
)
from aigineering.protocol.effect_builders import (
    worker_claim_effect,
    worker_claim_renewal_effect,
)
from aigineering.protocol.envelope import CandidateEnvelope
from aigineering.protocol.package import WorkerPackage
from aigineering.protocol.signing import Signer
from aigineering.protocol.types import Asset, Contract
from aigineering.protocol.wire import asset_from_dict, contract_from_dict

_REJECTED_SIGNER_KINDS = frozenset({"deterministic", "asig_"})


class WorkerBusinessFailure(Exception):
    """Signal an intentional business `/fail` decision from a Worker handler."""

    def __init__(self, reason: str) -> None:
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("WorkerBusinessFailure reason must be a non-empty string")
        super().__init__(reason)
        self.reason = reason.strip()


class ClaimHandle:
    """Handle for one claim attempt, owning at most one background renewal thread."""

    def __init__(
        self,
        result: AppResult,
        *,
        domain_id: str | None = None,
        package: WorkerPackage | None = None,
        contract: Contract | None = None,
        disclosed_assets: tuple[Asset, ...] = (),
        method_context_assets: tuple[Asset, ...] = (),
        keeper: ClaimLeaseKeeper | None = None,
    ) -> None:
        self._lock = Lock()
        self.result = result
        self.domain_id = domain_id
        self.package = package
        self.contract = contract
        self.disclosed_assets = disclosed_assets
        self.method_context_assets = method_context_assets
        self._keeper = keeper
        self._lease_until = package.lease_until if package is not None else ""
        self.last_renewal_result: AppResult | None = None
        self.last_candidate: CandidateProposal | None = None
        self.last_candidate_bytes: bytes | None = None

    @property
    def claimed(self) -> bool:
        return self.package is not None

    @property
    def outcome(self) -> Outcome:
        return self.result.outcome

    @property
    def claim_id(self) -> str:
        return self.package.claim_id if self.package is not None else ""

    @property
    def claim_epoch(self) -> int:
        return self.package.claim_epoch if self.package is not None else 0

    @property
    def contract_id(self) -> str:
        return self.package.contract_id if self.package is not None else ""

    @property
    def package_id(self) -> str:
        return self.package.package_id if self.package is not None else ""

    @property
    def lease_until(self) -> str:
        with self._lock:
            return self._lease_until

    @property
    def lease_lost(self) -> bool:
        return self._keeper is not None and self._keeper.lost

    @property
    def lease_lost_event(self) -> Event:
        if self._keeper is None:
            return Event()
        return self._keeper.lost_event

    @property
    def lease_lost_result(self) -> AppResult | None:
        return self._keeper.lost_result if self._keeper is not None else None

    def _record_renewal(self, result: AppResult) -> None:
        with self._lock:
            self.last_renewal_result = result
            if isinstance(result.data, Mapping):
                lease_until = result.data.get("lease_until")
                if isinstance(lease_until, str) and lease_until:
                    self._lease_until = lease_until

    def _record_candidate(self, candidate: CandidateProposal) -> None:
        raw = json.dumps(
            candidate_proposal_to_dict(candidate),
            sort_keys=True,
            ensure_ascii=False,
        ).encode("utf-8")
        with self._lock:
            self.last_candidate = candidate
            self.last_candidate_bytes = raw

    def start_renewal(
        self, *, on_lease_lost: Callable[[AppResult], None] | None = None
    ) -> bool:
        """Start the single background renewal thread for this claim."""
        if self.package is None or self._keeper is None:
            return False
        return self._keeper.start(on_lease_lost=on_lease_lost)

    def stop_renewal(self, timeout: float | None = None) -> bool:
        """Stop the renewal thread before final submission or exit."""
        if self._keeper is None:
            return True
        return self._keeper.stop(timeout=timeout)

    def __enter__(self) -> ClaimHandle:
        self.start_renewal()
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.stop_renewal()


class WorkerClient:
    """Minimal synchronous Worker SDK with explicit signer and exact replay."""

    def __init__(
        self,
        transport: WorkerTransport,
        signer: Signer,
        worker_id: str,
        *,
        domain_id: str | None = None,
        actor_key: ActorKey | None = None,
        key_id: str | None = None,
        lease_seconds: int = 60,
        renewal_interval: float | None = None,
        stop_timeout: float | None = None,
        on_lease_lost: Callable[[AppResult], None] | None = None,
    ) -> None:
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id must be a non-empty string")
        if (
            signer is None
            or not isinstance(signer, Signer)
            or signer.kind in _REJECTED_SIGNER_KINDS
            or not signer.signer_id
        ):
            raise ValueError("an explicit non-deterministic Signer is required")
        if (
            isinstance(lease_seconds, bool)
            or not isinstance(lease_seconds, int)
            or lease_seconds < 1
        ):
            raise ValueError("lease_seconds must be a positive integer")
        resolved_domain = domain_id or getattr(transport, "domain_id", None)
        if resolved_domain is not None and (
            not isinstance(resolved_domain, str) or not resolved_domain.strip()
        ):
            raise ValueError("domain_id must be a non-empty string")
        resolved_actor_key = _resolve_actor_key(
            worker_id=worker_id.strip(),
            signer=signer,
            actor_key=actor_key,
            key_id=key_id,
        )
        self._transport = transport
        self._signer = signer
        self._worker_id = worker_id.strip()
        self._domain_id = resolved_domain.strip() if resolved_domain else None
        self._actor_key = resolved_actor_key
        self._lease_seconds = lease_seconds
        self._renewal_interval = renewal_interval
        self._stop_timeout = stop_timeout
        self._on_lease_lost = on_lease_lost
        self._lock = Lock()
        self._last_claim: ClaimHandle | None = None
        self._last_candidate: CandidateProposal | None = None
        self._last_candidate_bytes: bytes | None = None

    @property
    def worker_id(self) -> str:
        return self._worker_id

    @property
    def last_claim(self) -> ClaimHandle | None:
        with self._lock:
            return self._last_claim

    @property
    def last_candidate(self) -> CandidateProposal | None:
        with self._lock:
            return self._last_candidate

    @property
    def last_candidate_bytes(self) -> bytes | None:
        with self._lock:
            return self._last_candidate_bytes

    def claim(
        self,
        contract_id: str | None = None,
        *,
        request_id: str | None = None,
        lease_seconds: int | None = None,
    ) -> ClaimHandle:
        """Sign and submit one `worker.claim` command; never mints keys."""
        domain_id = self._require_domain_id()
        effective_lease = (
            self._lease_seconds if lease_seconds is None else lease_seconds
        )
        if (
            isinstance(effective_lease, bool)
            or not isinstance(effective_lease, int)
            or effective_lease < 1
        ):
            raise ValueError("lease_seconds must be a positive integer")
        claim_candidate = create_candidate_proposal(
            domain_id=domain_id,
            actor_id=self._actor_key.actor_id,
            key_id=self._actor_key.key_id,
            effects=(
                worker_claim_effect(
                    self._worker_id,
                    contract_id=contract_id,
                    lease_seconds=effective_lease,
                ),
            ),
            signer=self._signer,
            idempotency_key=request_id or f"claim:{self._worker_id}:{uuid4().hex}",
        )
        result = self._transport.claim_package(claim_candidate)
        if result.outcome not in (Outcome.COMMITTED, Outcome.PENDING_RELAY):
            return ClaimHandle(result, domain_id=domain_id)
        try:
            package, contract, disclosed, method_ctx = _decode_claimed_package(
                result.data
            )
        except Exception:
            invalid = AppResult(
                Outcome.UNKNOWN_ERROR,
                error_code="invalid_package",
                message="Claim response did not contain a valid WorkerPackage",
                identifiers=dict(result.identifiers),
            )
            return ClaimHandle(invalid, domain_id=domain_id)
        if not package.claim_id or package.claim_epoch < 1:
            invalid = AppResult(
                Outcome.UNKNOWN_ERROR,
                error_code="invalid_package",
                message="Claim response lacked valid claim identity or epoch",
                identifiers=dict(result.identifiers),
            )
            return ClaimHandle(invalid, domain_id=domain_id)

        handle_box: list[ClaimHandle] = []

        def renew_once() -> AppResult:
            renew_candidate = create_candidate_proposal(
                domain_id=domain_id,
                actor_id=self._actor_key.actor_id,
                key_id=self._actor_key.key_id,
                effects=(
                    worker_claim_renewal_effect(
                        self._worker_id,
                        package.claim_id,
                        package.claim_epoch,
                        lease_seconds=effective_lease,
                    ),
                ),
                signer=self._signer,
                idempotency_key=f"renew:{package.claim_id}:{uuid4().hex}",
            )
            return self._transport.renew_claim(package.claim_id, renew_candidate)

        keeper = ClaimLeaseKeeper(
            renew_fn=renew_once,
            lease_seconds=effective_lease,
            interval=self._renewal_interval,
            stop_timeout=self._stop_timeout,
            on_lease_lost=self._on_lease_lost,
            on_lease_renewed=lambda r: (
                handle_box[0]._record_renewal(r) if handle_box else None
            ),
        )
        handle = ClaimHandle(
            result,
            domain_id=domain_id,
            package=package,
            contract=contract,
            disclosed_assets=disclosed,
            method_context_assets=method_ctx,
            keeper=keeper,
        )
        handle_box.append(handle)
        with self._lock:
            self._last_claim = handle
        return handle

    def submit(
        self,
        candidate: CandidateProposal,
        *,
        claim: ClaimHandle | None = None,
    ) -> AppResult:
        """Submit an already-signed CandidateProposal with lease-stop fences."""
        if not isinstance(candidate, CandidateProposal):
            raise ValueError("submit requires a signed CandidateProposal")
        return self._submit_with_fence(
            candidate, claim=claim, allow_after_lease_lost=False
        )

    def submit_outputs(
        self,
        claim: ClaimHandle,
        outputs: Mapping[str, str],
        *,
        idempotency_key: str | None = None,
        usage_metadata: Mapping[str, Any] | None = None,
    ) -> AppResult:
        """Compile and sign a claim-bound `/exec` CandidateProposal, then submit."""
        if not claim.claimed or claim.package is None or claim.contract is None:
            raise ValueError("submit_outputs requires a claimed ClaimHandle")
        if (
            not isinstance(outputs, Mapping)
            or not outputs
            or not all(
                isinstance(k, str) and k and isinstance(v, str)
                for k, v in outputs.items()
            )
        ):
            raise ValueError(
                "outputs must be a non-empty mapping of strings to strings"
            )
        envelope = CandidateEnvelope(
            contract_id=claim.contract_id,
            worker_id=self._worker_id,
            raw_output="/exec "
            + json.dumps(
                {"outputs": dict(outputs)}, sort_keys=True, ensure_ascii=False
            ),
            parsed_action={"type": "exec", "outputs": dict(outputs)},
            package_id=claim.package_id,
            claim_id=claim.claim_id,
            claim_epoch=claim.claim_epoch,
            idempotency_key=idempotency_key or f"run-{claim.package_id}",
            usage_metadata=usage_metadata,
        )
        proposal = compile_worker_envelope(
            envelope,
            domain_id=claim.domain_id or self._require_domain_id(),
            actor_key=self._actor_key,
            signer=self._signer,
            contract=claim.contract,
            disclosed_assets=claim.disclosed_assets + claim.method_context_assets,
            allowance=claim.package.budget_remaining,
        )
        return self._submit_with_fence(
            proposal, claim=claim, allow_after_lease_lost=False
        )

    def fail(
        self,
        claim: ClaimHandle,
        reason: str,
        *,
        idempotency_key: str | None = None,
        usage_metadata: Mapping[str, Any] | None = None,
    ) -> AppResult:
        """Compile and submit an explicit signed `/fail` business failure."""
        if not claim.claimed or claim.package is None or claim.contract is None:
            raise ValueError("fail requires a claimed ClaimHandle")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("fail reason must be a non-empty string")
        normalized_reason = reason.strip()
        envelope = CandidateEnvelope(
            contract_id=claim.contract_id,
            worker_id=self._worker_id,
            raw_output="/fail "
            + json.dumps(
                {"reason": normalized_reason}, sort_keys=True, ensure_ascii=False
            ),
            parsed_action={"type": "fail", "payload": {"reason": normalized_reason}},
            package_id=claim.package_id,
            claim_id=claim.claim_id,
            claim_epoch=claim.claim_epoch,
            idempotency_key=idempotency_key or f"fail:{claim.claim_id}",
            usage_metadata=usage_metadata,
        )
        proposal = compile_worker_envelope(
            envelope,
            domain_id=claim.domain_id or self._require_domain_id(),
            actor_key=self._actor_key,
            signer=self._signer,
            contract=claim.contract,
            disclosed_assets=claim.disclosed_assets + claim.method_context_assets,
            allowance=claim.package.budget_remaining,
        )
        return self._submit_with_fence(
            proposal, claim=claim, allow_after_lease_lost=False
        )

    def replay(
        self,
        signed_candidate: CandidateProposal,
        *,
        claim: ClaimHandle | None = None,
    ) -> AppResult:
        """Replay the exact original signed CandidateProposal without re-signing."""
        if not isinstance(signed_candidate, CandidateProposal):
            raise ValueError("replay requires the original signed CandidateProposal")
        return self._submit_with_fence(
            signed_candidate, claim=claim, allow_after_lease_lost=True
        )

    def reconcile(
        self,
        candidate_id: str,
        *,
        claim: ClaimHandle | None = None,
    ) -> AppResult:
        """Read-only reconciliation query for a previously submitted Candidate."""
        if not isinstance(candidate_id, str) or not candidate_id.strip():
            raise ValueError("candidate_id must be a non-empty string")
        target_claim = claim if claim is not None else self.last_claim
        principal: WorkerPrincipal | None = None
        if target_claim is not None and target_claim.claimed:
            domain_id = target_claim.domain_id or self._domain_id
            if domain_id:
                principal = WorkerPrincipal(
                    domain_id=domain_id,
                    worker_id=self._worker_id,
                    actor_id=self._actor_key.actor_id,
                    key_id=self._actor_key.key_id,
                    contract_id=target_claim.contract_id,
                    claim_id=target_claim.claim_id,
                    epoch=target_claim.claim_epoch,
                )
        return self._transport.reconcile_candidate(
            candidate_id, principal=principal, signer=self._signer
        )

    def run_once(
        self,
        handler: Callable[[ClaimHandle], Any],
        contract_id: str | None = None,
        *,
        request_id: str | None = None,
        lease_seconds: int | None = None,
    ) -> AppResult:
        """Claim once, keep the lease alive during *handler*, stop, and submit once."""
        handle = self.claim(
            contract_id=contract_id,
            request_id=request_id,
            lease_seconds=lease_seconds,
        )
        if not handle.claimed or handle.outcome is Outcome.PENDING_RELAY:
            return handle.result

        handle.start_renewal()
        business_failure: WorkerBusinessFailure | None = None
        handler_error: Exception | None = None
        output: Any = None
        try:
            output = handler(handle)
        except WorkerBusinessFailure as exc:
            business_failure = exc
        except Exception as exc:
            handler_error = exc
        finally:
            stopped = handle.stop_renewal()

        if not stopped:
            return _stop_timeout_result(handle.claim_id)
        if handle.lease_lost:
            return _lease_lost_result(handle)
        if business_failure is not None:
            return self.fail(handle, business_failure.reason)
        if handler_error is not None:
            return AppResult(
                Outcome.UNKNOWN_ERROR,
                error_code="handler_error",
                message=type(handler_error).__name__,
                identifiers={"claim_id": handle.claim_id},
            )
        if isinstance(output, CandidateProposal):
            return self.submit(output, claim=handle)
        if isinstance(output, Mapping):
            try:
                return self.submit_outputs(handle, output)
            except ValueError as exc:
                return AppResult(
                    Outcome.BUSINESS_FAILURE,
                    error_code="invalid_outputs",
                    reason=str(exc),
                    identifiers={"claim_id": handle.claim_id},
                )
        return AppResult(
            Outcome.UNKNOWN_ERROR,
            error_code="invalid_handler_output",
            message="Handler must return an outputs mapping or a CandidateProposal",
            identifiers={"claim_id": handle.claim_id},
        )

    def _submit_with_fence(
        self,
        candidate: CandidateProposal,
        *,
        claim: ClaimHandle | None,
        allow_after_lease_lost: bool,
    ) -> AppResult:
        if claim is not None:
            if not claim.stop_renewal():
                return _stop_timeout_result(claim.claim_id, candidate_id=candidate.id)
            if not allow_after_lease_lost and claim.lease_lost:
                return _lease_lost_result(claim)
        self._remember_candidate(candidate, claim=claim)
        result = self._transport.submit_candidate(candidate)
        if (
            result.outcome in (Outcome.PENDING_RELAY, Outcome.UNKNOWN_ERROR)
            and "candidate_id" not in result.identifiers
        ):
            identifiers = dict(result.identifiers)
            identifiers["candidate_id"] = candidate.id
            return AppResult(
                result.outcome,
                data=result.data,
                error_code=result.error_code,
                reason=result.reason,
                message=result.message,
                revision=result.revision,
                identifiers=identifiers,
                relay_pending=result.relay_pending,
            )
        return result

    def _remember_candidate(
        self, candidate: CandidateProposal, *, claim: ClaimHandle | None
    ) -> None:
        raw = json.dumps(
            candidate_proposal_to_dict(candidate),
            sort_keys=True,
            ensure_ascii=False,
        ).encode("utf-8")
        with self._lock:
            self._last_candidate = candidate
            self._last_candidate_bytes = raw
        if claim is not None:
            claim._record_candidate(candidate)

    def _require_domain_id(self) -> str:
        if not self._domain_id:
            raise ValueError("domain_id is required to sign Worker Candidates")
        return self._domain_id


def _resolve_actor_key(
    *,
    worker_id: str,
    signer: Signer,
    actor_key: ActorKey | None,
    key_id: str | None,
) -> ActorKey:
    if actor_key is not None:
        if actor_key.actor_id != worker_id:
            raise ValueError("actor_key.actor_id must equal worker_id")
        if actor_key.kind != signer.kind or actor_key.public_key != signer.signer_id:
            raise ValueError("signer does not match actor_key")
        if "worker.submit" not in actor_key.capabilities:
            raise ValueError("actor_key requires 'worker.submit' capability")
        return actor_key
    if not isinstance(key_id, str) or not key_id.strip():
        raise ValueError("actor_key or key_id is required")
    return ActorKey(
        actor_id=worker_id,
        key_id=key_id.strip(),
        kind=signer.kind,
        public_key=signer.signer_id,
        capabilities=("worker.submit",),
    )


def _decode_claimed_package(
    data: Any,
) -> tuple[WorkerPackage, Contract, tuple[Asset, ...], tuple[Asset, ...]]:
    if not isinstance(data, Mapping):
        raise ValueError("claim data must be a mapping")
    package = WorkerPackage.from_json(json.dumps(data))
    contract = contract_from_dict(package.contract)
    disclosed = tuple(asset_from_dict(item) for item in package.disclosed_assets)
    method_ctx = tuple(asset_from_dict(item) for item in package.method_context_assets)
    return package, contract, disclosed, method_ctx


def _stop_timeout_result(
    claim_id: str, *, candidate_id: str | None = None
) -> AppResult:
    identifiers: dict[str, Any] = {}
    if claim_id:
        identifiers["claim_id"] = claim_id
    if candidate_id:
        identifiers["candidate_id"] = candidate_id
    return AppResult(
        Outcome.UNKNOWN_ERROR,
        error_code="lease_keeper_stop_timeout",
        message="Claim renewal thread did not stop; refusing concurrent write",
        identifiers=identifiers,
    )


def _lease_lost_result(claim: ClaimHandle) -> AppResult:
    lost = claim.lease_lost_result
    identifiers = dict(lost.identifiers) if lost is not None else {}
    if claim.claim_id and "claim_id" not in identifiers:
        identifiers["claim_id"] = claim.claim_id
    if lost is None:
        return AppResult(
            Outcome.UNKNOWN_ERROR,
            data={"lease_lost": True},
            error_code="lease_lost",
            message="Claim lease was lost before submission",
            identifiers=identifiers,
        )
    data = dict(lost.data) if isinstance(lost.data, Mapping) else {}
    data["lease_lost"] = True
    return AppResult(
        lost.outcome,
        data=data,
        error_code=lost.error_code or "lease_lost",
        reason=lost.reason,
        message=lost.message,
        identifiers=identifiers,
        relay_pending=lost.relay_pending,
    )
