# ADR-049. Local collaboration by default

Status: Accepted
Date: 2026-12-12

## Context

A single-machine workspace already has a durable, ordered record source.
Requiring a second service for basic execution introduces an installation and
availability dependency. Independent polling in each interface would split
cursor, visibility and failure semantics.

## Decision

Use one backend selector in the application layer. With no configuration, use
the Store query projection and a bounded local event reader. Observe committed
revisions with backoff and resolve typed references across page boundaries.
The event cursor is the last observed revision. Waking a Worker never reserves
a Task. Every claim still goes through the signed SQLite writer path.

An explicit mode selects local or Redis. Without a mode, a configured Redis URL
selects Redis. A direct library URL selects Redis for that call. Redis-specific
administration always probes the relay. Redis installations use the optional
`redis` extra. This supersedes the mandatory installation and selection rules
in [ADR-027](ADR-027-required-redis-collaboration.md).

## Consequences

Polling trades idle reads and wake latency for a smaller installation.
The relay retains its prefix checks and explicit repair path. Automatically
changing modes on connection failure could hide an unsynchronized deployment,
so selected Redis failures stay visible. Committed IDs survive relay failure.
Operators can deliberately switch to local and later synchronize the relay
from SQLite. See [operations](../reference/task-board.md).
