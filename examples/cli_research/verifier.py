"""Independent arithmetic and evidence checks over the disclosed inputs only."""

import json
import math
import re

from aigineering.agent.worker import WorkerExecutionError
from aigineering.core.input_bindings import input_asset_bindings
from aigineering.core.tool_schema import validate_value
from aigineering.protocol.types import Asset, Candidate, Contract

from .tools import SUMMARY_SCHEMA, VALUES_SCHEMA, summary_digest


def _object(text):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate JSON key")
        return result

    if not isinstance(text, str) or len(text) > 65536:
        raise ValueError("expected bounded JSON text")
    try:
        value = json.loads(text, object_pairs_hook=unique)
    except (ValueError, RecursionError) as exc:
        raise ValueError("invalid JSON") from exc
    if not isinstance(value, dict):
        raise ValueError("expected JSON object")
    return value


def check_measurements(
    sample: Asset, report: Asset, evidence: Asset
) -> dict[str, dict]:
    """Return the checked copies by claimed ID. Only a separate audit can read originals."""
    if any(
        a.tombstoned or not a.promptable or a.disclosure_view != "original"
        for a in (sample, report, evidence)
    ):
        raise ValueError("measurement input unavailable")
    data = _object(sample.content)
    values = data.get("values")
    if (
        data.get("unit") != "C"
        or not isinstance(data.get("dataset"), str)
        or not data["dataset"].strip()
        or not isinstance(data.get("limitations"), list)
        or not data["limitations"]
        or not all(isinstance(v, str) and v.strip() for v in data["limitations"])
    ):
        raise ValueError("invalid temperature sample")
    try:
        validate_value(values, VALUES_SCHEMA)
    except OverflowError as exc:
        raise ValueError("invalid sample number") from exc
    count = len(values)
    total = math.fsum(values)
    mean = total / count
    fahrenheit = mean * 9 / 5 + 32
    digest = summary_digest(count, total, mean)
    results = {
        "summarize_sample": dict(
            success=True, count=count, total_c=total, mean_c=mean, digest=digest
        ),
        "convert_mean": dict(success=True, mean_f=fahrenheit, digest=digest),
    }

    bundle = _object(evidence.content)
    rows = bundle.get("observations")
    if (
        set(bundle) != {"sample_asset_id", "observations"}
        or bundle["sample_asset_id"] != sample.id
        or not isinstance(rows, list)
        or len(rows) != 2
    ):
        raise ValueError("expected two observations for the exact sample")
    copies = {}
    for row, (name, expected) in zip(rows, results.items(), strict=True):
        if not isinstance(row, dict) or set(row) != {"asset_id", "observation"}:
            raise ValueError("invalid observation entry")
        key, obs = row["asset_id"], row["observation"]
        if (
            not isinstance(key, str)
            or not re.fullmatch(r"asset:v1:[0-9a-f]{64}", key)
            or key in {sample.id, report.id, evidence.id}
            or key in copies
        ):
            raise ValueError("invalid or duplicate observation ID")
        if not isinstance(obs, dict):
            raise ValueError("invalid observation")
        result = _object(obs.get("result"))
        if name == "summarize_sample":
            try:
                validate_value(result, SUMMARY_SCHEMA, path=name)
            except (ValueError, OverflowError) as exc:
                raise ValueError(
                    "incomplete or malformed summarize_sample result"
                ) from exc
        validate_value(
            {**obs, "result": result},
            {
                "const": dict(
                    ok=True,
                    tool=name,
                    result=expected,
                    error="",
                    error_type="",
                    retryable=False,
                )
            },
            path=name,
        )
        copies[key] = obs

    expected_report = {
        "dataset": data["dataset"],
        "sample_asset_id": sample.id,
        "count": count,
        "mean_c": mean,
        "mean_f": fahrenheit,
        "observation_asset_ids": list(copies),
        "limitations": data["limitations"],
    }
    validate_value(
        _object(report.content), {"const": expected_report}, path="measurement_report"
    )
    return copies


class VerifierWorker:
    def __init__(self, *, worker_id: str):
        self.worker_id = worker_id

    def invoke(self, contract: Contract, disclosed_assets: list[Asset]) -> Candidate:
        roles = ("sample", "measurement_report", "measurement_evidence")
        try:
            # The verifier is a child of the planning compiler, not of the
            # policy-bearing root. Admission checks this requested target.
            target = _object(contract.description)
            root = target.get("parent_contract_id")
            inputs = [asset for asset in disclosed_assets if asset.name in roles]
            by_name = {asset.name: asset for asset in inputs}
            if (
                sorted(contract.inputs) != sorted(roles)
                or contract.outputs != ("verification_receipt",)
                or set(target) != {"parent_contract_id"}
                or not isinstance(root, str)
                or not re.fullmatch(r"task:v6:[0-9a-f]{64}", root)
                or len(inputs) != len(roles)
            ):
                raise ValueError
            sample, report, evidence = (by_name[name] for name in roles)
            if input_asset_bindings(contract.sensitive_input_policy).get("sample") != (
                sample.id,
            ):
                raise ValueError
        except (KeyError, ValueError) as exc:
            raise WorkerExecutionError(
                "invalid_measurement_binding",
                "Expected a root ID, a frozen sample and unique report and evidence inputs.",
            ) from exc

        receipt = {
            "sample_asset_id": sample.id,
            "report_asset_id": report.id,
            "evidence_asset_id": evidence.id,
            "original_observations_checked": False,
        }
        try:
            receipt["observation_asset_ids"] = list(
                check_measurements(sample, report, evidence)
            )
            receipt["verdict"] = "accepted"
        except ValueError as exc:
            receipt.update(verdict="rejected", reason=str(exc))
        payload = {
            "contract_id": root,
            "output_name": "measurement_report",
            "asset_id": report.id,
            "policy_version": "measurement-research-v2",
            "verdict": receipt["verdict"],
            "evidence_asset_ids": [sample.id],
            "outputs": {"verification_receipt": json.dumps(receipt, sort_keys=True)},
        }
        return Candidate(
            worker_id=self.worker_id, raw_output="/attest " + json.dumps(payload)
        )
