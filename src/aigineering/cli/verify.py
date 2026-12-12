"""aig verify and aig readiness commands."""

from __future__ import annotations

import sqlite3

import click

from aigineering.cli._common import (
    _cli_failure,
    _existing_store,
    _output_json,
    _persistent_store,
)
from aigineering.application import persistent_store
from aigineering.cli.task_acceptance import acceptance_command
from aigineering.core.commitment import CandidateCommitRejected
from aigineering.core.sufficiency import check_sufficiency
from aigineering.core.disclosure import disclosure_blocker
from aigineering.core.ids import acceptance_policy_id
from aigineering.core.verification import (
    batch_verify_definition,
    verify_replacement_claims,
)
from aigineering.protocol.effect_builders import asset_attestation_effect
from aigineering.local_identity import ensure_local_plugin_publisher
from aigineering.runtime_services import sync_runtime


@click.group("verify")
def verify() -> None:
    """Verify content hashes and replacement claims."""


@verify.command("attest")
@click.option("--contract", "contract_id", required=True, help="Contract ID.")
@click.option("--output", "output_name", required=True, help="Declared output name.")
@click.option("--asset", "asset_id", required=True, help="Exact Asset ID to attest.")
@click.option(
    "--verdict",
    type=click.Choice(("accepted", "rejected")),
    default="accepted",
    show_default=True,
)
@click.option(
    "--evidence-asset",
    "evidence_asset_ids",
    multiple=True,
    help="Evidence Asset ID (repeatable).",
)
@click.option("--json", "json_output", is_flag=True)
def verify_attest(
    contract_id: str,
    output_name: str,
    asset_id: str,
    verdict: str,
    evidence_asset_ids: tuple[str, ...],
    json_output: bool,
) -> None:
    """Publish a signed independent attestation for one exact output Asset.

    Inspect the frozen evidence IDs with aig task acceptance CONTRACT_ID --json.
    A committed rejection records a review and leaves the output unqualified.
    """
    store = _existing_store()
    try:
        contract = store.get_contract(contract_id)
        if contract is None:
            _cli_failure(
                "contract_not_found",
                "Unknown Contract. Check the ID with 'aig task list'.",
                json_output,
            )
        next_step = acceptance_command(contract.id)
        policy = contract.acceptance_policy
        if policy is None:
            _cli_failure(
                "no_acceptance_policy",
                "Contract has no acceptance policy.",
                json_output,
                next_step=next_step,
            )
        policy_version = str(policy.get("policy_version", ""))
        rubric_asset_ids = tuple(policy.get("rubric_asset_ids", ()))
        required_evidence_ids = tuple(policy.get("evidence_asset_ids", ()))
        if evidence_asset_ids != required_evidence_ids:
            _cli_failure(
                "evidence_mismatch",
                f"Supply --evidence-asset once per required ID in policy order. Inspect `{next_step}`.",
                json_output,
                required_evidence_asset_ids=list(required_evidence_ids),
                next_step=next_step,
            )

        publisher = ensure_local_plugin_publisher(
            store,
            "human.verify.v1",
            ("asset.attest", "verify.human"),
        )
        try:
            decision = publisher.publish(
                (
                    asset_attestation_effect(
                        contract_id,
                        output_name,
                        asset_id,
                        policy_id=acceptance_policy_id(policy),
                        policy_version=policy_version,
                        verdict=verdict,
                        rubric_asset_ids=rubric_asset_ids,
                        evidence_asset_ids=evidence_asset_ids,
                    ),
                ),
                idempotency_key=(
                    f"attest:{contract_id}:{output_name}:{asset_id}:{verdict}:"
                    f"{','.join(evidence_asset_ids)}"
                ),
                causal_parents=(asset_id, *evidence_asset_ids),
            )
        except CandidateCommitRejected as exc:
            decision = exc.decision
        sync_runtime(store, decision=decision)
        if not decision.accepted:
            rejection = next(
                (
                    r.id
                    for r in decision.runtime_records
                    if r.record_type
                    in {"candidate.rejected", "candidate.authentication_rejected"}
                ),
                None,
            )
            _cli_failure(
                "attestation_rejected",
                f"Attestation was not admitted. Check the output, verifier and policy with `{next_step}`.",
                json_output,
                accepted=False,
                rejection_id=rejection,
                next_step=next_step,
            )
    except (LookupError, ValueError, TypeError, sqlite3.Error):
        _cli_failure(
            "attestation_unavailable",
            "Could not verify the local signer or read the frozen acceptance policy.",
            json_output,
        )
    finally:
        store.close()
    records = {record.record_type: record for record in decision.runtime_records}
    attestation = records["asset.attested"]
    qualification = records.get("output.qualified")
    payload = {
        "accepted": decision.accepted,
        "asset_id": asset_id,
        "contract_id": contract_id,
        "output_name": output_name,
        "qualified": qualification is not None,
        "verdict": verdict,
        "candidate_id": decision.candidate_id,
        "attestation_id": attestation.id,
        "verifier_actor_id": attestation.payload["verifier_actor_id"],
        "qualification_id": qualification.id if qualification else None,
        "next_step": next_step,
    }
    if json_output:
        _output_json(payload)
    else:
        click.echo(
            f"Attestation committed: {verdict} {contract_id}/{output_name} -> {asset_id}"
        )
        click.echo(
            f"Verifier: {payload['verifier_actor_id']}  Attestation: {attestation.id}"
        )
        click.echo(f"Inspect acceptance with `{next_step}`.")


@verify.command("hash")
@click.option(
    "--definition-hash",
    "def_hash",
    required=True,
    help="Definition hash (def:<hex>) to verify content hashes for.",
)
@click.option(
    "--json",
    "json_output",
    is_flag=True,
    default=False,
    help="Output machine-readable JSON instead of human-readable text.",
)
def verify_hash(def_hash: str, json_output: bool) -> None:
    """Batch-verify content hashes for all assets under a definition hash."""
    store = _persistent_store()
    result = batch_verify_definition(store, def_hash)

    if json_output:
        _output_json(result)
        return

    click.echo(f"Definition: {def_hash}")
    click.echo(f"  Pass: {result['pass_count']}  Fail: {result['fail_count']}")
    for r in result["results"]:
        status = "✓" if r["valid"] else "✗"
        click.echo(f"  {status} {r['asset_id']}")
        if not r["valid"]:
            if r.get("expected_content_hash") != r.get("content_hash"):
                click.echo(
                    f"    content_hash mismatch: "
                    f"stored={r['content_hash']} expected={r['expected_content_hash']}"
                )
            if r.get("expected_definition_hash") != r.get("definition_hash"):
                click.echo(
                    f"    definition_hash mismatch: "
                    f"stored={r['definition_hash']} expected={r['expected_definition_hash']}"
                )


@verify.command("replacements")
@click.option(
    "--definition-hash",
    "def_hash",
    default=None,
    help="Filter claims by definition hash.",
)
@click.option(
    "--json",
    "json_output",
    is_flag=True,
    default=False,
    help="Output machine-readable JSON instead of human-readable text.",
)
def verify_replacements(def_hash: str | None, json_output: bool) -> None:
    """Verify all replacement claims in the store."""
    store = _persistent_store()

    if def_hash:
        claims = store.get_claims_by_definition(def_hash)
    else:
        claims = []
        seen: set[str] = set()
        for asset in store.get_all_assets():
            for c in store.get_claims_by_definition(asset.definition_hash):
                if c.id not in seen:
                    claims.append(c)
                    seen.add(c.id)
            for c in store.get_claims_for_asset(asset.id):
                if c.id not in seen:
                    claims.append(c)
                    seen.add(c.id)

    if not claims:
        if json_output:
            _output_json({"pass_count": 0, "fail_count": 0, "results": []})
        else:
            click.echo("No replacement claims found in store.")
        return

    result = verify_replacement_claims(store, claims)

    if json_output:
        _output_json(result)
        return

    click.echo(
        f"Replacement claims: {result['pass_count']} pass, {result['fail_count']} fail"
    )
    for r in result["results"]:
        status = "✓" if r["valid"] else "✗"
        click.echo(f"  {status} {r['claim_id'][:32]}... ({r['claim_type']})")
        for issue in r.get("issues", []):
            click.echo(f"    - {issue}")


@click.command("readiness")
@click.option(
    "--contract",
    "contract_id",
    required=True,
    help="Contract ID to check readiness for",
)
@click.option(
    "--json",
    "json_output",
    is_flag=True,
    default=False,
    help="Output machine-readable JSON instead of human-readable text.",
)
def readiness(
    contract_id: str,
    json_output: bool,
) -> None:
    """Check contract readiness and produce a sufficiency report."""
    try:
        store = persistent_store(read_only=True)
    except (OSError, ValueError, sqlite3.Error):
        if json_output:
            _output_json({"ok": False, "error": "store_unavailable"})
        else:
            click.echo(
                "Could not open the task store for inspection (store_unavailable)."
            )
        raise click.exceptions.Exit(1) from None
    with store, store.read_transaction():
        revision = store.get_runtime_revision()
        contract = store.get_contract(contract_id)
        if contract is None:
            if json_output:
                _output_json({"ok": False, "error": "not_found"})
            else:
                click.echo(f"Contract {contract_id!r} does not exist (not_found).")
            raise click.exceptions.Exit(1)

        report = check_sufficiency(contract, store)
        disclosure_reason = (
            None if report["missing_inputs"] else disclosure_blocker(contract, store)
        )
        report["blockers"] = (
            [disclosure_reason] if disclosure_reason is not None else []
        )
        report["revision"] = revision
        if report["blockers"] and report["recommendation"] == "exec":
            report["recommendation"] = "escalate"

    if json_output:
        _output_json(report)
        return

    click.echo(f"Readiness report for contract '{contract.name}' ({contract.id}):")
    click.echo(f"  Recommendation: {report['recommendation']}")
    click.echo(f"  Sufficient:      {report['sufficiency_ok']}")
    click.echo(f"  Revision:        {report['revision']}")
    if report["blockers"]:
        click.echo(f"  Blockers:        {report['blockers']}")
    if report["missing_inputs"]:
        click.echo(f"  Missing inputs:  {report['missing_inputs']}")
    if report["stale_assets"]:
        click.echo(f"  Stale assets:    {report['stale_assets']}")
    if report["version_conflicts"]:
        click.echo("  Version conflicts:")
        for vc in report["version_conflicts"]:
            click.echo(f"    def_hash={vc['definition_hash']} names={vc['names']}")
    if report["trust_gaps"]:
        click.echo(f"  Trust gaps:      {report['trust_gaps']}")
    if report["seal_gaps"]:
        click.echo(f"  Seal gaps:  {report['seal_gaps']}")
