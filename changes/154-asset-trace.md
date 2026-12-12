# 154. Trace an exact Asset to its execution package

Implemented on dev. To inspect the production and optional acceptance of
one output, run the following command in its workspace.

```bash
aig asset trace ASSET_ID --contract-id TARGET_TASK_ID --json
```

Python callers can use `aigineering.asset_trace.read_asset_trace(store, asset_id,
contract_id=target_id)` inside a read transaction. Omit the target for an
input, citation or other Asset. Follow each returned ID in the same workspace.
This view reports metadata without exporting the Asset bodies.

- `producer` follows the immutable publication and exact submitted claim.
  A shared Definition can refer to a different Task. Unclaimed publications
  have no inferred execution, even when the source URI names a Task.
- A new Worker grant records the ordered disclosed IDs, remaining budget,
  profile and registration version in `package_context`. This additive metadata
  travels in the existing claim transaction and grants no access. Reconstruction
  applies disclosure redaction and compares the resulting package ID with the
  original. Older grants use the current selection and initial budget only if
  that calculation gives the same ID. An unavailable package exposes no guessed
  inputs. Verified packages distinguish bound inputs, name selection and context.
  They cannot prove what an external adapter rendered or what a model used.
- `artifact` reuses the [artifact](../docs/adr/ADR-022-portable-business-artifacts.md)
  lineage check. An exact quote must match the recomputed source selection.
  Invalid evidence remains inspectable. `slices` reports incoming slice claims
  and their individual deterministic checks.
- `acceptance` uses the named target's [policy view](152-task-acceptance.md)
  and links each attestation to its reviewer's execution when available.
  Publication, value equality, selection and qualification answer separate
  questions. Semantic support remains unevaluated.

No schema migration or change to existing grant identities, eligibility,
replay or output selection is required. See [trace tests](../tests/test_asset_trace.py)
and the [measurement audit](../examples/cli_research/README.md).
