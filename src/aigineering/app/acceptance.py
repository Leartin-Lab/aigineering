"""Read-only, Contract-scoped acceptance and exact Asset provenance proofs."""

from __future__ import annotations

from collections import defaultdict

from aigineering.core.acceptance import (
    validate_asset_publication,
    validate_claim_submission,
    validate_output_producer,
    validate_output_shape,
)
from aigineering.core.ids import acceptance_policy_id
from aigineering.core.output_satisfaction import (
    is_output_role_asset,
    output_asset_meets_conditions,
    selected_output_assets,
)
from aigineering.core.projection_context import EffectProjectionContext
from aigineering.core.publication_history import validate_published_member
from aigineering.protocol.wire import contract_from_dict


class ContractNotFound(LookupError):
    """No Contract with the requested identity exists in this snapshot."""


def _record(store, key):
    row = store.get_runtime_record(key)
    if row is None:
        raise ValueError("missing publication witness")
    return row


def publication_rows(store, member, asset=None):
    """Read the exact action plus the external facts required by its proofs."""
    parent = _record(store, member.causal_parents[0])
    graph = asset is not None and asset.definition_hash.startswith("definition:v1:")
    receipt = _record(store, parent.causal_parents[0]) if graph else parent
    rows = {
        r.id: r
        for r in store.read_candidate_publication(receipt.payload["candidate_id"])
    }
    if graph:
        for row in store.read_asset_graph_sources(
            asset.definition_hash, asset.content_hash
        ):
            if row is None:
                raise ValueError("missing graph source")
            rows[row.id] = row
    if "claim_id" in receipt.payload:
        key = store.get_claim_grant_record_id(receipt.payload["claim_id"])
        for _ in range(3):
            if not key:
                break
            row = _record(store, key)
            rows[key] = row
            key = row.causal_parents[0] if row.causal_parents else None
    return tuple(rows.values())


def execution_claim(store, rows, receipt, head, asset=None, member=None):
    p = receipt.payload
    if "claim_id" not in p:
        if "contract_id" in p:
            raise ValueError("incomplete claim binding")
        return None, None
    contract = store.get_contract(p["contract_id"])
    if contract is None:
        raise ValueError("missing producer contract")
    if asset is not None:
        validate_output_producer(asset, contract, receipt, member)
    return contract, validate_claim_submission(rows, receipt, head)


def asset_production(store, asset):
    """Prove the publishing action without inferring execution from a Definition."""
    (member,) = store.read_asset_commit_facts(asset.id)
    rows = publication_rows(store, member, asset)
    receipt, head, assertion = validate_asset_publication(
        EffectProjectionContext(runtime_records=rows), asset
    )
    if assertion.record_type == "asset.definition-content.asserted":
        witness = assertion.payload["assertion"]
        if witness.get("domain_id") != receipt.payload.get("domain_id"):
            raise ValueError("assertion disagrees with its publication")
    contract, grant = execution_claim(store, rows, receipt, head, asset, assertion)
    return receipt, contract, grant


def _reviews(store, contract, policy_id):
    """Bind reviews and their derived qualification to the same committed head."""
    reviews = defaultdict(list)
    facts = store.read_task_facts(contract.id, ("asset.attested", "output.qualified"))
    heads = {}
    policy = contract.acceptance_policy or {}
    for fact in facts:
        p = fact.payload
        if p["policy_id"] != policy_id or p["contract_id"] != contract.id:
            raise ValueError("inconsistent review policy")
        if fact.record_type != "asset.attested":
            continue
        receipt = store.get_runtime_record(fact.causal_parents[0])
        if receipt is None:
            raise ValueError("missing review receipt")
        publication = store.read_candidate_publication(receipt.payload["candidate_id"])
        receipt, head = validate_published_member(
            publication, fact, allow_additional_causal_parents=True
        )
        if (
            p["verifier_actor_id"] != receipt.payload["actor_id"]
            or p["verifier_key_id"] != receipt.payload["key_id"]
            or p["verdict"] not in ("accepted", "rejected")
            or p["policy_version"] != policy["policy_version"]
            or any(
                tuple(p[key]) != tuple(policy.get(key, ()))
                for key in ("evidence_asset_ids", "rubric_asset_ids")
            )
        ):
            raise ValueError("inconsistent review witness")
        heads[fact.id] = head
        reviews[p["output_name"], p["asset_id"]].append(fact)
    qualified = {}
    for fact in facts:
        if fact.record_type != "output.qualified":
            continue
        p = fact.payload
        key = p["output_name"], p["asset_id"]
        if key in qualified or not any(
            fact.causal_parents == (attestation.id,)
            and fact.id in heads[attestation.id].payload["committed_record_ids"]
            and attestation.payload["verdict"] == "accepted"
            and tuple(p["verifier_actor_ids"])
            == (attestation.payload["verifier_actor_id"],)
            for attestation in reviews[key]
        ):
            raise ValueError("inconsistent qualification witness")
        qualified[key] = fact.id
    return reviews, qualified


def _scope(store, contract, scopes):
    """Follow exact declarations once per snapshot, never a guessed partial root."""
    path = set()
    domain = None
    try:
        while contract.id not in scopes:
            if contract.id in path:
                raise ValueError("cyclic Contract ancestry")
            path.add(contract.id)
            (fact,) = store.read_task_facts(contract.id, ("contract.declared",))
            if contract_from_dict(fact.payload["contract"]) != contract:
                raise ValueError("inconsistent Contract declaration")
            rows = store.read_candidate_publication(fact.payload["candidate_id"])
            receipt, _ = validate_published_member(rows, fact, domain_id=domain)
            domain = receipt.payload["domain_id"]
            if contract.parent_id is None:
                break
            contract = store.get_contract(contract.parent_id)
            if contract is None:
                raise ValueError("missing ancestor")
        scope = scopes.get(contract.id, (domain, contract.id))
        if domain is not None and domain != scope[0]:
            raise ValueError("inconsistent Contract domain")
    except (LookupError, ValueError, TypeError):
        scope = (None, None)
    scopes.update(dict.fromkeys(path, scope))
    return scope


def _source(store, asset, target, scopes, traced):
    """Missing producer evidence must neither qualify nor disqualify an Asset."""
    if traced is not None:
        if asset.id != traced[0].id:
            return {}
        if asset != traced[0]:
            raise ValueError("traced Asset differs from acceptance candidate")
    task_id = root = cross_root = None
    try:
        receipt, producer, _ = traced[1] if traced else asset_production(store, asset)
        domain, publisher = receipt.payload["domain_id"], receipt.payload["actor_id"]
        source = "unclaimed" if producer is None else "claim"
        if producer is not None:
            task_id = producer.id
            producer_domain, root = _scope(store, producer, scopes)
            if producer_domain != domain:
                root = None
            target_domain, target_root = target
            if root and target_root and domain == target_domain:
                cross_root = root != target_root
    except (LookupError, ValueError, TypeError):
        source = "unavailable"
        domain = publisher = task_id = root = cross_root = None
    return {
        "source": source,
        "publisher_actor_id": publisher,
        "producer_domain_id": domain,
        "producer_contract_id": task_id,
        "producer_root_contract_id": root,
        "cross_root": cross_root,
    }


def _candidate(contract, name, asset, reviews, qualification_id, source):
    policy = contract.acceptance_policy or {}
    shape = None
    if name in policy.get("output_shapes", {}):
        try:
            validate_output_shape(policy, name, asset.content)
            shape = True
        except ValueError:
            shape = False
    matches = output_asset_meets_conditions(contract, name, asset)
    eligible = is_output_role_asset(asset, name) and matches

    def actors(verdict):
        return sorted(
            row.payload["verifier_actor_id"]
            for row in reviews
            if row.payload["verdict"] == verdict
        )

    accepted, rejected = actors("accepted"), actors("rejected")
    if asset.signed_by in accepted + rejected:
        raise ValueError("reviewer is the producer")
    if not eligible:
        status = "ineligible"
    elif policy.get("mode") != "independent" or qualification_id:
        status = "satisfied"
    elif rejected and not accepted:
        status = "rejected"
    else:
        status = "pending"
    return {
        "asset_id": asset.id,
        "producer_actor_id": asset.signed_by,
        **source,
        "matches_requirements": matches,
        "eligible": eligible,
        "shape_matches": shape,
        "status": status,
        "qualification_id": qualification_id,
        "attestation_ids": [row.id for row in reviews],
        "accepted_verifier_actor_ids": accepted,
        "rejected_verifier_actor_ids": rejected,
    }


def read_task_acceptance(store, contract_id: str) -> dict:
    """Read the caller's pinned snapshot. Only canonical selection satisfies a slot."""
    return _read_acceptance(store, contract_id)


def _read_acceptance(store, contract_id, *, traced=None):
    contract = store.get_contract(contract_id)
    if contract is None:
        raise ContractNotFound(contract_id)
    policy = contract.acceptance_policy or {}
    policy_id = acceptance_policy_id(policy) if policy else None
    selected = selected_output_assets(contract, store)
    reviews, qualified = _reviews(store, contract, policy_id)
    scopes = {}
    target = _scope(store, contract, scopes)
    outputs = []
    for name in contract.outputs:
        candidates = [
            _candidate(
                contract,
                name,
                asset,
                reviews[name, asset.id],
                qualified.get((name, asset.id)),
                _source(store, asset, target, scopes, traced),
            )
            for asset in store.get_assets_by_name(name)
        ]
        chosen = selected.get(name)
        if chosen:
            if not any(
                item["asset_id"] == chosen.id and item["status"] == "satisfied"
                for item in candidates
            ):
                raise ValueError("missing qualification proof")
            status = "satisfied"
        elif not candidates:
            status = "missing"
        elif any(item["status"] == "pending" for item in candidates):
            status = "pending"
        elif any(item["status"] == "rejected" for item in candidates):
            status = "rejected"
        else:
            status = "ineligible"
        outputs.append(
            {
                "output_name": name,
                "status": status,
                "asset_id": chosen.id if chosen else None,
                "policy_id": policy_id,
                "evidence_asset_ids": list(policy.get("evidence_asset_ids", ())),
                "rubric_asset_ids": list(policy.get("rubric_asset_ids", ())),
                "verifier_capabilities": list(policy.get("verifier_capabilities", ())),
                "candidates": candidates,
                "next_action": None
                if chosen
                else ("review_output" if status == "pending" else "publish_output"),
            }
        )
    return {
        "contract_id": contract.id,
        "domain_id": target[0],
        "root_contract_id": target[1],
        "revision": store.get_runtime_revision(),
        "mode": policy.get("mode", "mechanical"),
        "outputs": outputs,
    }
