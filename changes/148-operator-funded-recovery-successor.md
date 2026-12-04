# Operator-funded recovery successor

An authorized operator can publish a fresh root Contract to continue one exact
unmet mechanical output obligation after its causal allowance is exhausted. The
action is a claimless signed Candidate with purpose `operator-funded-recovery`,
one `contract.declare` effect, the exact source Contract as its causal parent,
and a positive explicit budget. Admission runs under the ordinary Candidate
writer transaction and verifies the source declaration and root grant through
their exact publication closure, current unmet output and exhausted allowance,
absence of a live claim, target field preservation, and the one-successor fence.

The target preserves the supported source execution and output conditions,
receives a new ordinary root grant, and is eligible for ordinary Worker claims.
Its deterministic identity binds the source identity and operator request ID;
exact signed replay returns the original declaration, grant, receipt and head.
An audited rejected purpose request leaves the source eligible for a new valid
request; a missing head with any attached declaration or grant blocks new funding.
Automatic recovery and ordinary retry continue to use their existing causal
funding rules. This increment accepts only non-privileged mechanical roots and
does not transfer independent qualification or protected minting authority.
