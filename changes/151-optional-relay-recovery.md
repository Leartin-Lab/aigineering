# Change 151. Optional relay recovery

[ADR-050](../docs/adr/ADR-050-optional-relay-recovery.md) adds explicit
`auto` collaboration. CLI and HTTP retain normal local results during a
connection outage and report pending relay delivery separately. Both expose
the same read-only status. Local and strict configurations retain their prior
selection rules. See the [operator guide](../docs/reference/task-board.md).
