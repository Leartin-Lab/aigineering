# Share Asset publication and inspection in the CLI

Status: Completed on dev.

`aig behavior show` now applies the same disclosure check as `aig asset show`
before rendering text or JSON. A behavior Asset with a non-original disclosure
view previously exposed its content. The command now returns redacted content
while preserving the Asset ID, hashes and existing response fields.

Single-Asset publication commands share the signed local effect adapter.
Their idempotency namespaces, required authority and rejection handling
remain in place. Capability inspection still rejects ambiguous selectors and
IDs belonging to unrelated Assets.

The private batch helper `exact_target_mapping` for retired hold operations
was removed. Historical hold records remain readable.

Descriptor inspection applies the same rule before parsing JSON. Hidden
capability and MCP bodies display as `[redacted]`. An ambiguous capability
selector reports `unknown` for a hidden version. For a hidden Skill descriptor,
`aig skill list` uses the public Asset name and leaves the body hash empty.
The stored Asset, its ID and its own content hash remain unchanged.
