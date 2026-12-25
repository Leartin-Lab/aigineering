"""Signed Candidate operations exposed by the application boundary."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from typing import Protocol as TypingProtocol

from aigineering.adapters.redis_query import QueryProjectionUnavailable
from aigineering.app import runtime_env
from aigineering.app.results import AppResult, Outcome
from aigineering.app.runtime_env import (
    RedisSyncPending,
    verify_durable_candidate_member,
    verify_durable_rejection_member,
)
from aigineering.app.task_ops import (
    CancelPublicationRejected,
    FundedRecoveryPublicationRejected,
    RetryPublicationRejected,
)
from aigineering.core.commitment import CandidateCommitRejected, CandidateCommitter
from aigineering.core.domain import load_genesis
from aigineering.core.funded_recovery import (
    ORIGIN as FUNDED_RECOVERY_ORIGIN,
    PURPOSE as FUNDED_RECOVERY_PURPOSE,
    funded_recovery_contract,
)
from aigineering.core.publication_history import (
    read_effect_types,
    validate_published_member,
)
from aigineering.core.sqlite_store import WorkerBindingConflict
from aigineering.protocol.immutability import deep_thaw
from aigineering.protocol.candidate import (
    ActorKey,
    CandidateClaimBinding,
    CandidateEffect,
    CandidateProposal,
    GenesisManifest,
)
from aigineering.protocol.effect_builders import (
    contract_cancellation_effect,
    contract_declaration_effect,
)
from aigineering.protocol.runtime_record import RuntimeRecord
from aigineering.protocol.signing import Signer
from aigineering.protocol.types import Asset, Contract
from aigineering.protocol.wire import contract_from_dict, contract_to_dict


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


class _FreshPublicationError(ValueError):
    """A typed publication's fresh source-fact predicate failed."""


def publish_candidate(
    store: Any,
    candidate: CandidateProposal,
    *,
    genesis: GenesisManifest | None = None,
    collaboration: Any = None,
    _validate_fresh=None,
) -> AppResult:
    """Admit one signed Candidate and optionally relay its committed facts.

    SQLite remains the authority: the relay is invoked only after the
    ``CandidateCommitter`` returns, and a relay failure reports pending rather
    than inviting callers to sign and submit a replacement Candidate.
    """
    try:
        decision = CandidateCommitter(store, store).commit(
            candidate, genesis, validate_fresh=_validate_fresh
        )
    except CandidateCommitRejected as exc:
        decision = exc.decision
    except _FreshPublicationError:
        return AppResult(
            Outcome.BUSINESS_FAILURE,
            error_code="publication_invalid",
            reason="Candidate publication does not match current source facts",
        )
    except Exception:
        return AppResult(
            Outcome.UNKNOWN_ERROR,
            error_code="result_unknown",
            message="Candidate publication result is unknown",
            identifiers={"candidate_id": candidate.id},
        )

    return _decision_result(decision, collaboration=collaboration)


def submit_candidate(
    store: Any,
    candidate: CandidateProposal,
    *,
    collaboration: Any = None,
    genesis: GenesisManifest | None = None,
) -> AppResult:
    """Submit one signed, claim-bound Worker Candidate through core admission."""
    candidate_id = getattr(candidate, "id", "")
    if not isinstance(candidate, CandidateProposal):
        return AppResult(
            Outcome.BUSINESS_FAILURE,
            error_code="candidate_malformed",
            reason="Worker Candidate is malformed",
        )
    binding = candidate.claim_binding
    if (
        not isinstance(binding, CandidateClaimBinding)
        or not all(
            isinstance(getattr(binding, field, None), str)
            and bool(getattr(binding, field, "").strip())
            for field in ("contract_id", "claim_id", "package_id")
        )
        or type(getattr(binding, "claim_epoch", None)) is not int
        or binding.claim_epoch < 1
        or not binding.package_id.startswith("pkg:")
    ):
        return AppResult(
            Outcome.BUSINESS_FAILURE,
            error_code="claim_binding_required",
            reason="Worker Candidate requires a valid claim binding",
            identifiers={"candidate_id": candidate_id}
            if isinstance(candidate_id, str) and candidate_id
            else {},
        )
    try:
        decision = CandidateCommitter(store, store).commit(candidate, genesis)
    except CandidateCommitRejected as exc:
        decision = exc.decision
        if isinstance(exc.__cause__, WorkerBindingConflict):
            return AppResult(
                Outcome.AUTH_REJECTED,
                error_code="worker_binding_rejected",
                reason="Worker registration or claim binding was rejected",
                identifiers=_decision_identifiers(decision),
            )
    except WorkerBindingConflict:
        return AppResult(
            Outcome.AUTH_REJECTED,
            error_code="worker_binding_rejected",
            reason="Worker registration or claim binding was rejected",
            identifiers={"candidate_id": candidate.id},
        )
    except Exception:
        return AppResult(
            Outcome.UNKNOWN_ERROR,
            error_code="result_unknown",
            message="Worker submission result is unknown",
            identifiers={"candidate_id": candidate.id},
        )

    return _submission_decision_result(decision, candidate, collaboration=collaboration)


def _submission_decision_result(decision, candidate, *, collaboration=None):
    identifiers = _decision_identifiers(decision)
    if not decision.accepted:
        rejection = next(
            (
                record
                for record in decision.runtime_records
                if record.record_type
                in {"candidate.rejected", "candidate.authentication_rejected"}
            ),
            None,
        )
        if rejection is not None:
            identifiers["rejection_id"] = rejection.id
        authenticated_rejection = (
            rejection is not None and rejection.record_type == "candidate.rejected"
        )
        return AppResult(
            Outcome.BUSINESS_FAILURE
            if authenticated_rejection
            else Outcome.AUTH_REJECTED,
            error_code=(
                "candidate_rejected"
                if authenticated_rejection
                else "authentication_rejected"
            ),
            reason=(
                "Worker Candidate was rejected"
                if authenticated_rejection
                else "Worker Candidate authentication was rejected"
            ),
            identifiers=identifiers,
        )

    is_fail = _accepted_failure_method(decision, candidate)
    data = {
        "replayed": bool(decision.replayed),
        "duplicate": bool(decision.replayed),
        "candidate_accepted": True,
        "facts_retained": True,
    }
    if is_fail:
        data["business_method"] = "fail"
    if collaboration is not None:
        try:
            synchronized = collaboration.sync()
        except Exception:
            synchronized = False
            reason = "relay_unavailable"
        else:
            reason = "relay_not_current"
        if synchronized is False:
            return AppResult(
                Outcome.PENDING_RELAY,
                data=data,
                error_code="redis_sync_pending",
                reason=reason,
                identifiers=identifiers,
                relay_pending=True,
            )
    if is_fail:
        return AppResult(
            Outcome.BUSINESS_FAILURE,
            data=data,
            error_code="business_fail",
            reason="Worker reported a business failure",
            identifiers=identifiers,
        )
    return AppResult(
        Outcome.COMMITTED,
        data=data,
        identifiers=identifiers,
    )


def _accepted_failure_method(decision, candidate) -> bool:
    from aigineering.plugins.task_semantics import method_payload

    parent_id = candidate.claim_binding.contract_id
    return any(
        contract.origin == "system"
        and contract.parent_id == parent_id
        and method_payload(contract).get("method") == "fail"
        for contract in decision.contracts
    )


def publish_contract(
    store: Any,
    candidate: CandidateProposal,
    *,
    genesis: GenesisManifest | None = None,
    collaboration: Any = None,
) -> AppResult:
    """Publish exactly one signed Contract declaration."""
    failure = _typed_effect_failure(candidate, ("contract.declare",))
    if failure is not None:
        return failure
    return publish_candidate(
        store, candidate, genesis=genesis, collaboration=collaboration
    )


def publish_asset(
    store: Any,
    candidate: CandidateProposal,
    *,
    genesis: GenesisManifest | None = None,
    collaboration: Any = None,
) -> AppResult:
    """Publish exactly one signed Asset proposal."""
    failure = _typed_effect_failure(candidate, ("asset.propose",))
    if failure is not None:
        return failure
    return publish_candidate(
        store, candidate, genesis=genesis, collaboration=collaboration
    )


def slice_publication_effects(
    store, source, *, slice_name: str, range_spec: str
) -> tuple[tuple[CandidateEffect, CandidateEffect], str]:
    """Compile and verify a slice Asset and its exact source relation."""
    from aigineering.core.asset_versions import (
        create_replacement_claim,
        create_slice_asset,
    )
    from aigineering.core.verification import verify_replacement_claims
    from aigineering.protocol.effect_builders import (
        asset_proposal_effect,
        replacement_claim_effect,
    )

    sliced = create_slice_asset(source, slice_name=slice_name, range_spec=range_spec)
    claim = create_replacement_claim(
        source_asset_id=source.id,
        replacement_asset_id=sliced.id,
        definition_hash=sliced.definition_hash,
        claim_type="slice",
        lineage_id=source.lineage_id or source.id,
        range_spec=range_spec,
    )

    class SliceInputs:
        def get_asset(self, asset_id):
            return sliced if asset_id == sliced.id else store.get_asset(asset_id)

        def __getattr__(self, name):
            return getattr(store, name)

    verification = verify_replacement_claims(SliceInputs(), [claim])
    if verification["fail_count"]:
        raise ValueError("; ".join(verification["results"][0]["issues"]))
    return (
        asset_proposal_effect(sliced),
        replacement_claim_effect(claim, replacement_effect_index=0),
    ), claim.id


def publish_slice(
    store: Any,
    candidate: CandidateProposal,
    *,
    genesis: GenesisManifest | None = None,
    collaboration: Any = None,
) -> AppResult:
    """Publish a signed slice Asset and its exact signed source relation."""
    failure = _typed_effect_failure(candidate, ("asset.propose", "asset.relate"))
    if failure is not None:
        return failure
    fields = _slice_fields(candidate)
    if fields is None:
        return _typed_business_failure(
            "Candidate does not contain a valid slice relation"
        )
    proposed, source_id, range_spec = fields

    def validate_fresh():
        try:
            source = store.get_asset(source_id)
            if source is None:
                raise ValueError("slice source is unavailable")
            expected_origin = (
                f"slice_of:{source.name}:{range_spec}"
                if range_spec
                else f"slice_of:{source.name}"
            )
            if proposed["origin"] != expected_origin:
                raise ValueError("slice origin does not match source and range")
            expected, _claim_id = slice_publication_effects(
                store,
                source,
                slice_name=proposed["name"],
                range_spec=range_spec,
            )
            supplied_effects = tuple(
                (effect.effect_type, effect.atomic_group, deep_thaw(effect.payload))
                for effect in candidate.effects
            )
            expected_effects = tuple(
                (effect.effect_type, effect.atomic_group, deep_thaw(effect.payload))
                for effect in expected
            )
            if supplied_effects != expected_effects:
                raise ValueError("slice effects do not match source derivation")
        except (LookupError, TypeError, ValueError) as exc:
            raise _FreshPublicationError from exc

    return publish_candidate(
        store,
        candidate,
        genesis=genesis,
        collaboration=collaboration,
        _validate_fresh=validate_fresh,
    )


def publish_replacement_claim(
    store: Any,
    candidate: CandidateProposal,
    *,
    genesis: GenesisManifest | None = None,
    collaboration: Any = None,
) -> AppResult:
    """Publish one signed replacement relation after fresh asset validation."""
    failure = _typed_effect_failure(candidate, ("asset.relate",))
    if failure is not None:
        return failure

    def validate_fresh():
        try:
            from aigineering.core.asset_versions import create_replacement_claim
            from aigineering.core.verification import verify_replacement_claims
            from aigineering.protocol.effect_builders import replacement_claim_effect

            effect_payload = candidate.effects[0].payload
            if "replacement_effect_index" in effect_payload:
                raise ValueError("replacement claim cannot use a local Asset reference")
            raw = effect_payload.get("claim")
            if not isinstance(raw, Mapping):
                raise ValueError("asset.relate requires a claim")
            source_id = raw.get("source_asset_id")
            replacement_id = raw.get("replacement_asset_id")
            if not isinstance(source_id, str) or not source_id:
                raise ValueError("replacement claim source is invalid")
            if not isinstance(replacement_id, str) or not replacement_id:
                raise ValueError("replacement claim target is invalid")
            if (
                store.get_asset(source_id) is None
                or store.get_asset(replacement_id) is None
            ):
                raise ValueError("replacement claim assets are unavailable")
            claim = create_replacement_claim(
                source_asset_id=source_id,
                replacement_asset_id=replacement_id,
                definition_hash=raw.get("definition_hash", ""),
                claim_type=raw.get("claim_type", "replacement"),
                lineage_id=raw.get("lineage_id", ""),
                derivation_version=raw.get("derivation_version", ""),
                range_spec=raw.get("range_spec", ""),
            )
            if (
                deep_thaw(effect_payload)
                != deep_thaw(replacement_claim_effect(claim).payload)
                or candidate.effects[0].atomic_group
            ):
                raise ValueError("replacement claim does not match stored assets")
            if claim.claim_type == "slice":
                verification = verify_replacement_claims(store, [claim])
                if verification["fail_count"]:
                    raise ValueError("slice relation is invalid")
        except (LookupError, TypeError, ValueError) as exc:
            raise _FreshPublicationError from exc

    return publish_candidate(
        store,
        candidate,
        genesis=genesis,
        collaboration=collaboration,
        _validate_fresh=validate_fresh,
    )


def claim_package(
    store: Any,
    candidate: CandidateProposal,
    *,
    claim_next: Callable[..., Any] | None = None,
    collaboration: Any = None,
    genesis: GenesisManifest | None = None,
) -> AppResult:
    """Authenticate and atomically claim one disclosure-bound WorkerPackage."""
    if not callable(claim_next):
        raise ValueError("claim_package requires a trusted claim_next composition")
    failure = _typed_effect_failure(candidate, ("worker.claim",))
    if failure is not None:
        return failure
    try:
        from aigineering.core.worker_coordination import (
            authenticate_worker_command,
            parse_worker_command_payload,
        )

        payload = parse_worker_command_payload(candidate, "worker.claim")
    except (TypeError, ValueError):
        return _typed_business_failure("Worker claim command is malformed")
    try:
        if genesis is not None and genesis.id != candidate.domain_id:
            return _worker_auth_rejected()
        authenticate_worker_command(candidate, "worker.claim", store)
    except ValueError:
        return _worker_auth_rejected()
    except Exception:
        return _worker_unknown(candidate.id)

    from aigineering.core.disclosure import DisclosurePolicyError

    try:
        claimed = claim_next(
            store,
            worker_id=payload["worker_id"],
            contract_id=payload["contract_id"],
            lease_seconds=payload["lease_seconds"],
            claim_candidate=candidate,
        )
    except DisclosurePolicyError:
        return _worker_business_failure("disclosure_policy_rejected")
    except ValueError:
        # The runtime repeats authentication at the writer. Distinguish an
        # identity/registration change from a current business-side no-claim.
        try:
            authenticate_worker_command(candidate, "worker.claim", store)
        except ValueError:
            return _worker_auth_rejected()
        except Exception:
            return _worker_unknown(candidate.id)
        return _worker_business_failure("no_eligible_contract")
    except Exception:
        return _worker_unknown(candidate.id)

    if claimed is None:
        return _worker_business_failure("no_eligible_contract")
    if claimed.command_ids is None:
        return _worker_unknown(candidate.id)
    identifiers = {
        "candidate_id": claimed.command_ids.candidate_id,
        "receipt_id": claimed.command_ids.receipt_id,
        "operation_record_id": claimed.command_ids.operation_record_id,
        "claim_id": claimed.package.claim_id,
        "contract_ids": [claimed.package.contract_id],
    }
    return _worker_command_result(
        identifiers, _worker_package_data(claimed), collaboration=collaboration
    )


def renew_claim(
    store: Any,
    candidate: CandidateProposal,
    *,
    claim_id: str | None = None,
    collaboration: Any = None,
    genesis: GenesisManifest | None = None,
) -> AppResult:
    """Renew a signed Worker claim through Store's epoch-fenced transaction."""
    failure = _typed_effect_failure(candidate, ("worker.claim.renew",))
    if failure is not None:
        return failure
    try:
        from aigineering.core.worker_coordination import (
            authenticate_worker_command,
            parse_worker_command_payload,
        )

        payload = parse_worker_command_payload(candidate, "worker.claim.renew")
    except (TypeError, ValueError):
        return _typed_business_failure("Worker renewal command is malformed")
    signed_claim_id = payload["claim_id"]
    try:
        if genesis is not None and genesis.id != candidate.domain_id:
            return _worker_auth_rejected()
        command = authenticate_worker_command(candidate, "worker.claim.renew", store)
    except ValueError:
        return _worker_auth_rejected()
    except Exception:
        return _worker_unknown(candidate.id)
    if claim_id is not None and (
        not isinstance(claim_id, str)
        or not claim_id.strip()
        or claim_id != signed_claim_id
    ):
        return _worker_business_failure("claim_id_mismatch")

    try:
        renewed = store.renew_claim(
            signed_claim_id,
            payload["claim_epoch"],
            payload["worker_id"],
            lease_seconds=payload["lease_seconds"],
            runtime_records=command.runtime_records,
            claim_candidate=command.candidate,
        )
    except ValueError:
        try:
            authenticate_worker_command(candidate, "worker.claim.renew", store)
        except ValueError:
            return _worker_auth_rejected()
        except Exception:
            return _worker_unknown(candidate.id)
        return _worker_business_failure("claim_renewal_rejected")
    except Exception:
        return _worker_unknown(candidate.id)
    if renewed is None:
        return _worker_business_failure("claim_renewal_rejected")

    identifiers = {
        "candidate_id": command.identifiers.candidate_id,
        "receipt_id": command.identifiers.receipt_id,
        "operation_record_id": command.identifiers.operation_record_id,
        "claim_id": signed_claim_id,
        "contract_ids": [renewed["contract_id"]],
    }
    data = {
        "claim_id": signed_claim_id,
        "claim_epoch": payload["claim_epoch"],
        "lease_until": renewed["lease_until"],
        "contract_id": renewed["contract_id"],
    }
    return _worker_command_result(identifiers, data, collaboration=collaboration)


def _typed_effect_failure(
    candidate: CandidateProposal, expected: tuple[str, ...]
) -> AppResult | None:
    if not isinstance(candidate, CandidateProposal):
        return _typed_business_failure("a signed CandidateProposal is required")
    if tuple(effect.effect_type for effect in candidate.effects) != expected:
        return _typed_business_failure("Candidate effects do not match this operation")
    return None


def _typed_business_failure(reason: str) -> AppResult:
    return AppResult(
        Outcome.BUSINESS_FAILURE,
        error_code="invalid_effects",
        reason=reason,
    )


def _slice_fields(candidate: CandidateProposal):
    proposed = candidate.effects[0].payload.get("asset")
    relation_payload = candidate.effects[1].payload
    relation = relation_payload.get("claim")
    if (
        not isinstance(proposed, Mapping)
        or not isinstance(proposed.get("name"), str)
        or not proposed["name"]
        or not isinstance(proposed.get("origin"), str)
        or not isinstance(relation, Mapping)
        or relation.get("claim_type") != "slice"
        or "replacement_asset_id" in relation
        or type(relation_payload.get("replacement_effect_index")) is not int
        or relation_payload["replacement_effect_index"] != 0
        or not isinstance(relation.get("source_asset_id"), str)
        or not relation["source_asset_id"]
        or not isinstance(relation.get("range_spec"), str)
    ):
        return None
    return proposed, relation["source_asset_id"], relation["range_spec"]


def _worker_package_data(claimed) -> dict[str, Any]:
    import json

    from aigineering.core.disclosure import redact_for_disclosure
    from aigineering.protocol.wire import asset_to_dict

    package_data = json.loads(claimed.package.to_json())
    package_data["disclosed_assets"] = [
        asset_to_dict(redact_for_disclosure(asset))
        for asset in claimed.disclosed_assets
    ]
    package_data["method_context_assets"] = [
        asset_to_dict(redact_for_disclosure(asset))
        for asset in claimed.method_context_assets
    ]
    return package_data


def _worker_command_result(identifiers, data, *, collaboration=None) -> AppResult:
    if collaboration is not None:
        try:
            synchronized = collaboration.sync()
            reason = "relay_not_current"
        except QueryProjectionUnavailable:
            synchronized = False
            reason = "relay_unavailable"
        except Exception:
            synchronized = False
            reason = "relay_unavailable"
        if synchronized is False:
            return AppResult(
                Outcome.PENDING_RELAY,
                data=data,
                error_code="redis_sync_pending",
                reason=reason,
                identifiers=identifiers,
                relay_pending=True,
            )
    return AppResult(Outcome.COMMITTED, data=data, identifiers=identifiers)


def _worker_auth_rejected() -> AppResult:
    return AppResult(
        Outcome.AUTH_REJECTED,
        error_code="authentication_rejected",
        reason="Worker command authentication or authorization was rejected",
    )


def _worker_business_failure(error_code: str) -> AppResult:
    return AppResult(
        Outcome.BUSINESS_FAILURE,
        error_code=error_code,
        reason="Worker coordination request was rejected",
    )


def _worker_unknown(candidate_id: str) -> AppResult:
    return AppResult(
        Outcome.UNKNOWN_ERROR,
        error_code="result_unknown",
        message="Worker coordination result is unknown",
        identifiers={"candidate_id": candidate_id},
    )


def retry_task(
    store: Any,
    contract_id: str,
    candidate: CandidateProposal,
    *,
    genesis: GenesisManifest | None = None,
    collaboration: Any = None,
) -> AppResult:
    """Publish a canonical signed retry successor for one published Contract."""
    if not isinstance(contract_id, str) or not contract_id.strip():
        return AppResult(
            Outcome.BUSINESS_FAILURE,
            error_code="invalid_request",
            reason="contract_id must be a non-empty string",
        )
    failure = _typed_effect_failure(candidate, ("contract.declare",))
    if failure is not None:
        return failure
    if (
        candidate.claim_binding is not None
        or candidate.effects[0].atomic_group
        or candidate.metadata.get("purpose") == "operator-funded-recovery"
    ):
        return _typed_business_failure(
            "Retry Candidate must be a standalone contract.declare action"
        )
    if tuple(candidate.causal_parents) != (contract_id,):
        return AppResult(
            Outcome.BUSINESS_FAILURE,
            error_code="invalid_retry_relation",
            reason="Retry Candidate must name exactly the target source Contract",
            identifiers={"candidate_id": candidate.id},
        )

    def validate_fresh() -> None:
        from aigineering.plugins.task_semantics import retry_contract

        try:
            effective_genesis = genesis if genesis is not None else load_genesis(store)
            source = store.get_contract(contract_id)
            if source is None:
                raise ValueError("retry source Contract is unavailable")
            _verify_contract_publication(store, source, domain_id=effective_genesis.id)
            effect_payload = candidate.effects[0].payload
            if not isinstance(effect_payload, Mapping) or set(effect_payload) != {
                "contract"
            }:
                raise ValueError("retry declaration payload is not canonical")
            declared = effect_payload.get("contract")
            if not isinstance(declared, Mapping):
                raise ValueError("retry declaration Contract is malformed")
            target = contract_from_dict(declared)
            expected = retry_contract(source)
            expected_fields = deep_thaw(contract_to_dict(expected))
            if (
                target.origin != "retry"
                or expected.id != target.id
                or deep_thaw(declared) != expected_fields
                or deep_thaw(contract_to_dict(target)) != expected_fields
            ):
                raise ValueError("retry Contract differs from canonical successor")
            if store.get_contract(expected.id) is not None or store.read_task_facts(
                expected.id, ("contract.declared",)
            ):
                raise ValueError("retry successor Contract already exists")
        except (
            LookupError,
            TypeError,
            ValueError,
            RuntimeError,
            AttributeError,
        ) as exc:
            raise _FreshPublicationError from exc

    try:
        decision = CandidateCommitter(store, store).commit(
            candidate, genesis, validate_fresh=validate_fresh
        )
    except CandidateCommitRejected as exc:
        decision = exc.decision
    except _FreshPublicationError:
        return AppResult(
            Outcome.BUSINESS_FAILURE,
            error_code="invalid_retry_relation",
            reason="Retry Candidate does not match current source Contract",
            identifiers={"candidate_id": candidate.id},
        )
    except Exception:
        return AppResult(
            Outcome.UNKNOWN_ERROR,
            error_code="result_unknown",
            message="Retry publication result is unknown",
            identifiers={"candidate_id": candidate.id},
        )

    if not decision.accepted:
        return _decision_result(
            decision,
            collaboration=collaboration,
            classify_capability_rejection_as_auth=True,
        )

    try:
        with store.read_snapshot():
            effective_genesis = genesis if genesis is not None else load_genesis(store)
            revision = store.get_runtime_revision()
            try:
                data, identifiers = _verify_retry_witness(
                    store,
                    contract_id,
                    decision.candidate_id,
                    domain_id=effective_genesis.id,
                    replayed=bool(decision.replayed),
                )
            except (LookupError, TypeError, ValueError, RuntimeError, AttributeError):
                return AppResult(
                    Outcome.BUSINESS_FAILURE,
                    data={"candidate_accepted": True, "facts_retained": True},
                    error_code="retry_relation_invalid",
                    reason=(
                        "Committed Candidate does not prove the requested retry relation"
                    ),
                    revision=revision,
                    identifiers=_decision_identifiers(decision),
                )
    except Exception:
        return AppResult(
            Outcome.UNKNOWN_ERROR,
            error_code="result_unknown",
            message="Retry publication result is unknown",
            identifiers=_decision_identifiers(decision),
        )

    return _relay_committed_result(
        data,
        identifiers,
        revision=revision,
        collaboration=collaboration,
    )


def _verify_contract_publication(
    store: Any, contract: Contract, *, domain_id: str
) -> tuple[RuntimeRecord, RuntimeRecord, RuntimeRecord]:
    declarations = tuple(
        record
        for record in store.read_task_facts(contract.id, ("contract.declared",))
        if record.record_type == "contract.declared"
    )
    if len(declarations) != 1:
        raise ValueError("Contract declaration is missing or ambiguous")
    declaration = declarations[0]
    if deep_thaw(declaration.payload.get("contract")) != deep_thaw(
        contract_to_dict(contract)
    ):
        raise ValueError("Contract declaration differs from materialized Contract")
    source_candidate = declaration.payload.get("candidate_id")
    if not isinstance(source_candidate, str) or not source_candidate:
        raise ValueError("Contract declaration lacks Candidate identity")
    history = store.read_candidate_publication(source_candidate)
    receipt, head = validate_published_member(
        history,
        declaration,
        expected_candidate=source_candidate,
        domain_id=domain_id,
    )
    return declaration, receipt, head


def _verify_retry_target_publication(
    store: Any,
    source: Contract,
    candidate_id: str,
    *,
    domain_id: str,
) -> tuple[Contract, RuntimeRecord, RuntimeRecord, RuntimeRecord]:
    from aigineering.plugins.task_semantics import retry_contract

    expected = retry_contract(source)
    expected_fields = deep_thaw(contract_to_dict(expected))
    target_history = store.read_candidate_publication(candidate_id)
    target_decls = tuple(
        record
        for record in target_history
        if record.record_type == "contract.declared"
        and record.payload.get("candidate_id") == candidate_id
    )
    if len(target_decls) != 1:
        raise ValueError("retry target declaration is missing or ambiguous")
    target_decl = target_decls[0]
    if deep_thaw(target_decl.payload.get("contract")) != expected_fields:
        raise ValueError("retry target declaration differs from canonical successor")
    target_receipt, target_head = validate_published_member(
        target_history,
        target_decl,
        expected_candidate=candidate_id,
        domain_id=domain_id,
    )
    if read_effect_types(target_receipt.payload) != ("contract.declare",):
        raise ValueError("retry publication receipt has unexpected effects")
    if tuple(target_receipt.causal_parents) != (source.id,):
        raise ValueError("retry publication receipt source differs from request")
    target = store.get_contract(expected.id)
    if target is None or deep_thaw(contract_to_dict(target)) != expected_fields:
        raise ValueError("retry target Contract is missing or differs from canonical")
    return target, target_decl, target_receipt, target_head


def _verify_retry_witness(
    store: Any,
    source_contract_id: str,
    candidate_id: str,
    *,
    domain_id: str,
    replayed: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    source = store.get_contract(source_contract_id)
    if source is None:
        raise ValueError("retry source Contract is missing")
    source_decl, source_receipt, source_head = _verify_contract_publication(
        store, source, domain_id=domain_id
    )
    target, target_decl, target_receipt, target_head = _verify_retry_target_publication(
        store, source, candidate_id, domain_id=domain_id
    )
    identifiers = {
        "candidate_id": candidate_id,
        "receipt_id": target_receipt.id,
        "head_id": target_head.id,
        "contract_ids": [source.id, target.id],
    }
    data = {
        "original_contract_id": source.id,
        "retry_contract_id": target.id,
        "budget": target.budget,
        "replayed": replayed,
        "witness": {
            "source_contract_id": source.id,
            "target_contract_id": target.id,
            "source_declaration_id": source_decl.id,
            "source_receipt_id": source_receipt.id,
            "source_head_id": source_head.id,
            "target_declaration_id": target_decl.id,
            "target_receipt_id": target_receipt.id,
            "target_head_id": target_head.id,
            "candidate_id": candidate_id,
        },
    }
    return data, identifiers


def _relay_committed_result(
    data: Any,
    identifiers: dict[str, Any],
    *,
    revision: int | None = None,
    collaboration: Any = None,
) -> AppResult:
    if collaboration is not None:
        try:
            synchronized = collaboration.sync()
        except Exception:
            synchronized = False
            reason = "relay_unavailable"
        else:
            reason = "relay_not_current"
        if synchronized is False:
            return AppResult(
                Outcome.PENDING_RELAY,
                data=data,
                error_code="redis_sync_pending",
                reason=reason,
                revision=revision,
                identifiers=identifiers,
                relay_pending=True,
            )
    return AppResult(
        Outcome.COMMITTED,
        data=data,
        revision=revision,
        identifiers=identifiers,
    )


_FUNDED_RECOVERY_NAME = re.compile(
    r"funded-recovery-[0-9a-f]{24}-([A-Za-z0-9_-]{1,64})"
)


def fund_recovery(
    store: Any,
    source_contract_id: str,
    candidate: CandidateProposal,
    *,
    genesis: GenesisManifest | None = None,
    collaboration: Any = None,
) -> AppResult:
    """Publish an operator-signed funded root successor for an exhausted source."""
    if not isinstance(source_contract_id, str) or not source_contract_id.strip():
        return AppResult(
            Outcome.BUSINESS_FAILURE,
            error_code="invalid_request",
            reason="source_contract_id must be a non-empty string",
        )
    failure = _typed_effect_failure(candidate, ("contract.declare",))
    if failure is not None:
        return failure
    if (
        candidate.claim_binding is not None
        or candidate.effects[0].atomic_group
        or candidate.metadata.get("purpose") != FUNDED_RECOVERY_PURPOSE
    ):
        return _typed_business_failure(
            "Funded recovery Candidate must be a standalone operator-funded-recovery declaration"
        )
    if tuple(candidate.causal_parents) != (source_contract_id,):
        return AppResult(
            Outcome.BUSINESS_FAILURE,
            error_code="invalid_funded_recovery",
            reason="Funded recovery Candidate must name exactly the source Contract",
            identifiers={"candidate_id": candidate.id},
        )

    try:
        decision = CandidateCommitter(store, store).commit(candidate, genesis)
    except CandidateCommitRejected as exc:
        decision = exc.decision
    except Exception:
        return AppResult(
            Outcome.UNKNOWN_ERROR,
            error_code="result_unknown",
            message="Funded recovery publication result is unknown",
            identifiers={"candidate_id": candidate.id},
        )

    if not decision.accepted:
        return _decision_result(
            decision,
            collaboration=collaboration,
            classify_capability_rejection_as_auth=True,
        )

    try:
        with store.read_snapshot():
            effective_genesis = genesis if genesis is not None else load_genesis(store)
            revision = store.get_runtime_revision()
            try:
                data, identifiers = _verify_funded_recovery_proof(
                    store,
                    source_contract_id,
                    decision.candidate_id,
                    domain_id=effective_genesis.id,
                    replayed=bool(decision.replayed),
                )
            except (LookupError, TypeError, ValueError):
                return AppResult(
                    Outcome.BUSINESS_FAILURE,
                    data={"candidate_accepted": True, "facts_retained": True},
                    error_code="funded_recovery_invalid",
                    reason=(
                        "Committed Candidate does not prove the requested funded recovery"
                    ),
                    revision=revision,
                    identifiers=_decision_identifiers(decision),
                )
    except Exception:
        return AppResult(
            Outcome.UNKNOWN_ERROR,
            error_code="result_unknown",
            message="Funded recovery publication result is unknown",
            identifiers=_decision_identifiers(decision),
        )

    return _relay_committed_result(
        data,
        identifiers,
        revision=revision,
        collaboration=collaboration,
    )


def _verify_funded_recovery_proof(
    store: Any,
    source_contract_id: str,
    candidate_id: str,
    *,
    domain_id: str,
    replayed: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    history = store.read_candidate_publication(candidate_id)
    declarations = tuple(
        row
        for row in history
        if row.record_type == "contract.declared"
        and row.payload.get("candidate_id") == candidate_id
    )
    if len(declarations) != 1:
        raise ValueError("funded recovery declaration is missing or ambiguous")
    declaration = declarations[0]
    declared = declaration.payload.get("contract")
    if not isinstance(declared, Mapping):
        raise ValueError("funded recovery declaration payload is malformed")
    successor = contract_from_dict(declared)
    if (
        successor.origin != FUNDED_RECOVERY_ORIGIN
        or successor.parent_id is not None
        or deep_thaw(declared) != deep_thaw(contract_to_dict(successor))
    ):
        raise ValueError("funded recovery declaration differs from root successor")
    match = _FUNDED_RECOVERY_NAME.fullmatch(successor.name)
    if match is None:
        raise ValueError("funded recovery successor lacks request identity")
    request_id = match.group(1)
    source = store.get_contract(source_contract_id)
    if source is None:
        raise ValueError("funded recovery source Contract is missing")
    expected = funded_recovery_contract(
        source, budget=successor.budget, request_id=request_id
    )
    expected_fields = deep_thaw(contract_to_dict(expected))
    if expected.id != successor.id or deep_thaw(declared) != expected_fields:
        raise ValueError("funded recovery successor differs from canonical derivation")
    receipt, head = validate_published_member(
        history,
        declaration,
        expected_candidate=candidate_id,
        domain_id=domain_id,
    )
    metadata = receipt.payload.get("metadata")
    if (
        not isinstance(metadata, Mapping)
        or metadata.get("purpose") != FUNDED_RECOVERY_PURPOSE
        or read_effect_types(receipt.payload) != ("contract.declare",)
        or tuple(receipt.causal_parents) != (source_contract_id,)
    ):
        raise ValueError("funded recovery receipt differs from request")
    grants = tuple(
        row
        for row in history
        if row.record_type == "allowance.granted"
        and row.payload.get("contract_id") == successor.id
    )
    if len(grants) != 1:
        raise ValueError("funded recovery root grant is missing or ambiguous")
    grant = grants[0]
    validate_published_member(
        history,
        grant,
        expected_candidate=candidate_id,
        expected_receipt=receipt.id,
        expected_head=head.id,
        domain_id=domain_id,
    )
    expected_grant_fields = {
        "amount",
        "contract_id",
        "grant_id",
        "purpose",
        "source_contract_id",
    }
    if (
        set(grant.payload) != expected_grant_fields
        or type(grant.payload.get("amount")) is not int
        or grant.payload.get("amount") != successor.budget
        or grant.payload.get("grant_id") != f"grant:{successor.id}"
        or grant.payload.get("purpose") != "root"
        or grant.payload.get("source_contract_id") != ""
        or tuple(grant.causal_parents) != (receipt.id,)
    ):
        raise ValueError("funded recovery grant proof differs from request")
    materialized = store.get_contract(successor.id)
    if materialized is None or deep_thaw(contract_to_dict(materialized)) != deep_thaw(
        contract_to_dict(successor)
    ):
        raise ValueError("funded recovery successor is missing or inconsistent")
    identifiers = {
        "candidate_id": candidate_id,
        "receipt_id": receipt.id,
        "head_id": head.id,
        "declaration_id": declaration.id,
        "grant_id": grant.id,
        "contract_ids": [source_contract_id, successor.id],
    }
    data = {
        "source_contract_id": source_contract_id,
        "successor_contract_id": successor.id,
        "budget": successor.budget,
        "request_id": request_id,
        "candidate_id": candidate_id,
        "receipt_id": receipt.id,
        "declaration_id": declaration.id,
        "grant_id": grant.id,
        "head_id": head.id,
        "replayed": replayed,
    }
    return data, identifiers


def _normalize_cancel_request(
    contract_id: str, reason: str, idempotency_key: str | None
) -> tuple[str, str]:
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
    return normalized_reason, key


def _run_local_publication(
    store: Any,
    invoke: Callable[[], Any],
    *,
    rejected_exc: type[ValueError],
    on_accepted: Callable[[Any], tuple[dict, int]],
    on_rejected: Callable[[Any], tuple[dict, int]],
    attach_accepted_flag: bool = True,
) -> tuple[dict, int]:
    """Shared commit / rejection / relay-pending lifecycle for local task ops."""
    try:
        decision = invoke()
    except CandidateCommitRejected as exc:
        data, revision = on_rejected(exc.decision)
        try:
            runtime_env.sync_runtime(store, decision=exc.decision)
        except RedisSyncPending as pending:
            pending.decision = exc.decision
            pending.data = data
            pending.revision = revision
            if attach_accepted_flag:
                pending.accepted = False
            raise
        raise rejected_exc(data, revision) from exc
    except RedisSyncPending as pending:
        decision = pending.decision
        if decision is None:
            raise
        if decision.accepted is True:
            data, revision = on_accepted(decision)
            pending.data = data
            pending.revision = revision
            if attach_accepted_flag:
                pending.accepted = True
        elif decision.accepted is False:
            data, revision = on_rejected(decision)
            pending.data = data
            pending.revision = revision
            if attach_accepted_flag:
                pending.accepted = False
        raise
    if not decision.accepted:
        data, revision = on_rejected(decision)
        raise rejected_exc(data, revision)
    return on_accepted(decision)


def run_retry_task_operation(
    store: Any,
    contract_id: str,
    *,
    frozen_contract: Contract | None = None,
    commit_effect: Callable[..., Any],
):
    """Publish a deterministic retry reusing canonical witness verification."""
    if frozen_contract is None:
        original = store.get_contract(contract_id)
        if original is None:
            raise LookupError(f"Contract '{contract_id}' not found")
    else:
        if frozen_contract.id != contract_id:
            raise ValueError("frozen contract ID does not match target contract_id")
        original = frozen_contract
    from aigineering.plugins.task_semantics import retry_contract

    proposed = retry_contract(original)
    key = f"retry:{original.id}:{proposed.id}"
    effect = contract_declaration_effect(proposed)

    def on_accepted(decision) -> tuple[dict, int]:
        if not decision.accepted:
            raise RuntimeError("retry Candidate did not accept its declaration")
        domain_id = load_genesis(store).id
        if frozen_contract is None:
            verified, _identifiers = _verify_retry_witness(
                store,
                original.id,
                decision.candidate_id,
                domain_id=domain_id,
                replayed=bool(decision.replayed),
            )
            decl_id = verified["witness"]["target_declaration_id"]
        else:
            _target, target_decl, _receipt, _head = _verify_retry_target_publication(
                store,
                original,
                decision.candidate_id,
                domain_id=domain_id,
            )
            decl_id = target_decl.id
        decl_revision = getattr(store, "get_contract_declaration_revision", None)
        record_revision = (
            decl_revision(proposed.id) if callable(decl_revision) else None
        )
        if record_revision is None:
            record_revision = next(
                (
                    revision
                    for revision, record in store.scan_runtime_records(
                        record_type="contract.declared"
                    )
                    if record.id == decl_id
                ),
                None,
            )
        if record_revision is None:
            raise RuntimeError("durable retry declaration has no Store revision")
        return (
            {
                "original_contract_id": original.id,
                "retry_contract_id": proposed.id,
                "budget": proposed.budget,
                "status": "declared",
                "record_id": decl_id,
                "record_revision": record_revision,
                "candidate_id": decision.candidate_id,
                "idempotency_key": key,
                "fact_ids": [decl_id],
            },
            store.get_runtime_revision(),
        )

    def on_rejected(decision) -> tuple[dict, int]:
        rejection = verify_durable_rejection_member(store, decision)
        return (
            {
                "rejection_fact_id": rejection.id,
                "fact_ids": [rejection.id],
                "idempotency_key": key,
            },
            store.get_runtime_revision(),
        )

    data, revision = _run_local_publication(
        store,
        lambda: commit_effect(
            store,
            effect,
            idempotency_key=key,
            causal_parents=(original.id,),
        ),
        rejected_exc=RetryPublicationRejected,
        on_accepted=on_accepted,
        on_rejected=on_rejected,
    )
    return original, proposed, data, revision


def run_funded_recovery_operation(
    store: Any,
    source_contract_id: str,
    *,
    budget: int,
    request_id: str,
    commit_effect: Callable[..., Any],
) -> tuple[dict, int]:
    """Publish one signed funded successor reusing canonical proof verification."""
    source = store.get_contract(source_contract_id)
    if source is None:
        raise LookupError(f"Contract '{source_contract_id}' not found")
    proposed = funded_recovery_contract(source, budget=budget, request_id=request_id)
    key = f"funded-recovery:{source.id}:{request_id}"

    def on_accepted(decision) -> tuple[dict, int]:
        if not decision.accepted:
            raise RuntimeError(
                "funded recovery Candidate did not accept its declaration"
            )
        domain_id = load_genesis(store).id
        verified, _identifiers = _verify_funded_recovery_proof(
            store,
            source.id,
            decision.candidate_id,
            domain_id=domain_id,
            replayed=bool(decision.replayed),
        )
        record_revision = store.get_contract_declaration_revision(proposed.id)
        if record_revision is None:
            raise RuntimeError("funded recovery declaration has no Store revision")
        verified.pop("replayed", None)
        return {"accepted": True, **verified}, record_revision

    def on_rejected(decision) -> tuple[dict, int]:
        rejection = verify_durable_rejection_member(store, decision)
        return (
            {
                "accepted": False,
                "idempotency_key": key,
                "candidate_id": decision.candidate_id,
                "rejection_id": rejection.id,
                "rejection_reason": str(
                    rejection.payload.get("reason", "Candidate rejected")
                ),
            },
            store.get_runtime_revision(),
        )

    return _run_local_publication(
        store,
        lambda: commit_effect(
            store,
            contract_declaration_effect(proposed),
            idempotency_key=key,
            causal_parents=(source.id,),
            purpose=FUNDED_RECOVERY_PURPOSE,
        ),
        rejected_exc=FundedRecoveryPublicationRejected,
        on_accepted=on_accepted,
        on_rejected=on_rejected,
    )


def _cancel_accepted_result(store, decision, contract, key: str, reason: str) -> dict:
    from aigineering.task_views import project_task_status

    members = tuple(
        record
        for record in decision.runtime_records
        if record.record_type == "lifecycle.terminal"
        and record.payload.get("contract_id") == contract.id
        and record.payload.get("terminal") == "cancelled"
    )
    if len(members) != 1:
        raise RuntimeError("accepted cancellation has no unique terminal fact")
    durable = verify_durable_candidate_member(store, decision, members[0])
    return {
        "contract_id": contract.id,
        "status": project_task_status(contract, store)["status"],
        "accepted": True,
        "reason": reason,
        "record_id": durable.id,
        "candidate_id": decision.candidate_id,
        "idempotency_key": key,
        "fact_ids": [durable.id],
    }


def _cancel_rejection_result(
    store, decision, contract_id: str, key: str, reason: str
) -> dict:
    durable = verify_durable_rejection_member(store, decision)
    data = {
        "contract_id": contract_id,
        "accepted": False,
        "reason": reason,
        "idempotency_key": key,
        "fact_ids": [durable.id],
        "rejection_record_id": durable.id,
        "rejection_reason": str(durable.payload.get("reason", "Candidate rejected")),
    }
    if durable.record_type == "candidate.authentication_rejected":
        data["claimed_candidate_id"] = str(
            durable.payload.get("claimed_candidate_id", "")
        )
    else:
        data["candidate_id"] = decision.candidate_id
    return data


def run_task_cancel_operation(
    store: Any,
    contract_id: str,
    reason: str,
    *,
    idempotency_key: str | None = None,
    commit_effects: Callable[..., Any],
) -> tuple[dict, int]:
    """Publish one cancellation through the shared local publication lifecycle."""
    normalized_reason, key = _normalize_cancel_request(
        contract_id, reason, idempotency_key
    )
    contract = store.get_contract(contract_id)
    if contract is None:
        raise LookupError(f"Contract {contract_id!r} does not exist")

    runtime_env.sync_runtime(store)
    return _run_local_publication(
        store,
        lambda: commit_effects(
            store,
            (contract_cancellation_effect(contract_id, normalized_reason),),
            idempotency_key=key,
            causal_parents=(contract_id,),
        ),
        rejected_exc=CancelPublicationRejected,
        on_accepted=lambda decision: (
            _cancel_accepted_result(store, decision, contract, key, normalized_reason),
            store.get_runtime_revision(),
        ),
        on_rejected=lambda decision: (
            _cancel_rejection_result(
                store, decision, contract_id, key, normalized_reason
            ),
            store.get_runtime_revision(),
        ),
        attach_accepted_flag=False,
    )


def cancel_task(
    publisher: CancellationPublisher,
    contract_id: str,
    reason: str,
    *,
    idempotency_key: str | None = None,
    collaboration: Any = None,
) -> AppResult:
    """Publish one authorized cancellation through the ordinary Candidate path."""
    normalized_reason, key = _normalize_cancel_request(
        contract_id, reason, idempotency_key
    )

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
        unauthorized = rejection_reason.startswith(
            ("actor lacks required capability", "actor lacks required capabilities")
        )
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
        elif record.record_type == "replacement.claimed":
            claim = record.payload.get("claim")
            if isinstance(claim, Mapping) and isinstance(claim.get("id"), str):
                identifiers["claim_id"] = claim["id"]
        elif record.record_type == "lifecycle.terminal":
            identifiers.setdefault("contract_ids", []).append(
                record.payload["contract_id"]
            )
    if decision.assets:
        identifiers["asset_ids"] = [asset.id for asset in decision.assets]
    if decision.contracts:
        identifiers["contract_ids"] = list(
            dict.fromkeys(
                list(identifiers.get("contract_ids", ()))
                + [contract.id for contract in decision.contracts]
            )
        )
    return identifiers
