# Require all declared release witnesses

Status: implemented on dev.

A single-parent release still requires its grant. When a release also names
an invocation failure or terminal fact, the second record must be present
and validate against the grant or Task. Missing evidence produces an
integrity error in both run history and diagnostics, independently of the
display page. Inspection writes no facts.

See [diagnostic tests](../tests/test_task_diagnostics.py).
