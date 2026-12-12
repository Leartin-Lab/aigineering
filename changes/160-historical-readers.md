# Read historical publications without replaying old builders

Status: Completed on dev.

Handoff and revision lineage now share one pass over the captured records,
one endpoint cache and the same receipt, head, cancellation and declaration
checks. Their public link fields and error categories remain distinct.
Neither historical relation grants permission to execute.

Tool delegation no longer contains switches to manufacture superseded
contracts. Retry and continuation compilers share the routing, disclosure and
output authority fields. Each still selects its own parent, allowance, inputs
and acceptance policy. The reader checks the actual published task. Contract
identity versions v3 through v6 still bind their original fields.

## Python migration

- Replace the former `plugins.handoff` and `plugins.task_revision` adapters
  with `task_lineage.task_lineage(store, contract_id)` for verified edges.
  For historical listings use `task_handoff.task_handoff_records` or
  `task_revision.task_revision_records`.
- For historical assignments use `task_assignment.task_assignment_records`.
  The unused `core.claim_assignments.effective_assignment` helper was removed.
- Use `protocol.wire.contract_to_dict` to serialize a Contract and
  `protocol.identity.validate_contract_identity` to check a versioned ID.
  The retired `protocol.wire.contract_to_canonical` was a separate JSON
  representation. The signed protocol is unchanged.
- The unused `plugins.task_semantics.method_context_content` builder has
  been removed. Inspect the declared inputs and recorded execution package
  with [Asset trace](154-asset-trace.md).

Signed examples for both link types exercise read-only navigation and
materialization drift in `tests/test_task_lineage.py`. Frozen historical tool
children exercise stage selection and identity checks in
`tests/test_planning_stage_roles.py`.
