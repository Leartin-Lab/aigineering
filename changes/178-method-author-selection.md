# 178. Select an exact method author

Implemented on dev. The bundled `method-author` 1.0.0 package now lives
in a versioned JSON resource. Its canonical content and default invocation
remain unchanged, so the same request can replay its original publication.

[`aig method create --author`](../docs/methods.md#choose-the-authoring-method)
and `MethodService.create(author_id=...)` select a specific author Asset.
A custom author requires a qualified evaluation for that exact Asset or an
explicit unverified trial. The adapter accepts one request slot and one
unshaped package output with empty routing, delegation and tool requirements.
It resolves the dependency closure before declaring the ordinary task.
Every generated package still needs its own evaluation for qualified reuse.
