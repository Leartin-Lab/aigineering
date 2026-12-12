# Task readiness and claim diagnostics

Task status, board and wait use the runtime projection's output satisfaction
and terminal facts. An empty output declaration leaves the task open unless
its committed history supplies a terminal outcome.

Readiness reports its SQLite revision and distinguishes input sufficiency
from permission to disclose those inputs to a Worker. An otherwise ready
task blocked by its frozen disclosure policy exposes the stable
`disclosure_rejected` reason. A targeted pull attributes capability
mismatches to the requested task and the requesting Worker. A global pull
can report otherwise ready constrained tasks that this Worker cannot route.
Claim preparation and the SQLite writer use the same target and ancestor
fact lookups to check eligibility. Grant and renewal use the signed command
in the writer transaction.

The public interfaces and result fields are described in the
[task board guide](../docs/reference/task-board.md) and
[Harness guide](../docs/reference/agent-harness-migration.md).
