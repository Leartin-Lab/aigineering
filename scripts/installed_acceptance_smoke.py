"""Check the base installation from an empty directory through CLI processes."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess


def installed_acceptance_smoke(aig: Path, python: Path, *, cwd: Path, env: dict):
    """Run an explicit local fixture without a Redis client or provider."""
    workspace = cwd / "local acceptance"
    workspace.mkdir()
    local = dict(env)
    local.pop("AIGINEERING_REDIS_URL", None)
    local.pop("AIGINEERING_COLLABORATION", None)
    local["AIG_ACTOR_KEY_FILE"] = str(workspace / "owner.key")
    subprocess.run(
        [
            str(python),
            "-c",
            "import importlib.util,sys; sys.exit(importlib.util.find_spec('redis') is not None)",
        ],
        cwd=workspace,
        env=local,
        check=True,
        timeout=30,
    )

    def invoke(*args, code=0):
        result = subprocess.run(
            [str(aig), "-C", str(workspace), *args, "--json"],
            cwd=cwd,
            env=local,
            text=True,
            capture_output=True,
            timeout=30,
        )
        if result.returncode != code:
            raise RuntimeError(f"Unexpected exit {result.returncode} for {args[0]}")
        return json.loads(result.stdout)

    empty = invoke("task", "board", code=1)
    if empty["error"]["code"] != "workspace_uninitialized" or any(workspace.iterdir()):
        raise RuntimeError(
            "Empty workspace inspection changed the workspace or misdiagnosed it"
        )
    invoke("domain", "init")
    source = invoke("asset", "add", "--name", "samples", "--content", "[12,18,24]")[
        "id"
    ]
    policy = {
        "mode": "independent",
        "policy_version": "sum-v1",
        "verifier_capabilities": ["verify.human"],
        "evidence_asset_ids": [source],
        "output_shapes": {"report": {"total": "number"}},
    }
    task = invoke(
        "task",
        "create",
        "--name",
        "sum",
        "--input",
        "samples",
        "--output",
        "report",
        "--acceptance-policy",
        json.dumps(policy),
    )["contract_id"]
    attempt = invoke(
        "run",
        "--once",
        "--worker",
        "mock",
        "--mock-output",
        "/exec " + json.dumps({"outputs": {"report": '{"total":55}'}}),
        code=1,
    )
    if (
        attempt["submission_status"] != "accepted"
        or "task acceptance" not in attempt["next_step"]
    ):
        raise RuntimeError("Unqualified submission lacks an acceptance handoff")
    read = ("--offline", "task", "acceptance", task)
    pending = invoke(*read)
    (first,) = pending["outputs"][0]["candidates"]
    attest = ("verify", "attest", "--contract", task, "--output", "report", "--asset")
    missing = invoke(*attest, first["asset_id"], code=1)
    if missing["required_evidence_asset_ids"] != [source] or invoke(*read) != pending:
        raise RuntimeError("Missing evidence must leave the exact snapshot unchanged")
    evidence = ("--evidence-asset", source)
    reject = invoke(*attest, first["asset_id"], *evidence, "--verdict", "rejected")
    if reject["qualified"] or invoke(*read)["outputs"][0]["status"] != "rejected":
        raise RuntimeError("Rejected output passed qualification")
    destination = workspace / "result.json"
    export = ("task", "result", task, "--to", destination.name)
    if (
        invoke(*export, code=1)["error"]["code"] != "not_completed"
        or destination.exists()
    ):
        raise RuntimeError("An unmet obligation produced an export")
    corrected = '{"total":54}'
    second = invoke("asset", "add", "--name", "report", "--content", corrected)["id"]
    accept = (*attest, second, *evidence, "--verdict", "accepted")
    receipt = invoke(*accept)
    accepted = invoke(*read)
    if (
        not receipt["qualified"]
        or accepted["outputs"][0]["asset_id"] != second
        or invoke(*accept) != receipt
        or invoke(*read) != accepted
    ):
        raise RuntimeError("Exact acceptance or replay changed after reopen")
    invoke(*export)
    if destination.read_bytes() != corrected.encode():
        raise RuntimeError("Export did not select the qualified version")
    return {
        "base_install": "passed",
        "missing_evidence": "passed",
        "rejection_and_correction": "passed",
        "replay_and_export": "passed",
    }
