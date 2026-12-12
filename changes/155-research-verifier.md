# 155. Deterministic checks for the measurement report

The [CLI research example](../examples/cli_research/README.md) uses the
`measurement-research-v2` policy and an operator-configured local verifier
under [ADR-024](../docs/adr/ADR-024-local-validation-workers.md). The planner
binds the root target and declares the sample, report and evidence as inputs.
The verifier recomputes values and checks both complete observation copies,
including the total and digest. A discrepancy produces a rejected attestation
and a receipt in the same Candidate. Missing or ambiguous inputs prevent
qualification. The independent policy still binds only the frozen sample.

The receipt records the exact inputs and marks original observation checks
as outstanding. A pair of consistent references alone cannot establish the
existence or provenance of the cited Assets. The verifier reads only its
disclosed inputs. Existing policies, historical runs and runtime admission
rules are unchanged.

The configured-run regression tests cover reopen and export, recovery from
a tool schema failure and rejection after omission of the copied total.
