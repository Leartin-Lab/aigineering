# Time Worker leases at the SQLite writer

Status: implemented on dev.

A new claim receives its deadline after the writer lock, current registration
and command checks. Renewal uses one UTC sample after validation for both the
old deadline predicate and the next deadline. Equality at the old deadline
remains valid. A renewal that waited past expiry cannot extend the claim or
leave a partial receipt, request or renewal.

Before local execution, the runtime checks the current active claim, epoch,
Worker, package and lease. A valid renewal can outlive the deadline printed
on the original package. A stale dispatch raises `WorkerClaimUnavailable`
before the invocation and does not report a provider failure. Normal expiry
processing retains responsibility for closing an expired claim.

This check cannot prevent expiry or cancellation during an external call.
The writer still checks the submitted result, and external effects still
need their own idempotency or reconciliation.

See [signed coordination](../docs/adr/ADR-037-transactional-worker-authentication.md)
and [lease tests](../tests/test_worker_lease_fences.py).

Quick, targeted and single-cycle runs identify skipped dispatches with
`claim_unavailable` and a fixed `not_invoked` detail. The report contains
no provider exception or inferred failure receipt.
