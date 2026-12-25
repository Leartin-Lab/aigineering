"""Exact-snapshot inspection reads with role and disclosure scoping."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from aigineering.app.principals import OperatorPrincipal, WorkerPrincipal
from aigineering.app.reads import (
    ASSET_VERSION_SCAN_PAGE_SIZE,
    AssetReadStore,
    _forbidden,
    _worker_claim_is_current,
)
from aigineering.app.results import AppResult, Outcome
from aigineering.asset_trace import read_asset_trace as _read_asset_trace
from aigineering.core.disclosure import (
    DisclosurePolicyError,
    compute_disclosure,
    validate_disclosure_policy_in_pages,
)
from aigineering.core.domain import load_genesis
from aigineering.task_acceptance import ContractNotFound
from aigineering.task_lineage import TaskLineageError, task_lineage as _task_lineage
from aigineering.task_views import project_task_status as _project_task_status


def read_asset_trace(
    store: AssetReadStore,
    asset_id: str,
    principal: OperatorPrincipal | WorkerPrincipal,
    *,
    contract_id: str | None = None,
) -> AppResult:
    """Read one exact Asset provenance trace within a single SQLite snapshot."""
    with store.read_snapshot():
        genesis = load_genesis(store)
        if isinstance(principal, OperatorPrincipal):
            if principal.domain_id != genesis.id:
                return _forbidden()
            if not isinstance(asset_id, str) or not asset_id.strip():
                return AppResult(
                    Outcome.BUSINESS_FAILURE,
                    error_code="invalid_request",
                    reason="asset_id must be a non-empty string",
                )
            revision = store.get_runtime_revision()
            try:
                trace = dict(
                    _read_asset_trace(store, asset_id, contract_id=contract_id)
                )
            except ContractNotFound:
                return AppResult(
                    Outcome.BUSINESS_FAILURE,
                    error_code="contract_not_found",
                    reason="Contract not found",
                )
            except LookupError:
                return AppResult(
                    Outcome.BUSINESS_FAILURE,
                    error_code="asset_not_found",
                    reason="Asset not found",
                )
            except (TypeError, ValueError):
                return AppResult(
                    Outcome.BUSINESS_FAILURE,
                    error_code="asset_trace_unavailable",
                    reason="Asset trace is unavailable",
                )
            trace.pop("revision", None)
            return AppResult(
                Outcome.COMMITTED,
                data={"trace": trace},
                revision=revision,
            )

        if not isinstance(principal, WorkerPrincipal):
            return _forbidden()
        if (
            not isinstance(asset_id, str)
            or not asset_id.strip()
            or principal.domain_id != genesis.id
            or (contract_id is not None and contract_id != principal.contract_id)
            or not _worker_claim_is_current(store, principal, genesis)
        ):
            return _forbidden()
        contract = store.get_contract(principal.contract_id)
        if contract is None:
            return _forbidden()
        disclosed_assets = _worker_disclosed_assets(store, contract)
        if disclosed_assets is None or asset_id not in disclosed_assets:
            return _forbidden()
        try:
            trace = dict(_read_asset_trace(store, asset_id, contract_id=contract_id))
        except (LookupError, TypeError, ValueError):
            return _forbidden()
        scoped = _scope_trace_to_worker(
            trace,
            contract_id=principal.contract_id,
            disclosed_assets=disclosed_assets,
        )
        return AppResult(Outcome.COMMITTED, data={"trace": scoped})


def read_task_lineage(
    store: AssetReadStore,
    contract_id: str,
    principal: OperatorPrincipal | WorkerPrincipal,
) -> AppResult:
    """Read one exact-snapshot Contract lineage view scoped to the caller."""
    with store.read_snapshot():
        genesis = load_genesis(store)
        if isinstance(principal, OperatorPrincipal):
            if principal.domain_id != genesis.id:
                return _forbidden()
            if not isinstance(contract_id, str) or not contract_id.strip():
                return AppResult(
                    Outcome.BUSINESS_FAILURE,
                    error_code="invalid_request",
                    reason="contract_id must be a non-empty string",
                )
            revision = store.get_runtime_revision()
            try:
                raw = _task_lineage(store, contract_id)
            except TaskLineageError as exc:
                code = (
                    "contract_not_found"
                    if exc.code == "task_not_found"
                    else "lineage_unavailable"
                )
                return AppResult(
                    Outcome.BUSINESS_FAILURE,
                    error_code=code,
                    reason="Task lineage is unavailable",
                )
            except (LookupError, TypeError, ValueError):
                return AppResult(
                    Outcome.BUSINESS_FAILURE,
                    error_code="lineage_unavailable",
                    reason="Task lineage is unavailable",
                )
            data = dict(raw.get("data", {}))
            data.pop("revision", None)
            return AppResult(
                Outcome.COMMITTED,
                data={"lineage": data},
                revision=revision,
            )

        if not isinstance(principal, WorkerPrincipal):
            return _forbidden()
        if (
            not isinstance(contract_id, str)
            or not contract_id.strip()
            or principal.domain_id != genesis.id
            or principal.contract_id != contract_id
            or not _worker_claim_is_current(store, principal, genesis)
        ):
            return _forbidden()
        contract = store.get_contract(principal.contract_id)
        if contract is None:
            return _forbidden()
        disclosed_assets = _worker_disclosed_assets(store, contract)
        if disclosed_assets is None:
            return _forbidden()
        disclosed_ids = frozenset(disclosed_assets)
        try:
            raw = _task_lineage(store, contract_id)
        except (TaskLineageError, LookupError, TypeError, ValueError):
            return _forbidden()
        data = dict(raw.get("data", {}))
        scoped = _scope_lineage_to_worker(
            data, contract_id=principal.contract_id, disclosed_ids=disclosed_ids
        )
        return AppResult(Outcome.COMMITTED, data={"lineage": scoped})


def read_task_views(
    store: AssetReadStore,
    contract_id: str,
    principal: OperatorPrincipal | WorkerPrincipal,
    *,
    check_integrity: bool = False,
) -> AppResult:
    """Read one exact-snapshot Contract status view scoped to the caller."""
    with store.read_snapshot():
        genesis = load_genesis(store)
        if isinstance(principal, OperatorPrincipal):
            if principal.domain_id != genesis.id:
                return _forbidden()
            if not isinstance(contract_id, str) or not contract_id.strip():
                return AppResult(
                    Outcome.BUSINESS_FAILURE,
                    error_code="invalid_request",
                    reason="contract_id must be a non-empty string",
                )
            contract = store.get_contract(contract_id)
            if contract is None:
                return AppResult(
                    Outcome.BUSINESS_FAILURE,
                    error_code="contract_not_found",
                    reason="Contract not found",
                )
            revision = store.get_runtime_revision()
            try:
                view = dict(
                    _project_task_status(contract, store, check_integrity=False)
                )
            except (LookupError, TypeError, ValueError):
                return AppResult(
                    Outcome.BUSINESS_FAILURE,
                    error_code="task_view_unavailable",
                    reason="Task view is unavailable",
                )
            view.pop("revision", None)
        else:
            if not isinstance(principal, WorkerPrincipal):
                return _forbidden()
            if (
                check_integrity
                or not isinstance(contract_id, str)
                or not contract_id.strip()
                or principal.domain_id != genesis.id
                or principal.contract_id != contract_id
                or not _worker_claim_is_current(store, principal, genesis)
            ):
                return _forbidden()
            contract = store.get_contract(principal.contract_id)
            if contract is None:
                return _forbidden()
            disclosed_assets = _worker_disclosed_assets(store, contract)
            if disclosed_assets is None:
                return _forbidden()
            disclosed_ids = frozenset(disclosed_assets)
            try:
                view = dict(
                    _project_task_status(contract, store, check_integrity=False)
                )
            except (LookupError, TypeError, ValueError):
                return _forbidden()
            scoped = _scope_task_view_to_worker(
                view, contract_id=principal.contract_id, disclosed_ids=disclosed_ids
            )
            return AppResult(Outcome.COMMITTED, data={"view": scoped})

    if check_integrity:
        from aigineering.core.integrity import check_store_integrity

        integrity = check_store_integrity(store)
        if store.get_runtime_revision() != revision:
            return AppResult(
                Outcome.BUSINESS_FAILURE,
                error_code="snapshot_changed",
                reason="Store changed while verifying integrity",
            )
        view["integrity"] = integrity
        view["ok"] = bool(view.get("ok")) and bool(integrity.get("consistent"))
    return AppResult(
        Outcome.COMMITTED,
        data={"view": view},
        revision=revision,
    )


def _worker_disclosed_assets(
    store: AssetReadStore, contract: Any
) -> dict[str, Any] | None:
    try:
        revision = store.get_runtime_revision()
        validate_disclosure_policy_in_pages(
            contract,
            store,
            through_revision=revision,
            page_size=ASSET_VERSION_SCAN_PAGE_SIZE,
        )
        return {asset.id: asset for asset in compute_disclosure(contract, store)}
    except (DisclosurePolicyError, LookupError, TypeError, ValueError):
        return None


def _is_sealed_asset(asset: Any) -> bool:
    return (
        asset is None
        or getattr(asset, "disclosure_view", "original") != "original"
        or bool(getattr(asset, "tombstoned", False))
        or not bool(getattr(asset, "promptable", True))
    )


def _scope_trace_to_worker(
    trace: Mapping[str, Any],
    *,
    contract_id: str,
    disclosed_assets: Mapping[str, Any],
) -> dict[str, Any]:
    disclosed_ids = frozenset(disclosed_assets)
    target_asset_id = trace.get("asset_id")
    target_sealed = _is_sealed_asset(disclosed_assets.get(target_asset_id))
    producer = _scope_execution_to_worker(
        trace.get("producer"), contract_id=contract_id, disclosed_ids=disclosed_ids
    )
    slices = [
        {
            "source_asset_id": edge.get("source_asset_id"),
            "replacement_asset_id": edge.get("replacement_asset_id"),
            "range_spec": edge.get("range_spec"),
        }
        for edge in trace.get("slices", ())
        if isinstance(edge, Mapping)
        and edge.get("source_asset_id") in disclosed_ids
        and edge.get("replacement_asset_id") in disclosed_ids
        and not _is_sealed_asset(disclosed_assets.get(edge.get("source_asset_id")))
        and not _is_sealed_asset(disclosed_assets.get(edge.get("replacement_asset_id")))
    ]
    artifact = trace.get("artifact")
    scoped_artifact: dict[str, Any] | None = None
    if isinstance(artifact, Mapping):
        if target_sealed:
            scoped_artifact = {"verification": "unavailable"}
        else:
            parents = artifact.get("parents")
            if isinstance(parents, list) and all(
                parent in disclosed_ids
                and not _is_sealed_asset(disclosed_assets.get(parent))
                for parent in parents
            ):
                scoped_artifact = {
                    "kind": artifact.get("kind"),
                    "parents": list(parents),
                    "verification": artifact.get("verification"),
                }
            else:
                scoped_artifact = {"verification": "unavailable"}

    acceptance = trace.get("acceptance")
    scoped_acceptance: dict[str, Any] | None = None
    if (
        isinstance(acceptance, Mapping)
        and acceptance.get("contract_id") == contract_id
        and acceptance.get("asset_id") in disclosed_ids
    ):
        # Strict allowlist: never expose cross-contract/root/domain IDs or
        # content-derived booleans for sealed assets.
        scoped_acceptance = {
            "contract_id": contract_id,
            "mode": acceptance.get("mode"),
            "asset_id": acceptance.get("asset_id"),
            "selected": bool(acceptance.get("selected")),
            "evidence_asset_ids": [
                item
                for item in acceptance.get("evidence_asset_ids", ())
                if item in disclosed_ids
            ],
            "rubric_asset_ids": [
                item
                for item in acceptance.get("rubric_asset_ids", ())
                if item in disclosed_ids
            ],
            "reviews": [
                {
                    "verdict": review.get("verdict"),
                    "reviewer": _scope_execution_to_worker(
                        review.get("reviewer"),
                        contract_id=contract_id,
                        disclosed_ids=disclosed_ids,
                    ),
                }
                for review in acceptance.get("reviews", ())
                if isinstance(review, Mapping)
            ],
        }
        if not target_sealed:
            scoped_acceptance["status"] = acceptance.get("status")
            scoped_acceptance["shape_matches"] = acceptance.get("shape_matches")
            scoped_acceptance["matches_requirements"] = acceptance.get(
                "matches_requirements"
            )
            scoped_acceptance["eligible"] = acceptance.get("eligible")

    return {
        "asset_id": target_asset_id,
        "name": trace.get("name"),
        "producer": producer,
        "artifact": scoped_artifact,
        "slices": slices,
        "acceptance": scoped_acceptance,
        "semantic_support": trace.get("semantic_support"),
    }


def _scope_execution_to_worker(
    execution: Any, *, contract_id: str, disclosed_ids: frozenset[str]
) -> dict[str, Any] | None:
    if not isinstance(execution, Mapping):
        return None
    same_contract = execution.get("contract_id") == contract_id
    if not same_contract:
        return {
            "contract_id": None,
            "claim_id": None,
            "package_id": None,
            "package_status": "out_of_scope",
            "disclosed_assets": [],
        }
    disclosed = execution.get("disclosed_assets", ())
    return {
        "actor_id": execution.get("actor_id"),
        "candidate_id": execution.get("candidate_id"),
        "contract_id": contract_id,
        "claim_id": execution.get("claim_id"),
        "package_id": execution.get("package_id"),
        "package_status": execution.get("package_status"),
        "disclosed_assets": [
            dict(item)
            for item in disclosed
            if isinstance(item, Mapping) and item.get("asset_id") in disclosed_ids
        ],
    }


def _scope_lineage_to_worker(
    lineage: Mapping[str, Any], *, contract_id: str, disclosed_ids: frozenset[str]
) -> dict[str, Any]:
    cards = []
    for card in lineage.get("contracts", ()):
        if not isinstance(card, Mapping) or card.get("contract_id") != contract_id:
            continue
        scoped_card: dict[str, Any] = {
            "contract_id": contract_id,
            "name": card.get("name"),
            "origin": card.get("origin"),
            "parent_id": None,
        }
        if isinstance(card.get("task"), Mapping):
            scoped_card["task"] = _scope_task_view_to_worker(
                card["task"],
                contract_id=contract_id,
                disclosed_ids=disclosed_ids,
            )
        cards.append(scoped_card)
    # Never return nested revision/watermark, cross-contract diagnostics,
    # other claims' bindings, or global issues to a Worker.
    return {
        "selected_contract_id": contract_id,
        "domain_id": lineage.get("domain_id"),
        "covered_relations": list(lineage.get("covered_relations", ())),
        "contract_ids": [contract_id],
        "contracts": cards,
        "edges": [],
        "source_diagnostics": [],
        "issues": [],
    }


def _scope_task_view_to_worker(
    view: Mapping[str, Any], *, contract_id: str, disclosed_ids: frozenset[str]
) -> dict[str, Any]:
    raw_outputs = view.get("outputs", {})
    outputs = (
        {
            name: asset_id
            for name, asset_id in raw_outputs.items()
            if asset_id in disclosed_ids
        }
        if isinstance(raw_outputs, Mapping)
        else {}
    )
    raw_pending = view.get("qualification_pending_outputs", {})
    pending_outputs = (
        {
            name: asset_id
            for name, asset_id in raw_pending.items()
            if asset_id in disclosed_ids
        }
        if isinstance(raw_pending, Mapping)
        else {}
    )
    failure_details = [
        {
            "contract_id": contract_id,
            "status": item.get("status"),
            "category": item.get("category"),
        }
        for item in view.get("failure_details", ())
        if isinstance(item, Mapping) and item.get("contract_id") == contract_id
    ]
    blockers = [
        blocker
        for blocker in view.get("blockers", ())
        if isinstance(blocker, str) and not blocker.startswith("descendant_")
    ]
    return {
        "contract_id": view.get("contract_id"),
        "name": view.get("name"),
        "status": view.get("status"),
        "terminal": view.get("terminal"),
        "ok": view.get("ok"),
        "outputs_satisfied": view.get("outputs_satisfied"),
        "blockers": blockers,
        "budget_remaining": view.get("budget_remaining"),
        "outputs": outputs,
        "qualification_pending_outputs": pending_outputs,
        "silent_failure_risks": [],
        "rejection_count": 0,
        "rejections": [],
        "recovery_count": 0,
        "recoveries": [],
        "trace_event_count": 0,
        "token_usage": [],
        "failure_details": failure_details,
        "reported_failure_candidates_truncated": False,
        "historical_assignment": None,
        "historical_priority": 0,
        "historical_priority_fact_id": None,
    }
