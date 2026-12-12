# Retire partial projection and separate execution ledgers

Earlier Python helpers could return a partially accepted collection of raw
Worker fragments, keep a JSONL result cache or track trace parents in a
process-local dictionary. The signed runtime already commits each complete
Candidate atomically. The unused helpers and their companion result types
have been removed from the Python package.

## Python migration

- Replace `core.projection.project_candidate` and `core.authority.check_authority`
  with the [signed Worker flow](../docs/reference/agent-harness-migration.md).
  Submit all declared outputs in one action. If any output is missing or
  undeclared, none of the proposed outputs commit. For namespace checks alone,
  `core.authority.validate_reserved_name_authority` validates the exact name.
- Replace `protocol.types.ProjectionResult`, `ProjectionStatus`,
  `RejectedCandidate` and `RejectionCategory` with the returned Worker outcome
  and its committed audit records. Python callers of `CandidateCommitter.commit`
  receive a `CommitmentDecision`. Use the signed actor to identify the producer.
  A Worker ID prefix does not establish provenance.
- Replace `core.idempotency_store.IdempotencyStore` with exact replay of the
  original signed Candidate against the same SQLite domain. A standalone
  JSONL result cache cannot establish publication or authorize replay.
- Replace `core.trace_manager.TraceManager` with the Store's trace reader
  or `aig task audit`. Trace entries remain observations.

Existing SQLite facts, signed receipts, historical trace readers and CLI
commands are unchanged. The [runtime boundary](../docs/boundary-invariants.md)
continues to govern authentication, disclosure and completion.
