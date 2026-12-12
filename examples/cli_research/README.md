# CLI research through ordinary runtime tasks

This example analyzes a small synthetic temperature sample using a model-planned
task tree, two deterministic tools and a local algorithmic verifier. It
publishes a Skill, an input Asset, one root Contract and Worker configuration.
The runtime controls planning, continuations and recovery.

Use a fresh workspace for the `measurement-research-v2` policy. Earlier runs
retain their original policy and require the corresponding Worker configuration
to resume. Install Aigineering and make the checkout importable so Fleet can
load the explicitly configured tool and verifier adapters.

```bash
export AIGINEERING_CHECKOUT=/path/to/aigineering
export PYTHONPATH="$AIGINEERING_CHECKOUT${PYTHONPATH:+:$PYTHONPATH}"
# For source execution, also put "$AIGINEERING_CHECKOUT/src" on PYTHONPATH.
export AIGINEERING_API_KEY=your-test-key
mkdir -p /path/to/empty-workspace
aig -C /path/to/empty-workspace run \
  --config "$AIGINEERING_CHECKOUT/examples/cli_research/run.toml" \
  --wait-timeout 300 --json
```

The checked-in planner and researcher profiles use `deepseek-flash`. The planner
uses strict JSON actions with thinking disabled. The researcher uses scoped
native tools with thinking enabled. Set provider credentials through the
environment. The root's 32 units bound causal work. Token usage and billing
are separate and may be unknown.

## What the verifier checks

The [local verifier](verifier.py) takes the frozen sample, one report and one
evidence Asset. It recomputes both means, count, total and digest, compares
the complete observation copies, and checks the two distinct IDs against
the report in tool order. A missing `total_c` rejects even a numerically
correct report. A missing or ambiguous input prevents a positive decision.
The verifier sends a verdict and a `verification_receipt` in one signed action.
Only an accepted attestation under the root policy can qualify this report.

The policy binds the sample as evidence. The receipt identifies the report
and evidence bundle that the verifier read. The bundle contains copies.
Their IDs grant no access to the original tool Assets. The verifier marks
`original_observations_checked` false. Two matching invented IDs could
therefore survive this check. Audit the originals separately when available
to establish provenance. Shared arithmetic and digest conventions can also
leave common errors undetected.

## Inspecting a run

Planning uses Asset names for activation, not lifecycle events. For example,
`sample` means the sample Asset must be available; `on_start` has no special
meaning. Empty activation adds no predicate, while declared inputs remain
required. A rejected blueprint is a failed attempt, not a partially installed
plan; inspect its exact failure before starting another funded attempt.

Use the returned exact `contract_id` for inspection, continuation and export:

```bash
aig -C /path/to/empty-workspace task status TASK_ID --json
aig -C /path/to/empty-workspace task audit TASK_ID --json
aig -C /path/to/empty-workspace run \
  --config "$AIGINEERING_CHECKOUT/examples/cli_research/run.toml" \
  --resume TASK_ID --wait-timeout 300 --json
aig -C /path/to/empty-workspace task result TASK_ID \
  --output measurement_report --to /path/to/report.json --json
```

Incomplete runs and unqualified exports return nonzero. Inspect the projected
blockers and failure details; never reset a claim or treat a scheduled recovery
as executed work. Configured Fleet slots continue pulling ordinary eligible
tasks after a recorded invocation failure. That failure remains inspectable and
leaves an unmet output obligation unresolved. Ordinary recovery may proceed only
when exact failure evidence and the consumer's actual allowance permit it;
without that funded path, the task stays stalled. Resume uses the committed
Contract and inputs; it does not reload sample files or reset claims.

`--once` runs at most one claimed package and can stop before any tools run.
Export refuses existing destination files.

For a controlled failure experiment only, set
`AIG_MEASUREMENT_FAIL_ONCE_FILE` to a nonexistent file in a private existing
directory before launch. The first `summarize_sample` returns a failure envelope.
Its explicit output schema requires `success=true`, so this becomes an ordinary
tool invocation failure with no successful observation. Subsequent calls may
succeed, if the runtime can publish and execute funded recovery work. The marker
simulates backend behavior; it cannot create tasks, restore allowance, grant
readiness or accept results. Unset the variable for ordinary use.

`tool_scope` grants permission to call tools; it is not a universal requirement
to call them. This workload states its procedure in the Skill and uses explicit
output shape and independent acceptance policies. Opaque business JSON from
other tools keeps its existing semantics unless their adapters declare a schema
or raise an execution error. The sample digest checks the two adapters' data
handoff; it is not a signature or a proof of real-world truth.

The regression tests substitute local fixtures for the planner and researcher.
They exercise the example's tool and verifier profiles without making model
requests. These runs provide deterministic evidence only.

## Comparing copies to their sources

Use the selected report Asset ID from the acceptance view. The "audit" command
below is a read-only operator check in a checkout with the example importable.

```bash
aig -C /path/to/empty-workspace task acceptance TASK_ID --json
aig -C /path/to/empty-workspace asset trace REPORT_ID --contract-id TASK_ID --json
python -m examples.cli_research.audit /path/to/empty-workspace/.aig/store.db TASK_ID REPORT_ID
```

The [audit](audit.py) locates the evidence in the reviewer's verified package,
then checks that the evidence producer received both original observations.
It checks their tool tasks and compares the copies with the original objects.
Missing inputs, ambiguous reviews and mismatches fail the audit. This check
leaves the decision unchanged and grants the verifier no new access.
