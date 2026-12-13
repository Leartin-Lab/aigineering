# Preserve the slot filter across local Worker modes

Status: implemented on dev.

Single-cycle, target-pool, concurrent and persistent local pulls use the same
FleetHost and selection path. The slot's optional `required_contract_capability`
restricts selection to Tasks that request that capability, including for tool
execution. Concurrent and persistent slots previously lost this extra filter.

A matching filter grants no registration, capacity or authority. The application
still orders scoped candidates and asks for a signed claim with the expected
registration version. A pull with neither target nor filter retains the open
claim path. Stop, drain and single-cycle limits remain with their callers.

See [routing tests](../tests/test_local_fleet.py) and the
[application claim boundary](../tests/architecture/test_application_claim_ordering_boundary.py).
