# Local discovery and events without a relay

Status: Implemented on dev

The base installation uses SQLite for queries, task event pages and Worker
wakeups. CLI, HTTP and Fleet select the same backend. Signed claims, authority,
allowance, acceptance and the Store schema are unchanged.

Deployments using Redis should install the `redis` extra and set
`AIGINEERING_REDIS_URL` or `AIGINEERING_COLLABORATION=redis` before upgrading.
A running server on the default port alone no longer selects the relay.
A selected relay remains strict, including pending synchronization after an
accepted commit. See [configuration](../docs/reference/task-board.md) and
[ADR-049](../docs/adr/ADR-049-local-collaboration.md).

Regression coverage exercises local CLI and HTTP exchange, single-record
pages against the relay event representation, cross-connection wakeups and
failure before workspace creation when the selected backend is unavailable.
