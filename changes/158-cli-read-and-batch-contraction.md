# 158. Narrow task reads and consolidate batch results

Quick-run selection, session capture, active-claim inspection and filtered
events use the existing parent index to read one task tree. Failure diagnostics
retain the cross-tree recovery lookup. Incoming slice queries use the replacement
Asset index, installed at writable Store initialization.

The CLI batch collector shares one stop path for unknown outcomes. It
preserves per-target IDs, typed rejections, unattempted targets and accepted
publications awaiting relay delivery. Signing and decisions remain with the
existing application owners.

Python integrations that used the retired demo tools should register explicit
adapters with `ToolRegistry`. For historical dependencies use
`task_dependencies.task_dependency_records` in place of the unused
`plugins.task_dependencies.project_task_dependencies` filter. Use
`task_priority.task_priority_records` for priority history. The unused
`priority_declaration` helper and `PriorityStateRejected` exception have
been removed. Historical records retain their existing interpretation.
