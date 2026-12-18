# Task board and operations

SQLite provides local discovery, events and Worker wakeups by default.
A base installation needs no Redis package or server. CLI, HTTP and Fleet
must use the same workspace and deployment settings. Local mode polls the
committed revision with bounded backoff. It supports ordinary writes and
execution. The separate `--offline` flag restricts the CLI to selected reads.

In an empty directory, run `aig domain init` before `task create` or
`run --once`. A missing Store returns `workspace_uninitialized` and an
initialization hint. A misspelled task ID cannot register a Worker or load
tools through an unconfigured `run --task` or `run --resume`.

To use the Redis relay, install the extra and configure its URL in each process.

```bash
pip install -e '.[redis]'
docker compose up -d redis
export AIGINEERING_REDIS_URL=redis://127.0.0.1:6379/0
aig redis status --json
```

Set `AIGINEERING_COLLABORATION=local` to override an inherited URL or
`AIGINEERING_COLLABORATION=redis` to require the relay even without a URL
(default `redis://127.0.0.1:6379/0`). An unavailable selected relay fails
visibly. Redis administration commands always address Redis. After running
locally, use `aig redis sync --json` to catch up the relay before switching
back. Do not resubmit committed work to refresh the feed.

### Optional delivery during an outage

Set `AIGINEERING_COLLABORATION=auto` to keep reads, discovery and waits on
the same SQLite Store and attempt Redis delivery at synchronization points.
A connection failure, timeout or missing client defers delivery. The process
backs off for two seconds per endpoint. A later sync checks the prefix and
catches up from retained records. There is no background retry. Configuration,
authentication and feed integrity errors still fail. Redis commands stay strict.

Use `aig collaboration status --json` or `GET /collaboration/status` to check
mode, backend, authoritative revision, pending state, reason, watermark and lag
without publishing anything. A null lag is unknown or inapplicable. On deferred
sync, CLI writes a `relay_pending` JSON notice to stderr. HTTP uses
`X-Aig-Relay: pending`, `X-Aig-Relay-Reason` and `X-Aig-Revision`, with
`X-Aig-Candidate`, `X-Aig-Receipt`, `X-Aig-Head`, `X-Aig-Claim` or
`X-Aig-Rejection` when available. Keep the normal operation
result. Use `aig redis sync --json` for an immediate explicit catch-up.

### Inspect evidence and acceptance

Run `aig task acceptance CONTRACT_ID --json` or read
`GET /contracts/{contract_id}/acceptance`. The output names the selected
Asset, frozen policy, evidence and rubric IDs, verifier capabilities and
per-Asset decisions. A null shape result means no shape was specified.
`missing` or `ineligible` calls for a matching publication. `pending` calls
for independent review. `rejected` identifies negative evidence and leaves
the obligation open. `satisfied` reports canonical selection for that slot.
Read [the example](../../examples/layered_acceptance/README.md) for a complete
local review. A signed decision is evidence under its policy.

When a strict relay is down, use
`aig --offline task acceptance CONTRACT_ID --json` to inspect the local
snapshot. This grants no permission to sign, export or execute work.

For `verify attest --json`, `accepted` describes admission of the signed
action. The reviewer's decision is `verdict`. A committed rejection has
`accepted: true`, `verdict: "rejected"` and `qualified: false`. Use the
attestation ID to find that decision in the acceptance view. A non-null
`qualification_id` identifies a qualification produced by this action.
On `evidence_mismatch`, check the source material and pass the exact
`required_evidence_asset_ids` in order, repeating `--evidence-asset` for
each. A refused submission returns `attestation_rejected` with its rejection
ID. Review the current selection before deciding how to proceed.

## Create and run a task

Initialize a workspace and publish explicit inputs and outputs:

```bash
aig domain init
aig asset add --name source --content-file source.md
aig task create --name report --description "Write a report from source." \
  --input source --activation source --output report
aig task list --json
aig task board
aig task show <contract_id> --json
aig run --task <contract_id> --json
aig task status <contract_id> --json
```

Contracts freeze their input and output requirements. Output requirements may
select exact Definition, content, producer actor and shape. An admitted Asset
from any source can satisfy those conditions; a root identifier, origin label
or historical tree does not add a completion gate. An independent acceptance
policy still requires its exact qualification.

The board and status are read-only views of committed facts. They show
unfinished outputs, missing inputs, capability or claim blockers, and
independent acceptance separately. They do not schedule work or repair state.
New tasks require distinct, nonblank output names without leading or trailing
whitespace. Declare at least one. Use
`--output NAME` on `task create` or `contract add`. For an operation, declare
the receipt Asset the Worker must return. A historical task with no outputs
can still be claimed. Without a terminal fact, `task wait` keeps waiting and
`task result` reports `no_outputs`.

Use `aig readiness --contract <contract_id> --json` to inspect the inputs at
the returned SQLite `revision`. `sufficiency_ok` describes the input checks.
If the inputs pass those checks but the Contract prevents disclosure, the
recommendation is `escalate` and `blockers` includes `disclosure_rejected`.
An otherwise ready task shows the same blocker in its status. An unknown
Contract makes the readiness command exit nonzero.

When a linked `/fail` method has a published report while its source outputs
remain unmet, the view identifies the source Task, method declaration, report
Asset, and publication proof. Its reason is an untrusted declared assertion;
inspect the exact source audit and report Asset before deciding what funded
ordinary work to publish. Any admitted Asset that satisfies the source's frozen
requirements can clear this current warning, regardless of producer.
At most eight linked failure candidates are proof-checked in one view; the
`reported_failure_candidates_truncated` flag indicates that the display limit
was reached, not that any unseen candidate is a valid report.

## Inspect and export exact results

Use the exact Asset IDs shown by status, audit or `aig asset show`. For each
completed output slot, status and `result` select the lowest Asset ID among
admitted Assets that match the declared requirements and have independent
qualification when required.

```bash
aig task audit <contract_id> --json
aig task result <contract_id> --output report --to report.md --json
```

Without `--to`, the command lists result metadata. It does not overwrite an
existing file. Sealed, non-promptable, tombstoned or transformed content is not
exported. The selected Asset must pass disclosure before its bytes can be
exported. Same-name Assets can satisfy a slot when the declared conditions
match. Use exact selectors when identity matters.

## Retry, cancel and diagnose

Cancellation is an explicit signed action. Retry creates new ordinary work; it
does not reset the old claim. A retry or recovery needs an actual available
causal grant. A root retry cannot mint funding. If no valid funded work can be
published, inspect the blocker and resolve the funding or source issue rather
than expecting a hidden scheduler to create a successor.

```bash
aig task cancel <contract_id> --reason "Inputs withdrawn" --json
aig task retry <contract_id> --json
aig task runs <contract_id> --json
aig task diagnostics <contract_id> --claim <claim_id> --json
aig trace --contract <contract_id> --json
```

Continue only the exact returned retry or recovery Contract ID. Do not rerun a
submitted producer because independent acceptance is pending. Invocation
failure is an attempt observation, not by itself a permanent business failure
of the Contract. Integrated failure/recovery behavior remains subject to
verification.

`--timeout` bounds one provider request. `--wait-timeout` bounds a target or
configured run. Provider retries within an invocation are distinct from
publishing new runtime work. Unknown usage remains unknown, not zero or a bill.

## Independent review

Review is ordinary task and Asset publication. `request-review` publishes a
reviewer Task and its descriptive request Asset in one Candidate. The request
Asset ID is the review request ID. The reviewer report is an ordinary admitted
Asset. The decision command publishes canonical `asset.attest` and a
descriptive decision Asset in one Candidate:

```bash
aig task request-review <target_contract_id> --output report \
  --asset <exact_output_asset_id> --reason "Check the stated result." --json
aig task reviews <target_contract_id> --json
aig run --task <reviewer_contract_id> --json
aig task review decide <request_asset_id> --report <report_asset_id> \
  --verdict accept --reason "Policy checks passed." --json
```

Use the reviewer Contract ID returned by `request-review`. Use a distinct authorized reviewer when required by policy. The frozen policy
selects the target output and report conditions; no hidden task-origin, claim or
tree rule replaces those conditions. The descriptive request/decision Assets
do not themselves qualify a business output. Only the canonical attestation
does. Acceptance records policy approval of the selected assertion; it is not
proof of universal truth.

## Read-only history and operation limits

Status, audit, lineage, diagnostics, traces and local logs inspect facts. They
do not publish completion, recovery, assignments or other control state. Some
older handoff, revision, assignment, dependency, hold, priority, comment and
attachment-link records may remain readable as history. They are not current
fresh writer workflows and do not govern present claim or output eligibility.

Operational claims and renewals carry signed Candidates and are rechecked
against the current key, capability, registration and claim state inside the
SQLite writer transaction. Redis synchronization failures preserve accepted
SQLite facts and report the pending relay. Replay the exact original intent
through the same owner after restoring Redis.

## Upgrade

The current schema 24 reader floor prevents older processes from opening an
upgraded Store. Stop Workers and back up before upgrading; the floor cannot
constrain a connection that an older process already opened. Use the explicit
upgrade and Redis rebuild commands for the workspace:

```bash
aig domain upgrade --json
aig redis rebuild --json  # Redis mode only
```

See [configured runs](configured-runs.md), [Harness integration](agent-harness-migration.md),
and the [support and limits](development-status.md) for execution settings,
signed integration and evidence scope.
