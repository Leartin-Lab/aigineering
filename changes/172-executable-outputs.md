# Require deliverable outputs on new tasks

Status: implemented on dev.

New declarations need at least one output. Names must be distinct and
nonblank, without surrounding whitespace. A Worker submits a map covering
the declared slots and an empty result cannot fulfill a task. The action
parser unwraps the output map once, so a slot named `outputs` works in
both wire formats. Distinct keys that coincide after trimming are rejected.
The CLI validates before opening a writer. Signed proposals use the same rule on fresh projection, including
batch publication. Rejection creates no task or allowance.

Use `--output NAME` for each required Asset. A historical task remains
inspectable and exact signed replay reads its original publication. This
change does not repair, complete or refund existing work.
