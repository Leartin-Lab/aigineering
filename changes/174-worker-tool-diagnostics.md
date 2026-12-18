# Diagnose rejected tool calls on the originating attempt

Status: implemented on dev.

A provider can request a function absent from its scoped request or send
invalid arguments. Rejection at this stage has no tool child to inspect.
Read `aig task runs CONTRACT_ID --json` on the failing task. The attempt
includes a safe category, the failure record ID and, for recognized tool
problems, a `next_step`. Run and Fleet results carry this guidance on the
corresponding `worker_failure_details` entry. No raw arguments or provider
messages are needed for the hint.

For a targeted run, `failure_categories` now describes the proven current
failure using the same normalized code as the attempt. Use task history
for earlier failures. A stalled task no longer lists itself as a stalled
descendant. A different stalled child remains visible.

Check the advertised request, tool scope and descriptor before attempting
new work. An exhausted claim stays closed. Inspect any published recovery
and its funding separately. A hint cannot grant permissions or allowance.
