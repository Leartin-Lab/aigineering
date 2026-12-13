# Report the outcome of the authenticated Worker operation

Status: implemented on dev.

A Worker submission reports `duplicate` only when commitment authenticates
the current key and reconstructs the exact prior publication under the writer
lock. The per-call flag changes neither decision equality nor the signed or
persisted facts. Concurrent submissions can observe one fresh publication
and one replay without a preliminary scan of committed Candidates.

CLI and HTTP pulls parse their inputs and share runtime authentication and
writer revalidation. After a grant, both relay the verified Candidate, receipt,
request, claim and Contract identifiers. Renewal uses the same relay path.
Strict relay interruption preserves the grant and reports those identifiers.
With optional relay deferral the package remains available and the notice
carries the same identifiers. No signed payload is added to the package.

An unclassified SQLite error escaping submission commitment reports a fixed
message through the CLI and HTTP 503 through the API. It creates no rejection
or recovery on its own. Explicit claim, allowance, record and qualification
conflicts retain their domain-specific rejection handling.

See [coordination tests](../tests/test_worker_coordination_auth.py),
[CLI tests](../tests/test_worker_commands.py) and [HTTP tests](../tests/test_server.py).
