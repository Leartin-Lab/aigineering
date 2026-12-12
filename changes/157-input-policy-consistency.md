# 157. Match sensitive input diagnostics to Worker disclosure

`check_sensitive_input_policy(contract, store, policy=None)` now checks the
same promptable inputs as Worker disclosure. Each selected input must meet
the applicable signer, tier, origin and verified claim requirements. A
required Definition must occur among those inputs. Label context and
unrelated Assets cannot supply it.

The function retains its `compliant` and `violations` fields. Violations
now use the disclosure reasons. Invalid input selection returns
`context_invalid`. An explicit policy substitutes checks for diagnostics
only. Selection always uses the Contract's own exact bindings under
[ADR-032](../docs/adr/ADR-032-exact-input-binding-reader-gates.md).
This change leaves execution, admission and stored Contracts unchanged.

The batch verification and input binding tests compare mixed inputs,
same-name alternatives, non-promptable Assets, missing bindings and
verified slices with the disclosure path.
