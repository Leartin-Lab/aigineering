# Aigineering Design

Status: implemented development snapshot; integrated behavior and release
qualification remain evidence-dependent.

Aigineering is a zero-trust runtime for auditable AI-assisted engineering and
research. The supported deployment is a bounded single-machine workflow.
SQLite stores signed facts and claim state. Local collaboration is the default.
CLI, HTTP and Fleet use one application selection for queries, events and
Worker wakeups. With no configuration, reads use SQLite and waits poll the
committed revision with bounded backoff. A configured Redis relay defaults to
strict operation. Explicit auto mode keeps local reads and permits deferred
delivery on connection loss under [ADR-050](docs/adr/ADR-050-optional-relay-recovery.md).
See [ADR-049](docs/adr/ADR-049-local-collaboration.md) and
[change 150](changes/150-local-collaboration.md).

## Implemented runtime path

Every state-changing action follows one path:

```text
intent → typed Candidate → signature and current-authority checks
       → pure projection → reference, scope and funding checks
       → one SQLite transaction → immutable facts and derived views
```

The transaction commits the Candidate's accepted facts, trace, idempotency and
claim transition together. A rejected or interrupted publication does not
leave a partial effect set. Genesis bootstrap is the only setup path before
Candidate admission. Store transaction methods are trusted internal
interfaces, not public ways to bypass signed admission.

An `asset.relate` effect can identify its replacement by an exact Asset ID or
by `replacement_effect_index`, a signed zero-based index of a preceding
`asset.propose` in the same Candidate. The pure batch compiler resolves that
index to the already projected Asset. Durable relations contain only exact
IDs; there is no name lookup, cross-Candidate alias or replay-time resolution.
This lets slice publication include its lineage assertion atomically without
changing Asset identity or disclosure. See [change 138](changes/138-atomic-local-asset-publication.md).
The HTTP slice endpoint verifies the fresh pair against its signed exact
source and range within the writer transaction. It also supports exact replay
of complete legacy single-effect publications. See
[change 143](changes/143-atomic-http-slice-and-relay-reporting.md).

Configured setup publishes its input/Skill Assets and Contract atomically.
A `contract.declare` effect may explicitly opt into `bind_local_assets`:
`candidate-asset:N` references a preceding `asset.propose` only in active exact
input bindings, context IDs and acceptance evidence IDs. Its signed template
must contain an active local input binding, so an older writer rejects it at
the existing missing-Asset fence. Pure compilation produces an ordinary
canonical Contract containing exact IDs. Callers use the committed Contract
ID, not the template ID. Read hints calculate scalar identities; they neither
project effects nor load unrelated history. See
[change 139](changes/139-atomic-configured-publication.md).

Replay verifies and returns the original accepted publication using its exact
receipt, head and effect membership under current key authorization. Replay is
read-only; it never calls a maker to reconstruct effects or writes a replay
marker. Historical facts remain immutable. Rebuild reconstructs read views and
does not repair or publish state.
Opening a current-schema Store reuses its persisted projections; it does not
replay history to repair them. Initialization of new or older schemas and
explicit reconstruction retain their existing migration/rebuild paths.

The current Store reader floor is schema 24. Stop older Workers and back up
before upgrading. This prevents an older process from opening an upgraded
Store; it cannot fence an old process that already has a connection open.

## Actors, Contracts and causal funding

Humans, scripts, Workers and application adapters act through signing keys and
capabilities. The SQLite writer rechecks the current effective key,
capability, Worker registration and claim command. A claimed Worker cannot
widen its Contract's outputs, protected-name authority, inputs, labels, tools,
routing scope or allowance.

Contracts freeze task intent: exact input bindings, output requirements,
execution routing, tool permissions, acceptance policy and causal allowance.
Capability labels select eligible Workers; they are not model identities or
cost classes. Skills and labels resolve context but do not grant authority.

Child publications reserve actual allowance from a valid causal funder in the
same Candidate transaction. The allowance is not a mutable Worker balance or
token bill. A declaration does not itself pay for later work. A root recovery
cannot mint a new grant; when no valid funded parent exists, no recovery
publication is committed. Root retry also remains rejected without a causal
parent funder, preserving the source funding obligation.

An operator can explicitly fund a new ordinary root for an exhausted,
unmet mechanical root obligation. The signed action binds the exact source,
new amount and request identity. Admission proves the existing source and its
grant, rechecks current eligibility and allows one funded successor per source.
The new declaration and its grant commit together. Old claims, grants and
costs remain in the original history. See
[change 148](changes/148-operator-funded-recovery-successor.md).

## Assets and task completion

Assets are immutable outputs admitted through signed effects. Content identity,
Definition identity and their signed assertion are distinct. WorkerHost may
reuse a frozen required Definition. A published producer is evidenced by its
signed assertion and publication; a Definition's source metadata does not
establish who produced an Asset.

[New task declarations](changes/172-executable-outputs.md) require at least one
output and distinct, nonblank names. Historical replay retains the original
declaration and never infers completion from an empty set.

Ordinary output matching checks the declared name and frozen selectors such as
Definition, content, producer actor and output shape. Any admitted Asset may
meet those conditions, including one published by another Task or an operator.
There is no root-tree or `origin` gate on generic completion. A root is a view
of its own requirements, not a separate execution graph owner. Existing
historical `output_source` metadata is readable but does not impose a hidden
source rule.

Independent acceptance is separate from ordinary output matching. A frozen
policy may require canonical qualification for an exact output. Only the
canonical signed `asset.attest` effect produces qualification facts. A review
report or descriptive relation Asset is not an attestation, though an ordinary
Asset can meet an explicitly matching output requirement.

Tool observations remain local evidence. They do not satisfy a business output
unless a Worker publishes a separate admitted Asset that meets the frozen
conditions.

## Workers, planning and tools

Open pulls use [input-indexed discovery](docs/adr/ADR-051-claim-discovery.md).
Required input names narrow the ordered list of IDs before per-Contract
projection. A candidate ID carries no claim, authority or completion decision.

Workers receive a claim-bound package containing the Contract, exact selected
inputs and authorized context. They return one signed Candidate through the
normal WorkerHost path. An existing Harness can use the same signed claim,
renewal and submission adapter; its private key stays outside the runtime.

Planning, delegation, tool work, retry and recovery use ordinary bounded
Contracts. For a single-tool action, the Worker Candidate declares both the
tool task and its continuation. Parallel tool actions use the same scope and
funding rules. Scope is permission, not an obligation to call every available
tool. There is no post-completion scheduler/controller. Read-only projection cannot
create work. Authorized recovery adapters publish ordinary signed Candidates
through the same admission path.

Single and parallel tool continuations retain the parent's declared inputs.
Native function names must be advertised in the exact provider request.
Generic repair preserves the failed Task's scope and description while its
authorized publisher reserves real causal funding; the funder's own input list
is not an additional disclosure gate. See
[change 142](changes/142-evidence-preserving-task-repair.md).

Planning adapters compile bounded child declarations from frozen parent scope.
They do not write an example-owned task graph or private conversation state.
An unmet obligation without eligible funded work remains visible as a blocker.

## Failure and task views

Claim, attempt, invocation failure, cancellation and accepted output are
distinct facts. A failed invocation is evidence about an attempt; it does not
by itself assert that the business Contract is permanently failed. Retry and
recovery publish new work only when a real causal allowance is available.
Deterministic and installed-artifact checks cover bounded failure and recovery
cases. General provider reliability remains a separate qualification goal.

Task status, board, audit, lineage, diagnostics and logs are read projections.
They do not authorize claims, change output eligibility, qualify Assets or
repair history. Pending independent acceptance is reported separately from
missing recovery. Tool, provider and local invocation observations are
auxiliary evidence, not signed business facts.
[Asset trace](changes/154-asset-trace.md) binds a published output to its
exact claim and checks the reconstructed package identity. New grants retain
ordered disclosure IDs and package parameters. A target Contract can qualify
an output produced elsewhere. Its reviewers have their own package histories.

Task status and input readiness expose disclosure blockers, and a directed
Worker pull reports capability mismatches within its requested scope.
See [change 149](changes/149-task-readiness-and-claim-diagnostics.md).

## Review and application surfaces

Review request compiles to an ordinary Task declaration and descriptive Asset
in one Candidate. Review decision publishes canonical `asset.attest` and a
descriptive decision Asset in one Candidate. Reports and targets are ordinary
admitted Assets checked by frozen identity/shape selectors and producer
separation. There is no task-origin, claim or descendant-tree gate.

The maintained CLI supports ordinary task creation, execution, claim
inspection, Asset publication and attestation, cancellation, retry, review,
export and diagnostics. Application callers share `aigineering.app` (bounded
browse, single-snapshot exact reads/exports, strictly read-only audit, and
cursor-bounded events), `aigineering.client.WorkerClient` provides a
synchronous SDK over in-process and HTTP transports, and `aigineering.server`
delegates through `aigineering.app` with read-only Operator tokens, signed
scoped Worker reads, and no `/graph/*` or retired run endpoints. See
[change 184](changes/184-public-app-contract-worker-client-http.md). Some
previous control-plane writers (handoff,
revision/edit, mutable assignment, dependencies, holds/promote, priority,
comments and attachment links) are no longer fresh publication paths. Their
historical records may be inspected where supported, but they do not affect
current claim or output eligibility. New Worker registration payloads omit
`profile_id` while preserving legacy decoding and locked capacity checks.

A post-commit Redis relay failure preserves the SQLite facts and
reports the observed SQLite revision and available exact publication or claim
IDs. See [change 143](changes/143-atomic-http-slice-and-relay-reporting.md).

## Known transition boundaries

The schema 24 reader floor and ordinary output selectors are implemented.
Bounded failure, expired-claim and recovery cases passed integrated checks;
broad real-provider reliability remains unestablished. Historical control
records remain inspectable without acting as fresh writers or current
eligibility rules.

## Release limits

The runtime authenticates assertions and enforces declared policy; it does not
prove universal truth, semantic quality, lower cost, process isolation or
exactly-once external effects. Unknown provider usage is not zero. A deterministic
test or fixture-backed case does not establish real-provider reliability.
See [support and limits](docs/reference/development-status.md), the
[boundary invariants](docs/boundary-invariants.md), and
[change 137](changes/137-closed-primitive-task-runtime.md) for current scope.
