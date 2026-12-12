# ADR-050. Opt-in relay recovery

Status: Accepted
Date: 2026-12-12

## Context

A single-machine installation can continue from its SQLite facts while a
remote feed is unreachable. Silently doing this for every configured URL
would relax existing deployments' readiness requirements. Switching query
sources during an outage can also change the cursor observed by a caller.

## Decision

Extend [ADR-049](ADR-049-local-collaboration.md) with an explicit `auto`
mode. Local queries and revision waits stay on SQLite throughout. At normal
synchronization points attempt the Redis relay. On connection loss, timeout
or a missing Redis client, expose pending delivery and briefly defer further
attempts in this process. A subsequent sync verifies the existing prefix and
publishes the retained suffix. Credentials, configuration and consistency
errors continue through the normal error path. Explicit Redis operations and
a configured URL without a mode remain strict.

## Consequences

There is no background delivery guarantee. Operators can check progress or
perform an explicit sync. Different processes may probe at different times.
Local workers must share a Store. No relay response can grant authority,
execute a Task or repair a divergent prefix.
