# 184. Public `aigineering.app` contract, synchronous `WorkerClient`, and tightened HTTP boundary

Status: Implemented on the current development snapshot; verification scope is
recorded below.

## Problem

Application-level orchestration, read scoping, relay reporting, and identity
checks were previously duplicated across top-level composition modules
(`application`, `runtime_services`, `local_publication`, `task_publication`,
`task_acceptance`, `task_view_query`, `asset_publication`, and
`asset_provenance`) and `aigineering.server`. The HTTP server also exposed
unauthenticated enumeration (such as `GET /assets`), raw graph table routes
(`/graph/contents`, `/graph/definitions`, `/graph/assertions`), and the retired
`410` `POST /contracts/{contract_id}/run` endpoint. External Workers had no
minimal synchronous SDK sharing the same contract across in-process and HTTP
transports, and new `worker.registered` payloads still carried the redundant
`profile_id` field.

## Resulting design

### Unified `aigineering.app` contract

`src/aigineering/app/` defines the single public application contract used by
local adapters, CLI, Fleet imports, and the HTTP server:

- **Typed operations and structured outcomes**: Candidate publication
  (`publish_candidate`, `publish_contract`, `publish_asset`, `publish_slice`,
  `publish_replacement_claim`), claim lifecycle (`claim_package`, `renew_claim`,
  `submit_candidate`), task actions (`cancel_task`, `retry_task`,
  `fund_recovery`), reconciliation (`reconcile_candidate`), and runtime status
  (`collaboration_status`, `get_domain_binding`) return `AppResult` with five
  distinct `Outcome` values: `committed`, `pending_relay`, `business_failure`,
  `auth_rejected`, and `unknown_error`.
- **Three read tiers**:
  1. *Bounded browse* (`list_contracts`, `list_assets`, `get_asset_versions`,
     `list_replacement_claims`): SQL-bounded pagination within a single read
     transaction using opaque cursors bound to operation, query filters, and
     authorization scope (no global position or `through_revision`).
  2. *Exact reads and exports* (`get_contract`, `get_asset`,
     `get_asset_by_name`, `read_acceptance`, `read_task_views`,
     `read_task_lineage`, `read_asset_trace`, `read_diagnostics`,
     `export_task`, `export_workspace`): single-snapshot SQLite reads.
  3. *Read-only audit* (`audit_workspace`): strictly read-only inspection
     without migration, repair, or mutation.
- **Full-layer disclosure and cursor-bounded events**: sealed input values are
  filtered according to Contract disclosure scope across browse, exact reads,
  exports, traces, events, and write/error envelopes. `read_events` and
  `wait_events` support authoritative cursor-based retrieval with explicit gap
  signaling so callers refetch a fresh snapshot when a cursor falls behind.
- **Outer-shell separation**: local private-key loading stays outside
  `aigineering.app` in `aigineering.local_signing` and CLI adapters.
  `task_policy_review` accepts explicit signers instead of loading local key
  files.

### Synchronous `WorkerClient` SDK

`src/aigineering/client/` provides a synchronous-first `WorkerClient` sharing
one interface over two thin transports: `LocalAppTransport` (in-process
`aigineering.app`) and `HttpTransport` (remote HTTP `server`).

- Callers supply an explicit signer and handler callback; the SDK does not mint
  keys or upload private keys.
- `ClaimLeaseKeeper` runs a single background renewal thread per active claim
  and signals lease loss while coordinating clean shutdown before final
  submission.
- Before submission, the original signed Candidate is retained so unknown
  outcomes reconcile or replay that exact Candidate rather than signing a new
  one.
- HTTP requests sign the `AigWorker` `Authorization` header (including
  reconciliation). Both transports preserve the five-way `Outcome` distinction.

### Tightened HTTP boundary

`src/aigineering/server/` delegates business operations through
`aigineering.app` and enforces the authentication and disclosure boundary:

- Unauthenticated business and enumeration requests return `401` (including
  `GET /assets`).
- Static configured Operator Bearer tokens (`AIGINEERING_OPERATOR_TOKEN`) grant
  read-only access only; any state-changing `POST` presenting an Operator
  Bearer token returns `403`.
- Worker read requests require an Ed25519-signed `AigWorker` header bound to
  the HTTP method, path, canonical query, timestamp, domain, worker, actor/key,
  contract, claim, and epoch, enforcing Contract disclosure scope.
- Removed routes: `GET /graph/contents`, `GET /graph/definitions`,
  `GET /graph/assertions`, and `POST /contracts/{contract_id}/run` (previously
  `410`).
- Added/aligned routes: `GET /candidates/{candidate_id}`, `GET /events`,
  `GET /audit`, `GET /export`, `POST /tasks/{contract_id}/cancel`,
  `POST /tasks/{contract_id}/retry`, and
  `POST /tasks/{contract_id}/fund-recovery`, alongside the existing health,
  readiness, collaboration, contract, asset, claim, trace, session, and Worker
  endpoints.

### Minimal `WorkerRegistration` payload

New `worker.registered` payloads omit `profile_id` and record only
`worker_id`, `actor_id`, `key_id`, `enabled`, `capabilities`, `pools`,
`version`, and `capacity`. Existing schema 24 history containing `profile_id`
remains decodable and preserves exact replay identity. Active occupancy and
capacity enforcement continue to be checked under the SQLite writer lock from
claim facts.

## Public compatibility

- Package version remains unchanged and schema 24 remains the Store reader
  floor.
- The eight legacy top-level internal modules (`aigineering.application`,
  `aigineering.runtime_services`, `aigineering.local_publication`,
  `aigineering.task_publication`, `aigineering.task_acceptance`,
  `aigineering.task_view_query`, `aigineering.asset_publication`, and
  `aigineering.asset_provenance`) are retired with no compatibility shims.
  Callers should import from `aigineering.app` (and `aigineering.local_signing`
  for outer local-key signing helpers).
- Retry, funded-recovery, and cancellation write semantics are consolidated in
  `aigineering.app.operations`, relay status derivation shares
  `derive_relay_status`, and browse cursor encoding/decoding shares one helper
  pair in `aigineering.app.reads`. AST architecture tests prevent retired
  imports and backflow into `aigineering.app` and `aigineering.server`.
- Existing CLI command names and user-facing command surfaces are preserved.

## Verification scope

- Architecture constraints live in
  `tests/architecture/test_app_convergence_boundaries.py` alongside existing
  ownership and governance suites.
- Local macOS verification covers lint/format checks, governance, full pytest
  suite (local environment with skip reasons reported), local golden research
  chain (`0 skipped`), isolated wheel build, and out-of-tree local installed
  wheel smoke.
- Cross-platform Linux container, Ubuntu Redis CI, and Windows CI matrix
  results are not asserted by this change record and must be verified
  separately.
