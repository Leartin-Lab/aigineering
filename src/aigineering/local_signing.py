"""Outer local-key signing adapter for CLI and local scripts.

Private-key loading (``load_actor_signer``) stays strictly outside
``aigineering.app``. All contract validation, result proofs, and durable
member verification delegate directly to ``aigineering.app``.
"""

from __future__ import annotations

from aigineering.app.operations import (
    run_funded_recovery_operation,
    run_retry_task_operation,
    run_task_cancel_operation,
)
from aigineering.app.runtime_env import (
    require_accepted,
    require_collaboration,
    sync_runtime,
    verify_durable_candidate_member,
    verify_durable_rejection_member,
)
from aigineering.app.task_ops import (
    CancelPublicationRejected,
    FundedRecoveryPublicationRejected,
    RetryPublicationRejected,
)
from aigineering.core.candidate_publisher import publish_effects
from aigineering.core.commitment import CommitmentDecision
from aigineering.core.contract_admission import validate_contract_commitment
from aigineering.core.control_plane import bind_contract_label_assets
from aigineering.core.domain import load_genesis
from aigineering.local_identity import load_actor_signer
from aigineering.protocol.candidate import CandidateEffect
from aigineering.protocol.effect_builders import contract_declaration_effect
from aigineering.protocol.types import Contract

__all__ = [
    "CancelPublicationRejected",
    "FundedRecoveryPublicationRejected",
    "RetryPublicationRejected",
    "commit_local_effect",
    "commit_local_effects",
    "funded_recovery_local_result",
    "publish_task_cancel",
    "publish_task_contract",
    "require_accepted",
    "retry_local_task_result",
    "verify_durable_candidate_member",
    "verify_durable_rejection_member",
]


def commit_local_effect(
    store,
    effect: CandidateEffect,
    *,
    idempotency_key: str,
    causal_parents: tuple[str, ...] = (),
    key_path=None,
    purpose: str | None = None,
    validate_fresh=None,
) -> CommitmentDecision:
    return commit_local_effects(
        store,
        (effect,),
        idempotency_key=idempotency_key,
        causal_parents=causal_parents,
        key_path=key_path,
        purpose=purpose,
        validate_fresh=validate_fresh,
    )


def commit_local_effects(
    store,
    effects: tuple[CandidateEffect, ...],
    *,
    idempotency_key: str,
    causal_parents: tuple[str, ...] = (),
    key_path=None,
    purpose: str | None = None,
    validate_fresh=None,
) -> CommitmentDecision:
    require_collaboration()
    genesis = load_genesis(store)
    signer = load_actor_signer(key_path)
    try:
        actor_key = next(
            key
            for key in genesis.root_keys
            if key.public_key == signer.signer_id and not key.revoked
        )
    except StopIteration as exc:
        raise ValueError("local actor key is not authorized by domain Genesis") from exc
    decision = publish_effects(
        store,
        store,
        genesis,
        actor_key,
        signer,
        effects,
        idempotency_key=idempotency_key,
        causal_parents=causal_parents,
        purpose=purpose,
        validate_fresh=validate_fresh,
    )
    sync_runtime(store, decision=decision)
    return decision


def publish_task_contract(
    store,
    contract: Contract,
    *,
    idempotency_key: str | None = None,
    causal_parents: tuple[str, ...] = (),
    freeze_labels: bool = True,
) -> Contract:
    """Freeze label-selected Assets and publish a Contract through a signed Candidate."""
    bound = bind_contract_label_assets(contract, store) if freeze_labels else contract
    validate_contract_commitment(bound)
    require_accepted(
        commit_local_effect(
            store,
            contract_declaration_effect(bound),
            idempotency_key=idempotency_key or f"contract:{bound.id}",
            causal_parents=causal_parents,
        )
    )
    return bound


def funded_recovery_local_result(
    store, source_contract_id: str, *, budget: int, request_id: str
) -> tuple[dict, int]:
    """Publish one operator-signed funded successor through ordinary admission."""
    return run_funded_recovery_operation(
        store,
        source_contract_id,
        budget=budget,
        request_id=request_id,
        commit_effect=commit_local_effect,
    )


def retry_local_task_result(
    store, contract_id: str, *, frozen_contract: Contract | None = None
) -> tuple[dict, int]:
    """Publish a deterministic retry and return the exact signed result view."""
    _original, _proposed, data, revision = run_retry_task_operation(
        store,
        contract_id,
        frozen_contract=frozen_contract,
        commit_effect=commit_local_effect,
    )
    return data, revision


def publish_task_cancel(
    store,
    contract_id: str,
    reason: str,
    *,
    idempotency_key: str | None = None,
) -> tuple[dict, int]:
    """Publish one cancellation through the shared signed Candidate boundary."""
    return run_task_cancel_operation(
        store,
        contract_id,
        reason,
        idempotency_key=idempotency_key,
        commit_effects=commit_local_effects,
    )
