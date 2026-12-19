"""Application-neutral worker protocol execution and recovery services."""

from __future__ import annotations

from dataclasses import dataclass, replace
from contextlib import nullcontext
from datetime import datetime, timezone
from heapq import merge
from collections.abc import Callable, Mapping
import sqlite3
import time
from threading import Event, Thread
from uuid import uuid4

from aigineering.agent.llm import LLMWorker, ProviderError
from aigineering.agent.mock import MockWorker
from aigineering.agent.worker import WorkerExecutionError, WorkerHost
from aigineering.core.disclosure import (
    DisclosurePolicyError,
    compute_disclosure,
    disclosure_blocker,
)
from aigineering.core.record_conflict import ClaimBindingConflict
from aigineering.core.store import require_operational_store
from aigineering.plugins.recovery import (
    RecoveryDisposition,
    schedule_projection_recovery,
)
from aigineering.plugins.task_semantics import method_payload
from aigineering.core.runtime_projection import project_claim_view
from aigineering.core.commitment import (
    CandidateCommitRejected,
    CandidateCommitter,
    record_candidate_rejection,
)
from aigineering.core.candidate_decision import CommitmentDecision, trace_record
from aigineering.core.publication_history import CandidateHistoryError
from aigineering.core.worker_routing import is_eligible
from aigineering.core.worker_coordination import (
    WorkerCommandIds,
    authenticate_worker_command,
    same_worker_command_records,
)
from aigineering.core.trace import create_entry
from aigineering.protocol.candidate import CandidateClaimBinding
from aigineering.protocol.envelope import CandidateEnvelope
from aigineering.protocol.package import WorkerPackage
from aigineering.protocol.runtime_record import create_runtime_record
from aigineering.protocol.usage import normalize_usage_metadata
from aigineering.protocol.types import Asset, Contract
from aigineering.protocol.wire import (
    asset_to_dict,
    contract_to_dict,
)
from aigineering.planning_diagnostics import (
    build_compile_diagnostics,
    is_compile_failure,
    valid_compile_diagnostics,
)
from aigineering.protocol.immutability import deep_thaw


def _capture_emit(observer, event: str, **fields) -> None:
    """Keep local diagnostic capture outside normal Worker semantics."""
    if observer is None:
        return
    try:
        observer.emit(event, **fields)
    except Exception:
        # A capture callback is strictly best-effort and cannot affect execution.
        return


@dataclass(frozen=True)
class ClaimedPackage:
    contract: Contract
    disclosed_assets: tuple[Asset, ...]
    method_context_assets: tuple[Asset, ...]
    package: WorkerPackage
    worker_id: str
    command_ids: WorkerCommandIds | None = None


@dataclass(frozen=True)
class RuntimeMaintenanceResult:
    """Durable work observed by one stateless runtime maintenance pass."""

    worker_failures: tuple[str, ...]
    rejected_submissions: tuple[str, ...]


def run_runtime_maintenance_step(
    store, *, candidate_publishers=None
) -> RuntimeMaintenanceResult:
    """Run the canonical, stateless maintenance sequence once."""
    worker_failures = process_worker_failures(
        store, candidate_publishers=candidate_publishers
    )
    rejected_submissions = process_rejected_submissions(
        store, candidate_publishers=candidate_publishers
    )
    return RuntimeMaintenanceResult(
        worker_failures=tuple(worker_failures),
        rejected_submissions=tuple(rejected_submissions),
    )


class WorkerInvocationError(RuntimeError):
    """A claimed provider call failed and was durably closed."""


class WorkerSubmissionCommitError(RuntimeError):
    """A valid Candidate could not be transactionally committed."""


class WorkerClaimUnavailable(ClaimBindingConflict):
    """Local dispatch skipped the call because the claim is no longer usable."""


def _current_lease_seconds(claimed, store, worker_host):
    """Avoid stale dispatch. The writer still fences every new effect."""
    package = claimed.package
    claim = store.get_claim(claimed.contract.id)
    if (
        not claim
        or claim["status"] != "active"
        or claim["claim_id"] != package.claim_id
        or claim["epoch"] != package.claim_epoch
        or claim["package_id"] != package.package_id
        or claim["worker_id"] != claimed.worker_id
        or (worker_host is not None and worker_host.worker_id != claimed.worker_id)
    ):
        raise WorkerClaimUnavailable("Worker claim changed before invocation")
    try:
        deadline = datetime.fromisoformat(claim["lease_until"])
        remaining = (deadline - datetime.now(timezone.utc)).total_seconds()
    except (TypeError, ValueError) as exc:
        raise WorkerClaimUnavailable("Invalid Worker lease before invocation") from exc
    if remaining < 0:
        raise WorkerClaimUnavailable("Worker lease expired before invocation")
    return max(1, int(remaining))


class _ClaimLeaseKeeper:
    """Renew one claim while its synchronous provider invocation is running."""

    def __init__(self, claimed: ClaimedPackage, store, worker_host=None) -> None:
        self._claimed = claimed
        self._store = store
        self._worker_host = worker_host
        self._stop = Event()
        self._failed = Event()
        self._thread: Thread | None = None
        self._lease_seconds = _current_lease_seconds(claimed, store, worker_host)
        self._interval = max(0.1, min(10.0, self._lease_seconds / 3))

    def start(self) -> None:
        if not self._claimed.package.claim_id or self._worker_host is None:
            return
        self._thread = Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> bool:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(1.0, self._interval * 2))
            return not self._thread.is_alive()
        return True

    @property
    def failed(self) -> bool:
        return self._failed.is_set()

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                if self._worker_host is None:
                    self._failed.set()
                    return
                renewal = self._worker_host.renewal_candidate(
                    self._claimed.package,
                    request_id=f"renew:{self._claimed.package.claim_id}:{uuid4().hex}",
                    lease_seconds=self._lease_seconds,
                )
                renewed = self._store.renew_claim(
                    self._claimed.package.claim_id,
                    self._claimed.package.claim_epoch,
                    self._claimed.worker_id,
                    lease_seconds=self._lease_seconds,
                    claim_candidate=renewal,
                )
            except (RuntimeError, sqlite3.Error, TypeError, ValueError, LookupError):
                self._failed.set()
                return
            if renewed is None:
                self._failed.set()
                return


def claim_next_package(
    store,
    *,
    worker_id: str,
    lease_seconds: int = 60,
    contract_id: str | None = None,
    expected_registration_version: str | None = None,
    candidate_publishers=None,
    claim_runtime_records=(),
    claim_candidate=None,
    order_contract_ids: Callable[[tuple[str, ...]], tuple[str, ...]] | None = None,
    blocked_capability_ids: list[str] | None = None,
) -> ClaimedPackage | None:
    """Claim one package. On no work, optionally append otherwise-ready routing mismatches."""

    store = require_operational_store(store)
    if claim_candidate is not None:
        command = authenticate_worker_command(claim_candidate, "worker.claim", store)
        payload = command.payload
        if (
            payload["worker_id"] != worker_id
            or payload["lease_seconds"] != lease_seconds
            or (
                payload["contract_id"] is not None
                and payload["contract_id"] != contract_id
            )
        ):
            raise ValueError("signed worker.claim does not match the package scan")
        if claim_runtime_records and not same_worker_command_records(
            tuple(claim_runtime_records), command.runtime_records
        ):
            raise ValueError("claim runtime records do not match the signed Candidate")
        claim_runtime_records = command.runtime_records
    registered_worker = store.get_worker_registration(worker_id)
    selected_registration_version = (
        registered_worker.version if registered_worker is not None else ""
    )
    if (
        expected_registration_version not in (None, "")
        and expected_registration_version != selected_registration_version
    ):
        raise ValueError(
            f"WorkerHost registration version {expected_registration_version!r} is "
            f"stale for {worker_id!r}; current version is "
            f"{selected_registration_version or 'unregistered'}"
        )
    registration_version = (
        selected_registration_version
        if expected_registration_version in (None, "")
        else expected_registration_version
    )
    if candidate_publishers is None:
        # External pulls can close leases but cannot sign recovery work.
        _expire_active_claims(store)
    else:
        process_expired_claims(store, candidate_publishers=candidate_publishers)
    # Maintenance can expire claims and therefore change the capacity snapshot.
    registered_worker = store.get_worker_registration(worker_id)
    if registered_worker is not None and (
        not registered_worker.enabled
        or registered_worker.active_claims >= registered_worker.capacity
    ):
        return None
    if contract_id is not None:
        selected = store.get_contract(contract_id)
        if selected is None:
            return None
        contracts = [selected]
    elif order_contract_ids is not None:
        # Custom orderers are promised every routed ID, including blocked work.
        contracts = store.get_all_contracts()
    else:
        discover = getattr(store, "get_claim_candidate_ids", None)
        contracts = (
            (store.get_contract(cid) for cid in discover())
            if discover is not None
            else store.get_all_contracts()
        )
    incompatible_contracts: list[Contract] = []

    def routed():
        for contract in contracts:
            if contract is None:
                raise LookupError("discovered Contract is missing")
            if _worker_can_claim(contract, registered_worker):
                yield contract
            elif (
                blocked_capability_ids is not None
                and registered_worker is not None
                and (contract.worker_capabilities or contract.worker_pools)
            ):
                incompatible_contracts.append(contract)

    routed_contracts = routed()
    if contract_id is None and order_contract_ids is not None:
        if available := list(routed_contracts):
            if not callable(order_contract_ids):
                raise ValueError("claim order hook must be callable")
            routed_contracts = _reorder_routed_contracts(available, order_contract_ids)
    policy_blockers: list[DisclosurePolicyError] = []
    for contract in routed_contracts:
        view = project_claim_view(store, contract)
        if not view.enabled:
            continue

        remaining_budget = view.budget_remaining

        try:
            disclosed = tuple(compute_disclosure(contract, store))
        except DisclosurePolicyError as exc:
            policy_blockers.append(exc)
            store.new_entry(
                contract.id,
                "disclosure_policy_rejected",
                rejected_fragments=list(exc.reasons),
                authority_result="rejected",
            )
            continue
        method_context_assets = ()
        package = _build_worker_package(
            contract,
            disclosed,
            method_context_assets,
            registered_worker,
            remaining_budget,
        )
        claim = store.claim_contract(
            contract.id,
            worker_id,
            lease_seconds=lease_seconds,
            package_id=package.package_id,
            expected_registration_version=registration_version,
            package=package,
            runtime_records=tuple(claim_runtime_records),
            claim_candidate=claim_candidate,
        )
        if claim is None:
            current_registration = store.get_worker_registration(worker_id)
            current_version = (
                current_registration.version if current_registration is not None else ""
            )
            if current_version != registration_version:
                raise ValueError(
                    f"WorkerHost registration changed during claim preparation for "
                    f"{worker_id!r}; expected {registration_version or 'unregistered'}, "
                    f"current is {current_version or 'unregistered'}"
                )
            continue
        package = _record_worker_route(
            store,
            contract,
            package,
            claim,
            worker_id,
            registered_worker,
            remaining_budget,
        )
        return ClaimedPackage(
            contract,
            disclosed,
            method_context_assets,
            package,
            worker_id,
            command.identifiers if claim_candidate is not None else None,
        )
    if policy_blockers:
        reasons = [reason for exc in policy_blockers for reason in exc.reasons]
        raise DisclosurePolicyError(policy_blockers[0].contract_id, reasons)
    if blocked_capability_ids is not None:
        for contract in incompatible_contracts:
            if (
                store.get_claim(contract.id) is None
                and project_claim_view(store, contract).enabled
                and disclosure_blocker(contract, store) is None
            ):
                blocked_capability_ids.append(contract.id)
    return None


def _reorder_routed_contracts(
    contracts: list[Contract],
    order_contract_ids: Callable[[tuple[str, ...]], tuple[str, ...]],
) -> list[Contract]:
    """Apply a complete ordering to already-routed contracts only."""
    contract_ids = tuple(contract.id for contract in contracts)
    if any(
        not isinstance(contract_id, str) or not contract_id
        for contract_id in contract_ids
    ):
        raise ValueError("claim scan contains an invalid Contract ID")
    if len(set(contract_ids)) != len(contract_ids):
        raise ValueError("claim scan contains duplicate Contract IDs")
    ordered_ids = order_contract_ids(contract_ids)
    if not isinstance(ordered_ids, tuple) or any(
        not isinstance(contract_id, str) or not contract_id
        for contract_id in ordered_ids
    ):
        raise ValueError("claim order hook must return a tuple of Contract IDs")
    if (
        len(ordered_ids) != len(contract_ids)
        or len(set(ordered_ids)) != len(ordered_ids)
        or set(ordered_ids) != set(contract_ids)
    ):
        raise ValueError("claim order hook must return a complete Contract permutation")
    by_id = {contract.id: contract for contract in contracts}
    return [by_id[item] for item in ordered_ids]


def _worker_can_claim(contract: Contract, registration) -> bool:
    """Apply capability routing without turning labels into authority."""
    if contract.worker_capabilities or contract.worker_pools:
        return registration is not None and is_eligible(contract, registration)
    return registration is None or is_eligible(contract, registration)


def _build_worker_package(
    contract: Contract,
    disclosed: tuple[Asset, ...],
    method_context_assets: tuple[Asset, ...],
    registration,
    remaining_budget: int,
) -> WorkerPackage:
    return WorkerPackage(
        contract_id=contract.id,
        contract=contract_to_dict(contract),
        disclosed_assets=tuple(asset_to_dict(asset) for asset in disclosed),
        method_context_assets=tuple(
            asset_to_dict(asset) for asset in method_context_assets
        ),
        tool_scope=contract.tool_scope,
        budget_remaining=remaining_budget,
        capability_requirements=contract.worker_capabilities,
        worker_profile_id=registration.profile_id if registration else "",
        worker_registration_version=registration.version if registration else "",
    )


def _record_worker_route(
    store,
    contract: Contract,
    package: WorkerPackage,
    claim: dict,
    worker_id: str,
    registration,
    remaining_budget: int,
) -> WorkerPackage:
    routed = replace(
        package,
        claim_id=claim["claim_id"],
        claim_epoch=claim["epoch"],
        lease_until=claim["lease_until"],
    )
    store.new_entry(
        contract.id,
        "worker_routed",
        worker_id=worker_id,
        relation_type="worker_profile",
        relation_target=(
            f"{registration.profile_id}@{registration.version}"
            if registration
            else "legacy"
        ),
        budget_remaining=remaining_budget,
    )
    return routed


def execute_claimed_package(
    claimed: ClaimedPackage,
    worker: MockWorker | LLMWorker | WorkerHost,
    store,
    trace_store=None,
    candidate_publishers=None,
    event_observer=None,
) -> dict:
    """Invoke an authenticated WorkerHost and submit its ordinary effects."""
    trace = trace_store if trace_store is not None else store
    keeper = _ClaimLeaseKeeper(
        claimed,
        store,
        worker if isinstance(worker, WorkerHost) else None,
    )
    keeper.start()
    candidate = None
    try:
        phase = "invocation"
        try:
            invocation_binding = CandidateClaimBinding(
                contract_id=claimed.contract.id,
                claim_id=claimed.package.claim_id,
                claim_epoch=claimed.package.claim_epoch,
                package_id=claimed.package.package_id,
            )
            disclosed = list(claimed.disclosed_assets + claimed.method_context_assets)
            from aigineering.task_logs import observer_scope

            invocation_started = time.monotonic()
            _capture_emit(event_observer, "invocation.started")
            try:
                with observer_scope(event_observer):
                    candidate = (
                        worker.invoke(
                            claimed.contract,
                            disclosed,
                            claim_binding=invocation_binding,
                        )
                        if isinstance(worker, WorkerHost)
                        else worker.invoke(claimed.contract, disclosed)
                    )
                _capture_emit(event_observer, "candidate.returned")
            except (ProviderError, WorkerExecutionError) as exc:
                _capture_emit(
                    event_observer,
                    "invocation.failed",
                    category=(
                        "provider_error"
                        if isinstance(exc, ProviderError)
                        else "worker_execution_error"
                    ),
                    status_code=(
                        exc.status_code if isinstance(exc, ProviderError) else 0
                    ),
                    retryable=(
                        exc.is_retryable if isinstance(exc, ProviderError) else False
                    ),
                )
                raise
            except Exception:
                _capture_emit(
                    event_observer,
                    "invocation.failed",
                    category="other",
                    status_code=0,
                    retryable=False,
                )
                raise
            finally:
                _capture_emit(
                    event_observer,
                    "invocation.finished",
                    outcome="returned" if candidate is not None else "failed",
                    duration_ms=max(
                        0, int((time.monotonic() - invocation_started) * 1000)
                    ),
                )
            phase = "envelope"
            envelope = CandidateEnvelope(
                contract_id=claimed.contract.id,
                worker_id=claimed.worker_id,
                raw_output=candidate.raw_output,
                parsed_action=(
                    dict(candidate.parsed_action)
                    if candidate.parsed_action is not None
                    else None
                ),
                package_id=claimed.package.package_id,
                claim_id=claimed.package.claim_id,
                claim_epoch=claimed.package.claim_epoch,
                idempotency_key=f"run-{claimed.package.package_id}",
                usage_metadata=normalize_usage_metadata(candidate.metadata),
            )
            phase = "candidate_encoding"
            proposal = (
                worker.sign_envelope(
                    envelope,
                    contract=claimed.contract,
                    disclosed_assets=claimed.disclosed_assets
                    + claimed.method_context_assets,
                    allowance=claimed.package.budget_remaining,
                )
                if isinstance(worker, WorkerHost)
                else None
            )
        except (ProviderError, WorkerExecutionError) as exc:
            if keeper.stop() is False:
                raise WorkerSubmissionCommitError(
                    "claim renewal thread did not stop; refusing concurrent failure write"
                ) from exc
            status_code = exc.status_code if isinstance(exc, ProviderError) else 0
            retryable = exc.is_retryable if isinstance(exc, ProviderError) else False
            category = (
                "provider_error"
                if isinstance(exc, ProviderError)
                else f"worker_error:{exc.code}"
            )
            _record_worker_invocation_failure(
                claimed,
                store,
                status_code=status_code,
                retryable=retryable,
                category=category,
                raw_output=(
                    candidate.raw_output
                    if isinstance(exc, WorkerExecutionError) and candidate is not None
                    else None
                ),
                usage_metadata=(
                    exc.usage_metadata
                    if isinstance(exc, WorkerExecutionError)
                    and exc.usage_metadata is not None
                    else candidate.metadata
                    if candidate is not None
                    else None
                ),
                diagnostic=(
                    str(exc) if isinstance(exc, WorkerExecutionError) else None
                ),
                compile_rejections=(
                    exc.compile_rejections
                    if isinstance(exc, WorkerExecutionError)
                    else ()
                ),
            )
            if candidate_publishers is not None:
                process_worker_failures(
                    store, candidate_publishers=candidate_publishers
                )
            raise WorkerInvocationError(
                f"worker invocation failed with status {status_code}; "
                "claim was released and recovery was evaluated"
            ) from None
        except (RuntimeError, TypeError, ValueError) as exc:
            if keeper.stop() is False:
                raise WorkerSubmissionCommitError(
                    "claim renewal thread did not stop; refusing concurrent failure write"
                ) from exc
            candidate_processing_failure = (
                phase in {"envelope", "candidate_encoding"} and candidate is not None
            )
            _record_worker_invocation_failure(
                claimed,
                store,
                status_code=0,
                retryable=False,
                category=f"worker_error:{phase}_failure",
                raw_output=(
                    candidate.raw_output if candidate_processing_failure else None
                ),
                usage_metadata=(
                    candidate.metadata if candidate_processing_failure else None
                ),
                diagnostic=(str(exc) if candidate_processing_failure else None),
            )
            if candidate_publishers is not None:
                process_worker_failures(
                    store, candidate_publishers=candidate_publishers
                )
            raise WorkerInvocationError(
                f"worker {phase} failed; claim was released and recovery was evaluated"
            ) from None
    finally:
        keeper_stopped = keeper.stop()
    if keeper_stopped is False:
        raise WorkerSubmissionCommitError(
            "claim renewal thread did not stop; refusing to reuse its Store connection"
        )
    if keeper.failed:
        try:
            _record_worker_invocation_failure(
                claimed,
                store,
                status_code=0,
                retryable=True,
                category="worker_error:claim_renewal_failed",
                usage_metadata=candidate.metadata if candidate is not None else None,
            )
        except sqlite3.Error as exc:
            raise WorkerSubmissionCommitError(
                "claim lease renewal failed and its terminal fact could not be "
                f"committed: {exc}"
            ) from exc
        if candidate_publishers is not None:
            process_worker_failures(store, candidate_publishers=candidate_publishers)
        raise WorkerInvocationError(
            f"claim lease renewal failed for {claimed.package.claim_id!r}; "
            "worker result was discarded and the claim was durably closed"
        )
    if proposal is None:
        _record_worker_invocation_failure(
            claimed,
            store,
            status_code=0,
            retryable=False,
            category="worker_error:unsigned_adapter",
            usage_metadata=candidate.metadata if candidate is not None else None,
        )
        if candidate_publishers is not None:
            process_worker_failures(store, candidate_publishers=candidate_publishers)
        raise WorkerInvocationError(
            "claimed execution requires an authenticated WorkerHost; "
            "claim was released and recovery was evaluated"
        )
    return submit_worker_proposal(
        proposal,
        store,
        trace_store=trace,
        candidate_publishers=candidate_publishers,
    )


def submit_worker_proposal(
    proposal,
    store,
    *,
    trace_store=None,
    candidate_publishers=None,
) -> dict:
    """Submit one claim-bound ordinary-effect Candidate."""
    result, _ = submit_worker_proposal_with_decision(
        proposal,
        store,
        trace_store=trace_store,
        candidate_publishers=candidate_publishers,
    )
    return result


def submit_worker_proposal_with_decision(
    proposal,
    store,
    *,
    trace_store=None,
    candidate_publishers=None,
) -> tuple[dict, CommitmentDecision]:
    """Return the existing Worker view and the exact durable decision."""
    trace = trace_store if trace_store is not None else store
    if proposal.claim_binding is None:
        raise ValueError("worker Candidate requires an explicit claim binding")
    try:
        decision = CandidateCommitter(store, trace).commit(proposal)
    except (CandidateCommitRejected, CandidateHistoryError):
        raise
    except (TypeError, ValueError) as exc:
        record_candidate_rejection(proposal, str(exc), store, trace)
        raise
    except sqlite3.Error as exc:
        raise WorkerSubmissionCommitError(
            "Worker submission storage unavailable"
        ) from exc
    if not decision.accepted and candidate_publishers is not None:
        process_rejected_submissions(store, candidate_publishers=candidate_publishers)
    terminal = any(
        record.record_type == "lifecycle.terminal"
        and record.payload.get("contract_id") == proposal.claim_binding.contract_id
        and record.payload.get("terminal") == "complete"
        for record in decision.runtime_records
    )
    if decision.contracts:
        first = decision.contracts[0]
        declared_method = str(method_payload(first).get("method", ""))
        result = {
            "contract_id": proposal.claim_binding.contract_id,
            "status": "task_delegated" if decision.accepted else "rejected",
            "method": declared_method or "task_expansion",
            "child_contract_id": first.id if len(decision.contracts) == 1 else None,
            "child_contract_ids": [item.id for item in decision.contracts],
            "complete": False,
            "duplicate": decision.replayed,
        }
        return result, decision
    rejection_reasons = [
        str(record.payload.get("reason", "candidate rejected"))
        for record in decision.runtime_records
        if record.record_type
        in {"candidate.rejected", "candidate.authentication_rejected"}
    ]
    result = {
        "contract_id": proposal.claim_binding.contract_id,
        "status": "accepted" if decision.accepted else "rejected",
        "accepted": [asset.name for asset in decision.assets],
        "rejected": rejection_reasons,
        "complete": terminal,
        "duplicate": decision.replayed,
    }
    return result, decision


def _schedule_rejected_recovery(
    contract: Contract,
    candidate_raw: str,
    rejections: list[dict],
    store,
    *,
    source_record_ids: tuple[str, ...],
    candidate_publishers=None,
    source_binding=None,
) -> RecoveryDisposition:
    if candidate_publishers is None:
        raise RuntimeError(
            "recovery replay requires an authenticated recovery Candidate publisher"
        )
    publisher = candidate_publishers.get("recovery.publish.v1")
    from aigineering.plugins.recovery_history import capture_recovery_history

    ancestor_source_bindings = None
    recovery_snapshot = None
    if source_binding is not None:
        from aigineering.task_diagnostics import (
            TaskDiagnosticError,
            task_recovery_ancestor_source_bindings,
            task_recovery_source_binding,
        )

        source_record_id = source_binding.get("source_record_id")
        claim_id = source_binding.get("claim_id")
        source_kind = source_binding.get("kind")
        if not all(
            isinstance(value, str) and value
            for value in (source_record_id, claim_id, source_kind)
        ):
            raise TaskDiagnosticError("recovery_source_integrity_error")
        read_scope = getattr(store, "read_transaction", nullcontext)
        with read_scope():
            snapshot = capture_recovery_history(store, publisher)
            if snapshot is None or snapshot.query_context is None:
                raise TaskDiagnosticError("recovery_source_snapshot_unavailable")
            query = snapshot.query_context
            proven_binding = task_recovery_source_binding(
                store,
                contract.id,
                claim_id,
                source_record_id,
                source_kind,
                query_context=query,
            )
            for key in (
                "kind",
                "contract_id",
                "claim_id",
                "grant_record_id",
                "failure_record_id",
                "release_record_id",
                "source_record_id",
                "witness_record_ids",
            ):
                if source_binding.get(key) != proven_binding.get(key):
                    raise TaskDiagnosticError("recovery_source_snapshot_mismatch")
            source_binding = proven_binding
            source_record_ids = tuple(proven_binding["witness_record_ids"])
            try:
                ancestor_source_bindings = task_recovery_ancestor_source_bindings(
                    store, contract.id, query_context=query
                )
            except TaskDiagnosticError:
                # The current failure is authenticated, so malformed prior history
                # is an unsupported method disposition; it cannot authorize work.
                ancestor_source_bindings = {}
            recovery_snapshot = snapshot
    recovery = schedule_projection_recovery(
        store,
        publisher=publisher,
        source_record_ids=source_record_ids,
        failed_contract=contract,
        candidate_raw=candidate_raw,
        rejections=rejections,
        source_binding=source_binding,
        ancestor_source_bindings=ancestor_source_bindings,
        recovery_snapshot=recovery_snapshot,
        include_disposition=True,
    )
    return recovery


def _recovery_source_binding(store, contract: Contract, source_record) -> dict | None:
    """Select the shared exact claim proof for a typed recovery source fact."""
    payload = source_record.payload
    method = method_payload(contract)
    requires_proof = method.get("method") in {"tool", "parallel_tool_item"}
    if not requires_proof:
        return None
    from aigineering.task_diagnostics import (
        TaskDiagnosticError,
        task_recovery_source_binding,
    )

    source_kind = source_record.record_type
    claim_id = payload.get("claim_id")
    if source_kind == "projection.decided":
        candidate_id = payload.get("candidate_id")
        rejected = [
            record
            for _, record in store.scan_runtime_records(
                record_type="candidate.rejected"
            )
            if record.payload.get("candidate_id") == candidate_id
            and record.payload.get("contract_id") == contract.id
        ]
        claim_ids = {record.payload.get("claim_id") for record in rejected}
        claim_ids.discard(None)
        if not claim_ids:
            raise TaskDiagnosticError("recovery_projection_claim_missing")
        if len(claim_ids) != 1:
            raise TaskDiagnosticError("recovery_projection_claim_ambiguous")
        claim_id = next(iter(claim_ids))
    if not isinstance(claim_id, str) or not claim_id:
        raise TaskDiagnosticError("recovery_source_claim_missing")
    try:
        return task_recovery_source_binding(
            store, contract.id, claim_id, source_record.id, source_kind
        )
    except TaskDiagnosticError:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise TaskDiagnosticError("recovery_source_integrity_error") from exc


def _recovery_records(store, revision: int, *kinds: str):
    """Merge indexed reads in log order at one append-only phase boundary."""
    return merge(
        *(
            store.scan_runtime_records(record_type=kind, through_revision=revision)
            for kind in kinds
        )
    )


def _new_recovery(store, recovery, baseline: int, emitted: set[str]) -> bool:
    if recovery.contract is None or recovery.contract.id in emitted:
        return False
    revision = store.get_contract_declaration_revision(recovery.contract.id)
    if revision is None or revision <= baseline:
        return False
    emitted.add(recovery.contract.id)
    return True


def process_rejected_submissions(store, *, candidate_publishers=None) -> list[str]:
    """Replay recovery from every durable claim-bound Candidate rejection."""
    baseline = store.get_runtime_revision()
    rejected = [
        record
        for _, record in _recovery_records(
            store, baseline, "candidate.rejected", "projection.decided"
        )
        if (
            record.payload.get("status") == "rejected"
            if record.record_type == "projection.decided"
            else record.payload.get("contract_id")
        )
    ]
    if not rejected:
        return []
    # Match the ordered lookup below. A malformed later ID must not fail
    # hashing during preselection and preempt earlier recovery attempts.
    candidate_ids = {str(row.payload.get("candidate_id")) for row in rejected}
    candidates = {
        record.payload["candidate_id"]: record
        for _, record in _recovery_records(
            store, baseline, "candidate.received", "worker.output.received"
        )
        if "raw_output" in record.payload
        and record.payload["candidate_id"] in candidate_ids
    }
    terminal_contracts = {
        str(record.payload["contract_id"]): str(record.payload["terminal"])
        for _, record in store.scan_runtime_records(
            record_type="lifecycle.terminal", through_revision=baseline
        )
    }
    processed: list[str] = []
    emitted: set[str] = set()
    for record in rejected:
        is_projection_rejection = record.record_type == "projection.decided"
        payload = record.payload
        contract_id = str(payload["contract_id"])
        contract = store.get_contract(contract_id)
        if contract is None:
            raise RuntimeError(
                f"rejected projection {record.id!r} references missing "
                f"Contract {contract_id!r}"
            )
        candidate_id = str(payload["candidate_id"])
        candidate = candidates.get(candidate_id)
        if candidate is None:
            raise RuntimeError(
                f"rejected projection {record.id!r} has no replayable raw "
                f"Candidate evidence for {candidate_id!r}"
            )
        source_binding = _recovery_source_binding(store, contract, record)
        if (
            method_payload(contract).get("method") in {"tool", "parallel_tool_item"}
            and source_binding is None
        ):
            from aigineering.task_diagnostics import TaskDiagnosticError

            raise TaskDiagnosticError("recovery_source_binding_missing")
        terminal = terminal_contracts.get(contract_id)
        if terminal is not None and terminal != "failed":
            continue
        rejections = (
            [dict(rejection) for rejection in payload["rejections"]]
            if is_projection_rejection
            else [
                {
                    "category": "candidate_rejection",
                    "name": "(candidate)",
                    "reject_reason": str(payload.get("reason", "Candidate rejected")),
                }
            ]
        )
        recovery = _schedule_rejected_recovery(
            contract,
            str(candidate.payload["raw_output"]),
            rejections,
            store,
            source_record_ids=(record.id,),
            candidate_publishers=candidate_publishers,
            source_binding=source_binding,
        )
        if _new_recovery(store, recovery, baseline, emitted):
            processed.append(contract_id)
    return processed


def _expire_active_claims(operational) -> None:
    """Close expired leases under the Store fence, preserving evidence for replay."""
    observed = datetime.now(timezone.utc)
    observed_at = observed.isoformat()
    for claim in operational.get_active_claims():
        lease_until = str(claim.get("lease_until", ""))
        malformed = False
        try:
            deadline = datetime.fromisoformat(lease_until)
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=timezone.utc)
            expired = deadline < observed
        except (TypeError, ValueError):
            malformed = True
            expired = True
        if not expired:
            continue
        grant_id = operational.get_claim_grant_record_id(str(claim["claim_id"]))
        if grant_id is None:
            raise RuntimeError(
                f"claim {claim['claim_id']!r} has no immutable grant fact"
            )
        entry = create_entry(
            str(claim["contract_id"]),
            "claim_expired",
            worker_id=str(claim["worker_id"]),
            rejected_fragments=[
                "[claim_expired] worker lease was malformed"
                if malformed
                else f"[claim_expired] lease ended at {lease_until}"
            ],
            authority_result="rejected",
        )
        expiration = create_runtime_record(
            "claim.expired",
            {
                "claim_id": claim["claim_id"],
                "contract_id": claim["contract_id"],
                "epoch": claim["epoch"],
                "lease_until": lease_until,
                "package_id": claim["package_id"],
                "worker_id": claim["worker_id"],
            },
            causal_parents=[grant_id],
            recorded_at=observed_at,
        )
        trace_fact = trace_record(
            entry, causal_parents=[expiration.id], recorded_at=observed_at
        )
        operational.commit_claim_expiration(
            trace_entry=entry,
            runtime_records=(expiration, trace_fact),
            claim_id=str(claim["claim_id"]),
            claim_epoch=int(claim["epoch"]),
            expected_lease_until=lease_until,
            observed_at=observed_at,
        )


def process_expired_claims(store, *, candidate_publishers=None) -> list[str]:
    """Materialize expired leases and replay their recovery subtasks.

    Claim leases are sufficient evidence; runtime heartbeat ownership is not
    required. Recovery publishes new work; the original claim stays closed
    while the original Asset obligation remains unmet.
    """
    operational = require_operational_store(store)
    _expire_active_claims(operational)
    processed: list[str] = []
    emitted_recovery_ids: set[str] = set()
    replay_baseline_revision = store.get_runtime_revision()
    expirations = store.scan_runtime_records(
        record_type="claim.expired", through_revision=replay_baseline_revision
    )
    for _, expiration in expirations:
        contract_id = str(expiration.payload["contract_id"])
        contract = store.get_contract(contract_id)
        if contract is None:
            raise RuntimeError(
                f"claim expiration {expiration.id!r} references missing "
                f"Contract {contract_id!r}"
            )
        source_binding = _recovery_source_binding(store, contract, expiration)
        if (
            method_payload(contract).get("method") in {"tool", "parallel_tool_item"}
            and source_binding is None
        ):
            from aigineering.task_diagnostics import TaskDiagnosticError

            raise TaskDiagnosticError("recovery_source_binding_missing")
        recovery = _schedule_rejected_recovery(
            contract,
            "worker claim expired before Candidate submission",
            [
                {
                    "category": "claim_expired",
                    "name": "(claim)",
                    "reject_reason": (
                        f"lease ended at {expiration.payload['lease_until']}"
                    ),
                }
            ],
            store,
            source_record_ids=(expiration.id,),
            candidate_publishers=candidate_publishers,
            source_binding=source_binding,
        )
        if _new_recovery(
            operational, recovery, replay_baseline_revision, emitted_recovery_ids
        ):
            processed.append(contract_id)
    return processed


def _record_worker_invocation_failure(
    claimed: ClaimedPackage,
    store,
    *,
    status_code: int,
    retryable: bool,
    category: str,
    raw_output: str | None = None,
    diagnostic: str | None = None,
    usage_metadata: Mapping[str, object] | None = None,
    compile_rejections: tuple[Mapping[str, object], ...] = (),
) -> None:
    existing = store.get_by_contract(claimed.contract.id)
    parent_id = existing[-1].id if existing else None
    safe_usage = normalize_usage_metadata(usage_metadata)
    entry = create_entry(
        claimed.contract.id,
        "worker_invocation_failed",
        parent_id=parent_id,
        worker_id=claimed.worker_id,
        rejected_fragments=[f"[{category}] status={status_code} retryable={retryable}"],
        authority_result="rejected",
        budget_remaining=claimed.package.budget_remaining,
        usage_metadata=safe_usage,
    )
    payload = {
        "claim_id": claimed.package.claim_id,
        "contract_id": claimed.contract.id,
        "package_id": claimed.package.package_id,
        "category": category,
        "retryable": retryable,
        "status_code": status_code,
        "worker_id": claimed.worker_id,
    }
    if raw_output is not None:
        payload["raw_output"] = raw_output[:4000]
    if diagnostic is not None:
        payload["diagnostic"] = diagnostic[:1000]
    if safe_usage is not None:
        payload["usage_metadata"] = safe_usage
    if is_compile_failure(category) and any(
        label in {"plugin:plan.compile", "plugin:replan.compile"}
        for label in claimed.contract.labels
    ):
        details = build_compile_diagnostics(compile_rejections)
        if details is not None:
            payload["compile_diagnostics"] = details
    failure = create_runtime_record(
        "worker.invocation_failed",
        payload,
    )
    trace_fact = trace_record(entry, causal_parents=[failure.id])
    require_operational_store(store).commit_worker_invocation_failure(
        trace_entry=entry,
        runtime_records=(failure, trace_fact),
        claim_id=claimed.package.claim_id,
        worker_id=claimed.worker_id,
        package_id=claimed.package.package_id,
        claim_epoch=claimed.package.claim_epoch,
    )


def process_worker_failures(store, *, candidate_publishers=None) -> list[str]:
    """Replay recovery scheduling for durably failed provider invocations."""
    baseline = store.get_runtime_revision()
    emitted: set[str] = set()
    processed: list[str] = []
    for _, failure in store.scan_runtime_records(
        record_type="worker.invocation_failed", through_revision=baseline
    ):
        contract_id = str(failure.payload["contract_id"])
        contract = store.get_contract(contract_id)
        if contract is None:
            raise RuntimeError(
                f"worker failure {failure.id!r} references missing "
                f"Contract {contract_id!r}"
            )
        details = failure.payload.get("compile_diagnostics")
        if "compile_diagnostics" in failure.payload and (
            not is_compile_failure(failure.payload.get("category"))
            or not valid_compile_diagnostics(details)
        ):
            raise RuntimeError("worker failure compile diagnostics are invalid")
        summary = {
            "category": str(failure.payload["category"]),
            "name": "(provider)",
            "reject_reason": (
                str(failure.payload["diagnostic"])
                if "diagnostic" in failure.payload
                else (
                    f"status={failure.payload['status_code']} "
                    f"retryable={failure.payload['retryable']}"
                )
            ),
        }
        if details is not None:
            summary["compile_diagnostics"] = deep_thaw(details)
        recovery = _schedule_rejected_recovery(
            contract,
            str(
                failure.payload.get(
                    "raw_output",
                    "provider invocation failed before Candidate production",
                )
            ),
            [summary],
            store,
            source_record_ids=(failure.id,),
            candidate_publishers=candidate_publishers,
            source_binding=_recovery_source_binding(store, contract, failure),
        )
        if _new_recovery(store, recovery, baseline, emitted):
            processed.append(contract_id)
    return processed
