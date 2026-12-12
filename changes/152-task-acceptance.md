# Change 152: Contract output acceptance view

The read-only task acceptance view reports each declared output, its frozen
policy identity, required evidence Asset IDs, exact candidate Asset identities,
producer actor, shape and requirement matching, and independent accepted or
rejected verifier identities. It uses canonical output selection for mechanical
completion and canonical qualification facts for independent completion. The
view does not expose Asset bodies or change runtime state.

Use `aig task acceptance CONTRACT_ID --json` or
`GET /contracts/{contract_id}/acceptance`. Each reads one SQLite snapshot.
The [worked example](../examples/layered_acceptance/README.md) demonstrates
rejection and correction without a live provider.
