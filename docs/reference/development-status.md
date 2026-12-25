# Support and limits

Ordinary development lands on **dev**. The runtime described here supports
bounded local single-machine workflows. Delivery claims depend on evidence for
the exact artifact and case. Python integrations should
consult the [primitive runtime migration](../../changes/137-closed-primitive-task-runtime.md#public-compatibility),
[earlier import changes](../../changes/133-cli-guidance-and-runtime-contraction.md#python-import-migration),
[Store migration](../../changes/159-store-consolidation.md#python-migration),
[historical readers](../../changes/160-historical-readers.md#python-migration)
and [trace snapshots](../../changes/161-trace-index.md).

[Asset and behavior inspection](../../changes/162-cli-asset-views.md) shares
one disclosure check for text and JSON.
The development branch also supports [exact method author selection](../../changes/178-method-author-selection.md)
and [input-indexed open pulls](../../changes/180-input-indexed-claim-discovery.md).
For the retired cache alias and read-only recovery listing, see
[query maintenance](../../changes/179-query-maintenance-surface.md).
Redis reads use [graph deltas](../../changes/181-redis-graph-deltas.md)
and [verified query windows](../../changes/182-query-prefix-windows.md).
Application callers, the synchronous `WorkerClient` SDK, and the tightened
HTTP boundary are summarized in
[change 184](../../changes/184-public-app-contract-worker-client-http.md).

| Area | Current scope |
| --- | --- |
| Runtime | Signed Candidates, transactional SQLite facts and claims, rebuildable views. Local discovery and events work without Redis. Redis defaults to strict delivery. Explicit auto mode permits outage recovery. |
| Tasks and CLI | Create, run, inspect, cancel, retry, review and export ordinary tasks and Assets. |
| Output matching | Any admitted Asset may meet frozen name, Definition, content, producer and shape conditions. No root, origin or task-tree completion gate. |
| Planning and tools | Bounded ordinary child tasks; tool calls require real causal funding. Scope permits but does not require a call. |
| Skills | A manifest and selected context Assets; context does not grant capability or authority. |
| Harness | Signed claim, renewal and submission adapter; private model/tool orchestration may remain in the Harness. |
| MCP | Capability metadata and callable adapters; `mcp add` does not connect a server. Production transport is not supplied. |
| Review | Ordinary reviewer Task and request Asset; decision commits canonical attestation and a descriptive decision Asset. |
| Evidence | Exact Asset identity and frozen selectors; business truth and complete semantic dependencies are not inferred automatically. |

Inspect [an Asset’s execution package](../../changes/154-asset-trace.md) or [output acceptance](../../examples/layered_acceptance/README.md) by
Asset, signer and evidence. A configured LLM Worker may also opt into
[one direct response per invocation](configured-runs.md#single-response-workers).

## Operational boundaries

- Schema 24 is the current reader floor. Stop older Workers before running
  `aig domain upgrade`. The command creates a backup before applying the schema
  floor and rebuilding the Asset graph in one transaction. An old connection
  opened before the upgrade can still be active. See
  [change 145](../../changes/145-atomic-schema-upgrade.md).
- Output requirements can select exact Definition, content, producer actor
  and shape. A matching admitted Asset from another Task can satisfy an
  output. Historical `output_source` metadata remains readable but does not
  impose a producer-tree rule. Independent acceptance still requires exact
  qualification.
- Engine bridge output Definitions describe the frozen goal and exact mapped
  inputs. A completed bridge verifies its original publication when replayed.
  An older publication that does not match current output conditions may require
  new ordinary work.
- Failure is recorded at the attempt and audit level. Retry or recovery
  requires an actually available causal grant. No root grant is fabricated.
  Bounded deterministic and installed CLI cases verify these paths; broad
  real-provider reliability remains unestablished.
- `aig fund-recovery --contract ID --budget N --request-id REQUEST` authorizes
  new allowance for an exhausted mechanical root with an unmet output. The
  JSON result identifies the original and successor Contracts and their funding
  publication. Reuse the same request ID and amount after an uncertain reply.
  Each source permits one funded successor. If the successor itself later
  exhausts its allowance, use its exact ID for a separate request. See
  [change 148](../../changes/148-operator-funded-recovery-successor.md).
- Planning, tool continuation, review and recovery publish ordinary Tasks and
  Assets. There is no post-completion controller or runtime execution DAG.
  Continuations retain prior declared inputs. Native tool responses must use
  names advertised in that request. Generic repair retains the failed Task's
  scope and description, with actual funding and current publisher authority
  checked separately.
- The current fresh writer surface does not include handoff, revision/edit,
  mutable assignment, dependency edges, holds/promotion, priority writes,
  comments or attachment links. Historical records may be inspected where
  supported; they do not change current claim or fulfillment eligibility.
- Provider request timeout, run wait timeout, retry count, causal allowance
  and token usage are separate. Unknown usage is not zero or a known bill.
- Redis outages are visible. Accepted SQLite facts remain durable while relay
  synchronization is pending.
- Slice creation commits the Asset and its lineage assertion together;
  demo and quick GOAL creation commit configuration, inputs and root together.
  Configured setup likewise commits its inputs, Skills and exact-bound Contract
  in one Candidate. Same-name Tasks or historical outputs do not block creation;
  ordinary requirements determine satisfaction. Identical setup is exact replay,
  while changed resources produce a distinct intent and Contract.
- Local tools do not provide a production process-isolation guarantee. The
  reference HTTP service requires deployment-level security controls.

General unattended reliability, cross-machine deployment, exactly-once
external effects, measured quality or cost improvements and broad semantic
correctness are not established. Historical failures remain part of the
evidence. Case reports stay tied to their tested artifacts; see the [CLI
research case](../../reports/cli-research.md) and
[calibration review](../../reports/calibration-review.md).

Start with the [CLI research recipe](../../examples/cli_research/README.md) and
the [task operations](task-board.md). The calibration case illustrates an
unqualified result and limits of model protocol compliance.
