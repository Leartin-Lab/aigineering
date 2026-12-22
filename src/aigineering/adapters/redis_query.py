"""Disposable Redis query projection over authoritative Store facts."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable
from functools import lru_cache
from threading import Lock
from typing import Any

from aigineering.core.asset_graph_facts import (
    asset_from_graph_values,
    graph_rows_from_record,
)
from aigineering.core.ids import canonical_json, compute_content_hash
from aigineering.core.query_projection import (
    QUERY_PROJECTION_SCHEMA,
    QuerySnapshot,
    StoreQueryProjection,
    asset_from_query_json,
    build_query_snapshot,
    contract_from_query_json,
)
from aigineering.protocol.immutability import deep_thaw
from aigineering.protocol.wire import asset_to_dict
from aigineering.protocol.runtime_record import runtime_record_effective_payload

_PUBLISH_QUERY = """
local operations = cjson.decode(ARGV[1])
-- A delta must never recertify a partial generation by recounting it.
if ARGV[6] == 'counts' then
    for i, kind in ipairs({'asset','contract','content','definition','assertion'}) do
        local n = redis.call('HGET', KEYS[1], kind .. '_count')
        if not n or tostring(redis.pcall('SCARD', KEYS[3+i])) ~= n then return -1 end
    end
    if redis.pcall('SCARD', KEYS[3] .. ':assertion-proofs') ~= redis.call('SCARD', KEYS[8]) then
        return -1
    end
    for _, operation in ipairs(operations) do
        if operation[2] == KEYS[4] and redis.call('SISMEMBER', KEYS[4], operation[3]) == 1
           and redis.call('TYPE', KEYS[3] .. ':asset:' .. operation[3]).ok ~= 'string'
        then return -1 end
    end
end
redis.call('HSET', KEYS[1], 'status', 'repairing')
local deletes = cjson.decode(ARGV[3])
local batch = {}
for i = 1, #deletes do
    local key = deletes[i]
    if string.sub(key, 1, string.len(KEYS[3]) + 1) == KEYS[3] .. ':' and key ~= KEYS[1] then
        batch[#batch + 1] = key
        if #batch == 128 then
            redis.call('DEL', unpack(batch))
            batch = {}
        end
    end
end
if #batch > 0 then redis.call('DEL', unpack(batch)) end
for i = 1, #operations do
    local operation = operations[i]
    if operation[1] == 'SET' then
        redis.call('SET', operation[2], operation[3])
    elseif operation[1] == 'SADD' then
        redis.call('SADD', operation[2], operation[3])
    else
        return redis.error_reply('unsupported query projection operation')
    end
end
local metadata = cjson.decode(ARGV[2])
for field, value in pairs(metadata) do
    if field ~= 'status' then redis.call('HSET', KEYS[1], field, value) end
end
if ARGV[6] == 'counts' then
    redis.call('HSET', KEYS[1], 'asset_count', redis.call('SCARD', KEYS[4]))
    redis.call('HSET', KEYS[1], 'contract_count', redis.call('SCARD', KEYS[5]))
    redis.call('HSET', KEYS[1], 'content_count', redis.call('SCARD', KEYS[6]))
    redis.call('HSET', KEYS[1], 'definition_count', redis.call('SCARD', KEYS[7]))
    redis.call('HSET', KEYS[1], 'assertion_count', redis.call('SCARD', KEYS[8]))
end
redis.call('HSET', KEYS[1], 'status', 'ready')
if ARGV[4] == '1' then redis.call('SET', KEYS[2], ARGV[5]) end
return 1
"""

# Verify the whole generation server-side. Only selected bodies cross the wire.
# Checksums detect damaged cache entries. Source authority stays with the Store.
_READ_ASSERTIONS = """
local function read()
    local root = KEYS[1]
    local master, checks = root .. ':assertions', root .. ':assertion-proofs'
    if tostring(redis.call('SCARD', master)) ~= ARGV[1]
        or tostring(redis.call('SCARD', checks)) ~= ARGV[1] then return nil end
    local proofs = redis.call('SMEMBERS', checks)
    local bodies, counts = {}, {}
    for _, proof in ipairs(proofs) do
        local row = cjson.decode(proof)
        if #row ~= 4 then return nil end
        local id = row[1]
        local payload = redis.call('GET', root .. ':assertion:' .. id)
        if bodies[id] or not payload or redis.call('SISMEMBER', master, id) ~= 1
           or redis.sha1hex(id .. ':' .. row[2] .. ':' .. row[3] .. ':' .. payload) ~= row[4]
        then return nil end
        bodies[id] = payload
        for _, index in ipairs({'assertion-definition:' .. row[2], 'assertion-content:' .. row[3]}) do
            local key = root .. ':' .. index
            if redis.call('SISMEMBER', key, id) ~= 1 then return nil end
            counts[key] = (counts[key] or 0) + 1
        end
    end
    for key, count in pairs(counts) do
        if redis.call('SCARD', key) ~= count then return nil end
    end
    for i = 2, #KEYS do
        if not counts[KEYS[i]] and redis.call('EXISTS', KEYS[i]) == 1 then return nil end
    end
    local ids = redis.call('SINTER', unpack(KEYS, 2))
    table.sort(ids)
    local result = {}
    for i, id in ipairs(ids) do result[i] = bodies[id] end
    return result
end
local ok, result = pcall(read)
if ok then return result end
return nil
"""

_logger = logging.getLogger(__name__)
_MAX_QUERY_RETRIES = 3
_MAX_FILTER_SCRIPT_ROWS = 128


class _RetryQueryRead(RuntimeError):
    """A bounded query attempt observed a source or Redis fence change."""


def _is_watch_error(exc: BaseException) -> bool:
    return any(base.__name__.endswith("WatchError") for base in type(exc).__mro__)


def _is_response_error(exc: BaseException) -> bool:
    return any(base.__name__.endswith("ResponseError") for base in type(exc).__mro__)


class CorruptQueryProjection(ValueError):
    """A cache generation is structurally incomplete or invalid."""


class QueryProjectionUnavailable(RuntimeError):
    """The configured Redis query projection cannot be reached."""


@lru_cache(maxsize=8)
def _client_from_url(redis_url: str):
    import redis

    return redis.Redis.from_url(
        redis_url,
        decode_responses=True,
        socket_connect_timeout=1.0,
        socket_timeout=2.0,
    )


def redis_client(redis_url: str):
    """Return the bounded-timeout Redis client used by application adapters."""
    return _client_from_url(redis_url)


def redis_errors() -> tuple[type[BaseException], ...]:
    """Return redis-py's stable exception family without importing it at module load."""
    try:
        import redis
    except ImportError as exc:
        raise RuntimeError("Redis support requires the redis package") from exc
    return (redis.RedisError,)


# Process-local evidence only. Neither source rows nor Store references survive.
_PREFIX_WINDOWS: dict[tuple[str, int, int, bytes], tuple[int, str]] = {}
_WINDOW_LOCK = Lock()


class RedisQueryProjection:
    """Serve current read views from Redis with authoritative fallback."""

    def __init__(
        self,
        store,
        client,
        *,
        domain_id: str,
        redis_errors: tuple[type[BaseException], ...] = (ConnectionError,),
        on_degraded: Callable[[BaseException], None] | None = None,
        strict: bool = False,
    ) -> None:
        self._store = store
        self._fallback = StoreQueryProjection(store)
        self._client = client
        self._domain_id = domain_id
        self._redis_errors = redis_errors
        self._on_degraded = on_degraded or self._log_degraded
        self._strict = strict
        domain_key = compute_content_hash(domain_id)
        self._root = f"aig:q:{QUERY_PROJECTION_SCHEMA}:{domain_key}"
        self._prefix_snapshot = None
        self._prefix_store = store
        self._prefix_tip_revision = 0
        self._prefix_tip_digest = self._prefix_seed()
        self._prefix_checkpoints = {0: self._prefix_tip_digest}

    @classmethod
    def from_url(cls, store, *, domain_id: str, redis_url: str, strict: bool = False):
        """Create the adapter without making redis-py a base dependency."""
        try:
            import redis
        except ImportError as exc:
            raise RuntimeError(
                "Redis query projection requires 'aigineering[redis]'"
            ) from exc
        client = _client_from_url(redis_url)
        return cls(
            store,
            client,
            domain_id=domain_id,
            redis_errors=(redis.RedisError,),
            strict=strict,
        )

    @property
    def active_key(self) -> str:
        return f"{self._root}:active"

    def _log_degraded(self, exc: BaseException) -> None:
        _logger.warning("Redis query projection degraded to SQLite: %s", exc)

    def _prefix_seed(self) -> str:
        domain = self._domain_id.encode("utf-8")
        material = (
            b"aigineering-query-prefix-v1\0" + len(domain).to_bytes(8, "big") + domain
        )
        return hashlib.sha256(material).hexdigest()

    def _reset_prefix_cache(self) -> None:
        self._prefix_store = self._store
        self._prefix_tip_revision = 0
        self._prefix_tip_digest = self._prefix_seed()
        self._prefix_checkpoints = {0: self._prefix_tip_digest}

    def _prefix_window(self, snapshot, after, through, digest):
        key = None
        if snapshot is not None:
            raw = self._store.runtime_window_digest(snapshot, after, through)
            key = (digest, after, through, raw)
            with _WINDOW_LOCK:
                if hit := _PREFIX_WINDOWS.get(key):
                    return hit
        last_record_revision = after
        window_end = through
        records = self._store.scan_runtime_records(
            after_revision=last_record_revision,
            through_revision=window_end,
        )
        for revision, record in records:
            revision = int(revision)
            if revision <= last_record_revision or revision > window_end:
                raise QueryProjectionUnavailable(
                    "Redis query projection source history is invalid"
                )
            effective = canonical_json(runtime_record_effective_payload(record)).encode(
                "utf-8"
            )
            record_id = str(record.id).encode("utf-8")
            framed = (
                bytes.fromhex(digest)
                + revision.to_bytes(8, "big")
                + len(record_id).to_bytes(8, "big")
                + record_id
                + len(effective).to_bytes(8, "big")
                + effective
            )
            digest = hashlib.sha256(framed).hexdigest()
            last_record_revision = revision
        result = (last_record_revision, digest)
        if key is not None:
            with _WINDOW_LOCK:
                if len(_PREFIX_WINDOWS) >= 256:
                    _PREFIX_WINDOWS.pop(next(iter(_PREFIX_WINDOWS)))
                _PREFIX_WINDOWS[key] = result
        return result

    def _prefix_fingerprint(self, through_revision: int) -> str:
        """Hash an exact ordered source prefix, retaining bounded real-row checkpoints."""
        from aigineering.core.sqlite_store import SQLiteStore

        snapshot = (
            self._store.pinned_read_snapshot()
            if type(self._store) is SQLiteStore
            else None
        )
        if (
            self._prefix_store is not self._store
            or self._prefix_snapshot is not snapshot
        ):
            self._reset_prefix_cache()
            self._prefix_snapshot = snapshot
        source_revision = self._store.get_runtime_revision()
        if source_revision < self._prefix_tip_revision:
            self._reset_prefix_cache()
        if through_revision < 0 or source_revision < through_revision:
            raise QueryProjectionUnavailable("Redis query projection source changed")
        if through_revision == self._prefix_tip_revision:
            return self._prefix_tip_digest

        if through_revision > self._prefix_tip_revision:
            cursor = self._prefix_tip_revision
            digest = self._prefix_tip_digest
        else:
            cursor = max(
                (
                    revision
                    for revision in self._prefix_checkpoints
                    if revision <= through_revision
                ),
                default=0,
            )
            digest = self._prefix_checkpoints[cursor]

        last_record_revision = cursor
        window = 256
        window_end = cursor
        while window_end < through_revision:
            window_end = min(through_revision, window_end + window)
            last_record_revision, digest = self._prefix_window(
                snapshot, last_record_revision, window_end, digest
            )
            cursor = last_record_revision
            if cursor > 0 and (
                window_end % window == 0 or window_end == through_revision
            ):
                self._prefix_checkpoints[cursor] = digest
                if len(self._prefix_checkpoints) > 17:
                    retained = [0, *sorted(self._prefix_checkpoints)[-16:]]
                    self._prefix_checkpoints = {
                        revision: self._prefix_checkpoints[revision]
                        for revision in retained
                        if revision in self._prefix_checkpoints
                    }

        if through_revision > 0 and last_record_revision != through_revision:
            raise QueryProjectionUnavailable(
                "Redis query projection terminal source record is missing"
            )
        if through_revision == source_revision:
            self._prefix_tip_revision = through_revision
            self._prefix_tip_digest = digest
        return digest

    def _generation_root(self, digest: str) -> str:
        return f"{self._root}:gen:{digest}"

    @staticmethod
    def _index_token(value: str) -> str:
        # Match SQLite's exact UTF-8 comparison; never Unicode-normalize a key.
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def rebuild(self, *, fresh_store_factory=None) -> QuerySnapshot:
        """Build one certified generation; routed replacement requires a fresh source."""
        try:
            return self._rebuild(fresh_store_factory=fresh_store_factory)
        except self._redis_errors as exc:
            message = (
                "Redis query projection publication failed"
                if _is_response_error(exc)
                else "Redis query projection unavailable"
            )
            raise QueryProjectionUnavailable(message) from exc

    @staticmethod
    def _object_operations(generation, kind, object_id, payload):
        return [
            ["SET", f"{generation}:{kind}:{object_id}", payload],
            ["SADD", f"{generation}:{kind}s", object_id],
        ]

    def _index_entry(self, generation, index, key, object_id):
        return ["SADD", f"{generation}:{index}:{self._index_token(key)}", object_id]

    def _snapshot_operations(
        self, snapshot: QuerySnapshot, generation: str
    ) -> list[list[str]]:
        operations = []
        for kind, rows in (
            ("asset", snapshot.assets),
            ("contract", snapshot.contracts),
            ("content", snapshot.contents),
            ("definition", snapshot.signed_definitions),
            ("assertion", snapshot.assertions),
        ):
            for object_id, payload in rows:
                operations.extend(
                    self._object_operations(generation, kind, object_id, payload)
                )
        for index, entries in (
            ("asset-name", snapshot.asset_names),
            ("asset-definition", snapshot.asset_definitions),
        ):
            for key, ids in entries:
                operations.extend(
                    self._index_entry(generation, index, key, item) for item in ids
                )
        for assertion_id, payload in snapshot.assertions:
            operations.extend(
                self._assertion_indexes(
                    generation,
                    assertion_id,
                    payload,
                    self._decode("assertion", payload, expected_id=assertion_id),
                )
            )
        return operations

    def _assertion_proof(self, generation, assertion_id, payload, row):
        if row.get("id") != assertion_id:
            raise CorruptQueryProjection("invalid assertion identity")
        definition = self._index_token(row["definition_id"])
        content = self._index_token(row["content_id"])
        material = f"{assertion_id}:{definition}:{content}:{payload}"
        checksum = hashlib.sha1(material.encode(), usedforsecurity=False).hexdigest()
        proof = canonical_json([assertion_id, definition, content, checksum])
        return (
            f"{generation}:assertion-definition:{definition}",
            f"{generation}:assertion-content:{content}",
        ), proof

    def _assertion_indexes(self, generation, assertion_id, payload, row):
        keys, proof = self._assertion_proof(generation, assertion_id, payload, row)
        return [
            *[["SADD", key, assertion_id] for key in keys],
            ["SADD", f"{generation}:assertion-proofs", proof],
        ]

    @staticmethod
    def _metadata_json(meta: dict[str, str]) -> str:
        return json.dumps(meta, sort_keys=True, separators=(",", ":"))

    def _generation_keys(self, generation: str) -> list[str]:
        return sorted(
            {
                str(key)
                for key in self._client.scan_iter(match=f"{generation}:*")
                if str(key) != f"{generation}:meta"
            }
        )

    def _repair_metadata_revision(
        self,
        metadata: dict[str, str],
        *,
        digest: str,
        allow_nonready: bool,
        allow_initial_fence: bool = False,
    ) -> int | None:
        if not metadata:
            return None
        if (
            allow_initial_fence
            and allow_nonready
            and metadata == {"status": "repairing"}
        ):
            return None
        try:
            revision = int(metadata["revision"])
        except (KeyError, TypeError, ValueError) as exc:
            raise QueryProjectionUnavailable(
                "Redis query projection metadata is invalid"
            ) from exc
        if (
            revision < 0
            or metadata.get("digest") != digest
            or metadata.get("domain_id") != self._domain_id
            or metadata.get("schema") != QUERY_PROJECTION_SCHEMA
            or not metadata.get("source_fingerprint")
            or (metadata.get("status") != "ready" and not allow_nonready)
        ):
            raise QueryProjectionUnavailable(
                "Redis query projection metadata is invalid"
            )
        return revision

    def _rebuild(self, *, fresh_store_factory=None) -> QuerySnapshot:
        """Publish a complete generation under pointer/meta WATCH and one Lua EXEC."""
        initial_store = self._store
        pending_store = None
        lost_repair_privilege = False
        for attempt in range(_MAX_QUERY_RETRIES):
            source_store = pending_store or initial_store
            pending_store = None
            self._store = source_store
            self._fallback = StoreQueryProjection(source_store)
            if self._prefix_store is not source_store:
                self._reset_prefix_cache()

            source_revision = source_store.get_runtime_revision()
            snapshot = build_query_snapshot(source_store, domain_id=self._domain_id)
            if (
                snapshot.revision != source_revision
                or source_store.get_runtime_revision() != source_revision
            ):
                if attempt + 1 < _MAX_QUERY_RETRIES:
                    pending_store = source_store
                    continue
                raise QueryProjectionUnavailable(
                    "Redis query projection source changed during capture"
                )
            source_fingerprint = self._prefix_fingerprint(source_revision)
            if source_store.get_runtime_revision() != source_revision:
                if attempt + 1 < _MAX_QUERY_RETRIES:
                    pending_store = source_store
                    continue
                raise QueryProjectionUnavailable(
                    "Redis query projection source changed during capture"
                )

            generation = self._generation_root(snapshot.digest)
            target_meta_key = f"{generation}:meta"
            pipeline = self._client.pipeline(transaction=True)
            try:
                pipeline.watch(self.active_key)
                active_digest = pipeline.get(self.active_key)
                active_generation = (
                    self._generation_root(str(active_digest)) if active_digest else None
                )
                active_meta_key = (
                    f"{active_generation}:meta" if active_generation else None
                )
                if active_meta_key is not None:
                    pipeline.watch(active_meta_key)
                active_meta = (
                    pipeline.hgetall(active_meta_key) if active_meta_key else {}
                )
                if target_meta_key != active_meta_key:
                    pipeline.watch(target_meta_key)
                target_meta = pipeline.hgetall(target_meta_key)

                # Freeze both Redis metadata fences before confirming routed source P.
                explicit_repair = (
                    fresh_store_factory is not None and not lost_repair_privilege
                )
                if fresh_store_factory is not None:
                    routed_store = fresh_store_factory()
                    from aigineering.core.domain import load_genesis

                    if load_genesis(routed_store).id != self._domain_id:
                        raise QueryProjectionUnavailable(
                            "Routed query source belongs to a different domain"
                        )
                    self._store = routed_store
                    self._fallback = StoreQueryProjection(routed_store)
                    self._reset_prefix_cache()
                    routed_revision = routed_store.get_runtime_revision()
                    routed_fingerprint = self._prefix_fingerprint(routed_revision)
                    if routed_store.get_runtime_revision() != routed_revision:
                        if attempt + 1 < _MAX_QUERY_RETRIES:
                            pending_store = routed_store
                            pipeline.multi()
                            pipeline.execute()
                            continue
                        raise QueryProjectionUnavailable(
                            "Routed query source changed during capture"
                        )
                    if (
                        routed_revision != source_revision
                        or routed_fingerprint != source_fingerprint
                    ):
                        if attempt + 1 < _MAX_QUERY_RETRIES:
                            pending_store = routed_store
                            pipeline.multi()
                            pipeline.execute()
                            continue
                        raise QueryProjectionUnavailable(
                            "Routed query source changed during capture"
                        )
                    source_store = routed_store
                    source_revision = routed_revision
                    source_fingerprint = routed_fingerprint

                if active_digest and not active_meta:
                    raise QueryProjectionUnavailable(
                        "Redis query projection metadata is missing"
                    )
                active_revision = (
                    self._repair_metadata_revision(
                        active_meta,
                        digest=str(active_digest),
                        allow_nonready=explicit_repair,
                    )
                    if active_digest
                    else None
                )
                target_revision = self._repair_metadata_revision(
                    target_meta,
                    digest=snapshot.digest,
                    allow_nonready=explicit_repair,
                    allow_initial_fence=explicit_repair,
                )
                stale_revision = max(
                    (
                        revision
                        for revision in (active_revision, target_revision)
                        if revision is not None
                    ),
                    default=-1,
                )
                if stale_revision > source_revision and not explicit_repair:
                    raise QueryProjectionUnavailable(
                        "Redis query projection source is stale"
                    )
                for observed_meta, observed_revision in (
                    (active_meta, active_revision),
                    (target_meta, target_revision),
                ):
                    if (
                        observed_revision is not None
                        and observed_revision <= source_revision
                    ):
                        matches_source = self._prefix_fingerprint(
                            observed_revision
                        ) == observed_meta.get("source_fingerprint")
                        if not matches_source and not explicit_repair:
                            raise QueryProjectionUnavailable(
                                "Redis query projection source history diverged"
                            )

                delete_keys = self._generation_keys(generation)
                if (
                    source_store.get_runtime_revision() != source_revision
                    or self._prefix_fingerprint(source_revision) != source_fingerprint
                ):
                    if attempt + 1 < _MAX_QUERY_RETRIES:
                        pending_store = source_store
                        pipeline.multi()
                        pipeline.execute()
                        continue
                    raise QueryProjectionUnavailable(
                        "Redis query projection source changed during publication"
                    )
                metadata = {
                    "digest": snapshot.digest,
                    "domain_id": snapshot.domain_id,
                    "asset_count": str(len(snapshot.assets)),
                    "contract_count": str(len(snapshot.contracts)),
                    "content_count": str(len(snapshot.contents)),
                    "definition_count": str(len(snapshot.signed_definitions)),
                    "assertion_count": str(len(snapshot.assertions)),
                    "revision": str(snapshot.revision),
                    "schema": QUERY_PROJECTION_SCHEMA,
                    "source_fingerprint": source_fingerprint,
                    "status": "ready",
                }
                operations_json = json.dumps(
                    self._snapshot_operations(snapshot, generation),
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                pipeline.multi()
                pipeline.eval(
                    _PUBLISH_QUERY,
                    3,
                    target_meta_key,
                    self.active_key,
                    generation,
                    operations_json,
                    self._metadata_json(metadata),
                    json.dumps(delete_keys, separators=(",", ":")),
                    "1",
                    snapshot.digest,
                    "full",
                )
                pipeline.execute()
                return snapshot
            except self._redis_errors as exc:
                if not _is_watch_error(exc):
                    raise
                lost_repair_privilege = True
                pending_store = pending_store or source_store
                if attempt + 1 == _MAX_QUERY_RETRIES:
                    raise QueryProjectionUnavailable(
                        "Redis query projection changed during rebuild"
                    ) from None
            finally:
                pipeline.reset()
        raise QueryProjectionUnavailable(
            "Redis query projection changed during rebuild"
        )

    def _fence_revision(
        self,
        meta: dict[str, str],
        *,
        expected_digest: str | None,
    ) -> int | None:
        if not meta:
            return None
        try:
            revision = int(meta["revision"])
        except (KeyError, TypeError, ValueError) as exc:
            raise QueryProjectionUnavailable(
                "Redis query projection metadata is invalid"
            ) from exc
        if (
            revision < 0
            or not meta.get("source_fingerprint")
            or meta.get("status") != "ready"
            or meta.get("domain_id") != self._domain_id
            or meta.get("schema") != QUERY_PROJECTION_SCHEMA
            or meta.get("digest") != expected_digest
        ):
            raise QueryProjectionUnavailable(
                "Redis query projection metadata is invalid"
            )
        return revision

    def _active_metadata(self) -> tuple[str, dict[str, str]] | None:
        digest = self._client.get(self.active_key)
        if not digest:
            return None
        generation = self._generation_root(str(digest))
        meta = self._client.hgetall(f"{generation}:meta")
        if self._fence_revision(meta, expected_digest=str(digest)) is None:
            raise QueryProjectionUnavailable(
                "Redis query projection metadata is invalid"
            )
        return generation, meta

    def _graph_overlay_delta(self, rows):
        """Revisit assertions for arriving endpoints, including earlier orphans."""
        endpoints = getattr(self._store, "read_asset_graph_values", None)
        if not callable(endpoints):
            return False
        edges = rows["assertion"].copy()
        for kind in ("content", "definition"):
            for value in rows[kind].values():
                if value.get("schema_version") != 1:
                    continue
                for edge in self._store.get_definition_content_assertions(
                    **{f"{kind}_id": value["id"]}
                ):
                    edges[edge["id"]] = edge
        for edge in edges.values():
            if edge.get("schema_version") != 1:
                continue
            pair = endpoints(edge["definition_id"], edge["content_id"])
            if pair is None:
                continue
            definition, content = pair
            if (
                definition["id"] != edge["definition_id"]
                or content["id"] != edge["content_id"]
            ):
                return False
            if definition.get("schema_version") == content.get("schema_version") == 1:
                asset = asset_from_graph_values(content, definition, edge)
                rows["asset"][asset.id] = asset_to_dict(asset)
        return True

    def _incremental_operations(self, generation, records, pipeline):
        rows = {
            kind: {}
            for kind in ("asset", "contract", "content", "definition", "assertion")
        }
        for _, record in records:
            if record.record_type in {"asset.committed", "contract.declared"}:
                kind = record.record_type.split(".")[0]
                value = deep_thaw(record.payload[kind])
                rows[kind][value["id"]] = value
            else:
                for kind, value in zip(
                    ("content", "definition", "assertion"),
                    graph_rows_from_record(record),
                    strict=True,
                ):
                    if value is not None:
                        rows[kind][value["id"]] = value
        if rows["content"] or rows["definition"] or rows["assertion"]:
            if not self._graph_overlay_delta(rows):
                return None

        # A late direct Asset must not overwrite a pre-existing graph overlay
        # or leave historical entries in its name and definition indexes.
        if rows["asset"]:
            previous = pipeline.mget(
                [f"{generation}:asset:{key}" for key in rows["asset"]]
            )
            for old, asset in zip(previous, rows["asset"].values(), strict=True):
                if (
                    old is not None
                    and asset_to_dict(self._decode("asset", old)) != asset
                ):
                    return None
        operations = []
        for kind, entries in rows.items():
            for object_id, value in entries.items():
                payload = json.dumps(
                    value, sort_keys=True, ensure_ascii=False, separators=(",", ":")
                )
                decoded = self._decode(kind, payload, expected_id=object_id)
                operations.extend(
                    self._object_operations(generation, kind, object_id, payload)
                )
                if kind == "assertion":
                    operations.extend(
                        self._assertion_indexes(generation, object_id, payload, decoded)
                    )
                elif kind == "asset":
                    for index, field in (
                        ("asset-name", "name"),
                        ("asset-definition", "definition_hash"),
                    ):
                        operations.append(
                            self._index_entry(
                                generation, index, value[field], object_id
                            )
                        )
        return operations

    def catch_up(
        self,
        generation: str,
        *,
        after_revision: int,
        active_bound: bool = False,
    ) -> int:
        """Apply a bounded immutable-record range behind a metadata WATCH fence."""
        meta_key = f"{generation}:meta"
        digest = generation.rsplit(":gen:", 1)[-1]
        for attempt in range(_MAX_QUERY_RETRIES):
            target_revision = self._store.get_runtime_revision()
            if target_revision < after_revision:
                raise QueryProjectionUnavailable(
                    "Redis query projection source is stale"
                )
            records = self._store.scan_runtime_records(
                after_revision=after_revision,
                through_revision=target_revision,
            )
            if not records:
                if target_revision == after_revision:
                    return after_revision
                raise QueryProjectionUnavailable(
                    "Redis query projection source changed during catch-up"
                )

            pipeline = self._client.pipeline(transaction=True)
            watch_keys = [meta_key]
            if active_bound:
                watch_keys.append(self.active_key)
            try:
                pipeline.watch(*watch_keys)
                meta = pipeline.hgetall(meta_key)
                current_revision = self._fence_revision(meta, expected_digest=digest)
                if current_revision is None:
                    raise QueryProjectionUnavailable(
                        "Redis query projection metadata is missing"
                    )
                if active_bound and pipeline.get(self.active_key) != digest:
                    raise _RetryQueryRead("active query generation changed")
                expected_before = self._prefix_fingerprint(after_revision)
                if meta.get("source_fingerprint") != expected_before:
                    raise QueryProjectionUnavailable(
                        "Redis query projection source history diverged"
                    )
                if current_revision != after_revision:
                    if (
                        current_revision > after_revision
                        and current_revision <= target_revision
                    ):
                        return current_revision
                    raise QueryProjectionUnavailable(
                        "Redis query projection generation changed during catch-up"
                    )

                operations = self._incremental_operations(generation, records, pipeline)
                if operations is None:
                    return -1
                # Pin all endpoint selections to the same append-only prefix.
                if self._store.get_runtime_revision() != target_revision:
                    continue
                source_fingerprint = self._prefix_fingerprint(target_revision)
                updated_meta = {
                    "revision": str(target_revision),
                    "source_fingerprint": source_fingerprint,
                }
                operations_json = json.dumps(
                    operations, ensure_ascii=False, separators=(",", ":")
                )
                pipeline.multi()
                pipeline.eval(
                    _PUBLISH_QUERY,
                    8,
                    meta_key,
                    self.active_key,
                    generation,
                    f"{generation}:assets",
                    f"{generation}:contracts",
                    f"{generation}:contents",
                    f"{generation}:definitions",
                    f"{generation}:assertions",
                    operations_json,
                    self._metadata_json(updated_meta),
                    "[]",
                    "0",
                    "",
                    "counts",
                )
                if pipeline.execute() == [-1]:
                    return -1
                return target_revision
            except self._redis_errors as exc:
                if not _is_watch_error(exc):
                    raise
                if attempt + 1 == _MAX_QUERY_RETRIES:
                    raise QueryProjectionUnavailable(
                        "Redis query projection changed during catch-up"
                    ) from None
            finally:
                pipeline.reset()
        raise QueryProjectionUnavailable(
            "Redis query projection changed during catch-up"
        )

    def _current_generation(self) -> str:
        active = self._active_metadata()
        authoritative_revision = self._store.get_runtime_revision()
        if active is None:
            return self._generation_root(self._rebuild().digest)
        generation, meta = active
        cached_revision = int(meta["revision"])
        expected_fingerprint = self._prefix_fingerprint(cached_revision)
        if meta.get("source_fingerprint") != expected_fingerprint:
            raise QueryProjectionUnavailable(
                "Redis query projection source history diverged"
            )
        if cached_revision == authoritative_revision:
            return generation
        if cached_revision > authoritative_revision:
            raise QueryProjectionUnavailable("Redis query projection source is stale")
        try:
            applied = self.catch_up(
                generation,
                after_revision=cached_revision,
                active_bound=True,
            )
        except _RetryQueryRead:
            raise
        except QueryProjectionUnavailable:
            if self._store.get_runtime_revision() != authoritative_revision:
                raise _RetryQueryRead("source advanced during catch-up") from None
            raise
        if applied == -1:
            return self._generation_root(self._rebuild().digest)
        source_after = self._store.get_runtime_revision()
        refreshed = self._client.hgetall(f"{generation}:meta")
        refreshed_revision = int(refreshed.get("revision", "-1"))
        if refreshed_revision == source_after:
            if refreshed.get("source_fingerprint") != self._prefix_fingerprint(
                source_after
            ):
                raise QueryProjectionUnavailable(
                    "Redis query projection source history diverged"
                )
            return generation
        if refreshed_revision > source_after:
            raise QueryProjectionUnavailable("Redis query projection source is stale")
        if source_after != authoritative_revision:
            raise _RetryQueryRead("source advanced during catch-up")
        raise QueryProjectionUnavailable(
            "Redis query projection changed during refresh"
        )

    def _consistent_fallback(self, fallback: Callable[[], Any]):
        for _attempt in range(_MAX_QUERY_RETRIES):
            before = self._store.get_runtime_revision()
            value = fallback()
            after = self._store.get_runtime_revision()
            if before == after:
                return value
        raise QueryProjectionUnavailable(
            "Redis query projection source changed during fallback"
        )

    def _watch_generation(self, pipeline, generation):
        pipeline.watch(self.active_key)
        digest = generation.rsplit(":gen:", 1)[-1]
        if pipeline.get(self.active_key) != digest:
            raise _RetryQueryRead("active query generation changed")
        key = f"{generation}:meta"
        pipeline.watch(key)
        meta = pipeline.hgetall(key)
        return meta, self._fence_revision(meta, expected_digest=digest)

    def _check_source(self, revision, fingerprint):
        if self._store.get_runtime_revision() != revision:
            raise _RetryQueryRead("source advanced during query read")
        if self._prefix_fingerprint(revision) != fingerprint:
            raise _RetryQueryRead("source history changed during query read")

    def _cached(
        self,
        operation: Callable[[Any, str, dict[str, str]], Any],
        fallback: Callable[[], Any],
    ):
        corruption_rebuilt = False
        for _attempt in range(_MAX_QUERY_RETRIES):
            source_revision = self._store.get_runtime_revision()
            try:
                generation = self._current_generation()
                pipeline = self._client.pipeline(transaction=True)
                try:
                    meta, cached_revision = self._watch_generation(pipeline, generation)
                    if cached_revision is None:
                        raise CorruptQueryProjection("generation metadata is missing")
                    if cached_revision != source_revision:
                        source_after = self._store.get_runtime_revision()
                        if source_after != source_revision:
                            raise _RetryQueryRead(
                                "source advanced during generation selection"
                            )
                        if cached_revision > source_revision:
                            raise QueryProjectionUnavailable(
                                "Redis query projection source is stale"
                            )
                        raise _RetryQueryRead(
                            "generation is behind the captured source"
                        )
                    expected_fingerprint = self._prefix_fingerprint(source_revision)
                    if meta.get("source_fingerprint") != expected_fingerprint:
                        raise QueryProjectionUnavailable(
                            "Redis query projection source history diverged"
                        )
                    value = operation(pipeline, generation, meta)
                    pipeline.multi()
                    pipeline.execute()
                    self._check_source(source_revision, expected_fingerprint)
                    return value
                finally:
                    pipeline.reset()
            except _RetryQueryRead:
                continue
            except self._redis_errors as exc:
                if _is_watch_error(exc):
                    continue
                if self._strict:
                    message = (
                        "Redis query projection publication failed"
                        if _is_response_error(exc)
                        else "Redis query projection unavailable"
                    )
                    raise QueryProjectionUnavailable(message) from exc
                self._on_degraded(exc)
                return self._consistent_fallback(fallback)
            except QueryProjectionUnavailable:
                if self._strict:
                    raise
                self._on_degraded(ConnectionError("Redis query projection unavailable"))
                return self._consistent_fallback(fallback)
            except CorruptQueryProjection:
                if not corruption_rebuilt:
                    corruption_rebuilt = True
                    try:
                        self._rebuild()
                    except self._redis_errors as exc:
                        if self._strict:
                            raise QueryProjectionUnavailable(
                                "Redis query projection unavailable"
                            ) from exc
                        self._on_degraded(exc)
                        return self._consistent_fallback(fallback)
                    except QueryProjectionUnavailable:
                        if self._strict:
                            raise QueryProjectionUnavailable(
                                "Redis query projection unavailable"
                            ) from None
                        self._on_degraded(
                            ConnectionError("Redis query projection unavailable")
                        )
                        return self._consistent_fallback(fallback)
                    continue
                if self._strict:
                    raise CorruptQueryProjection(
                        "Redis query projection is corrupt"
                    ) from None
                return self._consistent_fallback(fallback)
        if self._strict:
            raise QueryProjectionUnavailable(
                "Redis query projection changed during read"
            ) from None
        self._on_degraded(ConnectionError("Redis query projection changed during read"))
        return self._consistent_fallback(fallback)

    @staticmethod
    def _decode(kind: str, payload: str, *, expected_id: str | None = None):
        try:
            if kind == "asset":
                value = asset_from_query_json(payload)
            elif kind == "contract":
                value = contract_from_query_json(payload)
            else:
                value = json.loads(payload)
        except (TypeError, ValueError) as exc:
            raise CorruptQueryProjection(f"invalid cached {kind}") from exc
        if not isinstance(value, dict) and kind not in {"asset", "contract"}:
            raise CorruptQueryProjection(f"cached {kind} must be an object")
        identifier = (
            value.get("id") if isinstance(value, dict) else getattr(value, "id", None)
        )
        if not isinstance(identifier, str) or not identifier:
            raise CorruptQueryProjection(f"cached {kind} has invalid identity")
        if expected_id is not None and identifier != expected_id:
            raise CorruptQueryProjection(f"cached {kind} payload does not match key")
        if kind == "assertion" and not all(
            isinstance(value.get(field), str) and value[field]
            for field in ("definition_id", "content_id")
        ):
            raise CorruptQueryProjection("cached assertion has invalid endpoints")
        return value

    def _one(self, kind, object_id, fallback):
        def read(client, generation, _meta):
            payload = client.get(f"{generation}:{kind}:{object_id}")
            member = client.sismember(f"{generation}:{kind}s", object_id)
            if payload is None:
                if member:
                    raise CorruptQueryProjection(
                        f"{kind} index references a missing payload"
                    )
                return fallback()
            if not member:
                raise CorruptQueryProjection(
                    f"{kind} payload is not listed in the primary index"
                )
            return self._decode(kind, payload, expected_id=object_id)

        return self._cached(read, fallback)

    def _many(self, kind, fallback, *, index=None, field=None):
        def read(client, generation, meta):
            if index is None:
                ids = sorted(client.smembers(f"{generation}:{kind}s"))
                if meta.get(f"{kind}_count") != str(len(ids)):
                    raise CorruptQueryProjection(f"{kind} index count mismatch")
                if not ids:
                    return []
                payloads = client.mget([f"{generation}:{kind}:{key}" for key in ids])
                if any(payload is None for payload in payloads):
                    raise CorruptQueryProjection(
                        f"{kind} index references a missing payload"
                    )
                return [
                    self._decode(kind, payload, expected_id=key)
                    for key, payload in zip(ids, payloads, strict=True)
                ]
            if field is None:
                raise AssertionError("secondary index reads require a field")
            index_name, _, index_token = index.partition(":")
            if not index_name or not index_token:
                raise AssertionError("invalid secondary index name")
            ids = sorted(client.smembers(f"{generation}:{index}"))
            primary_ids = sorted(client.smembers(f"{generation}:{kind}s"))
            if meta.get(f"{kind}_count") != str(len(primary_ids)):
                raise CorruptQueryProjection(f"{kind} index count mismatch")
            if not primary_ids:
                if ids:
                    raise CorruptQueryProjection(f"{kind} secondary index mismatch")
                return []
            payloads = client.mget(
                [f"{generation}:{kind}:{key}" for key in primary_ids]
            )
            if any(payload is None for payload in payloads):
                raise CorruptQueryProjection(
                    f"{kind} index references a missing payload"
                )
            decoded = {}
            expected: set[str] = set()
            for key, payload in zip(primary_ids, payloads, strict=True):
                value = self._decode(kind, payload, expected_id=key)
                decoded[key] = value
                value_field = (
                    value.get(field)
                    if isinstance(value, dict)
                    else getattr(value, field, None)
                )
                if not isinstance(value_field, str):
                    raise CorruptQueryProjection(
                        f"cached {kind} has an invalid {field}"
                    )
                if self._index_token(value_field) == index_token:
                    expected.add(key)
            if set(ids) != expected:
                raise CorruptQueryProjection(f"{kind} secondary index mismatch")
            return [decoded[key] for key in ids]

        return self._cached(read, fallback)

    def get_asset(self, asset_id: str):
        return self._one("asset", asset_id, lambda: self._fallback.get_asset(asset_id))

    def get_contract(self, contract_id: str):
        return self._one(
            "contract", contract_id, lambda: self._fallback.get_contract(contract_id)
        )

    def get_assets_by_name(self, name: str) -> list:
        return self._many(
            "asset",
            lambda: self._fallback.get_assets_by_name(name),
            index=f"asset-name:{self._index_token(name)}",
            field="name",
        )

    def get_assets_by_definition(self, definition_hash: str) -> list:
        return self._many(
            "asset",
            lambda: self._fallback.get_assets_by_definition(definition_hash),
            index=f"asset-definition:{self._index_token(definition_hash)}",
            field="definition_hash",
        )

    def get_all_assets(self) -> list:
        return self._many("asset", self._fallback.get_all_assets)

    def get_all_contracts(self) -> list:
        return self._many("contract", self._fallback.get_all_contracts)

    def get_content_objects(self) -> list[dict]:
        return self._many("content", self._fallback.get_content_objects)

    def get_asset_definitions(self) -> list[dict]:
        return self._many("definition", self._fallback.get_asset_definitions)

    def _all_assertions(self, client, generation, count, filters):
        # Keep broad reads off the single-threaded script path. The enclosing
        # WATCH protects every batch, including the secondary index checks.
        ids = sorted(client.smembers(f"{generation}:assertions"))
        proofs = client.smembers(f"{generation}:assertion-proofs")
        if len(ids) != count or len(proofs) != count:
            raise CorruptQueryProjection("incomplete assertion index")
        indexes = {key: set() for key in filters}
        result = []
        for start in range(0, count, _MAX_FILTER_SCRIPT_ROWS):
            batch = ids[start : start + _MAX_FILTER_SCRIPT_ROWS]
            values = client.mget([f"{generation}:assertion:{key}" for key in batch])
            for key, payload in zip(batch, values, strict=True):
                value = self._decode("assertion", payload, expected_id=key)
                keys, proof = self._assertion_proof(generation, key, payload, value)
                if proof not in proofs:
                    raise CorruptQueryProjection("invalid assertion proof")
                for index in keys:
                    indexes.setdefault(index, set()).add(key)
                if all(key in indexes[index] for index in filters):
                    result.append(value)

        keys = list(indexes)
        for start in range(0, len(keys), _MAX_FILTER_SCRIPT_ROWS):
            batch = keys[start : start + _MAX_FILTER_SCRIPT_ROWS]
            reader = self._client.pipeline(transaction=False)
            try:
                for key in batch:
                    reader.smembers(key)
                for key, members in zip(batch, reader.execute(), strict=True):
                    if members != indexes[key]:
                        raise CorruptQueryProjection("invalid assertion index")
            finally:
                reader.reset()
        return result

    def get_definition_content_assertions(
        self, *, definition_id: str = "", content_id: str = ""
    ) -> list[dict]:
        def read(client, generation, meta):
            keys = [generation]
            for field, value in (
                ("definition", definition_id),
                ("content", content_id),
            ):
                if value:
                    keys.append(
                        f"{generation}:assertion-{field}:{self._index_token(value)}"
                    )
            size = meta.get("assertion_count", "")
            if (
                not size.isascii()
                or not size.isdigit()
                or len(size) > 20
                or str(int(size)) != size
            ):
                raise CorruptQueryProjection("invalid assertion count")
            if len(keys) == 1 or int(size) > _MAX_FILTER_SCRIPT_ROWS:
                try:
                    return self._all_assertions(client, generation, int(size), keys[1:])
                except self._redis_errors as exc:
                    if _is_response_error(exc) and "WRONGTYPE" in str(exc):
                        raise CorruptQueryProjection(
                            "invalid assertion index type"
                        ) from None
                    raise
            payloads = client.eval(_READ_ASSERTIONS, len(keys), *keys, size)
            if payloads is None:
                raise CorruptQueryProjection("incomplete assertion generation")
            return [self._decode("assertion", payload) for payload in payloads]

        return self._cached(
            read,
            lambda: self._fallback.get_definition_content_assertions(
                definition_id=definition_id, content_id=content_id
            ),
        )

    def status(self) -> dict[str, object]:
        """Return observable cache state without triggering rebuild."""
        revision = self._store.get_runtime_revision()
        status = {
            "authoritative_revision": revision,
            "available": True,
            "backend": "redis",
            "configured": True,
            "current": False,
        }
        try:
            active = self._active_metadata()
        except self._redis_errors:
            reason = "redis_unavailable" if self._strict else "unavailable"
            return dict(status, available=False, reason=reason)
        except QueryProjectionUnavailable:
            return dict(status, reason="projection_invalid")
        if active is None:
            return dict(status, reason="projection_missing_or_invalid")

        generation, meta = active
        projected = int(meta["revision"])
        status.update(
            active_generation=generation.rsplit(":", 1)[-1],
            projection_revision=projected,
            schema=QUERY_PROJECTION_SCHEMA,
        )
        try:
            matches = self._prefix_fingerprint(projected) == meta["source_fingerprint"]
        except QueryProjectionUnavailable:
            matches = False
        if not matches:
            return dict(status, reason="source_diverged")
        return dict(status, current=projected == revision, reason="")
